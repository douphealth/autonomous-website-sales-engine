"""Daily SQLite backups of the campaign app database.

A backup is a consistent copy made with SQLite's online backup API (``sqlite3.Connection.backup``, safe while the
app writes; WAL included), run in a worker thread so the event loop never blocks. Files go to
``<data dir>/backups/app-YYYYmmdd-HHMMSS-<random>.sqlite3`` (owner-only directory) and the newest
:data:`KEEP` are kept. The scheduler makes one a day (:func:`maybe_daily_backup`, claimed with a compare-and-set
on the ``backups`` state row so two processes never both run it); ``POST /api/system/backup`` makes one now.
PostgreSQL is skipped with a clear status: back it up with ``pg_dump`` or the host's snapshots.

The encryption key for dashboard secrets (``<data dir>/secret.key``) is not inside the database: keep a copy of it
with the backups (or set SECRET_KEY), or the saved secrets cannot be read after a restore.
"""
from __future__ import annotations

import asyncio
import contextlib
import logging
import re
import secrets
import sqlite3
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from sqlalchemy import update
from sqlalchemy.engine import make_url
from sqlalchemy.exc import DBAPIError, IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from .. import config as engine_config
from .. import privacy
from .alerts import Alert, notify, record_error
from .models import AppEvent, SystemState, utcnow
from .settings import Settings

log = logging.getLogger("wse.app.backups")

KEEP = 14
BACKUP_DIR = "backups"
STATE_KEY = "backups"
#: A daily backup is due when the last one (or the last failed attempt) is older than this.
EVERY = timedelta(hours=24)
#: A failed attempt is retried after this long, not on every scheduler tick.
RETRY_AFTER = timedelta(hours=1)
_NAME = re.compile(r"^app-\d{8}-\d{6}-[0-9a-f]{6}\.sqlite3$")
#: Daily backups and the safety copies a restore keeps (restoring one undoes that restore).
_RESTORABLE = re.compile(r"^(?:app|pre-restore)-\d{8}-\d{6}-[0-9a-f]{6}\.sqlite3$")
POSTGRES_NOTE = ("Automatic backups cover the built-in SQLite database only; back up PostgreSQL with pg_dump or your "
                 "host's snapshots.")


@dataclass(frozen=True, slots=True)
class BackupResult:
    ok: bool
    file: str | None = None
    size_bytes: int | None = None
    error: str | None = None


def sqlite_path(settings: Settings) -> Path | None:
    """The database file of a file-backed SQLite URL, else None (PostgreSQL, in-memory)."""
    if not settings.is_sqlite:
        return None
    try:
        url = make_url(settings.database_url)
    except Exception:
        return None
    if url.database in (None, "", ":memory:") or "mode=memory" in str(url.query):
        return None
    return Path(url.database).expanduser()


def backup_dir(data_dir: Path | None = None) -> Path:
    return Path(data_dir or engine_config.data_dir()) / BACKUP_DIR


def list_backups(data_dir: Path | None = None) -> list[Path]:
    """Backup files, oldest first (names sort by time)."""
    folder = backup_dir(data_dir)
    if not folder.is_dir():
        return []
    return sorted(p for p in folder.iterdir() if p.is_file() and _NAME.match(p.name))


def _copy(source: Path, folder: Path, name: str, keep: int) -> int:
    """Back ``source`` up to ``folder/name`` (written as a temp file, then renamed) and prune to ``keep`` files.
    Runs in a worker thread. Returns the size in bytes."""
    privacy.private_dir(folder)
    final = folder / name
    tmp = folder / (name + ".part")
    src = sqlite3.connect(str(source), timeout=30)
    try:
        dst = sqlite3.connect(str(tmp))
        try:
            src.backup(dst)
        finally:
            dst.close()
    finally:
        src.close()
    tmp.replace(final)
    for old in sorted(p for p in folder.iterdir() if p.is_file() and _NAME.match(p.name))[:-keep]:
        with contextlib.suppress(OSError):
            old.unlink()
    return final.stat().st_size


async def backup_now(settings: Settings, *, data_dir: Path | None = None, now: datetime | None = None,
                     keep: int = KEEP) -> BackupResult:
    """Make one backup now (never raises; ``error`` is safe to show)."""
    source = sqlite_path(settings)
    if source is None:
        return BackupResult(ok=False, error=POSTGRES_NOTE if not settings.is_sqlite else
                            "an in-memory database cannot be backed up")
    if not source.is_file():
        return BackupResult(ok=False, error="the database file does not exist yet")
    stamp = (now or utcnow()).astimezone(UTC).strftime("%Y%m%d-%H%M%S")
    name = f"app-{stamp}-{secrets.token_hex(3)}.sqlite3"
    try:
        size = await asyncio.to_thread(_copy, source, backup_dir(data_dir), name, keep)
    except (OSError, sqlite3.Error) as exc:
        return BackupResult(ok=False, error=f"backup failed ({type(exc).__name__})")
    log.info("database backup written (%d bytes)", size)
    return BackupResult(ok=True, file=name, size_bytes=size)


