"""運用CLI（移行の試走・検証・復旧）。旧DBは、スキーマ3の形で作る。"""
import sqlite3

import pytest

from bot import cli
from tests.integration.test_migration_to_v3 import make_v2_db


@pytest.fixture
def legacy_db(tmp_path):
    path = tmp_path / "data" / "post_data.db"
    make_v2_db(path)
    return path


def version(path):
    return sqlite3.connect(path).execute("PRAGMA user_version").fetchone()[0]


async def test_dry_run_does_not_touch_the_original(legacy_db, capsys):
    before = legacy_db.read_bytes()
    assert cli.main(["migrate", "--db", str(legacy_db), "--dry-run"]) == 0
    out = capsys.readouterr().out
    assert "試走" in out and "投稿 4件" in out and "一致" in out
    assert legacy_db.read_bytes() == before and version(legacy_db) == 3
    assert not (legacy_db.parent / "backups").exists()


async def test_migrate_verify_restore_roundtrip(legacy_db, capsys):
    assert cli.main(["migrate", "--db", str(legacy_db)]) == 0
    assert version(legacy_db) == cli.LATEST_VERSION and list((legacy_db.parent / "backups").glob("pre-migration-*.db"))
    assert cli.main(["verify", "--db", str(legacy_db)]) == 0
    backup = next((legacy_db.parent / "backups").glob("pre-migration-*.db"))
    assert cli.main(["restore", "--backup", str(backup), "--db", str(legacy_db)]) == 0
    assert version(legacy_db) == 3                                   # 旧DBへ戻った
    assert cli.main(["verify", "--db", str(legacy_db)]) == 1          # 古い形のまま: 最新ではない
    assert "最新" in capsys.readouterr().out


def test_missing_files_are_reported(tmp_path, capsys):
    assert cli.main(["migrate", "--db", str(tmp_path / "x.db")]) == 2
    assert cli.main(["verify", "--db", str(tmp_path / "x.db")]) == 2
    assert cli.main(["restore", "--backup", str(tmp_path / "b.db"), "--db", str(tmp_path / "x.db")]) == 2


def test_restore_refuses_corrupt_backup(tmp_path):
    bad = tmp_path / "bad.db"
    bad.write_bytes(b"this is not a sqlite database" * 50)
    db = tmp_path / "live.db"
    db.write_bytes(b"keep me")
    assert cli.main(["restore", "--backup", str(bad), "--db", str(db)]) == 1
    assert db.read_bytes() == b"keep me"                              # 破損バックアップで現行DBを上書きしない


def test_verify_reports_unreadable_db_without_traceback(tmp_path, capsys):
    bad = tmp_path / "bad.db"
    bad.write_bytes(b"not a database" * 100)
    assert cli.main(["verify", "--db", str(bad)]) == 1
    assert "読み込めません" in capsys.readouterr().out
