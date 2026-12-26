"""永続化の窓口。SQL はこのモジュールにだけ置く（すべてプレースホルダ使用）。"""
from __future__ import annotations

import json
import sqlite3
import time
import uuid
from dataclasses import dataclass

from .connection import Database, Tx

PENDING_PREFIX = "pending:"
REVEAL_NONE, REVEAL_DONE, REVEAL_SENDING = 0, 1, 2


# 開示の対象になるのは、開示に同意していて、取り消していない人の投稿だけです。
_CONSENTED = ("EXISTS (SELECT 1 FROM user_consents c WHERE c.user_id = posts.author_id"
              " AND c.withdrawn_at IS NULL)")


def _now() -> float:
    return time.time()


def author_of(row: sqlite3.Row) -> int | None:
    """投稿者の ID を取り出します。

    保存期間を過ぎた投稿や、本人がデータを消した投稿では、ID は空文字になっています。

    Args:
        row: posts の行です。

    Returns:
        投稿者の ID です。消去済みなら None です。
    """
    return int(row["author_id"]) if row["author_id"] else None


@dataclass(frozen=True)
class AdminRow:
    """管理者1件。"""

    user_id: int
    role: str
    added_by: int
    added_at: float
    notify_critical: bool
    notify_optional: bool
    notify_digest: bool = True

    @staticmethod
    def from_row(r: sqlite3.Row) -> "AdminRow":
        """DB行から AdminRow を作る。"""
        return AdminRow(int(r["user_id"]), r["role"], int(r["added_by"]), r["added_at"],
                        bool(r["notify_critical"]), bool(r["notify_optional"]),
                        bool(r["notify_digest"]) if "notify_digest" in r.keys() else True)


# ---------------------------------------------------------------------------
class SettingsRepository:
    """system_state（設定・内部状態のキー/値）。旧版と同じテーブルを使う。"""

    def __init__(self, db: Database):
        self.db = db

    async def get(self, key: str) -> str | None:
        """設定値を文字列で取得する。無ければ None。"""
        row = await self.db.fetchone("SELECT value FROM system_state WHERE key = ?", (key,))
        return row["value"] if row else None

    async def get_int(self, key: str, default: int) -> int:
        """設定値を整数で取得する。無い・不正なら default。"""
        val = await self.get(key)
        try:
            return int(val) if val is not None else default
        except ValueError:
            return default

    async def set(self, key: str, value: str, actor: int | str | None = None) -> None:
        """設定値を保存（UPSERT）し、更新日時・更新者を記録する。"""
        await self.db.execute(
            """INSERT INTO system_state (key, value, updated_at, updated_by) VALUES (?,?,?,?)
               ON CONFLICT(key) DO UPDATE SET value=excluded.value,
               updated_at=excluded.updated_at, updated_by=excluded.updated_by""",
            (key, value, _now(), None if actor is None else str(actor)),
        )

    async def set_default(self, key: str, value: str) -> None:
        """未設定のときだけ値を入れる（旧版の INSERT OR IGNORE 相当）。"""
        await self.db.execute(
            "INSERT OR IGNORE INTO system_state (key, value, updated_at) VALUES (?,?,?)",
            (key, value, _now()),
        )

    async def last_updated(self, keys: tuple[str, ...]) -> float | None:
        """指定キーのうち最後に更新された時刻（UNIX秒）。更新記録が無ければ None。"""
        marks = ",".join("?" for _ in keys)  # プレースホルダのみを連結（値は埋め込まない）
        row = await self.db.fetchone(
            f"SELECT MAX(updated_at) AS t FROM system_state WHERE key IN ({marks})", tuple(keys))  # noqa: S608
        return row["t"] if row and row["t"] else None

    # --- 旧版互換の高水準アクセサ ---
    async def weekly_settings(self) -> dict[str, int]:
        """週次開示の設定（有効・件数・曜日・時・分）を返す。キー名は旧版と同一。"""
        defaults = {"weekly_reveal_enabled": 0, "weekly_reveal_count": 3,
                    "weekly_reveal_weekday": 6, "weekly_reveal_hour": 21,
                    "weekly_reveal_minute": 0}
        return {k: await self.get_int(k, d) for k, d in defaults.items()}

    async def set_weekly(self, enabled: bool, count: int, weekday: int, hour: int,
                         minute: int, actor: int | None = None) -> None:
        """週次開示の設定を保存する。"""
        await self.set("weekly_reveal_enabled", "1" if enabled else "0", actor)
        await self.set("weekly_reveal_count", str(count), actor)
        await self.set("weekly_reveal_weekday", str(weekday), actor)
        await self.set("weekly_reveal_hour", str(hour), actor)
        await self.set("weekly_reveal_minute", str(minute), actor)


