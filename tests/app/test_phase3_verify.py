"""Phase 3 ``verify_lead`` end to end: offline web + DNS, real async SQLite, state machine and evidence."""
from __future__ import annotations

import dataclasses
from collections.abc import AsyncIterator, Callable
from datetime import timedelta
from typing import Any

import httpx
import pytest
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from tests.app.factories import make_campaign, make_lead
from tests.app.test_phase3_support import (
    PARKED_PAGE,
    FakeResolver,
    LocalWeb,
    Route,
    business_page,
    make_client,
)
from wse.app.models import BusinessLead, LeadTransition, VerificationEvidence, WebsiteStatus
from wse.app.outreach.guards import has_independent_absence_check, latest_run
from wse.app.settings import Settings
from wse.app.states import LeadState, ReasonCode, utcnow
from wse.app.verify import SafeHttpClient, VerifyOutcome, verify_lead
from wse.app.verify.net import DnsStatus
from wse.app.verify.search import SERPER_COST_USD, SerperSearch
from wse.app.verify.service import LEAD_RETRY_BASE_S, aclose_shared, shared

#: These call paid providers directly, so they need the spend scope production code always opens.
pytestmark = pytest.mark.usefixtures("paid_scope")

NAME = "Example Plumbing 1"
PHONE = "(614) 555-0101"
FIRST_PARTY = business_page(NAME, phone=PHONE, city="Exampleville")


@pytest.fixture
async def web() -> AsyncIterator[LocalWeb]:
    server = LocalWeb()
    await server.start()
    yield server
    await server.stop()


async def add_lead(session: AsyncSession, *, limits: dict[str, Any] | None = None, **over: Any) -> BusinessLead:
    campaign = make_campaign(**({"limits": limits} if limits is not None else {}))
    lead = make_lead(campaign, 1, **over)
    session.add_all([campaign, lead])
    await session.commit()
    return lead


async def run(session: AsyncSession, lead: BusinessLead, settings: Settings, client: SafeHttpClient,
              **kw: Any) -> VerifyOutcome:
    kw.setdefault("search", False)
    kw.setdefault("domain_index", None)
    outcome = await verify_lead(session, lead, settings, client=client, **kw)
    await session.commit()
    return outcome


async def history(session: AsyncSession, lead_id: str) -> list[tuple[LeadState | None, LeadState, str | None]]:
    rows = await session.scalars(select(LeadTransition).where(LeadTransition.lead_id == lead_id)
                                 .order_by(LeadTransition.at))
    return [(t.from_state, t.to_state, t.reason_code) for t in rows]


async def evidence(session: AsyncSession, lead_id: str) -> list[VerificationEvidence]:
    rows = await session.scalars(select(VerificationEvidence).where(VerificationEvidence.lead_id == lead_id)
                                 .order_by(VerificationEvidence.created_at, VerificationEvidence.kind))
    return list(rows)


def serper(handler: Callable[[httpx.Request], httpx.Response]) -> tuple[SerperSearch, httpx.AsyncClient]:
    api = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    return SerperSearch("test-key-not-real", client=api), api


def nothing_found() -> tuple[SerperSearch, httpx.AsyncClient]:
    """A completed web search that finds only a directory listing: the independent check every absence claim
    (no site, social only, broken, parked) needs."""
    return serper(lambda request: httpx.Response(
        200, json={"organic": [{"title": "Yelp", "link": "https://www.yelp.com/biz/x"}]}))


# ----------------------------------------------------------------------------------- has a website


async def test_listed_first_party_site_disqualifies(session: AsyncSession, settings: Settings, web: LocalWeb) -> None:
    web.page("exampleplumbing1.test", FIRST_PARTY)
    lead = await add_lead(session, listed_website="http://exampleplumbing1.test/")
    async with make_client(settings, web, FakeResolver()) as client:
        outcome = await run(session, lead, settings, client)
    assert (outcome.state, outcome.website_status, outcome.reason) == (
        LeadState.DISQUALIFIED, WebsiteStatus.VERIFIED_SITE, ReasonCode.HAS_WEBSITE)
    assert outcome.confidence_score == 95 and outcome.changed
    assert outcome.website_url == "http://exampleplumbing1.test/"
    assert await history(session, lead.id) == [
        (LeadState.DISCOVERED, LeadState.VERIFYING, ReasonCode.LIVENESS_OK),
        (LeadState.VERIFYING, LeadState.DISQUALIFIED, ReasonCode.HAS_WEBSITE)]
    rows = await evidence(session, lead.id)
    assert {r.kind for r in rows} == {"listed_website", "candidate_dns", "decision"}
    listed = next(r for r in rows if r.kind == "listed_website")
    assert listed.outcome == "first_party" and listed.detail["identity"] == "verified_first_party"
    assert all(r.detail["run_id"] == outcome.run_id and r.detail["attempt"] == 1 for r in rows)
    await session.refresh(lead)
    assert lead.website_status is WebsiteStatus.VERIFIED_SITE and lead.confidence_score == 95


