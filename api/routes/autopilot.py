"""Autopilot and after-sale routes.

* ``GET /api/autopilot``: configuration, live status (state, plain message, next run, today's numbers), the region x
  profession queue and the history (newest first).
* ``PATCH /api/autopilot``: any subset of the configuration (422 for anything invalid).
* ``POST /api/autopilot/run-now``: start the next due campaigns now, within the limits.
* ``POST /api/leads/{id}/delivered`` ``{note?}``: the owner delivered a paying customer's website (idempotent).
"""
from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Depends, HTTPException
from fastapi.responses import JSONResponse

from wse.app.autopilot import AutopilotValidationError, describe, run_now, update_config
from wse.app.models import AppEvent, BusinessLead
from wse.app.outreach.aftersale import mark_delivered
from wse.app.outreach.fulfilment import get_order, stage_index

from ..auth import require_api
from ..schemas import AutopilotOut, AutopilotPatch, DeliveredIn, OkOut, RunNowOut
from . import SessionDep, StateDep

router = APIRouter(prefix="/api", dependencies=[Depends(require_api)], tags=["autopilot"])


@router.get("/autopilot", response_model=AutopilotOut)
async def read_autopilot(state: StateDep, session: SessionDep) -> dict[str, Any]:
    return await describe(session, state.settings)


@router.patch("/autopilot", response_model=AutopilotOut)
async def update_autopilot(body: AutopilotPatch, state: StateDep, session: SessionDep) -> Any:
    try:
        await update_config(state.session_factory, body.model_dump(exclude_unset=True))
    except AutopilotValidationError as exc:
        return JSONResponse({"detail": exc.errors}, status_code=422)
    except RuntimeError as exc:
        raise HTTPException(409, str(exc)) from None
    return await describe(session, state.settings)


@router.post("/autopilot/run-now", response_model=RunNowOut)
async def autopilot_run_now(state: StateDep) -> dict[str, Any]:
    result = await run_now(state.settings, state.session_factory, state.queue)
    return {"started": result.started, "message": result.message}


@router.post("/leads/{lead_id}/delivered", response_model=OkOut, tags=["leads"])
async def lead_delivered(lead_id: str, session: SessionDep, body: DeliveredIn | None = None) -> dict[str, bool]:
    """Mark a paying customer's website delivered: closes the dashboard's "deliver their website" item."""
    lead = await session.get(BusinessLead, lead_id)
    if lead is None:
        raise HTTPException(404, "lead not found")
    # Delivery needs evidence, not a click: the order's live-site check (wse.app.outreach.fulfilment) records it.
    order = await get_order(session, lead.id)
    if order is None or stage_index(order.stage) < stage_index("DELIVERED"):
        raise HTTPException(409, "Check the customer's live site first (Orders: verify delivery); a website "
                                 "counts as delivered only once the engine has found it live.")
    if await mark_delivered(session, lead, note=body.note if body is not None else None):
        session.add(AppEvent(source="audit", kind="delivered", keys=["delivered"], campaign_id=lead.campaign_id,
                             message="A customer's website was marked delivered (by dashboard)"))
    await session.commit()
    return {"ok": True}


__all__ = ["router"]
