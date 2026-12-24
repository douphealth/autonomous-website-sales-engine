"""``verify_lead``: one lead through website-absence verification (the Phase 6 job wraps it).

Order of work, cheapest and most decisive first:

1. the listed URL (empty / social / directory / parked / broken / live first-party),
2. name/city-derived candidate domains (plus the local Common Crawl index when present),
3. optional paid search (Serper or Brave), only when 1 and 2 found no first-party site.

All network work happens before the first database write, so the lead's row is locked only for the
short write burst at the end. ``verify_lead`` never commits: the caller commits (or rolls back)
promptly afterwards. Re-running it is safe: leads that are not DISCOVERED/VERIFYING, or whose retry
is not yet due, are left untouched, and a lost race (another worker moved the lead first) changes
nothing about the lead. Paid search calls it already made are still recorded: one ``search_query``
evidence row per call with outcome ``lost_race`` and the call's cost, and ``VerifyOutcome.cost_usd``
carries the total, so no money spent goes unaccounted. Those rows carry no ``run_id`` (they are not a
verify run, so readers of the latest run, such as the outreach guard, never see them).
"""
from __future__ import annotations

import asyncio
import uuid
import weakref
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any, Final, Literal

from sqlalchemy import inspect as sa_inspect
from sqlalchemy.ext.asyncio import AsyncSession

from wse.app.db import release_connection
from wse.app.models import BusinessLead, Campaign, VerificationEvidence, WebsiteStatus
from wse.app.queue import backoff_delay
from wse.app.settings import Settings, get_settings
from wse.app.states import LeadState, ReasonCode, transition, utcnow

from .candidates import CandidateScan, DomainIndexLookup, default_domain_index, scan_candidates
from .net import Resolver, SafeHttpClient
from .scoring import (
    Decision,
    Target,
    commercial_score,
    decide,
    min_confidence_from,
    phone_checked,
    poor_sites_from,
    review_signals,
    source_count,
)
from .search import SearchCheck, SearchProvider, search_check, search_from_settings
from .sites import BusinessFacts, ListedCheck, check_listed, parent_site, profile_urls

VERIFIER_VERSION = "verify_v1"
#: Lead-level retries for UNRESOLVED results (transient DNS/HTTP trouble needs minutes, not the sub-second HTTP
#: backoff): the first soon, because most hiccups pass at once, the last late enough to outlive a short outage.
#: The rest of the campaign does not wait for them (``pipeline.settling``). A campaign may set
#: ``limits["verify_retry_base_s"]`` instead: that base, doubled for each attempt.
LEAD_RETRY_STEPS_S = (60.0, 300.0, 1800.0)
LEAD_RETRY_BASE_S = LEAD_RETRY_STEPS_S[0]
LEAD_RETRY_CAP_S = 6 * 3600.0
_AUTO: Final = "auto"


@dataclass(frozen=True, slots=True)
class VerifyOutcome:
    lead_id: str
    state: LeadState
    website_status: WebsiteStatus
    reason: str | None
    confidence_score: int | None
    commercial_score: int | None
    changed: bool
    skipped: str | None = None           # "state", "not_due" or "lost_race" when nothing was written
    retry_at: datetime | None = None
    website_url: str | None = None
    evidence_count: int = 0
    cost_usd: float = 0.0
    run_id: str | None = None


@dataclass(slots=True)
class _Resources:
    http: SafeHttpClient
    search: SearchProvider | None


_SHARED: weakref.WeakKeyDictionary[asyncio.AbstractEventLoop, dict[Settings, _Resources]] = (
    weakref.WeakKeyDictionary())


def shared(settings: Settings) -> tuple[SafeHttpClient, SearchProvider | None]:
    """The per-event-loop HTTP client (global HTTP/DNS semaphores) and search provider for ``settings``."""
    loop = asyncio.get_running_loop()
    per_loop = _SHARED.setdefault(loop, {})
    res = per_loop.get(settings)
    if res is None:
        res = per_loop[settings] = _Resources(SafeHttpClient(settings), search_from_settings(settings))
    return res.http, res.search


async def aclose_shared() -> None:
    """Close the current loop's shared clients (worker shutdown)."""
    per_loop = _SHARED.pop(asyncio.get_running_loop(), {})
    for res in per_loop.values():
        await res.http.aclose()
        await res.http.resolver.aclose()
        if res.search is not None:
            await res.search.aclose()


def _lead_id(lead: BusinessLead) -> str:
    identity = sa_inspect(lead).identity
    return str(identity[0]) if identity else lead.id


_OUTCOME_FIELDS = ("state", "website_status", "reason_code", "confidence_score", "commercial_score",
                   "next_attempt_at")


