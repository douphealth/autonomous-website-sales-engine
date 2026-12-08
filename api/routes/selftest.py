"""Self-test routes (wse.app.selftest): walk the owner's own test business through every stage of a sale.

* ``GET /api/self-test``: where it stands (``{"active": false}`` when there is none).
* ``POST /api/self-test``: start one (replaces any previous self-test); the engine then builds the demo website,
  finds the contact details and writes the pitch.
* ``POST /api/self-test/send-pitch``, ``/reply`` ``{kind}``, ``/pay``, ``/send-welcome``, ``/deliver``: the owner's
  next step. Each answers the new status; 409 when the step does not fit where the self-test is.
* ``DELETE /api/self-test``: remove it and everything it made.

Every step runs in practice mode: nothing is sent to anyone, and no money moves.
"""
from __future__ import annotations

from collections.abc import Awaitable, Callable
from typing import Any

from fastapi import APIRouter, Depends, HTTPException

from wse.app import selftest
from wse.app.models import AppEvent
from wse.app.pipeline import enqueue_campaign

from ..auth import require_api
from ..schemas import SelfTestIn, SelfTestReplyIn
from . import SessionDep, StateDep

router = APIRouter(prefix="/api", dependencies=[Depends(require_api)], tags=["self-test"])


@router.get("/self-test")
async def read_self_test(state: StateDep, session: SessionDep) -> dict[str, Any]:
    return await selftest.status(session, state.settings)


@router.post("/self-test", status_code=201)
async def start_self_test(body: SelfTestIn, state: StateDep, session: SessionDep) -> dict[str, Any]:
    data = selftest.SelfTestInput(business_name=body.business_name, profession=body.profession, city=body.city,
                                  region=body.region, email=body.email, phone=body.phone)
    try:
        campaign = await selftest.start(session, data)
    except ValueError as exc:
        field, _, message = str(exc).partition(": ")
        raise HTTPException(422, [{"loc": ["body", field], "msg": message or str(exc), "type": "value_error"}]
                            ) from None
    campaign_id = campaign.id
    await session.commit()
    await enqueue_campaign(state.queue, campaign_id)
    return await selftest.status(session, state.settings)


async def _step(state: StateDep, session: SessionDep, action: Callable[[], Awaitable[Any]]) -> dict[str, Any]:
    try:
        await action()
    except selftest.SelfTestError as exc:
        await session.rollback()
        raise HTTPException(404 if exc.missing else 409, str(exc)) from None
    return await selftest.status(session, state.settings)


@router.post("/self-test/send-pitch")
async def self_test_send_pitch(state: StateDep, session: SessionDep) -> dict[str, Any]:
    return await _step(state, session, lambda: selftest.send_pitch(session, state.settings))


@router.post("/self-test/reply")
async def self_test_reply(body: SelfTestReplyIn, state: StateDep, session: SessionDep) -> dict[str, Any]:
    return await _step(state, session, lambda: selftest.simulate_reply(session, state.settings, body.kind))


@router.post("/self-test/pay")
async def self_test_pay(state: StateDep, session: SessionDep) -> dict[str, Any]:
    return await _step(state, session, lambda: selftest.simulate_payment(session, state.settings))


@router.post("/self-test/send-welcome")
async def self_test_send_welcome(state: StateDep, session: SessionDep) -> dict[str, Any]:
    return await _step(state, session, lambda: selftest.send_welcome(session, state.settings))


@router.post("/self-test/deliver")
async def self_test_deliver(state: StateDep, session: SessionDep) -> dict[str, Any]:
    return await _step(state, session, lambda: selftest.deliver(session))


@router.delete("/self-test")
async def delete_self_test(session: SessionDep) -> dict[str, bool]:
    removed = await selftest.delete(session)
    if removed:
        session.add(AppEvent(source="audit", kind="self_test", keys=["deleted"],
                             message="The self-test was deleted (by dashboard)"))
    await session.commit()
    return {"ok": True, "removed": removed}


__all__ = ["router"]
