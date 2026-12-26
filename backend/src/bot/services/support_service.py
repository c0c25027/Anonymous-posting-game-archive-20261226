"""サポートの質問と、管理者の回答。

匿名性・保存の方針:
    - 質問文・回答は、投稿の本文とは別の種類のデータとして保存します（FAQ に載せる、再送のため）。
      利用者へは、ユーザーマニュアルで伝えます。
    - 質問者の ID は、非公開の回答を DM で送るためだけに保存し、回答を送り終えたら破棄（NULL）します。
    - 管理者へ届く質問は、チケット番号と質問文だけです（質問者の ID・名前を含めません）。
    - 全体公開の回答は、運営のシステムメッセージとして出します（Bot の投稿・投稿番号なし・開示の対象外）。
      回答した管理者の名前も出しません。
"""
from __future__ import annotations

import asyncio
import datetime
import logging
import time
from dataclasses import dataclass
from typing import Any, Awaitable, Callable

import discord

from ..config import Config
from ..database.repositories import AdminRepository, AuditRepository, SupportRepository
from ..utils.logging_setup import log_event
from .admin_service import AdminService
from .common import Outcome, split_text
from .notification_service import NotificationService
from .post_service import PostService

log = logging.getLogger(__name__)

QUESTION_MAX = 1000
ANSWER_MAX = 1500
ASK_COOLDOWN_SECONDS = 600.0          # 直近の送信から 10 分は、続けて送れない（メモリ上だけで管理）
SEND_ATTEMPTS = 3
RETRY_DELAYS = (5.0, 15.0)
VISIBILITIES = ("private", "public")


@dataclass(frozen=True)
class AskResult:
    """質問の受付結果。status: ok / empty / too_long / cooldown / open_exists / error。"""

    status: str
    message: str
    ticket_no: int | None = None


