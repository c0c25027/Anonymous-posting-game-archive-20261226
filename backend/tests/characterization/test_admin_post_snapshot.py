"""管理者投稿（/anon_custom の経路）と各モーダルの現行の仕様を固定する特性化テスト。

管理者投稿の文字数の上限を緩める変更（機能2）の前に作成した。一般ユーザー向けのモーダルは、
今後も変わらない。管理者モーダルの上限とラベルだけは、変更に合わせて、このテストの期待値を更新する。
"""
import discord

from bot.ui.views import AdminCustomModal, AnonModal, MediaModal, PostButtonView


def label_of(modal, component):
    """入力欄に付いている見出しを返す。"""
    return next(i.text for i in modal.children if isinstance(i, discord.ui.Label) and i.component is component)


async def test_modal_limits_today(world):
    admin, anon, media = AdminCustomModal(world), AnonModal(world), MediaModal(world)
    # 【意図的な変更（機能2）】管理者の名前指定投稿だけ、140字から4000字へ緩めた
    assert admin.content.max_length == 4000 and label_of(admin, admin.content) == "内容 (4000文字まで)"
    assert (admin.custom_name.max_length, admin.reply_id.max_length) == (50, 10)
    assert (anon.content.max_length, anon.content.required) == (140, True)
    assert label_of(anon, anon.content) == "内容 (140文字まで)"
    assert (anon.reply_id.max_length, anon.reply_id.required) == (10, False)
    assert (media.content.max_length, media.content.required) == (140, False)


async def test_admin_post_embed_is_exactly_this(world):
    res = await world.post.create(1, "運営からのお知らせです", anon_name="運営", color=discord.Color.gold())
    assert res.ok
    msg = next(iter(world.fake.post.messages.values()))
    d = msg.embeds[0].to_dict()
    d.pop("timestamp")
    assert d == {"type": "rich", "description": "運営からのお知らせです", "flags": 0,
                 "color": discord.Color.gold().value, "author": {"name": "No.0850  運営"},
                 "footer": {"text": "下のボタンから投稿できます"}}
    assert msg.added == ["🔍"] and msg.view is not None


async def test_admin_post_moves_the_buttons_and_the_active_message_like_a_normal_post(world):
    await world.post.create(10, "first")
    await world.post.create(1, "admin", anon_name="運営", color=discord.Color.gold())
    first, second = world.fake.post.messages.values()
    assert first.view is None and second.view is not None
    assert await world.repos.settings.get_int("last_active_message_id", 0) == second.id


async def test_post_buttons_today(world):
    view = PostButtonView(world)
    # 既存の2つ（custom_id・ラベル・絵文字）は凍結。ほかは、意図した追加
    assert [i.custom_id for i in view.children] == ["anon_post_btn", "anon_image_post_btn", "anon_manage_btn",
                                                    "anon_manual_btn", "anon_rules_btn"]
    labels = {i.custom_id: (i.label, str(i.emoji)) for i in view.children}
    assert labels == {"anon_post_btn": ("匿名投稿する", "📝"), "anon_image_post_btn": ("メディア付き投稿する", "🖼️"),
                      "anon_manage_btn": (None, "📢"), "anon_manual_btn": ("ユーザーマニュアル", "📖"),
                      "anon_rules_btn": ("サーバーのルール", "📜")}
    rows = {i.custom_id: i.row for i in view.children}
    assert rows == {"anon_post_btn": 0, "anon_image_post_btn": 0, "anon_manage_btn": 0, "anon_manual_btn": 1,
                    "anon_rules_btn": 1}
