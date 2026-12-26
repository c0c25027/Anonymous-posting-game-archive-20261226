"""番号付きマイグレーション。既存DBは事前バックアップ→1トランザクション適用→照合する。"""
from __future__ import annotations

import datetime
import hashlib
import logging
import shutil
import sqlite3
from dataclasses import dataclass, field
from pathlib import Path

from ..config import MIN_REACTION_THRESHOLD

log = logging.getLogger(__name__)


class MigrationError(Exception):
    """マイグレーション（バックアップ・適用・照合）に失敗したとき。"""


# ---------------------------------------------------------------------------
# 0001: 旧版ベースライン（旧版のテーブルを互換のまま拡張し、新テーブルを追加）
# ---------------------------------------------------------------------------

_V1_TABLES = (
    """CREATE TABLE IF NOT EXISTS posts (
        post_id    INTEGER PRIMARY KEY AUTOINCREMENT,
        message_id TEXT    UNIQUE NOT NULL,
        author_id  TEXT    NOT NULL,
        timestamp  REAL    NOT NULL,
        revealed   INTEGER NOT NULL DEFAULT 0,
        deleted    INTEGER NOT NULL DEFAULT 0
    )""",
    """CREATE TABLE IF NOT EXISTS system_state (
        key   TEXT PRIMARY KEY,
        value TEXT NOT NULL
    )""",
)

_ADD_COLUMNS = {
    "posts": (
        ("anon_name", "TEXT"),
        ("state", "INTEGER NOT NULL DEFAULT 1"),
        ("revealed_at", "REAL"),
        ("deleted_at", "REAL"),
    ),
    "system_state": (
        ("updated_at", "REAL"),
        ("updated_by", "TEXT"),
    ),
}

_NEW_TABLES = (
    """CREATE TABLE IF NOT EXISTS admins (
        user_id TEXT PRIMARY KEY,
        role TEXT NOT NULL CHECK (role IN ('owner','admin')),
        added_by TEXT NOT NULL,
        added_at REAL NOT NULL,
        notify_critical INTEGER NOT NULL DEFAULT 1,
        notify_optional INTEGER NOT NULL DEFAULT 0
    )""",
    """CREATE TABLE IF NOT EXISTS post_media (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        post_id INTEGER NOT NULL REFERENCES posts(post_id) ON DELETE CASCADE,
        filename TEXT NOT NULL,
        content_type TEXT NOT NULL,
        kind TEXT NOT NULL CHECK (kind IN ('image','audio','video')),
        size INTEGER NOT NULL,
        attachment_id TEXT,
        created_at REAL NOT NULL
    )""",
    """CREATE TABLE IF NOT EXISTS media_sessions (
        token TEXT PRIMARY KEY,
        user_id TEXT NOT NULL,
        guild_id TEXT NOT NULL,
        status TEXT NOT NULL CHECK (status IN ('awaiting','ready','done','cancelled','expired')),
        files_json TEXT NOT NULL DEFAULT '[]',
        created_at REAL NOT NULL,
        expires_at REAL NOT NULL
    )""",
    """CREATE TABLE IF NOT EXISTS reveal_history (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        post_id INTEGER NOT NULL REFERENCES posts(post_id) ON DELETE CASCADE,
        method TEXT NOT NULL CHECK (method IN ('reaction','weekly','force','report')),
        actor_id TEXT,
        status TEXT NOT NULL CHECK (status IN ('started','sent','failed')),
        detail TEXT,
        created_at REAL NOT NULL,
        finished_at REAL
    )""",
    """CREATE TABLE IF NOT EXISTS reports (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        post_id INTEGER NOT NULL REFERENCES posts(post_id) ON DELETE CASCADE,
        reporter_id TEXT NOT NULL,
        reason TEXT NOT NULL,
        status TEXT NOT NULL DEFAULT 'open' CHECK (status IN ('open','dismissed','resolved')),
        handled_by TEXT,
        handled_at REAL,
        note TEXT,
        created_at REAL NOT NULL
    )""",
    """CREATE TABLE IF NOT EXISTS audit_logs (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        actor_id TEXT,
        action TEXT NOT NULL,
        target TEXT,
        result TEXT NOT NULL CHECK (result IN ('ok','denied','error')),
        detail TEXT,
        created_at REAL NOT NULL
    )""",
    """CREATE TABLE IF NOT EXISTS notification_queue (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        event_id TEXT NOT NULL,
        kind TEXT NOT NULL CHECK (kind IN ('critical','optional')),
        recipient_id TEXT NOT NULL,
        title TEXT NOT NULL,
        body TEXT NOT NULL,
        status TEXT NOT NULL DEFAULT 'pending' CHECK (status IN ('pending','sent','failed')),
        attempts INTEGER NOT NULL DEFAULT 0,
        next_attempt_at REAL NOT NULL,
        last_attempt_at REAL,
        last_error TEXT,
        created_at REAL NOT NULL,
        UNIQUE (event_id, recipient_id)
    )""",
    """CREATE TABLE IF NOT EXISTS scheduled_jobs (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        job_type TEXT NOT NULL,
        job_key TEXT NOT NULL,
        status TEXT NOT NULL CHECK (status IN ('running','done','failed','skipped')),
        selected_json TEXT,
        result TEXT,
        started_at REAL NOT NULL,
        finished_at REAL,
        UNIQUE (job_type, job_key)
    )""",
    """CREATE TABLE IF NOT EXISTS schema_migrations (
        version INTEGER PRIMARY KEY,
        name TEXT NOT NULL,
        applied_at REAL NOT NULL
    )""",
    "CREATE INDEX IF NOT EXISTS idx_posts_lottery ON posts(revealed, deleted, timestamp)",
    "CREATE INDEX IF NOT EXISTS idx_reports_status ON reports(status)",
    "CREATE INDEX IF NOT EXISTS idx_notif_due ON notification_queue(status, next_attempt_at)",
    "CREATE INDEX IF NOT EXISTS idx_audit_created ON audit_logs(created_at)",
)


