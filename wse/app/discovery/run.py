"""Discovery orchestration for one campaign: region -> sources -> merge -> leads -> gates.

:func:`run_discovery` is the unit Phase 6 wraps in a job. It

1. geocodes ``campaign.region_query`` when the campaign has no bbox yet (and stores the bbox);
2. runs every enabled adapter concurrently (a failing source is reported with what it had already
   used and billed; the others continue);
3. merges and dedupes the records across sources (:mod:`.merge`);
4. upserts :class:`~wse.app.models.BusinessLead` rows idempotently on ``(campaign_id, dedupe_key)``:
   an existing lead is found by its dedupe key or by any member's ``src:<source>:<id>`` key kept in
   ``provenance["keys"]``, so re-running adds nothing new. New leads start in DISCOVERED (reason
   DISCOVERED on the lead and on its ``None -> DISCOVERED`` :class:`~wse.app.models.LeadTransition`)
   with a globally unique slug. When one business matches several existing leads (a new record bridges
   two that earlier runs kept apart), the furthest-progressed lead (else the oldest) survives, absorbs
   the others' keys, fields and provenance, and the others move to DISQUALIFIED with reason DUPLICATE
   and ``detail["duplicate_of"]``;
5. applies the gates to every lead the run touched that can still be pitched (any non-terminal state
   except REPLIED, see below), moving it to DISQUALIFIED with the reason:

   * liveness (:func:`wse.app.liveness.assess`): closed, inactive in a source, chain or franchise;
   * a newly listed own website (the field was empty, or held only a directory page) on a lead that
     already carries a website claim (ACTIVE_NO_SITE and later): HAS_WEBSITE, pending re-verification;
   * a transient source (Google) listing the business's own site when no stored source does: HAS_WEBSITE.
     The URL itself may not be stored, so later phases could not check it.

   A newly listed directory or social page on a lead whose claim is NO_SITE withdraws the claim
   (``website_status`` -> UNRESOLVED, ``provenance["reverify"]``), so no "no website" pitch rests on it.
   A REPLIED lead is in a conversation and is never moved automatically: its gate results are counted
   in ``DiscoveryReport.review`` for the operator.

Google content is never stored (:data:`~wse.app.discovery.base.TRANSIENT_SOURCES`): lead columns and
``provenance["sources"]`` come from Overture and OSM; Google contributes its place ids to
``provenance["keys"]`` and ``provenance["sources"]["google"] = [{"id": ...}]``, its liveness verdict
(the reason code) and the website gate. A business only Google knows is not stored
(``DiscoveryReport.not_stored["transient_only"]``).

Listing details that have no lead column stay on the member that supplied them, in
``provenance["sources"][source][i]``. The OSM ``opening_hours`` tag is one (OSM data is ODbL and may be
stored); :func:`wse.app.previews.facts.listed_hours` reads it from there, so it is the one agreed place for
listed hours. The Overture places schema has no opening hours, and Google's ``regularOpeningHours`` is
never stored.

It commits its own work (after geocoding and at the end). Campaign ``limits`` keys read here and by the
adapters (all optional; nothing is capped unless set):

``max_leads``              live leads kept per campaign (disqualified ones do not count)
``sources``                list of source names to run (default: every enabled one)
``max_area_sq_deg``        largest region accepted (default 2.5)
``allow_large_region``     accept a larger region anyway
``postcode_radius_km``     radius of the box around a postcode's centre (default 4)
``dedupe_radius_m``        proximity for name matches (default 50)
``osm_timeout_s``          Overpass server timeout (default 120)
``osm_max_bytes``          largest Overpass response accepted (default 64 MiB)
``google_max_requests``    Google Text Search request budget per run (default 40)
``import_file``            a file in ``<data dir>/imports/`` read by the ``import`` source (pair with
                           ``"sources": ["import"]``; see :mod:`wse.app.discovery.imported`)
"""
from __future__ import annotations

import asyncio
import hashlib
import logging
import time
from collections import Counter
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import asdict, dataclass, field
from datetime import UTC, datetime
from typing import Any

import httpx
from sqlalchemy import func, inspect, select
from sqlalchemy.ext.asyncio import AsyncSession

from wse.text import tokens

