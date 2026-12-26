"""サポート（機能3-2・3-3）。受付の制限・管理者への連絡・回答（先着1名）・全体公開（運営のシステムメッセージ）・FAQ・匿名性。"""
import asyncio
import logging
import types

import discord
import pytest

from bot.cogs.support_cog import SupportCog
from bot.services import support_service
from bot.ui.views import (SupportAnswerButton, SupportAnswerModal, SupportAskButton, SupportAskModal)
from bot.utils.logging_setup import JsonFormatter, quiet_noisy_loggers
from tests.fakes import FakeUser
from tests.integration.test_app_and_guard import FakeInteraction

ASKER = 777000777
OTHER = 888000888
ADMIN2 = 2
Q = "投稿の削除はどうすればいいですか？"


@pytest.fixture(autouse=True)
def production_logger_levels():
    """本番と同じ、ライブラリのログレベルの固定を適用する。"""
    quiet_noisy_loggers()


@pytest.fixture
def clock():
    """クールダウンの時計（秒）。テストが進める。"""
    return types.SimpleNamespace(now=1000.0)


@pytest.fixture
def svc(world, clock):
    """時計と待ち時間を差し替えたサポートサービス。"""
    world.support._mono = lambda: clock.now
    world.sleeps = []

    async def spy(s):
        world.sleeps.append(s)
    world.support._sleep = spy
    return world.support


def forbidden():
    return discord.Forbidden(types.SimpleNamespace(status=403, reason="x"), "closed")


def dms(world, uid):
    return world.fake.users[uid].dms if uid in world.fake.users else []


async def dump(world):
    lines = []
    for t in await world.db.fetchall("SELECT name FROM sqlite_master WHERE type='table'"):
        for row in await world.db.fetchall(f"SELECT * FROM {t['name']}"):  # noqa: S608 - 内部の表名
            lines.append("|".join(str(v) for v in tuple(row)))
    return "\n".join(lines)


def logs(caplog):
    return "\n".join(JsonFormatter().format(r) for r in caplog.records)


# ---------------------------------------------------------------- 受付

async def test_ask_creates_ticket_and_tells_admin_with_number_and_question_only(world, svc):
    res = await svc.ask(ASKER, Q)
    assert res.status == "ok" and res.ticket_no == 1 and "#1" in res.message
    text = "\n".join(dms(world, 1))
    assert "#1" in text and Q in text and str(ASKER) not in text
    view = world.fake.users[1].sent_kw[0]["view"]
    assert isinstance(view.children[0], SupportAnswerButton) and view.children[0].ticket_no == 1
    row = await world.repos.support.get(1)
    assert row["status"] == "open" and row["asker_id"] == str(ASKER) and row["question"] == Q


async def test_one_open_question_per_user_but_others_can_ask(world, svc, clock):
    assert (await svc.ask(ASKER, Q)).status == "ok"
    clock.now += 10_000                              # クールダウンは過ぎていても、未回答がある
    assert (await svc.ask(ASKER, "もう一件")).status == "open_exists"
    assert (await svc.ask(OTHER, "別の人の質問")).status == "ok"


async def test_cooldown_applies_after_an_answer_and_expires_after_ten_minutes(world, svc, clock):
    assert (await svc.ask(ASKER, Q)).status == "ok"
    assert (await svc.answer(1, 1, "回答です", "private")).ok
    clock.now += support_service.ASK_COOLDOWN_SECONDS - 1
    assert (await svc.ask(ASKER, "次の質問")).status == "cooldown"
    clock.now += 1
    assert (await svc.ask(ASKER, "次の質問")).status == "ok"


async def test_cooldown_is_exactly_ten_minutes(world, svc, clock):
    assert support_service.ASK_COOLDOWN_SECONDS == 600.0
    await svc.ask(ASKER, Q)
    await svc.answer(1, 1, "回答", "private")
    clock.now += 61                                   # 1 分では、まだ続けて送れない
    assert (await svc.ask(ASKER, "次")).status == "cooldown"
    clock.now += 538
    assert (await svc.ask(ASKER, "次")).status == "cooldown"      # 599 秒
    clock.now += 1
    assert (await svc.ask(ASKER, "次")).status == "ok"            # 600 秒


async def test_cooldown_is_memory_only(world, svc):
    await svc.ask(ASKER, Q)
    assert ASKER in svc._last_ask
    assert "cooldown" not in (await dump(world)).lower()
    svc._last_ask.clear()                            # 再起動と同じ: 記憶は消える（DBには無い）


