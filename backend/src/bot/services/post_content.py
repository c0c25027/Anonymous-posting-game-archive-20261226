"""投稿の本文の取得。

本文は DB・ログ・通知キューに保存しません。必要なときだけ Discord から取得し、
メモリ上で使い終えたら保持しません。週次の投稿一覧（DigestService）と、週次開示のメッセージ
（RevealService）が、このクラスを通して本文を取得します。
"""
from __future__ import annotations

import asyncio
import datetime
import enum
import logging
from dataclasses import dataclass
from typing import Any, AsyncIterator, Awaitable, Callable

import aiohttp
import discord

from ..config import Config
from ..database.repositories import PostRepository
from ..utils.logging_setup import log_event
from ..utils.timeutil import now_utc
from .common import get_channel_safe
from .notification_service import NotificationService

log = logging.getLogger(__name__)

MAX_ATTEMPTS = 3
RETRY_DELAYS = (1.0, 2.0)  # 1回目・2回目の失敗の後に待つ秒数


class ContentStatus(str, enum.Enum):
    """本文を取得した結果の区別。"""

    OK = "ok"                    # 取得できた
    DELETED = "deleted"          # DB で削除済み（Discord へは問い合わせない）
    NOT_FOUND = "not_found"      # Discord 上にメッセージが無い
    FORBIDDEN = "forbidden"      # Bot に権限が無い
    ERROR = "error"              # 通信エラー・レート制限（再試行の上限を超えた）・想定外の形


@dataclass(frozen=True)
class PostContent:
    """取得した投稿の内容。メモリ上だけで扱い、保存しない。

    Attributes:
        status: 取得の結果。OK 以外のときは text は None。
        text: 投稿の本文（Embed の説明）。
        reply_to: 返信先の投稿番号（返信でない・対応する投稿が無いときは None）。
        has_media: 添付ファイルがあるか。
        jump_url: 元の投稿へのリンク。
    """

    status: ContentStatus
    text: str | None = None
    reply_to: int | None = None
    has_media: bool = False
    jump_url: str | None = None

    @property
    def ok(self) -> bool:
        """本文を取得できたか。

        Returns:
            取得できていれば True。
        """
        return self.status is ContentStatus.OK


