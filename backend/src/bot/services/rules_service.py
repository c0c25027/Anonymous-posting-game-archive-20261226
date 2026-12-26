"""管理者が書く、サーバー独自のルールです。

短文は、投稿ボタンのすぐ下に、別のメッセージ(通知なし)で出します。Discord では、埋め込み表示(Embed)のある
メッセージの、ボタンより下に文を置けないためです。全文は、同意画面と「サーバーのルール」ボタンで出します。
Bot が出す開示の条件とは見出しを分け、管理者が書いたものだと分かるようにします。
"""
from __future__ import annotations

import asyncio
import logging
from typing import Any, Awaitable, Callable

import discord

from ..config import Config
from ..database.repositories import AuditRepository, SettingsRepository
from ..utils.logging_setup import log_event
from .changes_service import SettingsChangeService
from .common import get_channel_safe

log = logging.getLogger(__name__)

SHORT_MAX = 200
FULL_MAX = 2000
PLACE_DELAY = 3.0      # 続けて投稿があったときに、置き直しを1回にまとめるための待ち時間(秒)です
TITLE = "📜 サーバーのルール（管理者が書いたものです）"
_KEYS = ("rules_short", "rules_full")


class RulesService:
    """追加ルールの保存と、投稿ボタンの下への表示を受け持ちます。"""

    def __init__(self, settings: SettingsRepository, audit: AuditRepository, changes: SettingsChangeService,
                 client: Any, config: Config,
                 sleep: Callable[[float], Awaitable[None]] = asyncio.sleep) -> None:
        """依存を受け取ります。

        Args:
            settings: ルールの保存先です。
            audit: 監査ログです。
            changes: 設定の変更の記録です(投稿者に変更を見せるためです)。
            client: Discord クライアントです。
            config: 設定です。
            sleep: 待ち時間を作る関数です(テストで差し替えます)。
        """
        self.settings, self.audit, self.changes = settings, audit, changes
        self.client, self.config, self._sleep = client, config, sleep
        self.short, self.full = "", ""
        self._lock = asyncio.Lock()
        self._task: asyncio.Task | None = None

    @property
    def exists(self) -> bool:
        """ルールが書かれているかを返します(ボタンを出すかどうかの判定に使います)。"""
        return bool(self.short or self.full)

    async def load(self) -> None:
        """保存されているルールを読み込みます。起動時に1回呼びます。"""
        self.short, self.full = [(await self.settings.get(k)) or "" for k in _KEYS]

    async def embed(self) -> discord.Embed | None:
        """全文を表示する画面を作ります。ルールがなければ None です。"""
        if not self.exists:
            return None
        return discord.Embed(title=TITLE, description=self.full or self.short, color=discord.Color.teal())

    def short_message(self) -> str:
        """投稿ボタンの下に出す文を作ります。"""
        body = self.short or "「サーバーのルール」ボタンから読めます。"
        return f"-# {TITLE}\n{body}"

    async def save(self, actor_id: int, short: str, full: str) -> bool:
        """ルールを保存し、変更を記録して、表示を置き直します。

        Args:
            actor_id: 変更した管理者です。
            short: ボタンの下に出す短文です(200字まで)。
            full: 全文です(2000字まで)。両方が空なら、ルールを消します。

        Returns:
            変わったら True です。
        """
        short, full = short.strip()[:SHORT_MAX], full.strip()[:FULL_MAX]
        if (short, full) == (self.short, self.full):
            return False
        before, after = self._label(self.short, self.full), self._label(short, full)
        if before == after:  # 短文が同じで全文だけが変わったときも、変更として見せます
            after += "（全文が変わりました）"
        for key, value in zip(_KEYS, (short, full), strict=True):
            await self.settings.set(key, value, actor_id)
        self.short, self.full = short, full
        await self.audit.log(actor_id, "set_rules", None, "ok", f"short={len(short)} full={len(full)}")
        await self.changes.record("rules", "サーバーのルール", before, after, actor_id)
        await self.place(force=True)
        return True

    @staticmethod
    def _label(short: str, full: str) -> str:
        """変更点の表示に使う、ルールの短い見出しを返します。"""
        text = short or full
        return " ".join(text.split())[:120] if text else "（なし）"

    def schedule(self) -> None:
        """投稿の後に、ルールを最下部へ置き直す処理を予約します。続けて投稿があれば、最後の1回だけ行います。"""
        if not self.exists:
            return
        if self._task is not None:
            self._task.cancel()
        self._task = asyncio.get_running_loop().create_task(self._place_later())

    async def drain(self) -> None:
        """予約した処理が終わるまで待ちます(テスト用です)。"""
        if self._task is not None:
            await asyncio.gather(self._task, return_exceptions=True)

    async def _place_later(self) -> None:
        """少し待ってから置き直します。失敗しても、投稿には影響しません。"""
        await self._sleep(PLACE_DELAY)
        await asyncio.shield(self.place())

    async def place(self, force: bool = False) -> None:
        """ルールの短文を、投稿ボタンの下に置き直します。

        先に古いものを消し、新しいものを通知なしで送ります。ルールがなければ、古いものを消すだけです。

        Args:
            force: True なら、すでに最下部にあっても置き直します(内容が変わったとき)。
        """
        async with self._lock:
            try:
                old = await self.settings.get_int("rules_message_id", 0)
                newest_post = await self.settings.get_int("last_active_message_id", 0)
                if self.exists and old > newest_post and not force:
                    return  # すでに最下部にあります(メッセージの ID は、新しいほど大きくなります)
                channel = await get_channel_safe(self.client, self.config.post_channel_id)
                if channel is None:
                    return
                if old:
                    try:
                        await (await channel.fetch_message(old)).delete()
                    except discord.NotFound:
                        pass
                    await self.settings.set("rules_message_id", "0")
                if self.exists and newest_post:
                    sent = await channel.send(content=self.short_message(), silent=True,
                                              allowed_mentions=discord.AllowedMentions.none())
                    await self.settings.set("rules_message_id", str(sent.id))
            except Exception as e:
                log_event(log, logging.WARNING, "rules message could not be placed", error=type(e).__name__)
