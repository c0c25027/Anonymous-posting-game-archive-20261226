"""リアクション開示。旧版の条件を維持し、Unicode絵文字の不具合のみ意図的に修正する。"""
import asyncio
import types

import discord



def payload(mid, emoji="🔍", user=999, channel=100):
    return types.SimpleNamespace(user_id=user, message_id=mid, channel_id=channel,
                                 emoji=discord.PartialEmoji(name=emoji))


async def make(world, count, reaction="🔍"):
    res = await world.post.create(42, "hello")
    msg = world.fake.post.messages[int((await world.repos.posts.get(res.post_id))["message_id"])]
    msg.reactions = [types.SimpleNamespace(emoji=reaction, count=count)]
    return res.post_id, msg


async def test_unicode_emoji_now_reveals_at_threshold(world):
    """【意図的な変更】旧版では Unicode 絵文字だと一度も発動しなかった。"""
    pid, msg = await make(world, 9)
    res = await world.reveal.on_reaction_add(payload(msg.id))
    assert res and res.status == "revealed"
    row = await world.repos.posts.get(pid)
    assert row["revealed"] == 1 and row["revealed_at"] is not None
    embed = world.fake.reveal.sent[0]["embed"]
    assert embed.title == "🔍 開示請求！" and embed.fields[0].value == f"{pid:04}"
    assert embed.fields[1].value == "<@42>"


async def test_below_threshold_does_not_reveal(world):
    _, msg = await make(world, 8)
    assert await world.reveal.on_reaction_add(payload(msg.id)) is None
    assert world.fake.reveal.sent == []


async def test_threshold_is_configurable_and_inclusive(world):
    await world.repos.settings.set("reaction_threshold", "5")
    _, msg = await make(world, 5)
    assert (await world.reveal.on_reaction_add(payload(msg.id))).status == "revealed"


async def test_custom_emoji_reveals(world):
    world.reveal.config = world.config.__class__(**{**world.config.__dict__, "target_emoji": "<:eye:4242>"})
    pid, msg = await make(world, 9, reaction=discord.PartialEmoji(name="eye", id=4242))
    p = types.SimpleNamespace(user_id=999, message_id=msg.id, channel_id=100,
                              emoji=discord.PartialEmoji(name="eye", id=4242))
    assert (await world.reveal.on_reaction_add(p)).status == "revealed"


async def test_ignored_cases(world):
    pid, msg = await make(world, 20)
    assert await world.reveal.on_reaction_add(payload(msg.id, user=1)) is None          # Bot自身
    assert await world.reveal.on_reaction_add(payload(msg.id, emoji="👍")) is None      # 別の絵文字
    assert await world.reveal.on_reaction_add(payload(msg.id, channel=555)) is None     # 別チャンネル
    assert await world.reveal.on_reaction_add(payload(123456)) is None                  # 投稿ではない
    await world.repos.posts.mark_deleted(pid)
    assert await world.reveal.on_reaction_add(payload(msg.id)) is None                  # 削除済み
    assert world.fake.reveal.sent == []


async def test_already_revealed_is_ignored(world):
    pid, msg = await make(world, 20)
    await world.reveal.on_reaction_add(payload(msg.id))
    assert await world.reveal.on_reaction_add(payload(msg.id)) is None
    assert len(world.fake.reveal.sent) == 1


async def test_concurrent_reactions_reveal_exactly_once(world):
    """二重開示防止: 同時に10件のイベントが来ても開示は1回。"""
    _, msg = await make(world, 20)
    results = await asyncio.gather(*[world.reveal.on_reaction_add(payload(msg.id)) for _ in range(10)])
    assert len(world.fake.reveal.sent) == 1
    assert sum(1 for r in results if r and r.status == "revealed") == 1


