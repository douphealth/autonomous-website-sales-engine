"""Stripe events after the sale: renewals, failed renewals, cancellations, refunds and chargebacks.

A completed checkout is handled by :mod:`.payments`. Every later event about the same customer arrives here through
:func:`.payments.handle_stripe_event` (same signature check, same replay rule: ``external_id = "stripe:" + event id``)
and is recorded as a ConversionEvent on the customer's lead, so insights can report net revenue and monthly recurring
revenue:

* ``invoice.paid`` for a subscription's later period (``billing_reason`` other than ``subscription_create``, which the
  checkout already counted): RENEWAL with ``amount`` = ``amount_paid``.
* ``invoice.payment_failed`` for a later period: RENEWAL_FAILED (Stripe keeps retrying on its own schedule).
* ``customer.subscription.deleted``: SUBSCRIPTION_ENDED.
* ``charge.refunded``: REFUND with the charge's cumulative ``amount_refunded`` (so a redelivered or out-of-order event
  never subtracts twice: insights take the largest amount per charge).
* ``charge.dispute.created`` / ``charge.dispute.closed``: DISPUTE with the dispute's ``status``; a lost dispute is
  money taken back.

The customer is found by the ``lead_id`` metadata the engine puts on the checkout's payment or subscription
(:func:`.payments.create_checkout`), else by the payment intent, subscription or customer id stored on that lead's
earlier payments. Stripe test-mode events follow the same rule as test payments: on a real business they are recorded
apart (``test_for_lead``) and change nothing; only the self-test's business takes them. Each recorded event alerts the
owner once the transaction commits; a full refund or a lost dispute also cancels a welcome email that was not sent.
"""
from __future__ import annotations

import logging
from dataclasses import dataclass
from typing import Any

from sqlalchemy import select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from ..alerts import Alert, notify_after_commit
from ..models import BusinessLead, ConversionEvent, ConversionKind, OutreachMessage, OutreachStatus
from ..settings import Settings
from . import guards
from .aftersale import WELCOME_VARIANT
from .fulfilment import cancel_order

log = logging.getLogger("wse.app.outreach")

RENEWAL_PAID = "invoice.paid"
RENEWAL_FAILED = "invoice.payment_failed"
SUBSCRIPTION_ENDED = "customer.subscription.deleted"
REFUNDED = "charge.refunded"
DISPUTE_OPENED = "charge.dispute.created"
DISPUTE_CLOSED = "charge.dispute.closed"
BILLING_EVENTS = frozenset({RENEWAL_PAID, RENEWAL_FAILED, SUBSCRIPTION_ENDED, REFUNDED, DISPUTE_OPENED,
                            DISPUTE_CLOSED})
#: The invoice Stripe raises for the checkout itself: already counted as the PAYMENT.
FIRST_INVOICE = "subscription_create"
#: Ids on earlier payments that tie a later event to its customer, most specific first.
LINK_KEYS = ("payment_intent", "subscription", "customer")
SELF_TEST_SOURCE = "self_test"  # wse.app.selftest.SOURCE (same value as payments.SELF_TEST_SOURCE)


@dataclass(frozen=True, slots=True)
class BillingResult:
    """``status`` is renewal | renewal_failed | subscription_ended | refunded | dispute | ignored | duplicate |
    unmatched | test_event. ``full_refund`` is True when the charge was refunded in full."""

    status: str
    event_id: str | None = None
    lead_id: str | None = None
    full_refund: bool = False


def _str(value: Any) -> str | None:
    """A Stripe id: a non-empty string, or the ``id`` of an expanded object."""
    if isinstance(value, dict):
        value = value.get("id")
    return value if isinstance(value, str) and value else None


def _dict(value: Any) -> dict[str, Any]:
    return value if isinstance(value, dict) else {}


def _cents(value: Any) -> int | None:
    return value if isinstance(value, int) and not isinstance(value, bool) and value >= 0 else None


def _invoice_subscription(obj: dict[str, Any]) -> tuple[str | None, dict[str, Any]]:
    """An invoice's subscription id and that subscription's metadata, in the older (``subscription``,
    ``subscription_details``) and newer (``parent.subscription_details``) API shapes."""
    details = _dict(_dict(obj.get("parent")).get("subscription_details")) or _dict(obj.get("subscription_details"))
    return _str(details.get("subscription")) or _str(obj.get("subscription")), _dict(details.get("metadata"))


