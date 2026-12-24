"""Verification decision and the two 0-100 lead scores.

confidence_score: how sure we are of the ``website_status`` claim
=================================================================

A first-party site found anywhere (listed URL, candidate domain, search result) settles the lead:
``VERIFIED_SITE`` with 95 when the identity check matched the phone and the name
(``verified_first_party``) and 80 when it matched without the phone (``probable_first_party``). It disqualifies
the lead, except when its quality audit (:mod:`wse.app.verify.quality`) found it poor and it is certainly the
business's (phone matched, or the directory-listed site): then the claim is ``POOR_SITE`` and the lead is pitched
a redesign (campaigns opt out with ``limits["poor_sites"] = false``).

An absence claim (``NO_SITE``, ``BROKEN_SITE``, ``PARKED``, ``SOCIAL_ONLY``) adds up the checks that
actually completed and subtracts what went wrong::

    base             NO_SITE 20 | SOCIAL_ONLY 25 | BROKEN_SITE 35 | PARKED 35
                     (BROKEN/PARKED rest on a definitive observation of the listed URL; NO_SITE rests
                     only on a missing record, which on its own proves nothing)
    + candidates     25 x completeness (share of guessed domains whose DNS and, when they resolved,
                     identity probe reached a definitive outcome; 0 when no candidate was possible)
    + cc_index        5 when the local Common Crawl domain index was consulted
    + phone          10 when the lead's phone was actually compared with something: a probe read and
                     judged a page (listed, candidate or search site), or the phone search query
                     completed. A phone nobody compared earns nothing.
    + search         15 per independent search query that completed without finding a first-party site
    + sources         5 when two or more discovery sources list the business
    - transient_dns   3 per guessed domain whose lookup stayed SERVFAIL/timeout (at most 15)
    - transient_site 10 per resolving site whose fetch stayed transient (at most 30)
    - ambiguous      15 per live site with uncorroborated name evidence (at most 30)
    - unverifiable   10 per live site that could not be judged (401/403, non-HTML, TLS verification
                     failure, policy refusal, near-empty page; at most 20)
    - search_failed  10 per search query that failed transiently
    - listed_live    40 when the listed URL serves a live page we cannot attribute
    cap              60 when no independent search completed; 95 always; floor 0
                     45 for NO_SITE when no independent check completed (below)

NO_SITE needs an independent check. It rests on a missing record, and missing records (however many
sources agree), failed requests and guessed names that do not exist prove nothing on their own. So a
NO_SITE claim is made only when at least one check completed that could have found a site the
records missed: a search query, the local Common Crawl index, or a probe that read and judged a page
(a resolving candidate, for instance). Without one the score is capped at 45 (what a missing record
and dead guesses earn: 20 + 25) and the lead is never moved to ACTIVE_NO_SITE, whatever the campaign
threshold.

A claim is made (lead -> ACTIVE_NO_SITE) only when the score reaches the campaign threshold
(``campaign.limits["min_confidence"]``, default 50). Below it, the lead is retried (UNRESOLVED) when a
transient failure contributed, and disqualified (LOW_CONFIDENCE) otherwise. Transient failures never
produce an absence claim on their own: a listed URL that only timed out, or a candidate scan whose
every lookup failed, is UNRESOLVED. A listed URL that answers but cannot be attributed or read
(unverifiable, ambiguous, unrelated) is never claimed absent either (LOW_CONFIDENCE).

commercial_score: how valuable the lead is if the claim holds
=============================================================

::

    value_tier x 8     profession value tier 1-5 (wse.app.professions), unknown -> 2   (max 40)
    + phone 15         valid phone number on the lead
    + email 10         email address on the lead
    + reviews          min(15, round(5 x log10(1 + review_count)))                     (max 15)
    + rating           clamp((rating - 3.0) x 2.5, 0, 5)                               (max 5)
    + sources          min(15, 7.5 x (source_count - 1))                               (max 15)

Review signals come from the lead's provenance when a source recorded them (for example Google Places
``rating`` and ``userRatingCount``; https://developers.google.com/maps/documentation/places/web-service/reference/rest/v1/places).
"""
from __future__ import annotations

import math
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from enum import StrEnum
from typing import Any

from wse.app.models import WebsiteStatus
from wse.app.states import ReasonCode

from .candidates import CandidateScan
from .search import SearchCheck
from .sites import BusinessFacts, ListedCheck, ListedKind, SiteProbe, Verdict

