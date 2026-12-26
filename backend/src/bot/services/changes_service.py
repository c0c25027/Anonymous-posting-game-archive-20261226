"""投稿者に関わる設定の変更を記録し、管理者へ知らせます。

記録した変更の番号を「設定の版」として使います。投稿者には、最後に確認した版からの変更点を、
次の投稿の前に見せます(ConsentService)。管理者へは、項目・変更前後の値・変更した人を DM で知らせます。
"""
from __future__ import annotations

from dataclasses import dataclass

from ..config import Config
from ..database.repositories import SettingsChangeRepository, SettingsRepository
from .notification_service import NotificationService

VALUE_MAX = 200          # 記録・通知に載せる値の長さの上限です
KNOWN_PREFIX = "known:"  # .env の値を、前回の起動時の値と比べるための控えです


@dataclass(frozen=True)
class Change:
    """投稿者に見せる変更点です。同じ項目の変更は、最初の「前」と最後の「後」にまとめます。"""

    item: str
    label: str
    before: str
    after: str


class SettingsChangeService:
    """設定の変更の記録・通知・まとめを受け持ちます。"""

    def __init__(self, changes: SettingsChangeRepository, settings: SettingsRepository,
                 notifier: NotificationService, config: Config) -> None:
        """依存を受け取ります。

        Args:
            changes: 変更の記録です。
            settings: 設定の保存先です(.env の値の控えを置きます)。
            notifier: 管理者通知です。
            config: 設定です。
        """
        self.changes, self.settings, self.notifier, self.config = changes, settings, notifier, config

    async def record(self, item: str, label: str, before: str, after: str, actor_id: int | None) -> int | None:
        """変更を記録し、管理者へ知らせます。値が同じなら何もしません。

        Args:
            item: 項目の名前です。
            label: 利用者と管理者に見せる項目名です。
            before: 変更前の値です。
            after: 変更後の値です。
            actor_id: 変更した管理者です。Bot の設定ファイル(.env)や更新による変更は None です。

        Returns:
            新しい設定の版です。変わっていなければ None です。
        """
        if before == after:
            return None
        before, after = before[:VALUE_MAX], after[:VALUE_MAX]
        rev = await self.changes.add(item, label, before, after, actor_id)
        who = f"<@{actor_id}>" if actor_id is not None else "Bot の設定ファイルか、更新による変更"
        await self.notifier.notify(
            "critical", "設定が変更されました",
            f"**{label}**\n変更前: {before}\n変更後: {after}\n変更した人: {who}\n"
            "投稿者には、次の投稿の前に、この変更を表示します。",
            event_id=f"settings-changed:{rev}")
        return rev

    async def detect_env_changes(self) -> int:
        """起動時に、.env で決まる値を前回の起動時と比べ、変わっていれば記録します。

        はじめての起動では、控えを取るだけで、変更としては扱いません。

        Returns:
            見つけた変更の件数です。
        """
        values = {
            "target_emoji": ("開示請求の絵文字", self.config.target_emoji),
            "reveal_channel": ("開示チャンネル", f"<#{self.config.reveal_channel_id}>"),
            "retention_days": ("投稿者の ID を保存する日数", f"{self.config.retention_days}日"),
        }
        found = 0
        for item, (label, value) in values.items():
            known = await self.settings.get(KNOWN_PREFIX + item)
            if known is not None and known != value:
                await self.record(item, label, known, value, None)
                found += 1
            if known != value:
                await self.settings.set(KNOWN_PREFIX + item, value)
        return found

    async def summary_since(self, rev: int) -> tuple[int, list[Change]]:
        """指定した版より後の変更を、項目ごとにまとめます。元の値に戻った項目は除きます。

        Args:
            rev: 投稿者が最後に確認した設定の版です。

        Returns:
            (今の設定の版, 変更点のリスト)です。
        """
        merged: dict[str, Change] = {}
        latest = rev
        for row in await self.changes.since(rev):
            latest = row["id"]
            first = merged.get(row["item"])
            merged[row["item"]] = Change(row["item"], row["label"],
                                         first.before if first else row["before_text"], row["after_text"])
        return latest, [c for c in merged.values() if c.before != c.after]
