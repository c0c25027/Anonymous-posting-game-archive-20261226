"""障害系: 送信と確定の間・開示の途中で止まった場合の起動時照合と、DB障害時の挙動。"""
import discord
import pytest

from bot.database.connection import Database


async def test_pending_allocation_is_dropped_when_message_never_sent(world):
    pid = await world.repos.posts.allocate(10, "n")                      # 送信前に停止した状態
    report = await world.recovery.run()
    assert report.pending_dropped == 1 and await world.repos.posts.get(pid) is None
    assert await world.repos.posts.allocate(10, "n") == pid               # 番号を再利用できる
    assert any("未確定の投稿" in n["title"] for n in await world.repos.notifs.all())


async def test_pending_allocation_is_adopted_when_message_exists(world):
    pid = await world.repos.posts.allocate(10, "n")
    embed = discord.Embed(description="x")
    embed.set_author(name=f"No.{pid:04}  名前")
    sent = await world.fake.post.send(embed=embed)                       # 送信は成功していたが確定前に停止
    report = await world.recovery.run()
    row = await world.repos.posts.get(pid)
    assert report.pending_adopted == 1 and row["message_id"] == str(sent.id) and row["state"] == 1


async def test_stuck_revealing_is_reported_and_can_be_recovered(world):
    pid = (await world.post.create(10, "x")).post_id
    await world.db.execute("UPDATE posts SET revealed=2 WHERE post_id=?", (pid,))
    report = await world.recovery.run()
    assert report.stuck_revealing == 1
    note = next(n for n in await world.repos.notifs.all() if "中断" in n["title"])
    assert f"No.{pid:04}" in note["body"] and "/reveal_recover" in note["body"]
    assert (await world.reveal.recover(1, pid, already_sent=False)).ok       # 出ていなければ、やり直す
    assert (await world.repos.posts.get(pid))["revealed"] == 1 and len(world.fake.reveal.sent) == 1
    assert not (await world.reveal.recover(1, pid, already_sent=False)).ok   # 止まっていない投稿には使えない
    await world.db.execute("UPDATE posts SET revealed=2 WHERE post_id=?", (pid,))
    assert (await world.reveal.recover(1, pid, already_sent=True)).ok        # 出ていれば、開示済みにするだけ
    assert (await world.repos.posts.get(pid))["revealed"] == 1 and len(world.fake.reveal.sent) == 1


async def test_recover_never_reveals_a_deleted_post(world):
    pid = (await world.post.create(10, "x")).post_id
    await world.db.execute("UPDATE posts SET revealed=2, deleted=1 WHERE post_id=?", (pid,))
    assert (await world.reveal.recover(1, pid, already_sent=False)).ok
    assert world.fake.reveal.sent == [] and (await world.repos.posts.get(pid))["revealed"] == 0


async def test_clean_state_produces_no_alerts(world):
    await world.post.create(10, "x")
    before = len(await world.repos.notifs.all())
    report = await world.recovery.run()
    assert (report.pending_adopted, report.pending_dropped, report.stuck_revealing) == (0, 0, 0)
    assert report.integrity_ok and len(await world.repos.notifs.all()) == before


async def test_integrity_failure_is_reported(world, monkeypatch):
    async def bad():
        return False
    monkeypatch.setattr(world.db, "integrity_ok", bad)
    report = await world.recovery.run()
    assert not report.integrity_ok
    assert any("DB整合性" in n["title"] for n in await world.repos.notifs.all())


async def test_db_connection_failure_surfaces_cleanly(tmp_path):
    db = Database(tmp_path / "never_opened.db")
    with pytest.raises(RuntimeError):
        await db.fetchone("SELECT 1")


async def test_transaction_failure_midway_leaves_no_partial_state(world):
    with pytest.raises(RuntimeError):
        async with world.db.transaction() as tx:
            await tx.execute("INSERT INTO posts (message_id, author_id, timestamp) VALUES ('m','1',0)")
            raise RuntimeError("crash")
    assert await world.repos.posts.count() == 0


async def test_concurrent_force_and_reaction_reveal_only_once_for_normal_path(world):
    pid = (await world.post.create(10, "x")).post_id
    import asyncio
    results = await asyncio.gather(*[world.reveal.reveal(pid, "weekly") for _ in range(6)])
    assert sum(1 for r in results if r.status == "revealed") == 1
    assert len(world.fake.reveal.sent) == 1