async def _state(session: AsyncSession) -> tuple[dict[str, Any], int]:
    row = await session.get(SystemState, STATE_KEY, populate_existing=True)
    return (dict(row.value or {}), row.version) if row is not None else ({}, 0)


async def _claim(session_factory: async_sessionmaker[AsyncSession], now: datetime) -> bool:
    """Compare-and-set the ``backups`` row: True when this process should run today's backup."""
    for _ in range(5):
        try:
            async with session_factory() as session:
                value, version = await _state(session)
                last = _parse(value.get("last_attempt_at"))
                last_ok = _parse(value.get("last_at"))
                if last_ok is not None and now - last_ok < EVERY:
                    return False
                if last is not None and now - last < RETRY_AFTER:
                    return False
                value["last_attempt_at"] = now.isoformat()
                if version == 0:
                    session.add(SystemState(key=STATE_KEY, value=value, version=1, updated_at=now))
                    await session.commit()
                    return True
                result = await session.execute(
                    update(SystemState).where(SystemState.key == STATE_KEY, SystemState.version == version)
                    .values(value=value, version=version + 1, updated_at=now)
                    .execution_options(synchronize_session=False))
                if int(getattr(result, "rowcount", 0) or 0) == 1:
                    await session.commit()
                    return True
                await session.rollback()
        except (IntegrityError, DBAPIError):
            continue
    return False


async def _record(session_factory: async_sessionmaker[AsyncSession], result: BackupResult, now: datetime) -> None:
    async with session_factory() as session:
        row = await session.get(SystemState, STATE_KEY, populate_existing=True)
        value = dict(row.value or {}) if row is not None else {}
        if result.ok:
            value.update({"last_at": now.isoformat(), "last_file": result.file, "last_error": None})
        else:
            value.update({"last_error": result.error, "last_error_at": now.isoformat()})
        if row is None:
            session.add(SystemState(key=STATE_KEY, value=value, version=1, updated_at=now))
        else:
            row.value, row.version, row.updated_at = value, row.version + 1, now
        session.add(AppEvent(source="backup", kind="ok" if result.ok else "failed", at=now,
                             message=f"Backup {result.file} written" if result.ok else f"Backup failed: {result.error}",
                             detail={"size_bytes": result.size_bytes} if result.ok else {}))
        await session.commit()


async def run_backup(settings: Settings, session_factory: async_sessionmaker[AsyncSession], *,
                     data_dir: Path | None = None, now: datetime | None = None) -> BackupResult:
    """Backup now and record the outcome (state row, event, error log and an alert on failure)."""
    now = now or utcnow()
    result = await backup_now(settings, data_dir=data_dir, now=now)
    if sqlite_path(settings) is None:
        return result
    try:
        await _record(session_factory, result, now)
    except Exception as exc:
        log.warning("could not record the backup outcome (%s)", type(exc).__name__)
    if not result.ok:
        await record_error(session_factory, "backup", result.error or "backup failed", now=now)
        notify(settings, Alert("backup_failed", "Backup failed",
                               f"The daily database backup did not work: {result.error}. Check the free disk space "
                               "on the computer running the engine."), session_factory=session_factory)
    return result


async def maybe_daily_backup(settings: Settings, session_factory: async_sessionmaker[AsyncSession], *,
                             data_dir: Path | None = None, now: datetime | None = None) -> BackupResult | None:
    """Run the daily backup when it is due (None when it is not, or another process runs it, or PostgreSQL)."""
    now = now or utcnow()
    if sqlite_path(settings) is None:
        return None
    if not await _claim(session_factory, now):
        return None
    return await run_backup(settings, session_factory, data_dir=data_dir, now=now)


async def status(session: AsyncSession, settings: Settings, *, data_dir: Path | None = None) -> dict[str, Any]:
    """``{enabled, last_at, last_file, count, last_error}`` for ``GET /api/system``."""
    value, _ = await _state(session)
    files = await asyncio.to_thread(list_backups, data_dir)
    return {"enabled": sqlite_path(settings) is not None, "last_at": _parse(value.get("last_at")),
            "last_file": value.get("last_file"), "count": len(files),
            "last_error": value.get("last_error"),
            "note": None if sqlite_path(settings) is not None else POSTGRES_NOTE}