async def test_candidate_domain_found(session: AsyncSession, settings: Settings, web: LocalWeb) -> None:
    web.page("exampleplumbing1.com", FIRST_PARTY)
    lead = await add_lead(session)
    async with make_client(settings, web, FakeResolver()) as client:
        outcome = await run(session, lead, settings, client)
    assert outcome.reason == ReasonCode.HAS_WEBSITE
    assert outcome.website_url == "http://exampleplumbing1.com/"
    kinds = [r.kind for r in await evidence(session, lead.id)]
    assert "candidate_site" in kinds


# ------------------------------------------------------------------------------------ absence claims


async def test_missing_record_and_dead_guesses_alone_claim_nothing(session: AsyncSession, settings: Settings) -> None:
    # Default deployment: no search key. Nothing is listed and every guessed domain is NXDOMAIN, so no
    # page was read and the phone was never compared with anything: no absence claim.
    lead = await add_lead(session)
    async with make_client(settings, None, FakeResolver()) as client:
        outcome = await run(session, lead, settings, client, search=None)
    assert (outcome.state, outcome.website_status, outcome.reason) == (
        LeadState.DISQUALIFIED, WebsiteStatus.NO_SITE, ReasonCode.LOW_CONFIDENCE)
    assert outcome.confidence_score == 45  # base 20 + candidates 25; no phone points without a comparison
    assert outcome.commercial_score == 65  # plumber tier 5 (40) + phone 15 + email 10
    rows = {r.kind: r for r in await evidence(session, lead.id)}
    assert rows["candidate_dns"].outcome == "complete"
    assert rows["listed_website"].outcome == "empty"
    decision = rows["decision"].detail
    assert decision["confidence"]["components"] == {"base": 20.0, "candidates": 25.0}
    assert decision["phone_known"] is True and decision["phone_checked"] is False
    assert decision["commercial"]["score"] == 65


async def test_campaign_threshold_blocks_weak_claims(session: AsyncSession, settings: Settings) -> None:
    lead = await add_lead(session, limits={"min_confidence": 70})
    async with make_client(settings, None, FakeResolver()) as client:
        outcome = await run(session, lead, settings, client)
    assert (outcome.state, outcome.website_status, outcome.reason) == (
        LeadState.DISQUALIFIED, WebsiteStatus.NO_SITE, ReasonCode.LOW_CONFIDENCE)


async def test_broken_listed_site(session: AsyncSession, settings: Settings) -> None:
    lead = await add_lead(session, listed_website="https://gone-plumbing.test/")
    provider, api = nothing_found()
    async with api, make_client(settings, None, FakeResolver()) as client:
        outcome = await run(session, lead, settings, client, search=provider)
    assert (outcome.state, outcome.website_status, outcome.reason) == (
        LeadState.ACTIVE_NO_SITE, WebsiteStatus.BROKEN_SITE, ReasonCode.WEBSITE_BROKEN)


@pytest.mark.parametrize("over", [{"listed_website": "https://gone-plumbing.test/"},
                                  {"listed_website": "https://www.facebook.com/exampleplumbing1"},
                                  {"socials": ["https://www.instagram.com/exampleplumbing1"]}])
async def test_free_checks_qualify_without_a_paid_search(session: AsyncSession, settings: Settings,
                                                         over: dict[str, Any]) -> None:
    """The engine runs without a paid search provider: a dead listed site or a social-only listing still makes a
    lead (the pitch then never says "no website": that needs a completed search, see the outreach guards)."""
    lead = await add_lead(session, **over)
    async with make_client(settings, None, FakeResolver()) as client:
        outcome = await run(session, lead, settings, client, search=None)
    assert outcome.state is LeadState.ACTIVE_NO_SITE


async def test_parked_listed_site(session: AsyncSession, settings: Settings, web: LocalWeb) -> None:
    web.page("exampleplumbing1.test", PARKED_PAGE)
    lead = await add_lead(session, listed_website="exampleplumbing1.test")
    provider, api = nothing_found()
    async with api, make_client(settings, web, FakeResolver()) as client:
        outcome = await run(session, lead, settings, client, search=provider)
    assert (outcome.state, outcome.website_status, outcome.reason) == (
        LeadState.ACTIVE_NO_SITE, WebsiteStatus.PARKED, ReasonCode.WEBSITE_PARKED)