def _table_exists(con: sqlite3.Connection, name: str) -> bool:
    return con.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (name,)
    ).fetchone() is not None


def _columns(con: sqlite3.Connection, table: str) -> set[str]:
    return {r[1] for r in con.execute(f"PRAGMA table_info({table})")}  # table は内部定数


def _migration_0001(con: sqlite3.Connection) -> None:
    """v1 互換の拡張と新テーブルの追加。既存データ・既存列には触れない。"""
    existed = _table_exists(con, "posts")
    for ddl in _V1_TABLES:
        con.execute(ddl)
    for table, cols in _ADD_COLUMNS.items():
        have = _columns(con, table)
        for name, decl in cols:
            if name not in have:
                con.execute(f"ALTER TABLE {table} ADD COLUMN {name} {decl}")
    for ddl in _NEW_TABLES:
        con.execute(ddl)
    if existed:
        # 既存DB: 採番は既に初期化済み。旧版が 850 へ再初期化しないようフラグを立てる。
        con.execute(
            "INSERT OR IGNORE INTO system_state (key, value) VALUES ('numbering_initialized', '1')"
        )


def _migration_0002(con: sqlite3.Connection) -> None:
    """週次の投稿一覧の宛先設定（admins.notify_digest、既定は ON）を追加する。既存の列・データには触れない。"""
    if "notify_digest" not in _columns(con, "admins"):
        con.execute("ALTER TABLE admins ADD COLUMN notify_digest INTEGER NOT NULL DEFAULT 1")


