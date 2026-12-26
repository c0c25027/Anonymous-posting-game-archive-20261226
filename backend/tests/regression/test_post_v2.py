"""投稿・削除・採番・メディア。旧版の見た目と番号体系を維持しつつ、競合と失敗時の整合性を検証する。"""
import asyncio
import types

import discord

from bot.services.media_service import PreparedMedia


async def test_numbering_starts_at_850_and_embed_format(world):
    a = await world.post.create(10, "first")
    b = await world.post.create(11, "second")
    assert (a.post_id, b.post_id) == (850, 851)
    first = next(iter(world.fake.post.messages.values()))
    emb = first.embeds[0]
    assert emb.author.name.startswith("No.0850  ") and emb.description == "first"
    assert emb.color == discord.Color.dark_blue()


async def test_only_latest_message_keeps_buttons_and_footer(world):
    await world.post.create(10, "first")
    await world.post.create(11, "second")
    msgs = list(world.fake.post.messages.values())
    assert any(e.get("view") is None and "embed" in e for e in msgs[0].edits)
    assert msgs[0].edits[-1]["embed"].footer.text is None
    assert msgs[1].embeds[0].footer.text == "下のボタンから投稿できます" and msgs[1].view is not None
    assert msgs[1].added == ["🔍"]
    assert await world.repos.settings.get_int("last_active_message_id", 0) == msgs[1].id


async def test_content_is_not_stored_in_db_but_author_is(world):
    res = await world.post.create(777, "secret body text")
    rows = await world.db.fetchall("SELECT * FROM posts")
    dumped = repr([tuple(r) for r in rows])
    assert "secret body text" not in dumped
    assert (await world.repos.posts.get(res.post_id))["author_id"] == "777"
    assert (await world.repos.posts.get(res.post_id))["anon_name"]


async def test_reply_uses_reference_and_falls_back_to_plain_post(world):
    a = await world.post.create(10, "a")
    b = await world.post.create(11, "b", reply_str=str(a.post_id))
    sent_b = world.fake.post.messages[int((await world.repos.posts.get(b.post_id))["message_id"])]
    assert sent_b.reference is not None
    await world.repos.posts.mark_deleted(a.post_id)
    c = await world.post.create(12, "c", reply_str=str(a.post_id))          # 削除済み → 通常投稿
    d = await world.post.create(12, "d", reply_str="99999")                 # 存在しない
    e = await world.post.create(12, "e", reply_str="abc")                   # 数字でない
    for r in (c, d, e):
        m = world.fake.post.messages[int((await world.repos.posts.get(r.post_id))["message_id"])]
        assert r.ok and m.reference is None


async def test_send_failure_rolls_back_allocation_and_number_is_reused(world):
    world.fake.post.fail_send = discord.HTTPException(types.SimpleNamespace(status=500, reason="x"), "x")
    res = await world.post.create(10, "x")
    assert not res.ok and res.error == "send"
    assert await world.repos.posts.count() == 0
    world.fake.post.fail_send = None
    ok = await world.post.create(10, "x")
    assert ok.post_id == 850                       # 欠番を作らない


async def test_previous_buttons_survive_when_new_send_fails(world):
    await world.post.create(10, "first")
    first = next(iter(world.fake.post.messages.values()))
    world.fake.post.fail_send = RuntimeError("x")
    await world.post.create(11, "second")
    assert first.view is not None                  # 送信失敗時にボタンが消えない（旧版は先に消していた）


async def test_channel_unavailable_fails_cleanly(world):
    world.fake.channels.pop(100)
    res = await world.post.create(10, "x")
    assert not res.ok and res.error == "channel" and await world.repos.posts.count() == 0


async def test_reaction_failure_does_not_fail_the_post(world, monkeypatch):
    orig = world.fake.post.send

    async def send(**kw):
        m = await orig(**kw)
        m.fail_reaction = True
        return m
    monkeypatch.setattr(world.fake.post, "send", send)
    res = await world.post.create(10, "x")
    assert res.ok and await world.repos.posts.count() == 1


