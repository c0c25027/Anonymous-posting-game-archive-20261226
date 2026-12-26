"""サービス共通の小物（結果型・Discord チャンネル取得）。"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Any

import discord


CHUNK_CHARS = 1900  # DM 1 通あたりの上限（Discord の 2000 字に余裕を持たせる）


@dataclass(frozen=True)
class Outcome:
    """操作結果。message は利用者へ表示してよい定型文（内部例外の詳細は含めない）。"""

    ok: bool
    message: str
    data: Any = None


async def get_channel_safe(client: Any, channel_id: int) -> Any | None:
    """キャッシュ→API の順でチャンネルを取得する。取得できなければ None。

    Args:
        client: get_channel / fetch_channel を持つ Discord クライアント。
        channel_id: チャンネルID。

    Returns:
        チャンネル、または None（NotFound・Forbidden・HTTPエラー時）。
    """
    ch = client.get_channel(channel_id)
    if ch is not None:
        return ch
    try:
        return await client.fetch_channel(channel_id)
    except (discord.NotFound, discord.Forbidden, discord.HTTPException):
        return None


def split_text(text: str, limit: int = CHUNK_CHARS, keep_headings: bool = False) -> list[str]:
    """文章を、limit 字以内の塊に分ける。空行（投稿の区切り）を優先し、長い 1 件は文字数で切る。

    Args:
        text: 分ける文章。投稿と投稿の間は空行 1 つで区切る。
        limit: 1 つの塊の最大文字数。
        keep_headings: True なら、見出し（`#` で始まる行）だけを塊の終わりに残さず、続く本文と同じ塊に入れる。

    Returns:
        塊のリスト。先頭から順に並べると元の文章になる（区切りの空行は塊の間で落とす）。
    """
    chunks: list[str] = []
    current = ""
    for block in text.split("\n\n"):
        while len(block) > limit:  # 1 件が長いときは、文字数で切る
            if current:
                chunks.append(current)
                current = ""
            chunks.append(block[:limit])
            block = block[limit:]
        if not block:
            continue
        if current and len(current) + 2 + len(block) > limit:
            body, carried = current.split("\n\n"), [block]
            while keep_headings and len(body) > 1 and body[-1].startswith("#") and \
                    len("\n\n".join([body[-1], *carried])) <= limit:
                carried.insert(0, body.pop())
            chunks.append("\n\n".join(body))
            current = "\n\n".join(carried)
        else:
            current = f"{current}\n\n{block}" if current else block
    if current:
        chunks.append(current)
    return chunks