_SUPPORT_TABLES = (
    # サポートの質問。asker_id は、非公開の回答を送るためだけに保存し、回答の送信を終えたら NULL にする。
    # 質問文・回答は、投稿の本文とは別の種類のデータとして保存する。posts には触れない。
    """CREATE TABLE IF NOT EXISTS support_tickets (
        ticket_no INTEGER PRIMARY KEY AUTOINCREMENT,
        asker_id TEXT,
        question TEXT NOT NULL,
        status TEXT NOT NULL DEFAULT 'open' CHECK (status IN ('open','answered','closed')),
        visibility TEXT CHECK (visibility IN ('private','public')),
        answer TEXT,
        public_question TEXT,
        created_at REAL NOT NULL,
        answered_at REAL
    )""",
    # 未回答は 1 人 1 件。判定と登録を、同じ 1 文（一意索引）で行い、二重送信の競合を防ぐ
    """CREATE UNIQUE INDEX IF NOT EXISTS idx_support_one_open
       ON support_tickets(asker_id) WHERE status='open' AND asker_id IS NOT NULL""",
    """CREATE TABLE IF NOT EXISTS faq_entries (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        question TEXT NOT NULL,
        answer TEXT NOT NULL,
        created_at REAL NOT NULL
    )""",
)


def _migration_0003(con: sqlite3.Connection) -> None:
    """サポートの質問（support_tickets）と FAQ（faq_entries）を追加する。既存のテーブルには触れない。"""
    for ddl in _SUPPORT_TABLES:
        con.execute(ddl)


_V3_TABLES = (
    # 開示への同意です。同意した内容(conditions)を、同意の記録として残します。withdrawn_at があれば取り消し済みです。
    """CREATE TABLE IF NOT EXISTS user_consents (
        user_id TEXT PRIMARY KEY,
        terms_version INTEGER NOT NULL,
        settings_rev INTEGER NOT NULL,
        conditions TEXT NOT NULL,
        agreed_at REAL NOT NULL,
        withdrawn_at REAL
    )""",
    # 投稿者に関わる設定の変更です。最後の id を「設定の版」として使い、次の投稿の前に変更点を見せます。
    """CREATE TABLE IF NOT EXISTS settings_changes (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        item TEXT NOT NULL,
        label TEXT NOT NULL,
        before_text TEXT NOT NULL,
        after_text TEXT NOT NULL,
        actor_id TEXT,
        created_at REAL NOT NULL
    )""",
    # 投稿の停止です。管理者には post_id だけを見せ、user_id は判定だけに使います。終わったら user_id を消します。
    # post_id は、/reset_count で番号が振り直されたら NULL にします(停止そのものは期限まで続きます)。
    """CREATE TABLE IF NOT EXISTS post_restrictions (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        post_id INTEGER,
        user_id TEXT,
        reason TEXT NOT NULL,
        until REAL NOT NULL,
        created_by TEXT NOT NULL,
        created_at REAL NOT NULL,
        lifted_at REAL
    )""",
    "CREATE INDEX IF NOT EXISTS idx_restrictions_user ON post_restrictions(user_id, until)",
    "CREATE INDEX IF NOT EXISTS idx_posts_author ON posts(author_id)",
)


def _migration_0004(con: sqlite3.Connection) -> None:
    """同意・設定の版・投稿の停止・投稿ごとの開示の条件を追加します(v3)。

    - 既存の投稿には、移行した時点の設定を「投稿したときの条件」として入れます。
    - 添付の元のファイル名と、使わなくなった DM の受付記録(投稿者 ID・時刻・ファイル名)を消します。
    - posts の旧版からの列と system_state には触れません(移行の前後の照合で確かめます)。
    """
    have = _columns(con, "posts")
    for name, decl in (("reveal_threshold", "INTEGER"), ("weekly_ok", "INTEGER NOT NULL DEFAULT 1")):
        if name not in have:
            con.execute(f"ALTER TABLE posts ADD COLUMN {name} {decl}")
    if "reveal_message_id" not in _columns(con, "reveal_history"):
        con.execute("ALTER TABLE reveal_history ADD COLUMN reveal_message_id TEXT")
    for ddl in _V3_TABLES:
        con.execute(ddl)
    state = dict(con.execute("SELECT key, value FROM system_state WHERE key IN"
                             " ('reaction_threshold', 'weekly_reveal_enabled')").fetchall())
    try:
        threshold = max(MIN_REACTION_THRESHOLD, int(state.get("reaction_threshold", "9")))
    except ValueError:
        threshold = 9
    con.execute("UPDATE posts SET reveal_threshold=?, weekly_ok=?",
                (threshold, 1 if state.get("weekly_reveal_enabled") == "1" else 0))
    for row_id, kind, filename in con.execute("SELECT id, kind, filename FROM post_media").fetchall():
        ext = filename.rsplit(".", 1)[-1].lower() if "." in filename else ""
        con.execute("UPDATE post_media SET filename=? WHERE id=?",
                    (f"{kind}.{ext}" if ext.isalnum() and len(ext) <= 5 else kind, row_id))
    con.execute("DELETE FROM media_sessions")