DEFAULT_MIN_CONFIDENCE = 50
NO_SEARCH_CAP = 60
#: The most a NO_SITE claim can score when no independent check completed (missing records only).
RECORDS_ONLY_CAP = 45
CLAIM_CAP = 95
FIRST_PARTY_CONFIDENCE = {"verified_first_party": 95, "probable_first_party": 80}
ABSENCE_BASE = {WebsiteStatus.NO_SITE: 20, WebsiteStatus.SOCIAL_ONLY: 25, WebsiteStatus.BROKEN_SITE: 35,
                WebsiteStatus.PARKED: 35}
CLAIM_REASON = {WebsiteStatus.NO_SITE: ReasonCode.NO_WEBSITE_EVIDENCE,
                WebsiteStatus.SOCIAL_ONLY: ReasonCode.SOCIAL_ONLY,
                WebsiteStatus.BROKEN_SITE: ReasonCode.WEBSITE_BROKEN,
                WebsiteStatus.PARKED: ReasonCode.WEBSITE_PARKED}
CANDIDATE_POINTS = 25.0
INDEX_POINTS = 5.0
PHONE_POINTS = 10.0
SEARCH_POINTS = 15.0
SOURCE_POINTS = 5.0
PENALTIES = {  # (per occurrence, cap)
    "transient_dns": (3.0, 15.0), "transient_site": (10.0, 30.0), "ambiguous": (15.0, 30.0),
    "unverifiable": (10.0, 20.0), "search_failed": (10.0, 30.0), "listed_live": (40.0, 40.0),
}


@dataclass(frozen=True, slots=True)
class Score:
    value: int
    components: dict[str, float]
    capped_by: str | None = None

    def detail(self) -> dict[str, Any]:
        out: dict[str, Any] = {"score": self.value, "components": {k: round(v, 2) for k, v in self.components.items()}}
        if self.capped_by:
            out["capped_by"] = self.capped_by
        return out


def absence_confidence(claim: WebsiteStatus, *, candidate_completeness: float, index_used: bool,
                       phone_checked: bool, searches_completed: int, searches_transient: int = 0,
                       transient_dns: int = 0, transient_sites: int = 0, ambiguous_sites: int = 0,
                       unverifiable_sites: int = 0, source_count: int = 1,
                       listed_live_unattributed: bool = False, independent_check: bool = True) -> Score:
    """The absence formula in the module docstring. ``phone_checked``: the lead's phone was compared
    with a judged page or searched (see :func:`phone_checked`), not merely known.
    ``independent_check``: a search, the Common Crawl index or a judged page completed (see
    :func:`independent_check`); without one a NO_SITE score is capped at ``RECORDS_ONLY_CAP``."""
    parts: dict[str, float] = {"base": float(ABSENCE_BASE.get(claim, 20))}
    parts["candidates"] = CANDIDATE_POINTS * max(0.0, min(1.0, candidate_completeness))
    if index_used:
        parts["cc_index"] = INDEX_POINTS
    if phone_checked:
        parts["phone"] = PHONE_POINTS
    if searches_completed:
        parts["search"] = SEARCH_POINTS * min(2, searches_completed)
    if source_count >= 2:
        parts["sources"] = SOURCE_POINTS
    counts = {"transient_dns": transient_dns, "transient_site": transient_sites, "ambiguous": ambiguous_sites,
              "unverifiable": unverifiable_sites, "search_failed": searches_transient,
              "listed_live": int(listed_live_unattributed)}
    for name, count in counts.items():
        if count:
            each, cap = PENALTIES[name]
            parts[name] = -min(cap, each * count)
    raw = sum(parts.values())
    capped_by = None
    if claim is WebsiteStatus.NO_SITE and not independent_check and raw > RECORDS_ONLY_CAP:
        raw, capped_by = RECORDS_ONLY_CAP, "no_independent_check"
    if not searches_completed and raw > NO_SEARCH_CAP:
        raw, capped_by = NO_SEARCH_CAP, "no_independent_search"
    if raw > CLAIM_CAP:
        raw, capped_by = CLAIM_CAP, "claim_cap"
    return Score(max(0, min(100, int(round(raw)))), parts, capped_by)


_RATING_KEYS = ("rating",)
#: ``user_rating_count`` is how Phase 2 discovery stores Google's ``userRatingCount`` per source member.
_COUNT_KEYS = ("userRatingCount", "user_rating_count", "user_ratings_total", "review_count", "reviewCount",
               "reviews_count")


