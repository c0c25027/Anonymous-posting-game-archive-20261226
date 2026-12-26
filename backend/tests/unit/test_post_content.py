"""PostContentFetcher（投稿の本文の取得）のテスト。本文は保存せず、失敗の種類を区別して返す。"""
import asyncio
import datetime
import logging
import types

import discord
import pytest

from bot.services.post_content import MAX_ATTEMPTS, ContentStatus
from bot.utils.logging_setup import JsonFormatter

UTC = datetime.timezone.utc
AUTHOR = 4242424242
BODY = "これは取得される本文です"


def http_error(status):
    """指定の HTTP ステータスの discord.HTTPException を作る。"""
    return discord.HTTPException(types.SimpleNamespace(status=status, reason="x"), "x")


def forbidden():
    return discord.Forbidden(types.SimpleNamespace(status=403, reason="x"), "x")


async def make_post(world, text=BODY, author=AUTHOR, **kw):
    res = await world.post.create(author, text, **kw)
    assert res.ok
    return res.post_id


def spy_fetch(world, behavior=None):
    """投稿チャンネルの fetch_message を、呼び出し記録つきで差し替える。"""
    calls = {"n": 0, "active": 0, "max_active": 0}
    real = world.fake.post.fetch_message

    async def wrapper(mid):
        calls["n"] += 1
        calls["active"] += 1
        calls["max_active"] = max(calls["max_active"], calls["active"])
        try:
            await asyncio.sleep(0.02)                   # 並列に呼ばれていれば、ここで必ず重なる（DB の待ちより十分に長くする）
            if behavior:
                return await behavior(calls["n"], mid, real)
            return await real(mid)
        finally:
            calls["active"] -= 1
    world.fake.post.fetch_message = wrapper
    return calls


@pytest.fixture
def sleeps(world):
    """再試行の待ち時間を、実際には待たずに記録する。"""
    recorded = []

    async def fake_sleep(sec):
        recorded.append(sec)
    world.content._sleep = fake_sleep
    return recorded


# ---- 5つの区別（正常・削除済み・存在しない・権限なし・通信エラー） ----
async def test_ok_returns_body_without_storing_it(world):
    pid = await make_post(world)
    c = await world.content.fetch(pid)
    assert c.ok and c.status is ContentStatus.OK and c.text == BODY
    assert c.reply_to is None and c.has_media is False and c.jump_url


async def test_deleted_post_never_asks_discord(world):
    pid = await make_post(world)
    await world.repos.posts.mark_deleted(pid)
    calls = spy_fetch(world)
    c = await world.content.fetch(pid)
    assert c.status is ContentStatus.DELETED and c.text is None and calls["n"] == 0


async def test_message_missing_on_discord_is_not_found(world):
    pid = await make_post(world)
    world.fake.post.messages.clear()
    c = await world.content.fetch(pid)
    assert c.status is ContentStatus.NOT_FOUND and c.text is None


async def test_forbidden_is_reported_and_notified_once_per_week(world):
    pid = await make_post(world)

    async def deny(n, mid, real):
        raise forbidden()
    spy_fetch(world, deny)
    world.content._clock = lambda: datetime.datetime(2026, 11, 18, tzinfo=UTC)
    for _ in range(3):
        assert (await world.content.fetch(pid)).status is ContentStatus.FORBIDDEN
    notes = [n for n in await world.repos.notifs.all() if "権限不足" in n["title"]]
    assert len(notes) == 1                                       # 同じ週は、キューの重複防止キーで1回だけ
    assert AUTHOR.__str__() not in notes[0]["body"] and BODY not in notes[0]["body"]
    world.content._clock = lambda: datetime.datetime(2026, 11, 25, tzinfo=UTC)   # 翌週
    await world.content.fetch(pid)
    assert len([n for n in await world.repos.notifs.all() if "権限不足" in n["title"]]) == 2


async def test_network_error_is_retried_up_to_the_limit_then_reported(world, sleeps):
    pid = await make_post(world)

    async def fail(n, mid, real):
        raise http_error(500)
    calls = spy_fetch(world, fail)
    c = await world.content.fetch(pid)
    assert c.status is ContentStatus.ERROR and calls["n"] == MAX_ATTEMPTS and sleeps == [1.0, 2.0]


# ---- 再試行の詳細 ----
async def test_transient_error_recovers_on_retry(world, sleeps):
    pid = await make_post(world)

    async def flaky(n, mid, real):
        if n < 3:
            raise http_error(503)
        return await real(mid)
    spy_fetch(world, flaky)
    assert (await world.content.fetch(pid)).text == BODY and sleeps == [1.0, 2.0]


@pytest.mark.parametrize("exc", [lambda: http_error(400), lambda: discord.NotFound(
    types.SimpleNamespace(status=404, reason="x"), "x"), forbidden])
async def test_client_errors_are_not_retried(world, sleeps, exc):
    pid = await make_post(world)

    async def fail(n, mid, real):
        raise exc()
    calls = spy_fetch(world, fail)
    await world.content.fetch(pid)
    assert calls["n"] == 1 and sleeps == []