@pytest.mark.parametrize("text,status", [("", "empty"), ("   ", "empty"), ("あ" * 1000, "ok"), ("あ" * 1001, "too_long")])
async def test_question_length_boundaries(world, svc, text, status):
    assert (await svc.ask(ASKER, text)).status == status


async def test_failed_validation_does_not_start_the_cooldown(world, svc):
    assert (await svc.ask(ASKER, "")).status == "empty"
    assert (await svc.ask(ASKER, Q)).status == "ok"


async def test_unreachable_admins_leave_ticket_open_and_queue_a_number_only_notice(world, svc):
    world.fake.users[1] = FakeUser(1, fail=forbidden())
    res = await svc.ask(ASKER, Q)
    assert res.status == "ok" and (await world.repos.support.get(1))["status"] == "open"
    assert world.sleeps == [5.0, 15.0]               # 管理者へは最大3回
    rows = await world.db.fetchall("SELECT title, body FROM notification_queue WHERE event_id='support-new:1'")
    assert rows and "#1" in rows[0]["body"] and Q not in rows[0]["body"] and str(ASKER) not in rows[0]["body"]


async def test_admin_dm_retries_then_succeeds(world, svc):
    class Flaky(FakeUser):
        left = 2

        async def send(self, content="", **kw):
            if self.left:
                self.left -= 1
                raise RuntimeError("temporary")
            await super().send(content, **kw)
    world.fake.users[1] = Flaky(1)
    await svc.ask(ASKER, Q)
    assert len(world.fake.users[1].dms) == 1 and world.sleeps == [5.0, 15.0]
    assert await world.db.fetchone("SELECT 1 FROM notification_queue") is None


# ---------------------------------------------------------------- 回答（非公開）

async def test_private_answer_goes_to_asker_and_asker_id_is_dropped(world, svc):
    await svc.ask(ASKER, Q)
    res = await svc.answer(1, 1, "マイページから削除できます", "private")
    assert res.ok
    text = "\n".join(dms(world, ASKER))
    assert "運営からの回答" in text and Q in text and "マイページから削除できます" in text
    row = await world.repos.support.get(1)
    assert row["status"] == "answered" and row["visibility"] == "private" and row["asker_id"] is None
    assert str(ASKER) not in await dump(world)       # 回答後は、DBのどこにも質問者のIDが無い
    assert await world.repos.support.list_faq() == []   # 非公開は FAQ に載せない


async def test_first_answer_wins_when_two_admins_answer_at_once(world, svc):
    await world.repos.admins.upsert(ADMIN2, "admin", 1)
    await svc.ask(ASKER, Q)
    a, b = await asyncio.gather(svc.answer(1, 1, "回答A", "private"), svc.answer(ADMIN2, 1, "回答B", "private"))
    assert sorted([a.ok, b.ok]) == [False, True]
    assert len(dms(world, ASKER)) == 1
    loser = a if not a.ok else b
    assert "すでに回答済み" in loser.message


async def test_non_admin_cannot_answer_or_close_or_publish(world, svc):
    await svc.ask(ASKER, Q)
    for call in (svc.answer(OTHER, 1, "x", "private"), svc.close(OTHER, 1), svc.publish(OTHER, 1)):
        assert not (await call).ok
    assert (await world.repos.support.get(1))["status"] == "open"
    assert not dms(world, ASKER)


@pytest.mark.parametrize("answer,vis", [("", "private"), ("  ", "private"), ("あ" * 1501, "private"), ("ok", "everyone")])
async def test_answer_validation(world, svc, answer, vis):
    await svc.ask(ASKER, Q)
    assert not (await svc.answer(1, 1, answer, vis)).ok
    assert (await world.repos.support.get(1))["status"] == "open"        # 失敗は回答を確定させない


async def test_answer_at_limit_is_accepted(world, svc):
    await svc.ask(ASKER, Q)
    assert (await svc.answer(1, 1, "あ" * 1500, "private")).ok


