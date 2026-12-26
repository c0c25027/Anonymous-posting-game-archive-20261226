import sqlite3

import pytest

from bot.database.connection import Database


async def test_pragmas_and_integrity(db):
    assert (await db.fetchone("PRAGMA journal_mode"))[0] == "wal"
    assert (await db.fetchone("PRAGMA foreign_keys"))[0] == 1
    assert (await db.fetchone("PRAGMA busy_timeout"))[0] == 5000
    assert await db.integrity_ok()


async def test_transaction_rolls_back_on_error(db):
    with pytest.raises(RuntimeError):
        async with db.transaction() as tx:
            await tx.execute("INSERT INTO system_state (key, value) VALUES ('x','1')")
            raise RuntimeError("boom")
    assert await db.fetchone("SELECT 1 FROM system_state WHERE key='x'") is None


async def test_transaction_commits(db):
    async with db.transaction() as tx:
        await tx.execute("INSERT INTO system_state (key, value) VALUES ('y','1')")
    assert (await db.fetchone("SELECT value FROM system_state WHERE key='y'"))["value"] == "1"


async def test_sql_injection_is_inert_with_placeholders(db, repos):
    evil = "x'; DROP TABLE posts; --"
    await repos.settings.set(evil, "1")
    assert await repos.settings.get(evil) == "1"
    assert await db.fetchone("SELECT COUNT(*) FROM posts") is not None


async def test_foreign_keys_enforced(db):
    with pytest.raises(sqlite3.IntegrityError):
        await db.execute(
            "INSERT INTO reports (post_id, reporter_id, reason, created_at) VALUES (9999,'1','r',0)")


async def test_check_constraint_rejects_bad_role(db):
    with pytest.raises(sqlite3.IntegrityError):
        await db.execute("INSERT INTO admins (user_id, role, added_by, added_at) VALUES ('1','root','1',0)")


async def test_not_open_raises(tmp_path):
    d = Database(tmp_path / "x.db")
    with pytest.raises(RuntimeError):
        await d.fetchone("SELECT 1")
