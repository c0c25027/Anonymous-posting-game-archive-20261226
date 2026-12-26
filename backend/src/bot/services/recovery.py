"""起動時の照合。送信と確定の間で止まった処理を検出し、復旧または管理者へ通知する。"""
from __future__ import annotations

import logging
from dataclasses import dataclass
from typing import Any

from ..config import Config
from ..database.connection import Database
from ..database.repositories import PostRepository
from .common import get_channel_safe
from .notification_service import NotificationService
from .weekly_service import WeeklyService

log = logging.getLogger(__name__)


@dataclass
class RecoveryReport:
    """起動時照合の結果。"""

    pending_adopted: int = 0
    pending_dropped: int = 0
    stuck_revealing: int = 0
    weekly_resumed: int = 0
    integrity_ok: bool = True


class RecoveryService:
    """未完了の投稿・開示・週次ジョブ・DB整合性を確認する。"""

    def __init__(self, db: Database, posts: PostRepository, notifier: NotificationService,
                 weekly: WeeklyService, client: Any, config: Config, digest: Any = None):
        """初期化。digest は週次の投稿一覧（DigestService）。指定すると、途中の送信も再開する。"""
        self.db, self.posts, self.notifier = db, posts, notifier
        self.weekly, self.client, self.config = weekly, client, config
        self.digest = digest

    async def run(self) -> RecoveryReport:
        """照合を実行する。個々の失敗は握りつぶさずログに残し、残りの照合は続ける。"""
        report = RecoveryReport()
        report.integrity_ok = await self.db.integrity_ok()
        if not report.integrity_ok:
            await self.notifier.notify("critical", "DB整合性エラー",
                                       "PRAGMA integrity_check が ok ではありません。直近のバックアップからの復旧を検討してください。",
                                       event_id="integrity-failed")
        await self._reconcile_pending(report)
        stuck = await self.posts.stuck_revealing()
        report.stuck_revealing = len(stuck)
        if stuck:
            nos = ", ".join(f"No.{r['post_id']:04}" for r in stuck)
            await self.notifier.notify(
                "critical", "開示処理が中断された投稿があります",
                f"{nos} は開示の途中で停止した可能性があります。開示チャンネルを確認し、`/reveal_recover` で"
                "「開示済みにする」か「やり直す」を選んでください。",
                event_id="stuck-reveal:" + ",".join(str(r["post_id"]) for r in stuck))
        try:
            report.weekly_resumed = await self.weekly.resume_incomplete()
        except Exception:
            log.exception("weekly resume failed")
        if self.digest is not None:
            try:
                await self.digest.resume_incomplete()
            except Exception:
                log.exception("weekly digest resume failed")
        return report

    async def _reconcile_pending(self, report: RecoveryReport) -> None:
        """仮採番のまま残った行を処理する。

        投稿チャンネルの直近のメッセージから「No.XXXX」の Embed を探し、見つかれば確定、
        見つからなければ仮行を取り消す（送信前に停止したと判断）。
        """
        pending = await self.posts.pending_allocations()
        if not pending:
            return
        # 番号 → (メッセージID, 作成時刻)。履歴の並び順に依存せず、各番号で作成時刻が最も新しいものを使う
        found: dict[int, tuple[int, float]] = {}
        me = getattr(self.client, "user", None)
        channel = await get_channel_safe(self.client, self.config.post_channel_id)
        if channel is not None:
            try:
                async for m in channel.history(limit=100):
                    if me is None or m.author.id != me.id:
                        continue  # Bot が送ったメッセージだけが対象
                    for e in m.embeds:
                        name = e.author.name if e.author else ""
                        if name.startswith("No.") and name[3:7].isdigit():
                            num, ts = int(name[3:7]), m.created_at.timestamp()
                            if num not in found or ts > found[num][1]:
                                found[num] = (m.id, ts)
            except Exception:
                log.exception("history scan failed")
        for r in pending:
            pid = r["post_id"]
            hit = found.get(pid)
            # 仮採番より前に作られたメッセージは、リセット前の同じ番号の投稿なので採用しない
            if hit is not None and hit[1] >= r["timestamp"] - 5:
                await self.posts.confirm(pid, hit[0])
                report.pending_adopted += 1
            else:
                await self.posts.abort_allocation(pid)
                report.pending_dropped += 1
        await self.notifier.notify(
            "critical", "未確定の投稿を整理しました",
            f"送信と保存の間で停止した投稿を検出: 確定 {report.pending_adopted} 件 / 取り消し {report.pending_dropped} 件。",
            event_id=f"pending-recon:{','.join(str(r['post_id']) for r in pending)}")
