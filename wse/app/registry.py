"""Cross-campaign business registry: one :class:`~wse.app.models.Business` per real-world business.

Every lead's identity keys (its dedupe key and the ``src:<source>:<id>`` keys kept in ``provenance["keys"]``;
the same keys discovery already matches leads on, see :mod:`wse.app.discovery.merge`) are registered in
``business_keys``, whose primary key is the key itself: a key belongs to exactly one business, even when two
campaigns run at once. A lead whose keys reach two businesses joins them (the older one survives and takes the
other's keys and leads).

What the registry is used for, and why a wrong match can only *hold back* a business, never cause contact:

* :func:`blocking_keys` (discovery): a business another campaign already holds, verified, pitched, or recently
  ruled out (a website, closed, chain, an opt-out...) is not discovered again (:data:`REUSE_DAYS` for
  website and liveness verdicts; opt-outs never expire).
* :func:`sibling_lead_ids` (outreach and previews): an opt-out or a sequence on any lead of the business
  covers its leads in every other campaign.

Leads created before the registry are linked by :func:`link_unlinked`, which the scheduler runs every tick.
"""
from __future__ import annotations

import logging
from collections.abc import Iterable, Mapping, Sequence
from datetime import datetime, timedelta

from sqlalchemy import delete, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from .models import Business, BusinessKey, BusinessLead, Campaign, CampaignStatus, utcnow
from .states import LeadState, ReasonCode

log = logging.getLogger(__name__)

#: How long another campaign's website or liveness verdict stands before the business may be checked again.
REUSE_DAYS = 90
#: Values per ``IN (...)`` query (well under SQLite's bound-parameter limit).
_CHUNK = 500
#: Leads linked per :func:`link_unlinked` call.
LINK_BATCH = 500

#: Disqualifications that say nothing about the business itself: they never block it elsewhere.
NON_BLOCKING_REASONS = frozenset({
    ReasonCode.DUPLICATE.value, ReasonCode.LOW_CONFIDENCE.value, ReasonCode.UNRESOLVED.value,
    ReasonCode.RETRY_TRANSIENT.value, ReasonCode.SELF_TEST.value,
})
#: The business asked not to be contacted (MANUAL: the operator recorded "not interested"), or its address is dead:
#: blocks it for good.
PERMANENT_REASONS = frozenset({ReasonCode.OPTED_OUT.value, ReasonCode.SUPPRESSED.value, ReasonCode.BOUNCED.value,
                               ReasonCode.MANUAL.value})
#: States a lead of a stopped campaign may sit in without ever having been worked on.
_UNWORKED = frozenset({LeadState.DISCOVERED, LeadState.VERIFYING})
_STOPPED = frozenset({CampaignStatus.CANCELLED, CampaignStatus.FAILED})


def identity_keys(lead: BusinessLead) -> list[str]:
    """The lead's identity keys: its dedupe key plus every key in ``provenance["keys"]``."""
    keys = {str(lead.dedupe_key)} if lead.dedupe_key else set()
    extra = (lead.provenance or {}).get("keys") if isinstance(lead.provenance, Mapping) else None
    if isinstance(extra, list):
        keys.update(str(k)[:255] for k in extra if k)
    return sorted(keys)


async def _key_owners(session: AsyncSession, keys: Sequence[str]) -> dict[str, str]:
    owners: dict[str, str] = {}
    for start in range(0, len(keys), _CHUNK):
        rows = await session.execute(select(BusinessKey.key, BusinessKey.business_id)
                                     .where(BusinessKey.key.in_(list(keys[start:start + _CHUNK]))))
        owners.update({str(k): str(b) for k, b in rows})
    return owners