# ---------------------------------------------------------------------------
class PostRepository:
    """posts テーブル。採番・状態遷移・抽選をここに集約する。"""

    def __init__(self, db: Database):
        self.db = db

    async def init_numbering(self, start: int) -> None:
        """新規DBのときだけ採番を start から始める（start-1 を現在値にする）。

        numbering_initialized が無く posts が空のときのみ設定する。既存DB・リセット後の
        再起動では何もしない（旧版の「再起動で850に戻る」不整合の解消）。

        Args:
            start: 最初の投稿番号（既定 850）。
        """
        async with self.db.transaction() as tx:
            flag = await tx.fetchone("SELECT 1 FROM system_state WHERE key='numbering_initialized'")
            if flag:
                return
            cnt = (await tx.fetchone("SELECT COUNT(*) AS c FROM posts"))["c"]
            if cnt == 0:
                await self._set_sequence(tx, start - 1)
            await tx.execute(
                "INSERT OR IGNORE INTO system_state (key, value, updated_at)"
                " VALUES ('numbering_initialized','1',?)", (_now(),))

    @staticmethod
    async def _set_sequence(tx: Tx, value: int) -> None:
        await tx.execute("DELETE FROM sqlite_sequence WHERE name='posts'")
        await tx.execute("INSERT INTO sqlite_sequence (name, seq) VALUES ('posts', ?)", (value,))

    async def allocate(self, author_id: int, anon_name: str, reveal_threshold: int | None = None,
                       weekly_ok: bool = True) -> int:
        """仮採番する（state=0、message_id は仮値）。Discord 送信前に呼ぶ。

        Args:
            author_id: 投稿者。
            anon_name: 表示名。
            reveal_threshold: 投稿した時点の、開示に必要なリアクション数。後から設定が変わっても、この値を使う。
            weekly_ok: 投稿した時点で、週次の抽選が有効だったか。

        Returns:
            採番された post_id。
        """
        res = await self.db.execute(
            "INSERT INTO posts (message_id, author_id, timestamp, anon_name, state, reveal_threshold, weekly_ok)"
            " VALUES (?,?,?,?,0,?,?)",
            (PENDING_PREFIX + uuid.uuid4().hex, str(author_id), _now(), anon_name, reveal_threshold,
             int(weekly_ok)),
        )
        assert res.lastrowid is not None
        return res.lastrowid

    async def confirm(self, post_id: int, message_id: int) -> None:
        """送信成功後に message_id を確定し、state=1（投稿済み）にする。"""
        await self.db.execute(
            "UPDATE posts SET message_id=?, state=1 WHERE post_id=?", (str(message_id), post_id))

    async def abort_allocation(self, post_id: int) -> None:
        """送信失敗時に仮行を削除し、直近の番号なら採番も巻き戻す（欠番を作らない）。"""
        async with self.db.transaction() as tx:
            await tx.execute("DELETE FROM posts WHERE post_id=? AND state=0", (post_id,))
            await tx.execute(
                "UPDATE sqlite_sequence SET seq=? WHERE name='posts' AND seq=?", (post_id - 1, post_id))

    async def get(self, post_id: int) -> sqlite3.Row | None:
        """番号で1件取得する。"""
        return await self.db.fetchone("SELECT * FROM posts WHERE post_id = ?", (post_id,))

    async def get_by_message(self, message_id: int | str) -> sqlite3.Row | None:
        """メッセージIDで1件取得する。"""
        return await self.db.fetchone("SELECT * FROM posts WHERE message_id = ?", (str(message_id),))

    async def count(self) -> int:
        """投稿の総数。"""
        return (await self.db.fetchone("SELECT COUNT(*) AS c FROM posts"))["c"]

    async def claim_reveal(self, post_id: int) -> int | None:
        """開示の権利を取得します(revealed を 2:送信中 にします)。

        未開示・未削除で、投稿者が開示に同意している投稿だけが対象です。削除された投稿は、
        どの方法でも開示できません。

        Args:
            post_id: 投稿番号です。

        Returns:
            成功時は直前の revealed の値です(失敗時の復旧に使います)。権利が取れなければ None です。
        """
        res = await self.db.execute(
            f"UPDATE posts SET revealed=? WHERE post_id=? AND revealed=? AND deleted=0 AND state=1"  # noqa: S608
            f" AND {_CONSENTED}", (REVEAL_SENDING, post_id, REVEAL_NONE))
        return REVEAL_NONE if res.rowcount == 1 else None

    async def is_consented(self, post_id: int) -> bool:
        """投稿者が、開示に同意しているか(取り消していないか)を返します。

        Args:
            post_id: 投稿番号です。

        Returns:
            同意していれば True です。投稿がない・ID が消去済みのときは False です。
        """
        return await self.db.fetchone(
            f"SELECT 1 FROM posts WHERE post_id=? AND {_CONSENTED}", (post_id,)) is not None  # noqa: S608

    async def settle_stuck(self, post_id: int, revealed: bool) -> bool:
        """中断したまま残った「送信中」の投稿を、開示済みか未開示に戻します。

        Args:
            post_id: 投稿番号です。
            revealed: True なら開示済みに、False なら未開示にします。

        Returns:
            「送信中」の投稿を直せたら True です。
        """
        res = await self.db.execute(
            "UPDATE posts SET revealed=?, revealed_at=? WHERE post_id=? AND revealed=?",
            (REVEAL_DONE if revealed else REVEAL_NONE, _now() if revealed else None, post_id, REVEAL_SENDING))
        return res.rowcount == 1

    async def finish_reveal(self, post_id: int, ok: bool, previous: int) -> None:
        """開示の結果を確定する。成功なら revealed=1、失敗なら元の値に戻す。"""
        if ok:
            await self.db.execute(
                "UPDATE posts SET revealed=1, revealed_at=? WHERE post_id=?", (_now(), post_id))
        else:
            await self.db.execute("UPDATE posts SET revealed=? WHERE post_id=?", (previous, post_id))

    async def mark_deleted(self, post_id: int) -> None:
        """削除済みにする（旧版と同じく deleted=1）。"""
        await self.db.execute("UPDATE posts SET deleted=1, deleted_at=? WHERE post_id=?", (_now(), post_id))

    async def weekly_candidates(self, limit: int, now_ts: float) -> list[sqlite3.Row]:
        """週次抽選。旧版と同じ、未開示・未削除・[now-7日, now)、ORDER BY RANDOM() LIMIT n。

        旧版の述語に、次の3つを足している。それ以外は変更してはならない。
        - `state = 1`: Discord へ送信済みの投稿だけにする（旧版の投稿は全て 1）。
        - `weekly_ok = 1`: 投稿した時点で週次の抽選が有効だった投稿だけにする。
        - 投稿者が開示に同意している（取り消していない）。

        Args:
            limit: 開示件数。
            now_ts: 現在時刻（UNIX秒, UTC）。
        """
        week_start = now_ts - 7 * 86400
        return await self.db.fetchall(
            f"""SELECT post_id, message_id, author_id FROM posts
               WHERE revealed = 0 AND deleted = 0 AND state = 1
                 AND timestamp >= ? AND timestamp < ?
                 AND weekly_ok = 1 AND {_CONSENTED}
               ORDER BY RANDOM()
               LIMIT ?""",  # noqa: S608 (連結するのは定数だけです)
            (week_start, now_ts, limit),
        )

    async def digest_candidates(self, since_ts: float, until_ts: float) -> list[sqlite3.Row]:
        """週次の投稿一覧の対象。[since, until) の、送信済み（state=1）かつ削除されていない投稿。

        投稿者 ID の列は取り出さない（一覧に必要な値だけを返す）。

        Args:
            since_ts: 期間の開始（UNIX秒, UTC。含む）。
            until_ts: 期間の終了（UNIX秒, UTC。含まない）。
        """
        return await self.db.fetchall(
            """SELECT post_id, timestamp FROM posts
               WHERE state = 1 AND deleted = 0 AND timestamp >= ? AND timestamp < ?
               ORDER BY post_id""", (since_ts, until_ts))

    async def stuck_revealing(self) -> list[sqlite3.Row]:
        """送信中（revealed=2）のまま残った投稿。起動時照合用。"""
        return await self.db.fetchall("SELECT post_id FROM posts WHERE revealed=?", (REVEAL_SENDING,))

    async def pending_allocations(self) -> list[sqlite3.Row]:
        """仮採番のまま残った投稿（送信前に停止した痕跡）。起動時照合用。"""
        return await self.db.fetchall("SELECT post_id, timestamp FROM posts WHERE state=0")

    async def ids_by_author(self, author_id: int) -> list[int]:
        """その人の、ID が残っている投稿の番号を返します(本人のデータの確認と削除に使います)。"""
        rows = await self.db.fetchall(
            "SELECT post_id FROM posts WHERE author_id=? AND state=1 ORDER BY post_id", (str(author_id),))
        return [int(r["post_id"]) for r in rows]

    async def forget_author(self, post_id: int) -> None:
        """投稿から、投稿者の ID を消します。投稿そのものは残ります。"""
        await self.db.execute("UPDATE posts SET author_id='' WHERE post_id=?", (post_id,))

    async def count_expired_authors(self, before_ts: float) -> int:
        """保存期間を過ぎて、これから投稿者の ID を消す投稿の件数を返します。"""
        row = await self.db.fetchone(
            "SELECT COUNT(*) AS c FROM posts WHERE author_id != '' AND state=1 AND timestamp < ?"
            " AND NOT EXISTS (SELECT 1 FROM reports r WHERE r.post_id=posts.post_id AND r.status='open')",
            (before_ts,))
        return row["c"]

    async def forget_expired_authors(self, before_ts: float) -> int:
        """保存期間を過ぎた投稿から、投稿者の ID を消します。未対応の通報がある投稿は、対応が終わるまで残します。

        Args:
            before_ts: この時刻(UNIX 秒)より前の投稿を対象にします。

        Returns:
            ID を消した件数です。
        """
        res = await self.db.execute(
            "UPDATE posts SET author_id='' WHERE author_id != '' AND state=1 AND timestamp < ?"
            " AND NOT EXISTS (SELECT 1 FROM reports r WHERE r.post_id=posts.post_id AND r.status='open')",
            (before_ts,))
        return res.rowcount

    async def reset_all(self) -> int:
        """全投稿を削除し、採番を 0 に戻す（次は1番）。関連履歴はCASCADEで消える。

        Returns:
            削除した投稿数。
        """
        async with self.db.transaction() as tx:
            n = (await tx.fetchone("SELECT COUNT(*) AS c FROM posts"))["c"]
            await tx.execute("DELETE FROM posts")
            await tx.execute("DELETE FROM sqlite_sequence WHERE name='posts'")
            # 番号は別の投稿へ再利用されるため、停止の記録から番号を外す（停止そのものは期限まで続く）
            await tx.execute("UPDATE post_restrictions SET post_id=NULL")
            # 実行中の週次ジョブが保存している投稿番号は、リセット後に別の投稿へ再利用されるため無効化する
            await tx.execute(
                "UPDATE scheduled_jobs SET status='failed', result='cancelled by reset', finished_at=?"
                " WHERE status='running'", (_now(),))
            await tx.execute("DELETE FROM system_state WHERE key='last_active_message_id'")
            await tx.execute(
                "INSERT OR REPLACE INTO system_state (key, value, updated_at)"
                " VALUES ('numbering_initialized','1',?)", (_now(),))
            return n

    # --- メディア ---
    async def add_media(self, post_id: int, filename: str, content_type: str, kind: str,
                        size: int, attachment_id: int | str | None) -> None:
        """投稿に紐づくメディア情報を記録する。"""
        await self.db.execute(
            "INSERT INTO post_media (post_id, filename, content_type, kind, size, attachment_id, created_at)"
            " VALUES (?,?,?,?,?,?,?)",
            (post_id, filename, content_type, kind, size,
             None if attachment_id is None else str(attachment_id), _now()))

    async def media_of(self, post_id: int) -> list[sqlite3.Row]:
        """投稿のメディア一覧。"""
        return await self.db.fetchall("SELECT * FROM post_media WHERE post_id=? ORDER BY id", (post_id,))


