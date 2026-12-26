"""Discord へ接続せずに、コマンド定義・永続ビュー・動的ボタンが正しく組み上がることを検証する。

実際の Discord への登録・動作は検証していない（実環境でのテストが別途必要）。
"""
import discord
from discord.ext import commands

from bot.cogs.admin_cog import AdminCog
from bot.cogs.events_cog import EventsCog
from bot.cogs.post_cog import PostCog
from bot.ui.views import PostButtonView

EXPECTED = {
    "admin_add", "admin_remove", "admin_list", "admin_notify", "admin_test",
    "setup_anon", "anon_custom", "reset_count", "set_threshold", "set_weekly_reveal", "set_rules", "show_settings",
    "post_stop", "post_resume", "post_stop_list", "reveal_recover", "backup_now", "report_list", "report_resolve", "report_reporter",
    "delete_post", "anon_post_image", "report", "my_data",
}


async def build(world):
    bot = commands.Bot(command_prefix=commands.when_mentioned, intents=discord.Intents.default())
    bot.app = world
    for cog in (PostCog(bot), AdminCog(bot), EventsCog(bot)):
        await bot.add_cog(cog)
    return bot


async def test_all_commands_register_with_valid_schema_and_are_guild_only(world):
    bot = await build(world)
    try:
        cmds = {c.name: c for c in bot.tree.get_commands()}
        assert set(cmds) == EXPECTED
        for name, c in cmds.items():
            payload = c.to_dict(bot.tree)                 # Discord へ送る定義を生成（長さ・型の検証を通る）
            assert payload["name"] == name and len(payload["description"]) <= 100
            assert c.guild_only is True, name             # DM から実行できない
    finally:
        await bot.close()


async def test_post_button_view_is_persistent_with_v1_custom_ids(world):
    view = PostButtonView(world)
    assert view.is_persistent()
    ids = {item.custom_id for item in view.children}
    assert {"anon_post_btn", "anon_image_post_btn"} <= ids         # 既存メッセージのボタンが動き続ける
    assert ids == {"anon_post_btn", "anon_image_post_btn", "anon_manage_btn", "anon_manual_btn", "anon_rules_btn"}
    assert {i.custom_id for i in PostButtonView.for_message(world).children} == ids - {"anon_rules_btn"}  # ルールがないとき


async def test_events_cog_loops_start_and_stop(world):
    bot = commands.Bot(command_prefix=commands.when_mentioned, intents=discord.Intents.default())
    bot.app = world
    cog = EventsCog(bot)
    await bot.add_cog(cog)
    assert cog.weekly_loop.is_running() and cog.notify_loop.is_running() and cog.maintenance_loop.is_running()
    await bot.remove_cog("EventsCog")
    await bot.close()


async def test_main_bot_uses_default_intents_only(world):
    import main
    b = main.AnonBot(world.config)
    assert not b.intents.members and not b.intents.message_content and not b.intents.presences
    assert b.intents.guild_reactions   # リアクション開示に必要な分だけ


async def test_close_is_safe_when_startup_failed_before_app_exists(world):
    """マイグレーション失敗などで app を作る前に終了しても、close が例外を出さない。"""
    import main
    b = main.AnonBot(world.config)
    await b.close()
