"""Evidence-backed release gates for live outreach.

:func:`wse.app.outreach.pitch.live_blockers` checks settings only: a mailbox, an address, a secret. Settings say what
*could* work, not what *has* worked. These gates add blockers that need recorded evidence before the first live pitch:

* **lead accuracy** — the latest ``audit-score`` (a human-labelled, blinded sample with known-site controls) passed
  its threshold within :data:`CALIBRATION_MAX_AGE`; a model or the engine itself can never supply that evidence;
* **backups** — with SQLite, a daily backup finished within :data:`BACKUP_MAX_AGE`;
* **payments** — when Stripe is configured, a recent, engine-created sandbox checkout for the owner's test
  business completed through the signed webhook endpoint on this public URL; a simulated payment cannot pass;
* **sender authentication** — the sending domain (``OPERATOR_REPLY_EMAIL``) publishes SPF and DMARC records.

Each blocker is a plain, secret-free sentence naming the owner action. Nothing here sends, charges or spends.
"""
from __future__ import annotations

import hashlib
from collections.abc import Awaitable, Callable, Mapping
from datetime import UTC, datetime, timedelta
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from . import backups
from .models import ConversionEvent, ConversionKind, SystemState, utcnow
from .settings import Settings

CALIBRATION_KEY = "calibration"
CALIBRATION_MAX_AGE = timedelta(days=90)
BACKUP_MAX_AGE = timedelta(hours=36)
STRIPE_PROOF_MAX_AGE = timedelta(days=30)

#: ``name -> TXT strings`` (empty when there are none or the lookup failed).
TxtLookup = Callable[[str], Awaitable[list[str]]]


async def record_calibration(session: AsyncSession, report: Mapping[str, Any], worksheet: bytes, *,
                             now: datetime | None = None) -> dict[str, Any]:
    """Persist the outcome of one ``audit-score`` run (aggregates only: no business names or labels). Does not
    commit. A rejected worksheet is recorded as not passing."""
    now = now or utcnow()
    threshold = report.get("threshold") or {}
    overall = report.get("false_absence_overall") or {}
    value = {"at": now.isoformat(), "status": report.get("status"),
             "passes": bool(report.get("status") == "ok" and threshold.get("passes") is True),
             "why": threshold.get("why") or "the worksheet was rejected: fix the listed rows and score it again",
             "decided": overall.get("n"), "ci95_upper": (overall.get("ci95") or [None, None])[1],
             "max_false_absence": threshold.get("max_false_absence"),
             "worksheet_sha256": hashlib.sha256(worksheet).hexdigest()}
    row = await session.get(SystemState, CALIBRATION_KEY, populate_existing=True)
    if row is None:
        session.add(SystemState(key=CALIBRATION_KEY, value=value, version=1, updated_at=now))
    else:
        row.value, row.version, row.updated_at = value, row.version + 1, now
    return value


def _parse(raw: Any) -> datetime | None:
    try:
        at = datetime.fromisoformat(str(raw))
    except ValueError:
        return None
    return at.astimezone(UTC).replace(tzinfo=None) if at.tzinfo is not None else at


async def calibration_blocker(session: AsyncSession, *, now: datetime) -> str | None:
    row = await session.get(SystemState, CALIBRATION_KEY, populate_existing=True)
    value = dict(row.value or {}) if row is not None else {}
    if not value:
        return ("lead accuracy is not measured: label an audit worksheet (audit-export) and score it (audit-score); "
                "live pitches need a passing, human-labelled sample")
    if not value.get("passes"):
        return f"the last lead-accuracy audit did not pass: {value.get('why') or 'see audit-score'}"
    at = _parse(value.get("at"))
    current = _parse(now)
    if at is None or current is None or not timedelta(0) <= current - at <= CALIBRATION_MAX_AGE:
        return f"the last passing lead-accuracy audit is older than {CALIBRATION_MAX_AGE.days} days: audit again"
    return None