# ---------------------------------------------------------------------------
class AdminRepository:
    """admins テーブル。"""

    def __init__(self, db: Database):
        self.db = db

    async def get(self, user_id: int) -> AdminRow | None:
        """管理者1件。未登録なら None。"""
        r = await self.db.fetchone("SELECT * FROM admins WHERE user_id=?", (str(user_id),))
        return AdminRow.from_row(r) if r else None

    async def list(self) -> list[AdminRow]:
        """全管理者（Owner優先、登録順）。"""
        rows = await self.db.fetchall(
            "SELECT * FROM admins ORDER BY CASE role WHEN 'owner' THEN 0 ELSE 1 END, added_at")
        return [AdminRow.from_row(r) for r in rows]

    async def count_owners(self) -> int:
        """Owner の人数。"""
        return (await self.db.fetchone("SELECT COUNT(*) AS c FROM admins WHERE role='owner'"))["c"]

    async def upsert(self, user_id: int, role: str, added_by: int) -> None:
        """管理者を登録する。既存なら権限だけ更新し通知設定は保持する。"""
        await self.db.execute(
            """INSERT INTO admins (user_id, role, added_by, added_at) VALUES (?,?,?,?)
               ON CONFLICT(user_id) DO UPDATE SET role=excluded.role""",
            (str(user_id), role, str(added_by), _now()))

    async def remove(self, user_id: int) -> bool:
        """管理者を解除する。解除できたら True。"""
        res = await self.db.execute("DELETE FROM admins WHERE user_id=?", (str(user_id),))
        return res.rowcount == 1

    async def remove_unless_last_owner(self, user_id: int) -> bool:
        """最後のOwnerでなければ解除する（判定と削除を同一トランザクションで行う）。"""
        async with self.db.transaction() as tx:
            row = await tx.fetchone("SELECT role FROM admins WHERE user_id=?", (str(user_id),))
            if row is None:
                return False
            if row["role"] == "owner":
                owners = (await tx.fetchone("SELECT COUNT(*) AS c FROM admins WHERE role='owner'"))["c"]
                if owners <= 1:
                    return False
            await tx.execute("DELETE FROM admins WHERE user_id=?", (str(user_id),))
            return True

    async def set_notify(self, user_id: int, critical: bool | None, optional: bool | None,
                         digest: bool | None = None) -> bool:
        """通知設定を更新する（None の項目は変更しない）。対象が無ければ False。

        Args:
            user_id: 対象の管理者。
            critical: 重要通知。
            optional: 任意通知。
            digest: 週次の投稿一覧の DM。
        """
        res = await self.db.execute(
            "UPDATE admins SET notify_critical=COALESCE(?, notify_critical),"
            " notify_optional=COALESCE(?, notify_optional),"
            " notify_digest=COALESCE(?, notify_digest) WHERE user_id=?",
            (None if critical is None else int(critical), None if optional is None else int(optional),
             None if digest is None else int(digest), str(user_id)))
        return res.rowcount == 1

    async def digest_recipients(self) -> list[int]:
        """週次の投稿一覧の宛先（管理者のうち、設定が ON の人）。"""
        rows = await self.db.fetchall("SELECT user_id FROM admins WHERE notify_digest=1 ORDER BY added_at")
        return [int(r["user_id"]) for r in rows]

    async def recipients(self, kind: str) -> list[int]:
        """通知種別の宛先（設定がONの管理者）。"""
        if kind == "critical":
            rows = await self.db.fetchall("SELECT user_id FROM admins WHERE notify_critical=1")
        else:
            rows = await self.db.fetchall("SELECT user_id FROM admins WHERE notify_optional=1")
        return [int(r["user_id"]) for r in rows]


