import datetime
import sqlite3

from bot.services.backup_service import BackupService


async def test_backup_is_consistent_and_includes_wal_data(world):
    await world.post.create(10, "x")                                # WAL にしか無い可能性のあるデータ
    path = await world.backup.run("manual", actor_id=1)
    assert path and path.exists()
    con = sqlite3.connect(path)
    assert con.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
    assert con.execute("SELECT COUNT(*) FROM posts").fetchone()[0] == 1
    assert any(r["action"] == "backup.run" and r["result"] == "ok" for r in await world.repos.audit.recent())


async def test_old_generations_are_pruned(world):
    world.backup.config = type(world.config)(**{**world.config.__dict__, "backup_keep": 3})
    for i in range(6):
        assert await world.backup.run(f"t{i}")
    files = world.backup.list()
    assert len(files) == 3 and files[-1].name.endswith("t5.db")


async def test_pre_migration_backups_are_not_pruned(world):
    world.config.backup_dir.mkdir(parents=True, exist_ok=True)
    keep = world.config.backup_dir / "pre-migration-v0-to-v1-x.db"
    keep.write_bytes(b"x")
    world.backup.config = type(world.config)(**{**world.config.__dict__, "backup_keep": 1})
    await world.backup.run("a")
    await world.backup.run("b")
    assert keep.exists() and len(world.backup.list()) == 1


async def test_failure_is_logged_and_notified_not_raised(world, monkeypatch):
    def boom(*a, **k):
        raise OSError("disk full")
    monkeypatch.setattr("bot.services.backup_service.backup_sqlite", boom)
    assert await world.backup.run("manual") is None
    assert any("バックアップに失敗" in n["title"] for n in await world.repos.notifs.all())
    assert any(r["action"] == "backup.run" and r["result"] == "error" for r in await world.repos.audit.recent())


async def test_daily_backup_runs_once_per_day_after_configured_hour(world):
    svc = BackupService(world.config, world.repos.jobs, world.repos.audit, world.notifier)
    utc = datetime.timezone.utc
    early = datetime.datetime(2026, 11, 17, 17, 0, tzinfo=utc)       # JST 02:00 (< 03:00)
    on = datetime.datetime(2026, 11, 17, 18, 30, tzinfo=utc)         # JST 03:30
    assert await svc.run_daily_if_due(early) is None
    assert await svc.run_daily_if_due(on) is not None
    assert await svc.run_daily_if_due(on) is None                    # 同じ日は1回だけ
    next_day = on + datetime.timedelta(days=1)
    assert await svc.run_daily_if_due(next_day) is not None
