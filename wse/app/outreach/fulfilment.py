"""A paying customer's order, from payment to an accepted, verified website (one Order per lead).

Stages move forward one at a time, and each records who did it, when, and its evidence::

    PAID -> OWNERSHIP_VERIFIED -> FACTS_APPROVED -> SITE_BUILT -> DELIVERED -> ACCEPTED      (or CANCELLED)

* ``PAID``: opened when the sale is recorded (:func:`open_order`, called by the payment webhook), or lazily for a
  customer who paid before orders existed.
* ``OWNERSHIP_VERIFIED``: anyone with a preview link can pay, so before anything is handed over the owner confirms
  the payer runs the business, by one of :data:`OWNERSHIP_METHODS`, and writes down what they checked.
* ``FACTS_APPROVED``: the customer approved the details the site shows (a reference to their reply, and a note).
* ``SITE_BUILT``: :func:`build_final_site` renders the customer's own site from the business's facts: no preview
  notice, no claim or removal link, indexable, and a build marker; it must pass :func:`final_qa`.
* ``DELIVERED``: never a click. :func:`verify_delivery` fetches the customer's live address over HTTPS (with the
  SSRF-safe client, so certificate checks apply) and finds this order's build marker on the page. Only then is the
  DELIVERED conversion recorded (wse.app.outreach.aftersale) that closes the dashboard's "deliver" item.
* ``ACCEPTED``: the customer confirmed they accept the site (a reference and a note).

A full refund or a lost chargeback cancels an order that is not yet delivered (wse.app.outreach.billing). The
files of the final site are available as a zip (:func:`delivery_package`) for the owner to install or hand over;
nothing here buys domains or publishes anywhere.
"""
from __future__ import annotations

import io
import re
import zipfile
from dataclasses import dataclass
from datetime import datetime
from typing import Any

from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from ..models import BusinessLead, ConversionEvent, ConversionKind, Order, new_id, utcnow
from ..previews.content import service_catalog
from ..previews.facts import facts_from_lead
from ..previews.qa import _claims, _external_requests
from ..previews.render import render_preview
from ..settings import Settings
from ..verify.net import SafeHttpClient
from . import guards
from .aftersale import mark_delivered

STAGES = ("PAID", "OWNERSHIP_VERIFIED", "FACTS_APPROVED", "SITE_BUILT", "DELIVERED", "ACCEPTED")
CANCELLED = "CANCELLED"
#: Stages the owner records with evidence; SITE_BUILT and DELIVERED are only ever set by the engine's own checks.
MANUAL_STAGES = frozenset({"OWNERSHIP_VERIFIED", "FACTS_APPROVED", "ACCEPTED"})
OWNERSHIP_METHODS = {
    "listed_phone_call": "Called the phone number on the business's public listing and spoke to the owner",
    "listed_email_reply": "The payer replied from the email address on the business's public listing",
    "business_domain_email": "The payer wrote from an address at the business's own domain",
    "document": "Saw a document that ties the payer to the business (licence, registration, invoice)",
}
MIN_NOTE = 10
MARKER_META = re.compile(r'<meta\s+name="wse-build"\s+content="([0-9a-f]{32})"', re.IGNORECASE)
MAX_FETCH_BYTES = 2_000_000


class OrderError(Exception):
    """The step is not allowed now, or its evidence is missing."""


@dataclass(frozen=True)
class DeliveryCheck:
    ok: bool
    url: str
    status: int
    reason: str


def stage_index(stage: str) -> int:
    return STAGES.index(stage) if stage in STAGES else -1


def _step(order: Order, stage: str, by: str, evidence: dict[str, Any], now: datetime) -> None:
    steps = dict(order.steps or {})
    steps[stage] = {"at": now.isoformat(), "by": by, "evidence": evidence}
    order.steps = steps
    order.stage = stage
    order.updated_at = now


async def get_order(session: AsyncSession, lead_id: str) -> Order | None:
    return await session.scalar(select(Order).where(Order.lead_id == lead_id))


async def _paid(session: AsyncSession, lead_id: str) -> ConversionEvent | None:
    return await session.scalar(select(ConversionEvent).where(
        ConversionEvent.lead_id == lead_id, ConversionEvent.kind == ConversionKind.PAYMENT)
        .order_by(ConversionEvent.created_at).limit(1))


