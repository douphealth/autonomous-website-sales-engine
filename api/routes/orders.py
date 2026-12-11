"""A paying customer's order: its steps with evidence, the final site, the live-site check and the files to hand over.

See :mod:`wse.app.outreach.fulfilment`. Every route needs the dashboard's key.
"""
from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Depends, HTTPException
from fastapi.responses import Response
from pydantic import Field

from wse.app.models import AppEvent, BusinessLead
from wse.app.outreach import fulfilment
from wse.app.outreach.fulfilment import OrderError
from wse.app.settings_store import effective_settings
from wse.app.verify.net import SafeHttpClient
from wse.app.verify.service import shared

from ..auth import require_api
from ..schemas import _In
from . import SessionDep, StateDep

router = APIRouter(prefix="/api", dependencies=[Depends(require_api)], tags=["orders"])


class OrderStepIn(_In):
    stage: str = Field(max_length=32)
    method: str | None = Field(default=None, max_length=64)
    reference: str | None = Field(default=None, max_length=300)
    note: str = Field(max_length=2000)


class VerifyDeliveryIn(_In):
    url: str = Field(max_length=2048)


def delivery_http(settings: Any) -> SafeHttpClient:
    """The SSRF-safe client the live-site check uses (replaced in tests)."""
    return shared(settings)[0]


async def _order(session: Any, lead_id: str) -> tuple[BusinessLead, Any]:
    lead = await session.get(BusinessLead, lead_id)
    if lead is None:
        raise HTTPException(404, "lead not found")
    try:
        order = await fulfilment.order_for_customer(session, lead)
    except OrderError as exc:
        raise HTTPException(409, str(exc)) from None
    return lead, order


def _audit(session: Any, lead: BusinessLead, kind: str, message: str) -> None:
    session.add(AppEvent(source="audit", kind=kind, keys=[kind], campaign_id=lead.campaign_id, message=message))


@router.get("/leads/{lead_id}/order")
async def get_order(lead_id: str, session: SessionDep) -> dict[str, Any]:
    _lead, order = await _order(session, lead_id)
    await session.commit()  # an order opened now for an earlier customer is kept
    return fulfilment.describe(order)


@router.post("/leads/{lead_id}/order/steps")
async def record_step(lead_id: str, body: OrderStepIn, session: SessionDep) -> dict[str, Any]:
    lead, order = await _order(session, lead_id)
    try:
        await fulfilment.record_step(session, order, body.stage, body.model_dump(exclude={"stage"}),
                                     by="dashboard")
    except OrderError as exc:
        raise HTTPException(409, str(exc)) from None
    _audit(session, lead, "order_step", f"An order step was recorded: {body.stage} (by dashboard)")
    await session.commit()
    return fulfilment.describe(order)


@router.post("/leads/{lead_id}/order/final-site")
async def build_final_site(lead_id: str, state: StateDep, session: SessionDep) -> dict[str, Any]:
    lead, order = await _order(session, lead_id)
    settings = await effective_settings(state.session_factory, state.settings)
    try:
        await fulfilment.build_final_site(session, order, lead, settings)
    except OrderError as exc:
        raise HTTPException(409, str(exc)) from None
    _audit(session, lead, "order_step", "A customer's final site was built and checked (by dashboard)")
    await session.commit()
    return fulfilment.describe(order)


@router.post("/leads/{lead_id}/order/verify-delivery")
async def verify_delivery(lead_id: str, body: VerifyDeliveryIn, state: StateDep, session: SessionDep
                          ) -> dict[str, Any]:
    lead, order = await _order(session, lead_id)
    try:
        check = await fulfilment.verify_delivery(session, order, lead, body.url, delivery_http(state.settings))
    except OrderError as exc:
        raise HTTPException(409, str(exc)) from None
    if not check.ok:
        raise HTTPException(422, f"Not delivered yet: {check.reason}.")
    _audit(session, lead, "delivered", "A customer's website was verified live (by dashboard)")
    await session.commit()
    return fulfilment.describe(order)


@router.get("/leads/{lead_id}/order/package")
async def package(lead_id: str, session: SessionDep) -> Response:
    _lead, order = await _order(session, lead_id)
    try:
        data = fulfilment.delivery_package(order)
    except OrderError as exc:
        raise HTTPException(409, str(exc)) from None
    return Response(data, media_type="application/zip",
                    headers={"Content-Disposition": f'attachment; filename="website-{order.id[:8]}.zip"',
                             "Cache-Control": "no-store"})


__all__ = ["delivery_http", "router"]