from .. import liveness, registry
from ..geocoding import (
    DEFAULT_MAX_AREA_SQ_DEG,
    DEFAULT_POSTCODE_RADIUS_KM,
    GeocodeError,
    Region,
    check_area,
    geocode,
    validate_bbox,
)
from ..models import BusinessLead, Campaign, LeadTransition, WebsiteStatus, new_id, utcnow
from ..settings import Settings
from ..states import TERMINAL, LeadState, ReasonCode, transition
from ..taxonomy import sources_for
from .base import (
    AdapterResult,
    Bbox,
    DiscoveryAdapter,
    DiscoveryError,
    DiscoveryRequest,
    RawBusiness,
    SourceUnavailable,
    is_first_party_url,
    limit_bool,
    limit_float,
    limit_int,
    utc_iso,
)
from .google import GooglePlacesAdapter
from .imported import ImportFileAdapter
from .merge import DEFAULT_RADIUS_M, MergedBusiness, merge_businesses
from .osm import OverpassAdapter
from .overture import OvertureAdapter

log = logging.getLogger("wse.app.discovery")

SLUG_BASE_MAX = 80
_SLUG_QUERY_CHUNK = 500

_S = LeadState
#: How far a lead has progressed; the survivor of a duplicate group is the furthest one.
PROGRESS: Mapping[LeadState, int] = {
    _S.DISQUALIFIED: -1, _S.DISCOVERED: 0, _S.VERIFYING: 1, _S.ACTIVE_NO_SITE: 2, _S.PREVIEW_BUILT: 3,
    _S.ENRICHED: 4, _S.OUTREACH_QUEUED: 5, _S.PITCHED: 6, _S.REPLIED: 7, _S.CLOSED: 8,
}
#: States a business can still be pitched from; the gates move these to DISQUALIFIED automatically.
GATED_STATES: frozenset[LeadState] = frozenset({
    _S.DISCOVERED, _S.VERIFYING, _S.ACTIVE_NO_SITE, _S.PREVIEW_BUILT, _S.ENRICHED, _S.OUTREACH_QUEUED, _S.PITCHED})
#: Non-terminal states left to the operator (a conversation is under way); gate results are only counted.
REVIEW_STATES: frozenset[LeadState] = frozenset({_S.REPLIED})
#: States in which the lead carries a website claim from Phase 3.
CLAIMED_STATES: frozenset[LeadState] = frozenset({
    _S.ACTIVE_NO_SITE, _S.PREVIEW_BUILT, _S.ENRICHED, _S.OUTREACH_QUEUED, _S.PITCHED, _S.REPLIED})
_EPOCH = datetime(1970, 1, 1, tzinfo=UTC)


@dataclass(slots=True)
class SourceReport:
    name: str
    #: ok | partial (failed part-way; results kept) | error | disabled (key or library missing)
    #: | excluded (not in the campaign's ``sources``)
    status: str = "ok"
    found: int = 0
    requests: int = 0
    cost_usd: float = 0.0
    elapsed_s: float = 0.0
    error: str | None = None
    skipped: dict[str, int] = field(default_factory=dict)
    notes: dict[str, Any] = field(default_factory=dict)


@dataclass(slots=True)
class DiscoveryReport:
    """Aggregate outcome of one run (no business names or contact details)."""

    campaign_id: str
    profession: str
    region_label: str | None = None
    bbox: Bbox | None = None
    geocoded: bool = False
    sources: dict[str, SourceReport] = field(default_factory=dict)
    raw_total: int = 0
    deduped_total: int = 0
    multi_source: int = 0
    inserted: int = 0
    updated: int = 0
    unchanged: int = 0
    #: Live businesses not added because ``max_leads`` was reached.
    capped: int = 0
    #: Businesses skipped because an earlier campaign already handled them (``skip_known`` runs only).
    known: int = 0
    #: Businesses not added because another campaign holds them in the business registry
    #: (:func:`wse.app.registry.blocking_keys`: being worked on, contacted, opted out, or recently ruled out).
    registry_known: int = 0
    #: Businesses not stored, by cause (``transient_only``: known only to a source whose content may not be stored).
    not_stored: Counter[str] = field(default_factory=Counter)
    #: Leads moved to DISQUALIFIED in this run, by reason (liveness, HAS_WEBSITE, DUPLICATE).
    disqualified: Counter[str] = field(default_factory=Counter)
    #: NO_SITE claims withdrawn (``website_status`` -> UNRESOLVED) because a new listing appeared.
    reverify: int = 0
    #: Gate results not applied because the lead is in a conversation (REPLIED), by reason.
    review: Counter[str] = field(default_factory=Counter)
    #: Leads of the campaign in DISCOVERED after the run.
    live_total: int = 0
    cost_usd: float = 0.0
    elapsed_s: float = 0.0

    def as_dict(self) -> dict[str, Any]:
        out = asdict(self)
        for name in ("not_stored", "disqualified", "review"):
            out[name] = dict(sorted(getattr(self, name).items()))
        out["bbox"] = list(self.bbox) if self.bbox else None
        return out


