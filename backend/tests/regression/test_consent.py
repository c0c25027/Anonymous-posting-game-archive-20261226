"""開示への同意と、設定変更の注意。同意しないと、どの入口からも投稿できない。"""
import re
import types
from dataclasses import replace

import pytest

from bot.cogs.admin_cog import AdminCog
from bot.cogs.post_cog import PostCog
from bot.services.consent_service import TERMS_VERSION, terms_date
from bot.ui.views import AdminCustomModal, AnonModal, MediaModal, PostButtonView
from tests.conftest import ROOT
from tests.interactions import UiInteraction, button
from tests.regression.test_reaction_v2 import payload

UID, ADMIN = 7001, 1


async def press_post(app, uid=UID, name="post_button"):
    ia = UiInteraction(uid)
    await getattr(PostButtonView(app), name).callback(ia)
    return ia


def consent_view(ia):
    return ia.messages[0][1]["view"]


async def read_terms(app, uid=UID):
    """投稿ボタンを押し、はじめての人なら「読みました」まで進んで、条件を確かめる画面を返します。"""
    ia = await press_post(app, uid)
    if any("読みました" in (getattr(c, "label", "") or "") for c in consent_view(ia).children):
        press = UiInteraction(uid)
        await button(consent_view(ia), "読みました").callback(press)
        press.messages.append((None, {**press.edits[-1], "ephemeral": True}))
        return press
    return ia


async def agree(app, uid=UID):
    ia = await read_terms(app, uid)
    press = UiInteraction(uid)
    await button(consent_view(ia), "進む").callback(press)
    return press


async def set_threshold(app, count):
    ia = UiInteraction(ADMIN)
    await AdminCog.set_threshold.callback(AdminCog(types.SimpleNamespace(app=app)), ia, count)
    return ia


async def test_first_post_guides_to_the_terms_before_asking_for_consent(strict_world):
    ia = await press_post(strict_world)
    assert ia.modal is None and ia.all_private() and "利用規約を読んでください" in ia.text
    assert "完全な匿名ではありません" in ia.text and terms_date() in ia.text        # 大事なことは、規約を開かなくても読める
    assert [c.label for c in consent_view(ia).children] == ["利用規約を読む", "読みました", "やめる"]
    press = UiInteraction(UID)
    await button(consent_view(ia), "読みました").callback(press)
    assert press.modal is None and press.messages == [] and "投稿の前に" in press.text   # 同じ画面を書き換えて進む
    assert [c.label for c in press.edits[-1]["view"].children] == ["同意して投稿へ進む", "やめる"]
    assert await strict_world.repos.consents.get(UID) is None                      # 読んだだけでは、同意にならない


async def test_terms_are_shown_in_discord_when_there_is_no_public_page(strict_world):
    ia = UiInteraction(UID)
    await button(consent_view(await press_post(strict_world)), "利用規約を読む").callback(ia)
    assert ia.all_private() and all(len(text) <= 2000 for text, _ in ia.messages)
    for phrase in ("# 利用規約", "13歳以上", "第8条（禁止事項）", "責任の範囲", "第16条（連絡方法）"):
        assert phrase in ia.text, phrase
    assert "privacy-policy.md" not in ia.text                                      # Discord で開けないリンクは残さない


async def test_terms_button_is_a_link_when_the_page_is_public(strict_world):
    app = strict_world
    app.config = replace(app.config, terms_url="https://example.com/t")
    read = button(consent_view(await press_post(app)), "利用規約を読む")
    assert read.url == "https://example.com/t"


async def test_terms_file_that_cannot_be_read_is_reported(strict_world):
    app = strict_world
    app.manual.config = replace(app.config, terms_file=app.config.data_dir / "none.md")
    assert "管理者にお知らせください" in app.manual.terms_pages()[0]


async def test_person_stopped_while_reading_cannot_go_on(strict_world):
    app = strict_world
    ia = await press_post(app)
    await app.repos.restrictions.add(1, UID, "確認のため", 4102444800, ADMIN)
    press = UiInteraction(UID)
    await button(consent_view(ia), "読みました").callback(press)
    assert press.modal is None and "確認のため" in press.text


def test_version_in_the_bot_matches_the_document():
    """規約の文書だけ、または Bot だけを新しくして、同意の内容が食い違うのを防ぐ。"""
    for name in ("terms.md", "privacy-policy.md"):
        text = (ROOT.parent / "docs" / name).read_text(encoding="utf-8")
        assert re.search(r"^版: (.+)$", text, re.M).group(1) == terms_date(TERMS_VERSION), name


