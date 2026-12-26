"""週次の抽選。旧版の特性化テストと同じ観点を WeeklyService に適用する（抽選仕様は不変）＋障害復旧。"""
import asyncio
import datetime
import json

import pytest

from bot.services.weekly_service import JOB_TYPE, WeeklyService, job_key_for, last_occurrence
from bot.utils.timeutil import to_jst

UTC = datetime.timezone.utc
SUNDAY_2100 = datetime.datetime(2026, 11, 15, 12, 0, 5, tzinfo=UTC)  # 日曜 21:00:05 JST


async def make_posts(world, n, now=SUNDAY_2100, authors_start=500):
    ids = []
    for i in range(n):
        res = await world.post.create(authors_start + i, f"text {i}")
        assert res.ok
        # 週次の抽選が有効なときに書かれた投稿（weekly_ok=1）として用意する
        await world.db.execute("UPDATE posts SET timestamp=?, weekly_ok=1 WHERE post_id=?",
                               (now.timestamp() - 3600 - i, res.post_id))
        ids.append(res.post_id)
    return ids


async def enable(world, count=3, enabled=True):
    await world.repos.settings.set_weekly(enabled, count, 6, 21, 0)


async def revealed(world):
    rows = await world.db.fetchall("SELECT post_id FROM posts WHERE revealed=1")
    return {r["post_id"] for r in rows}


def at(world, moment):
    world.weekly.clock = lambda: moment


async def test_fires_at_configured_minute_and_reveals_count(world):
    await make_posts(world, 6)
    await enable(world)
    at(world, SUNDAY_2100)
    assert await world.weekly.tick() == "ran"
    assert len(world.fake.reveal.sent) == 3 and len(await revealed(world)) == 3
    embed = world.fake.reveal.sent[0]["embed"]
    assert embed.title == "📅 週次強制開示"
    assert [f.name for f in embed.fields] == ["投稿 No", "投稿者", "元の投稿"]


async def test_not_run_twice_in_same_minute(world):
    await make_posts(world, 6)
    await enable(world)
    at(world, SUNDAY_2100)
    await world.weekly.tick()
    assert await world.weekly.tick() == "duplicate"
    assert len(world.fake.reveal.sent) == 3


async def test_not_run_twice_after_restart_same_minute(world):
    """v1 はメモリ上の記録だけで、再起動すると同じ分に再実行されうた。今は DB で防ぐ。"""
    await make_posts(world, 6)
    await enable(world)
    at(world, SUNDAY_2100)
    await world.weekly.tick()
    fresh = WeeklyService(world.repos.settings, world.repos.posts, world.repos.jobs, world.reveal,
                          world.notifier, clock=lambda: SUNDAY_2100)
    assert await fresh.tick() == "duplicate"
    assert len(world.fake.reveal.sent) == 3


@pytest.mark.parametrize("delta,label", [
    (datetime.timedelta(minutes=1), "minute differs"),
    (datetime.timedelta(days=1), "weekday differs"),
    (datetime.timedelta(hours=1), "hour differs"),
])
async def test_not_run_when_schedule_does_not_match(world, delta, label):
    await make_posts(world, 4)
    await enable(world)
    at(world, SUNDAY_2100 + delta)
    await world.weekly.tick()
    assert world.fake.reveal.sent == [] and await revealed(world) == set(), label


async def test_disabled_does_nothing(world):
    await make_posts(world, 4)
    await enable(world, enabled=False)
    at(world, SUNDAY_2100)
    assert await world.weekly.tick() == "disabled"
    assert world.fake.reveal.sent == []


async def test_fewer_eligible_than_count(world):
    await make_posts(world, 2)
    await enable(world, count=5)
    at(world, SUNDAY_2100)
    await world.weekly.tick()
    assert len(world.fake.reveal.sent) == 2


async def test_lottery_predicate_unchanged(world):
    """対象 = 未開示・未削除・[now-7日, now)。同意済み・週次が有効なときの投稿なら、旧版と同じ対象・件数になる。"""
    await enable(world)
    now = SUNDAY_2100.timestamp()
    day = 86400
    ok = await make_posts(world, 5)
    old = (await world.post.create(900, "old")).post_id
    future = (await world.post.create(901, "future")).post_id
    done = (await world.post.create(902, "done")).post_id
    dele = (await world.post.create(903, "deleted")).post_id
    await world.db.execute("UPDATE posts SET timestamp=? WHERE post_id=?", (now - 8 * day, old))
    await world.db.execute("UPDATE posts SET timestamp=? WHERE post_id=?", (now + 3600, future))
    await world.db.execute("UPDATE posts SET timestamp=?, revealed=1 WHERE post_id=?", (now - day, done))
    await world.db.execute("UPDATE posts SET timestamp=?, deleted=1 WHERE post_id=?", (now - day, dele))
    got = await world.repos.posts.weekly_candidates(100, now)
    assert {r["post_id"] for r in got} == set(ok)
    got3 = await world.repos.posts.weekly_candidates(3, now)
    assert len(got3) == 3 and len({r["post_id"] for r in got3}) == 3


async def test_lottery_is_random(world):
    now = SUNDAY_2100.timestamp()
    await make_posts(world, 20)
    seen = {tuple(sorted(r["post_id"] for r in await world.repos.posts.weekly_candidates(3, now)))
            for _ in range(40)}
    assert len(seen) > 5


