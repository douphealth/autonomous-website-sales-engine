"""Async database access: engines, session factories and SQLite connection pragmas.

``DATABASE_URL`` selects the backend: ``postgresql+asyncpg://...`` in production, or
``sqlite+aiosqlite:///path`` (the default, under ``WSE_DATA_DIR``) for a single machine. SQLite
connections run in WAL mode with foreign keys enforced and a 30 s busy timeout, so concurrent
workers wait for each other instead of failing.
"""
from __future__ import annotations

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

from sqlalchemy import event
from sqlalchemy.engine import URL, make_url
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.orm import Session
from sqlalchemy.pool import StaticPool

from .settings import Settings, get_settings

SQLITE_BUSY_TIMEOUT_MS = 30_000
SQLITE_PRAGMAS = ("PRAGMA journal_mode=WAL", "PRAGMA foreign_keys=ON",
                  f"PRAGMA busy_timeout={SQLITE_BUSY_TIMEOUT_MS}")

_ENGINES: dict[str, AsyncEngine] = {}


def _is_memory(url: URL) -> bool:
    return url.database in (None, "", ":memory:") or "mode=memory" in str(url.query)


def ensure_sqlite_dir(url: str | URL) -> None:
    """Create the parent directory of a file-backed SQLite URL (no-op for other backends)."""
    parsed = make_url(url) if isinstance(url, str) else url
    if parsed.get_backend_name() == "sqlite" and not _is_memory(parsed) and parsed.database:
        Path(parsed.database).expanduser().parent.mkdir(parents=True, exist_ok=True)


def _sqlite_on_connect(dbapi_connection: Any, connection_record: Any) -> None:
    cursor = dbapi_connection.cursor()
    try:
        for pragma in SQLITE_PRAGMAS:
            cursor.execute(pragma)
    finally:
        cursor.close()


def create_engine_for(settings: Settings | None = None, *, url: str | None = None, **engine_kw: Any) -> AsyncEngine:
    """Create a new (uncached) async engine for ``url`` or ``settings.database_url``.

    SQLite gets the WAL/foreign-key/busy-timeout pragmas on every connection; an in-memory SQLite
    URL shares one connection so all sessions see the same database. Extra keyword arguments go
    to :func:`sqlalchemy.ext.asyncio.create_async_engine`.
    """
    target = make_url(url or (settings or get_settings()).database_url)
    kw: dict[str, Any] = dict(engine_kw)
    # Database errors never carry row values (business names, contacts, reply text) into a message or a log.
    kw.setdefault("hide_parameters", True)
    if target.get_backend_name() == "sqlite":
        connect_args = dict(kw.pop("connect_args", {}))
        connect_args.setdefault("timeout", SQLITE_BUSY_TIMEOUT_MS / 1000)
        if _is_memory(target):
            connect_args.setdefault("check_same_thread", False)
            kw.setdefault("poolclass", StaticPool)
        else:
            ensure_sqlite_dir(target)
        kw["connect_args"] = connect_args
    else:
        kw.setdefault("pool_pre_ping", True)
    engine = create_async_engine(target, **kw)
    if target.get_backend_name() == "sqlite":
        event.listen(engine.sync_engine, "connect", _sqlite_on_connect)
    return engine


def get_engine(settings: Settings | None = None) -> AsyncEngine:
    """The shared engine for the settings' ``DATABASE_URL`` (created on first use)."""
    url = (settings or get_settings()).database_url
    engine = _ENGINES.get(url)
    if engine is None:
        engine = _ENGINES[url] = create_engine_for(url=url)
    return engine


def session_factory(settings: Settings | None = None, *, engine: AsyncEngine | None = None
                    ) -> async_sessionmaker[AsyncSession]:
    """Session factory bound to ``engine`` or to the shared engine for ``settings``.

    Sessions do not expire objects on commit, so loaded attributes stay readable without I/O
    (lazy loads are not possible under asyncio).
    """
    return async_sessionmaker(engine or get_engine(settings), expire_on_commit=False, autoflush=True)


_WROTE = "wse_wrote"  # Session.info flag: this transaction has flushed writes


@event.listens_for(Session, "after_flush")
def _mark_written(session: Session, _context: Any) -> None:
    session.info[_WROTE] = True


@event.listens_for(Session, "after_commit")
@event.listens_for(Session, "after_rollback")
def _clear_written(session: Session) -> None:
    session.info.pop(_WROTE, None)


async def release_connection(session: AsyncSession) -> bool:
    """End a transaction that has only read, so its pooled connection is free while the caller waits on the
    network (a lead step's website checks, AI copy or email lookup). Objects stay loaded (expire_on_commit=False).

    Does nothing when the transaction has written, flushed or pending, so a step's writes always commit together.
    True when the connection was released."""
    sync = session.sync_session
    if not session.in_transaction() or sync.info.get(_WROTE) or sync.new or sync.dirty or sync.deleted:
        return False
    await session.commit()
    return True


@asynccontextmanager
async def get_session(settings: Settings | None = None) -> AsyncIterator[AsyncSession]:
    """``async with get_session() as session:`` - rolls back on error; the caller commits."""
    async with session_factory(settings)() as session:
        try:
            yield session
        except BaseException:
            await session.rollback()
            raise


async def init_models(engine: AsyncEngine) -> None:
    """Create every table that does not exist yet (development and tests; production uses Alembic)."""
    from .models import Base

    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)


async def dispose(engine: AsyncEngine) -> None:
    """Close an engine's pooled connections and drop it from the shared cache if it is there."""
    for url, cached in list(_ENGINES.items()):
        if cached is engine:
            del _ENGINES[url]
    await engine.dispose()


async def dispose_engines() -> None:
    """Dispose every shared engine created by :func:`get_engine` (shutdown and test teardown)."""
    engines = list(_ENGINES.values())
    _ENGINES.clear()
    for engine in engines:
        await engine.dispose()
