"""Phase 3 scores and the decision table (pure functions, no network)."""
from __future__ import annotations

import pytest

from wse.app.models import WebsiteStatus
from wse.app.states import ReasonCode
from wse.app.verify.candidates import Candidate, CandidateScan
from wse.app.verify.scoring import (
    CLAIM_CAP,
    DEFAULT_MIN_CONFIDENCE,
    NO_SEARCH_CAP,
    Score,
    Target,
    absence_confidence,
    commercial_score,
    decide,
    min_confidence_from,
    phone_checked,
    review_signals,
    source_count,
)
from wse.app.verify.search import SearchCheck, SearchResponse
from wse.app.verify.sites import BusinessFacts, ListedCheck, ListedKind, SiteProbe, Verdict

FACTS = BusinessFacts(name="Acme Plumbing", city="Exampleville", region="OH", trade="plumbing", phone_key="6145550101")


def scan(n: int = 10, *, transient: int = 0, probes: list[SiteProbe] | None = None) -> CandidateScan:
    cands = [Candidate(f"c{i}.test", f"c{i}", "full", "name") for i in range(n)]
    dns = {c.domain: ("servfail" if i < transient else "nxdomain") for i, c in enumerate(cands)}
    return CandidateScan(candidates=cands, dns=dns, probes=probes or [])


def listed(kind: ListedKind = ListedKind.EMPTY, verdict: Verdict | None = None) -> ListedCheck:
    check = ListedCheck(kind=kind, url="https://listed.test/" if kind is ListedKind.SITE else "")
    if verdict is not None:
        check.probe = SiteProbe(target="listed.test", verdict=verdict, via="listed")
    return check


def searched(completed: int = 2, transient: int = 0, probes: list[SiteProbe] | None = None) -> SearchCheck:
    kinds = ["phone", "name_city", "phone", "name_city"]
    ok = [SearchResponse("serper", kinds[i], "q", status=200, cost_usd=0.001) for i in range(completed)]
    bad = [SearchResponse("serper", kinds[completed + i], "q", status=503) for i in range(transient)]
    return SearchCheck(provider="serper", responses=ok + bad, probes=probes or [])


# ------------------------------------------------------------------------------- confidence formula


def test_no_site_without_search_reaches_threshold_but_is_capped() -> None:
    score = absence_confidence(WebsiteStatus.NO_SITE, candidate_completeness=1.0, index_used=True, phone_checked=True,
                               searches_completed=0)
    assert score.value == 60  # 20 + 25 + 5 + 10
    broken = absence_confidence(WebsiteStatus.BROKEN_SITE, candidate_completeness=1.0, index_used=True,
                                phone_checked=True, searches_completed=0, source_count=3)
    assert broken.value == NO_SEARCH_CAP and broken.capped_by == "no_independent_search"


def test_search_lifts_the_cap_but_never_to_certainty() -> None:
    score = absence_confidence(WebsiteStatus.BROKEN_SITE, candidate_completeness=1.0, index_used=True,
                               phone_checked=True, searches_completed=2, source_count=2)
    assert score.value == CLAIM_CAP and score.capped_by == "claim_cap"
    no_site = absence_confidence(WebsiteStatus.NO_SITE, candidate_completeness=1.0, index_used=False,
                                 phone_checked=True, searches_completed=2)
    assert no_site.value == 85


def test_missing_records_alone_are_not_enough() -> None:
    # Nothing listed and no candidate could be checked: only the base counts.
    score = absence_confidence(WebsiteStatus.NO_SITE, candidate_completeness=0.0, index_used=False,
                               phone_checked=False, searches_completed=0)
    assert score.value == 20
    # A missing record plus guessed names that do not exist stays below the default threshold.
    guessed = absence_confidence(WebsiteStatus.NO_SITE, candidate_completeness=1.0, index_used=False,
                                 phone_checked=False, searches_completed=0)
    assert guessed.value == 45 < DEFAULT_MIN_CONFIDENCE
    assert "phone" not in guessed.components