@pytest.mark.parametrize("over", [{"listed_website": "https://www.facebook.com/exampleplumbing1"},
                                  {"socials": ["https://www.instagram.com/exampleplumbing1"]}])
async def test_social_only(session: AsyncSession, settings: Settings, over: dict[str, Any]) -> None:
    lead = await add_lead(session, **over)
    provider, api = nothing_found()
    async with api, make_client(settings, None, FakeResolver()) as client:
        outcome = await run(session, lead, settings, client, search=provider)
    assert (outcome.state, outcome.website_status, outcome.reason) == (
        LeadState.ACTIVE_NO_SITE, WebsiteStatus.SOCIAL_ONLY, ReasonCode.SOCIAL_ONLY)


async def test_ambiguous_candidate_is_low_confidence(session: AsyncSession, settings: Settings,
                                                     web: LocalWeb) -> None:
    web.page("exampleplumbing1.com", "<html><title>Welcome</title><body><p>Plumbing and drains.</p></body></html>")
    lead = await add_lead(session)
    async with make_client(settings, web, FakeResolver()) as client:
        outcome = await run(session, lead, settings, client)
    assert (outcome.state, outcome.website_status, outcome.reason) == (
        LeadState.DISQUALIFIED, WebsiteStatus.UNRESOLVED, ReasonCode.LOW_CONFIDENCE)
    decision = next(r for r in await evidence(session, lead.id) if r.kind == "decision").detail
    assert decision["notes"] == ["a live site that may be theirs could not be ruled out: exampleplumbing1.com"]


async def test_an_ambiguous_site_blocks_the_claim_even_after_a_clean_search(
        session: AsyncSession, settings: Settings, web: LocalWeb) -> None:
    """Regression: a live guessed domain naming the trade but not proven theirs only cost 15 points, so with a
    clean search the business was still pitched as having no website."""
    web.page("exampleplumbing1.com", "<html><title>Welcome</title><body><p>Plumbing and drains.</p></body></html>")
    lead = await add_lead(session)
    provider, api = nothing_found()
    async with api, make_client(settings, web, FakeResolver()) as client:
        outcome = await run(session, lead, settings, client, search=provider)
    assert (outcome.state, outcome.website_status) == (LeadState.DISQUALIFIED, WebsiteStatus.UNRESOLVED)


async def test_live_unattributed_listed_site(session: AsyncSession, settings: Settings, web: LocalWeb) -> None:
    web.add("exampleplumbing1.test", "/", Route(status=403, body="denied"))
    lead = await add_lead(session, listed_website="http://exampleplumbing1.test/")
    async with make_client(settings, web, FakeResolver()) as client:
        outcome = await run(session, lead, settings, client)
    assert (outcome.state, outcome.website_status, outcome.reason) == (
        LeadState.DISQUALIFIED, WebsiteStatus.UNRESOLVED, ReasonCode.LOW_CONFIDENCE)


# --------------------------------------------------------- live sites never claimed broken or parked


async def test_unverifiable_certificate_is_never_a_broken_claim(session: AsyncSession, settings: Settings,
                                                                web: LocalWeb) -> None:
    # The site works in browsers (they complete the chain through AIA); OpenSSL cannot verify it.
    # http:// forwards to https://. Even with search, which fails on the same site, nothing is claimed.
    web.https = "bad_cert"
    web.redirect("exampleplumbing1.test", "https://exampleplumbing1.test/", status=301)

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"organic": [{"title": NAME, "link": "https://exampleplumbing1.test/"}]})

    provider, api = serper(handler)
    lead = await add_lead(session, listed_website="https://exampleplumbing1.test/")
    async with api, make_client(settings, web, FakeResolver()) as client:
        outcome = await run(session, lead, settings, client, search=provider)
    assert (outcome.state, outcome.website_status, outcome.reason) == (
        LeadState.DISQUALIFIED, WebsiteStatus.UNRESOLVED, ReasonCode.LOW_CONFIDENCE)
    listed = next(r for r in await evidence(session, lead.id) if r.kind == "listed_website")
    assert listed.outcome == "unverifiable"


