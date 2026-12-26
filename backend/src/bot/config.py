"""環境変数から読み込む設定。起動時に検証し、不正なら理由をまとめて報告する。"""
from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path
from typing import Mapping

from .emoji import emoji_problem

DEFAULT_EMOJI = "🔍"
# リアクション開示の閾値の下限です(Bot 自身の1個を含みます)。少人数で投稿者を暴けないようにします。
MIN_REACTION_THRESHOLD = 4
MIB = 1024 * 1024


class ConfigError(Exception):
    """設定が不正なときに送出される例外（メッセージに秘密情報は含めない）。"""


def _int(env: Mapping[str, str], key: str, default: int | None, problems: list[str],
         minimum: int | None = None) -> int | None:
    """環境変数を整数として取得する。空文字は未設定として扱う。

    Args:
        env: 環境変数のマッピング。
        key: 変数名。
        default: 未設定時の値。
        problems: 不正値の理由を追加するリスト。
        minimum: 許容する最小値。

    Returns:
        整数値、または default。
    """
    raw = (env.get(key) or "").strip()
    if not raw:
        return default
    try:
        value = int(raw)
    except ValueError:
        problems.append(f"{key} は整数で指定してください")
        return default
    if minimum is not None and value < minimum:
        problems.append(f"{key} は {minimum} 以上で指定してください")
        return default
    return value


def _url(env: Mapping[str, str], key: str, problems: list[str]) -> str:
    """環境変数を、公開ページの URL として取得します。

    Args:
        env: 環境変数のマッピングです。
        key: 変数名です。
        problems: 不正値の理由を追加するリストです。

    Returns:
        URL です。未設定なら空文字です。
    """
    raw = (env.get(key) or "").strip()
    if raw and (not raw.startswith("https://") or len(raw) > 512 or any(c.isspace() for c in raw)):
        problems.append(f"{key} は https:// で始まる URL で指定してください")
        return ""
    return raw


