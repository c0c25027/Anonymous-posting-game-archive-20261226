"""保存期間を過ぎた ID を消します。

投稿者の ID は、開示・本人による削除・投稿の停止のためだけに保存し、期間(既定 90 日)を過ぎたら消します。
期限より古い投稿が残っている DB をはじめて更新したときは、すぐには消さず、2週間の猶予を置いて Owner へ知らせます。
"""
from __future__ import annotations

import datetime
import logging
import time
from typing import Callable

from ..config import Config
from ..database.repositories import (AuditRepository, ConsentRepository, PostRepository, ReportRepository,
                                     RestrictionRepository, SettingsRepository, SupportRepository)
from ..utils.logging_setup import log_event
from ..utils.timeutil import to_jst
from .notification_service import NotificationService

log = logging.getLogger(__name__)
DAY = 86400
GRACE_DAYS = 14
START_KEY = "retention_start_at"
RUN_KEY = "retention_last_run"


class RetentionService:
    """保存期間の開始時期の決定と、1日1回の消去を受け持ちます。"""

    def __init__(self, posts: PostRepository, reports: ReportRepository, consents: ConsentRepository,
                 restrictions: RestrictionRepository, support: SupportRepository, audit: AuditRepository,
                 settings: SettingsRepository, notifier: NotificationService, config: Config,
                 clock: Callable[[], float] = time.time) -> None:
        """依存を受け取ります。

        Args:
            posts, reports, consents, restrictions, support, audit: ID を持つ表のリポジトリです。
            settings: 消去の開始時刻と、最後に実行した時刻の保存先です。
            notifier: 管理者通知です(件数と日付だけを書きます)。
            config: 設定です(保存日数)。
            clock: 現在時刻(UNIX 秒)を返す関数です(テストで差し替えます)。
        """
        self.posts, self.reports, self.consents = posts, reports, consents
        self.restrictions, self.support, self.audit = restrictions, support, audit
        self.settings, self.notifier, self.config, self._clock = settings, notifier, config, clock

    async def prepare(self) -> float:
        """消去を始める時刻を決めます。起動時に呼びます。

        Returns:
            消去を始める時刻(UNIX 秒)です。古い投稿がなければ今から、あれば2週間後です。
        """
        saved = await self.settings.get(START_KEY)
        if saved is not None:
            return float(saved)
        now = self._clock()
        count = await self.posts.count_expired_authors(now - self.config.retention_days * DAY)
        start = now + GRACE_DAYS * DAY if count else now
        await self.settings.set(START_KEY, str(start))
        if count:
            when = to_jst(datetime.datetime.fromtimestamp(start, datetime.timezone.utc))
            await self.notifier.notify(
                "critical", "古い投稿の、投稿者の ID を消します",
                f"保存期間（{self.config.retention_days}日）を過ぎた {count}件の投稿から、{when:%Y-%m-%d %H:%M} JST 以降に、"
                "投稿者の ID を消します。**消すと元に戻せません。** 消した後は、本人による削除と、開示ができなくなります。\n"
                "それまでに、利用者へ「古い投稿を自分で消したい人は、先に消してください」とお知らせください。",
                event_id="retention-start")
        return start

    async def run_if_due(self) -> dict[str, int] | None:
        """1日1回、保存期間を過ぎた ID を消します。毎分呼ばれても、1日に1回だけ動きます。

        Returns:
            消した件数(種類ごと)です。まだ時刻になっていなければ None です。
        """
        now = self._clock()
        if now < await self.prepare() or now - float(await self.settings.get(RUN_KEY) or 0) < DAY:
            return None
        border = now - self.config.retention_days * DAY
        result = {
            "posts": await self.posts.forget_expired_authors(border),
            "reports": await self.reports.forget_expired_reporters(border),
            "consents": await self.consents.forget_withdrawn(border),
            "support": await self.support.forget_expired_askers(border),
            "audit": await self.audit.forget_expired_denied(border),
            "restrictions": await self.restrictions.forget_finished(),
        }
        await self.settings.set(RUN_KEY, str(now))
        log_event(log, logging.INFO, "expired ids removed", **result)
        return result