async def test_closed_tls_handshake_is_retried_not_claimed(session: AsyncSession, settings: Settings,
                                                           web: LocalWeb) -> None:
    web.https = "eof"  # the server closes every handshake (overload, connection limits, a WAF)
    web.redirect("exampleplumbing1.test", "https://exampleplumbing1.test/", status=301)
    lead = await add_lead(session, listed_website="https://exampleplumbing1.test/")
    async with make_client(settings, web, FakeResolver()) as client:
        outcome = await run(session, lead, settings, client)
    assert (outcome.state, outcome.website_status, outcome.reason) == (
        LeadState.VERIFYING, WebsiteStatus.UNRESOLVED, ReasonCode.RETRY_TRANSIENT)


async def test_redirect_to_a_nonstandard_port_is_never_a_broken_claim(session: AsyncSession, settings: Settings,
                                                                      web: LocalWeb) -> None:
    web.redirect("exampleplumbing1.test", "http://exampleplumbing1.test:8080/", status=301)
    lead = await add_lead(session, listed_website="http://exampleplumbing1.test/")
    async with make_client(settings, web, FakeResolver()) as client:
        outcome = await run(session, lead, settings, client)
    assert (outcome.state, outcome.website_status, outcome.reason) == (
        LeadState.DISQUALIFIED, WebsiteStatus.UNRESOLVED, ReasonCode.LOW_CONFIDENCE)


async def test_live_site_saying_coming_soon_is_not_parked(session: AsyncSession, settings: Settings,
                                                          web: LocalWeb) -> None:
    home = ("<!doctype html><html><head><title>Example Plumbing 1 | Exampleville plumber</title></head><body>"
            "<h1>Example Plumbing 1</h1><p>Plumbing repair and drain cleaning in Exampleville since 1998. "
            "Call (614) 555-0199. Our second location is coming soon!</p>"
            '<a href="/contact">Contact us</a></body></html>')
    web.page("exampleplumbing1.test", home)
    web.page("exampleplumbing1.test", FIRST_PARTY, path="/contact")
    lead = await add_lead(session, listed_website="http://exampleplumbing1.test/")
    async with make_client(settings, web, FakeResolver()) as client:
        outcome = await run(session, lead, settings, client)
    assert (outcome.state, outcome.website_status, outcome.reason) == (
        LeadState.DISQUALIFIED, WebsiteStatus.VERIFIED_SITE, ReasonCode.HAS_WEBSITE)
    assert ("exampleplumbing1.test", "/contact") in web.requests


async def test_listed_google_site_is_a_website(session: AsyncSession, settings: Settings, web: LocalWeb) -> None:
    web.page("sites.google.com", FIRST_PARTY, path="/view/exampleplumbing1")
    lead = await add_lead(session, listed_website="https://sites.google.com/view/exampleplumbing1")
    async with make_client(settings, web, FakeResolver()) as client:
        outcome = await run(session, lead, settings, client)
    assert (outcome.state, outcome.website_status, outcome.reason) == (
        LeadState.DISQUALIFIED, WebsiteStatus.VERIFIED_SITE, ReasonCode.HAS_WEBSITE)
    assert outcome.website_url == "http://sites.google.com/view/exampleplumbing1"
    assert ("sites.google.com", "/") not in web.requests


async def test_listed_deep_link_to_facebook_on_a_live_site(session: AsyncSession, settings: Settings,
                                                           web: LocalWeb) -> None:
    web.page("exampleplumbing1.test", FIRST_PARTY)
    web.redirect("exampleplumbing1.test", "https://www.facebook.com/exampleplumbing1", path="/fb")
    lead = await add_lead(session, listed_website="http://exampleplumbing1.test/fb")
    async with make_client(settings, web, FakeResolver()) as client:
        outcome = await run(session, lead, settings, client)
    assert (outcome.state, outcome.reason) == (LeadState.DISQUALIFIED, ReasonCode.HAS_WEBSITE)


async def test_js_shell_on_the_business_domain_blocks_the_claim(session: AsyncSession, settings: Settings,
                                                                web: LocalWeb) -> None:
    web.page("exampleplumbing1.com", '<!doctype html><html><head><title>Home</title></head><body>'
                                     '<div id="root"></div><script src="/static/js/main.3f2a.js"></script>'
                                     "</body></html>")
    lead = await add_lead(session)
    async with make_client(settings, web, FakeResolver()) as client:
        outcome = await run(session, lead, settings, client)
    assert (outcome.state, outcome.reason) == (LeadState.DISQUALIFIED, ReasonCode.LOW_CONFIDENCE)
    probe = next(r for r in await evidence(session, lead.id) if r.kind == "candidate_site")
    assert (probe.subject, probe.outcome) == ("exampleplumbing1.com", "unverifiable")
    assert outcome.confidence_score == 35  # 20 + 25 - 10: penalised like an unreadable site, no phone points