# ---------------------------------------------------------------------------
class AuditRepository:
    """audit_logs。"""

    def __init__(self, db: Database):
        self.db = db

    async def log(self, actor_id: int | None, action: str, target: str | None = None,
                  result: str = "ok", detail: str | None = None) -> None:
        """監査ログを1件追加する。detail に投稿本文や秘密情報を入れないこと。"""
        await self.db.execute(
            "INSERT INTO audit_logs (actor_id, action, target, result, detail, created_at)"
            " VALUES (?,?,?,?,?,?)",
            (None if actor_id is None else str(actor_id), action, target, result, detail, _now()))

    async def forget_denied(self, actor_id: int) -> None:
        """その人の「拒否」の記録から、ID を消します(本人のデータの削除)。"""
        await self.db.execute("UPDATE audit_logs SET actor_id=NULL WHERE result='denied' AND actor_id=?",
                              (str(actor_id),))

    async def forget_expired_denied(self, before_ts: float) -> int:
        """保存期間を過ぎた「拒否」の記録から、操作した人の ID を消します(管理者でない人の記録のためです)。"""
        res = await self.db.execute(
            "UPDATE audit_logs SET actor_id=NULL WHERE result='denied' AND actor_id IS NOT NULL AND created_at < ?",
            (before_ts,))
        return res.rowcount

    async def recent(self, limit: int = 50) -> list[sqlite3.Row]:
        """直近の監査ログ。"""
        return await self.db.fetchall("SELECT * FROM audit_logs ORDER BY id DESC LIMIT ?", (limit,))


