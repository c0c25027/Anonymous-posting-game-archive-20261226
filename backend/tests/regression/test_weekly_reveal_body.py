"""週次開示のメッセージに本文を載せる（機能1-b）。週次だけが変わり、開示の成否は本文の取得に依存しない。"""
import json
import logging

import pytest

from bot.services import reveal_service
from bot.utils.logging_setup import JsonFormatter, quiet_noisy_loggers
from tests.regression.test_weekly_v2 import SUNDAY_2100, at, enable, make_posts


@pytest.fixture(autouse=True)
def production_logger_levels():
    """本番と同じ、ライブラリのログレベルの固定を適用する。"""
    quiet_noisy_loggers()


async def post_and_message(world, text, author=42):
    res = await world.post.create(author, text, anon_name="猫")
    assert res.ok
    row = await world.repos.posts.get(res.post_id)
    return res.post_id, world.fake.post.messages[int(row["message_id"])]


async def test_weekly_embed_has_body_and_unchanged_fields(world):
    pid, _ = await post_and_message(world, "週次の本文です")
    assert (await world.reveal.reveal(pid, "weekly")).status == "revealed"
    emb = world.fake.reveal.sent[0]["embed"]
    assert emb.description == "週次の本文です"
    assert [f.name for f in emb.fields] == ["投稿 No", "投稿者", "元の投稿"]
    assert emb.title == "📅 週次強制開示"


async def test_reaction_reveal_never_carries_the_body(world):
    pid, _ = await post_and_message(world, "載せない本文")
    assert (await world.reveal.reveal(pid, "reaction")).status == "revealed"
    emb = world.fake.reveal.sent[0]["embed"]
    assert emb.description is None and "載せない本文" not in repr(emb.to_dict())


async def test_body_longer_than_limit_is_truncated_with_note_within_embed_limits(world):
    pid, msg = await post_and_message(world, "短い")
    msg.embeds[0].description = "あ" * 4000                 # 管理者の長文投稿を想定
    assert (await world.reveal.reveal(pid, "weekly")).status == "revealed"
    emb = world.fake.reveal.sent[0]["embed"]
    assert emb.description.endswith(reveal_service.TRUNCATED_NOTE)
    assert len(emb.description) <= 4096 and len(emb) <= 6000
    assert emb.description.count("あ") == reveal_service.BODY_LIMIT


@pytest.mark.parametrize("size,truncated", [(reveal_service.BODY_LIMIT, False), (reveal_service.BODY_LIMIT + 1, True)])
async def test_truncation_boundary(world, size, truncated):
    pid, msg = await post_and_message(world, "短い")
    msg.embeds[0].description = "ぬ" * size
    await world.reveal.reveal(pid, "weekly")
    desc = world.fake.reveal.sent[0]["embed"].description
    assert desc.endswith(reveal_service.TRUNCATED_NOTE) is truncated
    assert desc.count("ぬ") == min(size, reveal_service.BODY_LIMIT)


async def test_message_without_embed_falls_back_to_link_only(world):
    pid, msg = await post_and_message(world, "本文")
    msg.embeds = []
    assert (await world.reveal.reveal(pid, "weekly")).status == "revealed"
    emb = world.fake.reveal.sent[0]["embed"]
    assert emb.description is None and len(emb.fields) == 3


async def test_empty_body_leaves_description_unset(world):
    pid, msg = await post_and_message(world, "本文")
    msg.embeds[0].description = ""
    await world.reveal.reveal(pid, "weekly")
    assert world.fake.reveal.sent[0]["embed"].description is None


async def test_body_extraction_error_does_not_stop_the_reveal(world, caplog):
    pid, _ = await post_and_message(world, "秘密の本文")

    async def boom(message):
        raise RuntimeError("secret body leaked?")
    world.content.from_message = boom
    with caplog.at_level(logging.DEBUG):
        assert (await world.reveal.reveal(pid, "weekly")).status == "revealed"
    emb = world.fake.reveal.sent[0]["embed"]
    assert emb.description is None
    out = "\n".join(JsonFormatter().format(r) for r in caplog.records)
    assert "secret body" not in out and "秘密の本文" not in out and "reveal body unavailable" in out


async def test_deleted_after_claim_is_not_revealed(world):
    """権利を取った直後に削除されていたら、名前も本文も出さずにやめる。"""
    pid, _ = await post_and_message(world, "消える本文")
    real_get = world.repos.posts.get

    async def get_deleted(post_id):
        return {**dict(await real_get(post_id)), "deleted": 1}
    world.reveal.posts = type("P", (), {"claim_reveal": world.repos.posts.claim_reveal,
                                        "get": staticmethod(get_deleted),
                                        "finish_reveal": world.repos.posts.finish_reveal})()
    assert (await world.reveal.reveal(pid, "weekly")).status == "not_claimable"
    assert world.fake.reveal.sent == [] and (await real_get(pid))["revealed"] == 0


async def test_no_content_fetcher_means_no_body_for_any_method(world):
    world.reveal.content = None
    pid, _ = await post_and_message(world, "本文")
    await world.reveal.reveal(pid, "weekly")
    assert world.fake.reveal.sent[0]["embed"].description is None


async def test_body_is_not_stored_in_db_or_logged(world, caplog):
    pid, _ = await post_and_message(world, "保存されない本文XYZ")
    with caplog.at_level(logging.DEBUG):
        await world.reveal.reveal(pid, "weekly")
    lines = []
    for t in await world.db.fetchall("SELECT name FROM sqlite_master WHERE type='table'"):
        for row in await world.db.fetchall(f"SELECT * FROM {t['name']}"):  # noqa: S608 - 内部の表名
            lines.append("|".join(str(v) for v in tuple(row)))
    assert "保存されない本文XYZ" not in "\n".join(lines)
    assert "保存されない本文XYZ" not in "\n".join(JsonFormatter().format(r) for r in caplog.records)


async def test_weekly_lottery_result_is_unchanged_by_the_body(world):
    """抽選・件数・開示済みの状態は、本文の追加で変わらない（週次の経路で確認）。"""
    await make_posts(world, 6)
    await enable(world, count=3)
    at(world, SUNDAY_2100)
    assert await world.weekly.tick() == "ran"
    await world.digest.drain()
    sent = world.fake.reveal.sent
    assert len(sent) == 3 and all(s["embed"].description and s["embed"].description.startswith("text ") for s in sent)
    job = await world.repos.jobs.get("weekly_reveal", "2026-11-15T21:00")
    assert job["status"] == "done" and len(json.loads(job["selected_json"])) == 3
    assert len(await world.db.fetchall("SELECT 1 FROM posts WHERE revealed=1")) == 3