def _links(event_type: str, obj: dict[str, Any]) -> tuple[dict[str, str], dict[str, Any]]:
    """The ids (``LINK_KEYS``) this event's object carries, and the metadata that may name the lead."""
    meta = _dict(obj.get("metadata"))
    ids: dict[str, str | None] = {"payment_intent": _str(obj.get("payment_intent")),
                                  "customer": _str(obj.get("customer"))}
    if event_type in (RENEWAL_PAID, RENEWAL_FAILED):
        ids["subscription"], meta = _invoice_subscription(obj)
    elif event_type == SUBSCRIPTION_ENDED:
        ids["subscription"] = _str(obj.get("id"))
    return {k: v for k, v in ids.items() if v}, meta


async def _find_lead(session: AsyncSession, ids: dict[str, str], meta: dict[str, Any]) -> BusinessLead | None:
    named = meta.get("lead_id")
    if isinstance(named, str) and named:
        lead = await session.get(BusinessLead, named)
        if lead is not None:
            return lead
    for key in LINK_KEYS:
        value = ids.get(key)
        if value is None:
            continue
        rows = await session.execute(
            select(ConversionEvent.lead_id, ConversionEvent.payload)
            .where(ConversionEvent.kind.in_([ConversionKind.PAYMENT, ConversionKind.RENEWAL]),
                   ConversionEvent.payload[key].as_string() == value)
            .order_by(ConversionEvent.created_at.desc()).limit(1))
        for lead_id, payload in rows:
            data = payload if isinstance(payload, dict) else {}
            target = lead_id or data.get("test_for_lead")
            if isinstance(target, str) and target:
                return await session.get(BusinessLead, target)
    return None


def _amount_text(cents: int | None, currency: Any) -> str:
    if cents is None:
        return ""
    code = str(currency or "").upper()[:3]
    return f" {cents / 100:,.2f} {code}".rstrip() if code else f" {cents / 100:,.2f}"


def _record(event_type: str, obj: dict[str, Any]) -> tuple[ConversionKind, dict[str, Any]] | None:
    """The conversion kind and payload this event records, or None when the engine ignores it."""
    currency = str(obj.get("currency") or "").lower() or None
    if event_type in (RENEWAL_PAID, RENEWAL_FAILED):
        if obj.get("billing_reason") == FIRST_INVOICE:
            return None  # the checkout's own invoice: its payment (or failure) is the checkout's
        if event_type == RENEWAL_PAID:
            amount = _cents(obj.get("amount_paid"))
            if not amount:
                return None  # a zero invoice (trial, credit): no money moved
            return ConversionKind.RENEWAL, {"amount_total": amount, "currency": currency,
                                            "invoice": _str(obj.get("id")), "billing_reason": obj.get("billing_reason")}
        return ConversionKind.RENEWAL_FAILED, {"amount_total": _cents(obj.get("amount_due")), "currency": currency,
                                               "invoice": _str(obj.get("id")),
                                               "attempt_count": obj.get("attempt_count")}
    if event_type == SUBSCRIPTION_ENDED:
        return ConversionKind.SUBSCRIPTION_ENDED, {"status": obj.get("status")}
    if event_type == REFUNDED:
        refunded, total = _cents(obj.get("amount_refunded")), _cents(obj.get("amount"))
        if not refunded:
            return None
        return ConversionKind.REFUND, {"charge": _str(obj.get("id")), "amount_refunded": refunded,
                                       "charge_amount": total, "currency": currency,
                                       "full": bool(obj.get("refunded")) or (total is not None and refunded >= total)}
    # Disputes: amount at stake, and its status ("lost" when the money was taken back for good).
    return ConversionKind.DISPUTE, {"dispute": _str(obj.get("id")), "charge": _str(obj.get("charge")),
                                    "amount": _cents(obj.get("amount")), "currency": currency,
                                    "status": obj.get("status"), "reason": obj.get("reason"),
                                    "closed": event_type == DISPUTE_CLOSED}


async def _cancel_welcome(session: AsyncSession, lead_id: str, reason: str) -> int:
    result = await session.execute(
        update(OutreachMessage).where(
            OutreachMessage.lead_id == lead_id, OutreachMessage.variant == WELCOME_VARIANT,
            OutreachMessage.status.in_(guards.PENDING_STATUSES), OutreachMessage.sent_at.is_(None))
        .values(status=OutreachStatus.CANCELLED, error=reason[:500]).execution_options(synchronize_session=False))
    return int(getattr(result, "rowcount", 0) or 0)


