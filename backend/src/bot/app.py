"""アプリケーション本体（依存の組み立てと共通ガード）。Discord クライアントは外から渡す。"""
from __future__ import annotations

import asyncio
import logging
from types import SimpleNamespace
from typing import Any

import discord

from .config import MIN_REACTION_THRESHOLD, Config
from .database import repositories as R
from .database.connection import Database
from .database.migrations import migrate
from .services.admin_service import AdminService
from .services.backup_service import BackupService
from .services.changes_service import SettingsChangeService
from .services.conditions import ConditionsReader
from .services.consent_service import ConsentService
from .services.gate import PostGate
from .services.media_service import MediaService
from .services.my_data_service import MyDataService
from .services.notification_service import NotificationService
from .services.post_content import PostContentFetcher
from .services.post_service import PostService
from .services.digest_service import DigestService
from .services.manual_service import ManualService
from .services.support_service import SupportService
from .ui.views import support_answer_view
from .services.recovery import RecoveryService
from .services.post_manage_service import PostManageService
from .services.report_service import ReportService
from .services.restriction_service import RestrictionService
from .services.retention_service import RetentionService
from .services.reveal_service import RevealService
from .services.rules_service import RulesService
from .services.weekly_service import WeeklyService
from .utils.names import NameProvider

log = logging.getLogger(__name__)


