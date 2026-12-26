"""開示の共通処理。二重開示防止・送信失敗時の復旧・履歴記録をここで一元管理する。"""
from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass
from typing import Any

import discord

from ..config import Config
from ..database.repositories import (AuditRepository, PostRepository, RevealHistoryRepository,
                                     SettingsRepository)
from ..emoji import emoji_key
from ..utils.logging_setup import log_event
from .common import Outcome, get_channel_safe
from .conditions import ConditionsReader
from .notification_service import NotificationService
from .post_content import PostContentFetcher

log = logging.getLogger(__name__)

# 旧版と同じ見た目（タイトル・色）。Embed の項目名も旧版と同一。
_STYLE = {
    "reaction": ("🔍 開示請求！", discord.Color.red),
    "weekly": ("📅 週次強制開示", discord.Color.orange),
}


# 週次開示のメッセージに載せる本文の上限。Embed の説明は 4096 字までのため、注記を足しても収まる値にする
BODY_LIMIT = 3900
TRUNCATED_NOTE = "\n…（全文は元の投稿をご覧ください）"
SCAN_LIMIT = 500  # 記録のない古い開示メッセージを探すときに、さかのぼる件数


@dataclass(frozen=True)
class RevealResult:
    """開示結果。status: revealed / not_claimable / not_found / no_channel / failed。"""

    status: str
    post_id: int