async def test_consent_to_an_older_version_is_asked_again(strict_world):
    app = strict_world
    await agree(app)
    await app.db.execute("UPDATE user_consents SET terms_version = 1")
    assert "利用規約を読んでください" in (await press_post(app)).text


async def test_first_post_shows_conditions_and_opens_the_form_after_agreeing(strict_world):
    ia = await read_terms(strict_world)
    assert ia.modal is None and ia.all_private()
    for phrase in ("完全な匿名ではありません", "9個", "<#200>", "90日", "/my_data"):
        assert phrase in ia.text, phrase
    assert await strict_world.repos.consents.get(UID) is None                      # 見ただけでは記録しない
    press = UiInteraction(UID)
    await button(consent_view(ia), "同意して投稿へ進む").callback(press)
    assert isinstance(press.modal, AnonModal) and ia.edits[-1]["view"] is None
    row = await strict_world.repos.consents.get(UID)
    assert row["withdrawn_at"] is None and "9個" in row["conditions"]             # 同意した内容を残す
    assert isinstance((await press_post(strict_world)).modal, AnonModal)          # 2回目からは、すぐに入力画面


async def test_cancel_records_nothing(strict_world):
    for ia in (await press_post(strict_world), await read_terms(strict_world)):
        await button(consent_view(ia), "やめる").callback(UiInteraction(UID))
    assert await strict_world.repos.consents.get(UID) is None


async def test_nobody_else_can_press_the_button(strict_world):
    view = consent_view(await press_post(strict_world))
    assert not await view.interaction_check(UiInteraction(UID + 1)) and await view.interaction_check(UiInteraction(UID))


async def test_every_entrance_requires_consent(strict_world):
    app = strict_world
    bot = types.SimpleNamespace(app=app)
    file = types.SimpleNamespace(filename="a.png", size=1)
    for ia in (await press_post(app), await press_post(app, name="media_button")):
        assert ia.modal is None and "利用規約を読んでください" in ia.text
    ia = UiInteraction(UID)
    await PostCog.anon_post_image.callback(PostCog(bot), ia, file)
    assert "利用規約を読んでください" in ia.text
    ia = UiInteraction(ADMIN)
    await AdminCog.anon_custom.callback(AdminCog(bot), ia)
    assert ia.modal is None and "利用規約を読んでください" in ia.text
    assert (await app.post.create(UID, "直接")).error == "consent"                 # 入口を通らなくても止まる
    assert await app.repos.posts.count() == 0


async def test_forms_show_the_current_conditions(strict_world):
    await agree(strict_world, ADMIN)
    line = await strict_world.condition_line()
    for modal in (AnonModal(strict_world, line), MediaModal(strict_world, line), AdminCustomModal(strict_world, line)):
        assert modal.children[0].content == line and "9個" in line and len(modal.children) <= 5


async def test_setting_change_is_shown_once_before_the_next_post(strict_world):
    app = strict_world
    await agree(app)
    await set_threshold(app, 6)
    ia = await press_post(app)
    assert ia.modal is None and "設定が変わりました" in ia.text and "9個" in ia.text and "6個" in ia.text
    press = UiInteraction(UID)
    await button(consent_view(ia), "確認して投稿へ進む").callback(press)
    assert isinstance(press.modal, AnonModal) and isinstance((await press_post(app)).modal, AnonModal)


async def test_several_changes_are_merged_and_reverted_ones_are_not_shown(strict_world):
    app = strict_world
    await agree(app)
    for n in (6, 7, 9):
        await set_threshold(app, n)
    assert isinstance((await press_post(app)).modal, AnonModal)                    # 元に戻ったので、注意は要らない
    await set_threshold(app, 5)
    await app.rules.save(ADMIN, "仲良く", "")
    state = await app.consent.state(UID)
    assert [(c.before, c.after) for c in state.changes] == [("9個", "5個"), ("（なし）", "仲良く")]


async def test_change_while_reading_is_shown_again(strict_world):
    app = strict_world
    ia = await read_terms(app)
    await set_threshold(app, 4)
    press = UiInteraction(UID)
    await button(consent_view(ia), "進む").callback(press)
    assert press.modal is None and "**4個**" in press.text                         # 古い条件への同意は記録しない
    assert await app.repos.consents.get(UID) is None


