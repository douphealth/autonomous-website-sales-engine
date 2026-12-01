"""Device pairing: short single-use pairing codes and a revocable API key per browser or phone.

* A pairing code is :data:`CODE_LENGTH` symbols from :data:`ALPHABET` (31 symbols, no 0/O/1/I/L: about 39.6 bits),
  shown as ``XXXX-XXXX``. Only its SHA-256 is stored. It lives :data:`DEFAULT_TTL` (1 to 60 minutes from the CLI)
  and works once: redeeming is one conditional UPDATE (unused and unexpired), so two concurrent redeems of one code
  cannot both win. At most :data:`MAX_ACTIVE_CODES` codes are open at a time: a new one expires the oldest.
* Redeeming a code creates a :class:`~wse.app.models.Device` and returns its key (``wsed_`` + 43 random URL-safe
  characters) exactly once; only the key's SHA-256 is stored. A device key opens the API like API_TOKEN does, can
  be revoked on its own, and never reveals API_TOKEN.
* :class:`PairingLimiter` counts failed redeems in memory (per process): at most :data:`MAX_FAILURES_PER_IP` per
  client (an IPv6 client counts as its /64) and :data:`MAX_FAILURES_TOTAL` in all per rolling
  :data:`FAILURE_WINDOW_S`. Successes do not count, and callers already signed in to the API skip it.
* :class:`DeviceKeys` checks device keys for the API (an answer is reused for :data:`KEY_CACHE_S` at most, and a
  revocation through it applies at once, even to a lookup in flight) and writes ``last_used_at`` at most every
  :data:`LAST_USED_EVERY`.
* Audit rows (``app_events``, ``source="audit"``) record codes created, devices paired and devices revoked: never a
  code, a key or a hash.
"""
from __future__ import annotations

import hashlib
import ipaddress
import logging
import math
import re
import secrets
import time
import unicodedata
from collections import deque
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any, Literal

from sqlalchemy import delete, select, update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from .models import AppEvent, Device, PairingCode, new_id, utcnow

log = logging.getLogger(__name__)

ALPHABET = "23456789ABCDEFGHJKMNPQRSTUVWXYZ"
CODE_LENGTH = 8
DEFAULT_TTL = timedelta(minutes=15)
MIN_TTL = timedelta(minutes=1)
MAX_TTL = timedelta(minutes=60)
MAX_ACTIVE_CODES = 5
#: Codes (used or not) are deleted this long after they expired.
CODE_RETENTION = timedelta(days=1)
DEVICE_KEY_PREFIX = "wsed_"
#: Longer bearer values are never looked up (a device key is 48 characters).
DEVICE_KEY_MAX = 128
DEVICE_NAME_MAX = 60
DEFAULT_DEVICE_NAME = "Browser"
LAST_USED_EVERY = timedelta(minutes=5)
KEY_CACHE_S = 10.0
KEY_CACHE_MAX = 1024
#: Database reads per key check when revocations keep landing during them (see :meth:`DeviceKeys.authenticate`).
_LOOKUP_TRIES = 3
FAILURE_WINDOW_S = 15 * 60.0
MAX_FAILURES_PER_IP = 5
#: The cap on guesses from everyone together. Brute force stays hopeless (1000 guesses against at most
#: MAX_ACTIVE_CODES open codes is a chance of about 6e-9 per window), while locking everyone out takes 200 separate
#: addresses (IPv6: /64 networks) every window instead of 4. Signed-in callers are never limited (see the route).
MAX_FAILURES_TOTAL = 1000

CodeSource = Literal["cli", "dashboard"]
CODE_SOURCES: tuple[CodeSource, ...] = ("cli", "dashboard")
RedeemReason = Literal["invalid", "expired", "used"]

_SEPARATORS = re.compile(r"[\s\-]+")


# ------------------------------------------------------------------------------------------------ codes and keys
def normalize_code(text: str) -> str | None:
    """The code typed by a person as :data:`CODE_LENGTH` upper-case symbols (spaces and dashes dropped, any case),
    or None when it is not a pairing code (wrong length, or a symbol outside :data:`ALPHABET`, such as 0/O/1/I/L)."""
    value = _SEPARATORS.sub("", text).upper()
    if len(value) != CODE_LENGTH or any(ch not in ALPHABET for ch in value):
        return None
    return value


def format_code(code: str) -> str:
    """``K7QM4XPA`` -> ``K7QM-4XPA``."""
    return f"{code[:4]}-{code[4:]}"


def generate_code() -> str:
    return "".join(secrets.choice(ALPHABET) for _ in range(CODE_LENGTH))