class App:
    """サービスとリポジトリの束。コマンド・UI は App を介して業務処理を呼ぶ。"""

    def __init__(self, config: Config, client: Any, db: Database):
        """依存を組み立てる（通常は App.create を使う）。

        Args:
            config: 設定。
            client: Discord クライアント（commands.Bot）。
            db: 開いた状態のDB。
        """
        self.config, self.client, self.db = config, client, db
        self.allowed_guild_id: int | None = config.guild_id
        self.repos = SimpleNamespace(
            settings=R.SettingsRepository(db), posts=R.PostRepository(db), admins=R.AdminRepository(db),
            audit=R.AuditRepository(db), history=R.RevealHistoryRepository(db), jobs=R.JobRepository(db),
            notifs=R.NotificationRepository(db), reports=R.ReportRepository(db),
            support=R.SupportRepository(db), consents=R.ConsentRepository(db),
            changes=R.SettingsChangeRepository(db), restrictions=R.RestrictionRepository(db))
        r = self.repos
        self.names = NameProvider(config.names_file)
        self.notifier = NotificationService(r.admins, r.notifs, client)
        self.admin = AdminService(r.admins, r.audit, self.notifier)
        self.media = MediaService(config)
        self.conditions = ConditionsReader(r.settings, config)
        self.changes = SettingsChangeService(r.changes, r.settings, self.notifier, config)
        self.rules = RulesService(r.settings, r.audit, self.changes, client, config)
        self.consent = ConsentService(r.consents, r.posts, self.changes, self.conditions, self.rules, config)
        self.restrictions = RestrictionService(r.restrictions, r.posts, self.admin, r.audit, self.notifier, config)
        self.gate = PostGate(self.restrictions, self.consent, config)
        self.retention = RetentionService(r.posts, r.reports, r.consents, r.restrictions, r.support, r.audit,
                                          r.settings, self.notifier, config)
        state_lock = asyncio.Lock()  # 開示と削除を、同時に進めないためのロック
        self.content = PostContentFetcher(r.posts, self.notifier, client, config)
        self.reveal = RevealService(r.posts, r.history, r.audit, r.settings, self.notifier, client, config,
                                    self.content, state_lock)
        self.manual = ManualService(config, r.settings, r.support)
        self.digest = DigestService(r.posts, r.jobs, r.admins, self.content, self.notifier, client)
        self.weekly = WeeklyService(r.settings, r.posts, r.jobs, self.reveal, self.notifier, digest=self.digest)
        self.backup = BackupService(config, r.jobs, r.audit, self.notifier)
        self.support: SupportService
        self.manage: PostManageService
        self.my_data: MyDataService
        self.post: PostService  # view_factory が App を参照するため、後から設定する
        self.reports: ReportService
        self.recovery = RecoveryService(db, r.posts, self.notifier, self.weekly, client, config, self.digest)

    @classmethod
    async def create(cls, config: Config, client: Any, view_factory) -> "App":
        """マイグレーション→DBオープン→採番初期化→サービス組み立て→初期Owner登録を行う。

        Args:
            config: 設定。
            client: Discord クライアント。
            view_factory: App を受け取り、投稿ボタン付きビューを返す関数。

        Raises:
            MigrationError: マイグレーションまたは照合に失敗したとき（起動を中止する）。
        """
        report = await asyncio.to_thread(migrate, config.db_path, config.backup_dir)
        if report.backup_path:
            log.info("migrated v%s -> v%s (backup: %s)", report.from_version, report.to_version,
                     report.backup_path.name)
        db = Database(config.db_path)
        await db.open()
        await R.PostRepository(db).init_numbering(config.post_number_start)
        app = cls(config, client, db)
        app.post = PostService(app.repos.posts, app.repos.settings, app.repos.audit, app.notifier,
                               client, config, app.names, lambda: view_factory(app), app.gate, app.conditions,
                               app.reveal.state_lock)
        app.post.on_deleted = app.reveal.erase
        app.post.on_posted = app.rules.schedule
        app.my_data = MyDataService(app.repos.posts, app.repos.consents, app.repos.reports, app.repos.restrictions,
                                    app.repos.support, app.repos.audit, app.post, config)
        app.support = SupportService(app.repos.support, app.repos.admins, app.repos.audit, app.admin, app.notifier,
                                     client, lambda: app.post, config, support_answer_view)
        app.reports = ReportService(app.repos.reports, app.repos.posts, app.repos.audit, app.admin,
                                    app.post, app.notifier)
        app.manage = PostManageService(app.post, app.reports)
        if await app.admin.bootstrap_owner(config.owner_user_id):
            log.info("initial owner registered from OWNER_USER_ID")
        elif config.owner_user_id is None and await app.repos.admins.count_owners() == 0:
            log.warning("no owner registered: set OWNER_USER_ID to bootstrap the first owner")
        for key, default in (("reaction_threshold", str(config.default_reaction_threshold)),
                             ("weekly_reveal_enabled", "0"), ("weekly_reveal_count", "3"),
                             ("weekly_reveal_weekday", "6"), ("weekly_reveal_hour", "21"),
                             ("weekly_reveal_minute", "0")):
            await app.repos.settings.set_default(key, default)
        await app._raise_low_threshold()
        await app.changes.detect_env_changes()
        await app.rules.load()
        await app.retention.prepare()
        return app

    async def _raise_low_threshold(self) -> None:
        """閾値が下限より小さい設定のまま更新されたとき、下限まで上げて、変更として記録します。"""
        current = await self.repos.settings.get_int("reaction_threshold", self.config.default_reaction_threshold)
        if current < MIN_REACTION_THRESHOLD:
            await self.repos.settings.set("reaction_threshold", str(MIN_REACTION_THRESHOLD))
            await self.changes.record("threshold", "開示に必要なリアクション数（Bot の1個を含む）", f"{current}個",
                                      f"{MIN_REACTION_THRESHOLD}個", None)

    async def condition_line(self) -> str:
        """入力画面の先頭に出す、今の開示の条件を返します。"""
        return (await self.conditions.read()).one_line()

    async def resolve_guild(self) -> int | None:
        """許可 Guild を確定する。GUILD_ID 未設定なら投稿チャンネルの Guild を使う。"""
        if self.allowed_guild_id is None:
            ch = self.client.get_channel(self.config.post_channel_id)
            if ch is None:
                try:
                    ch = await self.client.fetch_channel(self.config.post_channel_id)
                except Exception:
                    ch = None
            self.allowed_guild_id = getattr(getattr(ch, "guild", None), "id", None)
        return self.allowed_guild_id

    async def guard(self, interaction: discord.Interaction, minimum: str | None, action: str) -> bool:
        """コマンドの実行可否を判定する（Guild 一致＋アプリ側の権限検査）。

        拒否時は定型文を ephemeral で返し、監査ログに記録する。Discord 側の権限設定には依存しない。

        Args:
            interaction: 対象のインタラクション。
            minimum: 必要な権限（'admin' / 'owner'）。None なら Guild 検査のみ。
            action: 監査ログ用の操作名。
        """
        if self.allowed_guild_id is None:
            await self.resolve_guild()
        if self.allowed_guild_id is None or interaction.guild_id != self.allowed_guild_id:
            await self.repos.audit.log(interaction.user.id, action, None, "denied", "guild mismatch")
            await self._reply(interaction, "❌ このサーバーでは利用できません。")
            return False
        if minimum and not await self.admin.check(interaction.user.id, minimum, action):
            await self._reply(interaction, "❌ この操作を行う権限がありません。")
            return False
        return True

    @staticmethod
    async def _reply(interaction: discord.Interaction, text: str) -> None:
        """未応答なら send_message、応答済みなら followup で ephemeral 返信する。"""
        if interaction.response.is_done():
            await interaction.followup.send(text, ephemeral=True)
        else:
            await interaction.response.send_message(text, ephemeral=True)

    async def close(self) -> None:
        """DB を閉じる。"""
        await self.db.close()
