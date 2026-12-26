"""管理者が書く追加ルール。投稿ボタンの下に短文を置き、全文を本人にだけ見せる。"""
import types

import discord

from bot.cogs.admin_cog import AdminCog
from bot.ui.views import PostButtonView, RulesModal
from tests.interactions import UiInteraction, button

ADMIN = 1


async def no_wait(_):
    """待ち時間をなくします。"""


def rules_messages(world):
    return [m for m in world.fake.post.messages.values() if "content" in m.kwargs]


async def settle(world):
    await world.rules.drain()


async def write(world, short, full, uid=ADMIN):
    """/set_rules から公開までを、画面の操作で行う。"""
    ia = UiInteraction(uid)
    await AdminCog.set_rules.callback(AdminCog(types.SimpleNamespace(app=world)), ia)
    if ia.modal is None:
        return ia
    ia.modal.short._value, ia.modal.full._value = short, full
    send = UiInteraction(uid)
    await ia.modal.on_submit(send)
    press = UiInteraction(uid)
    await button(send.messages[0][1]["view"], "公開する").callback(press)
    return press


async def test_rules_are_placed_below_the_buttons_and_follow_new_posts(world):
    world.rules._sleep = no_wait
    await world.post.create(10, "最初")
    assert "更新しました" in (await write(world, "仲良く使いましょう", "全文です")).text
    for i in range(3):
        await world.post.create(10, f"投稿{i}")
        await settle(world)
    messages = list(world.fake.post.messages.values())
    assert len(rules_messages(world)) == 1 and messages[-1] is rules_messages(world)[0]   # いつも1つだけ、最下部
    kw = messages[-1].kwargs
    assert "仲良く使いましょう" in kw["content"] and "管理者が書いたもの" in kw["content"]
    assert kw["silent"] is True and kw["allowed_mentions"].to_dict() == {"parse": []}
    assert messages[-2].view is not None and messages[-2].embeds[0].description == "投稿2"   # 投稿の見た目は変えない


async def test_nothing_changes_without_rules(world):
    world.rules._sleep = no_wait
    await world.post.create(10, "投稿")
    await settle(world)
    assert len(world.fake.post.messages) == 1
    assert "anon_rules_btn" not in {i.custom_id for i in PostButtonView.for_message(world).children}


async def test_full_text_is_shown_by_the_button_and_before_consent(world):
    await write(world, "短文", "全文はこちら")
    assert "anon_rules_btn" in {i.custom_id for i in PostButtonView.for_message(world).children}
    ia = UiInteraction(77)
    await PostButtonView(world).rules_button.callback(ia)
    assert "全文はこちら" in ia.text and ia.all_private()
    state = await world.consent.state(77)
    embeds = await world.consent.embeds(77, state)
    assert "完全な匿名ではありません" in embeds[0].description                                 # Bot の説明が先。管理者は消せない
    assert embeds[1].description == "全文はこちら" and "管理者が書いた" in embeds[1].title


async def test_change_is_told_to_posters_and_admins(world):
    await world.post.create(10, "投稿")
    await write(world, "新しいルール", "")
    state = await world.consent.state(10)
    assert state.kind == "changed" and state.changes[0].label == "サーバーのルール"
    assert len(await world.consent.embeds(10, state)) == 2                                    # 全文も一緒に見せる
    assert any("サーバーのルール" in n["body"] for n in await world.repos.notifs.all())
    await write(world, "新しいルール", "全文だけを足した")
    assert len((await world.consent.state(10)).changes) == 1


async def test_empty_rules_remove_the_message(world):
    await world.post.create(10, "投稿")
    await write(world, "ルール", "")
    assert len(rules_messages(world)) == 1
    await write(world, "", "")
    assert rules_messages(world) == [] and not world.rules.exists


async def test_only_admins_can_write_and_permission_is_checked_again(world):
    assert "権限" in (await write(world, "x", "", uid=999)).text and not world.rules.exists
    modal = RulesModal(world)
    modal.short._value, modal.full._value = "x", ""
    ia = UiInteraction(999)
    await modal.on_submit(ia)
    assert "権限" in ia.text and not world.rules.exists


async def test_rules_survive_a_restart_and_failures_do_not_stop_posting(world):
    await write(world, "短文", "全文")
    world.rules.short = world.rules.full = ""
    await world.rules.load()
    assert (world.rules.short, world.rules.full) == ("短文", "全文")
    world.rules._sleep = no_wait
    real = world.fake.post.send

    async def fail_for_rules(**kw):
        if "content" in kw:
            raise discord.DiscordException("x")
        return await real(**kw)
    world.fake.post.send = fail_for_rules
    assert (await world.post.create(10, "投稿")).ok
    await settle(world)
    assert await world.repos.settings.get_int("rules_message_id", 0) == 0