def _snapshot(lead: BusinessLead) -> dict[str, Any]:
    """The outcome fields already loaded on ``lead`` (never triggers a load)."""
    loaded = sa_inspect(lead).dict
    return {name: loaded[name] for name in _OUTCOME_FIELDS if name in loaded}


def _outcome(lead: BusinessLead, *, skipped: str | None = None, changed: bool = False,
             seen: dict[str, Any] | None = None, **kw: Any) -> VerifyOutcome:
    """The lead's current values; for a lead whose row was deleted meanwhile (detached, its attributes
    expired by the failed reload) the values still loaded, else ``seen`` (a :func:`_snapshot` from before)."""
    state = sa_inspect(lead)
    values: dict[str, Any]
    if state.detached:
        values = {**(seen or {}), **_snapshot(lead)}
        values = {name: values.get(name) for name in _OUTCOME_FIELDS}
    else:
        values = {name: getattr(lead, name) for name in _OUTCOME_FIELDS}
    return VerifyOutcome(lead_id=_lead_id(lead), state=values["state"], website_status=values["website_status"],
                         reason=values["reason_code"], confidence_score=values["confidence_score"],
                         commercial_score=values["commercial_score"], changed=changed, skipped=skipped,
                         retry_at=values["next_attempt_at"], **kw)


def lead_retry_delay_s(attempt: int, limits: Mapping[str, Any]) -> float:
    """Seconds (with jitter) before website check number ``attempt + 1`` of a lead (``attempt`` is 1-based)."""
    value = limits.get("verify_retry_base_s")
    if isinstance(value, (int, float)) and not isinstance(value, bool) and value >= 0:
        return backoff_delay(attempt, float(value), cap_s=LEAD_RETRY_CAP_S)
    step = LEAD_RETRY_STEPS_S[min(max(attempt, 1), len(LEAD_RETRY_STEPS_S)) - 1]
    return backoff_delay(1, step, cap_s=LEAD_RETRY_CAP_S)


async def check_website(client: SafeHttpClient, dns: Resolver, facts: BusinessFacts, listed_website: str | None, *,
                        index: DomainIndexLookup | None, search: SearchProvider | None, poor_sites: bool = True
                        ) -> tuple[ListedCheck, CandidateScan, SearchCheck | None]:
    """Every website check of one business, the surest and cheapest first: the site its listing names, then the
    domains its name suggests, then (when a provider is set) web search. Stops at the business's own site; an
    outdated listed one still gets the free domain check, because a newer site may have replaced it (not when the
    campaign leaves out outdated sites, ``poor_sites`` false: having any site settles the business then)."""
    listed = await check_listed(client, facts, listed_website)
    own = listed.probe is not None and listed.probe.first_party
    outdated = bool(listed.probe and listed.probe.quality and listed.probe.quality.get("poor"))
    if own and not (outdated and poor_sites):
        return listed, CandidateScan(), None
    # Skip exactly what the listed probe covered (its host, not its registrable domain), and give the
    # parent of a listed subdomain a probe of its own.
    exclude = [k for k in (listed.key,) if k]
    parent = parent_site(listed)
    scan = await scan_candidates(client, dns, facts, index=index, exclude=exclude, seeds=[parent] if parent else [])
    if search is None or own or any(p.first_party for p in scan.probes):
        return listed, scan, None
    return listed, scan, await search_check(client, search, facts, exclude=exclude + [p.target for p in scan.probes])


def _evidence(lead_id: str, run: dict[str, Any], *, kind: str, source: str, outcome: str, subject: str | None = None,
              detail: dict[str, Any] | None = None, latency_ms: int | None = None,
              cost_usd: float = 0.0) -> VerificationEvidence:
    return VerificationEvidence(lead_id=lead_id, kind=kind, source=source, subject=(subject or None) and subject[:2048],
                                outcome=outcome[:64], detail={**run, **(detail or {})}, latency_ms=latency_ms,
                                cost_usd=round(cost_usd, 6))


