"""Conservative cross-campaign identity registry, never a destructive entity merge.

Provider identifiers and corroborated name/phone keys are candidates only. Exact name and compatible
location are required before reusing a peer. Weak city/name and geographic-cell keys never propagate
suppression, contact history or evidence. No external calls, no added provider data.
"""
from __future__ import annotations

from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta

from sqlalchemy import and_, or_, select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.sql.elements import ColumnElement

from wse.text import name_key

from .models import BusinessIdentityAlias, BusinessLead, Suppression, SuppressionKind, VerificationEvidence, WebsiteStatus

TRUSTED_SOURCES = frozenset({"osm", "overture", "google"})
SITE_HINT_MAX_AGE = timedelta(days=14)
_BATCH = 200


def identity_keys(lead: BusinessLead) -> frozenset[str]:
    if lead.source not in TRUSTED_SOURCES:
        return frozenset()
    keys = {f"src:{lead.source}:{lead.source_id}"} if lead.source_id else set()
    raw = (lead.provenance or {}).get("keys")
    if isinstance(raw, list):
        for key in raw:
            if isinstance(key, str):
                parts = key.split(":", 2)
                if len(parts) == 3 and parts[0] == "src" and parts[1] in TRUSTED_SOURCES and parts[2]:
                    keys.add(key)
    if lead.dedupe_key.startswith("np:"):
        keys.add(lead.dedupe_key)
    return frozenset(key for key in keys if len(key) <= 300)


def _same_location(a: BusinessLead, b: BusinessLead, *, strong: bool) -> bool:
    # Unknown fields do not contradict a stable provider ID. Name/phone alone is weaker: require explicit
    # same country, street and postcode so a shared office number cannot merge two branches.
    for field in ("country", "city", "region", "postcode", "street"):
        left = str(getattr(a, field) or "").strip().casefold()
        right = str(getattr(b, field) or "").strip().casefold()
        if left and right and left != right:
            return False
        if not strong and field in ("country", "street", "postcode") and not (left and right):
            return False
    return True


def same_business(a: BusinessLead, b: BusinessLead) -> bool:
    if a.id == b.id or not name_key(a.name) or name_key(a.name) != name_key(b.name):
        return False
    shared = identity_keys(a) & identity_keys(b)
    if not shared:
        return False
    return _same_location(a, b, strong=any(key.startswith("src:") for key in shared))


async def register_aliases(session: AsyncSession, leads: Iterable[BusinessLead]) -> None:
    """Incrementally register only durable identity keys; repeated discovery is idempotent."""
    rows = [{"key": key, "lead_id": lead.id} for lead in leads for key in sorted(identity_keys(lead))]
    if not rows:
        return
    dialect = session.get_bind().dialect.name
    insert = pg_insert if dialect == "postgresql" else sqlite_insert
    for start in range(0, len(rows), _BATCH):
        stmt = insert(BusinessIdentityAlias).values(rows[start:start + _BATCH]).on_conflict_do_nothing()
        await session.execute(stmt)


async def peers(session: AsyncSession, lead: BusinessLead) -> list[BusinessLead]:
    keys = identity_keys(lead)
    if not keys:
        return []
    aliases = select(BusinessIdentityAlias.lead_id).where(BusinessIdentityAlias.key.in_(sorted(keys)))
    clauses: list[ColumnElement[bool]] = [BusinessLead.id.in_(aliases)]
    # Direct indexed fallbacks cover imported rows before their aliases are registered.
    for key in keys:
        if key.startswith("src:"):
            _, source, source_id = key.split(":", 2)
            clauses.append(and_(BusinessLead.source == source, BusinessLead.source_id == source_id))
        else:
            clauses.append(BusinessLead.dedupe_key == key)
    rows = await session.scalars(select(BusinessLead).where(BusinessLead.id != lead.id, or_(*clauses)))
    return [other for other in rows if same_business(lead, other)]


async def suppressed_peer_ids(session: AsyncSession, leads: Sequence[BusinessLead]) -> set[str]:
    """Batched suppression propagation for export: O(lead + suppression identity keys), not N+1."""
    candidates: dict[str, list[BusinessLead]] = {}
    for lead in leads:
        for key in identity_keys(lead):
            candidates.setdefault(key, []).append(lead)
    if not candidates:
        return set()
    rows = await session.scalars(select(BusinessLead).join(
        Suppression, and_(Suppression.kind == SuppressionKind.LEAD, Suppression.value == BusinessLead.id))
        .where(BusinessLead.source.in_(sorted(TRUSTED_SOURCES))))
    blocked: set[str] = set()
    for suppressed in rows:
        for key in identity_keys(suppressed):
            for lead in candidates.get(key, ()):
                if same_business(lead, suppressed):
                    blocked.add(lead.id)
    return blocked


@dataclass(frozen=True, slots=True)
class SiteHint:
    lead_id: str
    evidence_id: str
    url: str
    observed_at: datetime


async def recent_site_hint(session: AsyncSession, lead: BusinessLead, *, now: datetime,
                           verifier_version: str) -> SiteHint | None:
    """A recent positive first-party observation is a candidate URL, not a cached absence verdict."""
    related = [p for p in await peers(session, lead)
               if p.website_status in (WebsiteStatus.VERIFIED_SITE, WebsiteStatus.POOR_SITE)
               and not (p.provenance or {}).get("reverify")]
    if not related:
        return None
    ids = [p.id for p in related]
    rows = await session.scalars(select(VerificationEvidence).where(
        VerificationEvidence.lead_id.in_(ids), VerificationEvidence.kind == "decision",
        VerificationEvidence.source == "verifier", VerificationEvidence.created_at >= now - SITE_HINT_MAX_AGE,
        VerificationEvidence.created_at <= now).order_by(VerificationEvidence.created_at.desc(),
                                                         VerificationEvidence.id.desc()))
    seen: set[str] = set()
    for row in rows:
        if row.lead_id in seen:
            continue
        seen.add(row.lead_id)
        detail = row.detail if isinstance(row.detail, Mapping) else {}
        url = detail.get("website_url")
        if (detail.get("version") == verifier_version and detail.get("status") in
                ("VERIFIED_SITE", "POOR_SITE") and isinstance(url, str) and url.startswith(("http://", "https://"))):
            return SiteHint(row.lead_id, row.id, url, row.created_at)
    return None