@dataclass(slots=True)
class _Change:
    """What an upsert changed on a lead."""

    changed: bool = False
    #: The business's own site newly listed (the field was empty or held only a directory page).
    new_site: bool = False
    #: A directory/profile page or social profile newly listed.
    new_profile: bool = False

    def __ior__(self, other: _Change) -> _Change:
        self.changed |= other.changed
        self.new_site |= other.new_site
        self.new_profile |= other.new_profile
        return self


@dataclass(slots=True)
class _Plan:
    """Gate inputs gathered for one lead over the run's items."""

    lead: BusinessLead
    verdict: liveness.LivenessResult
    change: _Change
    transient_site: RawBusiness | None

    def combine(self, other: _Plan) -> None:
        if self.verdict.ok and not other.verdict.ok:
            self.verdict = other.verdict
        self.change |= other.change
        self.transient_site = self.transient_site or other.transient_site


def default_adapters(settings: Settings, *, client: httpx.AsyncClient | None = None) -> list[DiscoveryAdapter]:
    """Overture and OSM always; Google Places when its key is set (``enabled`` decides at run time)."""
    return [OvertureAdapter(client=client), OverpassAdapter(client=client), GooglePlacesAdapter(client=client)]


def make_slug(name: str, city: str | None, seed: str, *, hash_len: int = 8) -> str:
    """``<name>-<city>-<hash>``: ASCII words, at most :data:`SLUG_BASE_MAX` characters before the hash."""
    words = tokens(name) + (tokens(city) if city else [])
    base = "-".join(words)[:SLUG_BASE_MAX].strip("-") or "business"
    digest = hashlib.sha256(seed.encode("utf-8")).hexdigest()[:hash_len]
    return f"{base}-{digest}"


def _trunc(value: str | None, size: int) -> str | None:
    return value[:size] if isinstance(value, str) else value


def _wanted_sources(limits: dict[str, Any]) -> set[str] | None:
    raw = limits.get("sources")
    if raw is None:
        return None
    if not isinstance(raw, (list, tuple)) or not all(isinstance(s, str) for s in raw):
        raise ValueError("campaign limit sources must be a list of source names")
    return {s.strip().lower() for s in raw}


def _safe_error(exc: BaseException | str) -> str:
    if isinstance(exc, str):
        return exc.splitlines()[0][:300] if exc else ""
    message = str(exc).splitlines()[0] if str(exc) else ""
    return f"{type(exc).__name__}: {message}"[:300]


async def _run_adapter(adapter: DiscoveryAdapter, request: DiscoveryRequest
                       ) -> tuple[AdapterResult | None, SourceReport]:
    started = time.monotonic()
    try:
        result = await adapter.discover(request)
    except Exception as exc:  # one failing source must not stop the others; reported per source
        log.warning("discovery source %s failed: %s", adapter.name, type(exc).__name__)
        used = exc if isinstance(exc, SourceUnavailable) else None
        return None, SourceReport(adapter.name, status="error", error=_safe_error(exc),
                                  requests=used.requests if used else 0,
                                  cost_usd=round(used.cost_usd, 4) if used else 0.0,
                                  elapsed_s=round(time.monotonic() - started, 2))
    if result.error:
        log.warning("discovery source %s failed part-way; %d record(s) kept", adapter.name, len(result.businesses))
    return result, SourceReport(adapter.name, status="partial" if result.error else "ok",
                                found=len(result.businesses), requests=result.requests,
                                cost_usd=round(result.cost_usd, 4), elapsed_s=round(time.monotonic() - started, 2),
                                error=_safe_error(result.error) if result.error else None,
                                skipped=dict(sorted(result.skipped.items())), notes=dict(result.notes))


