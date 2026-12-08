"""Outdated websites: a business whose own site is poor is pitched a redesign instead of being dropped.

Covers the audit (only issues the fetch established), the emails taken from the site, the decision rule (only a
site certainly the business's, only when campaigns allow it), the site check end to end on the offline web, the
contact step reading the site's emails, and the redesign pitch (honest, link-free about their site, compliant).
"""
from __future__ import annotations

from collections.abc import AsyncIterator
from datetime import date
from typing import Any

import pytest
from sqlalchemy.ext.asyncio import AsyncSession

from tests.app.factories import make_campaign, make_lead
from tests.app.test_phase3_support import FakeResolver, LocalWeb, business_page, make_client
from wse.app.enrich import enrich_lead
from wse.app.models import BusinessLead, Channel, WebsiteStatus
from wse.app.outreach import guards
from wse.app.outreach.templates import (
    VARIANT_NEUTRAL,
    VARIANT_NO_SITE,
    VARIANT_OUTDATED,
    pitch_context,
    render_email,
)
from wse.app.settings import Settings
from wse.app.states import LeadState, ReasonCode
from wse.app.verify import verify_lead
from wse.app.verify.candidates import CandidateScan
from wse.app.verify.net import FetchResult
from wse.app.verify.quality import assess, site_emails
from wse.app.verify.scoring import Target, decide
from wse.app.verify.sites import BusinessFacts, ListedCheck, ListedKind, SiteProbe, Verdict
from wse.verify.page import parse

NAME = "Example Plumbing 1"
PHONE = "(614) 555-0101"
SITE = "exampleplumbing1.test"
TODAY = date(2026, 12, 8)
HTML = {"content-type": "text/html; charset=utf-8"}

OLD_EXTRA = ('<p>Email <a href="mailto:Info@ExamplePlumbing1.test">us</a> or owner.example@gmail.com</p>'
             '<p>Site by hello@webdesignco.test</p><p>&copy; 2012 Example Plumbing 1</p>')
OLD_PAGE = business_page(NAME, phone=PHONE, city="Exampleville", extra=OLD_EXTRA)
MODERN_PAGE = (
    '<!doctype html><html lang="en"><head><title>Example Plumbing 1 | Plumbers in Exampleville</title>'
    '<meta name="viewport" content="width=device-width, initial-scale=1">'
    '<meta name="description" content="Licensed plumbers in Exampleville.">'
    '<script type="application/ld+json">{"@type": "Plumber", "name": "Example Plumbing 1"}</script></head>'
    f'<body><h1>{NAME}</h1><p>Plumbing repair in Exampleville. Call <a href="tel:{PHONE}">{PHONE}</a>.</p>'
    + "<p>" + "We fix leaks, install water heaters and clear drains for homes and businesses. " * 8 + "</p>"
    + '<form action="/quote"><input name="phone"></form><p>&copy; 2026 Example Plumbing 1</p></body></html>')

pytestmark = pytest.mark.poor_sites


def _live(url: str, body: str, final_url: str | None = None) -> FetchResult:
    return FetchResult(url=url, final_url=final_url or url, status=200, headers=dict(HTML), body=body.encode())


# ------------------------------------------------------------------------------------------------ audit
def test_a_bare_page_with_no_https_is_poor_and_says_why() -> None:
    page_result = _live(f"http://{SITE}/", OLD_PAGE)
    refused = FetchResult(url=f"https://{SITE}/", error="connection_refused")
    quality = assess(parse(OLD_PAGE), page_result, [refused, page_result], today=TODAY)
    assert quality.poor and quality.https is False
    assert {"no_viewport", "unreachable_https", "very_stale_copyright"} <= set(quality.codes)
    assert "mixed_content" not in quality.codes and "slow_response" not in quality.codes
    assert quality.copyright_year == 2012 and 0 <= quality.score < 60


def test_https_is_only_criticised_when_a_fetch_proved_it() -> None:
    page_result = _live(f"http://{SITE}/", MODERN_PAGE)
    timed_out = FetchResult(url=f"https://{SITE}/", error="timeout")
    unknown = assess(parse(MODERN_PAGE), page_result, [timed_out, page_result], today=TODAY)
    assert unknown.https is None and unknown.codes == [] and not unknown.poor
    bad_cert = FetchResult(url=f"https://{SITE}/", error="tls_invalid_certificate")
    flagged = assess(parse(MODERN_PAGE), page_result, [bad_cert, page_result], today=TODAY)
    assert flagged.codes == ["invalid_certificate"] and flagged.poor


