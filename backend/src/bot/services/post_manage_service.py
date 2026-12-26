"""投稿の削除・通報(📢 ボタン)。

📢 を押すと「自分の投稿を削除」と「投稿を通報」を選べます。前の版では、投稿番号が自分のものかどうかで
自動的に振り分けていたため、番号を間違えると意図しない通報になっていました。今は、選んだ操作だけを行います。

匿名性: 結果は、操作した本人にだけ返ります。番号を試しても、誰の投稿かは分かりません。
"""
from __future__ import annotations

from .common import Outcome
from .post_service import PostService
from .report_service import ReportService


class PostManageService:
    """選ばれた操作を、既存の削除・通報のサービスに渡します。新しい判定や保存先は作りません。"""

    def __init__(self, post_service: PostService, reports: ReportService) -> None:
        """依存を受け取ります。

        Args:
            post_service: 削除の実行です。
            reports: 通報の受付です。
        """
        self.post_service, self.reports = post_service, reports

    async def delete(self, user_id: int, post_number: str) -> Outcome:
        """自分の投稿を削除します。他人の投稿なら、何もせずにその旨を返します。"""
        return await self.post_service.delete_own(user_id, post_number)

    async def report(self, user_id: int, post_number: str, reason: str) -> Outcome:
        """投稿を通報します。自分の投稿なら、何もせずにその旨を返します。"""
        return await self.reports.submit(user_id, post_number, reason)