def test_phone_counts_only_when_it_was_compared() -> None:
    assert not phone_checked(FACTS, [], None)  # known, but nothing was read or searched
    assert not phone_checked(FACTS, [SiteProbe("c.test", Verdict.BROKEN)], None)
    shell = SiteProbe("c.test", Verdict.UNVERIFIABLE, identity="thin_page")
    assert not phone_checked(FACTS, [shell], None)  # a near-empty page was read but could not be judged
    assert phone_checked(FACTS, [SiteProbe("c.test", Verdict.UNRELATED, identity="unrelated_page")], None)
    assert phone_checked(FACTS, [], searched(1))  # the phone query completed
    assert not phone_checked(FACTS, [], SearchCheck("serper", [SearchResponse("serper", "name_city", "q", status=200)]))
    no_phone = BusinessFacts(name="Acme Plumbing")
    assert not phone_checked(no_phone, [SiteProbe("c.test", Verdict.UNRELATED, identity="unrelated_page")], searched())


def no_site(*, transient_dns: int = 0, ambiguous_sites: int = 0, listed_live: bool = False) -> Score:
    return absence_confidence(WebsiteStatus.NO_SITE, candidate_completeness=1.0, index_used=False, phone_checked=True,
                              searches_completed=0, transient_dns=transient_dns, ambiguous_sites=ambiguous_sites,
                              listed_live_unattributed=listed_live)


def test_penalties_are_capped() -> None:
    assert no_site().value == 55
    assert no_site(transient_dns=1).value == 52
    assert no_site(transient_dns=50).components["transient_dns"] == -15
    assert no_site(ambiguous_sites=1).value == 40
    assert no_site(ambiguous_sites=5).value == 25
    assert no_site(listed_live=True).value == 15


# ------------------------------------------------------------------------------- commercial formula


def test_commercial_score_components() -> None:
    best = commercial_score(value_tier=5, phone_known=True, email_known=True, rating=5.0, review_count=1000,
                            sources=3)
    assert best.value == 100
    low = commercial_score(value_tier=2, phone_known=False, email_known=False, rating=None, review_count=None,
                           sources=1)
    assert low.value == 16
    mid = commercial_score(value_tier=4, phone_known=True, email_known=False, rating=4.2, review_count=99, sources=2)
    # 32 + 15 + round(5*log10(100))=10 + (4.2-3)*2.5=3 + 7.5
    assert mid.value == 68
    assert set(mid.components) == {"value_tier", "phone", "reviews", "rating", "sources"}


def test_review_signals_prefer_place_level_values() -> None:
    provenance = {"source": "google_places", "google_places": {
        "rating": 4.6, "userRatingCount": 87, "reviews": [{"rating": 1}, {"rating": 5}]}}
    assert review_signals(provenance) == (4.6, 87)
    assert review_signals({"osm": {"tags": {"name": "x"}}}) == (None, None)
    assert review_signals({"a": {"rating": 9, "review_count": True}}) == (None, None)


def test_review_signals_in_the_phase2_provenance_shape() -> None:
    provenance = {"sources": {
        "google_places": [{"id": "g1", "confidence": 0.9, "rating": 4.4, "user_rating_count": 31}],
        "overture": [{"id": "o1", "confidence": 0.8}]}}
    assert review_signals(provenance) == (4.4, 31)
    assert source_count("google_places", provenance) == 2


def test_source_count() -> None:
    assert source_count("overture", {}) == 1
    assert source_count("overture", {"sources": ["overture", "osm", "google_places"]}) == 3
    assert source_count("osm", {"sources": {"osm": {}, "overture": {}}}) == 2
    assert source_count(None, {}) == 1


@pytest.mark.parametrize(("limits", "expected"), [
    ({}, 50), (None, 50), ({"min_confidence": 70}, 70), ({"confidence_threshold": 40}, 40),
    ({"min_confidence": "high"}, 50), ({"min_confidence": 150}, 50), ({"min_confidence": True}, 50),
])
def test_threshold_from_campaign_limits(limits: dict[str, object] | None, expected: int) -> None:
    assert min_confidence_from(limits) == expected


# -------------------------------------------------------------------------------------- decisions