async def _ensure_region(session: AsyncSession, campaign: Campaign, settings: Settings, limits: dict[str, Any],
                         client: httpx.AsyncClient | None, report: DiscoveryReport) -> Bbox:
    max_area = limit_float(limits, "max_area_sq_deg", DEFAULT_MAX_AREA_SQ_DEG, minimum=1e-6)
    allow_large = limit_bool(limits, "allow_large_region", False)
    radius_km = limit_float(limits, "postcode_radius_km", DEFAULT_POSTCODE_RADIUS_KM, minimum=0.1)
    bbox = campaign.bbox
    label = campaign.region_label or campaign.region_query
    if bbox is None:
        try:
            region = await geocode(session, settings, campaign.region_query, client=client,
                                   max_area_sq_deg=max_area, allow_large=allow_large, postcode_radius_km=radius_km)
        except GeocodeError:
            await session.commit()  # keep the cached answer (a miss or a too-large region) for next time
            raise
        campaign.min_lon, campaign.min_lat, campaign.max_lon, campaign.max_lat = region.bbox
        campaign.region_label = label = region.label[:500]
        report.geocoded = True
        bbox = region.bbox
        await session.commit()
    else:
        validate_bbox(bbox)
        check_area(Region(label, *bbox, source="campaign"), max_area_sq_deg=max_area, allow_large=allow_large)
    report.region_label = label
    report.bbox = bbox
    return bbox


def _member_summary(member: RawBusiness) -> dict[str, Any]:
    if member.transient:  # only the id of a transient source may be stored
        return {"id": member.source_id}
    summary: dict[str, Any] = {"id": member.source_id, "category": member.category,
                               "status": member.operating_status, "confidence": member.confidence}
    if member.website:
        summary["website"] = member.website
    summary.update(member.provenance)
    return summary


def _merge_sources(old: Mapping[str, Any], new: Mapping[str, Any]) -> dict[str, list[dict[str, Any]]]:
    """Per-source entries of both, by id (``new`` wins for the same id)."""
    out: dict[str, list[dict[str, Any]]] = {}
    for source in sorted(set(old) | set(new)):
        by_id: dict[str, dict[str, Any]] = {}
        for entries in (old.get(source) or (), new.get(source) or ()):
            for entry in entries:
                if isinstance(entry, Mapping):
                    by_id[str(entry.get("id"))] = dict(entry)
        out[source] = [by_id[k] for k in sorted(by_id)]
    return out


def _provenance(old: dict[str, Any] | None, merged: MergedBusiness, verdict: liveness.LivenessResult,
                now: datetime) -> dict[str, Any]:
    out = dict(old or {})
    per_source: dict[str, list[dict[str, Any]]] = {}
    for member in merged.members:
        per_source.setdefault(member.source, []).append(_member_summary(member))
    sources = dict(out.get("sources") or {})
    sources.update(per_source)  # sources seen in this run replace their earlier entries
    out["sources"] = dict(sorted(sources.items()))
    out["keys"] = sorted(set(out.get("keys") or ()) | merged.keys)
    out.setdefault("first_seen", utc_iso(now))
    out["liveness"] = {"ok": verdict.ok, "reason": verdict.reason_code.value if verdict.reason_code else None}
    return out


_FILL = (("category", 200), ("street", 300), ("city", 200), ("region", 200), ("postcode", 32), ("country", 8),
         ("phone", 64), ("email", 320))


def _set_listing(lead: BusinessLead, url: str | None, change: _Change) -> None:
    """Store ``url`` as the listed website when the field is empty, or when it upgrades a directory page
    to the business's own site."""
    if not url:
        return
    current = lead.listed_website
    if current is None:
        lead.listed_website = url[:2048]
        change.changed = True
        if is_first_party_url(url):
            change.new_site = True
        else:
            change.new_profile = True
    elif is_first_party_url(url) and not is_first_party_url(current):
        lead.listed_website = url[:2048]
        change.changed = change.new_site = True


def _add_socials(lead: BusinessLead, socials: Iterable[str], change: _Change) -> None:
    current = list(lead.socials or [])
    extra = [s for s in socials if s not in current]
    if extra:
        lead.socials = current + extra
        change.changed = change.new_profile = True


def _apply_update(lead: BusinessLead, merged: MergedBusiness, verdict: liveness.LivenessResult, profession: str,
                  now: datetime) -> _Change:
    """Fill missing fields (from storable sources only) and merge provenance."""
    record = merged.record
    change = _Change()
    if merged.storable:
        for attr, size in _FILL:
            value = getattr(record, attr)
            if getattr(lead, attr) is None and value is not None:
                setattr(lead, attr, _trunc(value, size))
                change.changed = True
        _set_listing(lead, record.website, change)
        if (lead.lat is None or lead.lon is None) and record.lat is not None and record.lon is not None:
            lead.lat, lead.lon = record.lat, record.lon
            change.changed = True
        if record.operating_status and lead.operating_status != record.operating_status:
            lead.operating_status = record.operating_status
            change.changed = True
        _add_socials(lead, record.socials, change)
    if lead.profession is None:
        lead.profession = profession
        change.changed = True
    provenance = _provenance(lead.provenance, merged, verdict, now)
    if provenance != (lead.provenance or {}):
        lead.provenance = provenance
        change.changed = True
    return change