class RevealService:
    """投稿者の開示を実行する。権利取得(claim)→送信→確定、失敗時は元の状態へ戻す。"""

    def __init__(self, posts: PostRepository, history: RevealHistoryRepository, audit: AuditRepository,
                 settings: SettingsRepository, notifier: NotificationService, client: Any, config: Config,
                 content: PostContentFetcher | None = None, state_lock: asyncio.Lock | None = None):
        """初期化。

        Args:
            posts: 投稿リポジトリ。
            history: 開示履歴。
            audit: 監査ログ。
            settings: 設定（リアクション閾値）。
            notifier: 管理者通知。
            client: Discord クライアント（get_channel / fetch_channel / fetch_user / user）。
            config: 設定。
            content: 本文の取り出し（週次開示のメッセージに本文を載せるために使う）。
                None のときは、どの方式でも本文を載せない。
            state_lock: 開示と削除を同時に進めないためのロック（PostService と共有する）。
        """
        self.posts, self.history, self.audit = posts, history, audit
        self.settings, self.notifier, self.client, self.config = settings, notifier, client, config
        self.content = content
        self.conditions = ConditionsReader(settings, config)
        self.state_lock = state_lock or asyncio.Lock()

    async def get_threshold(self) -> int:
        """今のリアクション開示の閾値（既定 9、下限 4）。投稿には、投稿した時点の値を使う。"""
        return await self.conditions.threshold()

    async def reveal(self, post_id: int, method: str) -> RevealResult:
        """投稿者を開示チャンネルへ出力する。

        削除された投稿と、投稿者が同意していない投稿は開示しない（権利の取得で除かれる）。
        削除と同じロックの内側で行うため、開示の途中で投稿が削除されることはない。

        Args:
            post_id: 投稿番号。
            method: 'reaction' / 'weekly'。

        Returns:
            結果。revealed 以外のときは revealed の状態は変更前に戻っている。
        """
        async with self.state_lock:
            return await self._reveal_locked(post_id, method)

    async def _reveal_locked(self, post_id: int, method: str) -> RevealResult:
        """reveal() の本体（ロックを取った状態で呼ぶ）。引数と戻り値は reveal() と同じ。"""
        previous = await self.posts.claim_reveal(post_id)
        if previous is None:
            return RevealResult("not_claimable", post_id)
        hid: int | None = None
        try:
            hid = await self.history.start(post_id, method)
            row = await self.posts.get(post_id)
            assert row is not None
            if row["deleted"]:  # 権利の取得とロックで防いでいるが、削除された投稿は絶対に開示しない
                await self._fail(post_id, hid, previous, "not_claimable", "deleted")
                return RevealResult("not_claimable", post_id)
            reveal_ch = await get_channel_safe(self.client, self.config.reveal_channel_id)
            post_ch = await get_channel_safe(self.client, self.config.post_channel_id)
            if reveal_ch is None or post_ch is None:
                await self._fail(post_id, hid, previous, "no_channel", "channel unavailable")
                return RevealResult("no_channel", post_id)
            msg = await post_ch.fetch_message(int(row["message_id"]))
            user = await self.client.fetch_user(int(row["author_id"]))
            title, color = _STYLE[method]
            embed = discord.Embed(title=title, color=color())
            embed.add_field(name="投稿 No", value=f"{post_id:04}", inline=True)
            embed.add_field(name="投稿者", value=user.mention, inline=True)
            embed.add_field(name="元の投稿", value=f"[リンク]({msg.jump_url})", inline=True)
            if method == "weekly":  # 本文を載せるのは週次だけ（リアクションは従来どおり）
                body = await self._weekly_body(msg)
                if body is not None:
                    embed.description = body
            sent = await reveal_ch.send(embed=embed)
        except discord.NotFound:
            await self._fail(post_id, hid, previous, "not_found", "message or user not found")
            return RevealResult("not_found", post_id)
        except Exception as e:  # DB 例外を含む。送信前の失敗なので状態を元に戻して再試行可能にする
            await self._fail(post_id, hid, previous, "failed", type(e).__name__)
            await self.notifier.notify(
                "critical", "開示処理に失敗しました",
                f"No.{post_id:04}（方式: {method}）の開示送信に失敗しました。状態は元に戻しています。",
                event_id=f"reveal-failed:{post_id}:{hid}")
            return RevealResult("failed", post_id)
        # ここから先は開示チャンネルへ送信済み。状態を戻すと二重開示になるため、戻さない。
        try:
            await self.posts.finish_reveal(post_id, True, previous)
            if hid is not None:
                await self.history.finish(hid, "sent", reveal_message_id=sent.id)
        except Exception as e:
            log_event(log, logging.ERROR, "reveal sent but state update failed", post_id=post_id,
                      error=type(e).__name__)
            await self.notifier.notify(
                "critical", "開示の状態更新に失敗しました",
                f"No.{post_id:04} は開示チャンネルへ送信済みですが、DBの状態更新に失敗しました。"
                "`/reveal_recover` で「開示済みにする」を選ぶと、状態を直せます。",
                event_id=f"reveal-finalize-failed:{post_id}")
            return RevealResult("revealed", post_id)
        log_event(log, logging.INFO, "revealed", post_id=post_id, method=method)
        return RevealResult("revealed", post_id)

    async def _weekly_body(self, message: Any) -> str | None:
        """週次開示のメッセージに載せる本文を、取得済みの投稿メッセージから取り出す。

        本文は Embed に載せて送るだけで、DB・ログには残さない。取り出せない場合は None を返し、
        従来どおりリンクだけの開示にする（開示は本文の取得に依存しない）。

        Args:
            message: 投稿のメッセージ（すでに取得済み。追加の API 呼び出しはしない）。

        Returns:
            Embed の説明に入れる文字列。載せないときは None。
        """
        if self.content is None:
            return None
        try:
            content = await self.content.from_message(message)
        except Exception as e:  # 本文が取れなくても開示は止めない。型名だけを記録する
            log_event(log, logging.WARNING, "reveal body unavailable", error=type(e).__name__)
            return None
        if not content.ok or not content.text:
            return None
        if len(content.text) > BODY_LIMIT:
            return content.text[:BODY_LIMIT].rstrip() + TRUNCATED_NOTE
        return content.text

    async def _fail(self, post_id: int, hid: int | None, previous: int, status: str, detail: str) -> None:
        """失敗を記録し、revealed を元の値へ戻す（記録自体の失敗はログのみ）。"""
        try:
            await self.posts.finish_reveal(post_id, False, previous)
            if hid is not None:
                await self.history.finish(hid, "failed", detail)
        except Exception:
            log.exception("failed to restore reveal state")
        log_event(log, logging.WARNING, "reveal not completed", post_id=post_id, status=status, detail=detail)

    async def erase(self, post_id: int, message_id: int) -> bool:
        """削除された投稿について、開示チャンネルに出した表示の中身を消す。

        開示メッセージの記録がない古い開示では、開示チャンネルをさかのぼり、元の投稿へのリンクが一致する
        Bot のメッセージを探す。PostService の削除から、ロックの内側で呼ばれる。

        Args:
            post_id: 投稿番号。
            message_id: 元の投稿のメッセージ（リンクの照合に使う）。

        Returns:
            消す必要がなかった、または消せたら True。
        """
        sent = await self.history.sent_messages(post_id)
        if not sent:
            return True
        try:
            channel = await get_channel_safe(self.client, self.config.reveal_channel_id)
            if channel is None:
                return False
            targets = [await self._fetch_or_none(channel, mid) for mid in sent if mid is not None]
            if None in sent:
                found = await self._scan(channel, message_id)
                if not found:
                    return False
                targets += found
            blank = discord.Embed(title="🗑️ 削除された投稿", color=discord.Color.light_gray(),
                                  description="元の投稿が削除されたため、開示の内容を消しました。")
            for message in targets:
                if message is not None:
                    await message.edit(embed=blank)
            return True
        except Exception as e:
            log_event(log, logging.ERROR, "reveal erase failed", post_id=post_id, error=type(e).__name__)
            return False

    @staticmethod
    async def _fetch_or_none(channel: Any, message_id: int) -> Any | None:
        """メッセージを取得する。すでに消されていれば None。"""
        try:
            return await channel.fetch_message(message_id)
        except discord.NotFound:
            return None

    async def _scan(self, channel: Any, message_id: int) -> list[Any]:
        """開示チャンネルをさかのぼり、元の投稿へのリンクが一致する Bot のメッセージを集める。"""
        me = getattr(self.client, "user", None)
        found = []
        async for m in channel.history(limit=SCAN_LIMIT):
            if me is not None and m.author.id == me.id and any(
                    f"/{message_id})" in (f.value or "") for e in m.embeds for f in e.fields):
                found.append(m)
        return found

    async def recover(self, actor_id: int, post_id: int, already_sent: bool) -> Outcome:
        """開示の途中で止まった投稿（送信中のまま残ったもの）を直す。新しく開示する機能ではない。

        Args:
            actor_id: 実行する管理者（権限は呼び出し側で確かめる）。
            post_id: 投稿番号。
            already_sent: 開示チャンネルに出ていれば True（開示済みにする）。出ていなければ False
                （止まった開示を、同じ方法でやり直す。削除済み・同意の取り消し後なら開示されない）。

        Returns:
            結果。
        """
        if not await self.posts.settle_stuck(post_id, already_sent):
            return Outcome(False, "⚠️ その投稿は、開示の途中で止まっていません。")
        await self.audit.log(actor_id, "reveal.recover", f"No.{post_id:04}", "ok",
                             "mark" if already_sent else "retry")
        if already_sent:
            return Outcome(True, f"✅ No.{post_id:04} を開示済みにしました。")
        result = await self.reveal(post_id, await self.history.last_method(post_id))
        if result.status == "revealed":
            return Outcome(True, f"✅ No.{post_id:04} の開示をやり直しました。")
        return Outcome(True, f"✅ No.{post_id:04} を未開示に戻しました（今は開示の条件を満たしていません）。")

    async def on_reaction_add(self, payload: Any) -> RevealResult | None:
        """リアクション追加イベントを処理する（数え方は旧版と同じ）。

        対象絵文字で、未開示・未削除の投稿に、リアクション数 >= 閾値（Bot自身を含む）の
        ときだけ開示する。閾値は、投稿した時点の値を使う（後から下げても、前の投稿には及ばない）。絵文字は文字列表現で比較する（旧版は型の不一致で Unicode 絵文字が
        常に不一致となっていた不具合を修正）。カスタム絵文字は ID で比べる。

        Args:
            payload: RawReactionActionEvent 相当（user_id / message_id / channel_id / emoji）。
        """
        me = getattr(self.client, "user", None)
        if me is not None and payload.user_id == me.id:
            return None
        if emoji_key(str(payload.emoji)) != emoji_key(self.config.target_emoji):
            return None
        if getattr(payload, "channel_id", self.config.post_channel_id) != self.config.post_channel_id:
            return None
        row = await self.posts.get_by_message(payload.message_id)
        if row is None or row["revealed"] or row["deleted"]:
            return None
        threshold = row["reveal_threshold"] or await self.get_threshold()
        try:
            ch = await get_channel_safe(self.client, self.config.post_channel_id)
            if ch is None:
                return None
            message = await ch.fetch_message(payload.message_id)
        except discord.NotFound:
            log.info("reaction target message not found")
            return None
        except Exception:
            log.exception("reaction check failed")
            return None
        wanted = emoji_key(self.config.target_emoji)
        reaction = next((r for r in message.reactions if emoji_key(str(r.emoji)) == wanted), None)
        if reaction and reaction.count >= threshold:
            return await self.reveal(row["post_id"], "reaction")
        return None
