"""週次の投稿一覧を、管理者へ DM で送る。

週次ランダム開示の直後に、直前の週次実行から今回までの投稿の一覧（投稿番号・返信先・本文・画像の有無）を、
設定が ON の管理者へ送ります。

匿名性の方針:
    - 投稿者 ID・表示名・分単位の時刻は、一覧に含めません（日付まで）。
    - 本文は DB・ログ・通知キューに保存しません。Discord から取得してメモリ上だけで組み立て、
      DM で直接送ります（通知キューを通しません）。永続化するのは、ジョブの状態
      （期間・対象の投稿番号・送信済みの宛先）だけです。
    - 失敗の知らせは通知キューに入れますが、期間と件数だけを書き、本文は含めません。
    - 一覧の送信は、週次開示の結果に影響しません（失敗しても握って記録します）。
"""
from __future__ import annotations

import asyncio
import datetime
import io
import json
import logging
from typing import Any, Awaitable, Callable

import discord

from ..database.repositories import AdminRepository, JobRepository, PostRepository
from ..utils.logging_setup import log_event
from ..utils.timeutil import now_utc, to_jst
from .common import CHUNK_CHARS, split_text  # noqa: F401  (他のモジュールからの参照を保つ)
from .notification_service import NotificationService
from .post_content import ContentStatus, PostContent, PostContentFetcher

log = logging.getLogger(__name__)

JOB_TYPE = "weekly_digest"
DEFAULT_PERIOD_DAYS = 7
MAX_MESSAGES = 6              # これを超えたらテキストファイルにする
SEND_ATTEMPTS = 3
RETRY_DELAYS = (30.0, 120.0)  # 失敗の後、取得し直して再試行するまでの秒数

_FAILURE_LABEL = {
    ContentStatus.NOT_FOUND: "本文を取得できませんでした（Discord 上に見つかりません）",
    ContentStatus.FORBIDDEN: "本文を取得できませんでした（Bot に権限がありません）",
    ContentStatus.ERROR: "本文を取得できませんでした（通信エラー）",
}


def format_entry(post_id: int, ts: float, content: PostContent) -> str | None:
    """投稿 1 件ぶんの一覧の文を作る。

    Args:
        post_id: 投稿番号。
        ts: 投稿の時刻（UNIX 秒）。日付（月/日）だけを使い、時刻は出さない。
        content: 取得した内容。

    Returns:
        一覧に載せる文。取得の直前に削除されていた（DELETED）ときは None（一覧に載せない）。
    """
    if content.status is ContentStatus.DELETED:
        return None
    head = f"【No.{post_id:04}】{to_jst(datetime.datetime.fromtimestamp(ts, datetime.timezone.utc)):%m/%d}"
    if not content.ok:
        return f"{head}\n{_FAILURE_LABEL.get(content.status, _FAILURE_LABEL[ContentStatus.ERROR])}"
    marks = []
    if content.reply_to is not None:
        marks.append(f"↩ No.{content.reply_to:04} への返信")
    if content.has_media:
        marks.append("🖼 画像・メディアあり")
    if marks:
        head += " " + " / ".join(marks)
    return f"{head}\n{content.text or '（本文なし）'}"