def review_signals(provenance: Mapping[str, Any]) -> tuple[float | None, int | None]:
    """(rating 0-5, review count) found anywhere in the provenance (the place-level values, not a
    single review's: lists named ``reviews`` are skipped). Largest count and its rating win."""
    best: tuple[float | None, int | None] = (None, None)

    def walk(node: Any, depth: int) -> None:
        nonlocal best
        if depth > 5:
            return
        if isinstance(node, Mapping):
            count = next((node[k] for k in _COUNT_KEYS if isinstance(node.get(k), (int, float))
                          and not isinstance(node.get(k), bool)), None)
            rating = next((node[k] for k in _RATING_KEYS if isinstance(node.get(k), (int, float))
                           and not isinstance(node.get(k), bool) and 0 <= node[k] <= 5), None)
            if count is not None and (best[1] is None or count > best[1]):
                best = (float(rating) if rating is not None else best[0], int(count))
            elif rating is not None and best[0] is None:
                best = (float(rating), best[1])
            for key, value in node.items():
                if key != "reviews":
                    walk(value, depth + 1)
        elif isinstance(node, list):
            for item in node[:50]:
                walk(item, depth + 1)

    walk(provenance, 0)
    return best


def source_count(source: str | None, provenance: Mapping[str, Any]) -> int:
    """Distinct discovery sources that list the business (lead.source plus ``provenance["sources"]``,
    a list of names or a mapping keyed by name)."""
    names = {source} if source else set()
    raw = provenance.get("sources")
    items: Iterable[Any] = raw.keys() if isinstance(raw, Mapping) else (raw if isinstance(raw, list) else ())
    names.update(str(x) for x in items if isinstance(x, str) and x)
    return max(1, len(names))


def commercial_score(*, value_tier: int, phone_known: bool, email_known: bool, rating: float | None,
                     review_count: int | None, sources: int) -> Score:
    parts: dict[str, float] = {"value_tier": 8.0 * max(1, min(5, value_tier))}
    if phone_known:
        parts["phone"] = 15.0
    if email_known:
        parts["email"] = 10.0
    if review_count:
        parts["reviews"] = float(min(15, round(5 * math.log10(1 + max(0, review_count)))))
    if rating is not None:
        parts["rating"] = max(0.0, min(5.0, (rating - 3.0) * 2.5))
    if sources >= 2:
        parts["sources"] = min(15.0, 7.5 * (sources - 1))
    return Score(max(0, min(100, int(round(sum(parts.values()))))), parts)


class Target(StrEnum):
    ACTIVE = "active"            # VERIFYING -> ACTIVE_NO_SITE
    DISQUALIFY = "disqualify"    # VERIFYING -> DISQUALIFIED
    RETRY = "retry"              # VERIFYING -> VERIFYING (or DISQUALIFIED UNRESOLVED when out of retries)


@dataclass(frozen=True, slots=True)
class Decision:
    status: WebsiteStatus
    reason: ReasonCode
    target: Target
    confidence: Score
    website_url: str | None = None
    notes: tuple[str, ...] = field(default_factory=tuple)
    #: For a POOR_SITE claim: the site's audit plus ``emails`` (what :func:`site_record` returns).
    site: dict[str, Any] | None = None

    def detail(self) -> dict[str, Any]:
        out = {"status": self.status.value, "reason": self.reason.value, "target": self.target.value,
               "confidence": self.confidence.detail(), "website_url": self.website_url, "notes": list(self.notes)}
        if self.site is not None:
            out["site_score"] = self.site.get("score")
            out["site_issues"] = [i.get("code") for i in self.site.get("issues") or []]
        return out


_VIA_ORDER = {"listed": 0, "candidate": 1, "search": 2}


def _is_poor(probe: SiteProbe) -> bool:
    return bool(probe.quality and probe.quality.get("poor"))


def _best_first_party(probes: list[SiteProbe]) -> SiteProbe | None:
    """The first-party site that settles the lead: a good one before an outdated one, then the surest identity.

    Regression: an abandoned old site was picked before the business's newer, good one on another domain (the surest
    identity won whatever its quality), so a business with a fine website was offered a redesign."""
    found = [p for p in probes if p.verdict is Verdict.FIRST_PARTY]
    found.sort(key=lambda p: (_is_poor(p), p.identity != "verified_first_party", _VIA_ORDER.get(p.via, 9)))
    return found[0] if found else None


def phone_checked(facts: BusinessFacts, probes: Iterable[SiteProbe], search: SearchCheck | None) -> bool:
    """True when the lead has a phone and it was actually compared: some probe read and judged a page
    (:attr:`SiteProbe.page_judged`), or the phone search query completed."""
    if not facts.phone_key:
        return False
    if search is not None and any(r.ok and r.kind == "phone" for r in search.responses):
        return True
    return any(p.page_judged for p in probes)


