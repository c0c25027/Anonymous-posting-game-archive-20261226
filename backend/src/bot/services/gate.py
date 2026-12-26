"""投稿してよいかの判定です。どの入口(ボタン・コマンド・管理者の投稿)からも、必ずここを通ります。"""
from __future__ import annotations

import time
from collections import deque
from dataclasses import dataclass
from typing import Callable

from ..config import Config
from .consent_service import ConsentService, ConsentState
from .restriction_service import RestrictionService


@dataclass(frozen=True)
class GateResult:
    """判定の結果です。

    Attributes:
        kind: 'ok' / 'restricted'(停止中)/ 'rate'(連投)/ 'consent'(同意か確認が必要)。
        message: 本人に見せる文です('consent' のときは空です)。
        consent: 'consent' のときの、同意の状態です。
    """

    kind: str
    message: str = ""
    consent: ConsentState | None = None

    @property
    def ok(self) -> bool:
        """投稿してよいかを返します。"""
        return self.kind == "ok"


class PostGate:
    """停止・連投・同意を、この順で調べます。連投の記録はメモリだけに置き、DB には残しません。"""

    def __init__(self, restrictions: RestrictionService, consent: ConsentService, config: Config,
                 monotonic: Callable[[], float] = time.monotonic) -> None:
        """依存を受け取ります。

        Args:
            restrictions: 投稿の停止です。
            consent: 同意です。
            config: 設定です(連投の上限)。
            monotonic: 単調増加の時計です(テストで差し替えます)。
        """
        self.restrictions, self.consent, self.config, self._mono = restrictions, consent, config, monotonic
        self._recent: dict[int, deque[float]] = {}

    async def check(self, user_id: int) -> GateResult:
        """投稿してよいかを調べます。記録は変えません。

        Args:
            user_id: 投稿しようとしている人です。
        """
        stopped = await self.restrictions.message_for(user_id)
        if stopped is not None:
            return GateResult("restricted", stopped)
        if self._rate_exceeded(user_id):
            return self._rate_result()
        state = await self.consent.state(user_id)
        return GateResult("ok") if state.kind == "ok" else GateResult("consent", consent=state)

    def _rate_exceeded(self, user_id: int) -> bool:
        """連投の上限に達しているかを返します。期限の過ぎた記録は、このとき捨てます。"""
        limit = self.config.post_rate_count
        if limit <= 0:
            return False
        border = self._mono() - self.config.post_rate_seconds
        for uid in list(self._recent):
            times = self._recent[uid]
            while times and times[0] <= border:
                times.popleft()
            if not times:
                del self._recent[uid]
        return len(self._recent.get(user_id, ())) >= limit

    def _rate_result(self) -> GateResult:
        """連投の上限に達したときの結果を作ります。"""
        return GateResult("rate", f"⚠️ 続けて投稿できるのは、{self.config.post_rate_seconds}秒に"
                                  f"{self.config.post_rate_count}件までです。少し待ってからお試しください。")

    async def enter(self, user_id: int) -> GateResult:
        """投稿してよいかを調べ、よければ1件として数えます。同時に送られた投稿も、上限を超えません。

        Args:
            user_id: 投稿しようとしている人です。

        Returns:
            判定の結果です。'ok' のときだけ数えています。投稿に失敗したら uncount() で戻します。
        """
        result = await self.check(user_id)
        if result.ok and self.config.post_rate_count > 0:
            if self._rate_exceeded(user_id):  # check() の間に、ほかの投稿が数えられた場合です
                return self._rate_result()
            self._recent.setdefault(user_id, deque()).append(self._mono())
        return result

    def uncount(self, user_id: int) -> None:
        """失敗した投稿を、数から外します。"""
        times = self._recent.get(user_id)
        if times:
            times.pop()