def test_first_party_anywhere_wins() -> None:
    found = SiteProbe(target="acme.test", verdict=Verdict.FIRST_PARTY, via="candidate",
                      identity="probable_first_party", final_url="http://acme.test/")
    decision = decide(listed(ListedKind.SITE, Verdict.BROKEN), scan(probes=[found]), None, facts=FACTS,
                      has_profiles=False)
    assert (decision.status, decision.reason, decision.target) == (
        WebsiteStatus.VERIFIED_SITE, ReasonCode.HAS_WEBSITE, Target.DISQUALIFY)
    assert decision.confidence.value == 80 and decision.website_url == "http://acme.test/"


def test_no_site_needs_more_than_missing_records_and_dead_guesses() -> None:
    weak = decide(listed(), scan(), None, facts=FACTS, has_profiles=False)
    assert (weak.status, weak.reason, weak.target) == (
        WebsiteStatus.NO_SITE, ReasonCode.LOW_CONFIDENCE, Target.DISQUALIFY)
    assert weak.confidence.value == 45 and "phone" not in weak.confidence.components
    checked = decide(listed(), scan(), searched(), facts=FACTS, has_profiles=False)
    assert (checked.status, checked.reason, checked.target) == (
        WebsiteStatus.NO_SITE, ReasonCode.NO_WEBSITE_EVIDENCE, Target.ACTIVE)
    other = SiteProbe(target="c0.test", verdict=Verdict.UNRELATED, via="candidate", identity="unrelated_page")
    judged = decide(listed(), scan(probes=[other]), None, facts=FACTS, has_profiles=False)
    assert judged.confidence.components["phone"] == 10.0 and judged.target is Target.ACTIVE
    indexed = scan()
    indexed.index_used = True
    assert decide(listed(), indexed, None, facts=FACTS, has_profiles=False).target is Target.ACTIVE  # 20+25+5


def test_agreeing_missing_records_are_still_missing_records() -> None:
    # Two sources list no website: +5, but still no check that could have found a site.
    two = decide(listed(), scan(), None, facts=FACTS, has_profiles=False, sources=2)
    assert two.confidence.value == 45 and two.confidence.capped_by == "no_independent_check"
    assert (two.reason, two.target) == (ReasonCode.LOW_CONFIDENCE, Target.DISQUALIFY)
    assert two.notes == ("no independent check completed",)
    # A campaign that lowers its threshold still gets no claim from missing records alone.
    lax = decide(listed(), scan(), None, facts=FACTS, has_profiles=False, sources=2, min_confidence=30)
    assert lax.target is Target.DISQUALIFY
    # Absence claims that rest on observing the listed URL are not affected.
    broken = decide(listed(ListedKind.SITE, Verdict.BROKEN), scan(), None, facts=FACTS, has_profiles=False)
    assert broken.target is Target.ACTIVE


@pytest.mark.parametrize(("check", "profiles", "status", "reason"), [
    (listed(), True, WebsiteStatus.SOCIAL_ONLY, ReasonCode.SOCIAL_ONLY),
    (listed(ListedKind.SOCIAL), False, WebsiteStatus.SOCIAL_ONLY, ReasonCode.SOCIAL_ONLY),
    (listed(ListedKind.DIRECTORY), False, WebsiteStatus.SOCIAL_ONLY, ReasonCode.SOCIAL_ONLY),
    (listed(ListedKind.SITE, Verdict.BROKEN), False, WebsiteStatus.BROKEN_SITE, ReasonCode.WEBSITE_BROKEN),
    (listed(ListedKind.SITE, Verdict.PARKED), False, WebsiteStatus.PARKED, ReasonCode.WEBSITE_PARKED),
    (listed(ListedKind.SITE, Verdict.SOCIAL), False, WebsiteStatus.SOCIAL_ONLY, ReasonCode.SOCIAL_ONLY),
])
def test_absence_claims(check: ListedCheck, profiles: bool, status: WebsiteStatus, reason: ReasonCode) -> None:
    decision = decide(check, scan(), None, facts=FACTS, has_profiles=profiles)
    assert (decision.status, decision.reason, decision.target) == (status, reason, Target.ACTIVE)
    assert decision.confidence.value <= NO_SEARCH_CAP