def independent_check(scan: CandidateScan, probes: Iterable[SiteProbe], search: SearchCheck | None) -> bool:
    """True when a check that could have found a site the records missed completed: a search query, the local
    Common Crawl index (free), or a probe that read and judged a page (free). The engine qualifies leads without a
    paid search provider; the pitch only says "no website" when a search also found none
    (``outreach.guards.has_independent_absence_check``), so a lead found by the free checks gets neutral wording."""
    return bool((search is not None and search.completed) or scan.index_used or any(p.page_judged for p in probes))


def certainly_theirs(probe: SiteProbe) -> bool:
    """A first-party site sure enough to criticise in a pitch: the business's phone number is on it
    (``verified_first_party``), or a directory lists it as the business's site (found via the listed URL)."""
    return probe.first_party and (probe.identity == "verified_first_party" or probe.via == "listed")


def site_record(probe: SiteProbe, *, checked_at: str | None = None) -> dict[str, Any]:
    """What a POOR_SITE lead keeps in ``provenance["website_audit"]``: the audit and the site's emails (contact
    enrichment reads every ``emails`` field of the provenance)."""
    record: dict[str, Any] = {**(probe.quality or {}), "emails": list(probe.emails), "via": probe.via}
    if checked_at:
        record["checked_at"] = checked_at
    return record


#: Claims that a business lacks a working website of its own: each needs a completed web search.
ABSENCE_CLAIMS = frozenset({WebsiteStatus.NO_SITE, WebsiteStatus.SOCIAL_ONLY, WebsiteStatus.BROKEN_SITE,
                            WebsiteStatus.PARKED})


