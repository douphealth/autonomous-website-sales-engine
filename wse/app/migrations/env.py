"""Alembic environment (async). The URL comes from the campaign app settings (``DATABASE_URL``).

Precedence: ``config.attributes["database_url"]`` (programmatic callers), then a non-empty
``sqlalchemy.url`` in the ini, then :func:`wse.app.settings.get_settings`. Set
``config.attributes["configure_logger"] = False`` to keep the caller's logging untouched, and
``config.attributes["target_metadata"]`` to autogenerate against other metadata (tests).

Autogenerate renders the app's column types as the plain SQLAlchemy types they store
(:func:`render_item`), so a generated revision runs without importing the models.
"""
from __future__ import annotations

import asyncio
from logging.config import fileConfig
from typing import Any, Literal

from alembic import context
from alembic.autogenerate.api import AutogenContext
from sqlalchemy import MetaData, pool
from sqlalchemy.engine import Connection, make_url
from sqlalchemy.ext.asyncio import create_async_engine

from wse.app.db import ensure_sqlite_dir
from wse.app.models import Base, StrEnumType, UTCDateTime
from wse.app.settings import get_settings

config = context.config

if config.config_file_name is not None and config.attributes.get("configure_logger", True):
    fileConfig(config.config_file_name, disable_existing_loggers=False)

_override = config.attributes.get("target_metadata")
target_metadata: MetaData = _override if isinstance(_override, MetaData) else Base.metadata


def render_item(type_: str, obj: Any, autogen_context: AutogenContext) -> str | Literal[False]:
    """Render :class:`StrEnumType` as ``sa.String`` and :class:`UTCDateTime` as ``sa.DateTime(timezone=True)``.

    Without this, autogenerate writes ``wse.app.models.StrEnumType(length=32)``, which needs an enum
    class argument and an import the revision does not have. Everything else renders as usual.
    """
    if type_ == "type":
        if isinstance(obj, StrEnumType):
            return f"sa.String(length={obj.length})"
        if isinstance(obj, UTCDateTime):
            return "sa.DateTime(timezone=True)"
    return False


def database_url() -> str:
    url = config.attributes.get("database_url") or config.get_main_option("sqlalchemy.url")
    return str(url) if url else get_settings().database_url


def _is_sqlite(url: str) -> bool:
    return make_url(url).get_backend_name() == "sqlite"


def run_migrations_offline() -> None:
    """Emit SQL for the target dialect without connecting (``alembic upgrade head --sql``)."""
    url = database_url()
    context.configure(
        url=url,
        target_metadata=target_metadata,
        literal_binds=True,
        dialect_opts={"paramstyle": "named"},
        render_as_batch=_is_sqlite(url),
        compare_type=True,
        render_item=render_item,
    )
    with context.begin_transaction():
        context.run_migrations()


def do_run_migrations(connection: Connection) -> None:
    context.configure(
        connection=connection,
        target_metadata=target_metadata,
        render_as_batch=connection.dialect.name == "sqlite",
        compare_type=True,
        render_item=render_item,
    )
    with context.begin_transaction():
        context.run_migrations()


async def run_async_migrations() -> None:
    url = database_url()
    ensure_sqlite_dir(url)
    engine = create_async_engine(url, poolclass=pool.NullPool)
    try:
        async with engine.connect() as connection:
            await connection.run_sync(do_run_migrations)
    finally:
        await engine.dispose()


def run_migrations_online() -> None:
    connection = config.attributes.get("connection")
    if connection is not None:  # a caller-provided sync connection (for example from run_sync)
        do_run_migrations(connection)
        return
    asyncio.run(run_async_migrations())


if context.is_offline_mode():
    run_migrations_offline()
else:
    run_migrations_online()
