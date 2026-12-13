"""Phase 5: contact enrichment (directory records, provenance, optional Hunter). Offline: Hunter is a
``httpx.MockTransport``; fictional businesses and reserved domains only."""
from __future__ import annotations

import httpx
import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from wse.app.enrich import HunterClient, enrich_lead, lead_domain, normalize_email, normalize_phone
from wse.app.models import BusinessLead, LeadTransition, WebsiteStatus
from wse.app.outreach import OutreachNotEligible, queue_outreach
from wse.app.settings import Settings
from wse.app.states import LeadState, ReasonCode

from .test_phase5_support import Recorder, dry_settings, refuse, seed_lead

#: These call paid providers directly, so they need the spend scope production code always opens.
pytestmark = pytest.mark.usefixtures("paid_scope")


@pytest.mark.parametrize(("raw", "expected"), [
    ("Owner@Example-Plumbing.invalid", "owner@example-plumbing.invalid"),
    ("mailto:info@acme-roofing.invalid?subject=hi", "info@acme-roofing.invalid"),
    (" <office@acme-roofing.invalid> ", "office@acme-roofing.invalid"),
    ("noreply@acme-roofing.invalid", None),
    ("no-reply-billing@acme-roofing.invalid", None),
    ("user@domain.com", None),
    ("logo@2x.png", None),
    ("abc123@sentry.wixpress.com", None),
    ("listing@yelp.com", None),
    ("not-an-email", None),
    ("two@@at.invalid", None),
    ("a..b@acme.invalid", None),
    ("x@-bad-.invalid", None),
])
def test_normalize_email(raw: str, expected: str | None) -> None:
    assert normalize_email(raw) == expected


@pytest.mark.parametrize(("raw", "expected"), [
    ("(614) 555-0101", "+16145550101"),
    ("+1 614.555.0102", "+16145550102"),
    ("16145550103", "+16145550103"),
    ("555-0101", None),
    ("(014) 555-0101", None),
    ("", None),
])
def test_normalize_phone(raw: str, expected: str | None) -> None:
    assert normalize_phone(raw) == expected


async def test_directory_record_and_provenance_contacts(session: AsyncSession, settings: Settings) -> None:
    lead = await seed_lead(
        session, state=LeadState.PREVIEW_BUILT, reason=ReasonCode.PREVIEW_OK, email="NOREPLY@example-plumbing.invalid",
        phone="", provenance={
            "source": "fixture",
            "overture": {"phones": ["+1 (614) 555-0111", "not a phone"], "emails": ["Info@Example-Plumbing.invalid"]},
            "osm": {"contact:email": "logo@2x.png", "contact:fax": "614-555-0199", "name": "Example"},
        })
    result = await enrich_lead(session, lead, settings, hunter=HunterClient("unused", http=Recorder(refuse).client()))
    await session.commit()

    assert result.reason == ReasonCode.CONTACT_FOUND and result.moved
    assert result.email == "info@example-plumbing.invalid"
    assert result.phone == "+16145550111"
    assert not result.hunter_used  # an email was already known
    assert result.dropped >= 3  # noreply, image name, the junk phone; the fax field is ignored
    assert [p.source for p in result.emails] == ["provenance:overture.emails"]

    fresh = await session.get(BusinessLead, lead.id, populate_existing=True)
    assert fresh is not None
    assert fresh.state == LeadState.ENRICHED and fresh.reason_code == ReasonCode.CONTACT_FOUND
    assert fresh.email == "info@example-plumbing.invalid" and fresh.phone == "+16145550111"
    assert fresh.provenance["enrichment"]["email"] == "info@example-plumbing.invalid"
    assert fresh.provenance["source"] == "fixture"  # existing provenance kept
    row = await session.scalar(select(LeadTransition).where(LeadTransition.lead_id == lead.id,
                                                            LeadTransition.to_state == LeadState.ENRICHED))
    assert row is not None and "example" not in str(row.detail)  # counts only, no contact data


async def test_existing_display_phone_is_kept(session: AsyncSession, settings: Settings) -> None:
    lead = await seed_lead(session, state=LeadState.PREVIEW_BUILT, reason=ReasonCode.PREVIEW_OK)
    result = await enrich_lead(session, lead, settings)
    assert result.reason == ReasonCode.CONTACT_FOUND
    assert lead.phone == "(614) 555-0101"  # same number: the listing's format stays
    assert result.phone == "+16145550101"


async def test_no_contact_lead_is_enriched_but_never_queued(session: AsyncSession, settings: Settings) -> None:
    lead = await seed_lead(session, state=LeadState.PREVIEW_BUILT, reason=ReasonCode.PREVIEW_OK, email=None,
                           phone=None, provenance={"emails": ["user@domain.com", "noreply@example-plumbing.invalid"]})
    result = await enrich_lead(session, lead, settings)
    assert result.reason == ReasonCode.NO_CONTACT and not result.contact_found
    assert lead.state == LeadState.ENRICHED and lead.reason_code == ReasonCode.NO_CONTACT
    with pytest.raises(OutreachNotEligible) as err:
        await queue_outreach(session, lead, dry_settings(settings))
    assert err.value.reason in ("no_contact", "no_channel")
    lead.phone = "(614) 555-0123"  # even with a phone added later, NO_CONTACT is never queued
    lead.email = "owner@example-plumbing.invalid"
    await session.flush()
    with pytest.raises(OutreachNotEligible) as err2:
        await queue_outreach(session, lead, dry_settings(settings))
    assert err2.value.reason == "no_contact"


