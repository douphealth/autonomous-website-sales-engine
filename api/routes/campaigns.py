"""Campaign routes: create/list/detail, leads, live events (SSE), cancel/resume, pitch, messages and export."""
from __future__ import annotations

import asyncio
import contextlib
import csv
import io
import json
import logging
import time
from collections.abc import AsyncIterator
from typing import Annotated, Any, Literal

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from fastapi.encoders import jsonable_encoder
from fastapi.responses import JSONResponse, Response, StreamingResponse
from sqlalchemy import func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from wse.app.models import BusinessLead, Campaign, CampaignStatus, Channel, OutreachMessage, OutreachStatus
from wse.app.outreach.pitch import LiveNotReady, current_live_blockers, pitch_campaign
from wse.app.pipeline import (
    TERMINAL_CAMPAIGN,
    campaign_snapshots,
    cancel_campaign,
    create_campaign,
    enqueue_campaign,
    resume_campaign,
)
from wse.app.states import LeadState

from ..auth import require_api
from ..deps import AppState
from ..schemas import (
    CampaignCreate,
    CampaignDetail,
    CampaignList,
    CampaignOut,
    LeadPage,
    LeadSort,
    LiveBlockedOut,
    MessagePage,
    PitchIn,
    PitchOut,
)
from ..serialize import absence_checks, csv_safe, lead_out, lead_sources, message_out, preview_urls
from . import SessionDep, StateDep

log = logging.getLogger("api.campaigns")
router = APIRouter(prefix="/api", dependencies=[Depends(require_api)], tags=["campaigns"])

MAX_PAGE = 500
EXPORT_FIELDS = ("id", "slug", "name", "street", "city", "region", "postcode", "country", "phone", "email",
                 "listed_website", "state", "reason_code", "website_status", "confidence_score", "commercial_score",
                 "preview_url", "sources", "updated_at")
Limit = Annotated[int, Query(ge=1, le=MAX_PAGE)]
Offset = Annotated[int, Query(ge=0)]


async def _campaign_or_404(session: AsyncSession, campaign_id: str) -> Campaign:
    campaign = await session.get(Campaign, campaign_id, populate_existing=True)
    if campaign is None:
        raise HTTPException(404, "campaign not found")
    return campaign


async def _snapshot(session: AsyncSession, campaign: Campaign) -> dict[str, Any]:
    return (await campaign_snapshots(session, [campaign]))[0]


def _states(raw: str | None) -> list[LeadState] | None:
    if not raw:
        return None
    try:
        return [LeadState(part.strip().upper()) for part in raw.split(",") if part.strip()]
    except ValueError:
        raise HTTPException(422, f"state must be one or more of {', '.join(s.value for s in LeadState)}") from None


def _like(text: str) -> str:
    escaped = text.lower().replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
    return f"%{escaped}%"


async def query_leads(session: AsyncSession, state: AppState, campaign_id: str, *, states: str | None,
                      q: str | None, limit: int, offset: int, sort: LeadSort) -> dict[str, Any]:
    stmt = select(BusinessLead).where(BusinessLead.campaign_id == campaign_id)
    wanted = _states(states)
    if wanted:
        stmt = stmt.where(BusinessLead.state.in_(wanted))
    if q and q.strip():
        pattern = _like(q.strip()[:200])
        stmt = stmt.where(or_(*(func.lower(column).like(pattern, escape="\\") for column in (
            BusinessLead.name, BusinessLead.city, BusinessLead.slug, BusinessLead.phone, BusinessLead.email,
            BusinessLead.postcode))))
    total = int(await session.scalar(select(func.count()).select_from(stmt.subquery())) or 0)
    order: list[Any]
    if sort == "name":
        order = [func.lower(BusinessLead.name), BusinessLead.id]
    elif sort == "updated_at":
        order = [BusinessLead.updated_at.desc(), BusinessLead.id]
    elif sort == "confidence_score":
        order = [BusinessLead.confidence_score.desc().nulls_last(), BusinessLead.commercial_score.desc().nulls_last(),
                 BusinessLead.id]
    else:
        order = [BusinessLead.commercial_score.desc().nulls_last(), BusinessLead.confidence_score.desc().nulls_last(),
                 BusinessLead.id]
    rows = list(await session.scalars(stmt.order_by(*order).limit(limit).offset(offset)))
    urls = await preview_urls(session, rows, state.settings)
    absence = await absence_checks(session, rows)
    return {"total": total, "items": [lead_out(lead, urls.get(lead.id), absence[lead.id]) for lead in rows]}


