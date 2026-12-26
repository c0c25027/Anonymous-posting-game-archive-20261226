"""Owner / Admin の管理と権限判定。判定はすべてアプリ側（DB）で行う。"""
from __future__ import annotations

from ..database.repositories import AdminRepository, AuditRepository
from .common import Outcome
from .notification_service import NotificationService

ROLES = ("admin", "owner")
_RANK = {"admin": 1, "owner": 2}


class AdminService:
    """管理者の登録・解除・権限判定・通知設定。拒否は監査ログに残す。"""

    def __init__(self, admins: AdminRepository, audit: AuditRepository, notifier: NotificationService):
        """初期化。

        Args:
            admins: 管理者リポジトリ。
            audit: 監査ログ。
            notifier: 管理者通知。
        """
        self.admins, self.audit, self.notifier = admins, audit, notifier

    async def bootstrap_owner(self, owner_id: int | None) -> bool:
        """環境変数 OWNER_USER_ID の初期Ownerを登録する（Ownerが1人もいないときだけ）。

        /admin_remove で解除したOwnerが、.env の値により再起動で復活しないよう、
        既にOwnerがいる場合は何もしない。

        Returns:
            新規に登録したら True。
        """
        if not owner_id:
            return False
        if await self.admins.count_owners() > 0:
            return False
        await self.admins.upsert(owner_id, "owner", owner_id)
        await self.audit.log(owner_id, "admin.bootstrap", str(owner_id), "ok", "initial owner from env")
        return True

    async def role_of(self, user_id: int) -> str | None:
        """ユーザーの権限（'owner' / 'admin'）。管理者でなければ None。"""
        row = await self.admins.get(user_id)
        return row.role if row else None

    async def has_role(self, user_id: int, minimum: str) -> bool:
        """minimum 以上の権限があるか。"""
        role = await self.role_of(user_id)
        return role is not None and _RANK[role] >= _RANK[minimum]

    async def check(self, user_id: int, minimum: str, action: str) -> bool:
        """権限を検査し、拒否なら監査ログ（denied）に記録して False を返す。"""
        if await self.has_role(user_id, minimum):
            return True
        await self.audit.log(user_id, action, None, "denied", f"requires {minimum}")
        return False

    async def add(self, actor_id: int, target_id: int, role: str = "admin") -> Outcome:
        """管理者を追加する（Ownerのみ）。

        Args:
            actor_id: 実行者。
            target_id: 追加するユーザー。
            role: 'admin' または 'owner'。
        """
        if role not in ROLES:
            return Outcome(False, "❌ 権限は admin か owner を指定してください。")
        if not await self.check(actor_id, "owner", "admin.add"):
            return Outcome(False, "❌ この操作はOwnerのみ実行できます。")
        if target_id == actor_id:
            await self.audit.log(actor_id, "admin.add", str(target_id), "denied", "self")
            return Outcome(False, "❌ 自分自身は変更できません。")
        existing = await self.admins.get(target_id)
        if existing and existing.role == role:
            return Outcome(False, f"⚠️ <@{target_id}> は既に {role} として登録されています。")
        await self.admins.upsert(target_id, role, actor_id)
        await self.audit.log(actor_id, "admin.add", str(target_id), "ok", role)
        await self.notifier.notify("critical", "管理者が追加されました",
                                   f"<@{target_id}> を {role} に設定しました（実行者: <@{actor_id}>）")
        return Outcome(True, f"✅ <@{target_id}> を {role} に設定しました。")

    async def remove(self, actor_id: int, target_id: int) -> Outcome:
        """管理者を解除する（Ownerのみ。最後のOwnerは解除できない）。"""
        if not await self.check(actor_id, "owner", "admin.remove"):
            return Outcome(False, "❌ この操作はOwnerのみ実行できます。")
        target = await self.admins.get(target_id)
        if target is None:
            return Outcome(False, "⚠️ そのユーザーは管理者ではありません。")
        if not await self.admins.remove_unless_last_owner(target_id):
            await self.audit.log(actor_id, "admin.remove", str(target_id), "denied", "last owner")
            return Outcome(False, "❌ 最後のOwnerは解除できません。")
        await self.audit.log(actor_id, "admin.remove", str(target_id), "ok", target.role)
        await self.notifier.notify("critical", "管理者が解除されました",
                                   f"<@{target_id}>（{target.role}）を解除しました（実行者: <@{actor_id}>）")
        return Outcome(True, f"✅ <@{target_id}> を管理者から解除しました。")

    async def set_notify(self, actor_id: int, target_id: int, critical: bool | None,
                         optional: bool | None, digest: bool | None = None) -> Outcome:
        """通知設定を変更する。自分の設定は Admin 以上、他人の設定は Owner のみ。"""
        if not await self.check(actor_id, "admin", "admin.notify"):
            return Outcome(False, "❌ 管理者のみ実行できます。")
        if target_id != actor_id and not await self.check(actor_id, "owner", "admin.notify.other"):
            return Outcome(False, "❌ 他の管理者の通知設定はOwnerのみ変更できます。")
        if not await self.admins.set_notify(target_id, critical, optional, digest):
            return Outcome(False, "⚠️ 対象は管理者ではありません。")
        await self.audit.log(actor_id, "admin.notify", str(target_id), "ok",
                             f"critical={critical} optional={optional} digest={digest}")
        row = await self.admins.get(target_id)
        assert row is not None
        return Outcome(True, f"✅ 通知設定: 重要={'ON' if row.notify_critical else 'OFF'} / "
                             f"任意={'ON' if row.notify_optional else 'OFF'} / "
                             f"週次一覧={'ON' if row.notify_digest else 'OFF'}")
