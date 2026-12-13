"""Paid-call budget: a reservation in the spend ledger before every paid provider call.

Every paid call (web search, Google Places discovery, AI copywriting) first calls :func:`reserve` with its expected
cost. The reservation is written and checked against the caps in one transaction, so concurrent calls, in this
process or another worker, can never together go over a cap:

* ``autopilot_cap_usd`` (the autopilot's ``paid_budget_usd_per_day``) bounds today's paid calls of autopilot
  campaigns, AI copywriting included;
* ``global_cap_usd`` (``PAID_SPEND_CAP_USD_PER_DAY``, unset = no engine-wide cap) bounds every paid call today.

A cap of 0 means no paid call at all. After the call, :meth:`Reservation.settle` records the billed amount,
:meth:`Reservation.release` frees it when the provider certainly did not bill, and :meth:`Reservation.unknown`
keeps the reserved amount when the outcome is unknown (timeout, lost connection), so a cap is never under-counted.

The caps and the database come from the running campaign's :func:`spend_scope`. A paid call made with no scope
(for example a one-off command-line check) is not recorded and not capped.
"""
from __future__ import annotations

import contextvars
import hashlib
import logging
import math
from collections.abc import AsyncIterator, Iterable
from contextlib import asynccontextmanager
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta

import httpx
from sqlalchemy import func, select, text, update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from .models import SpendEntry, utcnow

log = logging.getLogger(__name__)

#: Statuses that count against a cap (``released`` does not).
COUNTED = ("reserved", "settled", "unknown")


class BudgetExceeded(Exception):
    """The paid call would go over a daily cap: it must not be made."""


@dataclass(frozen=True)
class SpendScope:
    session_factory: async_sessionmaker[AsyncSession]
    campaign_id: str | None = None
    autopilot: bool = False
    autopilot_cap_usd: float | None = None
    global_cap_usd: float | None = None


_SCOPE: contextvars.ContextVar[SpendScope | None] = contextvars.ContextVar("wse_spend_scope", default=None)


@asynccontextmanager
async def spend_scope(scope: SpendScope) -> AsyncIterator[SpendScope]:
    """Paid calls made inside (tasks started inside included) reserve against ``scope``."""
    token = _SCOPE.set(scope)
    try:
        yield scope
    finally:
        _SCOPE.reset(token)


def current_scope() -> SpendScope | None:
    return _SCOPE.get()


def day_of(now: datetime) -> str:
    return (now.astimezone(UTC) if now.tzinfo is not None else now).date().isoformat()


@dataclass
class Reservation:
    scope: SpendScope
    entry_id: str
    amount_usd: float
    done: bool = False

    async def _finish(self, status: str, amount: float) -> None:
        if self.done:
            return
        if not math.isfinite(amount) or amount < 0:
            status, amount = "unknown", self.amount_usd
        self.done = True
        try:
            async with self.scope.session_factory() as session:
                await session.execute(update(SpendEntry).where(SpendEntry.id == self.entry_id).values(
                    status=status, amount_usd=round(max(0.0, amount), 6), settled_at=utcnow()))
                await session.commit()
        except Exception:  # the reserved amount stays counted: safe
            log.warning("spend ledger: could not record %s for %s", status, self.entry_id, exc_info=True)

    async def settle(self, amount_usd: float | None = None) -> None:
        """The provider billed ``amount_usd`` (default: the reserved amount)."""
        await self._finish("settled", self.amount_usd if amount_usd is None else amount_usd)

    async def release(self) -> None:
        """The provider certainly did not bill (an error answer it does not charge for)."""
        await self._finish("released", 0.0)

    async def unknown(self) -> None:
        """No answer (timeout, lost connection): keep the reserved amount counted."""
        await self._finish("unknown", self.amount_usd)

    async def finish_after(self, failure: BaseException | None) -> None:
        """Close the reservation after the call: settled when it succeeded, released when the request certainly
        never left this machine (:data:`NOT_SENT_ERRORS`), otherwise (timeout, cancelled, lost answer) unknown."""
        if failure is None:
            await self.settle()
        elif isinstance(failure, NOT_SENT_ERRORS):
            await self.release()
        else:
            await self.unknown()