# ---------------------------------------------------------------------------
class RevealHistoryRepository:
    """reveal_history。開示の実行履歴。"""

    def __init__(self, db: Database):
        self.db = db

    async def start(self, post_id: int, method: str, actor_id: int | None = None) -> int:
        """開示の開始を記録して履歴IDを返す。"""
        res = await self.db.execute(
            "INSERT INTO reveal_history (post_id, method, actor_id, status, created_at)"
            " VALUES (?,?,?,'started',?)",
            (post_id, method, None if actor_id is None else str(actor_id), _now()))
        assert res.lastrowid is not None
        return res.lastrowid

    async def finish(self, history_id: int, status: str, detail: str | None = None,
                     reveal_message_id: int | None = None) -> None:
        """開示の結果（sent / failed）を記録する。

        Args:
            history_id: 履歴ID。
            status: 'sent' / 'failed'。
            detail: 失敗の種類など（本文・IDは入れない）。
            reveal_message_id: 開示チャンネルに出したメッセージ。投稿が削除されたとき、その中身を消すために使う。
        """
        await self.db.execute(
            "UPDATE reveal_history SET status=?, detail=?, finished_at=?, reveal_message_id=? WHERE id=?",
            (status, detail, _now(), None if reveal_message_id is None else str(reveal_message_id), history_id))

    async def sent_messages(self, post_id: int) -> list[int | None]:
        """その投稿について、開示チャンネルに出したメッセージの ID を返します。

        Args:
            post_id: 投稿番号です。

        Returns:
            メッセージの ID です。記録がない古い開示(v3 より前)は None です。開示していなければ空です。
        """
        rows = await self.db.fetchall(
            "SELECT reveal_message_id FROM reveal_history WHERE post_id=? AND status='sent'", (post_id,))
        return [int(r["reveal_message_id"]) if r["reveal_message_id"] else None for r in rows]

    async def last_method(self, post_id: int) -> str:
        """その投稿の、直近の開示の方法を返します。記録がなければ 'reaction' です。"""
        row = await self.db.fetchone(
            "SELECT method FROM reveal_history WHERE post_id=? ORDER BY id DESC LIMIT 1", (post_id,))
        return row["method"] if row and row["method"] in ("reaction", "weekly") else "reaction"

    async def started(self) -> list[sqlite3.Row]:
        """終了が記録されていない履歴（起動時照合用）。"""
        return await self.db.fetchall("SELECT * FROM reveal_history WHERE status='started'")


# ---------------------------------------------------------------------------
class JobRepository:
    """scheduled_jobs。定期処理の冪等性と再開のための記録。"""

    def __init__(self, db: Database):
        self.db = db

    async def try_start(self, job_type: str, job_key: str) -> int | None:
        """ジョブを開始する。同じ (type, key) が既にあれば None（二重実行防止）。"""
        async with self.db.transaction() as tx:
            if await tx.fetchone(
                    "SELECT 1 FROM scheduled_jobs WHERE job_type=? AND job_key=?", (job_type, job_key)):
                return None
            res = await tx.execute(
                "INSERT INTO scheduled_jobs (job_type, job_key, status, started_at) VALUES (?,?,'running',?)",
                (job_type, job_key, _now()))
            return res.lastrowid

    async def retry_failed(self, job_type: str, job_key: str, min_age: float) -> int | None:
        """失敗したジョブを、終了から min_age 秒以上経っていれば再実行状態に戻す。

        Returns:
            再実行できる場合はジョブID。対象外なら None。
        """
        async with self.db.transaction() as tx:
            row = await tx.fetchone(
                "SELECT id, finished_at FROM scheduled_jobs WHERE job_type=? AND job_key=? AND status='failed'",
                (job_type, job_key))
            if row is None or (row["finished_at"] or 0) > _now() - min_age:
                return None
            await tx.execute("UPDATE scheduled_jobs SET status='running', started_at=?, finished_at=NULL WHERE id=?",
                             (_now(), row["id"]))
            return row["id"]

    async def record(self, job_type: str, job_key: str, status: str, result: str | None = None) -> bool:
        """開始せずに結果だけを記録する（取りこぼしの skipped など）。既存なら False。"""
        async with self.db.transaction() as tx:
            if await tx.fetchone(
                    "SELECT 1 FROM scheduled_jobs WHERE job_type=? AND job_key=?", (job_type, job_key)):
                return False
            await tx.execute(
                "INSERT INTO scheduled_jobs (job_type, job_key, status, result, started_at, finished_at)"
                " VALUES (?,?,?,?,?,?)", (job_type, job_key, status, result, _now(), _now()))
            return True

    async def set_selected(self, job_id: int, post_ids: "list[int] | dict") -> None:
        """抽選結果（または週次一覧の対象）を保存する。送信前に確定し、再開時はこの結果だけを使う。"""
        await self.db.execute("UPDATE scheduled_jobs SET selected_json=? WHERE id=?",
                              (json.dumps(post_ids), job_id))

    async def finish(self, job_id: int, status: str, result: str | None = None) -> None:
        """ジョブを終了状態にする。"""
        await self.db.execute(
            "UPDATE scheduled_jobs SET status=?, result=?, finished_at=? WHERE id=?",
            (status, result, _now(), job_id))

    async def running(self, job_type: str) -> list[sqlite3.Row]:
        """実行中のまま残っているジョブ（起動時の再開用）。"""
        return await self.db.fetchall(
            "SELECT * FROM scheduled_jobs WHERE job_type=? AND status='running'", (job_type,))

    async def previous_started_at(self, job_type: str, before_key: str) -> float | None:
        """指定キーより前に実行された（done/failed の）直近のジョブの開始時刻。無ければ None。

        skipped（停止で見送った週）は「実際の実行」ではないので数えない。
        """
        row = await self.db.fetchone(
            "SELECT started_at FROM scheduled_jobs WHERE job_type=? AND status IN ('done','failed')"
            " AND job_key<? ORDER BY job_key DESC LIMIT 1", (job_type, before_key))
        return float(row["started_at"]) if row else None

    async def set_progress(self, job_id: int, result: str) -> None:
        """実行中のジョブの途中経過（送信済みの宛先など、本文を含まない情報）を保存する。"""
        await self.db.execute("UPDATE scheduled_jobs SET result=? WHERE id=?", (result, job_id))

    async def get(self, job_type: str, job_key: str) -> sqlite3.Row | None:
        """ジョブ1件。"""
        return await self.db.fetchone(
            "SELECT * FROM scheduled_jobs WHERE job_type=? AND job_key=?", (job_type, job_key))


