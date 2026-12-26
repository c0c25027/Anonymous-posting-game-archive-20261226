"""コードレビューで見つかった問題の再現テスト。修正前は失敗し、修正後に成功する。"""
import asyncio
import datetime
import types

import discord
import pytest

from bot.services.media_service import PreparedMedia
from bot.services.weekly_service import JOB_TYPE
from bot.utils.numbers import parse_number
from tests.fakes import FakeUser


async def posted(world, author=42):
    return (await world.post.create(author, "x")).post_id


# 1) 起動時照合が古い同番号メッセージを採用しない
async def test_recovery_does_not_adopt_message_from_before_reset(world):
    old = await world.fake.post.send(embed=_numbered(1))                 # リセット前の No.0001
    old.created_at = datetime.datetime.now(datetime.timezone.utc) - datetime.timedelta(days=30)
    pid = await world.repos.posts.allocate(10, "n")                       # リセット後の仮採番(No.1)
    assert pid == 850                                                    # 番号は850始まりのDB。同番号を再現する
    await world.db.execute("UPDATE posts SET post_id=1 WHERE post_id=?", (pid,))
    report = await world.recovery.run()
    assert report.pending_adopted == 0 and report.pending_dropped == 1
    assert await world.repos.posts.get(1) is None


async def test_recovery_ignores_messages_not_sent_by_the_bot(world):
    pid = await world.repos.posts.allocate(10, "n")
    fake = await world.fake.post.send(embed=_numbered(pid))
    fake.author = types.SimpleNamespace(id=999)                           # 他人が貼った同じ見た目のEmbed
    report = await world.recovery.run()
    assert report.pending_adopted == 0 and report.pending_dropped == 1


async def test_recovery_picks_newest_when_numbers_repeat(world):
    pid = await world.repos.posts.allocate(10, "n")
    older = await world.fake.post.send(embed=_numbered(pid))
    older.created_at = datetime.datetime.now(datetime.timezone.utc) - datetime.timedelta(seconds=1)
    newer = await world.fake.post.send(embed=_numbered(pid))
    await world.recovery.run()
    assert (await world.repos.posts.get(pid))["message_id"] == str(newer.id)


def _numbered(n):
    e = discord.Embed(description="x")
    e.set_author(name=f"No.{n:04}  名前")
    return e


# 2) 解除したOwnerが再起動で復活しない
async def test_removed_owner_is_not_revived_by_env_on_restart(world):
    await world.admin.add(1, 2, "owner")
    assert (await world.admin.remove(2, 1)).ok                            # 2 が 1(.envのOwner) を解除
    assert await world.admin.bootstrap_owner(1) is False                  # 再起動相当
    assert await world.admin.role_of(1) is None


async def test_bootstrap_still_works_when_no_owner_exists(world):
    await world.db.execute("DELETE FROM admins")
    assert await world.admin.bootstrap_owner(7) is True and await world.admin.role_of(7) == "owner"


# 3) 開示中の例外で状態が残らない・週次は1件の例外で止まらない
async def test_history_start_failure_restores_state(world, monkeypatch):
    pid = await posted(world)

    async def boom(*a, **k):
        raise RuntimeError("db locked")
    monkeypatch.setattr(world.repos.history, "start", boom)
    res = await world.reveal.reveal(pid, "weekly")
    assert res.status == "failed" and (await world.repos.posts.get(pid))["revealed"] == 0


async def test_state_update_failure_after_send_does_not_roll_back_and_notifies(world, monkeypatch):
    pid = await posted(world)
    real = world.repos.posts.finish_reveal

    async def boom(post_id, ok, previous):
        if ok:
            raise RuntimeError("db write failed")
        return await real(post_id, ok, previous)
    monkeypatch.setattr(world.repos.posts, "finish_reveal", boom)
    res = await world.reveal.reveal(pid, "weekly")
    assert res.status == "revealed" and len(world.fake.reveal.sent) == 1
    assert (await world.repos.posts.get(pid))["revealed"] == 2             # 送信済みなので戻さない（二重開示防止）
    assert any("状態更新に失敗" in n["title"] for n in await world.repos.notifs.all())
    assert (await world.reveal.reveal(pid, "weekly")).status == "not_claimable"


async def test_weekly_continues_after_one_item_raises(world, monkeypatch):
    ids = [await posted(world, 100 + i) for i in range(3)]
    job = await world.repos.jobs.try_start(JOB_TYPE, "k")
    real = world.reveal.reveal

    async def flaky(pid, method):
        if pid == ids[1]:
            raise RuntimeError("unexpected")
        return await real(pid, method)
    monkeypatch.setattr(world.reveal, "reveal", flaky)
    await world.weekly._reveal_selected(job, "k", ids)
    done = {r["post_id"] for r in await world.db.fetchall("SELECT post_id FROM posts WHERE revealed=1")}
    assert done == {ids[0], ids[2]}
    assert (await world.repos.jobs.get(JOB_TYPE, "k"))["status"] == "failed"


