"""投稿の停止。管理者には投稿番号だけが分かり、投稿者が誰かは分からない。"""
import logging
import time

from bot.utils.logging_setup import JsonFormatter, quiet_noisy_loggers
from tests.regression.test_consent import press_post

ADMIN, A, B = 1, 660001, 660002


async def new_post(world, uid=A):
    return (await world.post.create(uid, "本文")).post_id


async def test_stop_blocks_the_author_and_tells_only_them(world):
    pid = await new_post(world)
    res = await world.restrictions.stop(ADMIN, str(pid), 24, "嫌がらせ")
    assert res.ok and str(A) not in res.message
    ia = await press_post(world, A)
    assert ia.modal is None and ia.all_private() and "嫌がらせ" in ia.text
    assert (await world.post.create(A, "x")).error == "restricted"
    assert (await world.post.create(B, "x")).ok                                    # ほかの人は投稿できる


async def test_stopped_person_can_still_delete_and_report(world):
    mine, other = await new_post(world, A), await new_post(world, B)
    await world.restrictions.stop(ADMIN, str(mine), 24, "理由")
    assert (await world.manage.delete(A, str(mine))).ok and (await world.manage.report(A, str(other), "理由")).ok


async def test_works_on_deleted_posts(world):
    """荒らして消した人も、番号から止められる(強制開示の代わりになる)。"""
    pid = await new_post(world)
    await world.manage.delete(A, str(pid))
    assert (await world.restrictions.stop(ADMIN, str(pid), 1, "理由")).ok
    assert (await world.post.create(A, "x")).error == "restricted"


async def test_answers_do_not_tell_whether_two_posts_share_an_author(world):
    """同じ人の2件と、別の人の2件とで、停止・解除の応答が変わらない。"""
    def shape(text, pid):
        return text.replace(f"{pid:04}", "N")[:20] + text[-20:]
    same = [await new_post(world, A), await new_post(world, A)]
    diff = [await new_post(world, B), await new_post(world, B + 1)]
    outs = {}
    for name, (first, second) in {"same": same, "diff": diff}.items():
        a = await world.restrictions.stop(ADMIN, str(first), 24, "理由")
        b = await world.restrictions.stop(ADMIN, str(second), 24, "理由")
        c = await world.restrictions.resume(ADMIN, str(first))
        outs[name] = [shape(r.message, p) for r, p in ((a, first), (b, second), (c, first))]
    assert outs["same"] == outs["diff"]
    assert (await world.post.create(A, "x")).error == "restricted"                 # もう1つの停止が残っている
    assert (await world.post.create(B, "x")).ok


async def test_list_shows_only_numbers(world):
    pid = await new_post(world)
    await world.restrictions.stop(ADMIN, str(pid), 24, "理由")
    text = (await world.restrictions.list_active(ADMIN)).message
    assert f"No.{pid:04}" in text and str(A) not in text
    assert "user_id" not in (await world.repos.restrictions.list_active())[0].keys()


async def test_input_and_permission_checks(world):
    pid = await new_post(world)
    assert "管理者のみ" in (await world.restrictions.stop(A, str(pid), 24, "理由")).message
    for args in (("abc", 24, "理由"), (str(pid), 5, "理由"), (str(pid), 24, " "), (str(pid), 24, "あ" * 201), ("99999", 24, "理由")):
        assert not (await world.restrictions.stop(ADMIN, *args)).ok
    assert not (await world.restrictions.resume(ADMIN, str(pid))).ok


async def test_expired_stop_ends_and_forgets_the_user(world):
    pid = await new_post(world)
    await world.restrictions.stop(ADMIN, str(pid), 1, "理由")
    await world.db.execute("UPDATE post_restrictions SET until=?", (time.time() - 1,))
    assert (await world.post.create(A, "x")).ok
    assert await world.repos.restrictions.forget_finished() == 1
    assert (await world.db.fetchone("SELECT user_id FROM post_restrictions"))["user_id"] is None


async def test_reset_count_keeps_the_stop_but_forgets_the_number(world):
    pid = await new_post(world)
    await world.restrictions.stop(ADMIN, str(pid), 24, "理由")
    await world.repos.posts.reset_all()
    assert (await world.post.create(A, "x")).error == "restricted"
    assert "リセット前" in (await world.restrictions.list_active(ADMIN)).message


async def test_author_never_appears_in_notices_audit_or_logs(world, caplog):
    quiet_noisy_loggers()
    pid = await new_post(world)
    with caplog.at_level(logging.DEBUG):
        await world.restrictions.stop(ADMIN, str(pid), 24, "理由")
        await world.restrictions.resume(ADMIN, str(pid))
    out = "\n".join(JsonFormatter().format(r) for r in caplog.records)
    for table in ("notification_queue", "audit_logs"):
        out += "".join(str(tuple(r)) for r in await world.db.fetchall(f"SELECT * FROM {table}"))
    assert str(A) not in out and "投稿が停止されました" in out