def _absorb(survivor: BusinessLead, other: BusinessLead) -> _Change:
    """Merge a duplicate lead into the survivor: its keys always; its fields, listings and sources too
    while it is still live (a terminal lead keeps its own record)."""
    change = _Change()
    old = dict(survivor.provenance or {})
    theirs = other.provenance or {}
    provenance = dict(old)
    provenance["keys"] = sorted(set(old.get("keys") or ()) | set(theirs.get("keys") or ()) | {other.dedupe_key})
    if other.state not in TERMINAL:
        for attr, _size in _FILL:
            if getattr(survivor, attr) is None and getattr(other, attr) is not None:
                setattr(survivor, attr, getattr(other, attr))
                change.changed = True
        if (survivor.lat is None or survivor.lon is None) and other.lat is not None and other.lon is not None:
            survivor.lat, survivor.lon = other.lat, other.lon
            change.changed = True
        _set_listing(survivor, other.listed_website, change)
        _add_socials(survivor, other.socials or [], change)
        provenance["sources"] = _merge_sources(old.get("sources") or {}, theirs.get("sources") or {})
        provenance["absorbed"] = sorted(set(old.get("absorbed") or ()) | {other.id})
    if provenance != old:
        survivor.provenance = provenance
        change.changed = True
    return change


def _new_lead(campaign_id: str, merged: MergedBusiness, verdict: liveness.LivenessResult, profession: str,
              now: datetime) -> BusinessLead:
    record = merged.record
    return BusinessLead(
        id=new_id(), campaign_id=campaign_id, source=record.source, source_id=record.source_id[:255],
        dedupe_key=merged.dedupe_key, name=record.name[:300], slug="", category=_trunc(record.category, 200),
        profession=profession, street=_trunc(record.street, 300), city=_trunc(record.city, 200),
        region=_trunc(record.region, 200), postcode=_trunc(record.postcode, 32), country=_trunc(record.country, 8),
        lat=record.lat, lon=record.lon, phone=_trunc(record.phone, 64), email=_trunc(record.email, 320),
        listed_website=_trunc(record.website, 2048), socials=list(record.socials),
        operating_status=_trunc(record.operating_status, 32), provenance=_provenance(None, merged, verdict, now),
        state=LeadState.DISCOVERED, state_changed_at=now, reason_code=ReasonCode.DISCOVERED, retry_count=0,
    )


async def _existing_slugs(session: AsyncSession, slugs: Iterable[str]) -> set[str]:
    values = sorted(set(slugs))
    found: set[str] = set()
    for i in range(0, len(values), _SLUG_QUERY_CHUNK):
        chunk = values[i:i + _SLUG_QUERY_CHUNK]
        found.update(await session.scalars(select(BusinessLead.slug).where(BusinessLead.slug.in_(chunk))))
    return found


async def _assign_slugs(session: AsyncSession, campaign_id: str, leads: Sequence[BusinessLead]) -> None:
    """Give each new (not yet added) lead a slug unique across every campaign; the hash grows on a collision."""
    hash_len = {lead.id: 8 for lead in leads}
    assigned: set[str] = set()
    remaining = list(leads)
    while remaining:
        candidates = [(lead, make_slug(lead.name, lead.city, f"{campaign_id}|{lead.dedupe_key}",
                                       hash_len=hash_len[lead.id])) for lead in remaining]
        in_db = await _existing_slugs(session, (slug for _, slug in candidates))
        remaining = []
        for lead, slug in candidates:
            if slug in in_db or slug in assigned:
                if hash_len[lead.id] >= 64:
                    raise DiscoveryError("could not find a unique slug")
                hash_len[lead.id] += 8
                remaining.append(lead)
            else:
                lead.slug = slug
                assigned.add(slug)


def _order(merged: Iterable[MergedBusiness]) -> list[MergedBusiness]:
    """Multi-source and higher-confidence businesses first (matters only under ``max_leads``)."""
    return sorted(merged, key=lambda m: (-len(m.sources), -max((x.confidence or 0.0) for x in m.members),
                                         m.dedupe_key))


def _survivor(leads: Sequence[BusinessLead]) -> BusinessLead:
    """The furthest-progressed lead, else the oldest (a lead created in this run counts as newest)."""
    return min(leads, key=lambda lead: (-PROGRESS[LeadState(lead.state)], lead.created_at is None,
                                        lead.created_at or _EPOCH, lead.id))


