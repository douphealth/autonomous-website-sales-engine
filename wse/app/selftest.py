"""Self-test: the owner walks one pretend business, which is themself, through every stage of a sale.

The test business is created from the owner's own details and goes through the real code from the website check on:
the preview builder and its QA, enrichment, the pitch renderer, the send step (practice), the reply handler with
its intent classifier, the payment handler, the welcome email and *Mark delivered*. Only the outside world is
simulated, and through the same entry points a real event uses:

* the website check is skipped (the business is the owner's own; reason ``SELF_TEST``, with an evidence row);
* "their" reply is an :class:`~wse.app.outreach.inbound.InboundReply` handed to
  :func:`~wse.app.outreach.inbound.process_reply`, as the reply webhook does after checking its signature;
* "their" payment is a Stripe test-mode ``checkout.session.completed`` event handed to
  :func:`~wse.app.outreach.payments.apply_payment_event`, as the Stripe webhook does after checking its signature.

Safety rules, enforced where the work happens and not only here:

* Nothing is ever sent. The campaign is a dry run with approval required (:func:`self_test_settings`, applied by
  :func:`wse.app.pipeline.campaign_settings`), a live send run skips the test business's messages
  (``orchestrator.send_due``), follow-ups are never drafted for it, and a live pitch of its campaign is refused.
* Real numbers stay real: the overview's funnel, charts and breakdowns leave the test business out
  (:func:`real_leads`), and its payment is a Stripe *test-mode* payment, which revenue already keeps apart.
* There is at most one self-test; starting a new one deletes the previous one, and :func:`delete` removes all of it.
* Replies are fixed texts (interested, or a question), so a self-test can never suppress the owner's address.

The owner still sees the test where real work shows up (Campaigns, the lead page, the Inbox's approvals and reply,
the reply and payment alerts), tagged as a self-test, because exercising those screens is the point.
"""
from __future__ import annotations

import asyncio
import dataclasses
import re
import shutil
import uuid
from collections.abc import Mapping
from datetime import datetime
from typing import Any

from sqlalchemy import delete as sa_delete
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from .models import (
    AppEvent,
    BusinessLead,
    Campaign,
    CampaignStatus,
    Channel,
    ConversionEvent,
    ConversionKind,
    LeadTransition,
    OutreachMessage,
    OutreachStatus,
    PreviewSite,
    VerificationEvidence,
    WebsiteStatus,
)
from .settings import Settings
from .states import LeadState, ReasonCode, transition, utcnow

#: Campaign ``limits`` key that marks the self-test campaign (beside ``_autopilot`` and ``_run``).
MARKER = "_self_test"
#: ``BusinessLead.source`` of the test business: the column every exclusion filters on.
SOURCE = "self_test"
#: A preview slug that is safe as a folder name (the pipeline's own rule).
_SAFE_SLUG = re.compile(r"[a-z0-9][a-z0-9-]{0,150}")

#: The fixed replies the owner can simulate (never an opt-out: that would suppress the owner's own address).
REPLIES: Mapping[str, str] = {
    "interested": "Hi, this looks great! Yes, I'm interested. How do I get this website for my business?",
    "question": "Thanks for this. Quick question before I decide: what does it cost, and can I change the photos?",
}

#: Stages in order: (key, label). ``replied`` may be skipped by a direct payment, as with a real customer.
STAGES: tuple[tuple[str, str], ...] = (
    ("found", "Test business added"),
    ("checked", "Website check (skipped: it's you)"),
    ("preview", "Demo website built"),
    ("contact", "Contact details found"),
    ("written", "Pitch email written"),
    ("pitched", "Pitch sent (practice)"),
    ("replied", "They replied"),
    ("paid", "They paid (test payment)"),
    ("welcome", "Welcome email sent (practice)"),
    ("delivered", "Website delivered"),
)
_STAGE_STATE = {"found": LeadState.DISCOVERED, "checked": LeadState.ACTIVE_NO_SITE,
                "preview": LeadState.PREVIEW_BUILT, "contact": LeadState.ENRICHED,
                "written": LeadState.OUTREACH_QUEUED, "pitched": LeadState.PITCHED,
                "replied": LeadState.REPLIED, "paid": LeadState.CLOSED}


class SelfTestError(ValueError):
    """The requested step does not fit where the self-test is (HTTP 409), or there is no self-test (404)."""

    def __init__(self, message: str, *, missing: bool = False) -> None:
        super().__init__(message)
        self.missing = missing


