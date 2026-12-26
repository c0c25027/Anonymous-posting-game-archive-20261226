"""開示の条件(閾値・絵文字・週次の抽選)を、利用者に見せる文にします。

同意画面・入力画面・マニュアルで同じ文を使い、食い違いを防ぎます。
"""
from __future__ import annotations

from dataclasses import dataclass

from ..config import MIN_REACTION_THRESHOLD, Config
from ..database.repositories import SettingsRepository

WEEKDAYS = "月火水木金土日"


def weekly_text(cfg: dict[str, int]) -> str:
    """週次の抽選の設定を、1つの文にします。

    Args:
        cfg: SettingsRepository.weekly_settings() の値です。

    Returns:
        「毎週日曜日 21:00(日本時間)に3件」、または「行いません」です。
    """
    if not cfg["weekly_reveal_enabled"]:
        return "行いません"
    return (f"毎週{WEEKDAYS[cfg['weekly_reveal_weekday']]}曜日 "
            f"{cfg['weekly_reveal_hour']:02}:{cfg['weekly_reveal_minute']:02}（日本時間）に"
            f"{cfg['weekly_reveal_count']}件")


@dataclass(frozen=True)
class Conditions:
    """今の開示の条件です。

    Attributes:
        threshold: 開示に必要なリアクション数です(Bot 自身の1個を含みます)。
        emoji: 開示請求の絵文字です。
        weekly: 週次の抽選を行うかどうかです。
        weekly_label: 週次の抽選の説明です。
        reveal_channel_id: 開示を出すチャンネルです。
        retention_days: 投稿者の ID を保存する日数です。
    """

    threshold: int
    emoji: str
    weekly: bool
    weekly_label: str
    reveal_channel_id: int
    retention_days: int

    def one_line(self) -> str:
        """入力画面の先頭に出す、短い説明を返します。"""
        text = f"{self.emoji} が **{self.threshold}個**（Bot の1個を含む）付くと、あなたが投稿者として開示されます。"
        if self.weekly:
            text += f"\n週次の抽選でも開示されます（{self.weekly_label}）。"
        return text


class ConditionsReader:
    """設定から、今の開示の条件を読み取ります。"""

    def __init__(self, settings: SettingsRepository, config: Config) -> None:
        """依存を受け取ります。

        Args:
            settings: 設定の保存先です。
            config: 設定です(絵文字・開示チャンネル・保存日数)。
        """
        self.settings, self.config = settings, config

    async def threshold(self) -> int:
        """今の閾値を返します。下限(4)より小さい値は使いません。"""
        value = await self.settings.get_int("reaction_threshold", self.config.default_reaction_threshold)
        return max(MIN_REACTION_THRESHOLD, value)

    async def read(self) -> Conditions:
        """今の条件をまとめて返します。"""
        weekly = await self.settings.weekly_settings()
        return Conditions(await self.threshold(), self.config.target_emoji, bool(weekly["weekly_reveal_enabled"]),
                          weekly_text(weekly), self.config.reveal_channel_id, self.config.retention_days)
