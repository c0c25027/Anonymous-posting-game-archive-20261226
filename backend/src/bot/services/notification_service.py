"""管理者専用DM通知。キュー投入と配信を分離し、失敗が本体処理へ波及しないようにする。"""
from __future__ import annotations

import asyncio
import logging
import uuid
from typing import Any

from ..database.repositories import AdminRepository, NotificationRepository
from ..utils.logging_setup import log_event

log = logging.getLogger(__name__)
MAX_ATTEMPTS = 6
KINDS = ("critical", "optional")


def backoff_seconds(attempts: int) -> float:
    """再試行までの待ち時間（秒）。30秒から倍々で最大1時間。

    Args:
        attempts: これまでの試行回数（0始まり）。
    """
    return min(30.0 * (2 ** attempts), 3600.0)


class NotificationService:
    """通知の投入（enqueue）と配信（send_due）。宛先は常に admins テーブルのみ。"""

    def __init__(self, admins: AdminRepository, queue: NotificationRepository, client: Any):
        """初期化。

        Args:
            admins: 管理者リポジトリ（宛先と通知設定の取得元）。
            queue: 通知キュー。
            client: fetch_user() を持つ Discord クライアント。
        """
        self.admins, self.queue, self.client = admins, queue, client
        self._send_lock = asyncio.Lock()  # 配信ループと /admin_test 等の同時実行による二重送信を防ぐ

    async def notify(self, kind: str, title: str, body: str, event_id: str | None = None) -> int:
        """通知をキューに追加する。例外は送出しない（本体処理を止めないため）。

        内容は必要最小限（投稿No・件数など）にすること。投稿本文・投稿者ID・通報者IDは
        呼び出し側で含めない。

        Args:
            kind: 'critical' か 'optional'。
            title: 見出し。
            body: 本文。
            event_id: 重複防止キー。同じ event_id・宛先の組は1回しか送らない。省略時は新規採番。

        Returns:
            新規に追加された宛先の数（失敗時は 0）。
        """
        if kind not in KINDS:
            kind = "critical"
        try:
            event_id = event_id or uuid.uuid4().hex
            added = 0
            for uid in await self.admins.recipients(kind):
                if await self.queue.enqueue(event_id, kind, uid, title, body):
                    added += 1
            return added
        except Exception:
            log.exception("notification enqueue failed")
            return 0

    async def notify_user(self, user_id: int, title: str, body: str, event_id: str | None = None) -> bool:
        """特定の管理者へテスト通知などを投入する（宛先が管理者でなければ拒否）。"""
        try:
            if await self.admins.get(user_id) is None:
                return False
            return await self.queue.enqueue(event_id or uuid.uuid4().hex, "critical", user_id, title, body)
        except Exception:
            log.exception("notification enqueue failed")
            return False

    async def send_due(self, limit: int = 20) -> int:
        """送信時刻が来た通知を配信する。個々の失敗は記録して再試行に回す。

        Returns:
            送信に成功した件数。
        """
        sent = 0
        async with self._send_lock:
            for row in await self.queue.due(limit):
                try:
                    user = await self.client.fetch_user(int(row["recipient_id"]))
                    await user.send(f"**{row['title']}**\n{row['body']}"[:1900])
                except Exception as e:  # DM拒否・ネットワーク・ユーザー不在など。種別のみ記録
                    attempts = row["attempts"] + 1
                    give_up = attempts >= MAX_ATTEMPTS
                    await self.queue.mark_retry(row["id"], backoff_seconds(row["attempts"]),
                                                type(e).__name__, give_up)
                    log_event(log, logging.WARNING, "notification delivery failed",
                              id=row["id"], error=type(e).__name__, give_up=give_up)
                else:
                    await self.queue.mark_sent(row["id"])
                    sent += 1
        return sent