async def backup_blocker(session: AsyncSession, settings: Settings, *, now: datetime) -> str | None:
    if backups.sqlite_path(settings) is None:
        return None  # PostgreSQL: backups are the database host's job, and the engine cannot see them
    state = await backups.status(session, settings)
    last = state.get("last_at")
    if last is None:
        return "no backup has finished yet: the engine backs up daily; check the System page"
    last = last.replace(tzinfo=None) if last.tzinfo is not None else last
    if now.replace(tzinfo=None) - last > BACKUP_MAX_AGE:
        return f"the newest backup is older than {int(BACKUP_MAX_AGE.total_seconds() // 3600)} hours: check the " \
               "System page"
    return None


async def stripe_blocker(session: AsyncSession, settings: Settings, *, now: datetime | None = None) -> str | None:
    if not settings.stripe_secret_key:
        return None  # no API checkout; payment links/manual collection have separate operational checks
    current = now or utcnow()
    tested = await session.scalar(select(ConversionEvent.id).where(
        ConversionEvent.kind == ConversionKind.PAYMENT,
        ConversionEvent.source == "stripe",
        ConversionEvent.payload["livemode"].as_boolean().is_(False),
        ConversionEvent.payload["sandbox_checkout_verified"].as_boolean().is_(True),
        ConversionEvent.payload["verified_checkout_base_url"].as_string() == settings.public_base_url.rstrip("/"),
        ConversionEvent.created_at >= current - STRIPE_PROOF_MAX_AGE,
        ConversionEvent.created_at <= current).limit(1))
    if tested is None:
        return ("no verified Stripe sandbox checkout in the last 30 days: complete an actual test-key checkout "
                "for the Self-test business and receive its signed webhook on this public URL; simulation is not proof")
    return None


def sending_domain(settings: Settings) -> str | None:
    address = (settings.operator_reply_email or "").strip()
    return address.rsplit("@", 1)[1].lower().rstrip(".") if "@" in address else None


async def aiodns_txt(name: str) -> list[str]:
    """TXT strings for ``name``; empty on NXDOMAIN, no data or any lookup failure (a failure must not pass)."""
    import aiodns
    from aiodns.error import DNSError

    resolver = aiodns.DNSResolver(timeout=3.0, tries=2)
    try:
        result = await resolver.query_dns(name, "TXT")
    except (DNSError, UnicodeError, ValueError):
        return []
    finally:
        await resolver.close()
    out: list[str] = []
    for record in getattr(result, "answer", ()):
        raw = getattr(getattr(record, "data", None), "data", None)
        if isinstance(raw, bytes):
            out.append(raw.decode("utf-8", "replace"))
    return out


async def sender_blocker(settings: Settings, lookup: TxtLookup) -> str | None:
    domain = sending_domain(settings)
    if domain is None:
        return None  # OPERATOR_REPLY_EMAIL missing: the settings check already names it
    spf = any(t.strip().lower().startswith("v=spf1") for t in await lookup(domain))
    dmarc = any(t.strip().lower().startswith("v=dmarc1") for t in await lookup(f"_dmarc.{domain}"))
    missing = [name for name, ok in (("SPF", spf), ("DMARC", dmarc)) if not ok]
    if missing:
        return (f"the sending domain {domain} has no {' or '.join(missing)} record: publish it (and DKIM, from "
                "your mail provider) so pitches are authenticated")
    return None


async def evidence_blockers(session: AsyncSession, settings: Settings, *, now: datetime | None = None,
                            txt: TxtLookup | None = None) -> list[str]:
    """Evidence still missing before live outreach (empty: every gate has its evidence)."""
    now = now or utcnow()
    found = [await calibration_blocker(session, now=now), await backup_blocker(session, settings, now=now),
             await stripe_blocker(session, settings, now=now), await sender_blocker(settings, txt or aiodns_txt)]
    return [b for b in found if b]


__all__ = ["BACKUP_MAX_AGE", "CALIBRATION_KEY", "CALIBRATION_MAX_AGE", "aiodns_txt", "evidence_blockers",
           "record_calibration", "sending_domain"]