@router.post("/campaigns", status_code=201, response_model=CampaignOut)
async def create(body: CampaignCreate, state: StateDep, session: SessionDep) -> dict[str, Any]:
    """Create a Region + Profession campaign and start its pipeline at once."""
    try:
        campaign = await create_campaign(session, region=body.region, profession=body.profession, name=body.name,
                                         dry_run=body.dry_run, limits=body.limits)
    except ValueError as exc:
        await session.rollback()
        raise HTTPException(422, str(exc)) from None
    await session.commit()
    try:
        await enqueue_campaign(state.queue, campaign.id)
    except Exception as exc:  # the scheduler picks up CREATED campaigns on its next tick
        log.warning("campaign %s: enqueue failed (%s); the scheduler will start it", campaign.id,
                    type(exc).__name__)
    return await _snapshot(session, campaign)


@router.get("/campaigns", response_model=CampaignList)
async def list_campaigns(session: SessionDep) -> dict[str, Any]:
    campaigns = list(await session.scalars(select(Campaign).order_by(Campaign.created_at.desc()).limit(MAX_PAGE)))
    return {"items": await campaign_snapshots(session, campaigns)}


@router.get("/campaigns/{campaign_id}", response_model=CampaignDetail)
async def detail(campaign_id: str, state: StateDep, session: SessionDep, limit: Limit = 50, offset: Offset = 0,
                 sort: LeadSort = "commercial_score",
                 lead_state: Annotated[str | None, Query(alias="state")] = None,
                 q: Annotated[str | None, Query(max_length=200)] = None) -> dict[str, Any]:
    campaign = await _campaign_or_404(session, campaign_id)
    snapshot = await _snapshot(session, campaign)
    snapshot["leads"] = await query_leads(session, state, campaign_id, states=lead_state, q=q, limit=limit,
                                          offset=offset, sort=sort)
    return snapshot


@router.get("/campaigns/{campaign_id}/leads", response_model=LeadPage)
async def leads(campaign_id: str, state: StateDep, session: SessionDep, limit: Limit = 50, offset: Offset = 0,
                sort: LeadSort = "commercial_score", lead_state: Annotated[str | None, Query(alias="state")] = None,
                q: Annotated[str | None, Query(max_length=200)] = None) -> dict[str, Any]:
    await _campaign_or_404(session, campaign_id)
    return await query_leads(session, state, campaign_id, states=lead_state, q=q, limit=limit, offset=offset,
                             sort=sort)


async def event_stream(state: AppState, campaign_id: str, request: Request) -> AsyncIterator[str]:
    """``event: snapshot`` at start and on every change (polled), ``:keepalive`` every ``sse_keepalive_s``, and a
    final snapshot followed by the end of the stream once the campaign is finished.

    A stream also ends after ``sse_max_s`` and as soon as the server starts shutting down (the UI reconnects or
    falls back to polling), so a watching browser never holds up a graceful shutdown."""
    last: str | None = None
    started = last_sent = time.monotonic()
    while not state.shutdown.is_set():
        async with state.session_factory() as session:
            campaign = await session.get(Campaign, campaign_id)
            if campaign is None:
                yield "event: gone\ndata: {}\n\n"
                return
            snapshot = await _snapshot(session, campaign)
        data = CampaignOut.model_validate(snapshot).model_dump_json()
        if data != last:
            yield f"event: snapshot\ndata: {data}\n\n"
            last, last_sent = data, time.monotonic()
        if CampaignStatus(snapshot["status"]) in TERMINAL_CAMPAIGN:
            return
        with contextlib.suppress(TimeoutError):
            await asyncio.wait_for(state.shutdown.wait(), state.sse_poll_s)
        if state.shutdown.is_set() or await request.is_disconnected():
            return
        if time.monotonic() - started >= state.sse_max_s:
            return  # bounded lifetime: the client reconnects
        if time.monotonic() - last_sent >= state.sse_keepalive_s:
            yield ":keepalive\n\n"
            last_sent = time.monotonic()