class _Index:
    """Identity keys -> leads, with leads merged in this run resolving to their survivor."""

    def __init__(self, leads: Iterable[BusinessLead]) -> None:
        self._by_key: dict[str, list[BusinessLead]] = {}
        self._merged_into: dict[str, BusinessLead] = {}
        for lead in leads:
            self.add(lead, (lead.dedupe_key, *((lead.provenance or {}).get("keys") or ())))

    def add(self, lead: BusinessLead, keys: Iterable[str]) -> None:
        for key in keys:
            bucket = self._by_key.setdefault(str(key), [])
            if all(other is not lead for other in bucket):
                bucket.append(lead)

    def resolve(self, lead: BusinessLead) -> BusinessLead:
        while lead.id in self._merged_into:
            lead = self._merged_into[lead.id]
        return lead

    def merge(self, other: BusinessLead, survivor: BusinessLead) -> None:
        if other is not survivor:
            self._merged_into[other.id] = survivor

    def matches(self, keys: Iterable[str]) -> list[BusinessLead]:
        found: dict[str, BusinessLead] = {}
        for key in keys:
            for lead in self._by_key.get(key, ()):
                lead = self.resolve(lead)
                found.setdefault(lead.id, lead)
        return list(found.values())


#: Earlier leads that do not make a business "known": nothing could be confirmed for them then (no web-search key,
#: a network failure), so a later campaign may check them again.
RECHECK_REASONS = frozenset({ReasonCode.LOW_CONFIDENCE.value, ReasonCode.UNRESOLVED.value})
#: How far outside the campaign's box an earlier lead may lie and still be matched (degrees; about 1 km).
_KNOWN_MARGIN_DEG = 0.01


async def known_business_keys(session: AsyncSession, campaign_id: str, profession: str | None,
                              bbox: Sequence[float]) -> set[str]:
    """Identity keys (dedupe key and every ``src:<source>:<id>`` key) of the leads earlier campaigns of the same
    trade hold inside ``bbox``, except leads that ended unconfirmed (:data:`RECHECK_REASONS`). Bounded by the box."""
    min_lon, min_lat, max_lon, max_lat = (float(v) for v in bbox)
    stmt = (select(BusinessLead.dedupe_key, BusinessLead.provenance, BusinessLead.state, BusinessLead.reason_code)
            .join(Campaign, Campaign.id == BusinessLead.campaign_id)
            .where(BusinessLead.campaign_id != campaign_id,
                   BusinessLead.lat.between(min_lat - _KNOWN_MARGIN_DEG, max_lat + _KNOWN_MARGIN_DEG),
                   BusinessLead.lon.between(min_lon - _KNOWN_MARGIN_DEG, max_lon + _KNOWN_MARGIN_DEG)))
    if profession:
        stmt = stmt.where(Campaign.profession == profession)
    keys: set[str] = set()
    for dedupe_key, provenance, state, reason in await session.execute(stmt):
        if LeadState(state) == LeadState.DISQUALIFIED and (reason or "") in RECHECK_REASONS:
            continue
        keys.add(str(dedupe_key))
        extra = (provenance or {}).get("keys") if isinstance(provenance, Mapping) else None
        if isinstance(extra, list):
            keys.update(str(k) for k in extra)
    return keys


def _gate(plan: _Plan, lead: BusinessLead) -> tuple[ReasonCode, dict[str, Any]] | None:
    """The reason (and transition detail) for disqualifying ``lead``, or None."""
    verdict = plan.verdict
    if not verdict.ok and verdict.reason_code is not None:
        return verdict.reason_code, dict(verdict.detail)
    if plan.change.new_site and LeadState(lead.state) in CLAIMED_STATES:
        return ReasonCode.HAS_WEBSITE, {"rule": "new_website_listing", "pending_reverification": True,
                                        "previous_website_status": WebsiteStatus(lead.website_status).value}
    site = plan.transient_site
    if site is not None and not is_first_party_url(lead.listed_website):
        return ReasonCode.HAS_WEBSITE, {"rule": "transient_website_listing", "pending_reverification": True,
                                        "source": site.source, "source_id": site.source_id}
    return None