class PostContentFetcher:
    """投稿番号から、投稿の本文・返信先・メディアの有無を取得する。

    取得は 1 件ずつ順に行い（並列にしない）、1 件の失敗で全体を止めない。レート制限は
    discord.py の標準の再試行に任せ、通信エラーは最大 3 回まで再試行する。
    """

    def __init__(self, posts: PostRepository, notifier: NotificationService, client: Any, config: Config,
                 sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
                 clock: Callable[[], datetime.datetime] = now_utc) -> None:
        """初期化。

        Args:
            posts: 投稿リポジトリ（削除済みの判定、返信先の番号の解決に使う）。
            notifier: 管理者通知（権限不足を知らせる）。
            client: Discord クライアント。
            config: 設定（投稿チャンネルの ID）。
            sleep: 再試行の待ち時間を作る関数（テストで差し替える）。
            clock: 現在時刻（週ごとの通知の重複防止に使う）。
        """
        self.posts, self.notifier, self.client, self.config = posts, notifier, client, config
        self._sleep, self._clock = sleep, clock

    async def fetch(self, post_id: int) -> PostContent:
        """投稿番号から内容を取得する。例外は呼び出し元へ出さない。

        Args:
            post_id: 投稿番号（posts.post_id）。

        Returns:
            取得結果。削除済みのときは Discord へ問い合わせずに DELETED を返す。
        """
        try:
            row = await self.posts.get(post_id)
            if row is None or row["state"] != 1:
                return PostContent(ContentStatus.NOT_FOUND)
            if row["deleted"]:
                return PostContent(ContentStatus.DELETED)
            channel = await get_channel_safe(self.client, self.config.post_channel_id)
            if channel is None:
                return PostContent(ContentStatus.ERROR)
            message = await self._fetch_message(channel, int(row["message_id"]))
            return await self.from_message(message)
        except discord.NotFound:
            return PostContent(ContentStatus.NOT_FOUND)
        except discord.Forbidden:
            await self._notify_forbidden()
            return PostContent(ContentStatus.FORBIDDEN)
        except Exception as e:  # 通信エラー・想定外。型名だけを記録し、本文・IDは出さない
            log_event(log, logging.WARNING, "post content fetch failed", error=type(e).__name__)
            return PostContent(ContentStatus.ERROR)

    async def fetch_many(self, post_ids: list[int]) -> AsyncIterator[tuple[int, PostContent]]:
        """複数の投稿を、1 件ずつ順に取得する（並列にしない）。

        1 件の失敗で全体を止めない。終了時に、件数と成否だけをログに出す（本文・IDは出さない）。

        Args:
            post_ids: 投稿番号のリスト。

        Yields:
            （投稿番号, 取得結果）。
        """
        counts: dict[str, int] = {}
        for pid in post_ids:
            content = await self.fetch(pid)
            counts[content.status.value] = counts.get(content.status.value, 0) + 1
            yield pid, content
        log_event(log, logging.INFO, "post contents fetched", total=len(post_ids), **counts)

    async def from_message(self, message: Any) -> PostContent:
        """取得済みの Discord のメッセージから、内容を取り出す（追加の API 呼び出しをしない）。

        本文は Embed の説明にある（PostService が description に入れている）。返信先は、メッセージの
        参照（message.reference）から、投稿番号へ解決する。

        Args:
            message: 投稿のメッセージ（Embed つき）。

        Returns:
            OK のとき本文などを持つ内容。Embed が無い場合は ERROR。
        """
        embeds = getattr(message, "embeds", None)
        if not embeds:
            return PostContent(ContentStatus.ERROR)
        reply_to = None
        ref = getattr(message, "reference", None)
        ref_id = getattr(ref, "message_id", None) if ref is not None else None
        if ref_id:
            target = await self.posts.get_by_message(ref_id)
            reply_to = int(target["post_id"]) if target is not None else None
        return PostContent(ContentStatus.OK, text=embeds[0].description or "", reply_to=reply_to,
                           has_media=bool(getattr(message, "attachments", None)),
                           jump_url=getattr(message, "jump_url", None))

    async def _fetch_message(self, channel: Any, message_id: int) -> Any:
        """メッセージを取得する。通信エラーは最大 3 回まで再試行する。

        NotFound・Forbidden は再試行しない。レート制限（429）は discord.py が内部で待つが、
        それでも失敗した場合と、5xx・ネットワークの失敗は、短い待ちを置いて再試行する。

        Args:
            channel: 投稿チャンネル。
            message_id: 取得するメッセージの ID。

        Returns:
            取得したメッセージ。

        Raises:
            discord.NotFound / discord.Forbidden: そのまま送出する。
            Exception: 再試行の上限を超えたとき、最後の例外を送出する。
        """
        last: Exception | None = None
        for attempt in range(MAX_ATTEMPTS):
            try:
                return await channel.fetch_message(message_id)
            except (discord.NotFound, discord.Forbidden):
                raise
            except (discord.HTTPException, aiohttp.ClientError, asyncio.TimeoutError, OSError) as e:
                last = e
                retryable = not isinstance(e, discord.HTTPException) or e.status == 429 or e.status >= 500
                if not retryable or attempt == MAX_ATTEMPTS - 1:
                    break
                await self._sleep(RETRY_DELAYS[min(attempt, len(RETRY_DELAYS) - 1)])
        assert last is not None
        raise last

    async def _notify_forbidden(self) -> None:
        """権限不足を、管理者へ重要通知する。同じ週は、通知キューの重複防止キーで1回だけにする。"""
        year, week, _ = self._clock().isocalendar()
        await self.notifier.notify(
            "critical", "投稿の本文を取得できません（権限不足）",
            "Bot に、投稿チャンネルの「チャンネルを見る」「メッセージ履歴を読む」権限がありません。"
            "週次の一覧と週次開示の本文が、取得できません。権限を確認してください。",
            event_id=f"fetch-forbidden:{year}-W{week:02}")

    async def verify_permissions(self) -> list[str]:
        """投稿チャンネルでの Bot の権限を確認し、不足があれば管理者へ重要通知する。

        Returns:
            不足している権限名のリスト（不足がなければ空）。確認できない環境では空。
        """
        channel = await get_channel_safe(self.client, self.config.post_channel_id)
        guild = getattr(channel, "guild", None)
        if channel is None or guild is None or not hasattr(channel, "permissions_for"):
            return []
        perms = channel.permissions_for(guild.me)
        needed = {"view_channel": "チャンネルを見る", "read_message_history": "メッセージ履歴を読む"}
        missing = [label for attr, label in needed.items() if not getattr(perms, attr, False)]
        if missing:
            await self.notifier.notify(
                "critical", "Bot の権限が不足しています",
                f"投稿チャンネルで、次の権限が必要です: {'、'.join(missing)}。",
                event_id=f"perm-missing:{','.join(missing)}")
        return missing
