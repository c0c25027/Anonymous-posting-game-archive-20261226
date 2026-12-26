"""時刻の共通処理。JST は夏時間のない固定オフセット（旧版と同じ）。"""
from __future__ import annotations

import datetime

JST = datetime.timezone(datetime.timedelta(hours=9))
UTC = datetime.timezone.utc


def now_utc() -> datetime.datetime:
    """現在時刻（UTC, tz付き）を返す。テストでは差し替え可能な単一の入口。"""
    return datetime.datetime.now(UTC)


def to_jst(moment: datetime.datetime) -> datetime.datetime:
    """tz付きの日時を JST に変換して返す。"""
    return moment.astimezone(JST)
