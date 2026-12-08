"""Per-test isolation for the campaign app: a temp WSE_DATA_DIR and SQLite DATABASE_URL, no .env,
no inherited app variables, a fresh settings cache and disposed engines."""
from __future__ import annotations

import dataclasses
from collections.abc import AsyncIterator, Iterator
from pathlib import Path

import pytest
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker

from wse.app import db
from wse.app.settings import DOTENV_ENV, Settings, get_settings, reset_settings_cache

#: Every variable the app reads, so a developer's shell cannot leak into the tests.
APP_ENV_NAMES = frozenset({f.name.upper() for f in dataclasses.fields(Settings)} | {"WSE_DB", "WSE_SETTINGS"})


def sqlite_url(path: Path) -> str:
    return "sqlite+aiosqlite:///" + path.as_posix()


@pytest.fixture(autouse=True)
def app_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[Path]:
    """Isolated data dir (returned) with the app database inside it."""
    for name in APP_ENV_NAMES:
        monkeypatch.delenv(name, raising=False)
    data = tmp_path / "data"
    data.mkdir()
    monkeypatch.setenv("WSE_DATA_DIR", str(data))
    monkeypatch.setenv(DOTENV_ENV, "")
    monkeypatch.setenv("DATABASE_URL", sqlite_url(data / "app.sqlite3"))
    reset_settings_cache()
    yield data
    reset_settings_cache()


@pytest.fixture(autouse=True)
def _good_test_sites(request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch) -> None:
    """The test web server refuses https and its fixture pages are bare (no mobile viewport), so every first-party
    test site would audit as outdated. Tests written about a business that has a website mean a good one: the
    outdated-website path is off unless a test opts in with ``@pytest.mark.poor_sites``."""
    if request.node.get_closest_marker("poor_sites") is not None:
        return
    from wse.app import pipeline
    from wse.app.verify import service

    def off(limits: object) -> bool:
        return False

    monkeypatch.setattr(service, "poor_sites_from", off)
    monkeypatch.setattr(pipeline, "poor_sites_from", off)


@pytest.fixture(autouse=True)
async def _dispose_shared_engines() -> AsyncIterator[None]:
    yield
    await db.dispose_engines()


@pytest.fixture
def settings(app_env: Path) -> Settings:
    return get_settings()


@pytest.fixture
async def engine(settings: Settings) -> AsyncIterator[AsyncEngine]:
    eng = db.create_engine_for(settings)
    await db.init_models(eng)
    yield eng
    await eng.dispose()


@pytest.fixture
def session_factory(engine: AsyncEngine) -> async_sessionmaker[AsyncSession]:
    return db.session_factory(engine=engine)


@pytest.fixture
async def session(session_factory: async_sessionmaker[AsyncSession]) -> AsyncIterator[AsyncSession]:
    async with session_factory() as s:
        yield s