async def test_message_missing_leaves_post_unrevealed_like_v1(world):
    ids = await make_posts(world, 1)
    msg_id = int((await world.repos.posts.get(ids[0]))["message_id"])
    del world.fake.post.messages[msg_id]
    await enable(world)
    at(world, SUNDAY_2100)
    await world.weekly.tick()
    assert (await world.repos.posts.get(ids[0]))["revealed"] == 0


# ---- 信頼性（抽選の確率・対象は変えない） ----
async def test_selection_is_saved_before_sending_and_resume_does_not_redraw(world, monkeypatch):
    ids = await make_posts(world, 8)
    await enable(world, count=3)
    at(world, SUNDAY_2100)
    calls = {"n": 0}
    real = world.reveal.reveal

    async def dying_reveal(pid, method):
        calls["n"] += 1
        if calls["n"] == 2:
            raise asyncio.CancelledError  # プロセス停止の再現（例外ではなく中断）
        return await real(pid, method)

    monkeypatch.setattr(world.reveal, "reveal", dying_reveal)
    with pytest.raises(asyncio.CancelledError):
        await world.weekly.tick()
    key = job_key_for(to_jst(SUNDAY_2100))
    job = await world.repos.jobs.get(JOB_TYPE, key)
    selected = json.loads(job["selected_json"])
    assert job["status"] == "running" and len(selected) == 3 and set(selected) <= set(ids)
    assert len(await revealed(world)) == 1

    # 再起動: 再抽選せず、保存済みの選定だけを完了させる
    monkeypatch.undo()

    async def boom(*a, **k):
        raise AssertionError("lottery must not run again")
    monkeypatch.setattr(world.repos.posts, "weekly_candidates", boom)
    fresh = WeeklyService(world.repos.settings, world.repos.posts, world.repos.jobs, world.reveal,
                          world.notifier, clock=lambda: SUNDAY_2100)
    assert await fresh.resume_incomplete() == 1
    assert await revealed(world) == set(selected)
    assert (await world.repos.jobs.get(JOB_TYPE, key))["status"] == "done"
    assert await fresh.tick() == "duplicate"


async def test_interrupted_before_lottery_is_not_redrawn(world):
    await world.repos.jobs.try_start(JOB_TYPE, "2026-11-15T21:00")
    await make_posts(world, 3)
    assert await world.weekly.resume_incomplete() == 1
    assert (await world.repos.jobs.get(JOB_TYPE, "2026-11-15T21:00"))["status"] == "failed"
    assert await revealed(world) == set()


async def test_missed_week_is_skipped_recorded_and_notified(world):
    """停止中に予定時刻が過ぎた週は開示しない（v1と同じ）。記録と通知のみ追加。"""
    await make_posts(world, 5)
    await enable(world)
    await world.db.execute("UPDATE system_state SET updated_at=0")  # 設定は過去に変更済み
    sat = datetime.datetime(2026, 11, 14, 12, 0, 0, tzinfo=UTC)
    at(world, sat)
    await world.weekly.tick()  # 停止前の最後の tick
    mon = datetime.datetime(2026, 11, 16, 1, 0, 0, tzinfo=UTC)
    at(world, mon)
    assert await world.weekly.tick() == "missed"
    job = await world.repos.jobs.get(JOB_TYPE, "2026-11-15T21:00")
    assert job["status"] == "skipped"
    assert world.fake.reveal.sent == [] and await revealed(world) == set()
    notes = await world.repos.notifs.all()
    assert any("実施できませんでした" in n["title"] for n in notes)
    assert await world.weekly.tick() != "missed"  # 二重記録なし


async def test_recent_settings_change_is_not_reported_as_missed(world):
    await make_posts(world, 2)
    at(world, datetime.datetime(2026, 11, 14, 12, 0, 0, tzinfo=UTC))
    await world.weekly.tick()
    at(world, datetime.datetime(2026, 11, 16, 1, 0, 0, tzinfo=UTC))
    await world.db.execute("UPDATE system_state SET updated_at=?", (SUNDAY_2100.timestamp() + 7200,))
    await enable(world)  # 予定時刻より後に有効化
    await world.db.execute("UPDATE system_state SET updated_at=? WHERE key LIKE 'weekly_reveal_%'",
                           (SUNDAY_2100.timestamp() + 7200,))
    assert await world.weekly.tick() != "missed"


async def test_notification_contains_no_author_ids(world):
    ids = await make_posts(world, 3, authors_start=777000)
    await enable(world)
    at(world, SUNDAY_2100)
    await world.weekly.tick()
    for n in await world.repos.notifs.all():
        assert "77700" not in n["body"] and "77700" not in n["title"]
    assert ids


def test_last_occurrence_math():
    now = datetime.datetime(2026, 11, 18, 10, 0, tzinfo=UTC)
    occ = last_occurrence(to_jst(now), 6, 21, 0)
    assert occ.strftime("%Y-%m-%d %H:%M") == "2026-11-15 21:00" and occ.weekday() == 6


async def test_unsent_pending_rows_are_never_drawn_or_revealed(world):
    """仮採番（Discord へ未送信）の行は、抽選の対象にも開示の対象にもならない。"""
    now = SUNDAY_2100.timestamp()
    real = await make_posts(world, 3)
    pending = await world.repos.posts.allocate(9, "n")
    await world.db.execute("UPDATE posts SET timestamp=? WHERE post_id=?", (now - 60, pending))
    for _ in range(30):
        got = {r["post_id"] for r in await world.repos.posts.weekly_candidates(10, now)}
        assert got == set(real)
    assert (await world.reveal.reveal(pending, "reaction")).status == "not_claimable"