async def test_send_failure_restores_state_records_history_and_notifies(world):
    pid, msg = await make(world, 20)
    world.fake.reveal.fail_send = RuntimeError("discord down")
    res = await world.reveal.on_reaction_add(payload(msg.id))
    assert res.status == "failed"
    assert (await world.repos.posts.get(pid))["revealed"] == 0          # 元に戻る
    hist = await world.db.fetchall("SELECT status FROM reveal_history WHERE post_id=?", (pid,))
    assert [h["status"] for h in hist] == ["failed"]
    assert any("開示処理に失敗" in n["title"] for n in await world.repos.notifs.all())
    # 復旧後は再び開示できる
    world.fake.reveal.fail_send = None
    assert (await world.reveal.on_reaction_add(payload(msg.id))).status == "revealed"


async def test_original_message_deleted_leaves_unrevealed(world):
    pid, msg = await make(world, 20)
    del world.fake.post.messages[msg.id]
    # リアクション経路では元メッセージ取得で NotFound → 開示されない
    assert await world.reveal.on_reaction_add(payload(msg.id)) is None
    assert (await world.repos.posts.get(pid))["revealed"] == 0


async def test_deleted_post_is_never_revealed_by_any_method(world):
    """【意図的な変更】旧版までは、削除済みの投稿も強制開示できた。強制開示は廃止し、どの方法でも開示しない。"""
    pid, _ = await make(world, 0)
    await world.repos.posts.mark_deleted(pid)
    for method in ("reaction", "weekly"):
        assert (await world.reveal.reveal(pid, method)).status == "not_claimable"
    assert world.fake.reveal.sent == []


async def test_normal_paths_cannot_take_stuck_post(world):
    pid, _ = await make(world, 0)
    await world.db.execute("UPDATE posts SET revealed=2 WHERE post_id=?", (pid,))
    assert (await world.reveal.reveal(pid, "weekly")).status == "not_claimable"


def use_emoji(world, text):
    """開示の絵文字を変えた状態にする。"""
    config = world.config.__class__(**{**world.config.__dict__, "target_emoji": text})
    world.reveal.config = world.post.config = config


async def test_custom_emoji_is_put_on_the_post_in_the_form_discord_accepts(world):
    for text in ("<:eye:4242>", "<a:eye:4242>"):
        use_emoji(world, text)
        _, msg = await make(world, 1)
        assert msg.added == ["eye:4242"], text


async def test_animated_or_renamed_custom_emoji_is_still_the_same_emoji(world):
    """サーバーで絵文字の名前を変えても、リアクションを数え続ける。"""
    use_emoji(world, "<a:eye:4242>")
    now = discord.PartialEmoji(name="new_name", id=4242, animated=True)
    _, msg = await make(world, 9, reaction=now)
    p = types.SimpleNamespace(user_id=999, message_id=msg.id, channel_id=100, emoji=now)
    assert (await world.reveal.on_reaction_add(p)).status == "revealed"


async def test_same_name_but_another_custom_emoji_does_not_count(world):
    use_emoji(world, "<:eye:4242>")
    other = discord.PartialEmoji(name="eye", id=9999)
    _, msg = await make(world, 9, reaction=other)
    p = types.SimpleNamespace(user_id=999, message_id=msg.id, channel_id=100, emoji=other)
    assert await world.reveal.on_reaction_add(p) is None and world.fake.reveal.sent == []


async def test_emoji_with_and_without_the_variation_mark_are_the_same(world):
    use_emoji(world, "❤")
    _, msg = await make(world, 9, reaction="❤️")
    assert (await world.reveal.on_reaction_add(payload(msg.id, emoji="❤️"))).status == "revealed"


async def test_admins_are_told_once_when_the_emoji_cannot_be_added(world):
    use_emoji(world, "<:gone:4242>")
    await world.repos.admins.upsert(1000, "owner", 1000)
    original = world.fake.post.send

    async def send(**kw):
        msg = await original(**kw)
        msg.fail_reaction = True
        return msg
    world.fake.post.send = send
    for text in ("a", "b"):
        assert (await world.post.create(42, text)).ok
    rows = await world.db.fetchall("SELECT recipient_id, body FROM notification_queue WHERE title LIKE '開示の絵文字%'")
    assert sorted(int(r["recipient_id"]) for r in rows) == sorted(await world.repos.admins.recipients("critical")) != []  # 1人1回
    assert "TARGET_EMOJI" in rows[0]["body"] and "<@42>" not in rows[0]["body"]