async def test_dead_listed_subdomain_does_not_hide_the_live_apex(session: AsyncSession, settings: Settings,
                                                                 web: LocalWeb) -> None:
    web.page("exampleplumbing1.com", FIRST_PARTY)
    lead = await add_lead(session, listed_website="http://shop.exampleplumbing1.com/")
    async with make_client(settings, web, FakeResolver()) as client:
        outcome = await run(session, lead, settings, client)
    assert (outcome.state, outcome.website_status, outcome.reason) == (
        LeadState.DISQUALIFIED, WebsiteStatus.VERIFIED_SITE, ReasonCode.HAS_WEBSITE)
    assert web.hits("exampleplumbing1.com") >= 1


async def test_parent_of_a_dead_listed_subdomain_is_checked(session: AsyncSession, settings: Settings,
                                                            web: LocalWeb) -> None:
    web.page("ep1-pipes.test", FIRST_PARTY)  # not derivable from the name: only the listing points here
    lead = await add_lead(session, listed_website="http://shop.ep1-pipes.test/")
    async with make_client(settings, web, FakeResolver()) as client:
        outcome = await run(session, lead, settings, client)
    assert outcome.reason == ReasonCode.HAS_WEBSITE
    scan = next(r for r in await evidence(session, lead.id) if r.kind == "candidate_dns")
    assert scan.detail["candidates"][1] == {"domain": "ep1-pipes.test", "variant": "listed_parent",
                                            "source": "listed", "dns": "ok"}


# ------------------------------------------------------------------------------- transient -> retry


async def test_transient_failures_retry_then_give_up(session: AsyncSession, settings: Settings,
                                                     web: LocalWeb) -> None:
    settings = dataclasses.replace(settings, max_retries=1)
    web.add("exampleplumbing1.test", "/", Route(status=503))
    lead = await add_lead(session, listed_website="http://exampleplumbing1.test/")
    async with make_client(settings, web, FakeResolver()) as client:
        start = utcnow()
        first = await run(session, lead, settings, client)
        assert (first.state, first.website_status, first.reason) == (
            LeadState.VERIFYING, WebsiteStatus.UNRESOLVED, ReasonCode.RETRY_TRANSIENT)
        assert first.retry_at is not None
        wait = (first.retry_at - start).total_seconds()
        assert LEAD_RETRY_BASE_S * 0.5 - 1 <= wait <= LEAD_RETRY_BASE_S + 1
        await session.refresh(lead)
        assert lead.retry_count == 1

        early = await run(session, lead, settings, client)
        assert early.skipped == "not_due" and not early.changed

        final = await run(session, lead, settings, client, now=first.retry_at + timedelta(seconds=1))
    assert (final.state, final.website_status, final.reason) == (
        LeadState.DISQUALIFIED, WebsiteStatus.UNRESOLVED, ReasonCode.UNRESOLVED)
    assert final.retry_at is None
    assert [h[1:] for h in await history(session, lead.id)] == [
        (LeadState.VERIFYING, ReasonCode.LIVENESS_OK), (LeadState.VERIFYING, ReasonCode.RETRY_TRANSIENT),
        (LeadState.DISQUALIFIED, ReasonCode.UNRESOLVED)]
    attempts = sorted({r.detail["attempt"] for r in await evidence(session, lead.id)})
    assert attempts == [1, 2]


async def test_dns_outage_never_claims_absence(session: AsyncSession, settings: Settings) -> None:
    lead = await add_lead(session)
    async with make_client(settings, None, FakeResolver(default=DnsStatus.SERVFAIL)) as client:
        outcome = await run(session, lead, settings, client)
    assert (outcome.state, outcome.website_status, outcome.reason) == (
        LeadState.VERIFYING, WebsiteStatus.UNRESOLVED, ReasonCode.RETRY_TRANSIENT)


async def test_campaign_overrides_retry_base(session: AsyncSession, settings: Settings) -> None:
    lead = await add_lead(session, limits={"verify_retry_base_s": 10})
    now = utcnow()
    async with make_client(settings, None, FakeResolver(default=DnsStatus.TIMEOUT)) as client:
        outcome = await run(session, lead, settings, client, now=now)
    assert outcome.retry_at is not None
    assert 5 <= (outcome.retry_at - now).total_seconds() <= 10


# ------------------------------------------------------------------------------------------ search


