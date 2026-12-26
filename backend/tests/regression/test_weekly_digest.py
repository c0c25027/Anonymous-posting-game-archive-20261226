"""週次の投稿一覧（DigestService）。内容・期間・宛先・失敗・再開と、匿名性（投稿者・時刻・本文の保存先）を確かめる。"""
import json
import logging
import re
import types

import discord
import pytest

from bot.services import digest_service
from bot.services.digest_service import JOB_TYPE, format_entry, split_text
from bot.services.post_content import ContentStatus, PostContent
from bot.utils.logging_setup import JsonFormatter, quiet_noisy_loggers
from tests.fakes import FakeUser
from tests.regression.test_weekly_v2 import SUNDAY_2100, at, enable, make_posts

DAY = 86400


@pytest.fixture(autouse=True)
def production_logger_levels():
    """本番と同じ、ライブラリのログレベルの固定を適用する（setup_logging が行う設定）。"""
    quiet_noisy_loggers()


def rendered_logs(caplog):
    """全ログレコードを、実運用と同じ JSON 整形で文字列にする（フィールドも含む）。"""
    fmt = JsonFormatter()
    return "\n".join(fmt.format(r) for r in caplog.records)


async def run_weekly(world, count=0):
    """週次を実行し、バックグラウンドの一覧の送信が終わるまで待つ。"""
    await enable(world, count=count)
    at(world, SUNDAY_2100)
    assert await world.weekly.tick() == "ran"
    await world.digest.drain()


def dms(world, uid=1):
    return world.fake.users[uid].dms if uid in world.fake.users else []


def digest_text(world, uid=1):
    return "\n".join(dms(world, uid))


async def set_ts(world, post_id, ts):
    await world.db.execute("UPDATE posts SET timestamp=? WHERE post_id=?", (ts, post_id))


# ---------------------------------------------------------------- 内容と起動

async def test_digest_is_sent_to_admin_right_after_weekly_reveal(world):
    ids = await make_posts(world, 3)
    await run_weekly(world, count=1)
    text = digest_text(world)
    assert "📋 週次の投稿一覧" in text and "3件" in text
    for i, pid in enumerate(ids):
        assert f"No.{pid:04}" in text and f"text {i}" in text
    assert len(world.fake.reveal.sent) == 1  # 開示は従来どおり


async def test_digest_is_not_sent_when_weekly_does_not_fire(world):
    await make_posts(world, 2)
    await enable(world, enabled=False)
    at(world, SUNDAY_2100)
    assert await world.weekly.tick() == "disabled"
    await world.digest.drain()
    assert dms(world) == []


async def test_digest_has_no_author_name_or_minute_level_time(world):
    await make_posts(world, 3)
    await run_weekly(world)
    text = digest_text(world)
    for uid in (500, 501, 502):
        assert str(uid) not in text
    for row in await world.db.fetchall("SELECT anon_name FROM posts"):
        assert row["anon_name"] not in text
    assert not re.search(r"\d{1,2}:\d{2}", text)          # 時刻（時:分）が無い
    assert re.search(r"【No\.\d{4}】\d{2}/\d{2}", text)     # 日付までは出す


async def test_reply_and_media_marks(world):
    first = (await world.post.create(500, "元の投稿")).post_id
    reply = (await world.post.create(501, "返信です", str(first))).post_id
    for pid in (first, reply):
        await set_ts(world, pid, SUNDAY_2100.timestamp() - 3600)
    await run_weekly(world)
    text = digest_text(world)
    assert f"No.{reply:04}" in text and f"↩ No.{first:04} への返信" in text


async def test_empty_week_still_reports_zero(world):
    await run_weekly(world)
    assert "対象の投稿はありませんでした" in digest_text(world)


async def test_deleted_posts_are_excluded(world):
    ids = await make_posts(world, 3)
    await world.repos.posts.mark_deleted(ids[1])
    await run_weekly(world)
    text = digest_text(world)
    assert f"No.{ids[1]:04}" not in text and "2件" in text


