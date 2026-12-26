"""匿名表示名の抽選。旧版と同じ names.csv（ID,DisplayName）を使い、更新も即時反映する。"""
from __future__ import annotations

import csv
import logging
import random
from pathlib import Path

log = logging.getLogger(__name__)
FALLBACK_NAME = "名無し"


class NameProvider:
    """names.csv から表示名を一様ランダムに選ぶ。ファイル更新時刻が変われば再読込する。"""

    def __init__(self, path: Path, rng: random.Random | None = None):
        """初期化。

        Args:
            path: names.csv のパス。
            rng: 乱数源（テスト用に差し替え可能）。
        """
        self._path = Path(path)
        self._rng = rng or random.Random()
        self._cache: list[str] = []
        self._mtime: float | None = None

    def _load(self) -> list[str]:
        """CSV を読み込む。ヘッダー不一致や読込失敗は空リストを返しログに記録する。"""
        if not self._path.exists():
            log.error("names file not found: %s", self._path)
            return []
        try:
            with open(self._path, "r", encoding="utf-8", errors="replace") as f:
                reader = csv.DictReader(f, skipinitialspace=True)
                if not reader.fieldnames or "DisplayName" not in reader.fieldnames:
                    log.error("names header mismatch: %s", reader.fieldnames)
                    return []
                return [r["DisplayName"].strip() for r in reader
                        if r.get("DisplayName") and r["DisplayName"].strip()]
        except Exception:
            log.exception("failed to read names file")
            return []

    def names(self) -> list[str]:
        """現在の名前リストを返す（更新時刻が変われば再読込）。"""
        try:
            mtime = self._path.stat().st_mtime
        except OSError:
            mtime = None
        if mtime != self._mtime or not self._cache:
            self._cache = self._load()
            self._mtime = mtime
        return self._cache

    def pick(self) -> str:
        """ランダムな表示名を1つ返す。リストが空なら「名無し」。"""
        names = self.names()
        return self._rng.choice(names) if names else FALLBACK_NAME
