"""Lead routes: ``GET /api/leads/today`` (whom to contact first), ``GET /api/leads/to-check`` and
``POST /api/leads/{id}/site-check`` (businesses only a person can settle), ``POST /api/leads/{id}/mark`` (the owner's
notes: seen, called, not interested), ``GET /api/leads/{id}`` (with what the prospect wrote in each reply),
``POST /api/leads/{id}/rebuild-preview``, ``POST /api/leads/{id}/reply-outcome`` (what came of a reply: closes its
inbox item) and ``POST /api/leads/{id}/opt-out`` (an unsubscribe request received by hand)."""
from __future__ import annotations

import re
from collections.abc import Mapping
from typing import Annotated, Any

from fastapi import APIRouter, Depends, HTTPException, Query
from sqlalchemy import select

from wse.app import worklist
from wse.app.insights import profession_info
from wse.app.models import (
    AppEvent,
    BusinessLead,
    Campaign,
    CampaignStatus,
    ConversionEvent,
    ConversionKind,
    LeadTransition,
    OutreachMessage,
    PreviewSite,
)
from wse.app.models import VerificationEvidence as Evidence
from wse.app.outreach.manual import OutcomeNotAllowed, record_opt_out, record_reply_outcome
from wse.app.pilot import record_owner_time
from wse.app.pipeline import enqueue_campaign, enqueue_rebuild
from wse.app.previews.build import BUILDABLE, REBUILD_ONLY
from wse.app.previews.suppression import suppression_kind
from wse.app.states import LeadState

from ..auth import require_api
from ..schemas import (
    LeadActionOut,
    LeadDetail,
    MarkIn,
    OptOutIn,
    OwnerTimeIn,
    QueuedOut,
    ReplyOutcomeIn,
    SiteCheckIn,
    SiteCheckOut,
    ToCheckOut,
    TodayOut,
)
from ..serialize import (
    absence_check,
    absence_checks,
    latest_previews,
    lead_detail_out,
    lead_out,
    message_out,
    preview_served,
    preview_urls,
    public_preview_url,
    qa_summary,
    screenshot_url,
)
from . import SessionDep, StateDep

router = APIRouter(prefix="/api", dependencies=[Depends(require_api)], tags=["leads"])


WorkLimit = Annotated[int, Query(ge=1, le=100)]


def _work_lead(item: worklist.Item, url: str | None, absence: str | None = None) -> dict[str, Any]:
    key, label = profession_info(item.campaign.profession)
    return {**lead_out(item.lead, url, absence), "campaign_id": item.campaign.id, "campaign_name": item.campaign.name,
            "profession": key, "profession_label": label, "dry_run": bool(item.campaign.dry_run)}


# Declared before /leads/{lead_id}, which would take "today" for a lead id.
@router.get("/leads/today", response_model=TodayOut)
async def leads_today(state: StateDep, session: SessionDep, limit: WorkLimit = 20) -> dict[str, Any]:
    """The businesses to contact first, across every campaign, each with the reason in plain words: checked, with a
    preview, not contacted yet. The order uses facts only (:mod:`wse.app.worklist`)."""
    page = await worklist.today(session, limit=limit)
    leads = [item.lead for item in page.items]
    urls = await preview_urls(session, leads, state.settings)
    absence = await absence_checks(session, leads)
    written = await worklist.latest_messages(session, [lead.id for lead in leads])
    items = [{"rank": n, "lead": _work_lead(item, urls.get(item.lead.id), absence[item.lead.id]),
              "action": item.action, "why": list(item.why), "marks": worklist.marks(item.lead),
              "message": message_out(written[item.lead.id], item.lead.name) if item.lead.id in written else None}
             for n, item in enumerate(page.items, start=1)]
    return {"items": items, "total": page.total, "to_check": await worklist.count_to_check(session)}


@router.get("/leads/to-check", response_model=ToCheckOut)
async def leads_to_check(session: SessionDep, limit: WorkLimit = 20) -> dict[str, Any]:
    """Businesses the free checks could not settle, with a search link the owner opens by hand."""
    page = await worklist.to_check(session, limit=limit)
    return {"items": [{"lead": _work_lead(item, None), "campaign_name": item.campaign.name, "why": item.why[0],
                       "search_url": item.search_url, "maybe": list(item.maybe)} for item in page.items],
            "total": page.total}


@router.post("/leads/{lead_id}/site-check", response_model=SiteCheckOut,
             responses={409: {"description": "the business is not waiting for a check"}})
async def site_check(lead_id: str, body: SiteCheckIn, state: StateDep, session: SessionDep) -> dict[str, Any]:
    """Record what you found when you looked the business up yourself. ``no_website``: it goes on to its preview and
    contact steps (approvals, limits and the neutral wording apply as always). ``has_website``: it is ruled out."""
    lead = await session.get(BusinessLead, lead_id)
    if lead is None:
        raise HTTPException(404, "lead not found")
    try:
        changed = await worklist.record_site_check(session, lead, body.result, url=body.url)
    except worklist.SiteCheckRefused as exc:
        await session.rollback()
        raise HTTPException(409, str(exc)) from None
    lead_state, campaign_id = str(lead.state), lead.campaign_id
    build = changed and lead.state == LeadState.ACTIVE_NO_SITE
    running = False
    if changed:
        campaign = await session.get(Campaign, campaign_id)
        running = campaign is not None and campaign.status == CampaignStatus.RUNNING
        session.add(AppEvent(source="audit", kind="site_check", keys=[body.result], campaign_id=campaign_id,
                             message=f"A website check by hand was recorded: {body.result} (by dashboard)"))
    await session.commit()
    if build and running:  # the campaign's own run takes it on (two jobs would build the same preview)
        await enqueue_campaign(state.queue, campaign_id)
    elif build:
        await enqueue_rebuild(state.queue, lead_id)
    return {"ok": True, "state": lead_state, "changed": changed, "queued": build}


@router.post("/leads/{lead_id}/mark", response_model=LeadActionOut,
             responses={409: {"description": "the mark does not fit the lead's state"}})
async def mark(lead_id: str, body: MarkIn, session: SessionDep) -> dict[str, Any]:
    """Your own note on a business: ``seen`` or ``called`` keep the time (nothing else changes; the outcome of a live
    call still belongs in the call list), ``none`` takes them back, ``not_interested`` rules the business out for
    every campaign and cancels what was waiting for it, whether or not anything was sent yet."""
    lead = await session.get(BusinessLead, lead_id)
    if lead is None:
        raise HTTPException(404, "lead not found")
    if body.mark != "not_interested":
        changed = await worklist.record_mark(session, lead, body.mark)
        await session.commit()
        return {"ok": True, "state": str(lead.state), "changed": changed, "suppressed": 0}
    try:
        result = await record_reply_outcome(session, lead, "not_interested", before_pitch=True)
    except OutcomeNotAllowed as exc:
        await session.rollback()
        raise HTTPException(409, str(exc)) from None
    if result.changed:
        session.add(AppEvent(source="audit", kind="reply_outcome", keys=["not_interested"],
                             campaign_id=lead.campaign_id,
                             message="A business was marked as not interested (by dashboard)"))
    await session.commit()
    return {"ok": True, "state": result.state, "changed": result.changed, "suppressed": result.suppressed}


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
    absence = absence_check(lead, evidence)
    return {
        "lead": lead_detail_out(lead, url, absence),
        "absence_check": absence,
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
