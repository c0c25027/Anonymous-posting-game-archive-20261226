"""通報: 通報者は一覧に出ない・Ownerのみ閲覧（閲覧は記録）・削除は理由が監査ログに残る。"""


async def make_post(world, author=4242):
    return (await world.post.create(author, "target post")).post_id


async def test_submit_and_list_hides_reporter_and_author(world):
    pid = await make_post(world, author=4242)
    res = await world.reports.submit(7777, str(pid), "spam")
    assert res.ok
    listed = await world.reports.list_open(1)
    assert listed.ok and "spam" in listed.message
    assert "7777" not in listed.message and "4242" not in listed.message
    assert not (await world.reports.list_open(999)).ok                # 一般ユーザーは不可


async def test_submit_notifies_admins_without_reporter_author_or_reason(world):
    pid = await make_post(world, author=4242)
    await world.reports.submit(7777, str(pid), "secret reason text")
    notes = [n for n in await world.repos.notifs.all() if "通報" in n["title"]]
    assert notes
    for n in notes:
        assert "7777" not in n["body"] and "4242" not in n["body"] and "secret reason" not in n["body"]


async def test_submit_validation(world):
    pid = await make_post(world)
    assert not (await world.reports.submit(1, "abc", "x")).ok
    assert not (await world.reports.submit(1, str(pid), "  ")).ok
    assert not (await world.reports.submit(1, str(pid), "x" * 201)).ok
    assert not (await world.reports.submit(1, "99999", "x")).ok
    await world.repos.posts.mark_deleted(pid)
    assert "既に削除" in (await world.reports.submit(1, str(pid), "x")).message


async def test_resolve_delete_masks_post_and_records(world):
    pid = await make_post(world)
    rid = (await world.reports.submit(7, str(pid), "bad")).data
    assert not (await world.reports.resolve(999, rid, "delete")).ok       # 権限なし
    res = await world.reports.resolve(1, rid, "delete", "規約違反")
    assert res.ok
    assert (await world.repos.posts.get(pid))["deleted"] == 1
    rep = await world.repos.reports.get(rid)
    assert rep["status"] == "resolved" and rep["handled_by"] == "1" and rep["note"] == "規約違反"
    assert any(r["action"] == "post.delete.admin" for r in await world.repos.audit.recent())
    assert "未対応の通報が見つかりません" in (await world.reports.resolve(1, rid, "dismiss")).message
    msg = next(iter(world.fake.post.messages.values()))
    assert "管理者によって削除" in msg.edits[-1]["embed"].description


async def test_resolve_dismiss_keeps_post(world):
    pid = await make_post(world)
    rid = (await world.reports.submit(7, str(pid), "meh")).data
    assert (await world.reports.resolve(1, rid, "dismiss")).ok
    assert (await world.repos.posts.get(pid))["deleted"] == 0
    assert (await world.repos.reports.get(rid))["status"] == "dismissed"
    assert not (await world.reports.resolve(1, 99999, "dismiss")).ok


async def test_only_owner_can_view_reporter_and_view_is_audited(world):
    await world.admin.add(1, 2, "admin")
    pid = await make_post(world)
    rid = (await world.reports.submit(7777, str(pid), "x")).data
    assert not (await world.reports.reporter_of(2, rid)).ok               # Admin は不可
    res = await world.reports.reporter_of(1, rid)
    assert res.ok and "<@7777>" in res.message
    assert any(r["action"] == "report.reporter.view" for r in await world.repos.audit.recent())
    assert any(r["action"] == "report.reporter" and r["result"] == "denied" for r in await world.repos.audit.recent())