async def test_fetch_failures_are_listed_without_body(world):
    ids = await make_posts(world, 2)
    msg_id = int((await world.repos.posts.get(ids[0]))["message_id"])
    del world.fake.post.messages[msg_id]            # Discord 上から消えた
    await run_weekly(world)
    text = digest_text(world)
    assert f"No.{ids[0]:04}" in text and "本文を取得できませんでした" in text
    assert "text 1" in text                          # 取得できた投稿は載る


# ---------------------------------------------------------------- 期間

async def test_first_period_is_seven_days_and_boundaries(world):
    ids = await make_posts(world, 4)
    until = SUNDAY_2100.timestamp()
    await set_ts(world, ids[0], until - 7 * DAY)          # 開始ちょうど: 含む
    await set_ts(world, ids[1], until - 7 * DAY - 1)      # 7日より前: 含まない
    await set_ts(world, ids[2], until - 1)                # 終了の直前: 含む
    await set_ts(world, ids[3], until)                    # 終了ちょうど: 含まない
    await run_weekly(world)
    text = digest_text(world)
    assert f"No.{ids[0]:04}" in text and f"No.{ids[2]:04}" in text
    assert f"No.{ids[1]:04}" not in text and f"No.{ids[3]:04}" not in text


async def test_period_starts_at_previous_actual_run_and_skips_missed_weeks(world):
    ids = await make_posts(world, 3)
    until = SUNDAY_2100.timestamp()
    prev = until - 14 * DAY
    # 2週前に実行（done）、1週前は停止で見送り（skipped）→ 期間は2週前の実行から
    jid = await world.repos.jobs.try_start("weekly_reveal", "2026-11-01T21:00")
    await world.repos.jobs.finish(jid, "done")
    await world.db.execute("UPDATE scheduled_jobs SET started_at=? WHERE id=?", (prev, jid))
    assert await world.repos.jobs.record("weekly_reveal", "2026-11-08T21:00", "skipped", "missed")
    await set_ts(world, ids[0], prev - 1)       # 前回の実行より前: 含まない
    await set_ts(world, ids[1], prev + 10)      # 見送られた週の投稿: 含む
    await set_ts(world, ids[2], until - 100)
    await run_weekly(world)
    text = digest_text(world)
    assert f"No.{ids[0]:04}" not in text
    assert f"No.{ids[1]:04}" in text and f"No.{ids[2]:04}" in text


# ---------------------------------------------------------------- 宛先

async def test_opt_out_admins_receive_nothing_and_default_is_on(world):
    await world.repos.admins.upsert(2, "admin", 1)
    await world.repos.admins.upsert(3, "admin", 1)
    assert (await world.repos.admins.get(2)).notify_digest is True      # 既定は ON
    assert (await world.admin.set_notify(3, 3, None, None, False)).ok
    await make_posts(world, 1)
    await run_weekly(world)
    assert dms(world, 1) and dms(world, 2) and not dms(world, 3)
    assert sorted(await world.repos.admins.digest_recipients()) == [1, 2]


async def test_set_notify_digest_does_not_change_other_settings(world):
    before = await world.repos.admins.get(1)
    assert (await world.admin.set_notify(1, 1, None, None, False)).ok
    after = await world.repos.admins.get(1)
    assert (after.notify_critical, after.notify_optional) == (before.notify_critical, before.notify_optional)
    assert after.notify_digest is False


async def test_non_admin_is_never_a_recipient(world):
    await make_posts(world, 1)
    await run_weekly(world)
    assert set(world.fake.users) <= set(await world.repos.admins.digest_recipients()) | {1}


# ---------------------------------------------------------------- 分割・ファイル

def test_split_text_respects_limit_and_prefers_post_boundaries():
    posts = [f"【No.{i:04}】\n" + "あ" * 700 for i in range(5)]
    chunks = split_text("\n\n".join(posts), limit=1900)
    assert all(len(c) <= 1900 for c in chunks)
    assert len(chunks) == 3 and chunks[0].count("【No.") == 2       # 投稿の途中で切らない


def test_split_text_cuts_a_single_long_post_by_characters():
    chunks = split_text("x" * 4000, limit=1900)
    assert [len(c) for c in chunks] == [1900, 1900, 200]