async def test_change_while_writing_returns_the_text(strict_world):
    app = strict_world
    modal = (await agree(app)).modal
    await set_threshold(app, 4)
    modal.content._value, modal.reply_id._value = "書いた文", ""
    ia = UiInteraction(UID)
    await modal.on_submit(ia)
    assert "書いた文" in ia.text and ia.all_private() and await app.repos.posts.count() == 0


async def test_conditions_are_kept_per_post(strict_world):
    """閾値を下げても、前の投稿には及ばない。上げても、前の投稿は投稿したときの値で開示される。"""
    app = strict_world
    await agree(app)
    old = (await app.post.create(UID, "9個のときの投稿")).post_id
    await set_threshold(app, 4)
    await agree(app)
    new = (await app.post.create(UID, "4個のときの投稿")).post_id
    results = {}
    for pid in (old, new):
        msg = app.fake.post.messages[int((await app.repos.posts.get(pid))["message_id"])]
        msg.reactions = [types.SimpleNamespace(emoji="🔍", count=4)]
        results[pid] = await app.reveal.on_reaction_add(payload(msg.id))
    assert results[old] is None and results[new].status == "revealed"


@pytest.mark.parametrize("count,ok", [(1, False), (3, False), (4, True)])
async def test_threshold_has_a_lower_limit(strict_world, count, ok):
    ia = await set_threshold(strict_world, count)
    assert ("✅" in ia.text) is ok
    assert await strict_world.reveal.get_threshold() == (4 if ok else 9)


async def test_withdrawn_or_missing_consent_is_never_revealed(strict_world):
    app = strict_world
    await agree(app)
    await app.repos.settings.set_weekly(True, 3, 6, 21, 0)
    pid = (await app.post.create(UID, "本文")).post_id
    assert await app.consent.withdraw(UID)
    assert (await app.reveal.reveal(pid, "reaction")).status == "not_claimable"
    now = (await app.repos.posts.get(pid))["timestamp"] + 1
    assert await app.repos.posts.weekly_candidates(10, now) == []
    assert (await app.post.create(UID, "もう一度")).error == "consent"
    await agree(app)                                                               # 同意し直すと、対象に戻る
    assert [r["post_id"] for r in await app.repos.posts.weekly_candidates(10, now)] == [pid]


async def test_withdrawal_during_the_weekly_job_is_not_reported_as_a_failure(strict_world):
    """「この番号だけ開示できなかった」と管理者に伝わると、取り消した人の手がかりになる。"""
    app = strict_world
    await agree(app)
    pid = (await app.post.create(UID, "本文")).post_id
    await app.consent.withdraw(UID)
    job = await app.repos.jobs.try_start("weekly_reveal", "k")
    await app.weekly._reveal_selected(job, "k", [pid])
    assert app.fake.reveal.sent == []
    assert not any("失敗" in n["title"] for n in await app.repos.notifs.all())


async def test_posts_written_while_weekly_was_off_are_not_drawn(strict_world):
    app = strict_world
    await agree(app)
    pid = (await app.post.create(UID, "週次がオフのとき")).post_id
    await app.repos.settings.set_weekly(True, 3, 6, 21, 0)
    now = (await app.repos.posts.get(pid))["timestamp"] + 1
    assert await app.repos.posts.weekly_candidates(10, now) == []


async def test_existing_posts_are_mentioned_only_to_people_who_have_them(strict_world):
    app = strict_world
    assert "これまでの投稿" not in (await read_terms(app)).text
    pid = await app.repos.posts.allocate(UID, "猫", 9)
    await app.repos.posts.confirm(pid, 12345)
    assert "これまでの投稿" in (await read_terms(app)).text


async def test_links_are_shown_only_when_configured(strict_world):
    app = strict_world
    assert len(consent_view(await read_terms(app)).children) == 2
    app.config = replace(app.config, terms_url="https://example.com/t", privacy_url="https://example.com/p")
    assert [c.url for c in consent_view(await read_terms(app)).children[2:]] == [
        "https://example.com/t", "https://example.com/p"]


async def test_no_command_shows_who_has_agreed(strict_world):
    """同意した人の一覧や人数は、設定の表示・管理者への通知・監査ログのどこにも出さない。"""
    app = strict_world
    await agree(app)
    ia = UiInteraction(ADMIN)
    await AdminCog.show_settings.callback(AdminCog(types.SimpleNamespace(app=app)), ia)
    out = ia.text
    for t in ("notification_queue", "audit_logs", "settings_changes"):
        out += "".join(str(tuple(r)) for r in await app.db.fetchall(f"SELECT * FROM {t}"))
    assert str(UID) not in out and "同意" not in ia.text
