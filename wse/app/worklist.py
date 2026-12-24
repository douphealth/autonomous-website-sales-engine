"""The owner's two short lists: whom to contact first, and which businesses a person has to look up.

* :func:`today`: businesses that passed the website check, have a preview and were not contacted yet, the most
  worthwhile first, each with the reason in plain words. The order uses observed facts only (never a chance of
  success): a way to reach them, then what is wrong with their web presence (a website that does not open, an
  outdated one, only a social page, none found), then the commercial score.
* :func:`to_check`: businesses the free checks could not settle (``LOW_CONFIDENCE``, ``UNRESOLVED``). Without a paid
  search provider many end here although they are perfectly good leads, and a person who searches for the name settles
  each in seconds. :func:`record_site_check` records the owner's answer: "no website" is the completed independent
  check the claim needs, so the business goes on to its preview; "has a website" rules it out in later campaigns too.

The engine never opens the search link itself (search engines do not permit automated queries): the owner does, by
hand. An owner-checked business keeps the neutral wording in its messages: only a completed provider search lets a
message say "no website" (``outreach.guards.has_independent_absence_check``).

:func:`record_mark` keeps the owner's own notes ("seen", "called") on a lead; they change neither its state nor the
lists.
"""
from __future__ import annotations

from collections.abc import Collection, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, Literal
from urllib.parse import quote_plus

from sqlalchemy import and_, or_, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import aliased

from . import registry
from .models import (
    BusinessLead,
    Campaign,
    CampaignStatus,
    Channel,
    OutreachMessage,
    OutreachStatus,
    PreviewSite,
    VerificationEvidence,
    WebsiteStatus,
    utcnow,
)
from .outreach.guards import has_independent_absence_check
from .previews.suppression import keys_for_lead, matching_keys, suppression_kind, with_siblings
from .selftest import real_leads
from .states import UNSETTLED_REASONS, LeadState, ReasonCode, settle_by_owner
from .verify.scoring import review_signals, source_count

Action = Literal["call", "write", "none"]
Result = Literal["no_website", "has_website"]
Mark = Literal["seen", "called", "none"]

#: States of a lead that has its preview and may still wait for its first contact (PITCHED: in practice mode only).
READY_STATES = (LeadState.PREVIEW_BUILT, LeadState.ENRICHED, LeadState.OUTREACH_QUEUED, LeadState.PITCHED)
#: What is wrong with the web presence, the easiest to show the business first.
NEED_ORDER: Mapping[WebsiteStatus, int] = {
    WebsiteStatus.BROKEN_SITE: 0, WebsiteStatus.PARKED: 0, WebsiteStatus.POOR_SITE: 1, WebsiteStatus.SOCIAL_ONLY: 2,
    WebsiteStatus.NO_SITE: 3}
#: Messages worth showing on a card.
WRITTEN = (OutreachStatus.QUEUED, OutreachStatus.APPROVED, OutreachStatus.SENT_DRY_RUN)
#: Leads considered per list (the best by score); far more than one person can work through in a day.
MAX_CONSIDERED = 2000
SEARCH_URL = "https://www.google.com/search?q="
#: Evidence kind and source of the owner's own check.
OWNER_CHECK = "owner_check"
OWNER = "owner"
_PROBES = ("listed_website", "candidate_site", "search_site")
#: Probe outcomes that leave the question open (a page the engine saw but could not judge).
_OPEN_OUTCOMES = frozenset({"unverifiable", "ambiguous", "transient"})


class SiteCheckRefused(Exception):
    """The owner's check does not fit the lead (HTTP 409); the message says why."""


@dataclass(frozen=True, slots=True)
class Item:
    lead: BusinessLead
    campaign: Campaign
    why: tuple[str, ...]
    action: Action = "none"
    maybe: tuple[str, ...] = ()

    @property
    def search_url(self) -> str:
        return search_url(self.lead)


@dataclass(frozen=True, slots=True)
class Page:
    total: int
    items: list[Item] = field(default_factory=list)


# ------------------------------------------------------------------------------------------------ plain words
def action_for(phone: str | None, email: str | None) -> Action:
    return "call" if phone else "write" if email else "none"