async def _join(session: AsyncSession, ids: set[str]) -> str:
    """Join the businesses ``ids`` into the oldest one and return its id."""
    survivor = await session.scalar(select(Business.id).where(Business.id.in_(sorted(ids)))
                                    .order_by(Business.created_at, Business.id).limit(1))
    if survivor is None:
        raise LookupError("none of the businesses to join exists")
    others = sorted(ids - {survivor})
    if others:
        await session.execute(update(BusinessKey).where(BusinessKey.business_id.in_(others))
                              .values(business_id=survivor))
        await session.execute(update(BusinessLead).where(BusinessLead.business_id.in_(others))
                              .values(business_id=survivor).execution_options(synchronize_session="fetch"))
        await session.execute(delete(Business).where(Business.id.in_(others)))
        log.info("registry: joined %d business(es) into %s", len(others), survivor)
    return str(survivor)


async def _link_once(session: AsyncSession, lead: BusinessLead, keys: list[str]) -> str:
    owners = await _key_owners(session, keys)
    ids = set(owners.values())
    if lead.business_id:
        ids.add(lead.business_id)
    if ids:
        business_id = await _join(session, ids)
    else:
        business = Business(name=(lead.name or "")[:300], city=lead.city)
        session.add(business)
        await session.flush()
        business_id = business.id
    for key in keys:
        if owners.get(key) is None:
            session.add(BusinessKey(key=key, business_id=business_id))
    lead.business_id = business_id
    await session.flush()
    return business_id


async def link_lead(session: AsyncSession, lead: BusinessLead) -> str | None:
    """Register ``lead``'s identity keys and point it at its business (joining businesses its keys bridge).
    Safe when another session registers the same keys at the same time: the losing insert is retried."""
    keys = identity_keys(lead)
    if not keys:
        return None
    for attempt in range(3):
        try:
            async with session.begin_nested():
                return await _link_once(session, lead, keys)
        except IntegrityError:
            if attempt == 2:
                raise
            # The savepoint rollback expired the lead's attributes: reload them (lazy loads cannot run under asyncio).
            await session.refresh(lead)
    return None  # pragma: no cover - the loop returns or raises


async def link_leads(session: AsyncSession, leads: Iterable[BusinessLead]) -> int:
    """:func:`link_lead` for each lead; returns how many were linked."""
    linked = 0
    for lead in leads:
        if await link_lead(session, lead) is not None:
            linked += 1
    return linked


async def link_unlinked(session: AsyncSession, *, limit: int = LINK_BATCH) -> int:
    """Link up to ``limit`` leads that have no business yet (oldest first) and commit. Returns how many."""
    leads = (await session.scalars(select(BusinessLead).where(BusinessLead.business_id.is_(None))
                                   .order_by(BusinessLead.created_at, BusinessLead.id).limit(limit))).all()
    if not leads:
        return 0
    linked = await link_leads(session, leads)
    await session.commit()
    return linked


def _blocks(state: LeadState, reason: str | None, changed_at: datetime | None, campaign_status: CampaignStatus,
            now: datetime) -> bool:
    """Whether another campaign's lead in this state stops the business being taken on again."""
    if state == LeadState.DISQUALIFIED:
        reason = reason or ""
        if reason in NON_BLOCKING_REASONS:
            return False
        if reason in PERMANENT_REASONS:
            return True
        return changed_at is not None and changed_at >= now - timedelta(days=REUSE_DAYS)
    return not (state in _UNWORKED and campaign_status in _STOPPED)


async def blocking_keys(session: AsyncSession, keys: Iterable[str], campaign_id: str, *,
                        now: datetime | None = None) -> dict[str, str]:
    """``{key: lead_id}`` for the keys whose business another campaign holds (see :func:`_blocks`): the lead id
    is one of that campaign's leads, for the record. Keys of businesses nobody else holds are left out."""
    now = now or utcnow()
    owners = await _key_owners(session, sorted(set(keys)))
    if not owners:
        return {}
    business_ids = sorted(set(owners.values()))
    blocked: dict[str, str] = {}
    for start in range(0, len(business_ids), _CHUNK):
        rows = await session.execute(
            select(BusinessLead.business_id, BusinessLead.id, BusinessLead.state, BusinessLead.reason_code,
                   BusinessLead.state_changed_at, Campaign.status)
            .join(Campaign, Campaign.id == BusinessLead.campaign_id)
            .where(BusinessLead.business_id.in_(business_ids[start:start + _CHUNK]),
                   BusinessLead.campaign_id != campaign_id)
            .order_by(BusinessLead.created_at, BusinessLead.id))
        for business_id, lead_id, state, reason, changed_at, status in rows:
            if str(business_id) not in blocked and _blocks(LeadState(state), reason, changed_at,
                                                           CampaignStatus(status), now):
                blocked[str(business_id)] = str(lead_id)
    return {key: blocked[bid] for key, bid in owners.items() if bid in blocked}


