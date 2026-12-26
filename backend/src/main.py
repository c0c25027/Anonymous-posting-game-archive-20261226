"""匿名投稿 Bot のエントリポイント。起動と終了の処理のみを持つ。"""
from __future__ import annotations

import logging

import discord
from discord.ext import commands
from dotenv import load_dotenv

from bot.app import App
from bot.config import Config, ConfigError
from bot.cogs.admin_cog import AdminCog
from bot.cogs.events_cog import EventsCog
from bot.cogs.post_cog import PostCog
from bot.cogs.support_cog import SupportCog
from bot.services.av_tool import AvTool
from bot.ui.views import PostButtonView, SupportAnswerButton, SupportAskButton
from bot.utils.logging_setup import setup_logging

log = logging.getLogger("bot")


class AnonBot(commands.Bot):
    """Bot 本体。Intent は default のみ（members / message_content は使わない）。"""

    def __init__(self, config: Config):
        """初期化。

        Args:
            config: 検証済みの設定。
        """
        super().__init__(command_prefix=commands.when_mentioned, intents=discord.Intents.default())
        self.config = config
        self._started = False

    async def setup_hook(self):
        """App の組み立て・永続ビュー登録・Cog 登録・コマンド同期を行う。"""
        self.app = await App.create(self.config, self, PostButtonView.for_message)
        self.add_view(PostButtonView(self.app))
        self.add_dynamic_items(SupportAskButton, SupportAnswerButton)
        await self.add_cog(PostCog(self))
        await self.add_cog(AdminCog(self))
        await self.add_cog(SupportCog(self))
        await self.add_cog(EventsCog(self))
        await self.tree.sync()
        log.info("slash commands synced")

    async def on_ready(self):
        """起動完了時: Guild 解決・起動時照合・バックアップ・メディア一時ファイル掃除・起動通知。"""
        guild = await self.app.resolve_guild()
        log.info("ready as %s (guild=%s)", self.user, guild)
        if self._started:  # 再接続での再発火では起動処理を繰り返さない
            return
        self._started = True
        report = await self.app.recovery.run()
        log.info("recovery: %s", report)
        await self.app.content.verify_permissions()  # 本文の取得に必要な権限が無ければ、管理者へ通知する
        await self.app.backup.run("startup")
        self.app.media.cleanup_all()  # 前回の停止で残った添付の一時ファイルを消す
        if not AvTool.available():
            log.warning("ffmpeg / ffprobe not found: audio and video posts are unavailable")
        if not self.config.privacy_url:
            log.warning("PRIVACY_URL is not set: Discord requires a public privacy policy for your application")
        await self.app.rules.place()
        await self.app.notifier.notify("optional", "Botが起動しました", f"ログイン: {self.user}")

    async def on_error(self, event_method: str, *args, **kwargs):
        """未処理例外はログのみ（利用者に内部情報を出さない）。"""
        log.exception("unhandled error in %s", event_method)

    async def close(self):
        """終了時: 停止通知を配信してから接続を閉じる。"""
        app = getattr(self, "app", None)  # 起動失敗（マイグレーション等）の場合は未生成
        if app is not None:
            try:
                await app.notifier.notify("optional", "Botが停止します", "シャットダウン処理を開始しました。")
                await app.notifier.send_due()
            except Exception:
                log.exception("shutdown notice failed")
        await super().close()
        if app is not None:
            await app.close()


def main() -> None:
    """設定を検証して Bot を起動する。"""
    load_dotenv()
    try:
        config = Config.from_env()
    except ConfigError as e:
        raise SystemExit(str(e)) from None
    setup_logging(config.log_level)
    bot = AnonBot(config)

    @bot.tree.error
    async def on_tree_error(interaction: discord.Interaction, error: discord.app_commands.AppCommandError):
        """コマンドの未処理例外。詳細はログのみ、利用者には定型文。"""
        log.error("command error: %s", type(error).__name__, exc_info=error)
        text = "❌ エラーが発生しました。しばらく経ってから再試行してください。"
        try:
            if interaction.response.is_done():
                await interaction.followup.send(text, ephemeral=True)
            else:
                await interaction.response.send_message(text, ephemeral=True)
        except Exception:
            log.exception("failed to report command error")

    bot.run(config.token, log_handler=None)


if __name__ == "__main__":
    main()
