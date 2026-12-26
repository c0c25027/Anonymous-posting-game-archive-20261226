"""連投の制限。"""
import asyncio
from dataclasses import replace

from bot.services.gate import PostGate


async def test_rate_limit_applies_per_person_and_recovers(world):
    now = [0.0]
    config = replace(world.config, post_rate_count=2, post_rate_seconds=60)
    world.post.gate = PostGate(world.restrictions, world.consent, config, monotonic=lambda: now[0])
    await world.consent.agree(10, 0)
    await world.consent.agree(11, 0)
    assert [(await world.post.create(10, "x")).error for _ in range(3)] == [None, None, "rate"]
    assert (await world.post.create(11, "x")).ok
    now[0] = 61
    assert (await world.post.create(10, "x")).ok
    assert 11 not in world.post.gate._recent                                 # 古い記録は、メモリからも消える


async def test_failed_posts_are_not_counted(world):
    world.post.gate = PostGate(world.restrictions, world.consent, replace(world.config, post_rate_count=1))
    await world.consent.agree(10, 0)
    world.fake.post.fail_send = RuntimeError("x")
    assert (await world.post.create(10, "x")).error == "send"
    world.fake.post.fail_send = None
    assert (await world.post.create(10, "x")).ok


async def test_posts_sent_at_the_same_time_are_also_limited(world):
    world.post.gate = PostGate(world.restrictions, world.consent, replace(world.config, post_rate_count=3))
    await world.consent.agree(10, 0)
    results = await asyncio.gather(*(world.post.create(10, f"同時{i}") for i in range(10)))
    assert sum(r.ok for r in results) == 3 and {r.error for r in results if not r.ok} == {"rate"}