def digest(value: str) -> str:
    """SHA-256 hex of a code or key: the only form either is stored in."""
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


def new_device_key() -> str:
    return DEVICE_KEY_PREFIX + secrets.token_urlsafe(32)


def clean_device_name(raw: str | None) -> str:
    """A client's label for itself: control and format characters removed, whitespace collapsed, at most
    :data:`DEVICE_NAME_MAX` characters; :data:`DEFAULT_DEVICE_NAME` when nothing is left."""
    kept: list[str] = []
    for ch in raw or "":
        category = unicodedata.category(ch)
        if category == "Cc" or ch.isspace():
            kept.append(" ")
        elif not category.startswith(("C", "Z")):  # format, private-use, unassigned; odd separators
            kept.append(ch)
    text = " ".join("".join(kept).split())[:DEVICE_NAME_MAX].strip()
    return text or DEFAULT_DEVICE_NAME


@dataclass(frozen=True, slots=True)
class IssuedCode:
    #: ``XXXX-XXXX``: shown to the owner once, never stored.
    code: str
    expires_at: datetime
    ttl_s: int


@dataclass(frozen=True, slots=True)
class PairedDevice:
    id: str
    name: str
    created_at: datetime


class RedeemError(Exception):
    """A code that cannot be redeemed: ``reason`` is "invalid" (malformed or unknown), "expired" or "used"."""

    def __init__(self, reason: RedeemReason) -> None:
        super().__init__(reason)
        self.reason: RedeemReason = reason


def _rowcount(result: Any) -> int:
    return int(getattr(result, "rowcount", 0) or 0)


