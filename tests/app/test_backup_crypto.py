"""Encrypted off-server backups (wse.app.backup_crypto): round trip, wrong passphrase, tampering, CLI."""
from __future__ import annotations

import sqlite3
from pathlib import Path

import pytest
import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker

from wse.app import backup_crypto, backups
from wse.app.settings import Settings

from .factories import make_campaign

# The backup is a SQLite file copy; on PostgreSQL the operator uses pg_dump instead.
pytestmark = pytest.mark.sqlite_only

PASS = "correct horse battery staple 42"


async def _database(settings: Settings, session_factory: async_sessionmaker[AsyncSession]) -> Path:
    async with session_factory() as session:  # as on a migrated database (the fixture uses create_all)
        await session.execute(sa.text("CREATE TABLE alembic_version (version_num VARCHAR(32) NOT NULL)"))
        session.add(make_campaign())
        await session.commit()
    target = backups.sqlite_path(settings)
    assert target is not None
    return target


def _campaigns(path: Path) -> int:
    conn = sqlite3.connect(path)
    try:
        return int(conn.execute("SELECT count(*) FROM campaigns").fetchone()[0])
    finally:
        conn.close()


async def test_export_round_trip_restores_the_data(settings: Settings, engine: AsyncEngine,
                                                   session_factory: async_sessionmaker[AsyncSession],
                                                   tmp_path: Path) -> None:
    database = await _database(settings, session_factory)
    blob = backup_crypto.export_encrypted(database, PASS)
    assert blob.startswith(backup_crypto.MAGIC) and b"SQLite format 3" not in blob
    out = tmp_path / "restored.sqlite3"
    backup_crypto.decrypt_to(blob, PASS, out)
    assert _campaigns(out) == 1
    with pytest.raises(backup_crypto.BackupCryptoError, match="already exists"):
        backup_crypto.decrypt_to(blob, PASS, out)


async def test_wrong_passphrase_and_tampering_are_refused(settings: Settings, engine: AsyncEngine,
                                                          session_factory: async_sessionmaker[AsyncSession],
                                                          tmp_path: Path) -> None:
    blob = backup_crypto.export_encrypted(await _database(settings, session_factory), PASS)
    with pytest.raises(backup_crypto.BackupCryptoError, match="wrong passphrase"):
        backup_crypto.decrypt_bytes(blob, PASS + "!")
    for index in (len(backup_crypto.MAGIC) + 3, len(blob) // 2, len(blob) - 1):  # salt, body, tag
        changed = bytearray(blob)
        changed[index] ^= 0x01
        with pytest.raises(backup_crypto.BackupCryptoError):
            backup_crypto.decrypt_bytes(bytes(changed), PASS)
    with pytest.raises(backup_crypto.BackupCryptoError, match="not an encrypted"):
        backup_crypto.decrypt_bytes(b"SQLite format 3\x00" + b"\x00" * 100, PASS)
    with pytest.raises(backup_crypto.BackupCryptoError, match="at least"):
        backup_crypto.encrypt_bytes(b"data", "short")


def test_decrypted_file_that_is_not_our_database_is_not_kept(tmp_path: Path) -> None:
    blob = backup_crypto.encrypt_bytes(b"not a database at all", PASS)
    out = tmp_path / "out.sqlite3"
    with pytest.raises(backups.RestoreError):
        backup_crypto.decrypt_to(blob, PASS, out)
    assert not out.exists() and not list(tmp_path.glob("*.part"))


async def test_cli_export_and_decrypt(settings: Settings, engine: AsyncEngine,
                                      session_factory: async_sessionmaker[AsyncSession], tmp_path: Path,
                                      monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    await _database(settings, session_factory)
    monkeypatch.setenv("BACKUP_PASSPHRASE", PASS)
    encrypted, restored = tmp_path / "copy.wsebk", tmp_path / "copy.sqlite3"
    assert backup_crypto._cli(["export", str(encrypted)]) == 0
    assert backup_crypto._cli(["decrypt", str(encrypted), str(restored)]) == 0
    assert _campaigns(restored) == 1
    monkeypatch.setenv("BACKUP_PASSPHRASE", "a different passphrase entirely")
    assert backup_crypto._cli(["decrypt", str(encrypted), str(tmp_path / "x.sqlite3")]) == 1
    err = capsys.readouterr().err
    assert "wrong passphrase" in err and PASS not in err