# Errors raised before a request reached the provider, so it cannot have been billed (as in outreach.channels).
NOT_SENT_ERRORS: tuple[type[httpx.HTTPError], ...] = (httpx.ConnectError, httpx.ConnectTimeout, httpx.PoolTimeout,
                                                      httpx.UnsupportedProtocol, httpx.ProxyError)
# A reservation still open after this long belongs to a call that crashed or was killed before it settled.
STALE_RESERVATION = timedelta(minutes=15)


def _lock_key(day: str) -> int:
    return int.from_bytes(hashlib.sha256(f"wse-spend:{day}".encode()).digest()[:8], "big", signed=True)


async def _sum(session: AsyncSession, day: str, *, autopilot_only: bool) -> float:
    query = select(func.coalesce(func.sum(SpendEntry.amount_usd), 0.0)).where(
        SpendEntry.day == day, SpendEntry.status.in_(COUNTED))
    if autopilot_only:
        query = query.where(SpendEntry.autopilot.is_(True))
    return float(await session.scalar(query) or 0.0)


async def reserve(provider: str, purpose: str, amount_usd: float, *, now: datetime | None = None
                  ) -> Reservation | None:
    """Reserve ``amount_usd`` for one paid call; :class:`BudgetExceeded` when a cap would be passed.

    None when the call is free. A paid call with no :func:`spend_scope` is refused (fail closed): it could be
    neither capped nor recorded. Every caller already falls back to its free path on :class:`BudgetExceeded`.
    """
    if not math.isfinite(amount_usd) or amount_usd < 0:
        raise BudgetExceeded("paid-call reservation must be finite and non-negative")
    if amount_usd == 0:
        return None
    # Round up, never down to zero: six decimal places is the ledger's stored precision.
    amount_usd = math.ceil(amount_usd * 1_000_000) / 1_000_000
    scope = _SCOPE.get()
    if scope is None:
        log.warning("paid %s call refused: no spend scope is open", provider)
        raise BudgetExceeded(f"{provider}: paid call outside a spend scope (cannot be capped or recorded)")
    caps: list[tuple[float, bool]] = []
    if scope.global_cap_usd is not None:
        caps.append((scope.global_cap_usd, False))
    if scope.autopilot and scope.autopilot_cap_usd is not None:
        caps.append((scope.autopilot_cap_usd, True))
    if any(not math.isfinite(cap) or cap < 0 for cap, _ in caps):
        raise BudgetExceeded("paid-call budget must be finite and non-negative")
    day = day_of(now or utcnow())
    async with scope.session_factory() as session:
        if session.bind is not None and session.bind.dialect.name == "postgresql":
            # Serialise reservations of the same day across workers (held until this transaction ends).
            await session.execute(text("SELECT pg_advisory_xact_lock(:k)"), {"k": _lock_key(day)})
        entry = SpendEntry(day=day, provider=provider[:32], purpose=purpose[:32], campaign_id=scope.campaign_id,
                           autopilot=scope.autopilot, amount_usd=round(amount_usd, 6), status="reserved")
        session.add(entry)
        # On SQLite this write takes the database's write lock, so the sums below see every other reservation.
        await session.flush()
        for cap, autopilot_only in caps:
            if await _sum(session, day, autopilot_only=autopilot_only) > cap + 1e-9:
                await session.rollback()
                raise BudgetExceeded(f"today's paid budget (${cap:.2f}) would be exceeded by {provider}")
        await session.commit()
        return Reservation(scope, entry.id, round(amount_usd, 6))


async def sweep_stale_reservations(session_factory: async_sessionmaker[AsyncSession], *,
                                   now: datetime | None = None) -> int:
    """Mark reservations left open by a crashed or killed call as ``unknown`` (the amount stays counted, so caps
    stay safe, and reports no longer show them as in flight). Returns how many were closed."""
    now = now or utcnow()
    async with session_factory() as session:
        result = await session.execute(update(SpendEntry).where(
            SpendEntry.status == "reserved", SpendEntry.created_at < now - STALE_RESERVATION).values(
            status="unknown", settled_at=now))
        await session.commit()
    closed = int(getattr(result, "rowcount", 0) or 0)
    if closed:
        log.warning("spend ledger: %d reservation(s) never settled; kept counted as unknown", closed)
    return closed