def _evidence_rows(lead_id: str, run: dict[str, Any], listed: ListedCheck, scan: CandidateScan,
                   search: SearchCheck | None, decision: Decision, commercial: dict[str, Any],
                   facts: BusinessFacts) -> list[VerificationEvidence]:
    rows = [_evidence(lead_id, run, kind="listed_website", source="http", subject=listed.url or None,
                      outcome=listed.outcome,
                      detail={"kind": listed.kind.value, "urls": listed.urls[:5],
                              **(listed.probe.detail() if listed.probe else {})},
                      latency_ms=listed.probe.latency_ms if listed.probe else None)]
    scan_outcome = ("none" if not scan.candidates else "complete" if scan.completeness >= 0.999 else
                    "failed" if scan.definitive_dns == 0 else "partial")
    rows.append(_evidence(lead_id, run, kind="candidate_dns", source="dns", outcome=scan_outcome,
                          detail=scan.detail(), latency_ms=scan.latency_ms))
    for probe in scan.probes:
        rows.append(_evidence(lead_id, run, kind="candidate_site", source="http", subject=probe.target,
                              outcome=probe.verdict.value, detail=probe.detail(), latency_ms=probe.latency_ms))
    if search is not None:
        for response in search.responses:
            rows.append(_evidence(
                lead_id, run, kind="search_query", source=search.provider, subject=response.kind,
                outcome=response.outcome, latency_ms=response.latency_ms, cost_usd=response.cost_usd,
                detail={"query": response.query, "status": response.status, "error": response.error,
                        "attempts": response.attempts, "hits": [h.url for h in response.hits[:10]]}))
        for probe in search.probes:
            rows.append(_evidence(lead_id, run, kind="search_site", source="http", subject=probe.target,
                                  outcome=probe.verdict.value, detail=probe.detail(), latency_ms=probe.latency_ms))
    probes = ([listed.probe] if listed.probe else []) + scan.probes + (search.probes if search else [])
    rows.append(_evidence(lead_id, run, kind="decision", source="verifier", subject=decision.status.value,
                          outcome=decision.reason.value,
                          detail={**decision.detail(), "commercial": commercial, "phone_known": bool(facts.phone_key),
                                  "phone_checked": phone_checked(facts, probes, search),
                                  "profession": facts.profession}))
    return rows


async def _lost_race(session: AsyncSession, lead: BusinessLead, lead_id: str, run_id: str,
                     search: SearchCheck | None, seen: dict[str, Any]) -> VerifyOutcome:
    """Another writer moved (or deleted) the lead first: nothing about the lead is written, but each search
    call this run already paid for gets a cost row (unless the lead's row is gone), and the outcome carries
    their total cost either way."""
    responses = search.responses if search is not None else []
    rows: list[VerificationEvidence] = []
    if responses and not sa_inspect(lead).detached:
        source = search.provider if search is not None else ""
        rows = [_evidence(lead_id, {}, kind="search_query", source=source, subject=response.kind,
                          outcome="lost_race", latency_ms=response.latency_ms, cost_usd=response.cost_usd,
                          detail={"lost_race": True, "lost_run_id": run_id, "version": VERIFIER_VERSION,
                                  "query": response.query, "status": response.status,
                                  "search_outcome": response.outcome, "error": response.error,
                                  "attempts": response.attempts})
                for response in responses]
        session.add_all(rows)
        await session.flush()
    cost = round(sum(response.cost_usd for response in responses), 6)
    return _outcome(lead, skipped="lost_race", seen=seen, evidence_count=len(rows), cost_usd=cost)


