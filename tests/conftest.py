"""测试夹具：临时数据目录 + 迁移后的内存 SQLite。

`epub_builder` 用于封面等需要在临时目录构造 EPUB 的测试：仓库不跟踪书籍二进制，
测试样本在运行时由 `tests.epub_samples` 生成。
"""

import pytest
import sqlalchemy as sa
from alembic import command
from alembic.config import Config
from fastapi.testclient import TestClient

from app.config import PROJECT_ROOT, get_settings
from app.repository import db as repo_db
from tests.epub_samples import EpubBuilder


def _alembic_config(url: str) -> Config:
    cfg = Config(str(PROJECT_ROOT / "alembic.ini"))
    cfg.set_main_option("script_location", str(PROJECT_ROOT / "migrations"))
    cfg.set_main_option("sqlalchemy.url", url)
    return cfg


@pytest.fixture
def tmp_data_dir(tmp_path, monkeypatch):
    monkeypatch.setenv("APP_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("APP_DATABASE_URL", f"sqlite:///{tmp_path / 'test.db'}")
    get_settings.cache_clear()
    repo_db.reset_engine()
    yield tmp_path
    repo_db.reset_engine()
    get_settings.cache_clear()


@pytest.fixture
def migrated_engine(tmp_data_dir):
    """按 migrations 建库，而不是 metadata.create_all，保证迁移脚本本身被测试。"""
    url = get_settings().database_url
    command.upgrade(_alembic_config(url), "head")
    engine = repo_db.create_db_engine(url)
    yield engine
    engine.dispose()


@pytest.fixture
def session(migrated_engine):
    session_factory = sa.orm.sessionmaker(bind=migrated_engine, expire_on_commit=False)  # noqa: N806
    s = session_factory()
    try:
        yield s
    finally:
        s.close()


@pytest.fixture
def client(tmp_data_dir):
    from app.main import create_app

    with TestClient(create_app()) as c:
        yield c


@pytest.fixture
def epub_builder(tmp_path):
    return EpubBuilder(tmp_path)
