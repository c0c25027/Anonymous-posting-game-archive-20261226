"""管理者DM通知: 宛先制御・重複防止・失敗時の再試行・本体を止めない。"""
import discord

from bot.services.notification_service import MAX_ATTEMPTS, backoff_seconds
from tests.fakes import FakeUser


async def test_only_registered_admins_with_matching_preference_receive(world):
    await world.admin.add(1, 2, "admin")
    await world.admin.add(1, 3, "admin")
    await world.repos.admins.set_notify(3, False, None)
    await world.repos.notifs.db.execute("DELETE FROM notification_queue")
    n = await world.notifier.notify("critical", "t", "b")
    assert n == 2
    assert {x["recipient_id"] for x in await world.repos.notifs.all()} == {"1", "2"}


async def test_optional_notifications_default_off(world):
    assert await world.notifier.notify("optional", "起動", "b") == 0
    await world.admin.set_notify(1, 1, None, True)
    assert await world.notifier.notify("optional", "起動", "b") == 1


async def test_same_event_is_not_duplicated(world):
    assert await world.notifier.notify("critical", "t", "b", event_id="evt-1") == 1
    assert await world.notifier.notify("critical", "t", "b", event_id="evt-1") == 0
    assert len(await world.repos.notifs.all()) == 1


async def test_delivery_marks_sent_and_dm_content(world):
    await world.notifier.notify("critical", "見出し", "本文")
    assert await world.notifier.send_due() == 1
    assert world.fake.users[1].dms == ["**見出し**\n本文"]
    assert (await world.repos.notifs.all())[0]["status"] == "sent"
    assert await world.notifier.send_due() == 0                  # 再送されない


async def test_dm_failure_does_not_raise_and_is_retried_with_backoff(world):
    world.fake.users[1] = FakeUser(1, fail=discord.Forbidden(
        __import__("types").SimpleNamespace(status=403, reason="x"), "Cannot send"))
    await world.notifier.notify("critical", "t", "b")
    assert await world.notifier.send_due() == 0
    row = (await world.repos.notifs.all())[0]
    assert row["status"] == "pending" and row["attempts"] == 1 and row["last_error"] == "Forbidden"
    assert row["next_attempt_at"] > row["last_attempt_at"]
    assert await world.notifier.send_due() == 0                  # バックオフ中は再送しない


async def test_gives_up_after_max_attempts_and_survives_restart(world):
    world.fake.users[1] = FakeUser(1, fail=RuntimeError("x"))
    await world.notifier.notify("critical", "t", "b")
    for _ in range(MAX_ATTEMPTS):
        await world.db.execute("UPDATE notification_queue SET next_attempt_at=0 WHERE status='pending'")
        await world.notifier.send_due()
    assert (await world.repos.notifs.all())[0]["status"] == "failed"
    # 再起動後（pending が残っている場合）も配信できる
    world.fake.users[1] = FakeUser(1)
    await world.notifier.notify("critical", "t2", "b2")
    assert await world.notifier.send_due() == 1


def test_backoff_grows_and_is_capped():
    assert backoff_seconds(0) == 30 and backoff_seconds(1) == 60 and backoff_seconds(20) == 3600


async def test_enqueue_failure_never_raises(world):
    await world.db.close()
    assert await world.notifier.notify("critical", "t", "b") == 0     # DB が使えなくても例外にしない
    assert await world.notifier.notify_user(1, "t", "b") is False
    await world.db.open()


async def test_test_notification_only_to_admins(world):
    assert await world.notifier.notify_user(1, "通知テスト", "b") is True
    assert await world.notifier.notify_user(999, "通知テスト", "b") is False


async def test_repository_enqueue_reports_duplicates_without_raising(world):
    """重複は例外ではなく False で返る（INSERT OR IGNORE + UNIQUE(event_id, recipient)）。"""
    q = world.repos.notifs
    assert await q.enqueue("e1", "critical", 1, "t", "b") is True
    assert await q.enqueue("e1", "critical", 1, "t", "b") is False
    assert await q.enqueue("e1", "critical", 2, "t", "b") is True      # 宛先が違えば別
