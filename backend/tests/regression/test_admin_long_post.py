"""管理者投稿の長文化（機能2）。一般ユーザーの上限は変えず、長文でもボタンの付け替えが同じように動く。"""
import discord

from bot.ui.views import ADMIN_POST_MAX_CHARS, AdminCustomModal, AnonModal, MediaModal
from tests.integration.test_app_and_guard import FakeInteraction

LONG = "あ" * ADMIN_POST_MAX_CHARS


def last_message(world):
    return list(world.fake.post.messages.values())[-1]


def modal_with(world, text, name="運営"):
    modal = AdminCustomModal(world)
    modal.custom_name._value = name
    modal.content._value = text
    modal.reply_id._value = ""
    return modal


async def test_limits_are_4000_for_admins_and_140_for_everyone_else(world):
    admin = AdminCustomModal(world)
    assert admin.content.max_length == ADMIN_POST_MAX_CHARS == 4000
    assert AnonModal(world).content.max_length == 140
    assert MediaModal(world).content.max_length == 140


async def test_4000_char_admin_post_is_published_within_discord_embed_limits(world):
    ia = FakeInteraction(1, guild_id=555)
    await modal_with(world, LONG).on_submit(ia)
    assert ia.sent == ["✅ 名前: 運営 で No.0850 を投稿しました。"]
    emb = last_message(world).embeds[0]
    assert emb.description == LONG
    assert len(emb.description) <= 4096 and len(emb) <= 6000        # Embed の説明・全体の上限（discord.py のソース）
    assert emb.color == discord.Color.gold() and emb.author.name == "No.0850  運営"


async def test_long_post_still_moves_buttons_and_the_active_message(world):
    await world.post.create(10, "短い投稿")
    await modal_with(world, LONG).on_submit(FakeInteraction(1, guild_id=555))
    first, second = world.fake.post.messages.values()
    assert first.view is None and second.view is not None
    assert first.edits[-1]["embed"].footer.text is None             # 直前のメッセージから、ボタンとフッターが外れる
    assert await world.repos.settings.get_int("last_active_message_id", 0) == second.id
    assert second.added == ["🔍"] and len(await world.repos.posts.media_of(851)) == 0


async def test_over_limit_is_rejected_on_the_server_side_too(world):
    """クライアントの max_length を迂回した場合も、投稿しない（サーバー側の検査）。"""
    ia = FakeInteraction(1, guild_id=555)
    await modal_with(world, LONG + "あ").on_submit(ia)
    assert "4000 文字以内" in ia.sent[0] and "分けて" in ia.sent[0]
    assert world.fake.post.messages == {} and await world.repos.posts.count() == 0


async def test_non_admin_cannot_use_the_admin_modal_even_with_a_long_text(world):
    ia = FakeInteraction(12345, guild_id=555)
    await modal_with(world, LONG).on_submit(ia)
    assert "権限" in ia.sent[0] and await world.repos.posts.count() == 0
