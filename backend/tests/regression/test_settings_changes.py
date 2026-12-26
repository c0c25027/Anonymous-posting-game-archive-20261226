"""設定の変更を、管理者へ知らせる。"""
import types
from dataclasses import replace

from bot.cogs.admin_cog import AdminCog
from tests.conftest import make_app
from tests.interactions import UiInteraction

ADMIN = 1


async def notices(app):
    return [n["body"] for n in await app.repos.notifs.all() if n["title"] == "設定が変更されました"]


async def test_threshold_and_weekly_changes_are_sent_to_admins(world):
    cog = AdminCog(types.SimpleNamespace(app=world))
    await AdminCog.set_threshold.callback(cog, UiInteraction(ADMIN), 5)
    await AdminCog.set_weekly_reveal.callback(cog, UiInteraction(ADMIN), True, 2, 5, 20, 30)
    first, second = await notices(world)
    assert "変更前: 9個" in first and "変更後: 5個" in first and f"<@{ADMIN}>" in first
    assert "変更前: 行いません" in second and "毎週土曜日 20:30（日本時間）に2件" in second


async def test_same_value_is_not_a_change(world):
    await AdminCog.set_threshold.callback(AdminCog(types.SimpleNamespace(app=world)), UiInteraction(ADMIN), 9)
    assert await notices(world) == []


async def test_non_admin_cannot_change_and_nothing_is_recorded(world):
    ia = UiInteraction(999)
    await AdminCog.set_threshold.callback(AdminCog(types.SimpleNamespace(app=world)), ia, 5)
    assert "権限" in ia.text and await notices(world) == [] and await world.reveal.get_threshold() == 9


async def test_env_changes_are_found_at_startup_but_not_on_the_first_run(config):
    app = await make_app(config)
    assert await notices(app) == []
    await app.close()
    app = await make_app(replace(config, target_emoji="👀", retention_days=30))
    bodies = await notices(app)
    assert len(bodies) == 2 and any("変更前: 🔍" in b and "変更後: 👀" in b for b in bodies)
    assert any("90日" in b and "30日" in b for b in bodies) and all("設定ファイル" in b for b in bodies)
    await app.close()
    app = await make_app(replace(config, target_emoji="👀", retention_days=30))
    assert len(await notices(app)) == 2                                            # 同じ値なら、もう知らせない
    await app.close()


async def test_threshold_below_the_limit_is_raised_when_updated(config):
    app = await make_app(config)
    await app.repos.settings.set("reaction_threshold", "2")
    await app.close()
    app = await make_app(config)
    assert await app.reveal.get_threshold() == 4 and await app.repos.settings.get("reaction_threshold") == "4"
    assert any("変更前: 2個" in b and "変更後: 4個" in b for b in await notices(app))
    await app.close()
