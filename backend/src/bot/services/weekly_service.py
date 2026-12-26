"""週次ランダム開示。抽選仕様は旧版から変更しない（内部の信頼性のみ改善）。"""
from __future__ import annotations

import datetime
import json
import logging
from typing import TYPE_CHECKING, Callable

from ..database.repositories import JobRepository, PostRepository, SettingsRepository
from ..utils.timeutil import now_utc, to_jst
from .notification_service import NotificationService
from .reveal_service import RevealService
if TYPE_CHECKING:
    from .digest_service import DigestService

log = logging.getLogger(__name__)
JOB_TYPE = "weekly_reveal"
HEARTBEAT_KEY = "weekly_last_tick"
_SCHEDULE_KEYS = ("weekly_reveal_enabled", "weekly_reveal_weekday", "weekly_reveal_hour", "weekly_reveal_minute")


def job_key_for(moment_jst: datetime.datetime) -> str:
    """予定時刻（JST・分単位）から冪等キーを作る。例: 2026-11-15T21:00"""
    return moment_jst.strftime("%Y-%m-%dT%H:%M")


def last_occurrence(now_jst: datetime.datetime, weekday: int, hour: int, minute: int) -> datetime.datetime:
    """now 以前で最も新しい「曜日・時・分」の予定時刻（JST）を返す。"""
    cand = now_jst.replace(hour=hour, minute=minute, second=0, microsecond=0)
    cand -= datetime.timedelta(days=(cand.weekday() - weekday) % 7)
    if cand > now_jst:
        cand -= datetime.timedelta(days=7)
    return cand


