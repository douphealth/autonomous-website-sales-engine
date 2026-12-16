"""Per-test isolation for the campaign app: a temp WSE_DATA_DIR and SQLite DATABASE_URL, no .env,
no inherited app variables, a fresh settings cache and disposed engines."""
from __future__ import annotations

import contextvars
import dataclasses
import os
from collections.abc import AsyncIterator, Iterator
from pathlib import Path

import pytest
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker

from wse.app import db, release_gates, spend
from wse.app.settings import DOTENV_ENV, Settings, get_settings, reset_settings_cache

#: Every variable the app reads, so a developer's shell cannot leak into the tests.
APP_ENV_NAMES = frozenset({f.name.upper() for f in dataclasses.fields(Settings)} | {"WSE_DB", "WSE_SETTINGS"})


def sqlite_url(path: Path) -> str:
    return "sqlite+aiosqlite:///" + path.as_posix()


#: A real PostgreSQL database (``postgresql+asyncpg://...``) to run the suite against instead of a SQLite file per
#: test (CI's ``postgres`` job). Every test starts from an empty ``public`` schema. Never point it at data you keep.
POSTGRES_URL = os.environ.get("WSE_TEST_POSTGRES_URL", "").strip()
#: A real Redis for the queue tests marked ``redis`` (CI's ``postgres`` job); they are skipped without it.
REDIS_URL = os.environ.get("WSE_TEST_REDIS_URL", "").strip()


def pytest_collection_modifyitems(config: pytest.Config, items: list[pytest.Item]) -> None:
    for item in items:
        if POSTGRES_URL and item.get_closest_marker("sqlite_only") is not None:
            item.add_marker(pytest.mark.skip(reason="exercises the SQLite file itself"))
        if not REDIS_URL and item.get_closest_marker("redis") is not None:
            item.add_marker(pytest.mark.skip(reason="needs WSE_TEST_REDIS_URL"))


@pytest.fixture(autouse=True)
def app_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[Path]:
    """Isolated data dir (returned) with the app database inside it (or the test PostgreSQL database)."""
    for name in APP_ENV_NAMES:
        monkeypatch.delenv(name, raising=False)
    data = tmp_path / "data"
    data.mkdir()
    monkeypatch.setenv("WSE_DATA_DIR", str(data))
    monkeypatch.setenv(DOTENV_ENV, "")
    monkeypatch.setenv("DATABASE_URL", POSTGRES_URL or sqlite_url(data / "app.sqlite3"))
    # Unset means $0 (no paid call) in production; most tests drive stand-in paid providers, so they get a budget.
    # Tests of the caps set their own.
    monkeypatch.setenv("PAID_SPEND_CAP_USD_PER_DAY", "1000")
    reset_settings_cache()
    yield data
    reset_settings_cache()


@pytest.fixture(autouse=True)
async def _empty_postgres() -> None:
    """With WSE_TEST_POSTGRES_URL, drop every table before the test (create_all then builds a fresh schema)."""
    if not POSTGRES_URL:
        return
    eng = db.create_engine_for(url=POSTGRES_URL)
    try:
        async with eng.begin() as conn:
            await conn.execute(text("DROP SCHEMA IF EXISTS public CASCADE"))
            await conn.execute(text("CREATE SCHEMA public"))
    finally:
        await eng.dispose()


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


@pytest.fixture
def paid_scope(session_factory: async_sessionmaker[AsyncSession], monkeypatch: pytest.MonkeyPatch) -> spend.SpendScope:
    """An uncapped spend scope for tests that call a paid provider directly. Production code always opens one
    (wse.app.pipeline, api.routes.webhooks); without it ``spend.reserve`` refuses the call (fail closed)."""
    scope = spend.SpendScope(session_factory)
    monkeypatch.setattr(spend, "_SCOPE", contextvars.ContextVar("wse_spend_scope_test", default=scope))
    return scope


@pytest.fixture(autouse=True)
def _release_gates_met(request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch) -> None:
    """Most tests exercise live sending itself, not its evidence: treat the gates as met (and do no DNS lookups).
    Tests of the gates request ``real_release_gates``."""
    if "real_release_gates" in request.fixturenames:
        return

    async def met(*args: object, **kwargs: object) -> list[str]:
        return []
    monkeypatch.setattr(release_gates, "evidence_blockers", met)


@pytest.fixture
def real_release_gates() -> None:
    """Opt out of :func:`_release_gates_met`: the real evidence gates apply."""


@pytest.fixture(autouse=True)
def _fresh_verdicts(request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch) -> None:
    """Many tests send on a fixed far-future clock (inside the send window) while their leads were verified just
    now: treat verdicts as fresh. Tests of the stale-verdict hold request ``real_verdict_age``."""
    if "real_verdict_age" in request.fixturenames:
        return
    from datetime import timedelta

    from wse.app.outreach import orchestrator
    monkeypatch.setattr(orchestrator, "STALE_VERDICT_AFTER", timedelta(days=365_000))


@pytest.fixture
def real_verdict_age() -> None:
    """Opt out of :func:`_fresh_verdicts`: the 21-day stale-verdict hold applies."""
