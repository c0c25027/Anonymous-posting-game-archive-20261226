"""管理者向けコマンド。すべて Guild 検査＋アプリ側の権限検査（DB）を通す。"""
from __future__ import annotations

import logging
from typing import Optional

import discord
from discord import app_commands
from discord.ext import commands

from ..config import MIN_REACTION_THRESHOLD
from ..services.common import get_channel_safe
from ..services.conditions import weekly_text
from ..services.restriction_service import PERIODS
from ..ui.views import AdminCustomModal, ConfirmView, PostButtonView, RulesModal, pass_gate
from ..utils.numbers import parse_number

log = logging.getLogger(__name__)
WEEKDAYS = ["月", "火", "水", "木", "金", "土", "日"]
APPLIES_TO_NEW = "これから書かれる投稿に使います。投稿者には、次の投稿の前に変更を表示します。"


async def post_start_message(app, reason: str = "setup") -> discord.Message | None:
    """ボタン付きの開始メッセージを投稿チャンネルに設置し、アクティブメッセージにする。

    Args:
        app: App。
        reason: 監査用の理由（setup / reinstall）。
    """
    channel = await get_channel_safe(app.client, app.config.post_channel_id)
    if channel is None:
        return None
    embed = discord.Embed(title="🕵️ 匿名掲示板", description="スタート", color=discord.Color.gold())
    msg = await channel.send(embed=embed, view=PostButtonView.for_message(app))
    await app.repos.settings.set("last_active_message_id", str(msg.id))
    app.rules.schedule()
    await app.repos.audit.log(None, f"post.start.{reason}", None, "ok")
    return msg