async def test_search_confirms_absence_and_records_cost(session: AsyncSession, settings: Settings) -> None:
    queries: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        queries.append(request.read().decode())
        return httpx.Response(200, json={"organic": [{"title": "Yelp", "link": "https://www.yelp.com/biz/x"}]})

    provider, api = serper(handler)
    lead = await add_lead(session)
    async with api, make_client(settings, None, FakeResolver()) as client:
        outcome = await run(session, lead, settings, client, search=provider)
    assert (outcome.state, outcome.website_status) == (LeadState.ACTIVE_NO_SITE, WebsiteStatus.NO_SITE)
    assert outcome.confidence_score == 85  # 20 + 25 + 10 + 2 x 15
    assert outcome.cost_usd == pytest.approx(2 * SERPER_COST_USD)
    rows = [r for r in await evidence(session, lead.id) if r.kind == "search_query"]
    assert sorted(r.subject or "" for r in rows) == ["name_city", "phone"]
    assert all(r.source == "serper" and r.cost_usd == SERPER_COST_USD and r.outcome == "ok" for r in rows)
    assert "test-key-not-real" not in str([r.detail for r in rows])
    assert len(queries) == 2


async def test_search_finds_the_site(session: AsyncSession, settings: Settings, web: LocalWeb) -> None:
    web.page("ep1-pipes.test", FIRST_PARTY)

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"organic": [{"title": NAME, "link": "http://ep1-pipes.test/"}]})

    provider, api = serper(handler)
    lead = await add_lead(session)
    async with api, make_client(settings, web, FakeResolver()) as client:
        outcome = await run(session, lead, settings, client, search=provider)
    assert outcome.reason == ReasonCode.HAS_WEBSITE
    assert outcome.website_url == "http://ep1-pipes.test/"
    assert any(r.kind == "search_site" and r.outcome == "first_party" for r in await evidence(session, lead.id))


async def test_reverse_phone_page_is_not_the_business_site(session: AsyncSession, settings: Settings,
                                                           web: LocalWeb) -> None:
    web.page("phonelookup.test", "<html><head><title>Reverse phone lookup</title></head><body><h1>Who called me?</h1>"
                                 "<p>Search any US phone number to see the caller name, carrier and location. Free "
                                 "reverse phone lookup with millions of community reports about unknown callers and "
                                 "spam numbers.</p></body></html>")
    web.page("phonelookup.test", "<html><head><title>Who called me? 614-555-0101</title></head><body>"
                                 "<h2>Example Plumbing 1</h2><p>(614) 555-0101 - Exampleville OH - plumbing</p>"
                                 "<h2>Other Business</h2><p>(614) 555-0177</p></body></html>", path="/614-555-0101")

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"organic": [{"title": "614-555-0101",
                                                      "link": "http://phonelookup.test/614-555-0101"}]})

    provider, api = serper(handler)
    lead = await add_lead(session)
    async with api, make_client(settings, web, FakeResolver()) as client:
        outcome = await run(session, lead, settings, client, search=provider)
    assert (outcome.state, outcome.website_status, outcome.reason) == (
        LeadState.ACTIVE_NO_SITE, WebsiteStatus.NO_SITE, ReasonCode.NO_WEBSITE_EVIDENCE)
    assert outcome.website_url is None
    assert ("phonelookup.test", "/614-555-0101") not in web.requests


async def test_search_is_skipped_when_a_site_is_already_found(session: AsyncSession, settings: Settings,
                                                              web: LocalWeb) -> None:
    calls: list[int] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(1)
        return httpx.Response(200, json={"organic": []})

    web.page("exampleplumbing1.test", FIRST_PARTY)
    provider, api = serper(handler)
    lead = await add_lead(session, listed_website="exampleplumbing1.test")
    async with api, make_client(settings, web, FakeResolver()) as client:
        outcome = await run(session, lead, settings, client, search=provider)
    assert outcome.reason == ReasonCode.HAS_WEBSITE
    assert calls == []  # no paid call when the listed site already settles it


# ---------------------------------------------------------------------------- idempotency and races


BROKEN_LISTING = "https://gone-plumbing.test/"  # NXDOMAIN: a definitive BROKEN_SITE claim (with a search)


async def test_rerun_after_a_decision_is_a_no_op(session: AsyncSession, settings: Settings) -> None:
    lead = await add_lead(session, listed_website=BROKEN_LISTING)
    provider, api = nothing_found()
    async with api, make_client(settings, None, FakeResolver()) as client:
        first = await run(session, lead, settings, client, search=provider)
        again = await run(session, lead, settings, client, search=provider)
    assert first.state is LeadState.ACTIVE_NO_SITE
    assert again.skipped == "state" and not again.changed and again.state is LeadState.ACTIVE_NO_SITE
    assert again.confidence_score == first.confidence_score
    assert len(await history(session, lead.id)) == 2
    assert len({r.detail["run_id"] for r in await evidence(session, lead.id)}) == 1


