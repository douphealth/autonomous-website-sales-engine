"""Lead routes: ``GET /api/leads/{id}`` and ``POST /api/leads/{id}/rebuild-preview``."""
from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy import select

from wse.app.models import BusinessLead, ConversionEvent, LeadTransition, OutreachMessage, PreviewSite
from wse.app.models import VerificationEvidence as Evidence
from wse.app.pipeline import enqueue_rebuild
from wse.app.previews.build import BUILDABLE, REBUILD_ONLY
from wse.app.previews.suppression import suppression_kind
from wse.app.states import LeadState

from ..auth import require_api
from ..schemas import LeadDetail, QueuedOut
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
    evidence = await session.scalars(select(Evidence).where(Evidence.lead_id == lead.id)
                                     .order_by(Evidence.created_at, Evidence.kind))
    previews = await session.scalars(select(PreviewSite).where(PreviewSite.lead_id == lead.id)
                                     .order_by(PreviewSite.version.desc()))
    messages = await session.scalars(select(OutreachMessage).where(OutreachMessage.lead_id == lead.id)
                                     .order_by(OutreachMessage.created_at, OutreachMessage.touch))
    conversions = await session.scalars(select(ConversionEvent).where(ConversionEvent.lead_id == lead.id)
                                        .order_by(ConversionEvent.created_at))
    data_dir = state.extras["data_dir"]
    return {
        "lead": lead_detail_out(lead, url),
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
        "conversions": [{"kind": str(c.kind), "intent": c.intent, "source": c.source, "created_at": c.created_at}
                        for c in conversions],
    }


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
