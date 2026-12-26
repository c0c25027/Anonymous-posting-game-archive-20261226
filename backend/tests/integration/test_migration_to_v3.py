"""スキーマ3から4への移行。既存のデータと設定を失わない。"""
import sqlite3
import time

import pytest

from bot.cli import main
from bot.database import migrations as M
from tests.conftest import agree_automatically, make_app

OLD = 100 * 86400


def make_v2_db(path, *, threshold="2", weekly="1"):
    """スキーマ3の DB を、当時の移行手順だけで作ります。"""
    path.parent.mkdir(parents=True, exist_ok=True)
    con = sqlite3.connect(path)
    for _, _, step in M.MIGRATIONS[:3]:
        step(con)
    now = time.time()
    con.executemany("INSERT INTO schema_migrations VALUES (?,?,?)", [(v, n, now) for v, n, _ in M.MIGRATIONS[:3]])
    con.executemany("INSERT INTO posts (post_id, message_id, author_id, timestamp, revealed, deleted) VALUES (?,?,?,?,?,?)", [
        (850, "m850", "9001", now - OLD, 0, 0), (851, "m851", "9002", now - 60, 1, 0),
        (852, "m852", "9001", now - 50, 0, 1), (853, "m853", "9003", now - 40, 0, 0)])
    con.executemany("INSERT INTO system_state (key, value) VALUES (?,?)", [
        ("reaction_threshold", threshold), ("weekly_reveal_enabled", weekly), ("numbering_initialized", "1"),
        ("last_message_id", "m853"), ("senryu_enabled", "1")])
    con.execute("INSERT INTO admins (user_id, role, added_by, added_at) VALUES ('1','owner','1',1)")
    con.executemany("INSERT INTO post_media (post_id, filename, content_type, kind, size, created_at) VALUES (?,?,?,?,?,1)", [
        (850, "yamada_taro.PNG", "image/png", "image", 10), (853, "山田の声.mp3", "audio/mpeg", "audio", 10),
        (853, "拡張子なし", "video/mp4", "video", 10)])
    con.execute("INSERT INTO media_sessions VALUES ('t','9001','555','awaiting','[\"yamada_taro.PNG\"]',1,2)")
    con.execute("INSERT INTO reveal_history (post_id, method, status, created_at) VALUES (851,'force','sent',1)")
    con.execute("INSERT INTO faq_entries (question, answer, created_at) VALUES ('質問','答え',1)")
    con.execute("PRAGMA user_version=3")
    con.commit()
    con.close()


def rows(path, sql):
    con = sqlite3.connect(path)
    try:
        return con.execute(sql).fetchall()
    finally:
        con.close()


def test_data_is_kept_and_new_columns_get_the_settings_at_migration(config):
    db = config.db_path
    make_v2_db(db)
    before = rows(db, "SELECT post_id,message_id,author_id,timestamp,revealed,deleted FROM posts"), rows(
        db, "SELECT key,value FROM system_state ORDER BY key"), rows(db, "SELECT * FROM faq_entries")
    report = M.migrate(db, config.backup_dir)
    after = rows(db, "SELECT post_id,message_id,author_id,timestamp,revealed,deleted FROM posts"), rows(
        db, "SELECT key,value FROM system_state ORDER BY key"), rows(db, "SELECT * FROM faq_entries")
    assert before == after and (report.from_version, report.to_version) == (3, 4)
    assert rows(db, "SELECT DISTINCT reveal_threshold, weekly_ok FROM posts") == [(4, 1)]    # 下限の4に引き上げる
    assert rows(report.backup_path, "SELECT COUNT(*) FROM posts") == [(4,)]
    assert rows(db, "SELECT method FROM reveal_history") == [("force",)]                      # 過去の記録は残す


def test_file_names_and_old_upload_sessions_are_removed(config):
    make_v2_db(config.db_path)
    M.migrate(config.db_path, config.backup_dir)
    assert rows(config.db_path, "SELECT filename FROM post_media ORDER BY id") == [
        ("image.png",), ("audio.mp3",), ("video",)]
    assert rows(config.db_path, "SELECT COUNT(*) FROM media_sessions") == [(0,)]


@pytest.mark.parametrize("weekly,expected", [("0", 0), ("1", 1)])
def test_weekly_setting_is_carried_over_to_posts(config, weekly, expected):
    make_v2_db(config.db_path, threshold="9", weekly=weekly)
    M.migrate(config.db_path, config.backup_dir)
    assert rows(config.db_path, "SELECT DISTINCT reveal_threshold, weekly_ok FROM posts") == [(9, expected)]


async def test_bot_starts_with_a_migrated_db_and_old_posts_wait_for_consent(config):
    make_v2_db(config.db_path, threshold="9")
    app = await make_app(config)
    assert (await app.reveal.reveal(853, "reaction")).status == "not_claimable"               # 同意の前は開示しない
    assert (await app.consent.state(9003)).kind == "first"
    embeds = await app.consent.embeds(9003, await app.consent.state(9003))
    assert any(f.name == "これまでの投稿" for f in embeds[0].fields)
    assert await app.consent.agree(9003, (await app.consent.state(9003)).rev)
    assert (await app.reveal.reveal(853, "reaction")).status != "not_claimable"
    agree_automatically(app)
    assert (await app.post.create(9003, "新しい投稿")).post_id == 854                          # 番号は続きから
    await app.close()


def test_retention_count_does_not_change_the_db_or_show_ids(config, capsys):
    make_v2_db(config.db_path)
    before = config.db_path.read_bytes()
    assert main(["retention", "--db", str(config.db_path)]) == 0
    out = capsys.readouterr().out
    assert "投稿者の ID がある投稿: 4件" in out and "対象になる投稿: 1件" in out
    assert "9001" not in out and "850" not in out and config.db_path.read_bytes() == before
    assert main(["retention", "--db", str(config.db_path) + ".none"]) == 2