async def test_hunter_used_only_with_domain_and_no_email(session: AsyncSession, settings: Settings) -> None:
    def respond(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"data": {
            "domain": "acme-roofing.invalid", "disposable": False, "webmail": False, "accept_all": False,
            "pattern": "{first}", "organization": "Acme Roofing", "linked_domains": [], "emails": [
            {"value": "owner@acme-roofing.invalid", "type": "personal", "confidence": 93,
             "verification": {"status": "valid"}, "phone_number": "614-555-0142"},
            {"value": "guess@acme-roofing.invalid", "type": "personal", "confidence": 20,
             "verification": {"status": "unknown"}},
            {"value": "noreply@acme-roofing.invalid", "type": "generic", "confidence": 99},
        ]}, "meta": {"results": 3}})

    recorder = Recorder(respond)
    lead = await seed_lead(session, state=LeadState.PREVIEW_BUILT, reason=ReasonCode.PREVIEW_OK, email=None,
                           phone=None, name="Acme Roofing", listed_website="http://www.acme-roofing.invalid/home",
                           website_status=WebsiteStatus.PARKED)
    with_key = dry_settings(settings, hunter_api_key="fixture-hunter-key")
    await session.commit()  # the paid call reserves on its own connection: no open write
    result = await enrich_lead(session, lead, with_key,
                               hunter=HunterClient("fixture-hunter-key", http=recorder.client()))

    assert result.hunter_used and result.reason == ReasonCode.CONTACT_FOUND
    assert result.email == "owner@acme-roofing.invalid"
    assert [p.value for p in result.emails] == ["owner@acme-roofing.invalid"]  # low confidence and junk dropped
    assert result.phone == "+16145550142"
    (request,) = recorder.requests
    assert request.url.host == "api.hunter.io" and request.url.path == "/v2/domain-search"
    assert request.url.params["domain"] == "acme-roofing.invalid"
    assert request.headers["X-API-KEY"] == "fixture-hunter-key"
    assert "fixture-hunter-key" not in str(request.url)  # the key never goes into the URL


async def test_hunter_skipped_without_key_or_domain(session: AsyncSession, settings: Settings) -> None:
    # No HUNTER_API_KEY: Hunter stays off, even when a client is injected.
    lead = await seed_lead(session, state=LeadState.PREVIEW_BUILT, reason=ReasonCode.PREVIEW_OK, email=None,
                           phone=None, listed_website="https://acme-roofing.invalid")
    result = await enrich_lead(session, lead, settings, hunter=HunterClient("k", http=Recorder(refuse).client()))
    assert not result.hunter_used and result.reason == ReasonCode.NO_CONTACT

    # A key but only a directory/social URL: no domain of the business's own, so Hunter is not asked.
    lead2 = await seed_lead(session, i=2, state=LeadState.PREVIEW_BUILT, reason=ReasonCode.PREVIEW_OK, email=None,
                            phone=None, listed_website="https://www.facebook.com/fixture-business")
    assert lead_domain(lead2) is None
    result2 = await enrich_lead(session, lead2, dry_settings(settings, hunter_api_key="k"),
                                hunter=HunterClient("k", http=Recorder(refuse).client()))
    assert not result2.hunter_used and result2.reason == ReasonCode.NO_CONTACT


async def test_hunter_error_does_not_fail_enrichment(session: AsyncSession, settings: Settings) -> None:
    recorder = Recorder(lambda request: httpx.Response(429, json={"errors": [{"id": "too_many_requests"}]}))
    lead = await seed_lead(session, state=LeadState.PREVIEW_BUILT, reason=ReasonCode.PREVIEW_OK, email=None,
                           listed_website="https://acme-roofing.invalid", website_status=WebsiteStatus.BROKEN_SITE)
    await session.commit()  # the paid call reserves on its own connection: no open write
    result = await enrich_lead(session, lead, dry_settings(settings, hunter_api_key="k"),
                               hunter=HunterClient("k", http=recorder.client()))
    assert result.hunter_used and result.errors == ("hunter HTTP 429",)
    assert result.reason == ReasonCode.CONTACT_FOUND and result.phone == "+16145550101"
    assert lead.provenance["enrichment"]["hunter"]["errors"] == ["hunter HTTP 429"]


async def test_enrich_is_idempotent_and_state_checked(session: AsyncSession, settings: Settings) -> None:
    lead = await seed_lead(session, state=LeadState.PREVIEW_BUILT, reason=ReasonCode.PREVIEW_OK)
    first = await enrich_lead(session, lead, settings)
    again = await enrich_lead(session, lead, settings, hunter=HunterClient("k", http=Recorder(refuse).client()))
    assert first.moved and not again.moved
    assert again.email == first.email and again.reason == first.reason
    other = await seed_lead(session, i=3, state=LeadState.VERIFYING, reason=None)
    with pytest.raises(ValueError, match="PREVIEW_BUILT"):
        await enrich_lead(session, other, settings)