async def verify_lead(
    session: AsyncSession,
    lead: BusinessLead,
    settings: Settings | None = None,
    *,
    client: SafeHttpClient | None = None,
    resolver: Resolver | None = None,
    search: SearchProvider | Literal[False] | None = None,
    domain_index: DomainIndexLookup | Literal["auto"] | None = _AUTO,
    now: datetime | None = None,
    force: bool = False,
) -> VerifyOutcome:
    """Verify ``lead``'s website status and move it out of DISCOVERED/VERIFYING.

    ``client``: SSRF-safe HTTP client (default: the shared per-loop client for ``settings``).
    ``resolver``: DNS resolver for candidate domains (default: the client's guarded resolver).
    ``search``: provider for independent search; None picks Serper/Brave from the settings keys,
    False disables it. ``domain_index``: local Common Crawl lookup ("auto": the engine's index files
    when present). ``force`` ignores ``next_attempt_at``.

    Moves: DISCOVERED -> VERIFYING (LIVENESS_OK), then VERIFYING -> ACTIVE_NO_SITE (claim with its
    reason code, confidence >= threshold), -> DISQUALIFIED (HAS_WEBSITE / LOW_CONFIDENCE), or
    VERIFYING -> VERIFYING (RETRY_TRANSIENT, ``next_attempt_at`` backed off) for UNRESOLVED until
    ``settings.max_retries`` retries were used, then DISQUALIFIED (UNRESOLVED). Writes one
    VerificationEvidence row per check. Does not commit.
    """
    settings = settings or get_settings()
    now = now or utcnow()
    if lead.state not in (LeadState.DISCOVERED, LeadState.VERIFYING):
        return _outcome(lead, skipped="state")
    if (lead.state is LeadState.VERIFYING and not force and lead.next_attempt_at is not None
            and lead.next_attempt_at > now):
        return _outcome(lead, skipped="not_due")

    campaign = await session.get(Campaign, lead.campaign_id)
    limits = dict(campaign.limits or {}) if campaign is not None else {}
    facts = BusinessFacts.from_lead(lead, campaign.profession if campaign is not None else None)
    lead_id = _lead_id(lead)
    listed_raw, socials = lead.listed_website, list(lead.socials or [])
    provenance = dict(lead.provenance or {})
    lead_source, email_known = lead.source, bool(lead.email)

    own_client = False
    shared_search: SearchProvider | None = None
    use_shared = client is None and resolver is None
    if client is None and resolver is not None:
        client, own_client = SafeHttpClient(settings, resolver=resolver), True
    elif client is None:
        client, shared_search = shared(settings)
    # Candidate lookups go through the guarded (bounded, cached) resolver unless the caller chose one.
    dns: Resolver = client.resolver if (resolver is None or own_client) else resolver
    provider: SearchProvider | None
    own_search = False
    if search is False:
        provider = None
    elif search is not None:
        provider = search
    elif use_shared:
        provider = shared_search
    else:
        provider = search_from_settings(settings)
        own_search = provider is not None
    index: DomainIndexLookup | None = default_domain_index() if isinstance(domain_index, str) else domain_index

    poor_sites = poor_sites_from(limits)
    await release_connection(session)  # the checks below are network waits: no pooled connection held
    try:
        listed, scan, search_result = await check_website(client, dns, facts, listed_raw, index=index,
                                                          search=provider, poor_sites=poor_sites)
    finally:
        if own_client:
            await client.aclose()
        if own_search and provider is not None:
            await provider.aclose()

    sources = source_count(lead_source, provenance)
    decision = decide(listed, scan, search_result, facts=facts,
                      has_profiles=bool(profile_urls(socials) or profile_urls(listed.urls)), sources=sources,
                      min_confidence=min_confidence_from(limits), poor_sites=poor_sites)
    rating, reviews = review_signals(provenance)
    site_emails = bool(decision.site and decision.site.get("emails"))
    commercial = commercial_score(value_tier=facts.value_tier, phone_known=bool(facts.phone_key),
                                  email_known=email_known or site_emails, rating=rating, review_count=reviews,
                                  sources=sources)

    # ---- write burst: claim the lead, then move it, then record the evidence -----------------------
    run_id = uuid.uuid4().hex
    seen = _snapshot(lead)
    if lead.state is LeadState.DISCOVERED:
        if not await transition(session, lead, LeadState.VERIFYING, ReasonCode.LIVENESS_OK,
                                 detail={"by": VERIFIER_VERSION, "run_id": run_id}):
            return await _lost_race(session, lead, lead_id, run_id, search_result, seen)
    attempt = lead.retry_count + 1
    values: dict[str, Any] = {"website_status": decision.status, "confidence_score": decision.confidence.value,
                              "commercial_score": commercial.value, "next_attempt_at": None}
    if decision.site is not None:  # the outdated site's audit and emails (contact enrichment reads the emails)
        values["provenance"] = {**provenance, "website_audit": {**decision.site, "checked_at": now.isoformat()}}
    detail = {"run_id": run_id, "attempt": attempt, "confidence": decision.confidence.value,
              "website_status": decision.status.value}
    status = decision.status
    if decision.target is Target.ACTIVE:
        to, reason = LeadState.ACTIVE_NO_SITE, decision.reason
    elif decision.target is Target.DISQUALIFY:
        to, reason = LeadState.DISQUALIFIED, decision.reason
    elif lead.retry_count >= settings.max_retries:
        to, reason = LeadState.DISQUALIFIED, ReasonCode.UNRESOLVED
    else:
        values["next_attempt_at"] = now + timedelta(seconds=lead_retry_delay_s(lead.retry_count + 1, limits))
        to, reason = LeadState.VERIFYING, ReasonCode.RETRY_TRANSIENT
    seen = _snapshot(lead)
    if not await transition(session, lead, to, reason, detail=detail, values=values):
        return await _lost_race(session, lead, lead_id, run_id, search_result, seen)

    run = {"run_id": run_id, "attempt": attempt, "version": VERIFIER_VERSION}
    rows = _evidence_rows(lead_id, run, listed, scan, search_result, decision, commercial.detail(), facts)
    session.add_all(rows)
    await session.flush()
    return VerifyOutcome(
        lead_id=lead_id, state=lead.state, website_status=status, reason=str(reason),
        confidence_score=decision.confidence.value, commercial_score=commercial.value, changed=True,
        retry_at=lead.next_attempt_at, website_url=decision.website_url, evidence_count=len(rows),
        cost_usd=round(sum(r.cost_usd for r in rows), 6), run_id=run_id)


__all__ = ["LEAD_RETRY_BASE_S", "LEAD_RETRY_STEPS_S", "VERIFIER_VERSION", "VerifyOutcome", "aclose_shared",
           "check_website", "lead_retry_delay_s", "shared", "verify_lead"]
