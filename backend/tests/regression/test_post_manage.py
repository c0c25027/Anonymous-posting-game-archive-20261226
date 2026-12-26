"""📢 の削除・通報。押した後に「自分の投稿を削除」か「投稿を通報」を選ぶ。結果は本人にだけ返す。"""
import logging

import discord
import pytest

from bot.ui.views import DeleteModal, PostButtonView, ReportModal
from bot.utils.logging_setup import JsonFormatter, quiet_noisy_loggers
from tests.interactions import UiInteraction, button

AUTHOR, OTHER = 910001, 910002


@pytest.fixture(autouse=True)
def production_logger_levels():
    """本番と同じ、ライブラリのログレベルの固定を適用する。"""
    quiet_noisy_loggers()


async def submit(modal, uid, number, reason=None):
    modal.number._value = number
    if reason is not None:
        modal.reason._value = reason
    ia = UiInteraction(uid)
    await modal.on_submit(ia)
    assert ia.all_private()
    return ia


async def delete(world, uid, number):
    return await submit(DeleteModal(world), uid, str(number))


async def report(world, uid, number, reason="理由"):
    return await submit(ReportModal(world), uid, str(number), reason)


async def new_post(world, uid=AUTHOR):
    return (await world.post.create(uid, "本文")).post_id


def test_button_is_emoji_only_grey_in_the_first_row():
    btn = next(i for i in PostButtonView(object()).children if i.custom_id == "anon_manage_btn")
    assert btn.label is None and str(btn.emoji) == "📢"
    assert btn.style == discord.ButtonStyle.secondary and btn.row == 0


async def test_button_offers_two_separate_choices(world):
    ia = UiInteraction(OTHER)
    await PostButtonView(world).manage_button.callback(ia)
    view = ia.messages[0][1]["view"]
    for label, modal in (("削除", DeleteModal), ("通報", ReportModal)):
        press = UiInteraction(OTHER)
        await button(view, label).callback(press)
        assert isinstance(press.modal, modal)
    other_guild = UiInteraction(OTHER, guild_id=999)
    await PostButtonView(world).manage_button.callback(other_guild)
    assert "利用できません" in other_guild.text


async def test_delete_own_post(world):
    pid = await new_post(world)
    assert f"No.{pid:04} の投稿を削除しました" in (await delete(world, AUTHOR, pid)).text
    assert (await world.repos.posts.get(pid))["deleted"] == 1
    assert "既に削除されています" in (await delete(world, AUTHOR, pid)).text


async def test_wrong_number_in_delete_never_becomes_a_report(world):
    """【意図的な変更】旧版では、他人の番号を入れると通報になっていた。"""
    pid = await new_post(world)
    assert "他人の投稿は削除できません" in (await delete(world, OTHER, pid)).text
    assert await world.db.fetchall("SELECT 1 FROM reports") == []
    assert (await world.repos.posts.get(pid))["deleted"] == 0


async def test_report_does_not_delete_and_own_post_is_refused(world):
    pid = await new_post(world)
    assert "通報を受け付けました" in (await report(world, OTHER, pid)).text
    assert "あなたの投稿です" in (await report(world, AUTHOR, pid)).text
    rows = await world.db.fetchall("SELECT reporter_id FROM reports")
    assert [r["reporter_id"] for r in rows] == [str(OTHER)]
    assert (await world.repos.posts.get(pid))["deleted"] == 0
    assert "既に通報済み" in (await report(world, OTHER, pid)).text


@pytest.mark.parametrize("number", ["", "abc", "１２３", "12 3", "-1", "9999999999"])
async def test_invalid_numbers_are_rejected(world, number):
    assert "数字で入力" in (await delete(world, OTHER, number)).text
    assert "数字で入力" in (await report(world, OTHER, number)).text


async def test_no_ids_in_logs_or_admin_notice(world, caplog):
    pid = await new_post(world)
    with caplog.at_level(logging.DEBUG):
        await report(world, OTHER, pid)
        await delete(world, AUTHOR, pid)
    out = "\n".join(JsonFormatter().format(r) for r in caplog.records)
    out += "".join(f"{q['title']}{q['body']}" for q in await world.db.fetchall("SELECT * FROM notification_queue"))
    assert str(AUTHOR) not in out and str(OTHER) not in out