def _need(lead: BusinessLead, evidence: Sequence[VerificationEvidence]) -> str:
    status = WebsiteStatus(lead.website_status)
    if status == WebsiteStatus.BROKEN_SITE:
        return "The website in their listing does not open."
    if status == WebsiteStatus.PARKED:
        return "The web address in their listing shows only a parking page."
    if status == WebsiteStatus.POOR_SITE:
        audit = (lead.provenance or {}).get("website_audit")
        issues = audit.get("issues") if isinstance(audit, Mapping) else None
        found = [str(i.get("description") or "").strip().rstrip(".") for i in issues or [] if isinstance(i, Mapping)]
        listed = "; ".join(text for text in found[:2] if text)
        return f"Their website is outdated: {listed}." if listed else "Their website is outdated."
    if status == WebsiteStatus.SOCIAL_ONLY:
        return "They only have a page on a social network or in a directory."
    if has_independent_absence_check(lead, evidence):
        return "A web search and the free checks found no website."
    if any(row.kind == OWNER_CHECK and row.outcome == "no_website" for row in evidence):
        return "You looked them up and found no website."
    return "The free checks found no website."


def _reasons(lead: BusinessLead, evidence: Sequence[VerificationEvidence]) -> tuple[str, ...]:
    out = [_need(lead, evidence)]
    if lead.phone and lead.email:
        out.append("Phone number and e-mail address known.")
    elif lead.phone:
        out.append("Phone number known.")
    elif lead.email:
        out.append("E-mail address known, no phone number.")
    else:
        out.append("No phone number or e-mail address found yet.")
    provenance = lead.provenance or {}
    rating, reviews = review_signals(provenance)
    if reviews:
        out.append(f"{reviews} review{'s' if reviews != 1 else ''}"
                   + (f", {rating:.1f} of 5 stars." if rating is not None else "."))
    sources = source_count(lead.source, provenance)
    if sources >= 2:
        out.append(f"Listed in {sources} directories.")
    return tuple(out)


_BY_NOTE = (
    ("could not be ruled out", "A website that may be theirs exists, but the engine could not tell."),
    ("listed site is live", "The website in their listing opens, but the engine could not tell whether it is theirs."),
    ("could not be parsed", "The web address in their listing is not readable."),
    ("no independent check", "No website was found, but no independent check could confirm it."),
)


def _open_question(reason: str | None, notes: Sequence[Any]) -> str:
    if reason == ReasonCode.UNRESOLVED:
        return "A website that may be theirs did not answer, even after several tries."
    text = " ".join(str(n) for n in notes)
    return next((words for note, words in _BY_NOTE if note in text),
                "The free checks found no website, but they were not sure enough.")


def search_url(lead: BusinessLead) -> str:
    """A web search for the business, for the owner to open by hand."""
    return SEARCH_URL + quote_plus(" ".join(part for part in (lead.name, lead.city, lead.region) if part))


# ------------------------------------------------------------------------------------------------ whom to contact
def _contacted(lead: Any) -> Any:
    """A message was really sent, or a call outcome recorded (practice-mode messages do not count)."""
    return select(OutreachMessage.id).where(OutreachMessage.lead_id == lead.id,
                                            OutreachMessage.status == OutreachStatus.SENT).exists()


async def _evidence(session: AsyncSession, lead_ids: Collection[str]) -> dict[str, list[VerificationEvidence]]:
    out: dict[str, list[VerificationEvidence]] = {lead_id: [] for lead_id in lead_ids}
    if out:
        for row in await session.scalars(select(VerificationEvidence)
                                         .where(VerificationEvidence.lead_id.in_(list(out)))
                                         .order_by(VerificationEvidence.created_at, VerificationEvidence.id)):
            out[row.lead_id].append(row)
    return out


async def latest_messages(session: AsyncSession, lead_ids: Sequence[str]) -> dict[str, OutreachMessage]:
    """The newest letter or call script written for each lead and not cancelled, failed or suppressed: waiting, or
    from a practice run."""
    out: dict[str, OutreachMessage] = {}
    if lead_ids:
        for row in await session.scalars(
                select(OutreachMessage).where(OutreachMessage.lead_id.in_(list(lead_ids)),
                                              OutreachMessage.status.in_(WRITTEN))
                .order_by(OutreachMessage.created_at, OutreachMessage.id)):
            out[row.lead_id] = row
    return out


def marks(lead: BusinessLead) -> dict[str, str | None]:
    """The owner's notes on a lead: when it was marked as seen and as called."""
    kept = (lead.provenance or {}).get("marks")
    kept = kept if isinstance(kept, Mapping) else {}
    return {f"{name}_at": kept.get(name) if isinstance(kept.get(name), str) else None for name in ("seen", "called")}


async def record_mark(session: AsyncSession, lead: BusinessLead, mark: Mark, *, now: datetime | None = None) -> bool:
    """Note that the owner has seen or called a business, or take both notes back (``none``). True when something
    changed. Does not commit."""
    await session.refresh(lead, ["provenance"])
    provenance = dict(lead.provenance or {})
    before = provenance.pop("marks", None)
    if mark != "none":
        kept = dict(before) if isinstance(before, Mapping) else {}
        provenance["marks"] = {**kept, mark: (now or utcnow()).isoformat()}
    elif not before:
        return False
    lead.provenance = provenance
    await session.flush()
    return True


