"""ログ設定。LOG_LEVEL=DEBUG でも、匿名性に関わる値がライブラリのログに出ないこと。"""
import asyncio
import io
import logging

import aiosqlite

from bot.utils.logging_setup import quiet_noisy_loggers, setup_logging


async def run_query(tmp_path, secret):
    async with aiosqlite.connect(tmp_path / "x.db") as db:
        await db.execute("CREATE TABLE t(a)")
        await db.execute("INSERT INTO t VALUES (?)", (secret,))


def test_aiosqlite_debug_log_would_leak_bound_values_without_the_fix(tmp_path):
    """前提の確認: aiosqlite は DEBUG で、バインド値（投稿者IDなど）をログに出す。"""
    root = logging.getLogger()
    buf = io.StringIO()
    handler = logging.StreamHandler(buf)
    saved = (root.level, logging.getLogger("aiosqlite").level)
    root.addHandler(handler)
    root.setLevel(logging.DEBUG)
    logging.getLogger("aiosqlite").setLevel(logging.NOTSET)
    try:
        asyncio.run(run_query(tmp_path, "AUTHOR-4242424242"))
    finally:
        root.removeHandler(handler)
        root.setLevel(saved[0])
        logging.getLogger("aiosqlite").setLevel(saved[1])
    assert "AUTHOR-4242424242" in buf.getvalue()


def test_setup_logging_keeps_aiosqlite_quiet_even_at_debug(tmp_path):
    root = logging.getLogger()
    saved_handlers, saved_level = root.handlers[:], root.level
    try:
        setup_logging("DEBUG")
        assert logging.getLogger("aiosqlite").getEffectiveLevel() >= logging.WARNING
        assert logging.getLogger("discord").getEffectiveLevel() >= logging.WARNING
        buf = io.StringIO()
        root.addHandler(logging.StreamHandler(buf))
        asyncio.run(run_query(tmp_path, "AUTHOR-4242424242"))
        assert "AUTHOR-4242424242" not in buf.getvalue()
    finally:
        root.handlers[:] = saved_handlers
        root.setLevel(saved_level)


def test_quiet_noisy_loggers_is_idempotent():
    quiet_noisy_loggers()
    quiet_noisy_loggers()
    assert logging.getLogger("aiosqlite").level == logging.WARNING
