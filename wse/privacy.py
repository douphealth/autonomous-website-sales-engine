"""Portable owner-only file permissions and redaction helpers.

POSIX: mode 0600/0700. Windows: NTFS mode bits are meaningless, so an explicit
ACL granting only the current user (and SYSTEM, for backup software) replaces
inherited entries via ``icacls``.
"""
from __future__ import annotations

import hashlib
import os
import re
import subprocess
from pathlib import Path

_BROAD_PRINCIPALS = ("Everyone", "BUILTIN\\Users", "Authenticated Users", "\\Users:")


def _icacls(*args: str) -> subprocess.CompletedProcess:
    return subprocess.run(["icacls", *args], capture_output=True, text=True, check=False)


def restrict(path: Path) -> None:
    path = Path(path)
    if os.name == "nt":
        user = os.environ.get("USERNAME", "")
        if not user:
            raise PermissionError("Cannot determine current Windows user for ACL")
        grant = "(OI)(CI)F" if path.is_dir() else "F"
        result = _icacls(str(path), "/inheritance:r", "/grant:r", f"{user}:{grant}",
                         "/grant:r", f"*S-1-5-18:{grant}")
        if result.returncode != 0:
            raise PermissionError(f"icacls failed for private path: {result.stderr.strip()[:200]}")
        listing = _icacls(str(path))
        for principal in _principals(path, listing.stdout):
            if not _allowed(principal):  # explicit ACEs for anyone else are removed, not just inherited ones
                _icacls(str(path), "/remove", principal)
    else:
        os.chmod(path, 0o700 if path.is_dir() else 0o600)


_SYSTEM_NAMES = {"SYSTEM", "SYSTÈME", "SISTEMA", "SYSTEEM", "S-1-5-18"}


def _principals(path: Path, out: str) -> list[str]:
    """Principals from ``icacls`` output: 'PATH DOMAIN\\user:(F)' then indented ACE lines."""
    names = []
    for n, line in enumerate(out.splitlines()):
        if not line.strip() or line.startswith("Successfully") or ":(" not in line:
            continue
        entry = line[len(str(path)):] if n == 0 and line.startswith(str(path)) else line
        names.append(entry.strip().rsplit(":(", 1)[0].split(":(")[0].strip())
    return names


def _allowed(principal: str) -> bool:
    user = os.environ.get("USERNAME", "").upper()
    account = principal.split("\\")[-1].upper()
    return (bool(user) and account == user) or account in _SYSTEM_NAMES or principal.upper().lstrip("*") in _SYSTEM_NAMES


def is_private(path: Path) -> bool:
    path = Path(path)
    if os.name == "nt":
        # Allowlist (current user, SYSTEM), not a blocklist: localized group names and
        # extra named users must both count as "not private".
        result = _icacls(str(path))
        if result.returncode != 0:
            return False
        names = _principals(path, result.stdout)
        return bool(names) and all(_allowed(p) for p in names)
    return not (path.stat().st_mode & 0o077)


def private_dir(path: Path) -> Path:
    path = Path(path)
    path.mkdir(parents=True, exist_ok=True)
    if not is_private(path):
        restrict(path)
    return path


def private_file(path: Path) -> Path:
    """Create (if needed) a file readable only by the owner and verify it."""
    path = Path(path)
    private_dir(path.parent)
    fd = os.open(path, os.O_CREAT | os.O_RDWR | getattr(os, "O_NOFOLLOW", 0), 0o600)
    os.close(fd)
    if not is_private(path):
        restrict(path)
    if not is_private(path):
        raise PermissionError("File must be private to the current user")
    return path


def fingerprint(value: str) -> str:
    """Stable non-reversible key for logs and aggregates (never log raw contacts)."""
    return hashlib.sha256(value.encode("utf-8")).hexdigest()[:16]


_EMAIL = re.compile(r"[\w.+-]+@[\w-]+\.[\w.-]+")
_PHONE = re.compile(r"(?<!\d)(?:\+?1[\s.-]*)?\(?\d{3}\)?[\s.-]*\d{3}[\s.-]*\d{4}(?!\d)")


def redact(text: str) -> str:
    return _PHONE.sub("[phone]", _EMAIL.sub("[email]", text))