# ------------------------------------------------------------------------------------------------ markers
def is_self_test(campaign: Campaign | None) -> bool:
    return campaign is not None and isinstance((campaign.limits or {}).get(MARKER), Mapping)


def is_self_test_limits(limits: Mapping[str, Any] | None) -> bool:
    return isinstance((limits or {}).get(MARKER), Mapping)


def self_test_settings(settings: Settings) -> Settings:
    """What every self-test step runs with: practice mode and approval required, whatever the owner's settings."""
    if settings.dry_run and settings.require_approval:
        return settings
    return dataclasses.replace(settings, dry_run=True, require_approval=True)


def test_lead_ids() -> Any:
    """``SELECT id FROM business_leads WHERE source = 'self_test'``, for ``NOT IN`` filters."""
    return select(BusinessLead.id).where(BusinessLead.source == SOURCE)


def real_leads() -> Any:
    """Filter for queries over ``business_leads``: every lead but the test business."""
    return BusinessLead.source != SOURCE


# ------------------------------------------------------------------------------------------------ start
@dataclasses.dataclass(frozen=True)
class SelfTestInput:
    business_name: str
    profession: str
    city: str
    region: str
    email: str
    phone: str | None = None


def _clean(value: str | None, limit: int) -> str:
    return " ".join((value or "").split())[:limit]


async def current(session: AsyncSession) -> tuple[Campaign, BusinessLead] | None:
    """The self-test's campaign and test business, or None."""
    lead = await session.scalar(select(BusinessLead).where(BusinessLead.source == SOURCE)
                                .order_by(BusinessLead.created_at.desc()).limit(1))
    campaign = await session.get(Campaign, lead.campaign_id) if lead is not None else None
    return (campaign, lead) if campaign is not None and lead is not None and is_self_test(campaign) else None


async def start(session: AsyncSession, data: SelfTestInput) -> Campaign:
    """Replace any previous self-test with a new one: the campaign (CREATED, practice) and the test business,
    already past its website check. Raises ``ValueError`` for unusable input. Does not commit; the caller enqueues
    the campaign's run, which builds the preview, finds the contact details and writes the pitch."""
    from . import professions
    from .discovery.run import make_slug
    from .enrich import normalize_email, normalize_phone

    name = _clean(data.business_name, 120)
    city = _clean(data.city, 120)
    region = _clean(data.region, 60)
    if len(name) < 2:
        raise ValueError("business_name: enter a name for the test business")
    if not city or not region:
        raise ValueError("city: enter the city and state the test business is in")
    profession = professions.resolve(data.profession)
    if profession is None:
        raise ValueError("profession: unknown kind of business")
    email = normalize_email(data.email or "")
    if email is None:
        raise ValueError("email: enter an email address you can read (it is only shown, never sent to)")
    phone = normalize_phone(data.phone) if data.phone and data.phone.strip() else None
    if data.phone and data.phone.strip() and phone is None:
        raise ValueError("phone: enter a full phone number, or leave it empty")

    await delete(session)
    seed = uuid.uuid4().hex
    now = utcnow()
    campaign = Campaign(
        name=f"Self-test: {name}"[:200], region_query=f"{city}, {region}"[:500], region_label=f"{city}, {region}",
        profession=profession.key, dry_run=True, status=CampaignStatus.CREATED,
        # Discovery is marked done: the test business is the campaign's only lead (pipeline._discover skips it too).
        limits={MARKER: {"created_at": now.isoformat()}, "max_leads": 1,
                "_run": {"discovery": {"ok": True, "self_test": True, "inserted": 1, "at": now.isoformat()}}})
    session.add(campaign)
    await session.flush()
    lead = BusinessLead(
        campaign_id=campaign.id, source=SOURCE, source_id=seed, dedupe_key=f"{SOURCE}:{seed}", name=name,
        slug=make_slug(name, city, seed), category=profession.label, profession=profession.key, city=city,
        region=region, country="US", phone=phone, email=email, socials=[], operating_status="OPERATIONAL",
        provenance={SOURCE: True}, state=LeadState.DISCOVERED, website_status=WebsiteStatus.UNKNOWN,
        confidence_score=100, commercial_score=100)
    session.add(lead)
    await session.flush()
    session.add(LeadTransition(lead_id=lead.id, from_state=None, to_state=LeadState.DISCOVERED,
                               reason_code=ReasonCode.SELF_TEST, detail={"self_test": True}, at=lead.state_changed_at))
    session.add(VerificationEvidence(lead_id=lead.id, kind="self_test", source=SOURCE, subject=None,
                                     outcome="skipped", detail={"why": "the owner's own test business"}))
    await transition(session, lead, LeadState.VERIFYING, ReasonCode.SELF_TEST, detail={"self_test": True})
    await transition(session, lead, LeadState.ACTIVE_NO_SITE, ReasonCode.SELF_TEST, detail={"self_test": True},
                     values={"website_status": WebsiteStatus.NO_SITE})
    session.add(AppEvent(source="audit", kind="self_test", keys=["started"], campaign_id=campaign.id,
                         message="A self-test was started (by dashboard)"))
    return campaign


