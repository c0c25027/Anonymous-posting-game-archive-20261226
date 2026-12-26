"""運用CLI。移行の試走・DB検証・保存期間の試算・バックアップからの復旧を Bot 停止中に実行する。

    python -m bot.cli migrate --db data/post_data.db [--dry-run]
    python -m bot.cli verify  --db data/post_data.db
    python -m bot.cli retention --db data/post_data.db [--days 90]
    python -m bot.cli restore --backup data/backups/xxx.db --db data/post_data.db
"""
from __future__ import annotations

import argparse
import shutil
import sqlite3
import sys
import tempfile
import time
from pathlib import Path

from .database.migrations import (LATEST_VERSION, MigrationError, migrate, restore_backup,
                                  take_snapshot)


def _fmt(snap) -> str:
    """スナップショットを1行の要約にする。"""
    return (f"投稿 {snap.post_count}件 / 最大No.{snap.max_post_id} / 採番={snap.sequence} / "
            f"開示済み {snap.revealed} / 削除済み {snap.deleted}")


def cmd_migrate(args: argparse.Namespace) -> int:
    """マイグレーションを実行する。--dry-run なら一時コピーに対して試走し、元のDBは変更しない。"""
    db = Path(args.db)
    if not db.exists():
        print(f"DBが見つかりません: {db}")
        return 2
    backup_dir = Path(args.backup_dir) if args.backup_dir else db.parent / "backups"
    try:
        if args.dry_run:
            with tempfile.TemporaryDirectory() as tmp:
                copy = Path(tmp) / db.name
                shutil.copy2(db, copy)
                for suffix in ("-wal", "-shm"):  # WAL に未反映の書き込みがある場合に備えて併せてコピー
                    side = Path(str(db) + suffix)
                    if side.exists():
                        shutil.copy2(side, str(copy) + suffix)
                report = migrate(copy, Path(tmp) / "backups")
            print("【試走】元のDBは変更していません。")
        else:
            report = migrate(db, backup_dir)
    except MigrationError as e:
        print(f"移行に失敗しました: {e}")
        return 1
    print(f"スキーマ: v{report.from_version} → v{report.to_version}")
    print(f"移行前: {_fmt(report.before)}")
    print(f"移行後: {_fmt(report.after)}")
    if report.backup_path and not args.dry_run:
        print(f"事前バックアップ: {report.backup_path}")
    print("照合: 一致（件数・番号・採番・投稿者/メッセージIDのハッシュ・開示/削除状態）")
    return 0


def cmd_verify(args: argparse.Namespace) -> int:
    """DB の整合性（integrity_check・スキーマ版）と件数を表示する。"""
    db = Path(args.db)
    if not db.exists():
        print(f"DBが見つかりません: {db}")
        return 2
    try:
        con = sqlite3.connect(f"file:{db}?mode=ro", uri=True)
        try:
            integrity = con.execute("PRAGMA integrity_check").fetchone()[0]
            version = con.execute("PRAGMA user_version").fetchone()[0]
            snap = take_snapshot(con)
        finally:
            con.close()
    except sqlite3.DatabaseError as e:  # SQLite ファイルではない・破損している
        print(f"DBを読み込めません: {type(e).__name__}")
        return 1
    print(f"integrity_check: {integrity}")
    print(f"スキーマ: v{version}（最新 v{LATEST_VERSION}）")
    print(_fmt(snap))
    return 0 if integrity == "ok" and version == LATEST_VERSION else 1


def cmd_retention(args: argparse.Namespace) -> int:
    """保存期間を過ぎた投稿の件数を数えます。DB は変更しません。ID や投稿番号は表示しません。

    Args:
        args: `--db`(対象の DB)と `--days`(保存日数)です。移行の前の DB でも使えます。

    Returns:
        0: 数えられました / 1: 読み込めません / 2: ファイルがありません。
    """
    db = Path(args.db)
    if not db.exists():
        print(f"DBが見つかりません: {db}")
        return 2
    cutoff = time.time() - args.days * 86400
    try:
        con = sqlite3.connect(f"file:{db}?mode=ro", uri=True)
        try:
            total, old, unrevealed = con.execute(
                "SELECT COUNT(*), COALESCE(SUM(timestamp < ?), 0),"
                " COALESCE(SUM(timestamp < ? AND revealed=0 AND deleted=0), 0) FROM posts WHERE author_id != ''",
                (cutoff, cutoff)).fetchone()
        finally:
            con.close()
    except sqlite3.DatabaseError as e:
        print(f"DBを読み込めません: {type(e).__name__}")
        return 1
    print(f"投稿者の ID がある投稿: {total}件")
    print(f"{args.days}日を過ぎていて、ID の消去の対象になる投稿: {old}件")
    print(f"  うち、まだ開示も削除もされていない投稿: {unrevealed}件(消去の後は、開示も本人による削除もできません)")
    return 0


def cmd_restore(args: argparse.Namespace) -> int:
    """バックアップからDBを復旧する。現在のDBは `.broken-<日時>` へ退避する（削除しない）。"""
    backup, db = Path(args.backup), Path(args.db)
    if not backup.exists():
        print(f"バックアップが見つかりません: {backup}")
        return 2
    try:
        con = sqlite3.connect(f"file:{backup}?mode=ro", uri=True)
        try:
            ok = con.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
        finally:
            con.close()
    except sqlite3.DatabaseError:  # SQLite ファイルではない・破損している
        ok = False
    if not ok:
        print("バックアップの整合性チェックに失敗したため復旧を中止しました。")
        return 1
    restore_backup(backup, db)
    print(f"復旧しました: {backup.name} → {db}（旧DBは .broken-* として退避済み）")
    return 0


def main(argv: list[str] | None = None) -> int:
    """CLI のエントリポイント。

    Args:
        argv: 引数（省略時は sys.argv）。

    Returns:
        終了コード（0=成功）。
    """
    parser = argparse.ArgumentParser(prog="python -m bot.cli", description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = parser.add_subparsers(dest="cmd", required=True)
    m = sub.add_parser("migrate", help="DBを最新スキーマへ移行する")
    m.add_argument("--db", required=True)
    m.add_argument("--backup-dir")
    m.add_argument("--dry-run", action="store_true", help="一時コピーで試走し、元のDBは変更しない")
    m.set_defaults(fn=cmd_migrate)
    v = sub.add_parser("verify", help="DBの整合性と件数を確認する")
    v.add_argument("--db", required=True)
    v.set_defaults(fn=cmd_verify)
    t = sub.add_parser("retention", help="保存期間を過ぎた投稿の件数を数える(DB は変更しない)")
    t.add_argument("--db", required=True)
    t.add_argument("--days", type=int, default=90)
    t.set_defaults(fn=cmd_retention)
    r = sub.add_parser("restore", help="バックアップから復旧する（Bot停止中に実行）")
    r.add_argument("--backup", required=True)
    r.add_argument("--db", required=True)
    r.set_defaults(fn=cmd_restore)
    args = parser.parse_args(argv)
    return args.fn(args)


if __name__ == "__main__":
    sys.exit(main())
