"""サポート・FAQ の管理コマンド（Admin 以上）。質問者の ID は、どのコマンドにも出さない。"""
from __future__ import annotations

import logging

import discord
from discord import app_commands
from discord.ext import commands

from ..services.common import split_text
from ..ui.views import SupportAnswerModal

log = logging.getLogger(__name__)
_PREVIEW = 120  # 一覧で見せる質問・回答の長さ（超えた分は省略する）


def _short(text: str) -> str:
    """一覧用に、改行をつぶして長さを切り詰める。"""
    flat = " ".join(text.split())
    return flat if len(flat) <= _PREVIEW else flat[:_PREVIEW] + "…"


class SupportCog(commands.Cog):
    """FAQ の一覧・削除、サポートの未回答の一覧・回答・閉じる・公開への切り替え。"""

    def __init__(self, bot: commands.Bot):
        self.bot = bot

    @property
    def app(self):
        """App への参照。"""
        return self.bot.app  # type: ignore[attr-defined]

    async def _reply_long(self, interaction: discord.Interaction, text: str) -> None:
        """長い文を、2000 字を超えないように分けて、本人にだけ返す。"""
        chunks = split_text(text)
        await interaction.response.send_message(chunks[0], ephemeral=True,
                                                allowed_mentions=discord.AllowedMentions.none())
        for extra in chunks[1:]:
            await interaction.followup.send(extra, ephemeral=True, allowed_mentions=discord.AllowedMentions.none())

    @app_commands.command(name="faq_list", description="FAQ の一覧を表示します (管理者)")
    @app_commands.guild_only()
    async def faq_list(self, interaction: discord.Interaction):
        """登録済みの FAQ を、番号つきで表示する。"""
        if not await self.app.guard(interaction, "admin", "faq.list"):
            return
        rows = await self.app.repos.support.list_faq()
        text = "\n\n".join(f"**#{r['id']}** Q. {_short(r['question'])}\nA. {_short(r['answer'])}" for r in rows)
        await self._reply_long(interaction, text or "FAQ はまだありません。")

    @app_commands.command(name="faq_remove", description="FAQ を削除します (管理者)")
    @app_commands.guild_only()
    @app_commands.describe(faq_id="削除する FAQ の番号（/faq_list で確認）")
    async def faq_remove(self, interaction: discord.Interaction, faq_id: int):
        """FAQ を 1 件削除する（マニュアルの末尾から消える）。"""
        if not await self.app.guard(interaction, "admin", "faq.remove"):
            return
        ok = await self.app.repos.support.remove_faq(faq_id)
        await self.app.repos.audit.log(interaction.user.id, "faq.remove", f"#{faq_id}", "ok" if ok else "error")
        await interaction.response.send_message(
            f"✅ FAQ #{faq_id} を削除しました。" if ok else "⚠️ その番号の FAQ はありません。", ephemeral=True)

    @app_commands.command(name="support_list", description="未回答の質問と、届いていない回答を表示します (管理者)")
    @app_commands.guild_only()
    async def support_list(self, interaction: discord.Interaction):
        """チケット番号と質問文だけを表示する（質問者の ID・名前は表示しない）。"""
        if not await self.app.guard(interaction, "admin", "support.list"):
            return
        repo = self.app.repos.support
        opened, undelivered = await repo.list_open(), await repo.list_undelivered()
        parts = []
        if opened:
            parts.append("**未回答**\n" + "\n".join(f"#{r['ticket_no']} {_short(r['question'])}" for r in opened))
        if undelivered:
            parts.append("**届いていない回答**（`/support_publish` で全体公開、`/support_close` で閉じる）\n" + "\n".join(
                f"#{r['ticket_no']} {_short(r['question'])}（{'非公開' if r['visibility'] == 'private' else '公開'}）"
                for r in undelivered))
        await self._reply_long(interaction, "\n\n".join(parts) or "未回答の質問はありません。")

    @app_commands.command(name="support_answer", description="質問に回答します（DM のボタンが使えないとき） (管理者)")
    @app_commands.guild_only()
    @app_commands.describe(ticket_no="回答するチケットの番号（/support_list で確認）")
    async def support_answer(self, interaction: discord.Interaction, ticket_no: int):
        """未回答のチケットについて、回答の入力画面を開く（DM の「回答する」ボタンと同じ画面）。"""
        if not await self.app.guard(interaction, "admin", "support.answer.open"):
            return
        row = await self.app.repos.support.get(ticket_no)
        if row is None or row["status"] != "open":
            await interaction.response.send_message("⚠️ このチケットは、存在しないか、すでに回答済み・閉じられています。",
                                                    ephemeral=True)
            return
        await interaction.response.send_modal(SupportAnswerModal(self.app, ticket_no, row["question"]))

    @app_commands.command(name="support_close", description="質問に回答せず閉じます (管理者)")
    @app_commands.guild_only()
    @app_commands.describe(ticket_no="閉じるチケットの番号")
    async def support_close(self, interaction: discord.Interaction, ticket_no: int):
        """未回答、または届いていない回答のチケットを閉じる（質問者の ID も破棄される）。"""
        if not await self.app.guard(interaction, "admin", "support.close"):
            return
        res = await self.app.support.close(interaction.user.id, ticket_no)
        await interaction.response.send_message(res.message, ephemeral=True)

    @app_commands.command(name="support_publish", description="届かなかった回答を、全体公開に切り替えます (管理者)")
    @app_commands.guild_only()
    @app_commands.describe(ticket_no="切り替えるチケットの番号")
    async def support_publish(self, interaction: discord.Interaction, ticket_no: int):
        """届いていない回答を、運営のメッセージとして出し、FAQ に登録する。"""
        if not await self.app.guard(interaction, "admin", "support.publish"):
            return
        await interaction.response.defer(ephemeral=True)
        res = await self.app.support.publish(interaction.user.id, ticket_no)
        await interaction.followup.send(res.message, ephemeral=True)