async def test_private_delivery_failure_keeps_ticket_notifies_with_number_only_and_can_be_published(world, svc):
    await svc.ask(ASKER, Q)
    world.fake.users[ASKER] = FakeUser(ASKER, fail=forbidden())
    res = await svc.answer(1, 1, "回答です", "private")
    assert not res.ok and "/support_publish 1" in res.message
    row = await world.repos.support.get(1)
    assert row["status"] == "answered" and row["asker_id"] == str(ASKER)     # 届くまで質問者を保持
    n = await world.db.fetchone("SELECT body FROM notification_queue WHERE event_id='support-dm-failed:1'")
    assert n and "#1" in n["body"] and Q not in n["body"] and "回答です" not in n["body"] and str(ASKER) not in n["body"]
    undelivered = await world.repos.support.list_undelivered()
    assert [r["ticket_no"] for r in undelivered] == [1] and "asker_id" not in undelivered[0].keys()
    world.fake.users[ASKER].fail = None
    out = await svc.publish(1, 1)                                             # 全体公開に切り替える
    assert out.ok and (await world.repos.support.get(1))["asker_id"] is None
    assert [r["answer"] for r in await world.repos.support.list_faq()] == ["回答です"]


async def test_publish_only_for_undelivered_answered_tickets(world, svc):
    await svc.ask(ASKER, Q)
    assert not (await svc.publish(1, 1)).ok                  # 未回答
    await svc.answer(1, 1, "回答", "private")
    assert not (await svc.publish(1, 1)).ok                  # すでに届いた
    assert not (await svc.publish(1, 99)).ok                 # 存在しない


# ---------------------------------------------------------------- 全体公開（運営のシステムメッセージ）

async def test_public_answer_is_a_system_message_not_an_anonymous_post(world, svc):
    first = await world.post.create(42, "普通の投稿")
    assert first.ok
    before_ids = [r["post_id"] for r in await world.db.fetchall("SELECT post_id FROM posts")]
    await svc.ask(ASKER, Q)
    res = await svc.answer(1, 1, "マイページから削除できます", "public", "削除の方法は？")
    assert res.ok
    msgs = list(world.fake.post.messages.values())
    sysmsg = msgs[-1]
    emb = sysmsg.embeds[0]
    assert emb.author.name == "運営" and emb.color == discord.Color.gold()
    assert emb.description == "**Q. 削除の方法は？**\n\nA. マイページから削除できます"
    assert "No." not in emb.author.name
    # posts に行を作らない・番号を使わない・開示や一覧の対象にならない
    assert [r["post_id"] for r in await world.db.fetchall("SELECT post_id FROM posts")] == before_ids
    assert await world.repos.posts.get_by_message(sysmsg.id) is None
    nxt = await world.post.create(43, "次の投稿")
    assert nxt.post_id == first.post_id + 1                                  # 投稿番号は進まない
    assert [r["answer"] for r in await world.repos.support.list_faq()] == ["マイページから削除できます"]
    assert [r["question"] for r in await world.repos.support.list_faq()] == ["削除の方法は？"]


async def test_system_message_moves_the_buttons_and_is_never_a_reveal_target(world, svc):
    first = await world.post.create(42, "普通の投稿")
    first_msg = world.fake.post.messages[int((await world.repos.posts.get(first.post_id))["message_id"])]
    assert first_msg.view is not None
    await svc.ask(ASKER, Q)
    await svc.answer(1, 1, "回答", "public")
    sysmsg = list(world.fake.post.messages.values())[-1]
    assert first_msg.view is None and first_msg.embeds[0].footer.text is None      # 直前のメッセージからボタンが外れる
    assert sysmsg.view is not None                                                 # 運営のメッセージにボタンが付く（フェイクの view_factory が返す値）
    assert await world.repos.settings.get("last_active_message_id") == str(sysmsg.id)
    assert sysmsg.added == []                                                      # 🔍 のリアクションを付けない
    # 週次の抽選にも、リアクションによる開示にも、ならない
    rows = await world.repos.posts.weekly_candidates(10, 4_000_000_000)
    assert all(r["message_id"] != str(sysmsg.id) for r in rows)
    payload = types.SimpleNamespace(user_id=5, message_id=sysmsg.id, channel_id=100, emoji="🔍")
    assert await world.reveal.on_reaction_add(payload) is None


async def test_public_answer_defaults_to_original_question_and_notifies_asker(world, svc):
    await svc.ask(ASKER, Q)
    await svc.answer(1, 1, "回答です", "public", "  ")
    assert [r["question"] for r in await world.repos.support.list_faq()] == [Q]
    assert any("全体に公開" in d for d in dms(world, ASKER))
    assert (await world.repos.support.get(1))["asker_id"] is None