MIGRATIONS = (
    (1, "v2_baseline", _migration_0001),
    (2, "weekly_digest_opt", _migration_0002),
    (3, "support_and_faq", _migration_0003),
    (4, "consent_and_retention", _migration_0004),
)
LATEST_VERSION = MIGRATIONS[-1][0]


# ---------------------------------------------------------------------------
# スナップショット（移行前後の照合）
# ---------------------------------------------------------------------------

@dataclass
class Snapshot:
    """移行前後で変わってはならない値の集合。"""

    post_count: int = 0
    max_post_id: int = 0
    sequence: int | None = None
    posts_hash: str = ""
    state_hash: str = ""
    revealed: int = 0
    deleted: int = 0
    extra: dict = field(default_factory=dict)


def take_snapshot(con: sqlite3.Connection) -> Snapshot:
    """posts・system_state の旧版列に対する照合用スナップショットを取る。

    Args:
        con: 開いている接続。

    Returns:
        件数・最大番号・採番・内容ハッシュなど。テーブルが無ければ空のスナップショット。
    """
    snap = Snapshot()
    if not _table_exists(con, "posts"):
        return snap
    row = con.execute(
        "SELECT COUNT(*), COALESCE(MAX(post_id),0), COALESCE(SUM(revealed),0),"
        " COALESCE(SUM(deleted),0) FROM posts"
    ).fetchone()
    snap.post_count, snap.max_post_id, snap.revealed, snap.deleted = row
    if _table_exists(con, "sqlite_sequence"):
        seq = con.execute("SELECT seq FROM sqlite_sequence WHERE name='posts'").fetchone()
        snap.sequence = seq[0] if seq else None
    h = hashlib.sha256()
    for r in con.execute(
        "SELECT post_id, message_id, author_id, timestamp, revealed, deleted FROM posts ORDER BY post_id"
    ):
        h.update(repr(tuple(r)).encode())
    snap.posts_hash = h.hexdigest()
    h = hashlib.sha256()
    if _table_exists(con, "system_state"):
        for r in con.execute("SELECT key, value FROM system_state WHERE key != 'numbering_initialized' ORDER BY key"):
            h.update(repr(tuple(r)).encode())
    snap.state_hash = h.hexdigest()
    return snap


# ---------------------------------------------------------------------------
# バックアップ（SQLite backup API。WAL を考慮し、ファイルコピーはしない）
# ---------------------------------------------------------------------------

def backup_sqlite(src_path: str | Path, dest_path: str | Path) -> None:
    """一貫性のあるバックアップを作り、コピー先の integrity_check を確認する。

    Args:
        src_path: バックアップ元DB。
        dest_path: 作成先ファイル（上書きしない。既存なら例外）。

    Raises:
        MigrationError: コピー先が既にある／integrity_check が ok でない場合。
    """
    dest = Path(dest_path)
    dest.parent.mkdir(parents=True, exist_ok=True)
    if dest.exists():
        raise MigrationError(f"バックアップ先が既に存在します: {dest.name}")
    src = sqlite3.connect(str(src_path))
    try:
        dst = sqlite3.connect(str(dest))
        try:
            src.backup(dst)
            result = dst.execute("PRAGMA integrity_check").fetchone()[0]
        finally:
            dst.close()
    finally:
        src.close()
    if result != "ok":
        dest.unlink(missing_ok=True)
        raise MigrationError("バックアップの整合性チェックに失敗しました")


def _stamp() -> str:
    return datetime.datetime.now().strftime("%Y%m%d-%H%M%S-%f")


# ---------------------------------------------------------------------------
# 実行
# ---------------------------------------------------------------------------