async def test_rate_limit_and_timeouts_are_retried(world, sleeps):
    pid = await make_post(world)

    async def flaky(n, mid, real):
        if n == 1:
            raise http_error(429)
        if n == 2:
            raise asyncio.TimeoutError
        return await real(mid)
    spy_fetch(world, flaky)
    assert (await world.content.fetch(pid)).ok


# ---- 内容の取り出し ----
async def test_reply_target_is_resolved_from_the_discord_reference_not_the_db(world):
    a = await make_post(world, "返信される投稿")
    b = await make_post(world, "返信する投稿", reply_str=str(a))
    c = await make_post(world, "返信先なし")
    assert (await world.content.fetch(b)).reply_to == a
    assert (await world.content.fetch(c)).reply_to is None
    cols = [r["name"] for r in await world.db.fetchall("PRAGMA table_info(posts)")]
    assert not any("reply" in x for x in cols)                  # posts に返信先の列を足していない


async def test_reply_to_unknown_target_is_none(world):
    pid = await make_post(world)
    msg = next(iter(world.fake.post.messages.values()))
    msg.reference = types.SimpleNamespace(message_id=987654321)      # posts に無いメッセージへの返信
    assert (await world.content.fetch(pid)).reply_to is None


async def test_media_flag(world, tmp_path):
    from bot.services.media_service import PreparedMedia
    img = tmp_path / "a.png"
    img.write_bytes(b"\x89PNG\r\n\x1a\n" + b"0" * 20)
    pid = await make_post(world, media=[PreparedMedia(str(img), "a.png", "image/png", "image", 28)])
    assert (await world.content.fetch(pid)).has_media is True
    assert (await world.content.fetch(await make_post(world))).has_media is False


async def test_unknown_pending_or_embedless_posts_are_reported_not_raised(world):
    assert (await world.content.fetch(99999)).status is ContentStatus.NOT_FOUND
    pending = await world.repos.posts.allocate(1, "n")               # 送信前の仮採番
    assert (await world.content.fetch(pending)).status is ContentStatus.NOT_FOUND
    pid = await make_post(world)
    next(m for m in world.fake.post.messages.values()).embeds = []
    assert (await world.content.fetch(pid)).status is ContentStatus.ERROR
    world.fake.channels.pop(100)
    assert (await world.content.fetch(pid)).status is ContentStatus.ERROR


# ---- 直列取得・失敗の隔離 ----
async def test_fetch_many_is_sequential_and_one_failure_does_not_stop_the_rest(world, sleeps):
    ids = [await make_post(world, f"本文{i}", author=100 + i) for i in range(4)]
    del world.fake.post.messages[int((await world.repos.posts.get(ids[1]))["message_id"])]
    await world.repos.posts.mark_deleted(ids[2])
    calls = spy_fetch(world)
    got = [(pid, c.status) async for pid, c in world.content.fetch_many(ids)]
    assert got == [(ids[0], ContentStatus.OK), (ids[1], ContentStatus.NOT_FOUND),
                   (ids[2], ContentStatus.DELETED), (ids[3], ContentStatus.OK)]
    assert calls["max_active"] == 1                                 # 並列に取得しない


# ---- 匿名性: 保存しない・ログに出さない ----
async def test_body_and_author_never_reach_db_logs_or_notifications(world, caplog):
    pid = await make_post(world)

    async def fail(n, mid, real):
        raise http_error(500)
    ids = [pid, await make_post(world, "二つ目の本文", author=AUTHOR + 1)]
    with caplog.at_level(logging.DEBUG):
        _ = [x async for x in world.content.fetch_many(ids)]             # 成功
        spy_fetch(world, fail)
        world.content._sleep = lambda s: asyncio.sleep(0)
        _ = [x async for x in world.content.fetch_many(ids)]             # 通信エラー
    fmt = JsonFormatter()
    out = "\n".join(fmt.format(r) for r in caplog.records)
    assert "post contents fetched" in out                               # 件数と成否は出す
    for secret in (BODY, "二つ目の本文", str(AUTHOR), str(AUTHOR + 1)):
        assert secret not in out, secret
    dump = []
    for t in await world.db.fetchall("SELECT name FROM sqlite_master WHERE type='table'"):
        dump += [tuple(r) for r in await world.db.fetchall(f"SELECT * FROM {t['name']}")]  # noqa: S608
    assert BODY not in repr(dump) and "二つ目の本文" not in repr(dump)


# ---- 権限の確認 ----
async def test_missing_permissions_are_reported_once(world):
    world.fake.post.perms = {"view_channel": True, "read_message_history": False}
    assert await world.content.verify_permissions() == ["メッセージ履歴を読む"]
    assert await world.content.verify_permissions() == ["メッセージ履歴を読む"]
    notes = [n for n in await world.repos.notifs.all() if "権限が不足" in n["title"]]
    assert len(notes) == 1 and "メッセージ履歴を読む" in notes[0]["body"]


async def test_sufficient_permissions_are_silent(world):
    before = len(await world.repos.notifs.all())
    assert await world.content.verify_permissions() == []
    assert len(await world.repos.notifs.all()) == before


async def test_permission_check_is_skipped_when_unverifiable(world):
    world.fake.channels.pop(100)
    assert await world.content.verify_permissions() == []