# ---------------------------------------------------------------------------
class NotificationRepository:
    """notification_queue。管理者向けDMの送信キュー。"""

    def __init__(self, db: Database):
        self.db = db

    async def enqueue(self, event_id: str, kind: str, recipient_id: int, title: str, body: str) -> bool:
        """キューに追加する。同じ (event_id, recipient) は重複として無視し False を返す。"""
        res = await self.db.execute(
            "INSERT OR IGNORE INTO notification_queue"
            " (event_id, kind, recipient_id, title, body, next_attempt_at, created_at)"
            " VALUES (?,?,?,?,?,?,?)",
            (event_id, kind, str(recipient_id), title, body, _now(), _now()))
        return res.rowcount == 1

    async def due(self, limit: int = 20) -> list[sqlite3.Row]:
        """送信時刻が来た未送信の通知。"""
        return await self.db.fetchall(
            "SELECT * FROM notification_queue WHERE status='pending' AND next_attempt_at <= ?"
            " ORDER BY id LIMIT ?", (_now(), limit))

    async def mark_sent(self, notif_id: int) -> None:
        """送信成功を記録する。"""
        await self.db.execute(
            "UPDATE notification_queue SET status='sent', attempts=attempts+1, last_attempt_at=?,"
            " last_error=NULL WHERE id=?", (_now(), notif_id))

    async def mark_retry(self, notif_id: int, delay: float, error: str, give_up: bool) -> None:
        """送信失敗を記録する。give_up なら failed、そうでなければ delay 秒後に再試行。"""
        await self.db.execute(
            "UPDATE notification_queue SET status=?, attempts=attempts+1, last_attempt_at=?,"
            " next_attempt_at=?, last_error=? WHERE id=?",
            ("failed" if give_up else "pending", _now(), _now() + delay, error[:200], notif_id))

    async def get(self, notif_id: int) -> sqlite3.Row | None:
        """通知1件。"""
        return await self.db.fetchone("SELECT * FROM notification_queue WHERE id=?", (notif_id,))

    async def all(self) -> list[sqlite3.Row]:
        """全通知（テスト・診断用）。"""
        return await self.db.fetchall("SELECT * FROM notification_queue ORDER BY id")


# ---------------------------------------------------------------------------
class ReportRepository:
    """reports。通報者IDは保存するが一覧には出さない。"""

    def __init__(self, db: Database):
        self.db = db

    async def create(self, post_id: int, reporter_id: int, reason: str) -> int:
        """通報を登録して通報IDを返す。"""
        res = await self.db.execute(
            "INSERT INTO reports (post_id, reporter_id, reason, created_at) VALUES (?,?,?,?)",
            (post_id, str(reporter_id), reason, _now()))
        assert res.lastrowid is not None
        return res.lastrowid

    async def exists(self, post_id: int, reporter_id: int) -> bool:
        """同じ人が同じ投稿を既に通報しているか。"""
        return await self.db.fetchone(
            "SELECT 1 FROM reports WHERE post_id=? AND reporter_id=?", (post_id, str(reporter_id))) is not None

    async def count_since(self, reporter_id: int, since: float) -> int:
        """指定時刻以降にその人が行った通報の件数。"""
        row = await self.db.fetchone(
            "SELECT COUNT(*) AS c FROM reports WHERE reporter_id=? AND created_at>=?", (str(reporter_id), since))
        return row["c"]

    async def list_open(self, limit: int = 25) -> list[sqlite3.Row]:
        """未対応の通報（通報者ID・投稿者IDは含めない列だけを返す）。"""
        return await self.db.fetchall(
            "SELECT id, post_id, reason, created_at FROM reports WHERE status='open'"
            " ORDER BY id LIMIT ?", (limit,))

    async def get(self, report_id: int) -> sqlite3.Row | None:
        """通報1件（reporter_id を含む。取り扱いは呼び出し側で制限する）。"""
        return await self.db.fetchone("SELECT * FROM reports WHERE id=?", (report_id,))

    async def resolve(self, report_id: int, status: str, handler_id: int, note: str | None) -> bool:
        """通報に対応済みを記録する。未対応でなければ False。"""
        res = await self.db.execute(
            "UPDATE reports SET status=?, handled_by=?, handled_at=?, note=? WHERE id=? AND status='open'",
            (status, str(handler_id), _now(), note, report_id))
        return res.rowcount == 1

    async def forget_expired_reporters(self, before_ts: float) -> int:
        """対応が終わり、保存期間を過ぎた通報から、通報者の ID を消します。消した件数を返します。"""
        res = await self.db.execute(
            "UPDATE reports SET reporter_id='' WHERE reporter_id != '' AND status != 'open' AND created_at < ?",
            (before_ts,))
        return res.rowcount

    async def forget_reporter(self, reporter_id: int) -> int:
        """その人が送った通報から、通報者の ID を消します(本人のデータの削除)。消した件数を返します。"""
        res = await self.db.execute("UPDATE reports SET reporter_id='' WHERE reporter_id=?", (str(reporter_id),))
        return res.rowcount