async def run_discovery(
    session: AsyncSession,
    campaign: Campaign,
    settings: Settings,
    *,
    adapters: Sequence[DiscoveryAdapter] | None = None,
    client: httpx.AsyncClient | None = None,
    now: datetime | None = None,
    skip_known: bool = False,
) -> DiscoveryReport:
    """Discover the campaign's businesses, upsert them and apply the gates (see the module docstring).

    ``adapters`` replaces :func:`default_adapters` (tests, or a caller choosing sources); ``client`` is
    used for geocoding and the default adapters. ``skip_known`` (autopilot campaigns, which re-run a region and
    trade every ``refresh_days``) leaves out businesses that an earlier campaign of the same trade already holds
    (:func:`known_business_keys`): they are not verified, previewed or pitched again and do not count towards
    ``max_leads`` (``report.known``). Raises :class:`~wse.app.geocoding.GeocodeError` for an unusable region,
    :class:`DiscoveryError` when no source is enabled or every source failed, and ``ValueError``/``KeyError`` for
    bad campaign limits or an unknown profession.
    """
    started = time.monotonic()
    now = now or utcnow()
    state = inspect(campaign)
    if state.session is not session.sync_session:
        campaign = await session.merge(campaign)
    elif state.expired_attributes:  # lazy loads cannot run under asyncio
        await session.refresh(campaign)
    limits = dict(campaign.limits or {})
    profession = sources_for(campaign.profession)
    campaign_id = campaign.id  # read before any commit: the caller's session may expire attributes on commit
    report = DiscoveryReport(campaign_id=campaign_id, profession=profession.profession)
    max_leads = limit_int(limits, "max_leads", None, minimum=0)
    radius_m = limit_float(limits, "dedupe_radius_m", DEFAULT_RADIUS_M, minimum=1.0)
    wanted = _wanted_sources(limits)

    bbox = await _ensure_region(session, campaign, settings, limits, client, report)

    runnable: list[DiscoveryAdapter] = []
    if adapters is None:
        adapters = default_adapters(settings, client=client)
        if "import_file" in limits:  # a campaign over a file of known businesses (wse.app.discovery.imported)
            adapters = [*adapters, ImportFileAdapter()]
    for adapter in adapters:
        if wanted is not None and adapter.name not in wanted:
            report.sources[adapter.name] = SourceReport(adapter.name, status="excluded")
        elif not adapter.enabled(settings):
            report.sources[adapter.name] = SourceReport(adapter.name, status="disabled")
        else:
            runnable.append(adapter)
    if not runnable:
        raise DiscoveryError("no discovery source is enabled")
    request = DiscoveryRequest(bbox=bbox, profession=profession, settings=settings, limits=limits)
    outcomes = await asyncio.gather(*(_run_adapter(a, request) for a in runnable))
    results: list[AdapterResult] = []
    for result, source_report in outcomes:
        report.sources[source_report.name] = source_report
        if result is not None:
            results.append(result)
    report.cost_usd = round(sum(s.cost_usd for s in report.sources.values()), 4)
    if not results:
        errors = "; ".join(f"{s.name}: {s.error}" for s in report.sources.values() if s.error)
        raise DiscoveryError(f"every discovery source failed ({errors}); cost USD {report.cost_usd}")

    merged = merge_businesses((b for r in results for b in r.businesses), radius_m=radius_m)
    report.raw_total = sum(len(r.businesses) for r in results)
    report.deduped_total = len(merged)
    report.multi_source = sum(1 for m in merged if len(m.sources) > 1)

    existing = (await session.scalars(select(BusinessLead).where(BusinessLead.campaign_id == campaign_id))).all()
    index = _Index(existing)
    live_count = sum(1 for lead in existing if lead.state != LeadState.DISQUALIFIED)
    known = (await known_business_keys(session, campaign_id, profession.profession, bbox)
             if skip_known else set())
    while await registry.link_unlinked(session):  # leads stored before the registry (or by a crashed run)
        pass
    held = await registry.blocking_keys(session, (k for m in merged for k in (m.dedupe_key, *m.keys)),
                                        campaign_id, now=now)

    plans: list[_Plan] = []
    duplicates: list[tuple[BusinessLead, BusinessLead]] = []
    new_leads: list[BusinessLead] = []
    for item in _order(merged):
        verdict = liveness.assess(item)
        keys = (item.dedupe_key, *sorted(item.keys))
        found = index.matches(keys)
        if not found and known and any(key in known for key in keys):
            report.known += 1
            continue
        if not found and held and any(key in held for key in keys):
            report.registry_known += 1
            continue
        if found:
            lead = _survivor(found)
            change = _Change()
            for other in found:
                if other is lead:
                    continue
                change |= _absorb(lead, other)
                index.add(lead, (other.dedupe_key, *((other.provenance or {}).get("keys") or ())))
                index.merge(other, lead)
                if other.state not in TERMINAL:
                    duplicates.append((other, lead))
            change |= _apply_update(lead, item, verdict, profession.profession, now)
            if change.changed:
                report.updated += 1
            else:
                report.unchanged += 1
        elif not item.storable:
            report.not_stored["transient_only"] += 1
            continue
        elif verdict.ok and max_leads is not None and live_count >= max_leads:
            report.capped += 1
            continue
        else:
            lead = _new_lead(campaign_id, item, verdict, profession.profession, now)
            change = _Change()
            new_leads.append(lead)
            report.inserted += 1
            if verdict.ok:
                live_count += 1
        index.add(lead, keys)
        plans.append(_Plan(lead, verdict, change, item.transient_site))

    await _assign_slugs(session, campaign_id, new_leads)
    for lead in new_leads:
        session.add(lead)
        session.add(LeadTransition(lead_id=lead.id, from_state=None, to_state=LeadState.DISCOVERED,
                                   reason_code=ReasonCode.DISCOVERED,
                                   detail={"sources": sorted((lead.provenance or {}).get("sources") or {})},
                                   at=now))
    await session.flush()
    await registry.link_leads(session, list({id(p.lead): p.lead for p in plans}.values()))

    for other, survivor in duplicates:
        target = index.resolve(survivor)
        if other.state in TERMINAL or other is target:
            continue
        if LeadState(other.state) in REVIEW_STATES:
            report.review[ReasonCode.DUPLICATE.value] += 1
            continue
        if await transition(session, other, LeadState.DISQUALIFIED, ReasonCode.DUPLICATE,
                            detail={"rule": "cross_run_merge", "duplicate_of": target.id}):
            report.disqualified[ReasonCode.DUPLICATE.value] += 1

    by_lead: dict[str, _Plan] = {}
    for plan in plans:
        target = index.resolve(plan.lead)
        if target.id in by_lead:
            by_lead[target.id].combine(plan)
        else:
            change = _Change()
            change |= plan.change
            by_lead[target.id] = _Plan(target, plan.verdict, change, plan.transient_site)
    for plan in by_lead.values():
        lead = plan.lead
        lead_state = LeadState(lead.state)
        if lead_state not in GATED_STATES and lead_state not in REVIEW_STATES:
            continue  # terminal
        move = _gate(plan, lead)
        if (move is not None and move[1].get("rule") == "new_website_listing"
                and lead.website_status == WebsiteStatus.POOR_SITE):
            # Its outdated site is already known: a new listing (most likely that same site) is re-checked, not
            # taken as a reason to drop the lead. The re-check disqualifies it if the listed site is a good one.
            lead.website_status = WebsiteStatus.UNRESOLVED
            lead.provenance = {**(lead.provenance or {}),
                               "reverify": {"reason": "new_listing", "previous_website_status": "POOR_SITE",
                                            "at": utc_iso(now)}}
            report.reverify += 1
            continue
        if move is None:
            if (plan.change.new_profile and lead_state in CLAIMED_STATES
                    and lead.website_status == WebsiteStatus.NO_SITE):
                lead.website_status = WebsiteStatus.UNRESOLVED
                lead.provenance = {**(lead.provenance or {}),
                                   "reverify": {"reason": "new_listing", "previous_website_status": "NO_SITE",
                                                "at": utc_iso(now)}}
                report.reverify += 1
            continue
        reason, detail = move
        if lead_state in REVIEW_STATES:
            report.review[reason.value] += 1
            continue
        if await transition(session, lead, LeadState.DISQUALIFIED, reason, detail=detail):
            report.disqualified[reason.value] += 1

    report.live_total = int(await session.scalar(
        select(func.count()).select_from(BusinessLead).where(
            BusinessLead.campaign_id == campaign_id, BusinessLead.state == LeadState.DISCOVERED)) or 0)
    await session.commit()
    report.elapsed_s = round(time.monotonic() - started, 2)
    log.info("discovery campaign=%s raw=%d deduped=%d inserted=%d disqualified=%d live=%d",
             campaign_id, report.raw_total, report.deduped_total, report.inserted,
             sum(report.disqualified.values()), report.live_total)
    return report


__all__ = ["CLAIMED_STATES", "DiscoveryReport", "GATED_STATES", "PROGRESS", "RECHECK_REASONS", "REVIEW_STATES",
           "SourceReport", "default_adapters", "known_business_keys", "make_slug", "run_discovery"]
