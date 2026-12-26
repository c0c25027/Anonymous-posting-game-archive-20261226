"""投稿番号などの数値入力の検証。"""
from __future__ import annotations

MAX_DIGITS = 9


def parse_number(text: str | None) -> int | None:
    """投稿番号として妥当な文字列を整数にする。

    ASCII の 10進数字のみ（全角数字・上付き数字などは不可）、最大9桁。str.isdigit() は
    '²' のような文字でも True になり int() が ValueError になるため使わない。

    Args:
        text: 入力文字列（前後の空白は無視）。

    Returns:
        整数。不正なら None。
    """
    value = (text or "").strip()
    if not value or len(value) > MAX_DIGITS or not value.isascii() or not value.isdecimal():
        return None
    return int(value)