async def test_public_answer_failure_does_not_register_faq_and_can_retry(world, svc):
    await svc.ask(ASKER, Q)
    world.fake.post.fail_send = RuntimeError("cannot send")
    res = await svc.answer(1, 1, "回答です", "public")
    assert not res.ok and "/support_publish 1" in res.message
    assert await world.repos.support.list_faq() == []
    assert (await world.repos.support.get(1))["asker_id"] == str(ASKER)
    assert await world.db.fetchone("SELECT 1 FROM notification_queue WHERE event_id='support-public-failed:1'")
    world.fake.post.fail_send = None
    assert (await svc.publish(1, 1)).ok and len(await world.repos.support.list_faq()) == 1


async def test_public_answer_does_not_show_the_answering_admin(world, svc):
    await svc.ask(ASKER, Q)
    await svc.answer(1, 1, "回答", "public")
    sysmsg = list(world.fake.post.messages.values())[-1]
    shown = repr(sysmsg.embeds[0].to_dict())
    assert "<@1>" not in shown and str(ASKER) not in shown and "運営" in shown


# ---------------------------------------------------------------- 閉じる・一覧

async def test_close_drops_asker_and_cannot_repeat(world, svc):
    await svc.ask(ASKER, Q)
    assert (await svc.close(1, 1)).ok
    row = await world.repos.support.get(1)
    assert row["status"] == "closed" and row["asker_id"] is None
    assert not (await svc.close(1, 1)).ok
    assert not (await svc.answer(1, 1, "遅い回答", "private")).ok


async def test_closed_question_frees_the_user_to_ask_again(world, svc, clock):
    await svc.ask(ASKER, Q)
    await svc.close(1, 1)
    clock.now += 10_000
    assert (await svc.ask(ASKER, "もう一度")).status == "ok"


async def test_commands_list_without_asker_ids_and_manage_faq(world, svc):
    await svc.ask(ASKER, Q)
    await svc.ask(OTHER, "二つ目の質問")
    await svc.answer(1, 2, "回答", "private")
    world.fake.users[ASKER] = FakeUser(ASKER, fail=forbidden())
    await svc.ask(ASKER + 1, "三つ目")
    cog = SupportCog(types.SimpleNamespace(app=world))
    ia = FakeInteraction(1, 555)
    await cog.support_list.callback(cog, ia)
    out = "\n".join(ia.sent)
    assert "未回答" in out and "#1" in out and "三つ目" in out
    for uid in (ASKER, OTHER, ASKER + 1):
        assert str(uid) not in out
    fid = await world.repos.support.add_faq("Q1", "A1")
    ia = FakeInteraction(1, 555)
    await cog.faq_list.callback(cog, ia)
    assert f"#{fid}" in ia.sent[0] and "Q1" in ia.sent[0]
    ia = FakeInteraction(1, 555)
    await cog.faq_remove.callback(cog, ia, fid)
    assert "削除しました" in ia.sent[0] and await world.repos.support.list_faq() == []
    ia = FakeInteraction(OTHER, 555)                       # 管理者以外
    await cog.faq_remove.callback(cog, ia, 1)
    assert "権限" in ia.sent[0]


# ---------------------------------------------------------------- 匿名性

async def test_asker_id_is_never_in_logs_queue_audit_or_admin_dm(world, svc, caplog):
    with caplog.at_level(logging.DEBUG):
        await svc.ask(ASKER, Q)
        await svc.answer(1, 1, "回答", "public", "公開用の質問")
    assert str(ASKER) not in logs(caplog)
    assert str(ASKER) not in "\n".join(dms(world, 1))
    full = await dump(world)
    assert str(ASKER) not in full                           # 回答後は、DBのどこにも無い
    queue = await world.db.fetchall("SELECT title, body FROM notification_queue")
    assert all(str(ASKER) not in f"{r['title']}{r['body']}" for r in queue)
    audit = await world.db.fetchall("SELECT actor_id, target, detail FROM audit_logs WHERE action LIKE 'support.%'")
    assert audit and all(str(ASKER) not in f"{r['actor_id']}{r['target']}{r['detail']}" for r in audit)


async def test_question_text_is_not_logged(world, svc, caplog):
    with caplog.at_level(logging.DEBUG):
        await svc.ask(ASKER, "ひみつの質問内容XYZ")
        await svc.answer(1, 1, "ひみつの回答内容XYZ", "private")
    out = logs(caplog)
    assert "ひみつの質問内容XYZ" not in out and "ひみつの回答内容XYZ" not in out


