"""通常の投稿の見た目を、完全一致で固定する特性化テスト。"""
import discord

EXPECTED = {
    "type": "rich",
    "description": "こんにちは",
    "color": discord.Color.dark_blue().value,
    "author": {"name": "No.0850  珊瑚色の猫"},
    "footer": {"text": "下のボタンから投稿できます"},
    "flags": 0,
}


def normalized(embed: discord.Embed) -> dict:
    """比較用に Embed を辞書にする（投稿時刻は毎回変わるので除く）。"""
    d = embed.to_dict()
    d.pop("timestamp", None)
    return d


async def post(world, text):
    res = await world.post.create(10, text, anon_name="珊瑚色の猫")
    assert res.ok
    msg = next(iter(world.fake.post.messages.values()))
    return msg


async def test_plain_post_embed_is_exactly_this(world):
    msg = await post(world, "こんにちは")
    assert normalized(msg.embeds[0]) == EXPECTED
    assert "fields" not in normalized(msg.embeds[0])
    assert msg.added == ["🔍"] and msg.view is not None
    assert set(msg.kwargs) == {"embed", "view"}                 # 添付なしの通常投稿は embed と view のみ


async def test_previous_message_edit_keeps_the_embed_but_removes_footer_and_buttons(world):
    await post(world, "こんにちは")
    await world.post.create(11, "二つ目", anon_name="紅の鳳凰")
    first = next(iter(world.fake.post.messages.values()))
    edit = first.edits[-1]
    assert edit["view"] is None
    assert normalized(edit["embed"]) == {**EXPECTED, "footer": {}}   # フッターだけが空になる


async def test_delete_mask_replaces_description_and_color_only(world):
    res = await world.post.create(10, "削除する本文", anon_name="珊瑚色の猫")
    await world.post.delete_own(10, str(res.post_id))
    msg = next(iter(world.fake.post.messages.values()))
    d = normalized(msg.edits[-1]["embed"])
    assert d["description"] == "📝 *この投稿は投稿者によって削除されました*"
    assert d["color"] == discord.Color.light_gray().value and "fields" not in d
    assert msg.edits[-1]["attachments"] == []


async def test_deleting_an_old_post_also_removes_the_extra_field(world):
    """以前の版の川柳検出が足した欄には、本文の一部が入っている。削除したら、欄も消す。"""
    res = await world.post.create(10, "本文", anon_name="珊瑚色の猫")
    msg = next(iter(world.fake.post.messages.values()))
    msg.embeds[0].add_field(name="575", value="本文の一部")
    await world.post.delete_own(10, str(res.post_id))
    assert not msg.edits[-1]["embed"].fields
