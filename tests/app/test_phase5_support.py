"""Shared fixtures for the phase 5 tests (enrichment and outreach). Synthetic data only: fictional
businesses, 555-01xx numbers, reserved .invalid/.example domains and fake secrets. No network: every
provider call goes through ``httpx.MockTransport``."""
from __future__ import annotations

import dataclasses
import hashlib
import hmac
import json
from collections.abc import Callable, Sequence
from datetime import UTC, datetime
from typing import Any

import httpx
from sqlalchemy.ext.asyncio import AsyncSession

from wse.app.models import BusinessLead, Campaign, PreviewSite, VerificationEvidence, WebsiteStatus
from wse.app.outreach.channels import ResendChannel
from wse.app.settings import Settings
from wse.app.states import LeadState, ReasonCode

from .factories import make_campaign, make_lead

REPLY_SECRET = "fixture-reply-secret"
STRIPE_SECRET = "whsec_fixture_stripe_secret"
#: Tuesday 10:00 in New York: inside the weekday send window. Kept far in the future on purpose: code paths that
#: default to the real clock (queue scheduled_at, backup names) must stamp rows *before* this instant, or a test
#: that sends "now=LIVE_NOW" finds nothing due once the wall clock passes it.
LIVE_NOW = datetime(2037, 12, 1, 15, 0, tzinfo=UTC)
#: Saturday: outside the send window.
WEEKEND = datetime(2037, 12, 5, 15, 0, tzinfo=UTC)
OPERATOR_ADDRESS = "100 Example Ave, Exampleville, OH 43215"


def live_settings(settings: Settings, **over: Any) -> Settings:
    values: dict[str, Any] = {
        "dry_run": False, "require_approval": False, "operator_business_name": "Fixture Web Studio",
        "operator_postal_address": OPERATOR_ADDRESS, "operator_reply_email": "hello@studio.example.com",
        "operator_sender_name": "Alex Fixture", "reply_webhook_secret": REPLY_SECRET,
        "public_base_url": "https://app.example.com", "preview_base_url": "https://app.example.com/preview/",
        "resend_api_key": "re_fixture_key",
        # Pitches need a mailbox: Resend's policy forbids cold outreach (wse.app.outreach.channels).
        "smtp_host": "smtp.example.com",
        # ... and its IMAP side, so bounces and replies are read (wse.app.outreach.mailbox).
        "imap_host": "imap.example.com",
    }
    values.update(over)
    return dataclasses.replace(settings, **values)


def dry_settings(settings: Settings, **over: Any) -> Settings:
    values: dict[str, Any] = {"dry_run": True, "require_approval": False, "reply_webhook_secret": REPLY_SECRET,
                              "operator_business_name": "Fixture Web Studio",
                              "operator_postal_address": OPERATOR_ADDRESS,
                              "operator_reply_email": "hello@studio.example.com"}
    values.update(over)
    return dataclasses.replace(settings, **values)


async def seed_lead(session: AsyncSession, *, campaign: Campaign | None = None, i: int = 1,
                    state: LeadState = LeadState.ENRICHED, reason: ReasonCode | None = ReasonCode.CONTACT_FOUND,
                    preview: bool = True, evidence: Sequence[dict[str, Any]] = (),
                    website_status: WebsiteStatus = WebsiteStatus.NO_SITE, **over: Any) -> BusinessLead:
    if campaign is None:
        campaign = make_campaign()
        session.add(campaign)
    # A distinct business domain per lead, so sequence dedupe only fires where a test wants it.
    over.setdefault("email", f"owner{i}@plumbing-{i}-{campaign.id[:8]}.invalid")
    lead = make_lead(campaign, i, state=state, reason_code=reason, website_status=website_status, **over)
    session.add(lead)
    await session.flush()
    if preview:
        session.add(PreviewSite(lead_id=lead.id, slug=lead.slug, version=1, template="home_service", files={},
                                qa_passed=True, screenshot_desktop=f"shots/{lead.slug}.png"))
    for row in evidence:
        session.add(VerificationEvidence(lead_id=lead.id, **row))
    await session.flush()
    return lead


INDEPENDENT_SEARCH = {"kind": "search_query", "source": "serper", "outcome": "ok", "detail": {"hits": []}}


class Recorder:
    """MockTransport handler that records requests and answers from a callable."""

    def __init__(self, respond: Callable[[httpx.Request], httpx.Response] | None = None) -> None:
        self.requests: list[httpx.Request] = []
        self._respond = respond or (lambda request: httpx.Response(200, json={"id": "fixture-id"}))

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        return self._respond(request)

    def client(self) -> httpx.AsyncClient:
        return httpx.AsyncClient(transport=httpx.MockTransport(self))


class HttpEmailStandIn(ResendChannel):
    """Resend's HTTP API shape, marked as allowed to carry pitches, so send-loop tests (gates, caps, provider errors)
    can drive an HTTP email provider. The real :class:`ResendChannel` never carries a pitch: Resend's policy forbids
    cold outreach (see ``test_resend_never_carries_a_pitch``)."""

    cold_outreach = True


def refuse(request: httpx.Request) -> httpx.Response:
    raise AssertionError(f"unexpected network call to {request.url.host}")


def stripe_signature(body: bytes, secret: str, ts: int) -> str:
    digest = hmac.new(secret.encode(), f"{ts}.".encode() + body, hashlib.sha256).hexdigest()
    return f"t={ts},v1={digest}"


def json_body(request: httpx.Request) -> Any:
    return json.loads(request.content)
