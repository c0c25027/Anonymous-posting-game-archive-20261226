"""投稿の停止です。管理者は投稿番号だけを指定し、投稿者が誰かは分からないまま止めます。

同じ人を別の投稿番号で二重に止めても、応答を変えません。「すでに停止中です」と返すと、2つの投稿が
同じ人のものだと分かるためです。解除の応答にも、ほかの停止が残っているかどうかは書きません。
"""
from __future__ import annotations

import time

from ..config import Config
from ..database.repositories import AuditRepository, PostRepository, RestrictionRepository, author_of
from ..utils.numbers import parse_number
from .admin_service import AdminService
from .common import Outcome
from .notification_service import NotificationService

REASON_MAX = 200
# 選べる期間です(時間)。投稿者 ID の保存期間より長くしません。
PERIODS = {1: "1時間", 24: "1日", 168: "7日", 720: "30日"}


class RestrictionService:
    """投稿の停止・解除・一覧と、停止中かどうかの判定を受け持ちます。"""

    def __init__(self, repo: RestrictionRepository, posts: PostRepository, admin: AdminService,
                 audit: AuditRepository, notifier: NotificationService, config: Config) -> None:
        """依存を受け取ります。

        Args:
            repo: 停止の記録です。
            posts: 投稿リポジトリです(投稿番号から投稿者を引きます。結果は外に出しません)。
            admin: 権限の判定です。
            audit: 監査ログです(投稿番号・期間だけを書きます)。
            notifier: 管理者通知です。
            config: 設定です。
        """
        self.repo, self.posts, self.admin = repo, posts, admin
        self.audit, self.notifier, self.config = audit, notifier, config

    async def stop(self, actor_id: int, post_number: str, hours: int, reason: str) -> Outcome:
        """その投稿をした人の投稿を、一定の期間止めます。削除済みの投稿からも止められます。

        Args:
            actor_id: 実行する管理者です。
            post_number: 投稿番号です。
            hours: 止める時間です(PERIODS のどれか)。
            reason: 理由です。止められた本人に表示します。

        Returns:
            結果です。投稿者の情報と、すでに停止中だったかどうかは含みません。
        """
        if not await self.admin.check(actor_id, "admin", "post.stop"):
            return Outcome(False, "❌ 管理者のみ実行できます。")
        number, reason = parse_number(post_number), (reason or "").strip()
        if number is None:
            return Outcome(False, "❌ 番号は数字で入力してください。")
        if hours not in PERIODS or not reason or len(reason) > REASON_MAX:
            return Outcome(False, f"❌ 期間を選び、理由を1〜{REASON_MAX}文字で入力してください。")
        row = await self.posts.get(number)
        if row is None or row["state"] != 1:
            return Outcome(False, "❌ その番号の投稿は存在しません。")
        author = author_of(row)
        if author is None:
            return Outcome(False, f"⚠️ No.{number:04} は、投稿者の ID を消した後なので、止められません。")
        until = time.time() + hours * 3600
        await self.repo.add(number, author, reason, until, actor_id)
        await self.audit.log(actor_id, "post.stop", f"No.{number:04}", "ok", f"hours={hours}")
        await self.notifier.notify(
            "critical", "投稿が停止されました",
            f"No.{number:04} の投稿者の投稿を、{PERIODS[hours]}止めました（実行者: <@{actor_id}>）。\n理由: {reason}")
        return Outcome(True, f"✅ No.{number:04} の投稿者の投稿を、<t:{int(until)}:f> まで止めました。"
                             "投稿者が誰かは表示されません。")

    async def resume(self, actor_id: int, post_number: str) -> Outcome:
        """投稿番号を指定した停止を解除します。

        Args:
            actor_id: 実行する管理者です。
            post_number: 停止に使った投稿番号です。
        """
        if not await self.admin.check(actor_id, "admin", "post.resume"):
            return Outcome(False, "❌ 管理者のみ実行できます。")
        number = parse_number(post_number)
        if number is None or not await self.repo.lift(number):
            return Outcome(False, "⚠️ その番号で行った、有効な停止はありません。")
        await self.audit.log(actor_id, "post.resume", f"No.{number:04}", "ok")
        await self.notifier.notify("critical", "投稿の停止が解除されました",
                                   f"No.{number:04} で行った停止を解除しました（実行者: <@{actor_id}>）。")
        return Outcome(True, f"✅ No.{number:04} で行った停止を解除しました。"
                             "別の番号でも止めている場合、そちらは期限まで続きます。")

    async def list_active(self, actor_id: int) -> Outcome:
        """有効な停止の一覧を返します(投稿番号・期限・理由だけです)。"""
        if not await self.admin.check(actor_id, "admin", "post.stop_list"):
            return Outcome(False, "❌ 管理者のみ実行できます。")
        rows = await self.repo.list_active()
        lines = [f"{'No.%04d' % r['post_id'] if r['post_id'] else '（番号のリセット前の投稿）'} "
                 f"— <t:{int(r['until'])}:f> まで — {r['reason'][:80]}" for r in rows]
        return Outcome(True, "\n".join(lines) or "停止中の投稿者はいません。")

    async def message_for(self, user_id: int) -> str | None:
        """止められている本人に見せる文を返します。止められていなければ None です。"""
        row = await self.repo.active_for(user_id)
        if row is None:
            return None
        return (f"⛔ 今は投稿できません。<t:{int(row['until'])}:f> まで止められています。\n理由: {row['reason']}\n"
                "心当たりがないときは、「ユーザーマニュアル」の「質問する」から運営に問い合わせてください。"
                "自分の投稿の削除と通報は、今も使えます。")
