"""Lead routes: ``GET /api/leads/{id}`` (with what the prospect wrote in each reply),
``POST /api/leads/{id}/rebuild-preview``, ``POST /api/leads/{id}/reply-outcome`` (what came of a reply: closes its
inbox item) and ``POST /api/leads/{id}/opt-out`` (an unsubscribe request received by hand)."""
from __future__ import annotations

import re
from collections.abc import Mapping
from typing import Any

from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy import select

from wse.app.models import (
    AppEvent,
    BusinessLead,
    Campaign,
    ConversionEvent,
    ConversionKind,
    LeadTransition,
    OutreachMessage,
    PreviewSite,
    WebsiteStatus,
)
from wse.app.models import VerificationEvidence as Evidence
from wse.app.outreach.guards import has_independent_absence_check
from wse.app.outreach.manual import OutcomeNotAllowed, record_opt_out, record_reply_outcome
from wse.app.pilot import record_owner_time
from wse.app.pipeline import enqueue_rebuild
from wse.app.previews.build import BUILDABLE, REBUILD_ONLY
from wse.app.previews.suppression import suppression_kind
from wse.app.states import LeadState

from ..auth import require_api
from ..schemas import LeadActionOut, LeadDetail, OptOutIn, OwnerTimeIn, QueuedOut, ReplyOutcomeIn
from ..serialize import (
    latest_previews,
    lead_detail_out,
    message_out,
    preview_served,
    public_preview_url,
    qa_summary,
    screenshot_url,
)
from . import SessionDep, StateDep

router = APIRouter(prefix="/api", dependencies=[Depends(require_api)], tags=["leads"])


def absence_check(lead: BusinessLead, evidence: list[Evidence]) -> str:
    """Regression: a lead qualified on the free checks alone looked as verified as one a web search confirmed. Only a
    NO_SITE verdict claims absence; a broken, parked or social-only listing is an observed fact."""
    if lead.website_status != WebsiteStatus.NO_SITE:
        return "not_applicable"
    return "web_search" if has_independent_absence_check(lead, evidence) else "free_checks_only"


@router.get("/leads/{lead_id}", response_model=LeadDetail)
async def lead_detail(lead_id: str, state: StateDep, session: SessionDep) -> dict[str, Any]:
    lead = await session.get(BusinessLead, lead_id)
    if lead is None:
        raise HTTPException(404, "lead not found")
    settings = state.settings
    latest = (await latest_previews(session, [lead.id])).get(lead.id)
    served = latest is not None and preview_served(lead) and await suppression_kind(session, lead) is None
    url = public_preview_url(latest.slug, latest.published_url, settings) if served and latest is not None else None
    transitions = await session.scalars(select(LeadTransition).where(LeadTransition.lead_id == lead.id)
                                        .order_by(LeadTransition.at))
    evidence = list(await session.scalars(select(Evidence).where(Evidence.lead_id == lead.id)
                                          .order_by(Evidence.created_at, Evidence.kind)))
    previews = await session.scalars(select(PreviewSite).where(PreviewSite.lead_id == lead.id)
                                     .order_by(PreviewSite.version.desc()))
    messages = await session.scalars(select(OutreachMessage).where(OutreachMessage.lead_id == lead.id)
                                     .order_by(OutreachMessage.created_at, OutreachMessage.touch))
    conversions = await session.scalars(select(ConversionEvent).where(ConversionEvent.lead_id == lead.id)
                                        .order_by(ConversionEvent.created_at))
    data_dir = state.extras["data_dir"]
    same = (await session.execute(
        select(BusinessLead.id, BusinessLead.campaign_id, Campaign.name, BusinessLead.state, BusinessLead.reason_code,
               BusinessLead.state_changed_at)
        .join(Campaign, Campaign.id == BusinessLead.campaign_id)
        .where(BusinessLead.business_id == lead.business_id, BusinessLead.id != lead.id)
        .order_by(BusinessLead.created_at, BusinessLead.id))).all() if lead.business_id else []
    return {
        "lead": lead_detail_out(lead, url),
        "absence_check": absence_check(lead, evidence),
        "transitions": [{"from_state": str(t.from_state) if t.from_state is not None else None,
                         "to_state": str(t.to_state), "reason_code": t.reason_code, "detail": dict(t.detail or {}),
                         "at": t.at} for t in transitions],
        "evidence": [{"kind": e.kind, "source": e.source, "subject": e.subject, "outcome": e.outcome,
                      "detail": dict(e.detail or {}), "latency_ms": e.latency_ms, "cost_usd": float(e.cost_usd or 0),
                      "created_at": e.created_at} for e in evidence],
        # Only the newest QA-passed version is served, so only it has a URL (older versions are history).
        "previews": [{"version": p.version, "template": p.template, "copy_source": p.copy_source,
                      "qa_passed": bool(p.qa_passed), "qa_summary": qa_summary(p.qa_report),
                      "url": url if latest is not None and p.id == latest.id else None,
                      "screenshot_desktop_url": screenshot_url(p, "desktop", settings, data_dir),
                      "screenshot_mobile_url": screenshot_url(p, "mobile", settings, data_dir),
                      "created_at": p.created_at} for p in previews],
        "messages": [message_out(m, lead.name) for m in messages],
        "conversions": [{"kind": str(c.kind), "intent": c.intent, "source": c.source, "created_at": c.created_at,
                         "text": _said(c)} for c in conversions],
        "same_business": [{"lead_id": i, "campaign_id": c, "campaign_name": n, "state": str(s), "reason_code": r,
                           "state_changed_at": at} for i, c, n, s, r, at in same],
    }