async def _load(session: AsyncSession, lead_ids: Sequence[str]) -> dict[str, tuple[BusinessLead, Campaign]]:
    if not lead_ids:
        return {}
    rows = await session.execute(select(BusinessLead, Campaign).join(Campaign, Campaign.id == BusinessLead.campaign_id)
                                 .where(BusinessLead.id.in_(list(lead_ids))))
    return {lead.id: (lead, campaign) for lead, campaign in rows}


async def today(session: AsyncSession, *, limit: int = 20, now: datetime | None = None) -> Page:
    """The businesses to contact first (see the module docstring). ``total`` counts all that are ready."""
    now = now or utcnow()
    other = aliased(BusinessLead)
    settled_elsewhere = select(other.id).where(
        other.business_id == BusinessLead.business_id, other.id != BusinessLead.id,
        or_(other.state.in_([LeadState.REPLIED, LeadState.CLOSED]), _contacted(other),
            and_(other.state == LeadState.DISQUALIFIED,
                 other.reason_code.in_(sorted(registry.PERMANENT_REASONS))))).exists()
    called = select(OutreachMessage.id).where(  # nobody answered: the task comes back at its own time
        OutreachMessage.lead_id == BusinessLead.id, OutreachMessage.channel == Channel.CALL,
        OutreachMessage.status == OutreachStatus.QUEUED, OutreachMessage.scheduled_at > now).exists()
    previewed = select(PreviewSite.id).where(PreviewSite.lead_id == BusinessLead.id,
                                             PreviewSite.qa_passed.is_(True)).exists()
    rows = (await session.execute(
        select(BusinessLead.id, BusinessLead.business_id, BusinessLead.website_status, BusinessLead.phone,
               BusinessLead.email, BusinessLead.commercial_score, BusinessLead.state_changed_at)
        .join(Campaign, Campaign.id == BusinessLead.campaign_id)
        .where(BusinessLead.state.in_(READY_STATES), Campaign.status != CampaignStatus.CANCELLED, real_leads(),
               BusinessLead.website_status.in_(list(NEED_ORDER)), previewed, ~_contacted(BusinessLead), ~called,
               ~settled_elsewhere)
        .order_by(BusinessLead.commercial_score.desc().nulls_last(), BusinessLead.id).limit(MAX_CONSIDERED))).all()
    ranked = sorted(rows, key=lambda r: (action_for(r.phone, r.email) == "none",
                                         NEED_ORDER[WebsiteStatus(r.website_status)], -(r.commercial_score or 0),
                                         -r.state_changed_at.timestamp(), r.id))
    ids: list[str] = []
    seen: set[str] = set()
    for row in ranked:  # a business found by two campaigns is one entry
        if row.business_id is None or row.business_id not in seen:
            ids.append(row.id)
            seen.add(row.business_id or row.id)
    total = len(ids)
    items: list[Item] = []
    for start in range(0, len(ids), limit):
        block = ids[start:start + limit]
        loaded = await _load(session, block)
        keys = await with_siblings(session, {i: keys_for_lead(lead) for i, (lead, _) in loaded.items()})
        hits = await matching_keys(session, {key for wanted in keys.values() for key in wanted})
        free = [i for i in block if i in loaded and not keys[i] & hits]
        total -= len(block) - len(free)  # on the do-not-contact list
        free = free[:limit - len(items)]
        evidence = await _evidence(session, free)
        for lead_id in free:
            lead, campaign = loaded[lead_id]
            items.append(Item(lead, campaign, _reasons(lead, evidence[lead_id]), action_for(lead.phone, lead.email)))
        if len(items) >= limit:
            break
    return Page(total, items)


# ------------------------------------------------------------------------------------------------ whom to look up
async def _unsettled_ids(session: AsyncSession) -> list[str]:
    """Leads whose website question is open, the best score first, one per business; businesses that another
    campaign already handles or ruled out are left out."""
    rows = (await session.execute(
        select(BusinessLead.id, BusinessLead.business_id, BusinessLead.campaign_id)
        .join(Campaign, Campaign.id == BusinessLead.campaign_id)
        .where(BusinessLead.state == LeadState.DISQUALIFIED,
               BusinessLead.reason_code.in_(sorted(r.value for r in UNSETTLED_REASONS)),
               Campaign.status != CampaignStatus.CANCELLED, real_leads())
        .order_by(BusinessLead.commercial_score.desc().nulls_last(), BusinessLead.state_changed_at.desc(),
                  BusinessLead.id).limit(MAX_CONSIDERED))).all()
    held = await registry.held_elsewhere(session, [(r.id, r.business_id, r.campaign_id) for r in rows if r.business_id])
    out: list[str] = []
    seen: set[str] = set()
    for row in rows:
        if row.id not in held and (row.business_id is None or row.business_id not in seen):
            out.append(row.id)
            seen.add(row.business_id or row.id)
    return out