def test_a_viewport_with_only_an_initial_scale_is_mobile_friendly() -> None:
    # Found on real sites in a practice run: no "width=", but initial-scale=1 makes browsers use the device width.
    page_html = MODERN_PAGE.replace(
        "width=device-width, initial-scale=1", "initial-scale=1, minimum-scale=1, maximum-scale=5, viewport-fit=cover")
    quality = assess(parse(page_html), _live(f"https://{SITE}/", page_html), [], today=TODAY)
    assert "no_viewport" not in quality.codes and not quality.poor
    bare = MODERN_PAGE.replace("width=device-width, initial-scale=1", "user-scalable=yes")
    assert "no_viewport" in assess(parse(bare), _live(f"https://{SITE}/", bare), [], today=TODAY).codes


def test_a_modern_https_site_is_not_poor_and_a_free_builder_address_is() -> None:
    good = assess(parse(MODERN_PAGE), _live(f"https://{SITE}/", MODERN_PAGE), [], today=TODAY)
    assert good.https is True and good.codes == [] and good.score == 100 and not good.poor
    builder = _live("https://exampleplumbing1.wixsite.com/home", MODERN_PAGE)
    on_wix = assess(parse(MODERN_PAGE), builder, [], today=TODAY)
    assert on_wix.codes == ["free_address"] and on_wix.poor


def test_site_emails_keep_the_business_own_addresses_only() -> None:
    page = parse(OLD_PAGE)
    contact = parse('<p>Questions: billing@exampleplumbing1.test, noreply@exampleplumbing1.test, '
                    'logo@2x.png, jobs@exampleplumbing.com</p>')
    found = site_emails([page, contact], f"www.{SITE}", NAME)
    # Own domain first (lower-cased, de-duplicated), then a name-bearing domain, then free mail. The web designer's
    # address, a no-reply mailbox and an image file name are dropped.
    assert found == ["info@exampleplumbing1.test", "billing@exampleplumbing1.test", "jobs@exampleplumbing.com",
                     "owner.example@gmail.com"]


# ------------------------------------------------------------------------------------------------ decision
def _probe(*, identity: str = "verified_first_party", via: str = "listed", poor: bool = True) -> SiteProbe:
    return SiteProbe(target=SITE, verdict=Verdict.FIRST_PARTY, via=via, identity=identity,
                     final_url=f"http://{SITE}/", quality={"score": 40, "poor": poor, "issues": [
                         {"code": "no_viewport", "severity": "critical", "description": "x", "evidence": "y"}]},
                     emails=["info@exampleplumbing1.test"])


def _decide(probe: SiteProbe, *, poor_sites: bool = True) -> Any:
    facts = BusinessFacts(name=NAME, city="Exampleville", region="OH")
    if probe.via == "listed":
        listed, scan = ListedCheck(kind=ListedKind.SITE, url=f"http://{SITE}/", probe=probe), CandidateScan()
    else:
        listed, scan = ListedCheck(kind=ListedKind.EMPTY), CandidateScan(probes=[probe])
    return decide(listed, scan, None, facts=facts, has_profiles=False, poor_sites=poor_sites)


def test_a_poor_site_certainly_theirs_becomes_a_redesign_lead() -> None:
    decision = _decide(_probe())
    assert (decision.status, decision.reason, decision.target) == (
        WebsiteStatus.POOR_SITE, ReasonCode.WEBSITE_OUTDATED, Target.ACTIVE)
    assert decision.confidence.value == 95 and decision.website_url == f"http://{SITE}/"
    assert decision.site is not None and decision.site["emails"] == ["info@exampleplumbing1.test"]
    assert decision.detail()["site_issues"] == ["no_viewport"]
    # A probable match found by a candidate guess is not sure enough to criticise: still a site, still dropped.
    probable = _decide(_probe(identity="probable_first_party", via="candidate"))
    assert (probable.status, probable.target) == (WebsiteStatus.VERIFIED_SITE, Target.DISQUALIFY)
    # ...but the directory-listed site is the business's own, phone or not.
    listed = _decide(_probe(identity="probable_first_party", via="listed"))
    assert listed.status is WebsiteStatus.POOR_SITE