async def test_concurrent_verifiers_write_once(session_factory: async_sessionmaker[AsyncSession],
                                               settings: Settings) -> None:
    async with session_factory() as setup:
        lead_id = (await add_lead(setup, listed_website=BROKEN_LISTING)).id
    provider, api = nothing_found()
    async with session_factory() as a, session_factory() as b, api, \
            make_client(settings, None, FakeResolver()) as client:
        lead_a = await a.get_one(BusinessLead, lead_id)
        lead_b = await b.get_one(BusinessLead, lead_id)  # same snapshot: DISCOVERED
        won = await run(a, lead_a, settings, client, search=provider)
        lost = await run(b, lead_b, settings, client, search=provider)
    assert won.changed and won.state is LeadState.ACTIVE_NO_SITE
    assert lost.skipped == "lost_race" and not lost.changed
    async with session_factory() as check:
        count = await check.scalar(select(func.count()).select_from(VerificationEvidence)
                                   .where(VerificationEvidence.lead_id == lead_id))
        rows = await evidence(check, lead_id)
        assert count == len(rows)
        # The winner's run wrote its evidence once; the loser keeps only the searches it paid for.
        assert sum(1 for r in rows if r.detail.get("run_id") == won.run_id) == won.evidence_count
        assert all(r.kind == "search_query" for r in rows if r.detail.get("run_id") != won.run_id)
        assert len(await history(check, lead_id)) == 2


@pytest.mark.parametrize("start", [LeadState.DISCOVERED, LeadState.VERIFYING])
async def test_lost_race_still_records_paid_search_cost(session_factory: async_sessionmaker[AsyncSession],
                                                        settings: Settings, start: LeadState) -> None:
    # Regression: both workers paid for the searches, but the loser returned cost 0 and wrote nothing, so
    # that spend appeared nowhere. DISCOVERED loses at the claim, a due VERIFYING lead at the final move.
    calls: list[int] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(1)
        return httpx.Response(200, json={"organic": [{"title": "Yelp", "link": "https://www.yelp.com/biz/x"}]})

    async with session_factory() as setup:
        lead_id = (await add_lead(setup, state=start)).id
    provider, api = serper(handler)
    async with api, session_factory() as a, session_factory() as b, \
            make_client(settings, None, FakeResolver()) as client:
        lead_a = await a.get_one(BusinessLead, lead_id)
        lead_b = await b.get_one(BusinessLead, lead_id)  # same snapshot
        won = await run(a, lead_a, settings, client, search=provider)
        lost = await run(b, lead_b, settings, client, search=provider)
    assert won.changed and won.state is LeadState.ACTIVE_NO_SITE
    assert lost.skipped == "lost_race" and not lost.changed and lost.state is LeadState.ACTIVE_NO_SITE
    assert len(calls) == 4  # both runs paid for two queries
    assert lost.cost_usd == pytest.approx(2 * SERPER_COST_USD) and lost.evidence_count == 2
    async with session_factory() as check:
        rows = await evidence(check, lead_id)
        assert sum(r.cost_usd for r in rows) == pytest.approx(4 * SERPER_COST_USD)
        spent = [r for r in rows if r.outcome == "lost_race"]
        assert len(spent) == 2 and {r.kind for r in spent} == {"search_query"}
        assert all(r.source == "serper" and r.cost_usd == SERPER_COST_USD for r in spent)
        assert all(r.detail["lost_race"] is True and "run_id" not in r.detail for r in spent)
        assert "test-key-not-real" not in str([r.detail for r in spent])
        # The loser's rows are not a verify run: the winner's run still decides the outreach wording.
        assert {r.detail["run_id"] for r in latest_run(rows)} == {won.run_id}
        lead = await check.get_one(BusinessLead, lead_id)
        assert has_independent_absence_check(lead, rows)
        assert len(await history(check, lead_id)) == (2 if start is LeadState.DISCOVERED else 1)


