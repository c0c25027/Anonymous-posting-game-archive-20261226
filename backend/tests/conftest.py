"""テスト共通フィクスチャ。Discord へは接続せず、フェイクで代替する。"""
from __future__ import annotations

import sys
import types
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]      # backend/
SRC = ROOT / "src"                              # アプリ本体（bot/・main.py・names.csv）
for _p in (ROOT, SRC):
    if str(_p) not in sys.path:
        sys.path.insert(0, str(_p))

from bot.config import Config  # noqa: E402
from bot.database import migrations  # noqa: E402
from bot.database.connection import Database  # noqa: E402
from bot.database import repositories as R  # noqa: E402


def make_config(tmp_path) -> Config:
    """テスト用設定（データは tmp_path 配下）。"""
    data = tmp_path / "data"
    return Config(
        token="dummy", post_channel_id=100, reveal_channel_id=200, owner_user_id=1,
        guild_id=555, data_dir=data, db_path=data / "post_data.db",
        backup_dir=data / "backups", media_tmp_dir=data / "media_tmp",
        health_file=data / "health", names_file=SRC / "names.csv",
        manual_file=ROOT.parent / "docs" / "user-manual.md", terms_file=ROOT.parent / "docs" / "terms.md",
        post_number_start=850, post_rate_count=0,
    )


@pytest.fixture
def config(tmp_path) -> Config:
    """テスト用設定。"""
    return make_config(tmp_path)


@pytest.fixture
async def db(config):
    """マイグレーション済みの空DB。"""
    migrations.migrate(config.db_path, config.backup_dir)
    database = Database(config.db_path)
    await database.open()
    await R.PostRepository(database).init_numbering(config.post_number_start)
    yield database
    await database.close()


@pytest.fixture
def repos(db):
    """各リポジトリをまとめた名前空間。"""
    return types.SimpleNamespace(
        db=db,
        settings=R.SettingsRepository(db), posts=R.PostRepository(db),
        admins=R.AdminRepository(db), audit=R.AuditRepository(db),
        history=R.RevealHistoryRepository(db), jobs=R.JobRepository(db),
        notifs=R.NotificationRepository(db), reports=R.ReportRepository(db),
        support=R.SupportRepository(db),
    )


async def make_app(config):
    """App（実DB・実サービス）を FakeClient で組み立てる。Discord へは接続しない。"""
    from bot.app import App
    from tests.fakes import FakeClient
    client = FakeClient()
    app = await App.create(config, client, lambda a: object())
    app.fake = client
    return app


def agree_automatically(app) -> None:
    """投稿する人が、すでに今の条件に同意している状態を再現する（同意そのものを調べないテスト用）。"""
    check, allocate = app.gate.check, app.repos.posts.allocate

    async def agree(user_id):
        """まだ同意していない、または設定変更の確認が必要なら、同意を記録する。"""
        state = await app.consent.state(user_id)
        if state.kind != "ok":
            assert await app.consent.agree(user_id, state.rev)

    async def check_after_agree(user_id):
        await agree(user_id)
        return await check(user_id)

    async def allocate_after_agree(author_id, *args, **kwargs):
        await agree(author_id)
        return await allocate(author_id, *args, **kwargs)
    app.gate.check, app.repos.posts.allocate = check_after_agree, allocate_after_agree


@pytest.fixture
async def strict_world(config):
    """同意していない人がいる、本番と同じ状態の App。"""
    app = await make_app(config)
    yield app
    await app.close()


@pytest.fixture
async def world(strict_world):
    """投稿する人が全員、同意済みの App。"""
    agree_automatically(strict_world)
    return strict_world