def test_a_good_site_or_an_opted_out_campaign_still_disqualifies() -> None:
    for decision in (_decide(_probe(poor=False)), _decide(_probe(), poor_sites=False)):
        assert (decision.status, decision.reason, decision.target) == (
            WebsiteStatus.VERIFIED_SITE, ReasonCode.HAS_WEBSITE, Target.DISQUALIFY)
        assert decision.site is None


# ------------------------------------------------------------------------------------------------ end to end
@pytest.fixture
async def web() -> AsyncIterator[LocalWeb]:
    server = LocalWeb()
    await server.start()
    yield server
    await server.stop()


async def _lead(session: AsyncSession, *, limits: dict[str, Any] | None = None, **over: Any) -> BusinessLead:
    campaign = make_campaign(**({"limits": limits} if limits is not None else {}))
    lead = make_lead(campaign, 1, email=None, listed_website=f"http://{SITE}/", **over)
    session.add_all([campaign, lead])
    await session.commit()
    return lead


async def test_an_outdated_listed_site_is_qualified_with_its_audit_and_emails(
        session: AsyncSession, settings: Settings, web: LocalWeb) -> None:
    web.page(SITE, OLD_PAGE)
    lead = await _lead(session)
    async with make_client(settings, web, FakeResolver()) as client:
        outcome = await verify_lead(session, lead, settings, client=client, search=False, domain_index=None)
        await session.commit()
    assert (outcome.state, outcome.website_status, outcome.reason) == (
        LeadState.ACTIVE_NO_SITE, WebsiteStatus.POOR_SITE, ReasonCode.WEBSITE_OUTDATED)
    await session.refresh(lead)
    audit = lead.provenance["website_audit"]
    assert audit["poor"] is True and audit["via"] == "listed" and audit["checked_at"]
    assert {"no_viewport", "unreachable_https", "very_stale_copyright"} <= {i["code"] for i in audit["issues"]}
    assert audit["emails"] == ["info@exampleplumbing1.test", "owner.example@gmail.com"]


async def test_a_poor_site_without_an_email_has_its_contact_page_read(
        session: AsyncSession, settings: Settings, web: LocalWeb) -> None:
    web.page(SITE, business_page(NAME, phone=PHONE, city="Exampleville", links=[("/contact-us", "Contact us")]))
    web.page(SITE, "<html><body><p>Write to office@exampleplumbing1.test</p></body></html>", path="/contact-us")
    lead = await _lead(session)
    async with make_client(settings, web, FakeResolver()) as client:
        outcome = await verify_lead(session, lead, settings, client=client, search=False, domain_index=None)
        await session.commit()
    assert outcome.website_status is WebsiteStatus.POOR_SITE
    await session.refresh(lead)
    assert lead.provenance["website_audit"]["emails"] == ["office@exampleplumbing1.test"]


async def test_a_campaign_can_opt_out_of_outdated_sites(session: AsyncSession, settings: Settings,
                                                        web: LocalWeb) -> None:
    web.page(SITE, OLD_PAGE)
    lead = await _lead(session, limits={"poor_sites": False})
    async with make_client(settings, web, FakeResolver()) as client:
        outcome = await verify_lead(session, lead, settings, client=client, search=False, domain_index=None)
        await session.commit()
    assert (outcome.state, outcome.reason) == (LeadState.DISQUALIFIED, ReasonCode.HAS_WEBSITE)
    await session.refresh(lead)
    assert "website_audit" not in lead.provenance


async def test_a_modern_site_is_still_disqualified(session: AsyncSession, settings: Settings) -> None:
    web = LocalWeb(https="eof")  # https fails only transiently: nothing is said about it
    await web.start()
    try:
        web.page(SITE, MODERN_PAGE)
        lead = await _lead(session)
        async with make_client(settings, web, FakeResolver()) as client:
            outcome = await verify_lead(session, lead, settings, client=client, search=False, domain_index=None)
            await session.commit()
    finally:
        await web.stop()
    assert (outcome.state, outcome.website_status, outcome.reason) == (
        LeadState.DISQUALIFIED, WebsiteStatus.VERIFIED_SITE, ReasonCode.HAS_WEBSITE)


