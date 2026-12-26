"""SQLite のバックアップ（backup API）と世代管理。WAL を考慮し、単純なファイルコピーはしない。"""
from __future__ import annotations

import asyncio
import datetime
import logging
import time
from pathlib import Path

from ..config import Config
from ..database.migrations import MigrationError, backup_sqlite
from ..database.repositories import AuditRepository, JobRepository
from ..utils.timeutil import now_utc, to_jst
from .notification_service import NotificationService

log = logging.getLogger(__name__)
PREFIX = "post_data-"
RETRY_AFTER_SECONDS = 3600


class BackupService:
    """バックアップの作成・世代管理・日次ジョブ。失敗は重要通知する。"""

    def __init__(self, config: Config, jobs: JobRepository, audit: AuditRepository,
                 notifier: NotificationService):
        """初期化。"""
        self.config, self.jobs, self.audit, self.notifier = config, jobs, audit, notifier

    async def run(self, reason: str, actor_id: int | None = None) -> Path | None:
        """バックアップを1世代作成し、古い世代を削除する。

        Args:
            reason: ファイル名に入る理由（startup / daily / manual / pre-reset）。
            actor_id: 実行者（手動のとき）。

        Returns:
            作成したファイルのパス。失敗時は None（重要通知を送る）。
        """
        stamp = datetime.datetime.now().strftime("%Y%m%d-%H%M%S-%f")
        dest = self.config.backup_dir / f"{PREFIX}{stamp}-{reason}.db"
        try:
            await asyncio.to_thread(backup_sqlite, self.config.db_path, dest)
            await asyncio.to_thread(self.prune)
        except (MigrationError, OSError, Exception) as e:
            log.error("backup failed: %s", type(e).__name__)
            await self.audit.log(actor_id, "backup.run", reason, "error", type(e).__name__)
            await self.notifier.notify("critical", "バックアップに失敗しました",
                                       f"理由: {reason} / エラー: {type(e).__name__}",
                                       event_id=f"backup-failed:{stamp}")
            return None
        await self.audit.log(actor_id, "backup.run", reason, "ok", dest.name)
        return dest

    def prune(self) -> int:
        """古いバックアップを消す。

        - 通常のバックアップは、backup_keep 世代だけ残す。
        - 移行前のバックアップも含め、backup_max_days 日を過ぎたものは消す（消したはずの投稿者 ID が、
          バックアップに残り続けないようにするため）。いちばん新しい通常のバックアップは、必ず残す。

        Returns:
            削除した件数。
        """
        files = sorted(self.config.backup_dir.glob(f"{PREFIX}*.db"))
        old = set(files[: max(0, len(files) - self.config.backup_keep)])
        border = time.time() - self.config.backup_max_days * 86400
        for f in files[:-1] + sorted(self.config.backup_dir.glob("pre-migration-*.db")):
            if f.stat().st_mtime < border:
                old.add(f)
        for f in old:
            f.unlink(missing_ok=True)
        return len(old)

    def list(self) -> list[Path]:
        """通常バックアップの一覧（古い順）。"""
        return sorted(self.config.backup_dir.glob(f"{PREFIX}*.db"))

    async def run_daily_if_due(self, now: datetime.datetime | None = None) -> Path | None:
        """設定時刻（JST）以降で、その日の日次バックアップが未実施なら実行する。

        scheduled_jobs で日付ごとに冪等化しているため、何度呼んでも1日1回。
        """
        now_jst = to_jst(now or now_utc())
        if now_jst.hour < self.config.backup_hour_jst:
            return None
        key = now_jst.strftime("%Y-%m-%d")
        job_id = await self.jobs.try_start("backup_daily", key)
        if job_id is None:
            # 失敗した日は、1時間以上空けて再試行する（通知も最大で1時間に1回）
            job_id = await self.jobs.retry_failed("backup_daily", key, RETRY_AFTER_SECONDS)
        if job_id is None:
            return None
        path = await self.run("daily")
        await self.jobs.finish(job_id, "done" if path else "failed", path.name if path else None)
        return path
