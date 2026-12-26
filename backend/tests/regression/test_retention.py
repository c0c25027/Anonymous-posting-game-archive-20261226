"""90日を過ぎた ID の消去と、本人によるデータの削除。"""
import os
import time
from dataclasses import replace

import pytest

from bot.cogs.post_cog import PostCog
from bot.services.retention_service import GRACE_DAYS
from tests.conftest import agree_automatically, make_app
from tests.interactions import UiInteraction, button

DAY = 86400
A, B = 440001, 440002


async def dump(app, skip=()):
    """DB のすべての表を、文字列にする。"""
    out = ""
    for t in await app.db.fetchall("SELECT name FROM sqlite_master WHERE type='table'"):
        if t["name"] not in skip:
            out += "".join(str(tuple(r)) for r in await app.db.fetchall(f"SELECT * FROM {t['name']}"))
    return out


async def post(app, uid, days_ago):
    pid = (await app.post.create(uid, "本文")).post_id
    await app.db.execute("UPDATE posts SET timestamp=? WHERE post_id=?", (time.time() - days_ago * DAY, pid))
    return pid


async def author(app, pid):
    return (await app.repos.posts.get(pid))["author_id"]


async def test_ids_are_erased_after_90_days_once_a_day(world):
    old, new = await post(world, A, 91), await post(world, A, 89)
    assert (await world.retention.run_if_due())["posts"] == 1
    assert await author(world, old) == "" and await author(world, new) == str(A)
    assert await world.retention.run_if_due() is None                               # 同じ日に2回は動かない


async def test_erased_post_can_no_longer_be_revealed_deleted_or_stopped(world):
    pid = await post(world, A, 91)
    await world.retention.run_if_due()
    assert (await world.reveal.reveal(pid, "reaction")).status == "not_claimable"
    assert "ID を消した後" in (await world.manage.delete(A, str(pid))).message
    assert "ID を消した後" in (await world.restrictions.stop(1, str(pid), 24, "理由")).message
    assert (await world.manage.report(A, str(pid), "理由")).ok                      # 通報はできる
    assert (await world.post.delete_by_admin(1, pid, "通報")).ok                    # 管理者は削除できる


async def test_open_reports_keep_the_id_until_resolved(world):
    pid = await post(world, A, 91)
    rid = (await world.manage.report(B, str(pid), "理由")).data
    await world.db.execute("UPDATE reports SET created_at=?", (time.time() - 91 * DAY,))
    await world.retention.run_if_due()
    assert await author(world, pid) == str(A)
    await world.reports.resolve(1, rid, "dismiss")
    await world.repos.settings.set("retention_last_run", "0")
    result = await world.retention.run_if_due()
    assert await author(world, pid) == "" and result["reports"] == 1 and str(B) not in await dump(world, {"user_consents"})


async def test_first_update_waits_two_weeks_and_tells_the_owner(config):
    app = await make_app(config)
    agree_automatically(app)
    pid = await post(app, A, 200)
    await app.db.execute("DELETE FROM system_state WHERE key='retention_start_at'")  # 旧版からの更新を再現する
    await app.close()
    app = await make_app(config)
    note = next(n for n in await app.repos.notifs.all() if "古い投稿" in n["title"])
    assert "1件" in note["body"] and "元に戻せません" in note["body"]
    assert await app.retention.run_if_due() is None and await author(app, pid) == str(A)
    app.retention._clock = lambda: time.time() + (GRACE_DAYS + 1) * DAY
    assert (await app.retention.run_if_due())["posts"] == 1 and await author(app, pid) == ""
    await app.close()


async def test_erased_ids_do_not_remain_in_the_database_file(world):
    await post(world, A, 91)
    await world.repos.consents.withdraw(A)
    await world.db.execute("UPDATE user_consents SET withdrawn_at=1")
    await world.retention.run_if_due()
    assert str(A) not in await dump(world)
    await world.db.fetchall("PRAGMA wal_checkpoint(TRUNCATE)")
    assert str(A).encode() not in open(world.config.db_path, "rb").read()


async def test_old_backups_are_removed_but_the_newest_stays(world):
    first = await world.backup.run("daily")
    old = time.time() - 15 * DAY
    pre = world.config.backup_dir / "pre-migration-v3-to-v4-x.db"
    pre.write_bytes(b"x")
    for p in (first, pre):
        os.utime(p, (old, old))
    second = await world.backup.run("daily")
    assert not first.exists() and not pre.exists() and second.exists()
    os.utime(second, (old, old))
    world.backup.prune()
    assert second.exists()                                                           # 最後の1つは残す


async def open_my_data(app, uid):
    ia = UiInteraction(uid)
    await PostCog.my_data.callback(PostCog(type("B", (), {"app": app})()), ia)
    assert ia.all_private()
    return ia


async def test_my_data_shows_only_my_own_state(world):
    await post(world, A, 1)
    await post(world, A, 1)
    assert "2件" in (await open_my_data(world, A)).text and "同意しています" in (await open_my_data(world, A)).text
    assert "0件" in (await open_my_data(world, B)).text and "記録はありません" in (await open_my_data(world, B)).text


async def test_withdraw_from_the_screen(world):
    pid = await post(world, A, 1)
    view = (await open_my_data(world, A)).messages[0][1]["view"]
    ia = UiInteraction(A)
    await button(view, "取り消す").callback(ia)
    assert "取り消しました" in ia.text and (await world.reveal.reveal(pid, "reaction")).status == "not_claimable"
    assert not await view.interaction_check(UiInteraction(B))


async def test_erase_removes_posts_reveals_and_every_trace_of_the_id(world):
    mine = [await post(world, A, 1), await post(world, A, 5)]
    other = await post(world, B, 1)
    await world.reveal.reveal(mine[0], "weekly")
    await world.manage.report(A, str(other), "理由")
    await world.repos.support.create(A, "質問")
    await world.guard(UiInteraction(A), "admin", "x")                                # 「拒否」の監査ログを残す
    res = await world.my_data.erase(A)
    assert res.ok and "2件" in res.message
    assert str(A) not in await dump(world)
    assert "".join(repr(e.to_dict()) for m in world.fake.reveal.messages.values() for e in m.embeds).count(str(A)) == 0
    for pid in mine:
        assert (await world.repos.posts.get(pid))["deleted"]
    assert not (await world.repos.posts.get(other))["deleted"] and await author(world, other) == str(B)


async def test_erase_does_not_cancel_a_stop(world):
    pid = await post(world, A, 1)
    await world.restrictions.stop(1, str(pid), 24, "理由")
    assert "期限まで残ります" in (await world.my_data.erase(A)).message
    assert (await world.post.create(A, "x")).error == "restricted"


async def test_erase_can_be_retried_when_discord_fails(world):
    pid = await post(world, A, 1)
    real = world.fake.post.fetch_message

    async def fail(mid):
        raise RuntimeError("x")
    world.fake.post.fetch_message = fail
    assert not (await world.my_data.erase(A)).ok and await author(world, pid) == str(A)
    world.fake.post.fetch_message = real
    assert (await world.my_data.erase(A)).ok and str(A) not in await dump(world)


@pytest.mark.parametrize("days", [30, 90])
async def test_period_is_configurable(config, days):
    app = await make_app(replace(config, retention_days=days))
    agree_automatically(app)
    pid = await post(app, A, 40)
    await app.retention.run_if_due()
    assert (await author(app, pid) == "") is (days == 30)
    await app.close()
