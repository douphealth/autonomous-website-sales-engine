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
import sys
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


def owned_by_current_user(path: Path) -> bool:
    """True when ``path`` (not followed if it is a symlink) is owned by this process's account.

    POSIX: ``st_uid`` equals the effective uid. Windows: the file's owner SID is the process token's user SID or
    the token's default owner for new objects (an elevated administrator's files are owned by Administrators).
    False when the owner cannot be read."""
    path = Path(path)
    if sys.platform == "win32":
        try:
            return _windows_owned_by_current_user(str(path))
        except OSError:
            return False
    try:
        return os.lstat(path).st_uid == os.geteuid()
    except OSError:
        return False


def _windows_owned_by_current_user(path: str) -> bool:  # pragma: no cover - exercised on Windows only
    import ctypes
    from ctypes import wintypes

    advapi32 = ctypes.WinDLL("advapi32", use_last_error=True)
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    advapi32.GetNamedSecurityInfoW.argtypes = [
        wintypes.LPCWSTR, ctypes.c_int, wintypes.DWORD, ctypes.POINTER(ctypes.c_void_p),
        ctypes.POINTER(ctypes.c_void_p), ctypes.POINTER(ctypes.c_void_p), ctypes.POINTER(ctypes.c_void_p),
        ctypes.POINTER(ctypes.c_void_p)]
    advapi32.GetNamedSecurityInfoW.restype = wintypes.DWORD
    advapi32.OpenProcessToken.argtypes = [wintypes.HANDLE, wintypes.DWORD, ctypes.POINTER(wintypes.HANDLE)]
    advapi32.OpenProcessToken.restype = wintypes.BOOL
    advapi32.GetTokenInformation.argtypes = [wintypes.HANDLE, ctypes.c_int, ctypes.c_void_p, wintypes.DWORD,
                                             ctypes.POINTER(wintypes.DWORD)]
    advapi32.GetTokenInformation.restype = wintypes.BOOL
    advapi32.EqualSid.argtypes = [ctypes.c_void_p, ctypes.c_void_p]
    advapi32.EqualSid.restype = wintypes.BOOL
    kernel32.GetCurrentProcess.restype = wintypes.HANDLE
    kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
    kernel32.LocalFree.argtypes = [ctypes.c_void_p]
    kernel32.LocalFree.restype = ctypes.c_void_p

    se_file_object, owner_security_information = 1, 0x00000001
    token_query, token_user, token_owner = 0x0008, 1, 4
    owner = ctypes.c_void_p()
    descriptor = ctypes.c_void_p()
    status = advapi32.GetNamedSecurityInfoW(path, se_file_object, owner_security_information, ctypes.byref(owner),
                                            None, None, None, ctypes.byref(descriptor))
    if status != 0:
        raise OSError(status, "cannot read the file owner")
    token = wintypes.HANDLE()
    try:
        if not advapi32.OpenProcessToken(kernel32.GetCurrentProcess(), token_query, ctypes.byref(token)):
            raise OSError(ctypes.get_last_error(), "cannot open the process token")
        try:
            for info_class in (token_user, token_owner):
                size = wintypes.DWORD(0)
                advapi32.GetTokenInformation(token, info_class, None, 0, ctypes.byref(size))
                buffer = ctypes.create_string_buffer(max(size.value, 1))
                if not advapi32.GetTokenInformation(token, info_class, buffer, size, ctypes.byref(size)):
                    raise OSError(ctypes.get_last_error(), "cannot read the process token")
                sid = ctypes.c_void_p.from_buffer(buffer).value  # TOKEN_USER / TOKEN_OWNER start with a SID pointer
                if sid and advapi32.EqualSid(owner, sid):
                    return True
            return False
        finally:
            kernel32.CloseHandle(token)
    finally:
        kernel32.LocalFree(descriptor)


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
