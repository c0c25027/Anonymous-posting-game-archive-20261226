"""通報。通報者IDは保存するが一覧には出さず、閲覧はOwnerのみ（閲覧も監査ログに残す）。"""
from __future__ import annotations

import time

from ..database.repositories import AuditRepository, PostRepository, ReportRepository, author_of
from ..utils.numbers import parse_number
from .admin_service import AdminService
from .common import Outcome
from .notification_service import NotificationService
from .post_service import PostService

MAX_REASON = 200
RATE_LIMIT = 5          # 1人あたり、RATE_WINDOW 秒内の通報の上限（管理者への通知の連投を防ぐ）
RATE_WINDOW = 3600


class ReportService:
    """通報の受付・一覧・対応・通報者の閲覧。"""

    def __init__(self, reports: ReportRepository, posts: PostRepository, audit: AuditRepository,
                 admin: AdminService, post_service: PostService, notifier: NotificationService):
        """初期化。各依存は同名のサービス・リポジトリ。"""
        self.reports, self.posts, self.audit = reports, posts, audit
        self.admin, self.post_service, self.notifier = admin, post_service, notifier

    async def submit(self, reporter_id: int, post_number: str, reason: str) -> Outcome:
        """通報を受け付ける。管理者には通報IDと投稿Noのみ通知する（理由・通報者・投稿者は含めない）。"""
        reason = (reason or "").strip()
        number = parse_number(post_number)
        if number is None:
            return Outcome(False, "❌ 番号は数字で入力してください。")
        if not reason or len(reason) > MAX_REASON:
            return Outcome(False, f"❌ 理由は1〜{MAX_REASON}文字で入力してください。")
        row = await self.posts.get(number)
        if not row or row["state"] != 1:
            return Outcome(False, "❌ その番号の投稿は存在しません。")
        if row["deleted"]:
            return Outcome(False, "⚠️ その投稿は既に削除されています。")
        if author_of(row) == reporter_id:
            return Outcome(False, "⚠️ これはあなたの投稿です。消したいときは「自分の投稿を削除」を使ってください。")
        if await self.reports.exists(number, reporter_id):
            return Outcome(False, "⚠️ この投稿は既に通報済みです。")
        if await self.reports.count_since(reporter_id, time.time() - RATE_WINDOW) >= RATE_LIMIT:
            return Outcome(False, "⚠️ 通報が多すぎます。しばらく時間をおいてからお試しください。")
        rid = await self.reports.create(number, reporter_id, reason)
        await self.notifier.notify("critical", "新しい通報が届きました",
                                   f"通報 #{rid}（No.{number:04}）。`/report_list` で確認してください。",
                                   event_id=f"report:{rid}")
        return Outcome(True, "✅ 通報を受け付けました。管理者が確認します。", rid)

    async def list_open(self, actor_id: int) -> Outcome:
        """未対応の通報一覧（Admin以上）。通報者・投稿者の情報は含まない。"""
        if not await self.admin.check(actor_id, "admin", "report.list"):
            return Outcome(False, "❌ 管理者のみ実行できます。")
        rows = await self.reports.list_open()
        if not rows:
            return Outcome(True, "未対応の通報はありません。", [])
        lines = [f"#{r['id']} No.{r['post_id']:04} — {r['reason'][:80]}" for r in rows]
        return Outcome(True, "\n".join(lines), rows)

    async def resolve(self, actor_id: int, report_id: int, action: str, note: str = "") -> Outcome:
        """通報に対応する。action は 'dismiss'（対応不要）か 'delete'（投稿を削除）。"""
        if not await self.admin.check(actor_id, "admin", "report.resolve"):
            return Outcome(False, "❌ 管理者のみ実行できます。")
        rep = await self.reports.get(report_id)
        if rep is None or rep["status"] != "open":
            return Outcome(False, "⚠️ 未対応の通報が見つかりません。")
        if action == "delete":
            res = await self.post_service.delete_by_admin(actor_id, rep["post_id"], note or f"report #{report_id}")
            if not res.ok and "既に削除" not in res.message:
                return res
            status = "resolved"
        elif action == "dismiss":
            status = "dismissed"
        else:
            return Outcome(False, "❌ 対応は dismiss か delete を指定してください。")
        await self.reports.resolve(report_id, status, actor_id, note[:200] or None)
        await self.audit.log(actor_id, f"report.{action}", f"report#{report_id}", "ok")
        return Outcome(True, f"✅ 通報 #{report_id} を {status} にしました。")

    async def reporter_of(self, actor_id: int, report_id: int) -> Outcome:
        """通報者の確認（Ownerのみ）。閲覧は必ず監査ログに記録する。"""
        if not await self.admin.check(actor_id, "owner", "report.reporter"):
            return Outcome(False, "❌ この操作はOwnerのみ実行できます。")
        rep = await self.reports.get(report_id)
        if rep is None:
            return Outcome(False, "⚠️ 通報が見つかりません。")
        await self.audit.log(actor_id, "report.reporter.view", f"report#{report_id}", "ok")
        if not rep["reporter_id"]:
            return Outcome(True, f"通報 #{report_id} の通報者の ID は、保存期間を過ぎたか、本人が消したため残っていません。")
        return Outcome(True, f"通報 #{report_id} の通報者: <@{rep['reporter_id']}>")