def _remove_screenshots(slugs: list[str]) -> None:
    """Remove the demo websites' screenshot folders (``<data>/preview/<slug>``). Best effort: screenshots are
    optional everywhere, so a folder left behind, or one removed before a failed commit, does no harm."""
    from .. import config as engine_config

    root = engine_config.data_dir() / "preview"
    for slug in slugs:
        if _SAFE_SLUG.fullmatch(slug):
            shutil.rmtree(root / slug, ignore_errors=True)


async def delete(session: AsyncSession) -> bool:
    """Remove every self-test and all it made (previews and their screenshots, messages, events, history). Does not
    commit."""
    ids = [c.id for c in await session.scalars(select(Campaign)) if is_self_test(c)]
    if not ids:
        return False
    lead_ids = list(await session.scalars(select(BusinessLead.id).where(BusinessLead.campaign_id.in_(ids))))
    slugs = [s for s in await session.scalars(select(PreviewSite.slug).where(PreviewSite.lead_id.in_(lead_ids))) if s]
    await asyncio.to_thread(_remove_screenshots, slugs)
    await session.execute(sa_delete(ConversionEvent).where(
        (ConversionEvent.campaign_id.in_(ids)) | (ConversionEvent.lead_id.in_(lead_ids)))
        .execution_options(synchronize_session=False))
    await session.execute(sa_delete(AppEvent).where(AppEvent.campaign_id.in_(ids))
                          .execution_options(synchronize_session=False))
    for model in (OutreachMessage, PreviewSite, VerificationEvidence, LeadTransition):
        await session.execute(sa_delete(model).where(model.lead_id.in_(lead_ids))
                              .execution_options(synchronize_session=False))
    await session.execute(sa_delete(BusinessLead).where(BusinessLead.id.in_(lead_ids))
                          .execution_options(synchronize_session=False))
    await session.execute(sa_delete(Campaign).where(Campaign.id.in_(ids))
                          .execution_options(synchronize_session=False))
    session.expunge_all()
    return True


# ------------------------------------------------------------------------------------------------ steps
async def _require(session: AsyncSession) -> tuple[Campaign, BusinessLead]:
    found = await current(session)
    if found is None:
        raise SelfTestError("there is no self-test: start one first", missing=True)
    return found


async def _first_touch(session: AsyncSession, lead_id: str) -> OutreachMessage | None:
    from .outreach.aftersale import WELCOME_VARIANT

    return await session.scalar(select(OutreachMessage).where(
        OutreachMessage.lead_id == lead_id, OutreachMessage.channel == Channel.EMAIL, OutreachMessage.touch == 1,
        OutreachMessage.variant.is_distinct_from(WELCOME_VARIANT)).order_by(OutreachMessage.created_at).limit(1))


async def _welcome(session: AsyncSession, lead_id: str) -> OutreachMessage | None:
    from .outreach.aftersale import welcome_key

    return await session.scalar(select(OutreachMessage).where(OutreachMessage.idempotency_key == welcome_key(lead_id)))


async def _send(session: AsyncSession, settings: Settings, message: OutreachMessage, lead: BusinessLead) -> None:
    """Approve and send one message in practice mode (recorded, never delivered). Commits (the send step does)."""
    from .outreach.orchestrator import approve, send_due

    effective = self_test_settings(settings)
    if message.status == OutreachStatus.QUEUED:
        await approve(session, [message.id])
    if message.status in (OutreachStatus.QUEUED, OutreachStatus.APPROVED):
        await send_due(session, effective, lead_ids=[lead.id], now=utcnow())
    await session.refresh(message)
    if message.status != OutreachStatus.SENT_DRY_RUN:
        raise SelfTestError(f"the message was not sent: {message.error or message.status.value}")


