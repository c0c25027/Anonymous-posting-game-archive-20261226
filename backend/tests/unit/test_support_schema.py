"""マイグレーション 0003（サポート・FAQ の表）。既存の表に触れず、未回答 1 人 1 件を一意索引で守る。"""
import sqlite3

import pytest

from bot.database import migrations


async def test_tables_exist_and_version_is_latest(world):
    names = {r["name"] for r in await world.db.fetchall("SELECT name FROM sqlite_master WHERE type='table'")}
    assert {"support_tickets", "faq_entries"} <= names
    assert (await world.db.fetchone("PRAGMA user_version"))[0] == migrations.LATEST_VERSION >= 3


async def test_posts_table_is_untouched_by_support(world):
    cols = {r["name"] for r in await world.db.fetchall("PRAGMA table_info(posts)")}
    assert not any("support" in c or "ticket" in c for c in cols)
    support_cols = {r["name"] for r in await world.db.fetchall("PRAGMA table_info(support_tickets)")}
    assert support_cols == {"ticket_no", "asker_id", "question", "status", "visibility", "answer",
                            "public_question", "created_at", "answered_at"}


async def test_unique_index_allows_one_open_per_asker_only(world):
    repo = world.repos.support
    assert await repo.create(1001, "q1") == 1
    assert await repo.create(1001, "q2") is None                 # 未回答は 1 人 1 件
    assert await repo.create(1002, "q3") == 2                    # 別の人は可
    assert await repo.claim_answer(1, "a", "private", None)
    assert await repo.create(1001, "q4") == 3                    # 回答済みになれば再び可
    assert await repo.create(1002, "q5") is None                 # 1002 は #2 が未回答のまま


async def test_cleared_askers_do_not_collide(world):
    repo = world.repos.support
    for i in range(3):
        no = await repo.create(2000 + i, f"q{i}")
        assert await repo.close(no)                               # asker_id は NULL になる
    assert await repo.create(2000, "again") == 4


async def test_status_and_visibility_checks(world):
    with pytest.raises(sqlite3.IntegrityError):
        await world.db.execute("INSERT INTO support_tickets (question, status, created_at) VALUES ('q','weird',0)")
    with pytest.raises(sqlite3.IntegrityError):
        await world.db.execute("INSERT INTO support_tickets (question, visibility, created_at) VALUES ('q','x',0)")


async def test_claim_answer_is_conditional_and_first_wins(world):
    repo = world.repos.support
    no = await repo.create(3000, "q")
    assert await repo.claim_answer(no, "first", "private", None)
    assert not await repo.claim_answer(no, "second", "public", "x")
    assert (await repo.get(no))["answer"] == "first"


def test_migration_is_idempotent_on_an_existing_database(tmp_path):
    db = tmp_path / "d.db"
    rep = migrations.migrate(db, tmp_path / "b")
    assert rep.to_version == migrations.LATEST_VERSION
    con = sqlite3.connect(db)
    migrations._migration_0003(con)                              # 2 度目でも壊れない（IF NOT EXISTS）
    con.close()
