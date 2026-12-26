"""匿名投稿の作成・削除。採番とDiscord送信の不整合を、仮採番→送信→確定の順で防ぐ。"""
from __future__ import annotations

import asyncio
import datetime
import logging
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, Awaitable, Callable

import discord

from ..config import Config
from ..database.repositories import AuditRepository, PostRepository, SettingsRepository, author_of
from ..emoji import reaction_form
from ..utils.logging_setup import log_event
from ..utils.names import NameProvider
from .common import Outcome, get_channel_safe
from .conditions import ConditionsReader
from ..utils.numbers import parse_number
from .media_service import PreparedMedia
from .notification_service import NotificationService

if TYPE_CHECKING:
    from .gate import PostGate

log = logging.getLogger(__name__)


@dataclass(frozen=True)
class PostResult:
    """投稿結果。ok のとき post_id が入る。

    error は 'channel' / 'send' / 'too_large' / 'db' か、投稿してよいかの判定の結果
    （'restricted' / 'rate' / 'consent'）。message は、本人に見せる文（あるときだけ）。
    """

    ok: bool
    post_id: int | None = None
    error: str | None = None
    message: str = ""


class PostService:
    """投稿の作成と削除。投稿処理全体を Lock で直列化し、採番競合とボタン付け替えの競合を防ぐ。"""

    def __init__(self, posts: PostRepository, settings: SettingsRepository, audit: AuditRepository,
                 notifier: NotificationService, client: Any, config: Config, names: NameProvider,
                 view_factory: Callable[[], discord.ui.View], gate: "PostGate",
                 conditions: ConditionsReader, state_lock: asyncio.Lock | None = None):
        """初期化。

        Args:
            posts / settings / audit: リポジトリ。
            notifier: 管理者通知。
            client: Discord クライアント。
            config: 設定。
            names: 表示名の抽選。
            view_factory: 投稿に付けるボタン付きビューを作る関数。
            gate: 投稿してよいかの判定（停止・連投・同意）。
            conditions: 今の開示の条件（投稿ごとに保存する）。
            state_lock: 開示と削除を同時に進めないためのロック（RevealService と共有する）。
        """
        self.posts, self.settings, self.audit = posts, settings, audit
        self.notifier, self.client, self.config, self.names = notifier, client, config, names
        self.view_factory = view_factory
        self.gate, self.conditions = gate, conditions
        self._lock = asyncio.Lock()
        self.state_lock = state_lock or asyncio.Lock()
        # 投稿が削除されたときに、開示チャンネルの表示を消す処理（組み立ての後に設定する）
        self.on_deleted: Callable[[int, int], Awaitable[bool]] | None = None
        # 投稿ボタンのあるメッセージが新しくなったときに呼ぶ処理（ルールの置き直し）
        self.on_posted: Callable[[], None] | None = None

    async def _resolve_reply(self, channel: Any, reply_str: str) -> Any | None:
        """返信先番号からメッセージを取得する。不正・削除済み・取得失敗は None（通常投稿になる、v1と同じ）。"""
        number = parse_number(reply_str)
        if number is None:
            return None
        row = await self.posts.get(number)
        if not row or row["deleted"] or row["state"] != 1:
            return None
        try:
            return await channel.fetch_message(int(row["message_id"]))
        except (discord.NotFound, discord.HTTPException):
            return None

    async def create(self, user_id: int, content: str, reply_str: str = "", *,
                     anon_name: str | None = None, color: discord.Color | None = None,
                     media: list[PreparedMedia] | None = None) -> PostResult:
        """匿名投稿を作成する。

        流れ: 仮採番 → Embed（番号入り）を1回で送信 → message_id 確定 → 直前メッセージのボタン除去
        → アクティブ更新 → リアクション付与。送信に失敗したら仮採番を取り消す（欠番を作らない）。

        Args:
            user_id: 投稿者（DBにのみ保存。通知・ログには出さない）。
            content: 本文（DBには保存しない）。
            reply_str: 返信先番号（任意）。
            anon_name: 表示名。省略時は names.csv から抽選。
            color: Embed の色（既定 dark_blue、管理者名前指定は gold）。
            media: 添付（再アップロードされる）。

        投稿の前に、停止・連投・同意を必ず確かめる（入口の画面を開いた後で設定が変わった場合に備える）。

        Returns:
            PostResult。
        """
        allowed = await self.gate.enter(user_id)  # よければ、この時点で1件として数える
        if not allowed.ok:
            return PostResult(False, error=allowed.kind, message=allowed.message)
        result = PostResult(False, error="send")
        try:
            async with self._lock:
                result = await self._create_locked(user_id, content, reply_str, anon_name, color, media or [])
        finally:
            if not result.ok:
                self.gate.uncount(user_id)
        if result.ok:
            self._notify_posted()
        return result

    def _notify_posted(self) -> None:
        """投稿の後の処理（ルールの置き直し）を始める。失敗しても投稿には影響しない。"""
        if self.on_posted is not None:
            try:
                self.on_posted()
            except Exception:
                log.exception("on_posted failed")

    async def _create_locked(self, user_id, content, reply_str, anon_name, color, media) -> PostResult:
        """採番から確定までを、ほかの投稿と重ならないように行う（引数は create と同じ）。"""
        channel = await get_channel_safe(self.client, self.config.post_channel_id)
        if channel is None:
            log.error("post channel unavailable")
            return PostResult(False, error="channel")
        name = anon_name or self.names.pick()
        reply_msg = await self._resolve_reply(channel, reply_str)
        cond = await self.conditions.read()  # 投稿した時点の条件を保存し、後から設定が変わっても使う
        post_id = await self.posts.allocate(user_id, name, cond.threshold, cond.weekly)

        embed = discord.Embed(description=content, color=color or discord.Color.dark_blue(),
                              timestamp=datetime.datetime.now(datetime.timezone.utc))
        embed.set_author(name=f"No.{post_id:04}  {name}")
        embed.set_footer(text="下のボタンから投稿できます")
        first_image = next((m for m in media if m.kind == "image"), None)
        if first_image:
            embed.set_image(url=f"attachment://{first_image.filename}")
        files: list[discord.File] = []
        try:
            files = [discord.File(m.path, filename=m.filename) for m in media]  # 一時ファイルが無い場合もここで失敗扱い
            kwargs: dict[str, Any] = {"embed": embed, "view": self.view_factory()}
            if files:
                kwargs["files"] = files
            sent = await (reply_msg.reply(**kwargs) if reply_msg else channel.send(**kwargs))
        except Exception as e:
            await self.posts.abort_allocation(post_id)
            log_event(log, logging.ERROR, "post send failed", post_id=post_id, error=type(e).__name__)
            if getattr(e, "status", None) == 413:
                return PostResult(False, error="too_large",
                                  message="❌ ファイルが大きすぎて、Discord に受け付けられませんでした。")
            return PostResult(False, error="send")
        finally:
            for f in files:
                f.close()
        try:
            await self.posts.confirm(post_id, sent.id)
        except Exception as e:
            log_event(log, logging.ERROR, "post confirm failed", post_id=post_id, error=type(e).__name__)
            try:
                await sent.delete()  # DBに行が無いメッセージを残さない（v1と同じ方針）
            except Exception:
                log.exception("failed to delete orphan message")
            await self.posts.abort_allocation(post_id)
            await self.notifier.notify("critical", "投稿の保存に失敗しました",
                                       f"No.{post_id:04} のDB確定に失敗したため投稿を取り消しました。",
                                       event_id=f"post-confirm-failed:{post_id}")
            return PostResult(False, error="db")

        for m in media:
            att = next((a for a in getattr(sent, "attachments", []) if a.filename == m.filename), None)
            try:
                await self.posts.add_media(post_id, m.filename, m.content_type, m.kind, m.size,
                                           getattr(att, "id", None))
            except Exception:
                log.exception("failed to record media")
        await self._detach_previous(channel, sent.id)
        await self.settings.set("last_active_message_id", str(sent.id))
        try:
            await sent.add_reaction(reaction_form(self.config.target_emoji))
        except Exception as e:  # 投稿自体は成功しているので失敗扱いにしない
            log_event(log, logging.WARNING, "add reaction failed", post_id=post_id, error=type(e).__name__)
            await self.notifier.notify(  # 同じ絵文字については、1回だけ知らせる
                "critical", "開示の絵文字を付けられませんでした",
                f"No.{post_id:04} に {self.config.target_emoji} を付けられませんでした。投稿はできています。"
                "`.env` の `TARGET_EMOJI` と、投稿チャンネルの「リアクションの追加」の権限を確かめてください。",
                event_id=f"reaction-failed:{self.config.target_emoji}")
        log_event(log, logging.INFO, "post created", post_id=post_id, media=len(media))
        return PostResult(True, post_id)

    async def post_system_message(self, embed: discord.Embed) -> bool:
        """運営からのシステムメッセージを、投稿チャンネルへ出す（匿名投稿とは別の扱い）。

        - posts に行を作らない（投稿番号を使わない・投稿者 ID を持たない）。そのため、週次の抽選・
          開示請求・週次の一覧の対象にならない。🔍 のリアクションも付けない。
        - 投稿ボタンが最下部に残るよう、直前のアクティブメッセージからボタンを外し、
          last_active_message_id を更新する。通常の投稿と同じロックの内側で行い、競合させない。

        Args:
            embed: 出す内容（作者欄・色などは呼び出し側で決める）。

        Returns:
            送れたら True。投稿チャンネルが使えない・送信に失敗したときは False。
        """
        async with self._lock:
            channel = await get_channel_safe(self.client, self.config.post_channel_id)
            if channel is None:
                return False
            try:
                sent = await channel.send(embed=embed, view=self.view_factory())
            except Exception as e:
                log_event(log, logging.ERROR, "system message send failed", error=type(e).__name__)
                return False
            await self._detach_previous(channel, sent.id)
            await self.settings.set("last_active_message_id", str(sent.id))
        self._notify_posted()
        return True

    async def _detach_previous(self, channel: Any, new_id: int) -> None:
        """直前のアクティブメッセージからボタンとフッターを除去する（失敗しても投稿は成功扱い）。"""
        last = await self.settings.get_int("last_active_message_id", 0)
        if not last or last == new_id:
            return
        try:
            old = await channel.fetch_message(last)
            if old.embeds:
                emb = old.embeds[0].copy()
                emb.set_footer(text=None)
                await old.edit(view=None, embed=emb)
        except discord.NotFound:
            pass
        except Exception as e:
            log_event(log, logging.WARNING, "detach previous failed", error=type(e).__name__)

    async def delete_own(self, user_id: int, post_number: str) -> Outcome:
        """投稿者本人による削除。メッセージは残し、本文・画像・添付を置き換える（v1と同じ文言）。

        すでに開示されていた投稿では、開示チャンネルの表示も消す。
        """
        number = parse_number(post_number)
        if number is None:
            return Outcome(False, "❌ 番号は数字で入力してください。")
        row = await self.posts.get(number)
        if not row:
            return Outcome(False, "❌ その番号の投稿データが存在しません。")
        author = author_of(row)
        if author is None:
            return Outcome(False, f"⚠️ No.{number:04} は、投稿者の ID を消した後なので、本人かどうかを確かめられません。"
                                  "消したいときは、通報から管理者にお知らせください。")
        if author != user_id:
            return Outcome(False, "❌ 他人の投稿は削除できません。")
        if row["deleted"]:
            return Outcome(False, "⚠️ その投稿は既に削除されています。")
        ok, note = await self._delete(row["post_id"], "📝 *この投稿は投稿者によって削除されました*")
        if not ok:
            return Outcome(False, "❌ エラーが発生しました。しばらく経ってから再試行してください。")
        return Outcome(True, f"✅ No.{number:04} の投稿を削除しました。{note}")

    async def erase_own(self, user_id: int, post_id: int) -> bool:
        """本人のデータの削除のために、投稿を1件、削除表示にする。すでに削除済みなら何もしない。

        Args:
            user_id: 本人。
            post_id: 投稿番号。

        Returns:
            Discord 上の表示まで消せていれば True。
        """
        row = await self.posts.get(post_id)
        if row is None or author_of(row) != user_id:
            return False
        if row["deleted"]:
            return True
        return (await self._delete(post_id, "📝 *この投稿は投稿者によって削除されました*"))[0]

    async def delete_by_admin(self, actor_id: int, post_id: int, reason: str) -> Outcome:
        """管理者（通報対応）による削除。理由は監査ログに記録する（本文は記録しない）。"""
        row = await self.posts.get(post_id)
        if not row:
            return Outcome(False, "❌ その番号の投稿は存在しません。")
        if row["deleted"]:
            return Outcome(False, "⚠️ その投稿は既に削除されています。")
        ok, note = await self._delete(post_id, "📝 *この投稿は管理者によって削除されました*")
        if not ok:
            return Outcome(False, "❌ エラーが発生しました。")
        await self.audit.log(actor_id, "post.delete.admin", f"No.{post_id:04}", "ok", reason[:200])
        return Outcome(True, f"✅ No.{post_id:04} を削除しました。{note}")

    async def _delete(self, post_id: int, text: str) -> tuple[bool, str]:
        """投稿を削除表示にし、開示チャンネルに出ていればその中身も消す。

        開示と同じロックの内側で行い、「削除の途中で開示される」ことを防ぐ。

        Args:
            post_id: 投稿番号。
            text: 本文の代わりに出す文。

        Returns:
            （投稿を消せたか, 本人や管理者に伝える補足）。
        """
        async with self.state_lock:
            row = await self.posts.get(post_id)
            if row is None or await self._mask_message(row, text):
                return False, ""
            await self.posts.mark_deleted(post_id)
            if self.on_deleted is None or await self.on_deleted(post_id, int(row["message_id"])):
                return True, ""
        await self.notifier.notify(
            "critical", "開示の表示を消せませんでした",
            f"No.{post_id:04} は削除されましたが、開示チャンネルの表示を消せませんでした。手動で削除してください。",
            event_id=f"reveal-erase-failed:{post_id}")
        return True, "ただし、開示チャンネルの表示を消せなかったため、管理者に知らせました。"

    async def _mask_message(self, row, text: str) -> str | None:
        """元メッセージの Embed を差し替え、添付と画像を除去する。失敗時はエラー種別を返す。"""
        try:
            channel = await get_channel_safe(self.client, self.config.post_channel_id)
            if channel is None:
                return "channel"
            msg = await channel.fetch_message(int(row["message_id"]))
            if msg.embeds:
                emb = msg.embeds[0].copy()
                emb.description = text
                emb.color = discord.Color.light_gray()
                emb.set_image(url=None)
                if emb.fields:  # フィールドが無い Embed に clear_fields() すると to_dict() が変わるため、あるときだけ消す
                    emb.clear_fields()  # 以前の版の川柳検出が足した欄に、本文の一部が残らないようにする
                await msg.edit(embed=emb, attachments=[])
        except discord.NotFound:
            return None  # 既にメッセージが無い場合も削除済みとして扱う（v1と同じ）
        except Exception as e:
            log_event(log, logging.ERROR, "mask message failed", error=type(e).__name__)
            return type(e).__name__
        return None