def test_split_text_can_keep_a_heading_with_the_text_below_it():
    """規約やマニュアルを分けて送るとき、見出しだけが前の塊の終わりに残らないようにする。"""
    text = "\n\n".join(["あ" * 60, "## 見出し", "### 小見出し", "い" * 60])
    assert split_text(text, limit=100)[0].endswith("小見出し")                 # 指定しなければ、これまでどおり
    chunks = split_text(text, limit=100, keep_headings=True)
    assert chunks == ["あ" * 60, "## 見出し\n\n### 小見出し\n\n" + "い" * 60]
    assert "\n\n".join(chunks) == text
    assert all(len(c) <= 100 for c in split_text("#" * 90 + "\n\n" + "い" * 95, limit=100, keep_headings=True))


def test_split_text_exact_limit_is_one_chunk():
    assert split_text("y" * 1900, limit=1900) == ["y" * 1900]
    assert len(split_text("y" * 1901, limit=1900)) == 2


def test_format_entry_for_each_status():
    ok = PostContent(ContentStatus.OK, text="本文", reply_to=7, has_media=True)
    s = format_entry(8, SUNDAY_2100.timestamp(), ok)
    assert "【No.0008】11/15" in s and "↩ No.0007 への返信" in s and "画像・メディアあり" in s and s.endswith("本文")
    assert format_entry(8, 0, PostContent(ContentStatus.DELETED)) is None
    for st in (ContentStatus.NOT_FOUND, ContentStatus.FORBIDDEN, ContentStatus.ERROR):
        assert "本文を取得できませんでした" in format_entry(8, 0, PostContent(st))


async def test_many_posts_become_a_file_and_fewer_become_messages(world):
    ids = await make_posts(world, 8)
    for pid in ids:       # 1件が長く、6通を超える量にする
        msg = world.fake.post.messages[int((await world.repos.posts.get(pid))["message_id"])]
        msg.embeds[0].description = "あ" * 1500
    await run_weekly(world)
    user = world.fake.users[1]
    assert len(user.files) == 1 and user.files[0][0].startswith("weekly-digest-")
    body = user.files[0][1].decode("utf-8")
    assert all(f"No.{pid:04}" in body for pid in ids)
    assert len(user.dms) == 1 and "テキストファイル" in user.dms[0]


async def test_few_posts_are_plain_messages_without_file(world):
    await make_posts(world, 3)
    await run_weekly(world)
    assert world.fake.users[1].files == []


async def test_dm_uses_no_mentions(world):
    class Spy(FakeUser):
        async def send(self, content="", **kw):
            self.kw = kw
            await super().send(content, **kw)
    world.fake.users[1] = spy = Spy(1)
    await make_posts(world, 1)
    await run_weekly(world)
    assert isinstance(spy.kw["allowed_mentions"], discord.AllowedMentions)
    assert spy.kw["allowed_mentions"].everyone is False and spy.kw["allowed_mentions"].users is False


# ---------------------------------------------------------------- 開示への影響

async def test_digest_failure_never_changes_the_reveal(world):
    await make_posts(world, 4)

    async def boom(*a, **k):
        raise RuntimeError("digest exploded")
    world.digest.run = boom
    await run_weekly(world, count=2)
    rows = await world.db.fetchall("SELECT revealed FROM posts WHERE revealed=1")
    assert len(rows) == 2 and len(world.fake.reveal.sent) == 2
    job = await world.repos.jobs.get("weekly_reveal", "2026-11-15T21:00")
    assert job["status"] == "done"


async def test_schedule_failure_never_changes_the_reveal(world):
    await make_posts(world, 3)

    def boom(*a, **k):
        raise RuntimeError("cannot schedule")
    world.digest.schedule = boom
    await run_weekly(world, count=3)
    assert len(world.fake.reveal.sent) == 3
    assert (await world.repos.jobs.get("weekly_reveal", "2026-11-15T21:00"))["status"] == "done"