async def send_pitch(session: AsyncSession, settings: Settings) -> None:
    _, lead = await _require(session)
    if lead.state != LeadState.OUTREACH_QUEUED:
        raise SelfTestError("the pitch can be sent once it is written and not yet sent")
    message = await _first_touch(session, lead.id)
    if message is None:
        raise SelfTestError("no pitch email was written for the test business")
    await _send(session, settings, message, lead)


async def simulate_reply(session: AsyncSession, settings: Settings, kind: str) -> str:
    """Hand "their" reply to the reply handler (as the reply webhook does). Returns the intent it read."""
    from .outreach.inbound import InboundReply, process_reply

    text = REPLIES.get(kind)
    if text is None:
        raise ValueError("kind: choose interested or question")
    _, lead = await _require(session)
    if lead.state != LeadState.PITCHED:
        raise SelfTestError("a reply can be simulated once the pitch is sent and before they reply or pay")
    message = await _first_touch(session, lead.id)
    if message is None or message.sent_at is None:
        raise SelfTestError("the pitch has not been sent yet")
    reply = InboundReply(sender=message.to_address, recipients=(), subject=f"Re: {message.subject or ''}"[:200],
                         text=text, in_reply_to=f"<{message.id}@self-test.invalid>", channel=Channel.EMAIL,
                         source=SOURCE, external_id=f"{SOURCE}:reply:{uuid.uuid4().hex}")
    result = await process_reply(session, reply, self_test_settings(settings))
    await session.commit()
    return result.intent.value if result.intent is not None else result.kind


async def simulate_payment(session: AsyncSession, settings: Settings) -> None:
    """Hand "their" Stripe test-mode payment to the payment handler (as the Stripe webhook does)."""
    from .. import config as engine_config
    from .outreach.payments import apply_payment_event

    _, lead = await _require(session)
    if lead.state not in (LeadState.PITCHED, LeadState.REPLIED):
        raise SelfTestError("a payment can be simulated once the pitch is sent and before they pay")
    pricing = engine_config.settings()["pricing"]
    offer = pricing["offers"]["starter"]
    amount = int(offer["setup_cents"]) + int(offer["monthly_cents"])
    event = {"id": f"evt_selftest_{uuid.uuid4().hex[:20]}", "type": "checkout.session.completed", "livemode": False,
             "data": {"object": {"id": f"cs_test_selftest_{uuid.uuid4().hex[:16]}", "payment_status": "paid",
                                 "client_reference_id": lead.slug, "amount_total": amount,
                                 "currency": str(pricing["currency"]).lower(),
                                 "customer_details": {"email": lead.email}}}}
    result = await apply_payment_event(session, event, self_test_settings(settings), source=SOURCE)
    if result.status != "paid":
        await session.rollback()
        raise SelfTestError(f"the payment was not applied ({result.status})")
    await session.commit()


async def send_welcome(session: AsyncSession, settings: Settings) -> None:
    _, lead = await _require(session)
    message = await _welcome(session, lead.id)
    if lead.state != LeadState.CLOSED or message is None:
        raise SelfTestError("the welcome email is written once they have paid")
    if message.status == OutreachStatus.SENT_DRY_RUN:
        return
    await _send(session, settings, message, lead)


async def deliver(session: AsyncSession) -> None:
    from .outreach.aftersale import mark_delivered

    _, lead = await _require(session)
    if lead.state != LeadState.CLOSED:
        raise SelfTestError("a website is delivered once they have paid")
    await mark_delivered(session, lead, note="self-test")
    await session.commit()


# ------------------------------------------------------------------------------------------------ status
def _iso(value: datetime | None) -> str | None:
    return value.isoformat() if value is not None else None


def _message_out(message: OutreachMessage | None) -> dict[str, Any] | None:
    if message is None:
        return None
    return {"id": message.id, "to": message.to_address, "subject": message.subject, "body": message.body,
            "status": message.status.value, "sent_at": _iso(message.sent_at)}