async def open_order(session: AsyncSession, lead: BusinessLead, *, payment_ref: str | None = None,
                     amount_cents: int | None = None, currency: str | None = None,
                     now: datetime | None = None) -> Order:
    """The lead's order, opened at PAID when there is none (idempotent; does not commit)."""
    existing = await get_order(session, lead.id)
    if existing is not None:
        return existing
    now = now or utcnow()
    order = Order(id=new_id(), lead_id=lead.id, campaign_id=lead.campaign_id, stage="PAID", payment_ref=payment_ref,
                  amount_cents=amount_cents, currency=(currency or "").upper()[:3] or None, final_files={},
                  steps={"PAID": {"at": now.isoformat(), "by": "stripe", "evidence": {"payment": payment_ref}}},
                  created_at=now, updated_at=now)
    try:
        async with session.begin_nested():
            session.add(order)
    except IntegrityError:  # a concurrent webhook opened it first
        found = await get_order(session, lead.id)
        if found is None:
            raise
        return found
    return order


async def order_for_customer(session: AsyncSession, lead: BusinessLead) -> Order:
    """The order of a lead that paid (opened now for a customer who paid before orders existed)."""
    order = await get_order(session, lead.id)
    if order is not None:
        return order
    payment = await _paid(session, lead.id)
    if payment is None:
        raise OrderError("this business has not paid")
    payload = payment.payload or {}
    amount = payload.get("amount_total")
    return await open_order(session, lead, payment_ref=payment.external_id,
                            amount_cents=amount if isinstance(amount, int) else None,
                            currency=payload.get("currency") if isinstance(payload.get("currency"), str) else None,
                            now=payment.created_at)


def _require_next(order: Order, stage: str) -> None:
    if order.stage == CANCELLED:
        raise OrderError("this order was cancelled")
    if stage_index(stage) != stage_index(order.stage) + 1:
        raise OrderError(f"the next step is {STAGES[stage_index(order.stage) + 1]}, not {stage}"
                         if order.stage != STAGES[-1] else "this order is complete")


def _note(evidence: dict[str, Any]) -> str:
    note = str(evidence.get("note") or "").strip()
    if len(note) < MIN_NOTE:
        raise OrderError(f"write what you checked (at least {MIN_NOTE} characters)")
    return note[:2000]


async def record_step(session: AsyncSession, order: Order, stage: str, evidence: dict[str, Any], *,
                      by: str = "owner", now: datetime | None = None) -> Order:
    """Record an owner step (OWNERSHIP_VERIFIED, FACTS_APPROVED or ACCEPTED) with its evidence. Does not commit."""
    if stage not in MANUAL_STAGES:
        raise OrderError(f"{stage} is recorded by the engine's own check, not by hand")
    _require_next(order, stage)
    note = _note(evidence)
    clean: dict[str, Any] = {"note": note}
    if stage == "OWNERSHIP_VERIFIED":
        method = str(evidence.get("method") or "")
        if method not in OWNERSHIP_METHODS:
            raise OrderError("choose how you confirmed the payer runs the business: " + ", ".join(OWNERSHIP_METHODS))
        clean["method"] = method
    else:
        reference = str(evidence.get("reference") or "").strip()
        if not reference:
            raise OrderError("give a reference to the customer's message (for example its date and subject)")
        clean["reference"] = reference[:300]
    _step(order, stage, by, clean, now or utcnow())
    return order


def final_qa(files: dict[str, str], lead: BusinessLead, marker: str) -> list[str]:
    """Problems that keep the customer's site from being handed over (empty when it may go)."""
    html = files.get("index.html") or ""
    facts = facts_from_lead(lead)
    errors: list[str] = []
    if not html.lstrip().lower().startswith("<!doctype html>"):
        errors.append("missing doctype")
    found = MARKER_META.search(html)
    if found is None or found.group(1) != marker:
        errors.append("build marker missing")
    lowered = html.lower()
    for leftover, problem in (("unofficial", "still says it is an unofficial preview"),
                              ("claim this website", "still has the claim button"),
                              ("/remove/", "still has the preview's removal link"),
                              ("noindex", "still hidden from search engines")):
        if leftover in lowered:
            errors.append(problem)
    errors += _external_requests(html, facts, "")
    errors += _claims(html, facts)
    if not service_catalog(facts.profession):
        errors.append("no services for this profession")
    return errors