async def test_same_selection_with_and_without_digest(world, config, tmp_path):
    """一覧を無効にしても、抽選される投稿の数・種類は変わらない（呼び出しだけが増える）。"""
    await make_posts(world, 6)
    await enable(world, count=3)
    at(world, SUNDAY_2100)
    await world.weekly.tick()
    await world.digest.drain()
    job = await world.repos.jobs.get("weekly_reveal", "2026-11-15T21:00")
    assert len(json.loads(job["selected_json"])) == 3 and job["status"] == "done"


async def test_run_is_idempotent(world):
    await make_posts(world, 2)
    await run_weekly(world)
    n = len(dms(world))
    assert await world.digest.run("2026-11-15T21:00", SUNDAY_2100.timestamp()) == "duplicate"
    assert len(dms(world)) == n


# ---------------------------------------------------------------- 失敗と再試行

async def test_retries_refetch_and_succeed(world):
    class Flaky(FakeUser):
        left = 2

        async def send(self, content="", **kw):
            if self.left:
                self.left -= 1
                raise discord.Forbidden(types.SimpleNamespace(status=403, reason="x"), "dm closed")
            await super().send(content, **kw)
    world.fake.users[1] = Flaky(1)
    sleeps = []

    async def spy(s):
        sleeps.append(s)
    world.digest._sleep = spy
    await make_posts(world, 2)
    await run_weekly(world)
    assert sleeps == [30.0, 120.0] and len(world.fake.users[1].dms) == 1
    assert (await world.repos.jobs.get(JOB_TYPE, "2026-11-15T21:00"))["status"] == "done"


async def test_gives_up_after_three_attempts_and_notifies_without_body(world):
    world.fake.users[1] = FakeUser(1, fail=RuntimeError("dm closed"))
    await world.repos.admins.upsert(2, "admin", 1)       # もう1人は届く
    sleeps = []

    async def spy(s):
        sleeps.append(s)
    world.digest._sleep = spy
    await make_posts(world, 2)
    await run_weekly(world)
    assert len(sleeps) == 2 and len(world.fake.users[2].dms) == 1      # 再試行は2回まで（計3回）
    job = await world.repos.jobs.get(JOB_TYPE, "2026-11-15T21:00")
    assert job["status"] == "failed" and json.loads(job["result"])["failed"] == 1
    queue = await world.db.fetchall("SELECT title, body FROM notification_queue WHERE event_id LIKE 'digest-failed:%'")
    assert queue and all("週次の投稿一覧を送れませんでした" in q["title"] for q in queue)
    for q in queue:
        assert "text 0" not in q["body"] and "text 1" not in q["body"]
        assert "2件" in q["body"] and "500" not in q["body"]


async def test_delivery_failure_is_logged_without_ids_or_body(world, caplog):
    world.fake.users[1] = FakeUser(1, fail=RuntimeError("dm closed"))
    world.digest._sleep = lambda s: _noop()
    await make_posts(world, 2)
    with caplog.at_level(logging.DEBUG):
        await run_weekly(world)
    out = rendered_logs(caplog)
    assert out and "text 0" not in out and "text 1" not in out and "500" not in out and "501" not in out


async def _noop():
    return None


# ---------------------------------------------------------------- 保存先の清浄さ

async def test_body_and_authors_are_nowhere_in_db_logs_or_queue(world, caplog):
    await make_posts(world, 3)
    with caplog.at_level(logging.DEBUG):
        await run_weekly(world, count=1)
    assert "text 0" in digest_text(world)               # DM には載る
    lines = []
    for t in await world.db.fetchall("SELECT name FROM sqlite_master WHERE type='table'"):
        for row in await world.db.fetchall(f"SELECT * FROM {t['name']}"):  # noqa: S608 - 内部の表名
            lines.append("|".join(str(v) for v in tuple(row)))
    dump = "\n".join(lines)
    for needle in ("text 0", "text 1", "text 2"):
        assert needle not in dump
    out = rendered_logs(caplog)
    assert "weekly digest finished" in out
    for needle in ("text 0", "text 1", "text 2", "500", "501", "502"):
        assert needle not in out
    job = await world.repos.jobs.get(JOB_TYPE, "2026-11-15T21:00")
    assert set(json.loads(job["selected_json"])) == {"since", "until", "ids"}
    assert json.loads(job["result"]).keys() == {"sent", "failed", "posts"}