def _alert(kind: ConversionKind, payload: dict[str, Any], who: str) -> Alert:
    """What the owner is told about a recorded event (``who`` names the business)."""
    currency = payload.get("currency")
    if kind == ConversionKind.RENEWAL:
        return Alert("payment", "Renewal paid",
                     f"{who} paid their monthly renewal{_amount_text(payload.get('amount_total'), currency)}.")
    if kind == ConversionKind.RENEWAL_FAILED:
        return Alert("payment", "Renewal payment failed",
                     f"{who}'s renewal{_amount_text(payload.get('amount_total'), currency)} could not be charged. "
                     "Stripe retries it automatically; you may want to ask them to update their card.")
    if kind == ConversionKind.SUBSCRIPTION_ENDED:
        return Alert("payment", "Subscription ended",
                     f"{who}'s monthly plan has ended, so no more renewals will be charged. Decide whether to keep "
                     "their website online.")
    if kind == ConversionKind.REFUND:
        amount = _amount_text(payload.get("amount_refunded"), currency)
        if payload.get("full"):
            return Alert("payment", "Payment refunded in full",
                         f"{who} was refunded in full{amount}. Their sale no longer counts as revenue, and an unsent "
                         "welcome email was cancelled. Don't build or keep their website unless you agree otherwise.")
        return Alert("payment", "Partial refund", f"{who} was refunded{amount} in total for one payment.")
    status = payload.get("status")
    amount = _amount_text(payload.get("amount"), currency)
    if not payload.get("closed"):
        return Alert("payment", "Chargeback opened",
                     f"{who} disputed a payment{amount} with their bank. Respond in Stripe before its deadline.")
    if status == "lost":
        return Alert("payment", "Chargeback lost",
                     f"The bank took back{amount} from {who}'s payment. It no longer counts as revenue.")
    return Alert("payment", "Chargeback closed", f"{who}'s dispute{amount} closed: {status or 'unknown outcome'}.")


async def apply_billing_event(session: AsyncSession, event: dict[str, Any], settings: Settings, *,
                              source: str = "stripe") -> BillingResult:
    """Record an authenticated Stripe billing event (see the module docstring) and alert the owner. Does not
    commit."""
    event_id, event_type = str(event["id"]), str(event.get("type") or "")
    if event_type not in BILLING_EVENTS:
        return BillingResult(status="ignored", event_id=event_id)
    obj = (event.get("data") or {}).get("object") or {}
    if not isinstance(obj, dict):
        raise ValueError("Stripe event has no data.object")
    recorded = _record(event_type, obj)
    if recorded is None:
        return BillingResult(status="ignored", event_id=event_id)
    kind, payload = recorded
    external_id = f"{source}:{event_id}"
    if await session.scalar(select(ConversionEvent.id).where(ConversionEvent.external_id == external_id)) is not None:
        return BillingResult(status="duplicate", event_id=event_id)
    ids, meta = _links(event_type, obj)
    lead = await _find_lead(session, ids, meta)
    livemode = event.get("livemode")
    if not isinstance(livemode, bool):
        raise ValueError("Stripe billing event requires an explicit boolean livemode")
    test_event = not livemode and lead is not None and lead.source != SELF_TEST_SOURCE
    payload.update({"type": event_type, "livemode": livemode, **ids})
    owner = None if lead is None or test_event else lead
    if test_event and lead is not None:
        payload["test_for_lead"] = lead.id
    try:
        async with session.begin_nested():
            session.add(ConversionEvent(lead_id=owner.id if owner else None,
                                        campaign_id=owner.campaign_id if owner else None, kind=kind, source=source,
                                        external_id=external_id, payload=payload))
    except IntegrityError:
        return BillingResult(status="duplicate", event_id=event_id)
    if lead is None:
        log.warning("stripe %s without a matching lead (recorded for review)", event_type)
        alert = _alert(kind, payload, "An unmatched customer")
        notify_after_commit(session, settings, Alert(alert.kind, alert.title, alert.message + " Check it in Stripe."))
        return BillingResult(status="unmatched", event_id=event_id)
    if test_event:
        log.warning("stripe test-mode %s for a real lead: recorded, lead unchanged", event_type)
        return BillingResult(status="test_event", event_id=event_id, lead_id=lead.id)
    full = kind == ConversionKind.REFUND and bool(payload.get("full")) or (
        kind == ConversionKind.DISPUTE and payload.get("closed") and payload.get("status") == "lost")
    if full:
        reason = "payment refunded" if kind == ConversionKind.REFUND else "chargeback lost"
        await _cancel_welcome(session, lead.id, reason)
        await cancel_order(session, lead.id, reason)
    notify_after_commit(session, settings, _alert(kind, payload, lead.name or "A customer"))
    status = {ConversionKind.RENEWAL: "renewal", ConversionKind.RENEWAL_FAILED: "renewal_failed",
              ConversionKind.SUBSCRIPTION_ENDED: "subscription_ended", ConversionKind.REFUND: "refunded",
              ConversionKind.DISPUTE: "dispute"}[kind]
    return BillingResult(status=status, event_id=event_id, lead_id=lead.id, full_refund=bool(full))


__all__ = ["BILLING_EVENTS", "BillingResult", "apply_billing_event"]