async def spent_today(session: AsyncSession, *, now: datetime | None = None, autopilot_only: bool = False) -> float:
    """Today's counted spend (reserved, settled and unknown) from the ledger."""
    return round(await _sum(session, day_of(now or utcnow()), autopilot_only=autopilot_only), 4)


@dataclass
class _SpendTotals:
    ledger_entries: int = 0
    released_entries: int = 0
    settled_usd: float = 0.0
    reserved_usd: float = 0.0
    unknown_usd: float = 0.0

    def add(self, status: str, amount: float, count: int) -> None:
        self.ledger_entries += count
        if status == "settled":
            self.settled_usd += amount
        elif status == "reserved":
            self.reserved_usd += amount
        elif status == "unknown":
            self.unknown_usd += amount
        elif status == "released":
            self.released_entries += count

    def summary(self) -> dict[str, int | float]:
        return {
            "ledger_entries": self.ledger_entries,
            "released_entries": self.released_entries,
            "settled_usd": round(self.settled_usd, 6),
            "reserved_usd": round(self.reserved_usd, 6),
            "unknown_usd": round(self.unknown_usd, 6),
            "counted_usd": round(self.settled_usd + self.reserved_usd + self.unknown_usd, 6),
        }


async def ledger_summary(session: AsyncSession, *, days: int = 30, now: datetime | None = None
                         ) -> dict[str, object]:
    """Read the recorded paid-call ledger, not the provider invoices.

    One grouped query for today, the selected UTC window and provider breakdown. A
    released reservation is not spending. Unknown outcomes and in-flight reservations
    remain counted against budgets. Never add this to discovery/evidence costs: those
    records can describe the same calls. Older/unscoped calls may not be recorded here.
    """
    if not 1 <= days <= 365:
        raise ValueError("days must be between 1 and 365")
    current = now or utcnow()
    current = current.astimezone(UTC) if current.tzinfo is not None else current
    end = current.date().isoformat()
    start = (current.date() - timedelta(days=days - 1)).isoformat()
    stmt = (select(SpendEntry.day, SpendEntry.provider, SpendEntry.status,
                   func.coalesce(func.sum(SpendEntry.amount_usd), 0.0), func.count())
            .where(SpendEntry.day >= start, SpendEntry.day <= end,
                   SpendEntry.status.in_((*COUNTED, "released")))
            .group_by(SpendEntry.day, SpendEntry.provider, SpendEntry.status))
    today, period = _SpendTotals(), _SpendTotals()
    providers: dict[str, _SpendTotals] = {}
    observed_days: set[str] = set()
    for day, provider, status, amount, count in await session.execute(stmt):
        value, n = float(amount), int(count)
        observed_days.add(day)
        period.add(status, value, n)
        if day == end:
            today.add(status, value, n)
        providers.setdefault(provider, _SpendTotals()).add(status, value, n)
    breakdown = [{"provider": name, **totals.summary()} for name, totals in sorted(
        providers.items(), key=lambda item: (-item[1].summary()["counted_usd"], item[0]))]
    return {"start_date": start, "end_date": end, "days_with_entries": len(observed_days),
            "today": today.summary(), "period": period.summary(), "by_provider": breakdown}


async def by_provider(session: AsyncSession, *, days: Iterable[str]) -> dict[str, float]:
    rows = await session.execute(
        select(SpendEntry.provider, func.coalesce(func.sum(SpendEntry.amount_usd), 0.0))
        .where(SpendEntry.day.in_(list(days)), SpendEntry.status.in_(COUNTED)).group_by(SpendEntry.provider))
    return {str(p): round(float(v or 0.0), 4) for p, v in rows}


__all__ = ["COUNTED", "NOT_SENT_ERRORS", "STALE_RESERVATION", "BudgetExceeded", "Reservation", "SpendScope",
           "by_provider", "current_scope", "day_of", "ledger_summary", "reserve", "spend_scope", "spent_today",
           "sweep_stale_reservations"]