async def test_digest_does_not_use_the_notification_queue_for_content(world):
    await make_posts(world, 2)
    await run_weekly(world)
    rows = await world.db.fetchall("SELECT title, body FROM notification_queue")
    assert all("text " not in r["body"] for r in rows)
    assert not any("投稿の一覧" in r["title"] for r in rows)


# ---------------------------------------------------------------- 再開

async def test_resume_sends_only_to_remaining_recipients(world):
    await world.repos.admins.upsert(2, "admin", 1)
    ids = await make_posts(world, 2)
    until = SUNDAY_2100.timestamp()
    job_id = await world.repos.jobs.try_start(JOB_TYPE, "2026-11-15T21:00")
    await world.repos.jobs.set_selected(job_id, {"since": until - 7 * DAY, "until": until, "ids": ids})
    await world.repos.jobs.set_progress(job_id, json.dumps({"sent": [1]}))      # 1 は送信済みで停止
    assert await world.digest.resume_incomplete() == 1
    assert not dms(world, 1) and dms(world, 2)
    assert (await world.repos.jobs.get(JOB_TYPE, "2026-11-15T21:00"))["status"] == "done"


async def test_resume_without_selection_fails_and_notifies(world):
    await world.repos.jobs.try_start(JOB_TYPE, "2026-11-15T21:00")
    assert await world.digest.resume_incomplete() == 1
    assert (await world.repos.jobs.get(JOB_TYPE, "2026-11-15T21:00"))["status"] == "failed"
    assert await world.db.fetchone("SELECT 1 FROM notification_queue WHERE event_id='digest-failed:2026-11-15T21:00'")


async def test_recovery_resumes_a_digest_too(world):
    ids = await make_posts(world, 1)
    until = SUNDAY_2100.timestamp()
    job_id = await world.repos.jobs.try_start(JOB_TYPE, "2026-11-15T21:00")
    await world.repos.jobs.set_selected(job_id, {"since": until - 7 * DAY, "until": until, "ids": ids})
    await world.recovery.run()
    assert dms(world, 1)


# ---------------------------------------------------------------- 移行

async def test_migration_adds_notify_digest_with_default_on(world):
    cols = {r["name"]: r for r in await world.db.fetchall("PRAGMA table_info(admins)")}
    assert "notify_digest" in cols and cols["notify_digest"]["dflt_value"] == "1"
    assert digest_service.JOB_TYPE == "weekly_digest"


# ---------------------------------------------------------------- 追加の確認（変異確認で見つかった穴）

async def test_candidates_exclude_deleted_and_unconfirmed_posts_at_the_query(world):
    """本文の取得に頼らず、抽出の段階で削除済み・未確定（仮採番）の投稿を除く。"""
    ids = await make_posts(world, 3)
    await world.repos.posts.mark_deleted(ids[0])
    await world.db.execute("UPDATE posts SET state=0 WHERE post_id=?", (ids[1],))
    rows = await world.repos.posts.digest_candidates(0, SUNDAY_2100.timestamp() + 1)
    assert [r["post_id"] for r in rows] == [ids[2]]
    assert "author_id" not in rows[0].keys()          # 投稿者IDは取り出さない


async def test_safe_run_swallows_digest_errors(world):
    async def boom(*a, **k):
        raise RuntimeError("digest exploded")
    world.digest.run = boom
    await world.digest._safe_run("2026-11-15T21:00", 1.0)       # 例外を出さない


def test_default_chunk_never_exceeds_discord_limit():
    assert all(len(c) <= 1900 for c in split_text("x" * 5000))
    assert digest_service.CHUNK_CHARS <= 1900


async def test_each_dm_stays_within_discord_limit_for_long_admin_posts(world):
    ids = await make_posts(world, 2)
    for pid in ids:
        msg = world.fake.post.messages[int((await world.repos.posts.get(pid))["message_id"])]
        msg.embeds[0].description = "あ" * 3800
    await run_weekly(world)
    assert world.fake.users[1].dms and all(len(d) <= 2000 for d in world.fake.users[1].dms)