# ---------------------------------------------------------------------------
class ConsentRepository:
    """user_consents。開示への同意の記録です。一覧は、管理者にも見せません(投稿者の候補が分かるためです)。"""

    def __init__(self, db: Database):
        self.db = db

    async def get(self, user_id: int) -> sqlite3.Row | None:
        """その人の同意の記録を返します(取り消し済みも含みます)。"""
        return await self.db.fetchone("SELECT * FROM user_consents WHERE user_id=?", (str(user_id),))

    async def agree(self, user_id: int, terms_version: int, settings_rev: int, conditions: str) -> None:
        """同意を記録します。すでにあれば、新しい版で上書きし、取り消しを解きます。

        Args:
            user_id: 同意した人です。
            terms_version: Bot の規約の版です。
            settings_rev: 見せた設定の版です(settings_changes の最後の id)。
            conditions: 見せた条件の文です(同意した内容の記録として残します)。
        """
        await self.db.execute(
            """INSERT INTO user_consents (user_id, terms_version, settings_rev, conditions, agreed_at)
               VALUES (?,?,?,?,?)
               ON CONFLICT(user_id) DO UPDATE SET terms_version=excluded.terms_version,
               settings_rev=excluded.settings_rev, conditions=excluded.conditions,
               agreed_at=excluded.agreed_at, withdrawn_at=NULL""",
            (str(user_id), terms_version, settings_rev, conditions, _now()))

    async def withdraw(self, user_id: int) -> bool:
        """同意を取り消します。有効な同意があったときだけ True です。"""
        res = await self.db.execute(
            "UPDATE user_consents SET withdrawn_at=? WHERE user_id=? AND withdrawn_at IS NULL",
            (_now(), str(user_id)))
        return res.rowcount == 1

    async def delete(self, user_id: int) -> None:
        """同意の記録を消します(本人のデータの削除)。"""
        await self.db.execute("DELETE FROM user_consents WHERE user_id=?", (str(user_id),))

    async def forget_withdrawn(self, before_ts: float) -> int:
        """取り消してから保存期間を過ぎた記録を消します。消した件数を返します。"""
        res = await self.db.execute(
            "DELETE FROM user_consents WHERE withdrawn_at IS NOT NULL AND withdrawn_at < ?", (before_ts,))
        return res.rowcount


# ---------------------------------------------------------------------------
class SettingsChangeRepository:
    """settings_changes。投稿者に関わる設定の変更の記録です。最後の id を「設定の版」として使います。"""

    def __init__(self, db: Database):
        self.db = db

    async def add(self, item: str, label: str, before: str, after: str, actor_id: int | None) -> int:
        """変更を1件記録して、新しい版の番号を返します。

        Args:
            item: 項目の名前です(同じ項目の変更をまとめるために使います)。
            label: 利用者に見せる項目名です。
            before: 変更前の値です。
            after: 変更後の値です。
            actor_id: 変更した管理者です。Bot の起動時に見つけた変更は None です。
        """
        res = await self.db.execute(
            "INSERT INTO settings_changes (item, label, before_text, after_text, actor_id, created_at)"
            " VALUES (?,?,?,?,?,?)",
            (item, label, before, after, None if actor_id is None else str(actor_id), _now()))
        assert res.lastrowid is not None
        return res.lastrowid

    async def current_rev(self) -> int:
        """今の設定の版を返します。変更が1度もなければ 0 です。"""
        return (await self.db.fetchone("SELECT COALESCE(MAX(id), 0) AS r FROM settings_changes"))["r"]

    async def since(self, rev: int) -> list[sqlite3.Row]:
        """指定した版より後の変更を、古い順に返します(変更した人の ID は取り出しません)。"""
        return await self.db.fetchall(
            "SELECT id, item, label, before_text, after_text FROM settings_changes WHERE id > ? ORDER BY id", (rev,))


# ---------------------------------------------------------------------------
class RestrictionRepository:
    """post_restrictions。投稿の停止です。user_id は判定だけに使い、一覧には出しません。"""

    def __init__(self, db: Database):
        self.db = db

    async def add(self, post_id: int, user_id: int, reason: str, until: float, created_by: int) -> None:
        """停止を1件記録します。同じ人がすでに止められていても、区別せずに記録します。"""
        await self.db.execute(
            "INSERT INTO post_restrictions (post_id, user_id, reason, until, created_by, created_at)"
            " VALUES (?,?,?,?,?,?)", (post_id, str(user_id), reason, until, str(created_by), _now()))

    async def active_for(self, user_id: int) -> sqlite3.Row | None:
        """その人の有効な停止のうち、期限がいちばん遅いものを返します。なければ None です。"""
        return await self.db.fetchone(
            "SELECT reason, until FROM post_restrictions WHERE user_id=? AND lifted_at IS NULL AND until > ?"
            " ORDER BY until DESC LIMIT 1", (str(user_id), _now()))

    async def lift(self, post_id: int) -> bool:
        """投稿番号を指定した停止を解除します。解除したら True です。"""
        res = await self.db.execute(
            "UPDATE post_restrictions SET lifted_at=?, user_id=NULL"
            " WHERE post_id=? AND lifted_at IS NULL AND until > ?", (_now(), post_id, _now()))
        return res.rowcount > 0

    async def list_active(self) -> list[sqlite3.Row]:
        """有効な停止を返します(user_id は取り出しません)。"""
        return await self.db.fetchall(
            "SELECT post_id, reason, until FROM post_restrictions WHERE lifted_at IS NULL AND until > ?"
            " ORDER BY until", (_now(),))

    async def forget_finished(self) -> int:
        """終わった停止から、対象の人の ID を消します。消した件数を返します。"""
        res = await self.db.execute(
            "UPDATE post_restrictions SET user_id=NULL WHERE user_id IS NOT NULL AND until <= ?", (_now(),))
        return res.rowcount