class AdminCog(commands.Cog):
    """管理コマンド群（Owner/Admin）。"""

    def __init__(self, bot: commands.Bot):
        self.bot = bot

    @property
    def app(self):
        """App への参照。"""
        return self.bot.app  # type: ignore[attr-defined]

    # ---------------- 管理者の管理 ----------------
    @app_commands.command(name="admin_add", description="管理者を追加します (Owner)")
    @app_commands.guild_only()
    @app_commands.describe(user="追加するユーザー", role="権限（既定: admin）")
    @app_commands.choices(role=[app_commands.Choice(name="admin", value="admin"),
                                app_commands.Choice(name="owner", value="owner")])
    async def admin_add(self, interaction: discord.Interaction, user: discord.User,
                        role: Optional[app_commands.Choice[str]] = None):
        """管理者を追加する（Ownerのみ）。"""
        if not await self.app.guard(interaction, "owner", "admin.add"):
            return
        res = await self.app.admin.add(interaction.user.id, user.id, role.value if role else "admin")
        await interaction.response.send_message(res.message, ephemeral=True,
                                                allowed_mentions=discord.AllowedMentions.none())

    @app_commands.command(name="admin_remove", description="管理者を解除します (Owner)")
    @app_commands.guild_only()
    @app_commands.describe(user="解除するユーザー")
    async def admin_remove(self, interaction: discord.Interaction, user: discord.User):
        """管理者を解除する（Ownerのみ。最後のOwnerは不可）。"""
        if not await self.app.guard(interaction, "owner", "admin.remove"):
            return
        res = await self.app.admin.remove(interaction.user.id, user.id)
        await interaction.response.send_message(res.message, ephemeral=True,
                                                allowed_mentions=discord.AllowedMentions.none())

    @app_commands.command(name="admin_list", description="管理者一覧を表示します (Owner)")
    @app_commands.guild_only()
    async def admin_list(self, interaction: discord.Interaction):
        """管理者の一覧と通知設定を表示する（Ownerのみ）。"""
        if not await self.app.guard(interaction, "owner", "admin.list"):
            return
        rows = await self.app.repos.admins.list()
        lines = [f"{'👑' if r.role == 'owner' else '🛡️'} <@{r.user_id}> — {r.role} / "
                 f"重要通知:{'ON' if r.notify_critical else 'OFF'} 任意通知:{'ON' if r.notify_optional else 'OFF'} "
                 f"週次一覧:{'ON' if r.notify_digest else 'OFF'}"
                 for r in rows]
        await interaction.response.send_message("\n".join(lines) or "管理者はいません。", ephemeral=True,
                                                allowed_mentions=discord.AllowedMentions.none())

    @app_commands.command(name="admin_notify", description="管理者DM通知の設定を変更します (Owner/Admin)")
    @app_commands.guild_only()
    @app_commands.describe(critical="重要通知", optional="任意通知（起動・停止など）",
                           digest="週次の投稿一覧のDM（週次開示の直後に届きます）",
                           user="対象（省略時は自分。他人の変更はOwnerのみ）")
    async def admin_notify(self, interaction: discord.Interaction, critical: Optional[bool] = None,
                           optional: Optional[bool] = None, digest: Optional[bool] = None,
                           user: Optional[discord.User] = None):
        """通知のON/OFFを変更する。"""
        if not await self.app.guard(interaction, "admin", "admin.notify"):
            return
        target = user.id if user else interaction.user.id
        res = await self.app.admin.set_notify(interaction.user.id, target, critical, optional, digest)
        await interaction.response.send_message(res.message, ephemeral=True,
                                                allowed_mentions=discord.AllowedMentions.none())

    @app_commands.command(name="admin_test", description="自分宛てに通知テストを送ります (Owner/Admin)")
    @app_commands.guild_only()
    async def admin_test(self, interaction: discord.Interaction):
        """テスト通知をキューに入れ、すぐ配信を試みる。"""
        if not await self.app.guard(interaction, "admin", "admin.test"):
            return
        await interaction.response.defer(ephemeral=True)
        ok = await self.app.notifier.notify_user(interaction.user.id, "通知テスト",
                                                 "管理者DM通知のテストです。このメッセージが届けば設定は正常です。")
        await self.app.notifier.send_due()
        await interaction.followup.send("✅ テスト通知を送信しました。DMを確認してください。届かない場合はDMの受信設定を確認してください。"
                                        if ok else "❌ テスト通知を作成できませんでした。", ephemeral=True)

    # ---------------- 旧版からの管理コマンド ----------------
    @app_commands.command(name="setup_anon", description="最初の投稿ボタンを設置します (管理者)")
    @app_commands.guild_only()
    async def setup_anon(self, interaction: discord.Interaction):
        """ボタン付きの開始メッセージを設置する。"""
        if not await self.app.guard(interaction, "admin", "setup_anon"):
            return
        msg = await post_start_message(self.app, "setup")
        await self.app.repos.audit.log(interaction.user.id, "setup_anon", None, "ok" if msg else "error")
        await interaction.response.send_message(
            "✅ 指定チャンネルに設置しました。" if msg else "❌ POST_CHANNEL_ID の設定に誤りがあります。", ephemeral=True)

    @app_commands.command(name="anon_custom", description="名前を指定して投稿します (管理者)")
    @app_commands.guild_only()
    async def anon_custom(self, interaction: discord.Interaction):
        """名前指定投稿のモーダルを開く。"""
        if not await self.app.guard(interaction, "admin", "anon_custom"):
            return

        async def proceed(i: discord.Interaction) -> None:
            """入力画面を開く。"""
            await i.response.send_modal(AdminCustomModal(self.app, await self.app.condition_line()))
        await pass_gate(self.app, interaction, proceed)

    @app_commands.command(name="reset_count", description="投稿番号を 0 にリセットします (Owner)")
    @app_commands.guild_only()
    async def reset_count(self, interaction: discord.Interaction):
        """全投稿データを削除し採番を戻す。確認ダイアログと実行前の自動バックアップ付き。"""
        if not await self.app.guard(interaction, "owner", "reset_count"):
            return
        view = ConfirmView(interaction.user.id)
        await interaction.response.send_message(
            "⚠️ **全投稿データを削除し、投稿番号を 1 から振り直します。** 過去の投稿の削除・開示ができなくなります。\n"
            "実行前に自動バックアップを作成します。", view=view, ephemeral=True)
        await view.wait()
        if not view.confirmed:
            return await interaction.edit_original_response(content="キャンセルしました。", view=None)
        backup = await self.app.backup.run("pre-reset", interaction.user.id)
        if backup is None:
            return await interaction.edit_original_response(
                content="❌ バックアップに失敗したため中止しました（データは変更していません）。", view=None)
        n = await self.app.repos.posts.reset_all()
        await self.app.repos.audit.log(interaction.user.id, "reset_count", None, "ok", f"deleted={n}")
        await self.app.notifier.notify("critical", "全投稿データがリセットされました",
                                       f"{n}件の投稿データを削除しました（実行者: <@{interaction.user.id}>）。"
                                       f"直前のバックアップ: {backup.name}")
        await interaction.edit_original_response(content=f"✅ {n}件を削除し、カウントをリセットしました。", view=None)

    @app_commands.command(name="set_threshold", description="開示に必要なリアクション数を変更します (管理者)")
    @app_commands.guild_only()
    @app_commands.describe(count=f"必要なリアクション数（{MIN_REACTION_THRESHOLD} 以上。Bot の1個を含みます）")
    async def set_threshold(self, interaction: discord.Interaction, count: int):
        """リアクション開示の閾値を変更する。変更の前の投稿には影響しない。"""
        if not await self.app.guard(interaction, "admin", "set_threshold"):
            return
        if count < MIN_REACTION_THRESHOLD:
            return await interaction.response.send_message(
                f"❌ {MIN_REACTION_THRESHOLD} 以上の値を指定してください（少人数で投稿者を暴けないようにするためです）。",
                ephemeral=True)
        before = await self.app.reveal.get_threshold()
        await self.app.repos.settings.set("reaction_threshold", str(count), interaction.user.id)
        await self.app.repos.audit.log(interaction.user.id, "set_threshold", str(count), "ok")
        await self.app.changes.record("threshold", "開示に必要なリアクション数（Bot の1個を含む）", f"{before}個",
                                      f"{count}個", interaction.user.id)
        await interaction.response.send_message(
            f"✅ 開示リアクション数を **{count}** に変更しました。{APPLIES_TO_NEW}", ephemeral=True)

    @app_commands.command(name="set_weekly_reveal", description="週次強制開示の設定を変更します (管理者)")
    @app_commands.guild_only()
    @app_commands.describe(enabled="有効にするか", count="開示する投稿数（1以上）",
                           weekday="開示曜日（0=月 1=火 2=水 3=木 4=金 5=土 6=日）",
                           hour="開示時刻の時（0〜23, JST）", minute="開示時刻の分（0〜59）")
    async def set_weekly_reveal(self, interaction: discord.Interaction, enabled: bool, count: int,
                                weekday: int, hour: int, minute: int):
        """週次開示の設定を変更する（検証は旧版と同じ）。"""
        if not await self.app.guard(interaction, "admin", "set_weekly_reveal"):
            return
        for ok, msg in ((count >= 1, "❌ count は 1 以上の値を指定してください。"),
                        (0 <= weekday <= 6, "❌ weekday は 0〜6 で指定してください。"),
                        (0 <= hour <= 23, "❌ hour は 0〜23 で指定してください。"),
                        (0 <= minute <= 59, "❌ minute は 0〜59 で指定してください。")):
            if not ok:
                return await interaction.response.send_message(msg, ephemeral=True)
        before = weekly_text(await self.app.repos.settings.weekly_settings())
        await self.app.repos.settings.set_weekly(enabled, count, weekday, hour, minute, interaction.user.id)
        after = weekly_text(await self.app.repos.settings.weekly_settings())
        await self.app.changes.record("weekly", "週次の抽選による開示", before, after, interaction.user.id)
        await self.app.repos.audit.log(interaction.user.id, "set_weekly_reveal", None, "ok",
                                       f"enabled={enabled} count={count} {weekday} {hour}:{minute}")
        await interaction.response.send_message(
            (f"✅ 週次強制開示を **有効** に設定しました。\n　毎週 **{WEEKDAYS[weekday]}曜日 {hour:02}:{minute:02} JST** に "
             f"**{count}件** を開示します。\n" if enabled else "✅ 週次強制開示を **無効** に設定しました。\n") + APPLIES_TO_NEW,
            ephemeral=True)

    @app_commands.command(name="show_settings", description="現在の Bot 設定を確認します (管理者)")
    @app_commands.guild_only()
    async def show_settings(self, interaction: discord.Interaction):
        """設定の一覧を表示する。"""
        if not await self.app.guard(interaction, "admin", "show_settings"):
            return
        a = self.app
        threshold = await a.reveal.get_threshold()
        cfg = await a.repos.settings.weekly_settings()
        embed = discord.Embed(title="⚙️ Bot 設定", color=discord.Color.blurple())
        embed.add_field(name="開示リアクション数", value=str(threshold), inline=True)
        embed.add_field(name="対象絵文字", value=a.config.target_emoji, inline=True)
        embed.add_field(name="投稿チャンネル ID", value=str(a.config.post_channel_id), inline=False)
        embed.add_field(name="開示チャンネル ID", value=str(a.config.reveal_channel_id), inline=False)
        embed.add_field(name="週次強制開示", value="有効" if cfg["weekly_reveal_enabled"] else "無効", inline=True)
        embed.add_field(name="週次開示スケジュール",
                        value=f"{WEEKDAYS[cfg['weekly_reveal_weekday']]}曜 {cfg['weekly_reveal_hour']:02}:"
                              f"{cfg['weekly_reveal_minute']:02} JST, {cfg['weekly_reveal_count']}件", inline=True)
        embed.add_field(name="投稿者 ID の保存", value=f"{a.config.retention_days}日", inline=True)
        embed.add_field(name="サーバーのルール", value="あり" if a.rules.exists else "なし", inline=True)
        backups = a.backup.list()
        embed.add_field(name="バックアップ", value=f"{len(backups)}世代（最新: {backups[-1].name if backups else 'なし'}）",
                        inline=False)
        await interaction.response.send_message(embed=embed, ephemeral=True)

    @app_commands.command(name="set_rules", description="投稿ボタンの下に出す、サーバーのルールを書きます (管理者)")
    @app_commands.guild_only()
    async def set_rules(self, interaction: discord.Interaction):
        """追加ルールの入力画面を開く。公開の前に見本が出る。"""
        if not await self.app.guard(interaction, "admin", "set_rules"):
            return
        await interaction.response.send_modal(RulesModal(self.app))

    # ---------------- 投稿の停止 ----------------
    @app_commands.command(name="post_stop", description="その番号の投稿をした人の投稿を止めます。誰かは表示しません (管理者)")
    @app_commands.guild_only()
    @app_commands.describe(post_number="投稿番号（削除済みの投稿でも使えます）", period="止める期間",
                           reason="理由（止められた本人に表示します）")
    @app_commands.choices(period=[app_commands.Choice(name=label, value=hours) for hours, label in PERIODS.items()])
    async def post_stop(self, interaction: discord.Interaction, post_number: str,
                        period: app_commands.Choice[int], reason: app_commands.Range[str, 1, 200]):
        """投稿番号を指定して、投稿者を明かさずに止める。"""
        if not await self.app.guard(interaction, "admin", "post_stop"):
            return
        res = await self.app.restrictions.stop(interaction.user.id, post_number, period.value, reason)
        await interaction.response.send_message(res.message, ephemeral=True)

    @app_commands.command(name="post_resume", description="投稿の停止を解除します (管理者)")
    @app_commands.guild_only()
    @app_commands.describe(post_number="停止に使った投稿番号（/post_stop_list で確認）")
    async def post_resume(self, interaction: discord.Interaction, post_number: str):
        """投稿番号を指定した停止を解除する。"""
        if not await self.app.guard(interaction, "admin", "post_resume"):
            return
        res = await self.app.restrictions.resume(interaction.user.id, post_number)
        await interaction.response.send_message(res.message, ephemeral=True)

    @app_commands.command(name="post_stop_list", description="有効な投稿の停止を表示します (管理者)")
    @app_commands.guild_only()
    async def post_stop_list(self, interaction: discord.Interaction):
        """有効な停止を、投稿番号・期限・理由だけで表示する。"""
        if not await self.app.guard(interaction, "admin", "post_stop_list"):
            return
        res = await self.app.restrictions.list_active(interaction.user.id)
        await interaction.response.send_message(res.message[:1900], ephemeral=True,
                                                allowed_mentions=discord.AllowedMentions.none())

    @app_commands.command(name="reveal_recover", description="途中で止まった開示を直します。新しい開示はしません (管理者)")
    @app_commands.guild_only()
    @app_commands.describe(post_number="通知に書かれている投稿番号", action="開示チャンネルに出ているかどうかで選びます")
    @app_commands.choices(action=[app_commands.Choice(name="出ている（開示済みにする）", value="mark"),
                                  app_commands.Choice(name="出ていない（やり直す）", value="retry")])
    async def reveal_recover(self, interaction: discord.Interaction, post_number: str,
                             action: app_commands.Choice[str]):
        """Bot の停止などで「送信中」のまま残った投稿だけを直す。"""
        if not await self.app.guard(interaction, "admin", "reveal_recover"):
            return
        await interaction.response.defer(ephemeral=True)
        pid = parse_number(post_number)
        if pid is None:
            return await interaction.followup.send("❌ 番号は数字で入力してください。", ephemeral=True)
        res = await self.app.reveal.recover(interaction.user.id, pid, action.value == "mark")
        await interaction.followup.send(res.message, ephemeral=True)

    # ---------------- 運用・通報 ----------------
    @app_commands.command(name="backup_now", description="今すぐバックアップを作成します (Owner)")
    @app_commands.guild_only()
    async def backup_now(self, interaction: discord.Interaction):
        """手動バックアップ。"""
        if not await self.app.guard(interaction, "owner", "backup_now"):
            return
        await interaction.response.defer(ephemeral=True)
        path = await self.app.backup.run("manual", interaction.user.id)
        await interaction.followup.send(f"✅ バックアップを作成しました: `{path.name}`" if path
                                        else "❌ バックアップに失敗しました。ログを確認してください。", ephemeral=True)

    @app_commands.command(name="report_list", description="未対応の通報を表示します (管理者)")
    @app_commands.guild_only()
    async def report_list(self, interaction: discord.Interaction):
        """未対応の通報（通報者・投稿者は表示しない）。"""
        if not await self.app.guard(interaction, "admin", "report_list"):
            return
        res = await self.app.reports.list_open(interaction.user.id)
        await interaction.response.send_message(res.message[:1900], ephemeral=True)

    @app_commands.command(name="report_resolve", description="通報に対応します (管理者)")
    @app_commands.guild_only()
    @app_commands.describe(report_id="通報ID", action="対応内容", note="メモ（任意）")
    @app_commands.choices(action=[app_commands.Choice(name="対応不要(dismiss)", value="dismiss"),
                                  app_commands.Choice(name="投稿を削除(delete)", value="delete")])
    async def report_resolve(self, interaction: discord.Interaction, report_id: int,
                             action: app_commands.Choice[str], note: str = ""):
        """通報を処理済みにする（delete は投稿を削除表示にする）。"""
        if not await self.app.guard(interaction, "admin", "report_resolve"):
            return
        await interaction.response.defer(ephemeral=True)
        res = await self.app.reports.resolve(interaction.user.id, report_id, action.value, note)
        await interaction.followup.send(res.message, ephemeral=True)

    @app_commands.command(name="report_reporter", description="通報者を確認します (Owner・閲覧は記録されます)")
    @app_commands.guild_only()
    async def report_reporter(self, interaction: discord.Interaction, report_id: int):
        """通報者の確認（Ownerのみ、閲覧は監査ログに記録）。"""
        if not await self.app.guard(interaction, "owner", "report_reporter"):
            return
        res = await self.app.reports.reporter_of(interaction.user.id, report_id)
        await interaction.response.send_message(res.message, ephemeral=True,
                                                allowed_mentions=discord.AllowedMentions.none())