def _parse(raw: Any) -> datetime | None:
    if not isinstance(raw, str):
        return None
    try:
        value = datetime.fromisoformat(raw)
    except ValueError:
        return None
    return value if value.tzinfo is not None else value.replace(tzinfo=UTC)


#: Tables a backup must hold to be restored (a file that is not this app's database is refused).
REQUIRED_TABLES = frozenset({"alembic_version", "campaigns", "business_leads", "outreach_messages"})


class RestoreError(RuntimeError):
    """A restore was refused or failed; the message is safe to show and the live database is unchanged."""


def check_backup(path: Path) -> None:
    """Raise :class:`RestoreError` unless ``path`` is a readable, intact copy of this app's database."""
    try:
        conn = sqlite3.connect(f"file:{path.as_posix()}?mode=ro", uri=True, timeout=30)
    except sqlite3.Error as exc:
        raise RestoreError(f"the backup cannot be opened ({type(exc).__name__})") from None
    try:
        result = conn.execute("PRAGMA integrity_check").fetchone()
        if not result or result[0] != "ok":
            raise RestoreError("the backup failed SQLite's integrity check")
        tables = {row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}
    except sqlite3.Error as exc:
        raise RestoreError(f"the backup cannot be read ({type(exc).__name__})") from None
    finally:
        conn.close()
    missing = REQUIRED_TABLES - tables
    if missing:
        raise RestoreError("the file is not a sales engine database (missing " + ", ".join(sorted(missing)) + ")")


def restore_backup(name: str, target: Path, *, data_dir: Path | None = None, now: datetime | None = None) -> Path:
    """Replace the database ``target`` with the backup ``name`` (one of :func:`list_backups`). Run only while the
    engine is stopped (``sudo sales-engine restore`` stops it). Returns the safety copy of the database it replaced
    (``backups/pre-restore-<time>.sqlite3``, kept outside the daily rotation), so a restore can itself be undone.

    Regression: backups were made every day, but nothing could restore one (the old tool only knew the legacy
    store), so recovering meant copying files by hand on the server."""
    if not _RESTORABLE.match(name):
        raise RestoreError("name one of the backups listed by: sales-engine restore")
    source = backup_dir(data_dir) / name
    if not source.is_file():
        raise RestoreError("no backup with that name")
    check_backup(source)
    folder = backup_dir(data_dir)
    stamp = (now or utcnow()).astimezone(UTC).strftime("%Y%m%d-%H%M%S")
    safety = folder / f"pre-restore-{stamp}-{secrets.token_hex(3)}.sqlite3"
    if target.is_file():
        _copy(target, folder, safety.name, keep=KEEP)  # consistent copy; prunes only app-* daily backups
    staged = target.with_name(target.name + ".restoring")
    src = sqlite3.connect(f"file:{source.as_posix()}?mode=ro", uri=True, timeout=30)
    try:
        dst = sqlite3.connect(str(staged))
        try:
            src.backup(dst)
        finally:
            dst.close()
    finally:
        src.close()
    check_backup(staged)
    for suffix in ("-wal", "-shm"):  # the stopped engine's journal belongs to the database being replaced
        with contextlib.suppress(FileNotFoundError):
            target.with_name(target.name + suffix).unlink()
    staged.replace(target)
    return safety


def _cli(argv: list[str]) -> int:
    """``python -m wse.app.backups list`` | ``restore <name>`` (used by ``sales-engine restore``)."""
    from .settings import get_settings

    if argv == ["list"]:
        folder = backup_dir()
        files = sorted(p for p in folder.iterdir() if p.is_file() and _RESTORABLE.match(p.name)) \
            if folder.is_dir() else []
        for path in files:
            print(f"{path.name}  {path.stat().st_size // 1024} KB")
        if not files:
            print("No backups yet.")
        return 0
    if len(argv) == 2 and argv[0] == "restore":
        target = sqlite_path(get_settings())
        if target is None:
            print("Restore covers the built-in SQLite database only; restore PostgreSQL with pg_restore.")
            return 2
        try:
            safety = restore_backup(argv[1], target)
        except (RestoreError, OSError, sqlite3.Error) as exc:
            print(f"Restore refused: {exc}")
            return 1
        print(f"Restored {argv[1]}. The database it replaced is kept as backups/{safety.name}.")
        return 0
    print("usage: python -m wse.app.backups list | restore <backup name>")
    return 2


if __name__ == "__main__":  # pragma: no cover - exercised through _cli in tests
    import sys

    raise SystemExit(_cli(sys.argv[1:]))


__all__ = ["KEEP", "POSTGRES_NOTE", "BackupResult", "RestoreError", "backup_dir", "backup_now", "check_backup",
           "list_backups", "maybe_daily_backup", "restore_backup", "run_backup", "sqlite_path", "status"]
