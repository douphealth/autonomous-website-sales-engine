"""Message routes: approve a batch, resolve an unknown delivery, record a call outcome."""
from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Depends, HTTPException
from fastapi.responses import JSONResponse
from sqlalchemy.ext.asyncio import AsyncSession

from wse.app.models import BusinessLead, OutreachMessage
from wse.app.outreach.calls import CallNotWorkable, record_call_outcome
from wse.app.outreach.errors import OutreachNotEligible
from wse.app.outreach.orchestrator import approve, resolve_unknown_delivery

from ..auth import require_api
from ..schemas import ApproveIn, ApproveOut, CallOutcomeIn, LiveBlockedOut, MessageOut, ResolveIn
from ..serialize import message_out
from . import SessionDep, StateDep

router = APIRouter(prefix="/api", dependencies=[Depends(require_api)], tags=["messages"])


async def _out(session: AsyncSession, message: OutreachMessage) -> dict[str, Any]:
    lead = await session.get(BusinessLead, message.lead_id)
    return message_out(message, lead.name if lead is not None else None)


@router.post("/messages/approve", response_model=ApproveOut)
async def approve_messages(body: ApproveIn, session: SessionDep) -> dict[str, int]:
    """QUEUED -> APPROVED for these ids (call tasks and messages in other states are left alone)."""
    approved = await approve(session, body.ids)
    await session.commit()
    return {"approved": approved}


@router.post("/messages/{message_id}/resolve", response_model=MessageOut)
async def resolve(message_id: str, body: ResolveIn, session: SessionDep) -> dict[str, Any]:
    """Settle a FAILED message whose delivery is unknown: ``delivered`` or ``not_delivered`` (re-queued)."""
    try:
        message = await resolve_unknown_delivery(session, message_id, delivered=body.outcome == "delivered")
    except LookupError:
        raise HTTPException(404, "message not found") from None
    except OutreachNotEligible as exc:
        await session.rollback()
        raise HTTPException(409, str(exc)) from None
    await session.commit()
    return await _out(session, message)


@router.post("/messages/{message_id}/call-outcome", response_model=MessageOut,
             responses={409: {"model": LiveBlockedOut}})
async def call_outcome(message_id: str, body: CallOutcomeIn, state: StateDep, session: SessionDep) -> Any:
    """Record what happened on a manual call task (the app never dials). 409 with ``blockers`` while the task is
    not workable: a dry-run rehearsal task, no operator identity, a cancelled campaign, a lead that moved on or
    awaits website re-verification. "do_not_contact" is always recorded."""
    try:
        message = await record_call_outcome(session, message_id, body.outcome, state.settings, note=body.note)
    except LookupError:
        raise HTTPException(404, "message not found") from None
    except CallNotWorkable as exc:
        await session.rollback()
        return JSONResponse({"detail": str(exc), "blockers": exc.problems}, status_code=409)
    except OutreachNotEligible as exc:
        await session.rollback()
        raise HTTPException(409, str(exc)) from None
    await session.commit()
    return await _out(session, message)


__all__ = ["router"]
