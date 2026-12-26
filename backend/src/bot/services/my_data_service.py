"""本人による、自分のデータの確認・同意の取り消し・削除です。"""
from __future__ import annotations

import logging

from ..config import Config
from ..database.repositories import (AuditRepository, ConsentRepository, PostRepository, ReportRepository, RestrictionRepository,
                                     SupportRepository)
from ..utils.logging_setup import log_event
from .common import Outcome
from .post_service import PostService

log = logging.getLogger(__name__)


class MyDataService:
    """自分について Bot が保存している情報を、本人が確かめ、消せるようにします。"""

    def __init__(self, posts: PostRepository, consents: ConsentRepository, reports: ReportRepository,
                 restrictions: RestrictionRepository, support: SupportRepository, audit: AuditRepository,
                 post_service: PostService, config: Config) -> None:
        """依存を受け取ります。

        Args:
            posts, consents, reports, restrictions, support, audit: 利用者の ID を持つ表のリポジトリです。
            post_service: 投稿の削除です(Discord 上の表示も消します)。
            config: 設定です。
        """
        self.posts, self.consents, self.reports = posts, consents, reports
        self.restrictions, self.support, self.audit = restrictions, support, audit
        self.post_service, self.config = post_service, config

    async def summary(self, user_id: int) -> str:
        """保存している情報の要約を、本人に見せる文にします。

        Args:
            user_id: 本人です。
        """
        row = await self.consents.get(user_id)
        if row is None:
            consent = "同意の記録はありません"
        elif row["withdrawn_at"] is not None:
            consent = f"取り消し済みです（<t:{int(row['withdrawn_at'])}:f>）"
        else:
            consent = f"同意しています（<t:{int(row['agreed_at'])}:f>）"
        count = len(await self.posts.ids_by_author(user_id))
        text = (f"**開示への同意**: {consent}\n"
                f"**あなたの ID が残っている投稿**: {count}件（投稿から{self.config.retention_days}日で ID を消します）\n"
                "**投稿の本文**: Bot のデータベースには保存していません")
        stopped = await self.restrictions.active_for(user_id)
        if stopped is not None:
            text += f"\n**投稿の停止**: <t:{int(stopped['until'])}:f> まで（理由: {stopped['reason']}）"
        links = [f"[{name}]({url})" for name, url in (("プライバシーポリシー", self.config.privacy_url),
                                                      ("利用規約", self.config.terms_url)) if url]
        return text + ("\n" + " / ".join(links) if links else "")

    async def erase(self, user_id: int) -> Outcome:
        """自分の投稿をすべて削除表示にし、Bot に残っている自分の ID を消します。

        投稿の停止を受けている間は、停止の記録だけを期限まで残します(停止を免れるための削除を防ぐためです)。
        Discord 上の投稿を消せなかったものは、もう一度試せるように ID を残します。

        Args:
            user_id: 本人です。

        Returns:
            結果です。本人にだけ見せます。
        """
        failed = 0
        done = 0
        for post_id in await self.posts.ids_by_author(user_id):
            if await self.post_service.erase_own(user_id, post_id):
                await self.posts.forget_author(post_id)
                done += 1
            else:
                failed += 1
        await self.reports.forget_reporter(user_id)
        await self.support.forget_asker(user_id)
        await self.audit.forget_denied(user_id)
        log_event(log, logging.INFO, "user data erased", posts=done, failed=failed)
        if failed:
            return Outcome(False, f"⚠️ {done}件の投稿を削除しましたが、{failed}件は Discord 上の表示を消せませんでした。"
                                  "しばらく経ってから、もう一度お試しください。同意の記録は残しています。")
        await self.consents.delete(user_id)
        text = f"✅ {done}件の投稿を削除し、あなたの ID と同意の記録を消しました。"
        if await self.restrictions.active_for(user_id) is not None:
            text += "投稿の停止の記録だけは、期限まで残ります。"
        return Outcome(True, f"{text}\nバックアップに残る分は、{self.config.backup_max_days}日以内に消えます。")