async def test_db_confirm_failure_deletes_orphan_message_and_notifies(world, monkeypatch):
    async def broken(*a, **k):
        raise RuntimeError("db write failed")
    monkeypatch.setattr(world.repos.posts, "confirm", broken)
    res = await world.post.create(10, "x")
    assert not res.ok and res.error == "db"
    assert world.fake.post.messages == {} and await world.repos.posts.count() == 0
    assert any("投稿の保存に失敗" in n["title"] for n in await world.repos.notifs.all())


async def test_concurrent_posts_get_unique_sequential_numbers(world):
    results = await asyncio.gather(*[world.post.create(100 + i, f"p{i}") for i in range(8)])
    nums = sorted(r.post_id for r in results)
    assert nums == list(range(850, 858))
    with_buttons = [m for m in world.fake.post.messages.values() if m.view is not None]
    assert len(with_buttons) == 1                   # ボタンは最新の1件だけ
    assert await world.repos.settings.get_int("last_active_message_id", 0) == with_buttons[0].id


async def test_delete_own_flow_and_messages(world):
    r = await world.post.create(10, "mine")
    other = await world.post.delete_own(99, str(r.post_id))
    assert not other.ok and "他人の投稿は削除できません" in other.message
    assert not (await world.post.delete_own(10, "abc")).ok
    assert "存在しません" in (await world.post.delete_own(10, "99999")).message
    ok = await world.post.delete_own(10, str(r.post_id))
    assert ok.ok and (await world.repos.posts.get(r.post_id))["deleted"] == 1
    msg = next(iter(world.fake.post.messages.values()))
    assert msg.edits[-1]["embed"].description == "📝 *この投稿は投稿者によって削除されました*"
    assert msg.edits[-1]["attachments"] == []       # 添付も除去する
    assert "既に削除" in (await world.post.delete_own(10, str(r.post_id))).message


async def test_delete_when_discord_message_is_gone_still_marks_deleted(world):
    r = await world.post.create(10, "mine")
    world.fake.post.messages.clear()
    assert (await world.post.delete_own(10, str(r.post_id))).ok
    assert (await world.repos.posts.get(r.post_id))["deleted"] == 1


async def test_admin_custom_name_and_color(world):
    res = await world.post.create(1, "hi", anon_name="運営", color=discord.Color.gold())
    emb = next(iter(world.fake.post.messages.values())).embeds[0]
    assert emb.author.name == f"No.{res.post_id:04}  運営" and emb.color == discord.Color.gold()


async def test_media_post_uses_attachment_reference_and_records_media(world, tmp_path):
    img = tmp_path / "a.png"
    img.write_bytes(b"\x89PNG\r\n\x1a\n" + b"0" * 20)
    snd = tmp_path / "b.mp3"
    snd.write_bytes(b"ID3" + b"0" * 20)
    media = [PreparedMedia(str(img), "a.png", "image/png", "image", 28),
             PreparedMedia(str(snd), "b.mp3", "audio/mpeg", "audio", 23)]
    res = await world.post.create(10, "with media", media=media)
    msg = next(iter(world.fake.post.messages.values()))
    assert res.ok and msg.embeds[0].image.url == "attachment://a.png"
    assert [f.filename for f in msg.kwargs["files"]] == ["a.png", "b.mp3"]
    rows = await world.repos.posts.media_of(res.post_id)
    assert [(r["filename"], r["kind"]) for r in rows] == [("a.png", "image"), ("b.mp3", "audio")]
    assert all(r["attachment_id"] for r in rows)


async def test_reset_all_clears_everything_and_restarts_numbering(world):
    await world.post.create(10, "a")
    await world.post.create(10, "b")
    n = await world.repos.posts.reset_all()
    assert n == 2 and await world.repos.posts.count() == 0
    assert (await world.post.create(10, "c")).post_id == 1
