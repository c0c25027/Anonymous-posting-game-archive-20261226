"""リアクション開示と定期処理（週次・通知配信・メンテナンス）。ループは例外で止まらない。"""
from __future__ import annotations

import logging
import time

import discord
from discord.ext import commands, tasks

log = logging.getLogger(__name__)


class EventsCog(commands.Cog):
    """イベントハンドラと tasks.loop の集合。"""

    def __init__(self, bot: commands.Bot):
        self.bot = bot
        self._last_error_notice = 0.0

    @property
    def app(self):
        """App への参照。"""
        return self.bot.app  # type: ignore[attr-defined]

    async def cog_load(self):
        """ループを開始する。"""
        self.weekly_loop.start()
        self.notify_loop.start()
        self.maintenance_loop.start()

    async def cog_unload(self):
        """ループを停止する。"""
        for loop in (self.weekly_loop, self.notify_loop, self.maintenance_loop):
            loop.cancel()

    async def _report_loop_error(self, name: str) -> None:
        """ループ内の例外をログに残し、1時間に1回だけ管理者へ重要通知する。"""
        log.exception("loop error: %s", name)
        if time.time() - self._last_error_notice > 3600:
            self._last_error_notice = time.time()
            await self.app.notifier.notify("critical", "定期処理でエラーが発生しました",
                                           f"処理: {name}。ログを確認してください。",
                                           event_id=f"loop-error:{name}:{int(time.time() // 3600)}")

    @tasks.loop(minutes=1)
    async def weekly_loop(self):
        """週次ランダム開示の判定（毎分）。"""
        try:
            await self.app.weekly.tick()
        except Exception:
            await self._report_loop_error("weekly")

    @tasks.loop(seconds=15)
    async def notify_loop(self):
        """通知キューの配信（15秒ごと）。"""
        try:
            await self.app.notifier.send_due()
        except Exception:
            log.exception("notify loop error")

    @tasks.loop(minutes=1)
    async def maintenance_loop(self):
        """ヘルス更新・日次バックアップ・保存期間を過ぎた ID の消去。"""
        app = self.app
        try:
            app.config.health_file.parent.mkdir(parents=True, exist_ok=True)
            app.config.health_file.write_text(str(time.time()))
            await app.backup.run_daily_if_due()
            await app.retention.run_if_due()
        except Exception:
            await self._report_loop_error("maintenance")

    @weekly_loop.before_loop
    @notify_loop.before_loop
    @maintenance_loop.before_loop
    async def _wait_ready(self):
        await self.bot.wait_until_ready()

    @commands.Cog.listener()
    async def on_raw_reaction_add(self, payload: discord.RawReactionActionEvent):
        """対象絵文字のリアクション数が閾値に達したら開示する。"""
        try:
            await self.app.reveal.on_reaction_add(payload)
        except Exception:
            log.exception("reaction handler error")
