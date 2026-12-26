"""Owner/Admin の権限モデル。拒否は監査ログに残り、最後のOwnerは守られる。"""


async def actions(world, result):
    rows = await world.repos.audit.recent(100)
    return [(r["action"], r["result"]) for r in rows if r["result"] == result]


async def test_bootstrap_owner_from_env_is_idempotent(world):
    assert await world.admin.role_of(1) == "owner"           # config.owner_user_id=1
    assert await world.admin.bootstrap_owner(1) is False
    assert await world.repos.admins.count_owners() == 1


async def test_owner_can_add_and_remove_admin(world):
    res = await world.admin.add(1, 2, "admin")
    assert res.ok and await world.admin.role_of(2) == "admin"
    assert (await world.admin.remove(1, 2)).ok and await world.admin.role_of(2) is None


async def test_admin_cannot_manage_admins_or_promote_self(world):
    await world.admin.add(1, 2, "admin")
    assert not (await world.admin.add(2, 3, "admin")).ok
    assert not (await world.admin.add(2, 2, "owner")).ok            # 自己昇格
    assert not (await world.admin.remove(2, 1)).ok
    assert await world.admin.role_of(2) == "admin" and await world.admin.role_of(3) is None
    denied = await actions(world, "denied")
    assert ("admin.add", "denied") in denied and ("admin.remove", "denied") in denied


async def test_non_admin_is_denied_and_audited(world):
    assert not await world.admin.check(999, "admin", "setup_anon")
    assert ("setup_anon", "denied") in await actions(world, "denied")


async def test_last_owner_cannot_be_removed_even_by_self(world):
    res = await world.admin.remove(1, 1)
    assert not res.ok and "最後のOwner" in res.message and await world.admin.role_of(1) == "owner"


async def test_owner_can_be_removed_when_another_owner_exists(world):
    await world.admin.add(1, 2, "owner")
    assert (await world.admin.remove(1, 2)).ok
    await world.admin.add(1, 3, "owner")
    assert (await world.admin.remove(3, 1)).ok                      # 別のOwnerが残るので可
    assert await world.repos.admins.count_owners() == 1


async def test_adding_same_role_again_is_a_noop(world):
    await world.admin.add(1, 2, "admin")
    assert not (await world.admin.add(1, 2, "admin")).ok


async def test_invalid_role_rejected(world):
    assert not (await world.admin.add(1, 2, "root")).ok


async def test_role_hierarchy(world):
    await world.admin.add(1, 2, "admin")
    assert await world.admin.has_role(2, "admin") and not await world.admin.has_role(2, "owner")
    assert await world.admin.has_role(1, "admin") and await world.admin.has_role(1, "owner")


async def test_notify_settings_self_and_others(world):
    await world.admin.add(1, 2, "admin")
    assert (await world.admin.set_notify(2, 2, False, True)).ok
    row = await world.repos.admins.get(2)
    assert (row.notify_critical, row.notify_optional) == (False, True)
    assert not (await world.admin.set_notify(2, 1, False, None)).ok  # 他人の設定はOwnerのみ
    assert (await world.admin.set_notify(1, 2, True, None)).ok
    assert not (await world.admin.set_notify(999, 999, True, None)).ok


async def test_admin_changes_are_notified_to_admins_only(world):
    await world.admin.add(1, 2, "admin")
    notes = await world.repos.notifs.all()
    assert {n["recipient_id"] for n in notes} <= {"1", "2"}
    assert any("管理者が追加" in n["title"] for n in notes)