async def count_to_check(session: AsyncSession) -> int:
    return len(await _unsettled_ids(session))


def _latest_decision(evidence: Sequence[VerificationEvidence]) -> tuple[list[Any], str | None]:
    """The notes and run id of the newest verdict."""
    for row in reversed(evidence):
        if row.kind == "decision":
            detail = row.detail or {}
            notes = detail.get("notes")
            return list(notes) if isinstance(notes, list) else [], detail.get("run_id")
    return [], None


async def to_check(session: AsyncSession, *, limit: int = 20) -> Page:
    """The businesses a person has to look up, with what is open about each (see the module docstring)."""
    ids = await _unsettled_ids(session)
    loaded = await _load(session, ids[:limit])
    evidence = await _evidence(session, loaded)
    items: list[Item] = []
    for lead_id in ids[:limit]:
        if lead_id not in loaded:
            continue
        lead, campaign = loaded[lead_id]
        notes, run_id = _latest_decision(evidence[lead_id])
        maybe = dict.fromkeys(row.subject for row in evidence[lead_id] if row.kind in _PROBES and row.subject
                              and row.outcome in _OPEN_OUTCOMES and (row.detail or {}).get("run_id") == run_id)
        items.append(Item(lead, campaign, (_open_question(lead.reason_code, notes),),
                          action_for(lead.phone, lead.email), tuple(maybe)[:5]))
    return Page(len(ids), items)


async def record_site_check(session: AsyncSession, lead: BusinessLead, result: Result, *, url: str | None = None
                            ) -> bool:
    """Record what the owner found when they looked the business up. True when it changed something; False when the
    same answer was recorded before. Raises :class:`SiteCheckRefused`. Does not commit; after a "no website" the
    caller queues the lead's preview."""
    waiting = lead.state == LeadState.DISQUALIFIED and lead.reason_code in {r.value for r in UNSETTLED_REASONS}
    if not waiting:
        same = await session.scalar(select(VerificationEvidence.id).where(
            VerificationEvidence.lead_id == lead.id, VerificationEvidence.kind == OWNER_CHECK,
            VerificationEvidence.outcome == result).limit(1))
        if same is not None:
            return False
        raise SiteCheckRefused("this business is not waiting for a website check")
    provenance = {k: v for k, v in (lead.provenance or {}).items() if k != "reverify"}
    pipeline = provenance.get("pipeline")
    if isinstance(pipeline, Mapping):
        provenance["pipeline"] = {k: v for k, v in pipeline.items() if k not in ("failures", "retry_at")}
    if result == "has_website":
        moved = await settle_by_owner(session, lead, LeadState.DISQUALIFIED, ReasonCode.HAS_WEBSITE,
                                      detail={"by": OWNER}, values={"website_status": WebsiteStatus.VERIFIED_SITE})
    else:
        campaign = await session.get(Campaign, lead.campaign_id)
        if campaign is None or campaign.status == CampaignStatus.CANCELLED:
            raise SiteCheckRefused("the campaign was cancelled: resume it first")
        if await suppression_kind(session, lead) is not None:
            raise SiteCheckRefused("this business is on the do-not-contact list")
        business_id = await registry.link_lead(session, lead)
        if business_id and await registry.held_elsewhere(session, [(lead.id, business_id, lead.campaign_id)]):
            raise SiteCheckRefused("another campaign already works on this business or ruled it out")
        moved = await settle_by_owner(session, lead, LeadState.ACTIVE_NO_SITE, ReasonCode.NO_WEBSITE_EVIDENCE,
                                      detail={"by": OWNER},
                                      values={"website_status": WebsiteStatus.NO_SITE, "next_attempt_at": None,
                                              "provenance": provenance})
    if not moved:
        raise SiteCheckRefused("this business changed meanwhile: reload the page")
    # Not "independent" evidence in the sense of the message guard: the wording of the messages stays neutral.
    session.add(VerificationEvidence(lead_id=lead.id, kind=OWNER_CHECK, source=OWNER, outcome=result,
                                     subject=(url or None) and url[:2048], detail={"by": OWNER}))
    await session.flush()
    return True


__all__ = ["Item", "MAX_CONSIDERED", "OWNER_CHECK", "Page", "SiteCheckRefused", "action_for", "count_to_check",
           "latest_messages", "marks", "record_mark", "record_site_check", "search_url", "to_check", "today"]