async def status(session: AsyncSession, settings: Settings) -> dict[str, Any]:
    """Where the self-test stands: every stage (done, when), the next step for the owner, and what was made."""
    from .outreach.aftersale import delivered_key
    from .outreach.orchestrator import latest_preview
    from .outreach.templates import preview_url_for
    from .pipeline import claim_url_for_slug

    found = await current(session)
    if found is None:
        return {"active": False}
    campaign, lead = found
    reached: dict[LeadState, datetime] = {}
    for to_state, at in await session.execute(
            select(LeadTransition.to_state, LeadTransition.at).where(LeadTransition.lead_id == lead.id)
            .order_by(LeadTransition.at)):
        reached.setdefault(LeadState(to_state), at)
    pitch = await _first_touch(session, lead.id)
    welcome = await _welcome(session, lead.id)
    preview = await latest_preview(session, lead.id)
    reply_event = await session.scalar(select(ConversionEvent).where(
        ConversionEvent.lead_id == lead.id, ConversionEvent.kind == ConversionKind.REPLY)
        .order_by(ConversionEvent.created_at.desc()).limit(1))
    delivered_at = await session.scalar(select(ConversionEvent.created_at).where(
        ConversionEvent.external_id == delivered_key(lead.id)))
    done: dict[str, datetime | None] = {key: reached.get(state) for key, state in _STAGE_STATE.items()}
    done["welcome"] = welcome.sent_at if welcome is not None and welcome.status == OutreachStatus.SENT_DRY_RUN else None
    done["delivered"] = delivered_at
    paid = done["paid"] is not None
    stages = [{"key": key, "label": label, "done": done[key] is not None, "at": _iso(done[key]),
               "skipped": key == "replied" and paid and done["replied"] is None}
              for key, label in STAGES]

    state = LeadState(lead.state)
    pipeline = (lead.provenance or {}).get("pipeline") or {}
    last_error = pipeline.get("last_error") if isinstance(pipeline, Mapping) else None
    problem: str | None = None
    if state == LeadState.DISQUALIFIED:
        problem = f"The test business was stopped ({lead.reason_code}). Start a new self-test."
    elif lead.reason_code == ReasonCode.PREVIEW_QA_FAILED:
        problem = "The demo website failed its quality check. Open the test business to see why."
    elif campaign.status == CampaignStatus.FAILED:
        problem = f"The self-test run failed: {campaign.error or 'unknown error'}"
    elif isinstance(last_error, Mapping) and state in (LeadState.ACTIVE_NO_SITE, LeadState.PREVIEW_BUILT):
        problem = f"The {last_error.get('step', 'last')} step failed and will be retried: {last_error.get('error')}"
    elif state == LeadState.ENRICHED:
        problem = ("The pitch was held: " + str(pipeline.get("outreach_hold") or lead.reason_code)
                   if isinstance(pipeline, Mapping) and pipeline.get("outreach_hold") else None)

    if problem is not None and state in (LeadState.DISQUALIFIED, LeadState.ACTIVE_NO_SITE, LeadState.ENRICHED):
        next_step = "problem"
    elif state in (LeadState.DISCOVERED, LeadState.VERIFYING, LeadState.ACTIVE_NO_SITE, LeadState.PREVIEW_BUILT,
                   LeadState.ENRICHED):
        next_step = "working"
    elif state == LeadState.OUTREACH_QUEUED:
        next_step = "send_pitch"
    elif state == LeadState.PITCHED:
        next_step = "reply"
    elif state == LeadState.REPLIED:
        next_step = "pay"
    elif done["welcome"] is None and welcome is not None:
        next_step = "send_welcome"
    elif done["delivered"] is None:
        next_step = "deliver"
    else:
        next_step = "done"
    return {
        "active": True, "campaign_id": campaign.id, "lead_id": lead.id, "business_name": lead.name,
        "profession": lead.profession, "city": lead.city, "region": lead.region, "email": lead.email,
        "phone": lead.phone, "state": state.value, "created_at": _iso(campaign.created_at), "stages": stages,
        "next": next_step, "problem": problem,
        "preview_url": preview_url_for(lead, preview, settings) if preview is not None and preview.qa_passed else None,
        "claim_url": claim_url_for_slug(lead.slug, settings) if preview is not None else None,
        "copy_source": preview.copy_source if preview is not None else None,
        "pitch": _message_out(pitch), "welcome": _message_out(welcome),
        "reply": ({"intent": reply_event.intent, "text": (reply_event.payload or {}).get("text"),
                   "at": _iso(reply_event.created_at)} if reply_event is not None else None),
    }


__all__ = ["MARKER", "REPLIES", "SOURCE", "STAGES", "SelfTestError", "SelfTestInput", "current", "delete", "deliver",
           "is_self_test", "is_self_test_limits", "real_leads", "self_test_settings", "send_pitch", "send_welcome",
           "simulate_payment", "simulate_reply", "start", "status", "test_lead_ids"]
