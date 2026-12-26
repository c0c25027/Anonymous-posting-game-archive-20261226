"""開示を求める絵文字(TARGET_EMOJI)の扱いです。

ふつうの絵文字と、サーバーに登録したカスタム絵文字のどちらも使えます。カスタム絵文字は、Discord の書き方
(`<:名前:ID>`、動くものは `<a:名前:ID>`)で指定します。
"""
from __future__ import annotations

import re

_CUSTOM = re.compile(r"<a?:([A-Za-z0-9_]+):([0-9]+)>")
_VARIATION = "\ufe0f"  # 絵文字を絵の形で出すための目印です。付いていてもいなくても、同じ絵文字として扱います


def emoji_problem(text: str) -> str | None:
    """設定された絵文字の書き方を確かめます。

    Args:
        text: TARGET_EMOJI の値です。

    Returns:
        直し方の説明です。問題がなければ None です。ふつうの絵文字が Discord にあるかどうかまでは確かめません。
    """
    if _CUSTOM.fullmatch(text) or not text.isascii():
        return None
    return "TARGET_EMOJI は、絵文字そのものか、カスタム絵文字の <:名前:ID> の形で書いてください"


def emoji_key(text: str) -> str:
    """2つの絵文字が同じかを比べるための値を返します。

    カスタム絵文字は ID だけで比べます(サーバーで名前を変えても、同じ絵文字として数えるためです)。

    Args:
        text: 絵文字の文字列です(`str(payload.emoji)` か、設定の値)。
    """
    match = _CUSTOM.fullmatch(text)
    return match.group(2) if match else text.replace(_VARIATION, "")


def reaction_form(text: str) -> str:
    """リアクションを付けるときに Discord へ渡す形(カスタム絵文字は `名前:ID`)にします。

    Args:
        text: 設定の値です。
    """
    match = _CUSTOM.fullmatch(text)
    return f"{match.group(1)}:{match.group(2)}" if match else text