def test_transient_listed_site_is_retried_never_claimed() -> None:
    decision = decide(listed(ListedKind.SITE, Verdict.TRANSIENT), scan(), searched(), facts=FACTS,
                      has_profiles=False)
    assert (decision.status, decision.reason, decision.target) == (
        WebsiteStatus.UNRESOLVED, ReasonCode.UNRESOLVED, Target.RETRY)


def test_unparseable_host_like_listing_blocks_the_claim() -> None:
    odd = ListedCheck(kind=ListedKind.INVALID, url="joe's plumbing.com")
    decision = decide(odd, scan(), searched(), facts=FACTS, has_profiles=False)
    assert (decision.reason, decision.target) == (ReasonCode.LOW_CONFIDENCE, Target.DISQUALIFY)
    placeholder = ListedCheck(kind=ListedKind.INVALID, url="N/A")
    assert decide(placeholder, scan(), searched(), facts=FACTS, has_profiles=False).target is Target.ACTIVE


def test_all_candidate_lookups_failing_is_retried() -> None:
    decision = decide(listed(), scan(5, transient=5), None, facts=FACTS, has_profiles=False)
    assert decision.target is Target.RETRY and decision.status is WebsiteStatus.UNRESOLVED


@pytest.mark.parametrize("verdict", [Verdict.UNVERIFIABLE, Verdict.AMBIGUOUS, Verdict.UNRELATED])
def test_live_listed_site_we_cannot_attribute_is_low_confidence(verdict: Verdict) -> None:
    decision = decide(listed(ListedKind.SITE, verdict), scan(), searched(), facts=FACTS, has_profiles=False)
    assert (decision.status, decision.reason, decision.target) == (
        WebsiteStatus.UNRESOLVED, ReasonCode.LOW_CONFIDENCE, Target.DISQUALIFY)


def test_below_threshold_with_transient_failures_is_retried() -> None:
    slow = SiteProbe(target="c0.test", verdict=Verdict.TRANSIENT, via="candidate")
    decision = decide(listed(), scan(probes=[slow]), None, facts=FACTS, has_profiles=False)
    assert decision.confidence.value < 50
    assert decision.target is Target.RETRY


@pytest.mark.parametrize("via", ["candidate", "search"])
def test_possible_site_timeout_blocks_even_a_high_confidence_absence_claim(via: str) -> None:
    slow = SiteProbe(target="possible.test", verdict=Verdict.TRANSIENT, via=via)
    scan_result = scan(probes=[slow] if via == "candidate" else [])
    search_result = searched(probes=[slow] if via == "search" else [])
    decision = decide(listed(), scan_result, search_result, facts=FACTS, has_profiles=False)
    assert decision.confidence.value >= DEFAULT_MIN_CONFIDENCE
    assert decision.target is Target.RETRY and decision.status is WebsiteStatus.UNRESOLVED


def test_below_threshold_without_transients_is_disqualified() -> None:
    ambiguous = SiteProbe(target="c0.test", verdict=Verdict.AMBIGUOUS, via="candidate")
    decision = decide(listed(), scan(probes=[ambiguous]), None, facts=FACTS, has_profiles=False)
    # A live site that may be theirs is not "no site": it stays unresolved, and is never pitched.
    assert (decision.status, decision.reason, decision.target) == (
        WebsiteStatus.UNRESOLVED, ReasonCode.LOW_CONFIDENCE, Target.DISQUALIFY)


def test_threshold_is_respected() -> None:
    decision = decide(listed(), scan(), None, facts=FACTS, has_profiles=False, min_confidence=70)
    assert decision.target is Target.DISQUALIFY and decision.reason is ReasonCode.LOW_CONFIDENCE
    with_search = decide(listed(), scan(), searched(), facts=FACTS, has_profiles=False, min_confidence=70)
    assert with_search.target is Target.ACTIVE and with_search.confidence.value == 85


def test_failed_search_lowers_confidence() -> None:
    ok = decide(listed(), scan(), searched(2), facts=FACTS, has_profiles=False)
    flaky = decide(listed(), scan(), searched(1, transient=1), facts=FACTS, has_profiles=False)
    assert flaky.confidence.value == ok.confidence.value - 25