# ---------------------------------------------------------------------------
class SupportRepository:
    """support_tickets（サポートの質問）と faq_entries（よくある質問）。

    asker_id（質問者）は、非公開の回答を DM で送るためだけに保持し、回答を送り終えたら NULL にする。
    """

    def __init__(self, db: Database):
        self.db = db

    async def create(self, asker_id: int, question: str) -> int | None:
        """質問を登録する。未回答の質問がすでにあれば（一意索引に反するので）None を返す。

        Args:
            asker_id: 質問者。
            question: 質問文。

        Returns:
            チケット番号。登録できなかったとき None。
        """
        try:
            res = await self.db.execute(
                "INSERT INTO support_tickets (asker_id, question, created_at) VALUES (?,?,?)",
                (str(asker_id), question, _now()))
        except sqlite3.IntegrityError:
            return None
        return res.lastrowid

    async def undelivered_for(self, asker_id: int) -> list[sqlite3.Row]:
        """その質問者へ、まだ届いていない回答を返します(DM を閉じている人が、Discord の中で受け取るためです)。"""
        return await self.db.fetchall(
            "SELECT ticket_no, question, answer FROM support_tickets"
            " WHERE status='answered' AND visibility='private' AND asker_id=? ORDER BY ticket_no", (str(asker_id),))

    async def forget_asker(self, asker_id: int) -> int:
        """その人の質問から、質問者の ID を消し、未回答のものは閉じます(本人のデータの削除)。件数を返します。"""
        res = await self.db.execute(
            "UPDATE support_tickets SET asker_id=NULL, status=CASE status WHEN 'open' THEN 'closed' ELSE status END"
            " WHERE asker_id=?", (str(asker_id),))
        return res.rowcount

    async def forget_expired_askers(self, before_ts: float) -> int:
        """保存期間を過ぎた質問から、質問者の ID を消します(未回答のものは閉じます)。件数を返します。"""
        res = await self.db.execute(
            "UPDATE support_tickets SET asker_id=NULL, status=CASE status WHEN 'open' THEN 'closed' ELSE status END"
            " WHERE asker_id IS NOT NULL AND created_at < ?", (before_ts,))
        return res.rowcount

    async def has_open(self, asker_id: int) -> bool:
        """その質問者の、未回答の質問があるか（利用者への案内の出し分け用。登録の判定は create の一意索引）。"""
        return await self.db.fetchone(
            "SELECT 1 FROM support_tickets WHERE asker_id=? AND status='open'", (str(asker_id),)) is not None

    async def get(self, ticket_no: int) -> sqlite3.Row | None:
        """チケット 1 件。"""
        return await self.db.fetchone("SELECT * FROM support_tickets WHERE ticket_no=?", (ticket_no,))

    async def list_open(self) -> list[sqlite3.Row]:
        """未回答のチケット（番号の昇順）。"""
        return await self.db.fetchall(
            "SELECT ticket_no, question, created_at FROM support_tickets WHERE status='open' ORDER BY ticket_no")

    async def list_undelivered(self) -> list[sqlite3.Row]:
        """回答済みだが、質問者へまだ届いていないチケット（質問者 ID は取り出さない）。"""
        return await self.db.fetchall(
            "SELECT ticket_no, question, visibility FROM support_tickets"
            " WHERE status='answered' AND asker_id IS NOT NULL ORDER BY ticket_no")

    async def claim_answer(self, ticket_no: int, answer: str, visibility: str,
                           public_question: str | None) -> bool:
        """未回答のチケットに、回答を付ける。先に付けた 1 人だけが True になる（条件付き更新）。"""
        res = await self.db.execute(
            "UPDATE support_tickets SET status='answered', answer=?, visibility=?, public_question=?,"
            " answered_at=? WHERE ticket_no=? AND status='open'",
            (answer, visibility, public_question, _now(), ticket_no))
        return res.rowcount == 1

    async def switch_to_public(self, ticket_no: int) -> bool:
        """届いていない回答を、全体公開に切り替える（質問者がまだ残っている回答済みのチケットだけ）。"""
        res = await self.db.execute(
            "UPDATE support_tickets SET visibility='public', public_question=COALESCE(public_question, question)"
            " WHERE ticket_no=? AND status='answered' AND asker_id IS NOT NULL", (ticket_no,))
        return res.rowcount == 1

    async def clear_asker(self, ticket_no: int) -> None:
        """質問者 ID を破棄する（回答を送り終えたとき）。"""
        await self.db.execute("UPDATE support_tickets SET asker_id=NULL WHERE ticket_no=?", (ticket_no,))

    async def close(self, ticket_no: int) -> bool:
        """回答せずに閉じる（未回答、または届いていない回答）。質問者 ID も破棄する。"""
        res = await self.db.execute(
            "UPDATE support_tickets SET status='closed', asker_id=NULL, answered_at=COALESCE(answered_at, ?)"
            " WHERE ticket_no=? AND (status='open' OR (status='answered' AND asker_id IS NOT NULL))",
            (_now(), ticket_no))
        return res.rowcount == 1

    async def add_faq(self, question: str, answer: str) -> int:
        """FAQ を追加する。"""
        res = await self.db.execute("INSERT INTO faq_entries (question, answer, created_at) VALUES (?,?,?)",
                                    (question, answer, _now()))
        return res.lastrowid

    async def list_faq(self) -> list[sqlite3.Row]:
        """FAQ の一覧（追加した順）。"""
        return await self.db.fetchall("SELECT id, question, answer FROM faq_entries ORDER BY id")

    async def remove_faq(self, faq_id: int) -> bool:
        """FAQ を削除する。"""
        res = await self.db.execute("DELETE FROM faq_entries WHERE id=?", (faq_id,))
        return res.rowcount == 1
