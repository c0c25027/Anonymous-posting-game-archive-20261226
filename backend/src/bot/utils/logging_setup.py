"""構造化（JSON 1行）ログの設定。秘密情報をログに出さないための最小限のマスクを行う。"""
from __future__ import annotations

import json
import logging
import sys
import time

_SENSITIVE_KEYS = {"token", "password", "secret", "authorization"}


class JsonFormatter(logging.Formatter):
    """ログレコードを 1 行の JSON に整形するフォーマッタ。"""

    def format(self, record: logging.LogRecord) -> str:
        """レコードを JSON 文字列にする。例外情報は型名とメッセージのみ（スタックは含めない）。

        Args:
            record: ログレコード。

        Returns:
            JSON 1行の文字列。
        """
        payload = {
            "ts": time.strftime("%Y-%m-%dT%H:%M:%S%z", time.localtime(record.created)),
            "level": record.levelname,
            "logger": record.name,
            "msg": record.getMessage(),
        }
        for key, value in getattr(record, "fields", {}).items():
            payload[key] = "***" if key.lower() in _SENSITIVE_KEYS else value
        if record.exc_info and record.exc_info[0] is not None:
            payload["exc_type"] = record.exc_info[0].__name__
            payload["exc"] = str(record.exc_info[1])[:300]
        return json.dumps(payload, ensure_ascii=False, default=str)


def setup_logging(level: str = "INFO") -> None:
    """ルートロガーを JSON 形式で標準出力へ出す設定にする。

    Args:
        level: ログレベル名（不正なら INFO）。
    """
    handler = logging.StreamHandler(sys.stdout)
    handler.setFormatter(JsonFormatter())
    root = logging.getLogger()
    root.handlers[:] = [handler]
    root.setLevel(getattr(logging, level.upper(), logging.INFO))
    quiet_noisy_loggers()


def quiet_noisy_loggers() -> None:
    """ライブラリのログを、LOG_LEVEL に関係なく WARNING 以上に固定する。

    aiosqlite は DEBUG レベルで、実行した SQL とバインド値（投稿者ID・メッセージID・設定値）を
    そのままログへ出す。LOG_LEVEL=DEBUG にしても匿名性に関わる値が出力されないよう、
    root のレベルとは独立に固定する。discord.py も、内部の詳細を抑える。
    """
    logging.getLogger("discord").setLevel(logging.WARNING)
    logging.getLogger("aiosqlite").setLevel(logging.WARNING)


def log_event(logger: logging.Logger, level: int, msg: str, **fields) -> None:
    """構造化フィールド付きでログを出す。

    Args:
        logger: 出力先ロガー。
        level: logging のレベル値。
        msg: 短いイベント名。
        **fields: 付加するキー・値（token 等はマスクされる）。
    """
    logger.log(level, msg, extra={"fields": fields})