_SPACES = re.compile(r"\s+")
#: How much of a reply the lead detail shows.
REPLY_TEXT_MAX = 1000


def _said(event: ConversionEvent) -> str | None:
    """What the prospect wrote (replies, intents, opt-outs: their own text, quoted history already removed when it
    was stored) or the owner's note for an outcome recorded by hand; None otherwise."""
    if ConversionKind(event.kind) not in (ConversionKind.REPLY, ConversionKind.INTENT, ConversionKind.OPT_OUT,
                                          ConversionKind.PAYMENT):
        return None
    payload = event.payload if isinstance(event.payload, Mapping) else {}
    raw = payload.get("text") if ConversionKind(event.kind) != ConversionKind.PAYMENT else None
    if not isinstance(raw, str) or not raw.strip():
        raw = payload.get("note")
    if not isinstance(raw, str):
        return None
    flat = _SPACES.sub(" ", raw).strip()
    if not flat:
        return None
    return flat if len(flat) <= REPLY_TEXT_MAX else flat[:REPLY_TEXT_MAX - 3].rstrip() + "..."


@router.post("/leads/{lead_id}/reply-outcome", response_model=LeadActionOut,
             responses={409: {"description": "the outcome does not fit the lead's state"}})
async def reply_outcome(lead_id: str, body: ReplyOutcomeIn, session: SessionDep) -> dict[str, Any]:
    """Record what came of a reply (closes its inbox item): ``handled`` (you answered; waiting for them),
    ``won`` (bought outside Stripe), ``not_interested`` or ``opted_out``. Idempotent."""
    lead = await session.get(BusinessLead, lead_id)
    if lead is None:
        raise HTTPException(404, "lead not found")
    try:
        result = await record_reply_outcome(session, lead, body.outcome, note=body.note)
    except OutcomeNotAllowed as exc:
        await session.rollback()
        raise HTTPException(409, str(exc)) from None
    if result.changed:
        session.add(AppEvent(source="audit", kind="reply_outcome", keys=[body.outcome], campaign_id=lead.campaign_id,
                             message=f"A reply outcome was recorded: {body.outcome} (by dashboard)"))
    await session.commit()
    return {"ok": True, "state": result.state, "changed": result.changed, "suppressed": result.suppressed}


@router.post("/leads/{lead_id}/opt-out", response_model=LeadActionOut)
async def opt_out(lead_id: str, session: SessionDep, body: OptOutIn | None = None) -> dict[str, Any]:
    """Record an unsubscribe request you received by hand (a reply in your inbox, a call): the business is never
    contacted again. Works in any state; idempotent."""
    lead = await session.get(BusinessLead, lead_id)
    if lead is None:
        raise HTTPException(404, "lead not found")
    result = await record_opt_out(session, lead, note=body.note if body is not None else None)
    if result.changed:
        session.add(AppEvent(source="audit", kind="opt_out", keys=["opt_out"], campaign_id=lead.campaign_id,
                             message="An unsubscribe request was recorded (by dashboard)"))
    await session.commit()
    return {"ok": True, "state": result.state, "changed": result.changed, "suppressed": result.suppressed}


@router.post("/leads/{lead_id}/time")
async def owner_time(lead_id: str, body: OwnerTimeIn, session: SessionDep) -> dict[str, Any]:
    """Log minutes you spent on this business; the pilot report sums them per positive reply."""
    lead = await session.get(BusinessLead, lead_id)
    if lead is None:
        raise HTTPException(404, "lead not found")
    await record_owner_time(session, lead, body.minutes, note=body.note)
    await session.commit()
    return {"ok": True, "minutes": body.minutes}


@router.post("/leads/{lead_id}/rebuild-preview", response_model=QueuedOut)
async def rebuild(lead_id: str, state: StateDep, session: SessionDep) -> dict[str, bool]:
    """Queue a new preview version (for example after a QA failure); 409 for leads that cannot have one."""
    lead = await session.get(BusinessLead, lead_id)
    if lead is None:
        raise HTTPException(404, "lead not found")
    if LeadState(lead.state) not in BUILDABLE | REBUILD_ONLY:
        raise HTTPException(409, f"no preview can be built for a lead in state {lead.state}")
    return {"queued": await enqueue_rebuild(state.queue, lead.id)}


__all__ = ["router"]