class WeeklyService:
    """毎分の tick から週次開示を実行する。

    - 発火条件は旧版と同一（有効かつ JST の曜日・時・分が完全一致）。
    - 抽選SQLは PostRepository.weekly_candidates（旧版の述語に、同意などの条件を足したもの）。
    - 実行は scheduled_jobs で冪等化。抽選結果は送信前に保存し、再開時は再抽選しない。
    - 停止中に予定時刻を過ぎた週は開示せず（旧版と同じ）、skipped として記録し通知する。
    """

    def __init__(self, settings: SettingsRepository, posts: PostRepository, jobs: JobRepository,
                 reveal: RevealService, notifier: NotificationService,
                 clock: Callable[[], datetime.datetime] = now_utc, digest: "DigestService | None" = None):
        """初期化。clock はテストで現在時刻を固定するための差し替え口。

        Args:
            digest: 週次の投稿一覧の送信。指定すると、週次開示の直後にバックグラウンドで起動する
                （開示の結果には影響しない）。
        """
        self.settings, self.posts, self.jobs = settings, posts, jobs
        self.reveal, self.notifier, self.clock = reveal, notifier, clock
        self.digest = digest

    def _start_digest(self, key: str, until_ts: float) -> None:
        """週次の投稿一覧を始める。失敗しても週次開示の結果には影響させない。"""
        if self.digest is None:
            return
        try:
            self.digest.schedule(key, until_ts)
        except Exception:
            log.exception("weekly digest could not be started")

    async def tick(self) -> str:
        """1分ごとに呼ばれる。実行した処理の種類を文字列で返す（テスト・ログ用）。

        Returns:
            'disabled' / 'idle' / 'ran' / 'duplicate' / 'missed' のいずれか。
        """
        now = self.clock()
        now_jst = to_jst(now)
        cfg = await self.settings.weekly_settings()
        outcome = "idle"
        if not cfg["weekly_reveal_enabled"]:
            await self._heartbeat(now)
            return "disabled"

        if await self._record_missed(now, now_jst, cfg):
            outcome = "missed"

        if (now_jst.weekday() == cfg["weekly_reveal_weekday"]
                and now_jst.hour == cfg["weekly_reveal_hour"]
                and now_jst.minute == cfg["weekly_reveal_minute"]):
            outcome = await self._run(now, now_jst, cfg)
        await self._heartbeat(now)
        return outcome

    async def _heartbeat(self, now: datetime.datetime) -> None:
        """最後に tick した時刻を保存する（停止区間の検出に使う）。"""
        await self.settings.set(HEARTBEAT_KEY, str(now.timestamp()))

    async def _record_missed(self, now: datetime.datetime, now_jst: datetime.datetime, cfg: dict) -> bool:
        """停止中に予定時刻が過ぎていれば skipped として記録し通知する。開示はしない。

        直近の予定時刻 O について、前回の tick が O より前で、現在が O の翌分以降なら、
        O の1分間に tick が無かった（停止・遅延）。設定を O より後に変更していた場合は除外。
        """
        last = await self.settings.get(HEARTBEAT_KEY)
        if last is None:
            return False
        occ = last_occurrence(now_jst, cfg["weekly_reveal_weekday"], cfg["weekly_reveal_hour"],
                              cfg["weekly_reveal_minute"])
        occ_ts = occ.timestamp()
        if not (float(last) < occ_ts and now.timestamp() >= occ_ts + 60):
            return False
        changed = await self.settings.last_updated(_SCHEDULE_KEYS)
        if changed is not None and changed > occ_ts:  # 設定が予定時刻より後に変更されたなら取りこぼしではない
            return False
        key = job_key_for(occ)
        if not await self.jobs.record(JOB_TYPE, key, "skipped", "missed: bot was not running"):
            return False
        await self.notifier.notify(
            "critical", "週次ランダム開示を実施できませんでした",
            f"予定時刻 {key} JST にBotが停止していたため、今週の開示は行われませんでした（現行仕様どおり補填しません）。",
            event_id=f"weekly-missed:{key}")
        log.warning("weekly reveal missed: %s", key)
        return True

    async def _run(self, now: datetime.datetime, now_jst: datetime.datetime, cfg: dict) -> str:
        """予定時刻の実行。job を取得できなければ（既に実行済み）何もしない。"""
        key = job_key_for(now_jst)
        job_id = await self.jobs.try_start(JOB_TYPE, key)
        if job_id is None:
            return "duplicate"
        try:
            rows = await self.posts.weekly_candidates(cfg["weekly_reveal_count"], now.timestamp())
            ids = [int(r["post_id"]) for r in rows]
            await self.jobs.set_selected(job_id, ids)  # 送信前に確定・保存
            await self._reveal_selected(job_id, key, ids)
        except Exception as e:
            await self.jobs.finish(job_id, "failed", type(e).__name__)
            await self.notifier.notify("critical", "週次ランダム開示に失敗しました",
                                       f"{key} JST の処理中にエラーが発生しました（{type(e).__name__}）。",
                                       event_id=f"weekly-failed:{key}")
            log.exception("weekly reveal failed")
        self._start_digest(key, now.timestamp())
        return "ran"

    async def _reveal_selected(self, job_id: int, key: str, ids: list[int]) -> None:
        """選定済みの投稿を開示し、結果をジョブと通知に反映する。"""
        if not ids:
            await self.jobs.finish(job_id, "done", "no candidates")
            log.info("weekly reveal: no candidates")
            await self.notifier.notify("critical", "週次ランダム開示を実施しました",
                                       f"{key} JST: 対象の投稿はありませんでした。", event_id=f"weekly-done:{key}")
            return
        revealed, failed = [], []
        for pid in ids:
            try:
                res = await self.reveal.reveal(pid, "weekly")
            except Exception as e:  # 1件の想定外の例外で残りの開示を止めない（v1と同じ隔離）
                log.exception("weekly reveal item failed")
                failed.append((pid, f"error:{type(e).__name__}"))
                continue
            if res.status == "revealed":
                revealed.append((pid, res.status))
            elif res.status == "not_claimable" and await self._already_settled(pid):
                revealed.append((pid, "already"))  # 再開時: 中断前に開示済み、または選定後に削除された
            else:
                failed.append((pid, res.status))
        status = "done" if not failed else "failed"
        await self.jobs.finish(job_id, status, json.dumps(
            {"revealed": [p for p, _ in revealed], "failed": failed}, ensure_ascii=False))
        nos = ", ".join(f"No.{p:04}" for p, _ in revealed) or "なし"
        if failed:
            body = (f"{key} JST: {len(revealed)}/{len(ids)}件を開示（{nos}）。"
                    f"未完了: {', '.join(f'No.{p:04}({s})' for p, s in failed)}")
            await self.notifier.notify("critical", "週次ランダム開示が一部失敗しました", body,
                                       event_id=f"weekly-partial:{key}")
        else:
            await self.notifier.notify("critical", "週次ランダム開示を実施しました",
                                       f"{key} JST: {len(revealed)}件を開示しました（{nos}）。",
                                       event_id=f"weekly-done:{key}")

    async def _already_settled(self, post_id: int) -> bool:
        """開示済み・削除済み・同意の取り消し後で、これ以上の処理が不要な投稿か。

        取り消しを「失敗」として管理者へ知らせると、誰が取り消したかの手がかりになるため、区別しない。
        """
        row = await self.posts.get(post_id)
        if row is None:
            return False
        return row["revealed"] == 1 or bool(row["deleted"]) or (
            row["revealed"] == 0 and not await self.posts.is_consented(post_id))

    async def resume_incomplete(self) -> int:
        """起動時: 途中で止まった週次ジョブを、保存済みの抽選結果で再開する（再抽選しない）。

        抽選結果の保存前に止まっていた場合は、開示を行わず失敗として記録し通知する。

        Returns:
            再開または終了処理をしたジョブ数。
        """
        n = 0
        for job in await self.jobs.running(JOB_TYPE):
            n += 1
            if job["selected_json"] is None:
                await self.jobs.finish(job["id"], "failed", "interrupted before lottery")
                await self.notifier.notify(
                    "critical", "週次ランダム開示が抽選前に中断されました",
                    f"{job['job_key']} JST の処理が抽選前に中断されたため、開示は行っていません。",
                    event_id=f"weekly-interrupted:{job['job_key']}")
                continue
            ids = [int(i) for i in json.loads(job["selected_json"])]
            await self._reveal_selected(job["id"], job["job_key"], ids)
            self._start_digest(job["job_key"], float(job["started_at"]))
        return n