@router.get("/campaigns/{campaign_id}/events", response_class=StreamingResponse)
async def events(campaign_id: str, request: Request, state: StateDep, session: SessionDep) -> StreamingResponse:
    await _campaign_or_404(session, campaign_id)
    await session.close()
    return StreamingResponse(event_stream(state, campaign_id, request), media_type="text/event-stream",
                             headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"})


@router.post("/campaigns/{campaign_id}/cancel", response_model=CampaignOut)
async def cancel(campaign_id: str, session: SessionDep) -> dict[str, Any]:
    await _campaign_or_404(session, campaign_id)
    await cancel_campaign(session, campaign_id)
    await session.commit()
    return await _snapshot(session, await _campaign_or_404(session, campaign_id))


@router.post("/campaigns/{campaign_id}/resume", response_model=CampaignOut)
async def resume(campaign_id: str, state: StateDep, session: SessionDep) -> dict[str, Any]:
    await _campaign_or_404(session, campaign_id)
    await resume_campaign(session, campaign_id)
    await session.commit()
    campaign = await _campaign_or_404(session, campaign_id)
    if campaign.status in (CampaignStatus.CREATED, CampaignStatus.RUNNING):
        try:
            await enqueue_campaign(state.queue, campaign_id)
        except Exception as exc:
            log.warning("campaign %s: enqueue failed (%s); the scheduler will resume it", campaign_id,
                        type(exc).__name__)
    return await _snapshot(session, campaign)


@router.post("/campaigns/{campaign_id}/pitch", response_model=PitchOut,
             responses={409: {"model": LiveBlockedOut}})
async def pitch(campaign_id: str, body: PitchIn, state: StateDep, session: SessionDep) -> Any:
    """Queue, approve (on request) and send this campaign's outreach. Dry run never contacts a provider."""
    campaign = await _campaign_or_404(session, campaign_id)
    if campaign.status == CampaignStatus.CANCELLED:
        return JSONResponse({"detail": "the campaign is cancelled; resume it before pitching", "blockers": []}, 409)
    if body.mode == "live":
        blockers = await current_live_blockers(session, state.settings)
        if blockers:
            return JSONResponse({"detail": "live outreach is not ready", "blockers": blockers}, 409)
    await session.close()
    try:
        summary = await pitch_campaign(state.session_factory, campaign_id, state.settings, mode=body.mode,
                                       approve_messages=body.approve, lead_ids=body.lead_ids,
                                       channels=state.channels, http=state.http)
    except LiveNotReady as exc:
        return JSONResponse({"detail": "live outreach is not ready", "blockers": exc.blockers}, 409)
    except LookupError:
        raise HTTPException(404, "campaign not found") from None
    return summary.as_dict()


def _enum_list(raw: str | None, enum: type[OutreachStatus] | type[Channel], name: str) -> list[Any] | None:
    if not raw:
        return None
    try:
        values: list[Any] = [enum(part.strip() if enum is Channel else part.strip().upper())
                             for part in raw.split(",") if part.strip()]
    except ValueError:
        raise HTTPException(422, f"{name} must be one or more of {', '.join(m.value for m in enum)}") from None
    return values


@router.get("/campaigns/{campaign_id}/messages", response_model=MessagePage, tags=["messages"])
async def messages(campaign_id: str, session: SessionDep, limit: Limit = 50, offset: Offset = 0,
                   status: str | None = None, channel: str | None = None) -> dict[str, Any]:
    await _campaign_or_404(session, campaign_id)
    stmt = select(OutreachMessage, BusinessLead.name).join(
        BusinessLead, BusinessLead.id == OutreachMessage.lead_id).where(OutreachMessage.campaign_id == campaign_id)
    statuses = _enum_list(status, OutreachStatus, "status")
    if statuses:
        stmt = stmt.where(OutreachMessage.status.in_(statuses))
    channels = _enum_list(channel, Channel, "channel")
    if channels:
        stmt = stmt.where(OutreachMessage.channel.in_(channels))
    total = int(await session.scalar(select(func.count()).select_from(stmt.subquery())) or 0)
    rows = (await session.execute(stmt.order_by(OutreachMessage.created_at.desc(), OutreachMessage.id)
                                  .limit(limit).offset(offset))).all()
    return {"total": total, "items": [message_out(message, name) for message, name in rows]}


@router.get("/campaigns/{campaign_id}/export")
async def export(campaign_id: str, state: StateDep, session: SessionDep,
                 export_format: Annotated[Literal["csv", "json"], Query(alias="format")] = "csv") -> Response:
    """Every lead of the campaign as a CSV (formula-injection safe) or JSON attachment."""
    await _campaign_or_404(session, campaign_id)
    rows = list(await session.scalars(select(BusinessLead).where(BusinessLead.campaign_id == campaign_id).order_by(
        BusinessLead.commercial_score.desc().nulls_last(), BusinessLead.id)))
    urls = await preview_urls(session, rows, state.settings)
    records = [{**lead_out(lead, urls.get(lead.id)), "street": lead.street, "country": lead.country,
                "sources": lead_sources(lead)} for lead in rows]
    filename = f"campaign-{campaign_id}-leads.{export_format}"
    headers = {"Content-Disposition": f'attachment; filename="{filename}"', "Cache-Control": "no-store"}
    if export_format == "json":
        body = json.dumps(jsonable_encoder([{k: r[k] for k in EXPORT_FIELDS} for r in records]), ensure_ascii=False)
        return Response(body, media_type="application/json", headers=headers)
    buffer = io.StringIO()
    writer = csv.writer(buffer, lineterminator="\r\n")
    writer.writerow(EXPORT_FIELDS)
    for record in records:
        encoded = jsonable_encoder(record)
        writer.writerow([csv_safe(encoded.get(field)) for field in EXPORT_FIELDS])
    return Response(buffer.getvalue(), media_type="text/csv; charset=utf-8", headers=headers)


__all__ = ["EXPORT_FIELDS", "event_stream", "query_leads", "router"]