# 4) 通知の並行配信で二重送信しない
async def test_concurrent_send_due_delivers_each_notification_once(world):
    await world.notifier.notify("critical", "t", "b")
    results = await asyncio.gather(*[world.notifier.send_due() for _ in range(5)])
    assert sum(results) == 1 and len(world.fake.users[1].dms) == 1


# 5) 一時ファイルが無くても仮採番が残らない
async def test_missing_media_file_rolls_back_allocation(world, tmp_path):
    ghost = PreparedMedia(str(tmp_path / "gone.png"), "gone.png", "image/png", "image", 10)
    res = await world.post.create(10, "x", media=[ghost])
    assert not res.ok and res.error == "send"
    assert await world.repos.posts.count() == 0
    assert (await world.post.create(10, "y")).post_id == 850               # 番号も飛ばない


# 6) 通報の重複・頻度制限
async def test_duplicate_report_and_rate_limit(world):
    pids = [await posted(world, 100 + i) for i in range(7)]
    assert (await world.reports.submit(7, str(pids[0]), "a")).ok
    dup = await world.reports.submit(7, str(pids[0]), "again")
    assert not dup.ok and "既に通報済み" in dup.message
    for p in pids[1:5]:
        assert (await world.reports.submit(7, str(p), "a")).ok
    blocked = await world.reports.submit(7, str(pids[5]), "a")
    assert not blocked.ok and "多すぎます" in blocked.message
    assert (await world.reports.submit(8, str(pids[5]), "a")).ok            # 別の人は影響を受けない
    reports_notes = [n for n in await world.repos.notifs.all() if "通報" in n["title"]]
    assert len(reports_notes) == 6                                           # 通知も増え続けない


# 7) リセットで実行中の週次ジョブを無効化
async def test_reset_cancels_running_weekly_job(world):
    ids = [await posted(world, 100 + i) for i in range(3)]
    job = await world.repos.jobs.try_start(JOB_TYPE, "2026-11-15T21:00")
    await world.repos.jobs.set_selected(job, ids)
    await world.repos.posts.reset_all()
    new = [await posted(world, 200 + i) for i in range(3)]                   # 番号 1,2,3 が再利用される
    assert await world.weekly.resume_incomplete() == 0
    assert (await world.repos.jobs.get(JOB_TYPE, "2026-11-15T21:00"))["status"] == "failed"
    assert not await world.db.fetchall("SELECT 1 FROM posts WHERE revealed!=0") and new


# 9) 日次バックアップの再試行
async def test_daily_backup_retries_after_failure_but_not_immediately(world, monkeypatch):
    from bot.services import backup_service as bs
    utc = datetime.timezone.utc
    now = datetime.datetime(2026, 11, 17, 18, 30, tzinfo=utc)
    real = bs.backup_sqlite
    monkeypatch.setattr(bs, "backup_sqlite", lambda *a: (_ for _ in ()).throw(OSError("disk full")))
    assert await world.backup.run_daily_if_due(now) is None                  # 失敗
    monkeypatch.setattr(bs, "backup_sqlite", real)
    assert await world.backup.run_daily_if_due(now) is None                  # 直後は再試行しない（通知の連投防止）
    await world.db.execute("UPDATE scheduled_jobs SET finished_at=finished_at-7200 WHERE job_type='backup_daily'")
    assert await world.backup.run_daily_if_due(now) is not None               # 1時間以上後は再試行して成功
    assert await world.backup.run_daily_if_due(now) is None                  # 成功後は同日に再実行しない


# 8)(10) 番号の検証
@pytest.mark.parametrize("text,expected", [("12", 12), (" 7 ", 7), ("0850", 850), ("", None), (None, None),
                                           ("abc", None), ("²", None), ("１２", None), ("-1", None),
                                           ("1" * 10, None), ("1.5", None)])
def test_parse_number(text, expected):
    assert parse_number(text) == expected


async def test_unicode_digit_inputs_are_rejected_not_crashing(world):
    pid = await posted(world)
    assert not (await world.post.delete_own(42, "²")).ok
    assert not (await world.reports.submit(1, "²", "x")).ok
    res = await world.post.create(10, "reply", reply_str="²")                 # 返信先が不正でも通常投稿になる
    assert res.ok and pid


# 8) weekly_service が生SQLを持たない
def test_weekly_service_has_no_raw_sql():
    import inspect

    from bot.services import weekly_service
    assert "SELECT" not in inspect.getsource(weekly_service)
    assert FakeUser(1).id == 1