# ---------------------------------------------------------------- ボタンとモーダル

def test_dynamic_button_templates_match_and_restore():
    ask_id = "support:ask:0123456789abcdef"
    assert SupportAskButton.__discord_ui_compiled_template__.fullmatch(ask_id)
    assert not SupportAskButton.__discord_ui_compiled_template__.fullmatch("support:ask:xyz")
    m = SupportAnswerButton.__discord_ui_compiled_template__.fullmatch("support:answer:42")
    assert m and not SupportAnswerButton.__discord_ui_compiled_template__.fullmatch("support:answer:4x")
    restored = asyncio.run(SupportAnswerButton.from_custom_id(None, None, m))
    assert restored.ticket_no == 42 and restored.item.custom_id == "support:answer:42"


class ModalInteraction(FakeInteraction):
    """send_modal を記録するインタラクション。"""

    def __init__(self, uid, guild_id=None):
        super().__init__(uid, guild_id)
        self.client = None
        self.modal = None

        async def send_modal(m):
            self.modal = m
            self.response._done = True
        self.response.send_modal = send_modal

        async def edit(*a, **k):
            return None


async def test_answer_button_rejects_non_admin_and_closed_tickets_and_opens_modal_for_admin(world, svc):
    world_client = types.SimpleNamespace(app=world)
    await svc.ask(ASKER, Q)
    btn = SupportAnswerButton(1)
    ia = ModalInteraction(OTHER)
    ia.client = world_client
    await btn.callback(ia)
    assert ia.modal is None and "管理者のみ" in ia.sent[0]
    ia = ModalInteraction(1)
    ia.client = world_client
    await btn.callback(ia)
    assert isinstance(ia.modal, SupportAnswerModal) and ia.modal.public_question.default == Q
    await svc.close(1, 1)
    ia = ModalInteraction(1)
    ia.client = world_client
    await btn.callback(ia)
    assert ia.modal is None and "すでに回答済み" in ia.sent[0]


async def test_answer_modal_fields_and_submit(world, svc):
    await svc.ask(ASKER, Q)
    modal = SupportAnswerModal(world, 1, Q)
    assert modal.answer.max_length == 1500 and modal.public_question.max_length == 1000
    assert [o.value for o in modal.visibility.options] == ["private", "public"]
    assert [o.default for o in modal.visibility.options] == [True, False]      # 既定は非公開
    modal.answer._value = "回答です"
    modal.visibility._values = ["public"]
    modal.public_question._value = "公開用"
    ia = FakeInteraction(1, None)
    await modal.on_submit(ia)
    assert "FAQ に登録" in ia.sent[0]
    assert [r["question"] for r in await world.repos.support.list_faq()] == ["公開用"]


async def test_ask_modal_submits_and_reports_back(world, svc):
    modal = SupportAskModal(world)
    assert modal.question.max_length == 1000
    modal.question._value = Q
    ia = FakeInteraction(ASKER, None)
    await modal.on_submit(ia)
    assert "受付番号 #1" in ia.sent[0]
    ia = FakeInteraction(ASKER, None)
    await modal.on_submit(ia)
    assert "回答待ちの質問があります" in ia.sent[0]


async def test_support_answer_command_opens_the_modal_only_for_open_tickets_and_admins(world, svc):
    world.fake.users[1] = FakeUser(1, fail=forbidden())            # 管理者に DM が届かない
    await svc.ask(ASKER, Q)
    cog = SupportCog(types.SimpleNamespace(app=world))
    ia = ModalInteraction(1, 555)
    await cog.support_answer.callback(cog, ia, 1)
    assert isinstance(ia.modal, SupportAnswerModal) and ia.modal.ticket_no == 1
    ia = ModalInteraction(OTHER, 555)                              # 管理者以外
    await cog.support_answer.callback(cog, ia, 1)
    assert ia.modal is None and "権限" in ia.sent[0]
    ia = ModalInteraction(1, 555)
    await cog.support_answer.callback(cog, ia, 99)                 # 存在しない
    assert ia.modal is None and "存在しない" in ia.sent[0]
    await svc.close(1, 1)
    ia = ModalInteraction(1, 555)
    await cog.support_answer.callback(cog, ia, 1)                  # 閉じた後
    assert ia.modal is None