class DigestService:
    """週次の投稿一覧の作成と送信。"""

    def __init__(self, posts: PostRepository, jobs: JobRepository, admins: AdminRepository,
                 content: PostContentFetcher, notifier: NotificationService, client: Any,
                 sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
                 clock: Callable[[], datetime.datetime] = now_utc) -> None:
        """初期化。

        Args:
            posts: 投稿リポジトリ（対象の投稿番号の取得）。
            jobs: ジョブ記録（冪等性・再開）。
            admins: 管理者リポジトリ（宛先）。
            content: 本文の取得。
            notifier: 管理者通知（失敗の知らせ。本文は含めない）。
            client: fetch_user() を持つ Discord クライアント。
            sleep: 再試行の待ち時間を作る関数（テストで差し替える）。
            clock: 現在時刻。
        """
        self.posts, self.jobs, self.admins = posts, jobs, admins
        self.content, self.notifier, self.client = content, notifier, client
        self._sleep, self._clock = sleep, clock
        self._tasks: set[asyncio.Task] = set()

    # ---- 起動 ------------------------------------------------------------

    def schedule(self, key: str, until_ts: float) -> None:
        """一覧の送信を、バックグラウンドで始める。呼び出し元（週次開示）は待たず、例外も受けない。

        Args:
            key: 週次ジョブのキー（JST・分単位）。一覧のジョブの冪等キーにも使う。
            until_ts: 期間の終わり（UNIX 秒）。週次の抽選に使った時刻と同じ値を渡す。
        """
        task = asyncio.get_running_loop().create_task(self._safe_run(key, until_ts))
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)

    async def drain(self) -> None:
        """バックグラウンドの送信がすべて終わるまで待つ（テスト・終了処理用）。"""
        while self._tasks:
            await asyncio.gather(*list(self._tasks), return_exceptions=True)

    async def _safe_run(self, key: str, until_ts: float) -> None:
        """run() を呼び、例外は握って型名だけを記録する（週次開示・定期処理を止めない）。"""
        try:
            await self.run(key, until_ts)
        except Exception as e:
            log_event(log, logging.ERROR, "weekly digest failed", error=type(e).__name__)

    # ---- 本体 ------------------------------------------------------------

    async def run(self, key: str, until_ts: float) -> str:
        """一覧を作って送る。

        Args:
            key: 週次ジョブのキー。
            until_ts: 期間の終わり。

        Returns:
            'duplicate'（すでに実行済み）/ 'done' / 'failed'。
        """
        job_id = await self.jobs.try_start(JOB_TYPE, key)
        if job_id is None:
            return "duplicate"
        prev = await self.jobs.previous_started_at("weekly_reveal", key)
        since = prev if prev is not None else until_ts - DEFAULT_PERIOD_DAYS * 86400
        rows = await self.posts.digest_candidates(since, until_ts)
        ids = [int(r["post_id"]) for r in rows]
        stamps = {int(r["post_id"]): float(r["timestamp"]) for r in rows}
        # 期間と対象の投稿番号だけを保存する（本文は保存しない）。再開時はこの一覧を使う
        await self.jobs.set_selected(job_id, {"since": since, "until": until_ts, "ids": ids})
        return await self._deliver(job_id, key, since, until_ts, ids, stamps, sent=[])

    async def resume_incomplete(self) -> int:
        """起動時: 途中で止まった一覧の送信を、保存済みの期間・対象で再開する。

        Returns:
            再開または終了処理をしたジョブ数。
        """
        n = 0
        for job in await self.jobs.running(JOB_TYPE):
            n += 1
            if job["selected_json"] is None:
                await self.jobs.finish(job["id"], "failed", "interrupted before selection")
                await self._notify_failure(job["job_key"], None, None, None)
                continue
            sel = json.loads(job["selected_json"])
            ids = [int(i) for i in sel["ids"]]
            sent = [int(u) for u in json.loads(job["result"] or "{}").get("sent", [])]
            stamps = await self._stamps(ids)
            await self._deliver(job["id"], job["job_key"], float(sel["since"]), float(sel["until"]),
                                ids, stamps, sent=sent)
        return n

    async def _stamps(self, ids: list[int]) -> dict[int, float]:
        """投稿番号ごとの投稿時刻を取得する（再開時、日付を出すため）。"""
        out: dict[int, float] = {}
        for pid in ids:
            row = await self.posts.get(pid)
            if row is not None:
                out[pid] = float(row["timestamp"])
        return out

    async def _deliver(self, job_id: int, key: str, since: float, until: float, ids: list[int],
                       stamps: dict[int, float], sent: list[int]) -> str:
        """宛先へ送る。失敗した宛先は、本文を取得し直して最大 3 回まで試す。

        Args:
            job_id: ジョブ ID。
            key: ジョブのキー。
            since: 期間の開始。
            until: 期間の終了。
            ids: 対象の投稿番号。
            stamps: 投稿番号ごとの投稿時刻。
            sent: すでに送った宛先（再開時）。

        Returns:
            'done'（全員に送れた、または宛先がいない）/ 'failed'。
        """
        recipients = await self.admins.digest_recipients()
        pending = [u for u in recipients if u not in sent]
        for attempt in range(SEND_ATTEMPTS):
            if not pending:
                break
            if attempt:
                await self._sleep(RETRY_DELAYS[min(attempt - 1, len(RETRY_DELAYS) - 1)])
            messages, attachment = await self._build(key, since, until, ids, stamps)  # 毎回取得し直す
            still: list[int] = []
            for uid in pending:
                if await self._send(uid, messages, attachment):
                    sent.append(uid)
                    await self.jobs.set_progress(job_id, json.dumps({"sent": sent}))
                else:
                    still.append(uid)
            pending = still
        status = "done" if not pending else "failed"
        await self.jobs.finish(job_id, status, json.dumps(
            {"sent": sent, "failed": len(pending), "posts": len(ids)}))
        log_event(log, logging.INFO, "weekly digest finished", status=status, posts=len(ids),
                  sent=len(sent), failed=len(pending))
        if pending:
            await self._notify_failure(key, since, until, len(ids))
        return status

    async def _build(self, key: str, since: float, until: float, ids: list[int],
                     stamps: dict[int, float]) -> tuple[list[str], tuple[str, bytes] | None]:
        """本文を取得して、送る内容を組み立てる（メモリ上だけ）。

        Returns:
            （DM に送る文のリスト, 添付する（ファイル名, 内容）。添付しないときは None）。
            添付するときの文のリストは、案内の 1 通だけになる。
        """
        entries: list[str] = []
        async for pid, content in self.content.fetch_many(ids):
            entry = format_entry(pid, stamps.get(pid, since), content)
            if entry is not None:
                entries.append(entry)
        fmt = lambda t: f"{to_jst(datetime.datetime.fromtimestamp(t, datetime.timezone.utc)):%m/%d}"  # noqa: E731
        head = f"📋 週次の投稿一覧（{fmt(since)}〜{fmt(until)}・{len(entries)}件）"
        if not entries:
            return [f"{head}\n対象の投稿はありませんでした。"], None
        chunks = split_text(head + "\n\n" + "\n\n".join(entries))
        if len(chunks) > MAX_MESSAGES:
            body = f"{head}\n\n" + "\n\n".join(entries)
            name = f"weekly-digest-{key.replace(':', '')}.txt"
            return [f"{head}\n件数が多いため、テキストファイルで送ります。"], (name, body.encode("utf-8"))
        return chunks, None

    async def _send(self, user_id: int, messages: list[str], attachment: tuple[str, bytes] | None) -> bool:
        """1 人の管理者へ DM を送る。失敗しても例外は出さず False を返す（型名だけを記録）。

        Args:
            user_id: 宛先の管理者。
            messages: DM に送る文。
            attachment: 添付するファイル（名前, 内容）。

        Returns:
            すべて送れたら True。
        """
        none = discord.AllowedMentions.none()
        try:
            user = await self.client.fetch_user(user_id)
            for i, text in enumerate(messages):
                if attachment is not None and i == len(messages) - 1:
                    await user.send(text, allowed_mentions=none,
                                    file=discord.File(io.BytesIO(attachment[1]), filename=attachment[0]))
                else:
                    await user.send(text, allowed_mentions=none)
            return True
        except Exception as e:  # DM 拒否・通信エラーなど。宛先と本文は記録しない
            log_event(log, logging.WARNING, "weekly digest delivery failed", error=type(e).__name__)
            return False

    async def _notify_failure(self, key: str, since: float | None, until: float | None,
                              count: int | None) -> None:
        """一覧を送れなかったことを、管理者へ重要通知する。期間と件数だけを書き、本文は含めない。"""
        if since is None or until is None:
            detail = "対象を決める前に中断されました。"
        else:
            fmt = lambda t: f"{to_jst(datetime.datetime.fromtimestamp(t, datetime.timezone.utc)):%m/%d}"  # noqa: E731
            detail = f"期間 {fmt(since)}〜{fmt(until)}・{count}件の一覧を、一部の管理者へ送れませんでした。"
        await self.notifier.notify("critical", "週次の投稿一覧を送れませんでした",
                                   f"{key} JST の分: {detail}（DM を受け取れる設定か確認してください）",
                                   event_id=f"digest-failed:{key}")