def decide(listed: ListedCheck, scan: CandidateScan, search: SearchCheck | None, *, facts: BusinessFacts,
           has_profiles: bool, sources: int = 1, min_confidence: int = DEFAULT_MIN_CONFIDENCE,
           poor_sites: bool = True) -> Decision:
    """Turn the three checks into one claim, its confidence and the lead's next move.

    A first-party site disqualifies the lead (HAS_WEBSITE) unless ``poor_sites`` is on, the site is certainly
    the business's (:func:`certainly_theirs`) and its audit found it poor: then the lead is a redesign candidate
    (POOR_SITE, WEBSITE_OUTDATED, moved on like a "no website" claim)."""
    probes = ([listed.probe] if listed.probe else []) + scan.probes + (search.probes if search else [])
    best = _best_first_party(probes)
    if best is not None:
        conf = FIRST_PARTY_CONFIDENCE.get(best.identity or "", 80)
        url = best.final_url or f"https://{best.target}/"
        score = Score(conf, {"first_party": float(conf)})
        if poor_sites and certainly_theirs(best) and best.quality and best.quality.get("poor"):
            return Decision(WebsiteStatus.POOR_SITE, ReasonCode.WEBSITE_OUTDATED, Target.ACTIVE, score, url,
                            (f"outdated first-party site via {best.via}",), site=site_record(best))
        return Decision(WebsiteStatus.VERIFIED_SITE, ReasonCode.HAS_WEBSITE, Target.DISQUALIFY, score, url,
                        (f"first-party site via {best.via}",))

    notes: list[str] = []
    listed_transient = False
    listed_unattributed = False
    if listed.kind is ListedKind.SITE and listed.probe is not None:
        verdict = listed.probe.verdict
        if verdict is Verdict.TRANSIENT:
            listed_transient = True
            claim = WebsiteStatus.NO_SITE
        elif verdict in (Verdict.UNVERIFIABLE, Verdict.AMBIGUOUS, Verdict.UNRELATED):
            listed_unattributed = True
            claim = WebsiteStatus.NO_SITE
            notes.append(f"listed site is live but {verdict.value}")
        elif verdict is Verdict.PARKED:
            claim = WebsiteStatus.PARKED
        elif verdict in (Verdict.SOCIAL, Verdict.DIRECTORY):
            claim = WebsiteStatus.SOCIAL_ONLY
        else:
            claim = WebsiteStatus.BROKEN_SITE
    elif listed.kind in (ListedKind.SOCIAL, ListedKind.DIRECTORY) or has_profiles:
        claim = WebsiteStatus.SOCIAL_ONLY
    elif listed.kind is ListedKind.INVALID and "." in listed.url:
        # Something host-like is listed that we cannot parse (an IDN, a typo): it may be a real site.
        listed_unattributed = True
        claim = WebsiteStatus.NO_SITE
        notes.append("listed website could not be parsed")
    else:
        claim = WebsiteStatus.NO_SITE

    others = scan.probes + (search.probes if search else [])
    searches_transient = search.failed_transient if search else 0
    transient_sites = sum(1 for p in others if p.verdict is Verdict.TRANSIENT)
    independent = independent_check(scan, probes, search)
    score = absence_confidence(
        claim, candidate_completeness=scan.completeness, index_used=scan.index_used,
        phone_checked=phone_checked(facts, probes, search), searches_completed=search.completed if search else 0,
        searches_transient=searches_transient, transient_dns=scan.transient_dns,
        transient_sites=transient_sites, ambiguous_sites=sum(1 for p in others if p.verdict is Verdict.AMBIGUOUS),
        unverifiable_sites=sum(1 for p in others if p.verdict is Verdict.UNVERIFIABLE), source_count=sources,
        listed_live_unattributed=listed_unattributed, independent_check=independent)
    any_transient = bool(listed_transient or scan.transient_dns or transient_sites or searches_transient)
    # Missing records and dead guesses alone never make a NO_SITE claim, whatever the campaign threshold. (Social
    # only, broken and parked rest on observing the listed URL; a possible live site still blocks them below.)
    records_only = claim is WebsiteStatus.NO_SITE and not independent
    # Regression: a live site that may be theirs (bot-blocked, unreadable, or naming the business without its
    # phone) only cost 10-15 points, so the business was still pitched as having no website.
    unruled = sorted({p.target for p in others if p.verdict in (Verdict.UNVERIFIABLE, Verdict.AMBIGUOUS)})

    if listed_transient:
        return Decision(WebsiteStatus.UNRESOLVED, ReasonCode.UNRESOLVED, Target.RETRY, score,
                        notes=("listed site failed transiently",))
    if scan.candidates and scan.definitive_dns == 0:
        return Decision(WebsiteStatus.UNRESOLVED, ReasonCode.UNRESOLVED, Target.RETRY, score,
                        notes=("every candidate lookup failed transiently",))
    if listed_unattributed:
        return Decision(WebsiteStatus.UNRESOLVED, ReasonCode.LOW_CONFIDENCE, Target.DISQUALIFY, score,
                        notes=tuple(notes))
    if unruled and claim in ABSENCE_CLAIMS:
        return Decision(WebsiteStatus.UNRESOLVED, ReasonCode.LOW_CONFIDENCE, Target.DISQUALIFY, score,
                        notes=(*notes, "a live site that may be theirs could not be ruled out: "
                               + ", ".join(unruled[:5])))
    # A specific candidate or search hit resolved to a site that we could not fetch.
    # Other successful checks cannot establish absence until this possible site is ruled out.
    if transient_sites and claim in ABSENCE_CLAIMS:
        return Decision(WebsiteStatus.UNRESOLVED, ReasonCode.UNRESOLVED, Target.RETRY, score,
                        notes=(*notes, "a possible first-party site failed transiently"))
    if score.value >= min_confidence and not records_only:
        return Decision(claim, CLAIM_REASON[claim], Target.ACTIVE, score, notes=tuple(notes))
    if any_transient:
        return Decision(WebsiteStatus.UNRESOLVED, ReasonCode.UNRESOLVED, Target.RETRY, score,
                        notes=("below threshold with transient failures",))
    why = "no independent check completed" if records_only else "below threshold"
    return Decision(claim, ReasonCode.LOW_CONFIDENCE, Target.DISQUALIFY, score, notes=(why,))


def poor_sites_from(limits: Mapping[str, Any] | None) -> bool:
    """``limits["poor_sites"]``: pitch businesses whose own site is outdated (default on; ``false`` opts out)."""
    return (limits or {}).get("poor_sites") is not False


def min_confidence_from(limits: Mapping[str, Any] | None) -> int:
    """``limits["min_confidence"]`` (or ``"confidence_threshold"``) as 0-100, default 50."""
    for key in ("min_confidence", "confidence_threshold"):
        value = (limits or {}).get(key)
        if isinstance(value, (int, float)) and not isinstance(value, bool) and 0 <= value <= 100:
            return int(value)
    return DEFAULT_MIN_CONFIDENCE


__all__ = [
    "ABSENCE_BASE", "CLAIM_CAP", "CLAIM_REASON", "DEFAULT_MIN_CONFIDENCE", "FIRST_PARTY_CONFIDENCE", "NO_SEARCH_CAP",
    "RECORDS_ONLY_CAP", "Decision", "Score", "Target", "absence_confidence", "certainly_theirs", "commercial_score",
    "decide", "independent_check", "min_confidence_from", "phone_checked", "poor_sites_from", "review_signals",
    "site_record", "source_count",
]
