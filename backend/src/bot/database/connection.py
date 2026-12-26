"""SQLite 接続管理。単一接続・WAL・外部キー・書き込み直列化を提供する。"""
from __future__ import annotations

import asyncio
import contextlib
import sqlite3
from dataclasses import dataclass
from pathlib import Path
from typing import Any, AsyncIterator, Iterable

import aiosqlite


@dataclass(frozen=True)
class ExecResult:
    """書き込み結果。rowcount は影響行数、lastrowid は直近の自動採番値。"""

    rowcount: int
    lastrowid: int | None


class Tx:
    """トランザクション内で使う実行ハンドル。ロックは Database.transaction() が保持している。"""

    def __init__(self, conn: aiosqlite.Connection):
        self._conn = conn

    async def execute(self, sql: str, params: Iterable[Any] = ()) -> ExecResult:
        """SQL を実行する（プレースホルダ必須。文字列連結で値を埋め込まない）。

        Args:
            sql: 実行する SQL。
            params: バインド値。

        Returns:
            影響行数と lastrowid。
        """
        cur = await self._conn.execute(sql, tuple(params))
        try:
            return ExecResult(cur.rowcount, cur.lastrowid)
        finally:
            await cur.close()

    async def fetchone(self, sql: str, params: Iterable[Any] = ()) -> sqlite3.Row | None:
        """1行を取得する。無ければ None。"""
        async with self._conn.execute(sql, tuple(params)) as cur:
            return await cur.fetchone()

    async def fetchall(self, sql: str, params: Iterable[Any] = ()) -> list[sqlite3.Row]:
        """全行を取得する。"""
        async with self._conn.execute(sql, tuple(params)) as cur:
            return list(await cur.fetchall())


class Database:
    """単一の aiosqlite 接続を保持し、全アクセスを asyncio.Lock で直列化する。

    autocommit（isolation_level=None）で動かし、まとまりのある更新は transaction() で
    BEGIN IMMEDIATE ～ COMMIT/ROLLBACK を明示する。トランザクション内で Database の
    メソッドを呼ぶとデッドロックするため、必ず渡された Tx を使うこと。
    """

    def __init__(self, path: str | Path):
        """初期化。

        Args:
            path: SQLite ファイルのパス。
        """
        self.path = str(path)
        self._conn: aiosqlite.Connection | None = None
        self._lock = asyncio.Lock()

    async def open(self) -> None:
        """接続を開き PRAGMA（WAL・外部キー・busy_timeout）を設定する。"""
        Path(self.path).parent.mkdir(parents=True, exist_ok=True)
        self._conn = await aiosqlite.connect(self.path, isolation_level=None)
        self._conn.row_factory = sqlite3.Row
        await self._conn.execute("PRAGMA journal_mode=WAL")
        await self._conn.execute("PRAGMA foreign_keys=ON")
        await self._conn.execute("PRAGMA busy_timeout=5000")
        await self._conn.execute("PRAGMA synchronous=NORMAL")
        # 消した投稿者 ID などが、DB ファイルの空き領域に残らないようにします(上書きしてから解放します)
        await self._conn.execute("PRAGMA secure_delete=ON")

    async def close(self) -> None:
        """接続を閉じる。"""
        if self._conn is not None:
            await self._conn.close()
            self._conn = None

    def _c(self) -> aiosqlite.Connection:
        if self._conn is None:
            raise RuntimeError("Database is not open")
        return self._conn

    @contextlib.asynccontextmanager
    async def transaction(self) -> AsyncIterator[Tx]:
        """BEGIN IMMEDIATE のトランザクションを開く。例外時は ROLLBACK して再送出する。"""
        async with self._lock:
            conn = self._c()
            await conn.execute("BEGIN IMMEDIATE")
            try:
                yield Tx(conn)
            except BaseException:
                await conn.execute("ROLLBACK")
                raise
            else:
                await conn.execute("COMMIT")

    async def execute(self, sql: str, params: Iterable[Any] = ()) -> ExecResult:
        """単一文の書き込みを実行する（autocommit）。"""
        async with self._lock:
            return await Tx(self._c()).execute(sql, params)

    async def fetchone(self, sql: str, params: Iterable[Any] = ()) -> sqlite3.Row | None:
        """1行を取得する。"""
        async with self._lock:
            return await Tx(self._c()).fetchone(sql, params)

    async def fetchall(self, sql: str, params: Iterable[Any] = ()) -> list[sqlite3.Row]:
        """全行を取得する。"""
        async with self._lock:
            return await Tx(self._c()).fetchall(sql, params)

    async def integrity_ok(self) -> bool:
        """PRAGMA integrity_check が ok か（DB整合性チェック）。"""
        row = await self.fetchone("PRAGMA integrity_check")
        return bool(row) and row[0] == "ok"