async def create_pairing_code(session: AsyncSession, *, created_by: CodeSource, ttl: timedelta = DEFAULT_TTL,
                              now: datetime | None = None, detail: dict[str, Any] | None = None) -> IssuedCode:
    """Make a new pairing code and commit. Expires the oldest open codes beyond :data:`MAX_ACTIVE_CODES`, deletes
    codes that ended more than :data:`CODE_RETENTION` ago and records an audit row (``detail`` adds secret-free
    context such as who asked)."""
    if created_by not in CODE_SOURCES:
        raise ValueError(f"created_by must be one of {', '.join(CODE_SOURCES)}")
    if not MIN_TTL <= ttl <= MAX_TTL:
        raise ValueError("a pairing code lives between 1 and 60 minutes")
    now = now or utcnow()
    await session.execute(delete(PairingCode).where(PairingCode.expires_at < now - CODE_RETENTION)
                          .execution_options(synchronize_session=False))
    open_codes = list(await session.scalars(
        select(PairingCode).where(PairingCode.used_at.is_(None), PairingCode.expires_at > now)
        .order_by(PairingCode.created_at, PairingCode.expires_at)))
    for row in open_codes[:max(0, len(open_codes) - MAX_ACTIVE_CODES + 1)]:
        row.expires_at = now
    while True:  # a clash is about one in 10^11 per open code; never reuse a stored hash
        code = generate_code()
        code_hash = digest(code)
        if await session.scalar(select(PairingCode.id).where(PairingCode.code_hash == code_hash)) is None:
            break
    expires_at = now + ttl
    session.add(PairingCode(code_hash=code_hash, created_by=created_by, created_at=now, expires_at=expires_at))
    where = "the server command line" if created_by == "cli" else "the dashboard"
    session.add(AppEvent(source="audit", kind="pairing_code", at=now, keys=[created_by],
                         message=f"Pairing code created (from {where})",
                         detail={"source": created_by, **(detail or {})}))
    await session.commit()
    log.info("pairing code created (%s, %d min)", created_by, int(ttl.total_seconds() // 60))
    return IssuedCode(format_code(code), expires_at, int(ttl.total_seconds()))


async def redeem_code(session: AsyncSession, code_text: str, name: str | None = None, *,
                      now: datetime | None = None) -> tuple[PairedDevice, str]:
    """Use a pairing code: one conditional UPDATE claims it (only one of several concurrent calls can), then a
    device is created and committed. Returns the device and its key (the only time the key exists in clear).
    Raises :class:`RedeemError`."""
    now = now or utcnow()
    code = normalize_code(code_text)
    if code is None:
        raise RedeemError("invalid")
    code_hash = digest(code)
    claimed = await session.execute(
        update(PairingCode)
        .where(PairingCode.code_hash == code_hash, PairingCode.used_at.is_(None), PairingCode.expires_at > now)
        .values(used_at=now).execution_options(synchronize_session=False))
    if _rowcount(claimed) != 1:
        used_at = (await session.execute(select(PairingCode.used_at).where(PairingCode.code_hash == code_hash))).first()
        await session.rollback()
        if used_at is None:
            raise RedeemError("invalid")
        raise RedeemError("used" if used_at[0] is not None else "expired")
    key = new_device_key()
    device = PairedDevice(id=new_id(), name=clean_device_name(name), created_at=now)
    session.add(Device(id=device.id, name=device.name, token_hash=digest(key), created_at=now))
    session.add(AppEvent(source="audit", kind="device_paired", at=now, keys=[device.id],
                         message=f"Device paired: {device.name}",
                         detail={"device_id": device.id, "name": device.name}))
    await session.commit()
    log.info("device %s paired", device.id)
    return device, key


async def list_devices(session: AsyncSession) -> list[Device]:
    """Devices that are not revoked, newest first."""
    rows = await session.scalars(select(Device).where(Device.revoked_at.is_(None))
                                 .order_by(Device.created_at.desc(), Device.id))
    return list(rows)


async def revoke_device(session: AsyncSession, device_id: str, *, now: datetime | None = None,
                        detail: dict[str, Any] | None = None) -> bool:
    """Revoke a device and commit; False when it is unknown or already revoked. (Tell :class:`DeviceKeys` too.)"""
    now = now or utcnow()
    revoked = await session.execute(update(Device).where(Device.id == device_id, Device.revoked_at.is_(None))
                                    .values(revoked_at=now).execution_options(synchronize_session=False))
    if _rowcount(revoked) != 1:
        await session.rollback()
        return False
    session.add(AppEvent(source="audit", kind="device_revoked", at=now, keys=[device_id],
                         message="Device revoked", detail={"device_id": device_id, **(detail or {})}))
    await session.commit()
    log.info("device %s revoked", device_id)
    return True


# ------------------------------------------------------------------------------------------------ API key checks
@dataclass(slots=True)
class _Known:
    device_id: str
    checked: float
    last_used: datetime | None


class DeviceKeys:
    """Looks device keys up for the API. A found key is trusted for ``cache_s`` seconds at most (other processes'
    revocations apply within that time); :meth:`forget` drops a device at once (this process's revocations).
    ``last_used_at`` is written at most every :data:`LAST_USED_EVERY` per device."""

    def __init__(self, *, cache_s: float = KEY_CACHE_S, clock: Callable[[], float] = time.monotonic) -> None:
        self._cache_s = cache_s
        self._clock = clock
        self._known: dict[str, _Known] = {}
        #: Bumped by every :meth:`forget`: a database answer read across a bump may predate that revocation.
        self._epoch = 0

    @staticmethod
    async def _active(session_factory: async_sessionmaker[AsyncSession], key_hash: str
                      ) -> tuple[str, datetime | None] | None:
        """(device id, last used) of the active device with this key hash, else None."""
        async with session_factory() as session:
            row = (await session.execute(select(Device.id, Device.last_used_at).where(
                Device.token_hash == key_hash, Device.revoked_at.is_(None)))).first()
        return None if row is None else (row[0], row[1])

    async def authenticate(self, session_factory: async_sessionmaker[AsyncSession], key: str, *,
                           now: datetime | None = None) -> str | None:
        """The device id for an active device key, else None."""
        if not key.startswith(DEVICE_KEY_PREFIX) or len(key) > DEVICE_KEY_MAX:
            return None
        key_hash = digest(key)
        tick = self._clock()
        known = self._known.get(key_hash)
        if known is None or tick - known.checked >= self._cache_s:
            # A revocation in this process (revoke, then forget) that lands while the database is read may make the
            # answer stale: read again, and only ever cache an answer no forget() overlapped. The check and the
            # cache write below have no await between them, so no forget() can slip in after the check.
            for _ in range(_LOOKUP_TRIES):
                epoch = self._epoch
                row = await self._active(session_factory, key_hash)
                if self._epoch == epoch:
                    break
            else:  # revocations kept landing (people revoking devices one after another): do not guess
                self._known.pop(key_hash, None)
                return None
            if row is None:
                self._known.pop(key_hash, None)
                return None
            if len(self._known) >= KEY_CACHE_MAX:
                self._known.clear()
            previous = known.last_used if known is not None and known.device_id == row[0] else None
            last_used = max((t for t in (row[1], previous) if t is not None), default=None)
            known = self._known[key_hash] = _Known(row[0], tick, last_used)
        now = now or utcnow()
        if known.last_used is None or now - known.last_used >= LAST_USED_EVERY:
            known.last_used = now
            try:
                async with session_factory() as session:
                    await session.execute(update(Device).where(Device.id == known.device_id,
                                                               Device.revoked_at.is_(None))
                                          .values(last_used_at=now).execution_options(synchronize_session=False))
                    await session.commit()
            except Exception as exc:  # bookkeeping only: never fail a request over it
                log.warning("could not record a device's last use (%s)", type(exc).__name__)
        return known.device_id

    def forget(self, device_id: str) -> None:
        """Drop a revoked device at once, including an answer for it that a lookup in flight is about to cache."""
        self._epoch += 1
        for key_hash in [h for h, known in self._known.items() if known.device_id == device_id]:
            del self._known[key_hash]


# ------------------------------------------------------------------------------------------------ failure limiter
_IPV6_HOST_BITS = (1 << 64) - 1


def client_bucket(ip: str) -> str:
    """What :class:`PairingLimiter` counts per client: an IPv6 address as its /64 network (one host usually holds a
    whole /64, so counting single addresses would not slow it down), an IPv4-mapped IPv6 address as the IPv4
    address, anything else as given."""
    try:
        address = ipaddress.ip_address(ip)
    except ValueError:
        return ip
    if isinstance(address, ipaddress.IPv6Address):
        if address.ipv4_mapped is not None:
            return str(address.ipv4_mapped)
        return str(ipaddress.IPv6Network((int(address) & ~_IPV6_HOST_BITS, 64)))
    return str(address)


class PairingLimiter:
    """Failed pairing attempts per rolling window, per client (:func:`client_bucket`) and in total (in memory, per
    process).

    Call :meth:`retry_after` first (0: go ahead), then :meth:`failure` BEFORE checking the code (so a burst of
    parallel attempts is counted at once) and :meth:`forgive` with its stamp when the code worked."""

    def __init__(self, *, per_ip: int = MAX_FAILURES_PER_IP, total: int = MAX_FAILURES_TOTAL,
                 window_s: float = FAILURE_WINDOW_S, clock: Callable[[], float] = time.monotonic) -> None:
        self._per_ip = per_ip
        self._total = total
        self._window_s = window_s
        self._clock = clock
        self._by_ip: dict[str, deque[float]] = {}
        self._all: deque[float] = deque()

    def _prune(self, now: float) -> None:
        cutoff = now - self._window_s
        while self._all and self._all[0] <= cutoff:
            self._all.popleft()
        for ip in list(self._by_ip):
            stamps = self._by_ip[ip]
            while stamps and stamps[0] <= cutoff:
                stamps.popleft()
            if not stamps:
                del self._by_ip[ip]

    def retry_after(self, ip: str) -> int:
        """Whole seconds until ``ip`` may try again; 0 when it may try now."""
        now = self._clock()
        self._prune(now)
        waits: list[float] = []
        stamps = self._by_ip.get(client_bucket(ip))
        if stamps is not None and len(stamps) >= self._per_ip:
            waits.append(stamps[len(stamps) - self._per_ip] + self._window_s - now)
        if len(self._all) >= self._total:
            waits.append(self._all[len(self._all) - self._total] + self._window_s - now)
        return max(1, math.ceil(max(waits))) if waits else 0

    def failure(self, ip: str) -> float:
        """Count one failed attempt by ``ip`` now; returns its stamp (for :meth:`forgive`)."""
        stamp = self._clock()
        self._prune(stamp)
        self._by_ip.setdefault(client_bucket(ip), deque()).append(stamp)
        self._all.append(stamp)
        return stamp

    def forgive(self, ip: str, stamp: float) -> None:
        """Take back a failure counted by :meth:`failure` (the attempt succeeded)."""
        ip = client_bucket(ip)
        for stamps in (self._by_ip.get(ip), self._all):
            if stamps is not None and stamp in stamps:
                stamps.remove(stamp)
        if ip in self._by_ip and not self._by_ip[ip]:
            del self._by_ip[ip]


__all__ = [
    "ALPHABET", "CODE_LENGTH", "DEFAULT_DEVICE_NAME", "DEFAULT_TTL", "DEVICE_KEY_PREFIX", "DEVICE_NAME_MAX",
    "FAILURE_WINDOW_S", "KEY_CACHE_S", "LAST_USED_EVERY", "MAX_ACTIVE_CODES", "MAX_FAILURES_PER_IP",
    "MAX_FAILURES_TOTAL", "MAX_TTL", "MIN_TTL", "CodeSource", "DeviceKeys", "IssuedCode", "PairedDevice",
    "PairingLimiter", "RedeemError", "RedeemReason", "clean_device_name", "client_bucket", "create_pairing_code",
    "digest",
    "format_code", "generate_code", "list_devices", "new_device_key", "normalize_code", "redeem_code",
    "revoke_device",
]
