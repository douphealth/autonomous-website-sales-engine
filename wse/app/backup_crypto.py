"""Encrypted database exports, for keeping a copy away from the server (wse.app.backups).

``export`` takes a consistent copy of the live SQLite database and encrypts it with AES-256-GCM under a key derived
from a passphrase with scrypt (n=2**15, r=8, p=1) and a random salt. The file is::

    b"WSEBK1" | salt (16 bytes) | nonce (12 bytes) | ciphertext with its 16-byte tag

``decrypt`` refuses a wrong passphrase or any changed byte (the GCM tag covers the header too), then checks the
result is an intact database of this app before writing it. The passphrase never appears in a file name, a log or
an error message. Usage::

    BACKUP_PASSPHRASE=... python -m wse.app.backup_crypto export -          (encrypted copy to stdout)
    BACKUP_PASSPHRASE=... python -m wse.app.backup_crypto decrypt IN OUT   (OUT must not exist)
"""
from __future__ import annotations

import os
import secrets
import sqlite3
import sys
import tempfile
from pathlib import Path

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from cryptography.hazmat.primitives.kdf.scrypt import Scrypt

from .backups import RestoreError, check_backup, sqlite_path

MAGIC = b"WSEBK1"
SALT_BYTES = 16
NONCE_BYTES = 12
MIN_PASSPHRASE = 16
SCRYPT_N = 2 ** 15


class BackupCryptoError(Exception):
    """The export or decryption was refused (message is safe to show)."""


def _key(passphrase: str, salt: bytes) -> bytes:
    if len(passphrase) < MIN_PASSPHRASE:
        raise BackupCryptoError(f"the passphrase must be at least {MIN_PASSPHRASE} characters")
    return Scrypt(salt=salt, length=32, n=SCRYPT_N, r=8, p=1).derive(passphrase.encode("utf-8"))


def encrypt_bytes(data: bytes, passphrase: str) -> bytes:
    salt, nonce = secrets.token_bytes(SALT_BYTES), secrets.token_bytes(NONCE_BYTES)
    header = MAGIC + salt + nonce
    return header + AESGCM(_key(passphrase, salt)).encrypt(nonce, data, header)


def decrypt_bytes(blob: bytes, passphrase: str) -> bytes:
    head = len(MAGIC) + SALT_BYTES + NONCE_BYTES
    if len(blob) < head + 16 or not blob.startswith(MAGIC):
        raise BackupCryptoError("not an encrypted sales engine backup")
    salt = blob[len(MAGIC):len(MAGIC) + SALT_BYTES]
    nonce = blob[len(MAGIC) + SALT_BYTES:head]
    try:
        return AESGCM(_key(passphrase, salt)).decrypt(nonce, blob[head:], blob[:head])
    except InvalidTag:
        raise BackupCryptoError("wrong passphrase, or the file was changed") from None


def snapshot_bytes(database: Path) -> bytes:
    """A consistent copy of the live database (SQLite's backup API), as bytes."""
    with tempfile.TemporaryDirectory() as tmp:
        copy = Path(tmp) / "snapshot.sqlite3"
        src = sqlite3.connect(f"file:{database.as_posix()}?mode=ro", uri=True, timeout=30)
        try:
            dst = sqlite3.connect(str(copy))
            try:
                src.backup(dst)
            finally:
                dst.close()
        finally:
            src.close()
        check_backup(copy)
        return copy.read_bytes()


def export_encrypted(database: Path, passphrase: str) -> bytes:
    return encrypt_bytes(snapshot_bytes(database), passphrase)


def decrypt_to(blob: bytes, passphrase: str, out: Path) -> None:
    """Decrypt to ``out`` (must not exist) and check it is an intact database of this app."""
    if out.exists():
        raise BackupCryptoError("the output file already exists")
    data = decrypt_bytes(blob, passphrase)
    part = out.with_name(out.name + ".part")
    fd = os.open(part, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(data)
        check_backup(part)
    except (RestoreError, OSError):
        part.unlink(missing_ok=True)
        raise
    part.replace(out)


def _cli(argv: list[str]) -> int:
    from .settings import get_settings

    passphrase = os.environ.get("BACKUP_PASSPHRASE", "")
    try:
        if len(argv) == 2 and argv[0] == "export":
            database = sqlite_path(get_settings())
            if database is None or not database.is_file():
                print("Encrypted export covers the built-in SQLite database only.", file=sys.stderr)
                return 2
            blob = export_encrypted(database, passphrase)
            if argv[1] == "-":
                sys.stdout.buffer.write(blob)
                sys.stdout.buffer.flush()
            else:
                out = Path(argv[1])
                fd = os.open(out, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
                with os.fdopen(fd, "wb") as handle:
                    handle.write(blob)
            print(f"Encrypted backup: {len(blob) // 1024} KB.", file=sys.stderr)
            return 0
        if len(argv) == 3 and argv[0] == "decrypt":
            decrypt_to(Path(argv[1]).read_bytes(), passphrase, Path(argv[2]))
            print(f"Decrypted and checked: {argv[2]}", file=sys.stderr)
            return 0
    except (BackupCryptoError, RestoreError, OSError, sqlite3.Error) as exc:
        print(f"Refused: {exc}", file=sys.stderr)
        return 1
    print("usage: python -m wse.app.backup_crypto export -|FILE | decrypt IN OUT  (passphrase in BACKUP_PASSPHRASE)",
          file=sys.stderr)
    return 2


if __name__ == "__main__":  # pragma: no cover - exercised through _cli in tests
    raise SystemExit(_cli(sys.argv[1:]))


__all__ = ["MAGIC", "BackupCryptoError", "decrypt_bytes", "decrypt_to", "encrypt_bytes", "export_encrypted",
           "snapshot_bytes"]