async def test_the_contact_step_uses_the_site_email(session: AsyncSession, settings: Settings) -> None:
    campaign = make_campaign()
    lead = make_lead(campaign, 1, email=None, state=LeadState.PREVIEW_BUILT, website_status=WebsiteStatus.POOR_SITE,
                     provenance={"source": "fixture", "website_audit": {
                         "url": "http://exampleplumbing1.com/", "emails": ["office@exampleplumbing1.com"]}})
    session.add_all([campaign, lead])
    await session.commit()
    result = await enrich_lead(session, lead, settings)
    await session.commit()
    assert result.reason is ReasonCode.CONTACT_FOUND and result.email == "office@exampleplumbing1.com"


# ------------------------------------------------------------------------------------------------ pitch
AUDIT = {"url": "http://www.exampleplumbing1.com/services", "score": 22, "copyright_year": 2012, "issues": [
    {"code": "unreachable_https", "severity": "critical"}, {"code": "no_viewport", "severity": "critical"},
    {"code": "very_stale_copyright", "severity": "major"}, {"code": "stale_copyright", "severity": "major"},
    {"code": "missing_h1", "severity": "minor"}]}


def _pitch_lead(status: WebsiteStatus, audit: dict[str, Any] | None) -> BusinessLead:
    provenance: dict[str, Any] = {"source": "fixture"}
    if audit is not None:
        provenance["website_audit"] = audit
    return make_lead(make_campaign(), 1, website_status=status, provenance=provenance)


def test_the_redesign_pitch_names_the_site_and_cites_real_problems(settings: Settings) -> None:
    lead = _pitch_lead(WebsiteStatus.POOR_SITE, AUDIT)
    ctx = pitch_context(lead, None, settings, no_site_verified=False)
    rendered = render_email(ctx, settings, touch=1, unsubscribe_url="https://example.com/u/1")
    assert rendered.variant == VARIANT_OUTDATED
    assert rendered.subject == "A free redesign preview for Example Plumbing 1"
    body = rendered.body
    assert "the website for Example Plumbing 1 (exampleplumbing1.com)" in body
    assert "http://www.exampleplumbing1.com" not in body  # named, never linked (live emails carry https links only)
    lines = [line for line in body.splitlines() if line.startswith("- ")]
    assert lines == ["- It isn't set up for phones, so it is hard to read and use on a mobile",
                     "- It doesn't load over a secure (https) connection, so browsers mark it \"Not secure\"",
                     "- Its copyright notice is from 2012, which makes it look out of date"]
    assert "couldn't find" not in body
    assert "noticed a few things that can cost you customers" in body
    single = {**AUDIT, "issues": [{"code": "no_viewport", "severity": "critical"}]}
    one = render_email(pitch_context(_pitch_lead(WebsiteStatus.POOR_SITE, single), None, settings,
                                     no_site_verified=False), settings, touch=1, unsubscribe_url="https://example.com/u/1")
    assert "noticed something that can cost you customers:\n- It isn't set up for phones" in one.body
    assert guards.message_problems(rendered.subject, body, Channel.EMAIL, names=[lead.name]) == []
    follow_up = render_email(ctx, settings, touch=2, unsubscribe_url="https://example.com/u/1")
    assert follow_up.variant != VARIANT_OUTDATED


def test_other_leads_keep_their_wording(settings: Settings) -> None:
    unsub = "https://example.com/u/1"
    no_site = _pitch_lead(WebsiteStatus.NO_SITE, None)
    assert render_email(pitch_context(no_site, None, settings, no_site_verified=True), settings, touch=1,
                        unsubscribe_url=unsub).variant == VARIANT_NO_SITE
    # An audit without a citable problem, or one left on a lead that is no longer POOR_SITE, says nothing about it.
    bland = _pitch_lead(WebsiteStatus.POOR_SITE, {**AUDIT, "issues": [{"code": "missing_h1", "severity": "minor"}]})
    stale = _pitch_lead(WebsiteStatus.NO_SITE, AUDIT)
    for lead in (bland, stale):
        assert render_email(pitch_context(lead, None, settings, no_site_verified=False), settings, touch=1,
                            unsubscribe_url=unsub).variant == VARIANT_NEUTRAL