async def build_final_site(session: AsyncSession, order: Order, lead: BusinessLead, settings: Settings, *,
                           now: datetime | None = None) -> Order:
    """Render and check the customer's own site; moves the order to SITE_BUILT. Does not commit."""
    _require_next(order, "SITE_BUILT")
    files = render_preview(lead, settings, final_marker=order.build_marker)
    problems = final_qa(files, lead, order.build_marker)
    if problems:
        raise OrderError("the final site did not pass its checks: " + "; ".join(problems[:10]))
    order.final_files = files
    _step(order, "SITE_BUILT", "engine", {"files": sorted(files), "bytes": sum(len(v.encode()) for v in
                                                                               files.values())}, now or utcnow())
    return order


async def check_live_site(http: SafeHttpClient, url: str, marker: str) -> DeliveryCheck:
    """Fetch ``url`` over HTTPS and look for ``marker``; never raises."""
    if not guards.is_public_https(url):
        return DeliveryCheck(False, url, 0, "give the site's public https:// address")
    result = await http.fetch(url, max_bytes=MAX_FETCH_BYTES)
    final = result.final_url or url
    if result.error:
        return DeliveryCheck(False, final, result.status, f"could not load the site ({result.error})")
    if not final.lower().startswith("https://"):
        return DeliveryCheck(False, final, result.status, "the site did not end up on HTTPS")
    if result.status != 200:
        return DeliveryCheck(False, final, result.status, f"the site answered HTTP {result.status}")
    found = MARKER_META.search(result.body.decode("utf-8", "replace"))
    if found is None or found.group(1) != marker:
        return DeliveryCheck(False, final, result.status, "this order's site is not on that address yet")
    return DeliveryCheck(True, final, result.status, "")


async def verify_delivery(session: AsyncSession, order: Order, lead: BusinessLead, url: str,
                          http: SafeHttpClient, *, now: datetime | None = None) -> DeliveryCheck:
    """Check the live site; on success move the order to DELIVERED and record the DELIVERED conversion."""
    _require_next(order, "DELIVERED")
    check = await check_live_site(http, url.strip(), order.build_marker)
    if not check.ok:
        return check
    now = now or utcnow()
    order.delivered_url = check.url[:2048]
    _step(order, "DELIVERED", "engine", {"url": check.url, "status": check.status, "https": True,
                                         "marker": order.build_marker}, now)
    await mark_delivered(session, lead, note=f"verified live at {check.url}"[:500], now=now)
    return check


async def cancel_order(session: AsyncSession, lead_id: str, reason: str, *, now: datetime | None = None) -> bool:
    """Cancel an order that is not yet delivered (refund, lost chargeback); False when there is nothing to cancel."""
    order = await get_order(session, lead_id)
    if order is None or order.stage == CANCELLED or stage_index(order.stage) >= stage_index("DELIVERED"):
        return False
    _step(order, CANCELLED, "stripe", {"reason": reason[:200]}, now or utcnow())
    return True


def delivery_package(order: Order) -> bytes:
    """The final site's files as a zip (deterministic timestamps)."""
    if not order.final_files:
        raise OrderError("the final site has not been built")
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w", zipfile.ZIP_DEFLATED) as archive:
        for name in sorted(order.final_files):
            info = zipfile.ZipInfo(name, date_time=(2026, 1, 1, 0, 0, 0))
            info.compress_type = zipfile.ZIP_DEFLATED
            archive.writestr(info, order.final_files[name])
    return buffer.getvalue()


def describe(order: Order) -> dict[str, Any]:
    """The order for the dashboard: stage, next step, and each step's record (no customer contact details)."""
    index = stage_index(order.stage)
    next_stage = None if order.stage == CANCELLED or index + 1 >= len(STAGES) else STAGES[index + 1]
    return {"id": order.id, "lead_id": order.lead_id, "stage": order.stage, "next": next_stage,
            "next_is_manual": next_stage in MANUAL_STAGES, "amount_cents": order.amount_cents,
            "currency": order.currency, "delivered_url": order.delivered_url, "steps": order.steps or {},
            "has_final_site": bool(order.final_files), "ownership_methods": OWNERSHIP_METHODS}


__all__ = ["CANCELLED", "MANUAL_STAGES", "OWNERSHIP_METHODS", "STAGES", "DeliveryCheck", "OrderError",
           "build_final_site", "cancel_order", "check_live_site", "delivery_package", "describe", "final_qa",
           "get_order", "open_order", "order_for_customer", "record_step", "stage_index", "verify_delivery"]