class SupportService:
    """質問の受付・管理者への連絡・回答の配信・全体公開・FAQ の登録。"""

    def __init__(self, repo: SupportRepository, admins: AdminRepository, audit: AuditRepository,
                 admin: AdminService, notifier: NotificationService, client: Any, post: Callable[[], PostService],
                 config: Config, answer_view_factory: Callable[[int], Any],
                 sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
                 monotonic: Callable[[], float] = time.monotonic) -> None:
        """初期化。

        Args:
            repo: サポートのリポジトリ。
            admins: 管理者リポジトリ（質問の宛先）。
            audit: 監査ログ（回答・閉じる操作。質問者 ID は書かない）。
            admin: 権限の判定。
            notifier: 管理者通知（番号だけを書く）。
            client: fetch_user() を持つ Discord クライアント。
            post: PostService を返す関数（組み立ての順序の都合で、あとから解決する）。
            config: 設定。
            answer_view_factory: チケット番号から、管理者 DM に付ける「回答する」ボタンのビューを作る関数。
            sleep: 再試行の待ち時間を作る関数（テストで差し替える）。
            monotonic: 単調増加の時計（クールダウンの判定。テストで差し替える）。
        """
        self.repo, self.admins, self.audit, self.admin = repo, admins, audit, admin
        self.notifier, self.client, self._post, self.config = notifier, client, post, config
        self._view_factory, self._sleep, self._mono = answer_view_factory, sleep, monotonic
        self._last_ask: dict[int, float] = {}   # 質問者→直近の送信の時刻。DB には残さない

    # ---- 質問 ------------------------------------------------------------

    async def ask(self, user_id: int, question: str) -> AskResult:
        """質問を受け付け、管理者へ連絡する。

        Args:
            user_id: 質問者（チケットに保存する。管理者への連絡・ログには出さない）。
            question: 質問文。

        Returns:
            受付結果。ok のときだけチケットを作っている。
        """
        text = (question or "").strip()
        if not text:
            return AskResult("empty", "❌ 質問を入力してください。")
        if len(text) > QUESTION_MAX:
            return AskResult("too_long", f"❌ 質問は {QUESTION_MAX} 文字以内で入力してください。")
        if await self.repo.has_open(user_id):  # 待っても解決しないので、クールダウンより先に伝える
            return AskResult("open_exists", "⚠️ 回答待ちの質問があります。回答が届くまで、新しい質問は送れません。")
        now = self._mono()
        self._prune(now)
        last = self._last_ask.get(user_id)
        if last is not None and now - last < ASK_COOLDOWN_SECONDS:
            minutes = int((ASK_COOLDOWN_SECONDS - (now - last)) // 60) + 1
            return AskResult("cooldown", f"⚠️ 続けて質問を送るには、あと {minutes} 分ほどお待ちください。")
        try:
            ticket_no = await self.repo.create(user_id, text)
        except Exception as e:
            log_event(log, logging.ERROR, "support ticket create failed", error=type(e).__name__)
            return AskResult("error", "❌ 質問を受け付けられませんでした。しばらく経ってからお試しください。")
        if ticket_no is None:
            return AskResult("open_exists", "⚠️ 回答待ちの質問があります。回答が届くまで、新しい質問は送れません。")
        self._last_ask[user_id] = now
        delivered = await self._tell_admins(ticket_no, text)
        if not delivered:  # 誰にも届かなければ、番号だけをキューへ。チケットは未回答のまま残る
            await self.notifier.notify("critical", "サポートの質問があります",
                                       f"チケット #{ticket_no} が未回答です。`/support_list` で確認できます。",
                                       event_id=f"support-new:{ticket_no}")
        log_event(log, logging.INFO, "support ticket created", ticket_no=ticket_no, delivered=delivered)
        return AskResult("ok", f"✅ 質問を送りました（受付番号 #{ticket_no}）。回答は、DM（非公開の場合）か、"
                               "投稿チャンネルの運営のメッセージ（全体公開の場合）でお知らせします。"
                               "DM を閉じているときは、「ユーザーマニュアル」ボタンを押すと受け取れます。", ticket_no)

    def _prune(self, now: float) -> None:
        """クールダウンの期限が過ぎた記録を捨てる（メモリを増やさない）。"""
        for uid in [u for u, t in self._last_ask.items() if now - t >= ASK_COOLDOWN_SECONDS]:
            del self._last_ask[uid]

    async def _tell_admins(self, ticket_no: int, question: str) -> int:
        """管理者へ、チケット番号と質問文だけを DM で送る（質問者の ID・名前は含めない）。

        Returns:
            届いた管理者の人数。
        """
        sent = 0
        text = f"📮 **サポートの質問 #{ticket_no}**\n{question}\n\n（質問者は表示されません。下のボタンから回答できます）"
        for uid in await self.admins.recipients("critical"):
            if await self._dm(uid, text, view=self._view_factory(ticket_no)):
                sent += 1
        return sent

    async def _dm(self, user_id: int, text: str, view: Any = None) -> bool:
        """DM を最大 3 回まで試して送る。失敗しても例外は出さない（型名だけを記録）。"""
        none = discord.AllowedMentions.none()
        for attempt in range(SEND_ATTEMPTS):
            try:
                user = await self.client.fetch_user(user_id)
                kwargs: dict[str, Any] = {"allowed_mentions": none}
                if view is not None:
                    kwargs["view"] = view
                await user.send(text, **kwargs)
                return True
            except Exception as e:
                log_event(log, logging.WARNING, "support dm failed", error=type(e).__name__, attempt=attempt + 1)
                if attempt < SEND_ATTEMPTS - 1:
                    await self._sleep(RETRY_DELAYS[min(attempt, len(RETRY_DELAYS) - 1)])
        return False

    async def undelivered_for(self, user_id: int) -> tuple[list[str], list[int]]:
        """DM で届かなかった回答を、本人にだけ見せる文にします。

        Args:
            user_id: 「ユーザーマニュアル」を押した人です。

        Returns:
            (見せる文, チケット番号)です。見せ終えたら mark_delivered() を呼びます。
        """
        rows = await self.repo.undelivered_for(user_id)
        pages = [chunk for r in rows for chunk in split_text(
            f"📮 **運営からの回答**（質問 #{r['ticket_no']}）\n\n**質問**\n{r['question']}\n\n**回答**\n{r['answer']}")]
        return pages, [int(r["ticket_no"]) for r in rows]

    async def mark_delivered(self, ticket_nos: list[int]) -> None:
        """見せ終えた回答から、質問者の ID を消します。"""
        for no in ticket_nos:
            await self.repo.clear_asker(no)

    # ---- 回答 ------------------------------------------------------------

    async def answer(self, actor_id: int, ticket_no: int, answer: str, visibility: str,
                     public_question: str | None = None) -> Outcome:
        """管理者の回答を登録して、質問者へ届ける。先に回答した 1 人だけが成功する。

        Args:
            actor_id: 回答する管理者。
            ticket_no: チケット番号。
            answer: 回答文。
            visibility: 'private'（質問者へ DM）または 'public'（全体公開・FAQ に登録）。
            public_question: 全体公開で見せる質問文（管理者が直したもの）。省略時は元の質問。

        Returns:
            結果。メッセージは、回答した管理者だけに見せる。
        """
        if not await self.admin.check(actor_id, "admin", "support.answer"):
            return Outcome(False, "❌ 管理者のみ実行できます。")
        text = (answer or "").strip()
        if not text:
            return Outcome(False, "❌ 回答を入力してください。")
        if len(text) > ANSWER_MAX or visibility not in VISIBILITIES:
            return Outcome(False, f"❌ 回答は {ANSWER_MAX} 文字以内で、公開範囲を選んでください。")
        pq = (public_question or "").strip() or None
        if pq and len(pq) > QUESTION_MAX:
            return Outcome(False, f"❌ 公開用の質問は {QUESTION_MAX} 文字以内にしてください。")
        if not await self.repo.claim_answer(ticket_no, text, visibility, pq):
            return Outcome(False, "⚠️ このチケットは、すでに回答済みか、閉じられています。")
        await self.audit.log(actor_id, "support.answer", f"#{ticket_no}", "ok", visibility)
        return await self._deliver(ticket_no)

    async def publish(self, actor_id: int, ticket_no: int) -> Outcome:
        """届かなかった回答を、全体公開に切り替えて出す。

        Args:
            actor_id: 実行する管理者。
            ticket_no: チケット番号（回答済みで、質問者へまだ届いていないもの）。
        """
        if not await self.admin.check(actor_id, "admin", "support.publish"):
            return Outcome(False, "❌ 管理者のみ実行できます。")
        if not await self.repo.switch_to_public(ticket_no):
            return Outcome(False, "⚠️ 切り替えられるチケットではありません（`/support_list` の「届いていない回答」を確認してください）。")
        await self.audit.log(actor_id, "support.publish", f"#{ticket_no}", "ok")
        return await self._deliver(ticket_no)

    async def close(self, actor_id: int, ticket_no: int) -> Outcome:
        """回答せずにチケットを閉じる（質問者の ID も破棄する）。"""
        if not await self.admin.check(actor_id, "admin", "support.close"):
            return Outcome(False, "❌ 管理者のみ実行できます。")
        if not await self.repo.close(ticket_no):
            return Outcome(False, "⚠️ 閉じられるチケットではありません。")
        await self.audit.log(actor_id, "support.close", f"#{ticket_no}", "ok")
        return Outcome(True, f"✅ チケット #{ticket_no} を閉じました。")

    async def _deliver(self, ticket_no: int) -> Outcome:
        """公開範囲に応じて、回答を質問者へ DM で届ける、または運営のメッセージとして出す。"""
        row = await self.repo.get(ticket_no)
        assert row is not None
        if row["visibility"] == "public":
            return await self._publish_public(row)
        return await self._deliver_private(row)

    async def _deliver_private(self, row: Any) -> Outcome:
        """質問者へ回答を DM で送る（最大 3 回）。届いたら質問者 ID を破棄する。"""
        no = row["ticket_no"]
        body = (f"📮 **運営からの回答**（質問 #{no}）\n\n**質問**\n{row['question']}\n\n**回答**\n{row['answer']}")
        ok = True
        for chunk in split_text(body):
            if not await self._dm(int(row["asker_id"]), chunk):
                ok = False
                break
        if not ok:
            await self.notifier.notify(
                "critical", "サポートの回答を DM で届けられませんでした",
                f"チケット #{no} の回答を、質問者へ DM で届けられませんでした（DM が閉じている可能性があります）。"
                "質問者が「ユーザーマニュアル」ボタンを押すと、そこで受け取れます。"
                f"全体公開に切り替えるには `/support_publish {no}`、閉じるには `/support_close {no}` を使ってください。",
                event_id=f"support-dm-failed:{no}")
            return Outcome(False, f"⚠️ 回答は登録しましたが、質問者へ DM で届けられませんでした。"
                                  f"全体公開にするには `/support_publish {no}` を実行してください。")
        await self.repo.clear_asker(no)
        return Outcome(True, f"✅ チケット #{no} の回答を、質問者へ DM で送りました。")

    async def _publish_public(self, row: Any) -> Outcome:
        """運営のシステムメッセージとして出し、FAQ に登録する。質問者へは結果を DM で知らせる（できる範囲で）。"""
        no = row["ticket_no"]
        question = row["public_question"] or row["question"]
        embed = discord.Embed(description=f"**Q. {question}**\n\nA. {row['answer']}", color=discord.Color.gold(),
                              timestamp=datetime.datetime.now(datetime.timezone.utc))
        embed.set_author(name="運営")
        embed.set_footer(text="下のボタンから投稿できます")
        if not await self._post().post_system_message(embed):
            await self.notifier.notify(
                "critical", "サポートの回答を公開できませんでした",
                f"チケット #{no} の回答を、投稿チャンネルへ出せませんでした。`/support_publish {no}` でやり直せます。",
                event_id=f"support-public-failed:{no}")
            return Outcome(False, f"⚠️ 回答は登録しましたが、投稿チャンネルへ出せませんでした。"
                                  f"`/support_publish {no}` でやり直してください。")
        try:
            await self.repo.add_faq(question, row["answer"])
        except Exception as e:
            log_event(log, logging.ERROR, "faq add failed", error=type(e).__name__)
        await self._dm(int(row["asker_id"]), f"📮 質問 #{no} への回答を、投稿チャンネルで全体に公開しました。")
        await self.repo.clear_asker(no)
        return Outcome(True, f"✅ チケット #{no} の回答を、運営のメッセージとして公開し、FAQ に登録しました。")