async def test_lost_race_on_a_deleted_lead_reports_cost_without_rows(
        session_factory: async_sessionmaker[AsyncSession], settings: Settings) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"organic": []})

    async with session_factory() as setup:
        lead_id = (await add_lead(setup)).id
    provider, api = serper(handler)
    async with api, session_factory() as a, session_factory() as b, \
            make_client(settings, None, FakeResolver()) as client:
        stale = await b.get_one(BusinessLead, lead_id)
        await a.delete(await a.get_one(BusinessLead, lead_id))
        await a.commit()
        lost = await run(b, stale, settings, client, search=provider)  # commits: must not violate the FK
    assert lost.skipped == "lost_race" and lost.evidence_count == 0
    assert lost.cost_usd == pytest.approx(2 * SERPER_COST_USD)
    async with session_factory() as check:
        assert await evidence(check, lead_id) == []


async def test_terminal_leads_are_left_alone(session: AsyncSession, settings: Settings) -> None:
    lead = await add_lead(session, state=LeadState.DISQUALIFIED)
    async with make_client(settings, None, FakeResolver()) as client:
        outcome = await run(session, lead, settings, client)
    assert outcome.skipped == "state" and outcome.state is LeadState.DISQUALIFIED
    assert await evidence(session, lead.id) == []


# ----------------------------------------------------------------------------- scores and defaults


async def test_commercial_score_uses_review_signals(session: AsyncSession, settings: Settings) -> None:
    provenance = {"source": "google_places", "sources": ["google_places", "overture"],
                  "google_places": {"rating": 4.8, "userRatingCount": 120}}
    lead = await add_lead(session, provenance=provenance, source="google_places", email=None)
    async with make_client(settings, None, FakeResolver()) as client:
        outcome = await run(session, lead, settings, client)
    # 40 + phone 15 + reviews round(5*log10(121))=10 + rating 4.5 + two sources 7.5
    assert outcome.commercial_score == 77
    # Two sources agreeing on a missing website are still only missing records: 20 + 25 + 5 is capped
    # at 45 and no claim is made without an independent check.
    assert outcome.confidence_score == 45
    assert (outcome.state, outcome.reason) == (LeadState.DISQUALIFIED, ReasonCode.LOW_CONFIDENCE)
    decision = next(r for r in await evidence(session, lead.id) if r.kind == "decision").detail
    assert decision["confidence"]["capped_by"] == "no_independent_check"
    assert decision["notes"] == ["no independent check completed"]


async def test_own_client_from_a_resolver_never_reaches_loopback(session: AsyncSession, settings: Settings,
                                                                 web: LocalWeb) -> None:
    web.page("exampleplumbing1.test", FIRST_PARTY)
    resolver = FakeResolver({"exampleplumbing1.test": ("127.0.0.1",)})
    lead = await add_lead(session, listed_website="http://exampleplumbing1.test/")
    outcome = await verify_lead(session, lead, settings, resolver=resolver, search=False)
    await session.commit()
    # Without the test hook the loopback answer is refused. A private-only DNS answer is the resolver's doing (a
    # local filter), not evidence the site is down: the listed site stays unattributed, never "broken".
    assert outcome.website_status is WebsiteStatus.UNRESOLVED
    assert web.requests == []


async def test_shared_client_is_one_per_loop_and_settings(settings: Settings) -> None:
    http, search = shared(settings)
    again, _ = shared(settings)
    assert again is http  # one global HTTP/DNS gate for every verification in this loop
    assert search is None  # no provider key in the test environment: nothing paid runs
    assert http.concurrency == settings.http_concurrency
    other, _ = shared(dataclasses.replace(settings, http_concurrency=2))
    assert other is not http and other.concurrency == 2
    await aclose_shared()
    fresh, _ = shared(settings)
    assert fresh is not http
    await aclose_shared()


async def test_recent_peer_site_is_rechecked_before_broad_search(
        session: AsyncSession, settings: Settings, web: LocalWeb) -> None:
    web.page("known-business.test", FIRST_PARTY)
    old = await add_lead(session, source="osm", source_id="node/12345",
                         listed_website="http://known-business.test/")
    async with make_client(settings, web, FakeResolver()) as client:
        first = await run(session, old, settings, client)
    assert first.website_status == WebsiteStatus.VERIFIED_SITE
    current = await add_lead(session, source="osm", source_id="node/12345")
    async with make_client(settings, web, FakeResolver()) as client:
        result = await run(session, current, settings, client)
    assert result.website_status == WebsiteStatus.VERIFIED_SITE
    rows = await evidence(session, current.id)
    reused = next(row for row in rows if row.kind == "identity_reuse")
    assert reused.outcome == "reconfirmed" and reused.detail["peer_lead_id"] == old.id
    assert not any(row.kind == "search_query" for row in rows)
