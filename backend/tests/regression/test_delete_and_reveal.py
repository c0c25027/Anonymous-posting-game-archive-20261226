"""削除した投稿は、開示の前でも後でも、名前と本文を残さない。"""
import asyncio

import pytest

from bot.cogs.admin_cog import AdminCog  # noqa: F401  (コマンドの読み込みを確かめる)

A = 550001


async def revealed_post(world, method="weekly", text="消したい本文"):
    pid = (await world.post.create(A, text, anon_name="猫")).post_id
    assert (await world.reveal.reveal(pid, method)).status == "revealed"
    return pid


def reveal_text(world):
    return "".join(repr(e.to_dict()) for m in world.fake.reveal.messages.values() for e in m.embeds)


@pytest.mark.parametrize("method", ["weekly", "reaction"])
async def test_deleting_after_the_reveal_erases_the_reveal(world, method):
    """【意図的な変更】旧版では、開示チャンネルに本文と投稿者が残っていた。"""
    pid = await revealed_post(world, method)
    assert str(A) in reveal_text(world)
    assert (await world.manage.delete(A, str(pid))).ok
    text = reveal_text(world)
    assert str(A) not in text and "消したい本文" not in text and "削除された投稿" in text


async def test_admin_deletion_also_erases_the_reveal(world):
    pid = await revealed_post(world)
    assert (await world.post.delete_by_admin(1, pid, "通報")).ok
    assert str(A) not in reveal_text(world)


async def test_old_reveals_without_a_record_are_found_by_link(world):
    """v2 までの開示には、メッセージの記録がない。元の投稿へのリンクで探す。"""
    first, second = await revealed_post(world), await revealed_post(world, text="残す本文")
    await world.db.execute("UPDATE reveal_history SET reveal_message_id=NULL")
    assert (await world.manage.delete(A, str(first))).ok
    text = reveal_text(world)
    assert "消したい本文" not in text and "残す本文" in text and f"{second:04}" in text


async def test_reveal_message_already_removed_is_fine(world):
    pid = await revealed_post(world)
    world.fake.reveal.messages.clear()
    res = await world.manage.delete(A, str(pid))
    assert res.ok and "ただし" not in res.message


async def test_failure_to_erase_is_told_to_the_author_and_admins(world):
    pid = await revealed_post(world)
    await world.db.execute("UPDATE reveal_history SET reveal_message_id=NULL")
    world.fake.reveal.messages.clear()                                     # 記録がなく、探しても見つからない
    res = await world.manage.delete(A, str(pid))
    assert res.ok and "管理者に知らせました" in res.message
    note = next(n for n in await world.repos.notifs.all() if "消せませんでした" in n["title"])
    assert f"No.{pid:04}" in note["body"] and str(A) not in note["body"]


async def test_reveal_and_delete_at_the_same_time_leave_nothing(world):
    for i in range(10):
        pid = (await world.post.create(A, f"同時{i}")).post_id
        tasks = [world.reveal.reveal(pid, "weekly"), world.manage.delete(A, str(pid))]
        await asyncio.gather(*(tasks if i % 2 else tasks[::-1]))
        assert (await world.repos.posts.get(pid))["deleted"] == 1
    assert str(A) not in reveal_text(world) and "同時" not in reveal_text(world)