@dataclass
class MigrationReport:
    """マイグレーション結果。"""

    from_version: int
    to_version: int
    backup_path: Path | None
    before: Snapshot
    after: Snapshot


def migrate(db_path: str | Path, backup_dir: str | Path) -> MigrationReport:
    """DB を最新スキーマへ移行する（同期処理。起動時に to_thread で呼ぶ）。

    既存DBは (1) 事前バックアップ＋integrity_check (2) 移行前スナップショット
    (3) 全DDLを1トランザクションで適用 (4) 移行後に照合 の順で処理する。
    失敗時はロールバックされ、バックアップから戻せる。

    Args:
        db_path: DBファイルのパス（無ければ新規作成）。
        backup_dir: 事前バックアップの保存先。

    Returns:
        移行結果。すでに最新なら from_version == to_version。

    Raises:
        MigrationError: バックアップ失敗・適用失敗・照合不一致のとき。
    """
    db_path = Path(db_path)
    db_path.parent.mkdir(parents=True, exist_ok=True)
    fresh = not db_path.exists()
    probe = sqlite3.connect(str(db_path), isolation_level=None)
    try:
        current = probe.execute("PRAGMA user_version").fetchone()[0]
        before = take_snapshot(probe)
    finally:
        probe.close()
    if current >= LATEST_VERSION:
        return MigrationReport(current, current, None, before, before)

    backup_path: Path | None = None
    if not fresh:
        check = sqlite3.connect(str(db_path))
        try:
            existing = _table_exists(check, "posts")
        finally:
            check.close()
        if existing:
            backup_path = Path(backup_dir) / f"pre-migration-v{current}-to-v{LATEST_VERSION}-{_stamp()}.db"
            backup_sqlite(db_path, backup_path)
            log.info("pre-migration backup created: %s", backup_path.name)

    con = sqlite3.connect(str(db_path), isolation_level=None)
    try:
        con.execute("PRAGMA foreign_keys=ON")
        con.execute("BEGIN IMMEDIATE")
        try:
            for version, name, fn in MIGRATIONS:
                if version <= current:
                    continue
                fn(con)
                con.execute(
                    "INSERT OR REPLACE INTO schema_migrations (version, name, applied_at)"
                    " VALUES (?,?,?)", (version, name, datetime.datetime.now().timestamp()),
                )
            con.execute(f"PRAGMA user_version = {int(LATEST_VERSION)}")
            after = take_snapshot(con)
            _verify(before, after)
            con.execute("COMMIT")
        except BaseException:
            con.execute("ROLLBACK")
            raise
    except MigrationError:
        raise
    except Exception as e:
        raise MigrationError(f"マイグレーションに失敗しました（{type(e).__name__}）。"
                             f"バックアップ: {backup_path.name if backup_path else 'なし(新規DB)'}") from e
    finally:
        con.close()
    return MigrationReport(current, LATEST_VERSION, backup_path, before, after)


def _verify(before: Snapshot, after: Snapshot) -> None:
    """移行前後のスナップショットを照合する。差異があれば MigrationError。"""
    if before.post_count == 0 and before.posts_hash == "":
        return  # 新規DB
    for attr in ("post_count", "max_post_id", "sequence", "posts_hash", "state_hash", "revealed", "deleted"):
        if getattr(before, attr) != getattr(after, attr):
            raise MigrationError(f"移行後の照合で不一致: {attr}")


def restore_backup(backup_path: str | Path, db_path: str | Path) -> None:
    """バックアップからDBを復旧する（Bot停止中に実行すること）。

    現在のDBとWAL/SHMは `.broken-<日時>` へ退避してから置き換える（削除しない）。

    Args:
        backup_path: 復旧元のバックアップ。
        db_path: 復旧先のDBパス。
    """
    db_path = Path(db_path)
    stamp = _stamp()
    for suffix in ("", "-wal", "-shm"):
        p = Path(str(db_path) + suffix)
        if p.exists():
            shutil.move(str(p), str(p) + f".broken-{stamp}")
    shutil.copy2(str(backup_path), str(db_path))