@dataclass(frozen=True)
class Config:
    """Bot 全体の設定値。

    Attributes:
        token: Discord Bot Token（ログ・通知に出さない）。
        post_channel_id: 匿名投稿チャンネル。
        reveal_channel_id: 開示チャンネル。
        target_emoji: 開示請求のリアクション絵文字（空なら既定 🔍。カスタム絵文字は `<:名前:ID>`）。
        owner_user_id: 初期Ownerの Discord ユーザーID（任意）。
        guild_id: 許可する Guild（未設定なら投稿チャンネルの Guild を起動時に解決）。
        db_path / backup_dir / media_tmp_dir / health_file: 永続データの置き場所。
        retention_days: 投稿者 ID などを保存する日数。過ぎたら消す。
        backup_max_days: バックアップを残す日数。世代数とは別に、過ぎたものを消す。
        media_max_bytes / media_max_total_bytes: 添付1個・1投稿の合計の上限（バイト）。
        post_rate_count / post_rate_seconds: 連投の制限（この秒数に、この件数まで。0件なら制限しない）。
        manual_url / terms_url / privacy_url: 公開ページの URL（未設定なら Discord の中だけで案内する）。
    """

    token: str
    post_channel_id: int
    reveal_channel_id: int
    target_emoji: str = DEFAULT_EMOJI
    owner_user_id: int | None = None
    guild_id: int | None = None
    data_dir: Path = Path("data")
    db_path: Path = Path("data/post_data.db")
    backup_dir: Path = Path("data/backups")
    media_tmp_dir: Path = Path("data/media_tmp")
    health_file: Path = Path("data/health")
    names_file: Path = Path("names.csv")
    manual_file: Path = Path("user-manual.md")
    terms_file: Path = Path("terms.md")
    backup_keep: int = 14
    backup_hour_jst: int = 3
    backup_max_days: int = 14
    post_number_start: int = 1
    default_reaction_threshold: int = 9
    media_max_bytes: int = 20 * MIB
    media_max_total_bytes: int = 40 * MIB
    media_max_files: int = 4
    retention_days: int = 90
    post_rate_count: int = 5
    post_rate_seconds: int = 60
    manual_url: str = ""
    terms_url: str = ""
    privacy_url: str = ""
    log_level: str = "INFO"

    @classmethod
    def from_env(cls, env: Mapping[str, str] | None = None, *, require_token: bool = True) -> "Config":
        """環境変数から設定を作る。

        Args:
            env: 環境変数（省略時は os.environ）。
            require_token: True なら DISCORD_BOT_TOKEN を必須とする。

        Returns:
            検証済みの Config。

        Raises:
            ConfigError: 必須値の欠落や不正値がある場合（複数の理由をまとめて報告）。
        """
        env = os.environ if env is None else env
        problems: list[str] = []
        token = (env.get("DISCORD_BOT_TOKEN") or "").strip()
        if require_token and not token:
            problems.append("DISCORD_BOT_TOKEN が未設定です")
        post_ch = _int(env, "POST_CHANNEL_ID", None, problems, 1)
        reveal_ch = _int(env, "REVEAL_CHANNEL_ID", None, problems, 1)
        if post_ch is None and not any("POST_CHANNEL_ID" in p for p in problems):
            problems.append("POST_CHANNEL_ID が未設定です")
        if reveal_ch is None and not any("REVEAL_CHANNEL_ID" in p for p in problems):
            problems.append("REVEAL_CHANNEL_ID が未設定です")
        owner = _int(env, "OWNER_USER_ID", None, problems, 1)
        guild = _int(env, "GUILD_ID", None, problems, 1)
        data_dir = Path((env.get("DATA_DIR") or "data").strip() or "data")
        db_path = Path((env.get("DB_PATH") or "").strip() or str(data_dir / "post_data.db"))
        backup_keep = _int(env, "BACKUP_KEEP", 14, problems, 1)
        backup_hour = _int(env, "BACKUP_HOUR_JST", 3, problems, 0)
        if backup_hour is not None and backup_hour > 23:
            problems.append("BACKUP_HOUR_JST は 0〜23 で指定してください")
        backup_days = _int(env, "BACKUP_MAX_DAYS", 14, problems, 1)
        retention = _int(env, "RETENTION_DAYS", 90, problems, 7)
        rate_count = _int(env, "POST_RATE_COUNT", 5, problems, 0)
        rate_seconds = _int(env, "POST_RATE_SECONDS", 60, problems, 1)
        manual_url, terms_url, privacy_url = (_url(env, k, problems)
                                              for k in ("MANUAL_URL", "TERMS_URL", "PRIVACY_URL"))
        emoji = (env.get("TARGET_EMOJI") or "").strip() or DEFAULT_EMOJI
        if emoji_problem(emoji):
            problems.append(str(emoji_problem(emoji)))
        start = _int(env, "POST_NUMBER_START", 1, problems, 1)
        threshold = _int(env, "DEFAULT_REACTION_THRESHOLD", 9, problems, MIN_REACTION_THRESHOLD)
        max_bytes = _int(env, "MEDIA_MAX_BYTES", 20 * MIB, problems, 1)
        max_total = _int(env, "MEDIA_MAX_TOTAL_BYTES", 40 * MIB, problems, 1)
        max_files = _int(env, "MEDIA_MAX_FILES", 4, problems, 1)
        if problems:
            raise ConfigError("設定エラー: " + " / ".join(problems))
        return cls(
            token=token,
            post_channel_id=post_ch or 0,
            reveal_channel_id=reveal_ch or 0,
            target_emoji=emoji,
            owner_user_id=owner,
            guild_id=guild,
            data_dir=data_dir,
            db_path=db_path,
            backup_dir=Path((env.get("BACKUP_DIR") or "").strip() or str(data_dir / "backups")),
            media_tmp_dir=data_dir / "media_tmp",
            health_file=data_dir / "health",
            names_file=Path((env.get("NAMES_FILE") or "names.csv").strip() or "names.csv"),
            manual_file=Path((env.get("MANUAL_FILE") or "user-manual.md").strip() or "user-manual.md"),
            terms_file=Path((env.get("TERMS_FILE") or "terms.md").strip() or "terms.md"),
            backup_keep=backup_keep or 14,
            backup_hour_jst=3 if backup_hour is None else backup_hour,
            backup_max_days=backup_days or 14,
            post_number_start=start or 1,
            default_reaction_threshold=threshold or 9,
            media_max_bytes=max_bytes or 20 * MIB,
            media_max_total_bytes=max_total or 40 * MIB,
            retention_days=retention or 90,
            post_rate_count=5 if rate_count is None else rate_count,
            post_rate_seconds=rate_seconds or 60,
            manual_url=manual_url, terms_url=terms_url, privacy_url=privacy_url,
            media_max_files=max_files or 4,
            log_level=(env.get("LOG_LEVEL") or "INFO").strip().upper() or "INFO",
        )