async def held_elsewhere(session: AsyncSession, leads: Iterable[tuple[str, str, str]], *, now: datetime | None = None
                         ) -> set[str]:
    """Of ``(lead id, business id, campaign id)``: the leads whose business another campaign holds or ruled out (the
    rule of :func:`blocking_keys`)."""
    now = now or utcnow()
    wanted = list(leads)
    business_ids = sorted({business_id for _, business_id, _ in wanted})
    holders: dict[str, set[str]] = {}
    for start in range(0, len(business_ids), _CHUNK):
        rows = await session.execute(
            select(BusinessLead.business_id, BusinessLead.campaign_id, BusinessLead.state, BusinessLead.reason_code,
                   BusinessLead.state_changed_at, Campaign.status)
            .join(Campaign, Campaign.id == BusinessLead.campaign_id)
            .where(BusinessLead.business_id.in_(business_ids[start:start + _CHUNK])))
        for business_id, campaign_id, state, reason, changed_at, status in rows:
            if _blocks(LeadState(state), reason, changed_at, CampaignStatus(status), now):
                holders.setdefault(str(business_id), set()).add(str(campaign_id))
    return {lead_id for lead_id, business_id, campaign_id in wanted if holders.get(business_id, set()) - {campaign_id}}


async def sibling_lead_ids(session: AsyncSession, lead_id: str | None) -> list[str]:
    """Ids of the other leads (any campaign) of ``lead_id``'s business; empty when it is not linked."""
    if not lead_id:
        return []
    business_id = await session.scalar(select(BusinessLead.business_id).where(BusinessLead.id == lead_id))
    if business_id is None:
        return []
    rows = await session.scalars(select(BusinessLead.id).where(BusinessLead.business_id == business_id,
                                                               BusinessLead.id != lead_id))
    return sorted(str(r) for r in rows)


async def siblings_by_lead(session: AsyncSession, lead_ids: Iterable[str]) -> dict[str, list[str]]:
    """:func:`sibling_lead_ids` for many leads in two queries per chunk: ``{lead_id: [other lead ids]}``."""
    wanted = sorted(set(lead_ids))
    business_of: dict[str, str] = {}
    for start in range(0, len(wanted), _CHUNK):
        rows = await session.execute(select(BusinessLead.id, BusinessLead.business_id)
                                     .where(BusinessLead.id.in_(wanted[start:start + _CHUNK]),
                                            BusinessLead.business_id.is_not(None)))
        business_of.update({str(i): str(b) for i, b in rows})
    members: dict[str, list[str]] = {}
    business_ids = sorted(set(business_of.values()))
    for start in range(0, len(business_ids), _CHUNK):
        rows = await session.execute(select(BusinessLead.business_id, BusinessLead.id)
                                     .where(BusinessLead.business_id.in_(business_ids[start:start + _CHUNK])))
        for business_id, lead_id in rows:
            members.setdefault(str(business_id), []).append(str(lead_id))
    return {lead_id: sorted(x for x in members.get(business_of[lead_id], []) if x != lead_id)
            for lead_id in wanted if lead_id in business_of}


__all__ = ["LINK_BATCH", "NON_BLOCKING_REASONS", "PERMANENT_REASONS", "REUSE_DAYS", "blocking_keys", "held_elsewhere",
           "identity_keys", "link_lead", "link_leads", "link_unlinked", "sibling_lead_ids", "siblings_by_lead"]
