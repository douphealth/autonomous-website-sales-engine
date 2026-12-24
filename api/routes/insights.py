"""Dashboard insights (read-only): ``GET /api/overview``, ``/api/activity``, ``/api/attention``, ``/api/leads``,
``/api/messages`` and ``/api/revenue``.

Every route needs the API token (or a loopback client without one) like the other ``/api`` routes. The queries live
in :mod:`wse.app.insights`; this module validates the query string and shapes the JSON. Register with
``app.include_router(insights.router)``.
"""
from __future__ import annotations

from datetime import datetime
from typing import Annotated, Any, Literal

from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel

from wse.app import insights as queries
from wse.app.pilot import pilot_report

from ..auth import require_api
from ..schemas import LeadOut, LeadSort, MessageOut
from ..serialize import absence_checks, lead_out, message_out, preview_urls
from . import SessionDep, StateDep

router = APIRouter(prefix="/api", dependencies=[Depends(require_api)], tags=["insights"])

Limit = Annotated[int, Query(ge=1, le=queries.MAX_PAGE)]
#: A dashboard that shows one long list loads it with one request instead of four.
LeadLimit = Annotated[int, Query(ge=1, le=4 * queries.MAX_PAGE)]
Offset = Annotated[int, Query(ge=0)]
ActivityKind = Literal["campaign_started", "campaign_completed", "campaign_failed", "lead_qualified", "preview_built",
                       "email_sent", "email_sent_dry_run", "reply", "payment", "opt_out", "call_outcome", "autopilot",
                       # Stripe billing after the sale (wse.app.outreach.billing).
                       "renewal", "renewal_failed", "subscription_ended", "refund", "chargeback"]
#: Every kind ``wse.app.insights.attention`` makes (tests/app/test_efficiency.py compares them). Regression:
#: "preview_viewed" was missing, so the whole list answered 500 once a business had opened its preview twice.
AttentionKind = Literal["reply", "new_customer", "duplicate_charge", "approval", "call", "preview_viewed",
                        "delivery_unknown", "campaign_failed", "setup"]
AttentionAction = Literal["open_lead", "open_campaign", "approve", "open_calls", "resolve_message", "open_setup",
                          "mark_delivered"]


# ------------------------------------------------------------------------------------------------ response models
class OverviewTotals(BaseModel):
    campaigns: int
    #: Campaigns created or running (not finished yet).
    campaigns_running: int
    leads: int
    #: Lead counts by *current* state.
    active_no_site: int
    #: Leads with a QA-passed preview website.
    previews: int
    #: Real pitches only; leads pitched in practice (DRY_RUN, nothing sent) are in ``pitched_dry_run``.
    pitched: int
    pitched_dry_run: int = 0
    replied: int
    closed: int
    disqualified: int
    emails_sent: int
    emails_sent_dry_run: int
    call_tasks_open: int
    #: Real payments only (Stripe test-mode payments are in ``test_revenue_cents``).
    revenue_cents: int
    currency: str
    cost_usd: float
    #: Stripe test-mode payments (not real money; never part of revenue or the series).
    test_payments: int = 0
    test_revenue_cents: int = 0


class OverviewFunnel(BaseModel):
    """Leads that ever reached each step (all campaigns)."""

    discovered: int
    active_no_site: int
    preview_built: int
    #: Real pitches; practice (DRY_RUN) pitches are counted apart, never in ``pitched`` or the rates.
    pitched: int
    replied: int
    closed: int
    pitched_dry_run: int = 0


class OverviewRates(BaseModel):
    """0-1, or null when the step before is still empty."""

    no_site_rate: float | None
    preview_rate: float | None
    reply_rate: float | None
    close_rate: float | None


class SeriesPoint(BaseModel):
    date: str
    discovered: int
    previews: int
    pitched: int
    replied: int
    paid: int
    revenue_cents: int
    cost_usd: float


class ProfessionRow(BaseModel):
    profession: str
    label: str
    leads: int
    previews: int
    pitched: int
    replied: int
    closed: int


class RegionRow(BaseModel):
    region_label: str
    leads: int
    previews: int
    pitched: int


class SpendTotalsOut(BaseModel):
    ledger_entries: int
    released_entries: int
    settled_usd: float
    reserved_usd: float
    unknown_usd: float
    counted_usd: float


class ProviderSpendRow(SpendTotalsOut):
    provider: str


class ProviderSpendOut(BaseModel):
    start_date: str
    end_date: str
    days_with_entries: int
    today: SpendTotalsOut
    period: SpendTotalsOut
    by_provider: list[ProviderSpendRow]


class OverviewOut(BaseModel):
    generated_at: datetime
    totals: OverviewTotals
    funnel: OverviewFunnel
    rates: OverviewRates
    series: list[SeriesPoint]
    provider_spend: ProviderSpendOut
    by_profession: list[ProfessionRow]
    by_region: list[RegionRow]


class ActivityItemOut(BaseModel):
    id: str
    at: datetime
    kind: ActivityKind
    title: str
    detail: str | None
    campaign_id: str | None
    lead_id: str | None


class ActivityPage(BaseModel):
    items: list[ActivityItemOut]
    #: Pass back as ``before`` for the next (older) page; null on the last page.
    next_before: datetime | None


class AttentionItemOut(BaseModel):
    id: str
    kind: AttentionKind
    priority: Literal["high", "normal"]
    title: str
    detail: str | None
    at: datetime | None
    campaign_id: str | None
    lead_id: str | None
    message_ids: list[str]
    action: AttentionAction


class AttentionOut(BaseModel):
    count: int
    items: list[AttentionItemOut]


class InsightLeadOut(LeadOut):
    campaign_id: str
    campaign_name: str | None
    profession: str
    profession_label: str


class InsightLeadPage(BaseModel):
    total: int
    items: list[InsightLeadOut]


class InsightMessageOut(MessageOut):
    campaign_id: str
    campaign_name: str | None


class InsightMessagePage(BaseModel):
    total: int
    items: list[InsightMessageOut]


class RevenueItem(BaseModel):
    at: datetime
    lead_id: str | None
    lead_name: str | None
    campaign_id: str | None
    #: Smallest currency unit (cents); null when the payment record has no amount.
    amount_cents: int | None
    currency: str
    source: str
    #: True when the payment came from Stripe test mode (not real money).
    test_mode: bool


class RevenueOut(BaseModel):
    #: Net real money in ``currency``: payments and renewals less refunds and lost chargebacks (payments in another
    #: currency are listed but not added; Stripe test-mode payments are listed with ``test_mode`` but only counted in
    #: the ``test_*`` fields).
    total_cents: int
    #: Payments and renewals before refunds and chargebacks.
    gross_cents: int = 0
    refunded_cents: int = 0
    chargeback_cents: int = 0
    renewal_count: int = 0
    renewal_cents: int = 0
    #: Monthly plans Stripe has not reported as ended, and their monthly recurring revenue.
    active_subscriptions: int = 0
    mrr_cents: int = 0
    #: Customers whose real money all went back (refunded in full or lost to chargebacks).
    refunded_customers: int = 0
    currency: str
    #: Real payments (test-mode payments excluded).
    paid_count: int
    #: Payments not counted anywhere: Stripe mode not stated, or an amount without a currency.
    unverified_payments: int = 0
    #: All live payment records with known amounts in the selected explicit currency.
    average_sale_cents: int | None = None
    average_sale_count: int = 0
    #: Stripe Checkout sessions started (those created with a Stripe test key are excluded).
    checkouts_started: int
    test_total_cents: int = 0
    test_paid_count: int = 0
    test_checkouts_started: int = 0
    items: list[RevenueItem]


# ------------------------------------------------------------------------------------------------ routes
def _bad_request(exc: ValueError) -> HTTPException:
    return HTTPException(422, str(exc))


@router.get("/overview", response_model=OverviewOut)
async def overview(session: SessionDep,
                   days: Annotated[int, Query(ge=1, le=queries.MAX_DAYS)] = 30) -> dict[str, Any]:
    """Totals, the cumulative funnel, conversion rates, a daily series of ``days`` UTC days and the top professions
    and regions, across every campaign."""
    return await queries.overview(session, days=days)


@router.get("/pilot-report")
async def pilot(session: SessionDep, campaign: Annotated[list[str] | None, Query()] = None) -> dict[str, Any]:
    """The supervised pilot's live funnel per channel with 95% intervals, owner time, spend and the stop rules
    (docs/PILOT_PLAN.md). Practice sends and test payments are never counted."""
    return await pilot_report(session, campaigns=campaign or [])


@router.get("/activity", response_model=ActivityPage)
async def activity(session: SessionDep, limit: Annotated[int, Query(ge=1, le=queries.MAX_ACTIVITY)] = 50,
                   before: datetime | None = None) -> dict[str, Any]:
    """What happened, newest first, in plain sentences. Page with ``before=<next_before>``."""
    return await queries.activity(session, limit=limit, before=before)


@router.get("/attention", response_model=AttentionOut)
async def attention(state: StateDep, session: SessionDep) -> dict[str, Any]:
    """What needs the owner now, high priority first."""
    return await queries.attention(session, state.settings)


@router.get("/leads", response_model=InsightLeadPage)
async def leads(state: StateDep, session: SessionDep, limit: LeadLimit = 50, offset: Offset = 0,
                sort: LeadSort = "commercial_score",
                lead_state: Annotated[str | None, Query(alias="state", max_length=500)] = None,
                q: Annotated[str | None, Query(max_length=200)] = None,
                profession: Annotated[str | None, Query(max_length=100)] = None,
                campaign_id: Annotated[str | None, Query(max_length=64)] = None) -> dict[str, Any]:
    """Leads across every campaign, with their campaign and profession."""
    try:
        states = queries.parse_states(lead_state)
    except ValueError as exc:
        raise _bad_request(exc) from None
    total, rows = await queries.leads_page(session, states=states, q=q, profession=profession,
                                           campaign_id=campaign_id or None, limit=limit, offset=offset, sort=sort)
    found = [lead for lead, _, _ in rows]
    urls = await preview_urls(session, found, state.settings)
    absence = await absence_checks(session, found)
    items = []
    for lead, campaign_name, campaign_profession in rows:
        key, label = queries.profession_info(campaign_profession)
        items.append({**lead_out(lead, urls.get(lead.id), absence[lead.id]), "campaign_id": lead.campaign_id,
                      "campaign_name": campaign_name, "profession": key, "profession_label": label})
    return {"total": total, "items": items}


@router.get("/messages", response_model=InsightMessagePage, tags=["messages"])
async def messages(session: SessionDep, limit: Limit = 50, offset: Offset = 0,
                   status: Annotated[str | None, Query(max_length=200)] = None,
                   channel: Annotated[str | None, Query(max_length=100)] = None,
                   campaign_id: Annotated[str | None, Query(max_length=64)] = None) -> dict[str, Any]:
    """Outreach messages and call tasks across every campaign, newest first."""
    try:
        statuses = queries.parse_statuses(status)
        channels = queries.parse_channels(channel)
    except ValueError as exc:
        raise _bad_request(exc) from None
    total, rows = await queries.messages_page(session, statuses=statuses, channels=channels,
                                              campaign_id=campaign_id or None, limit=limit, offset=offset)
    return {"total": total, "items": [{**message_out(message, lead_name), "campaign_id": message.campaign_id,
                                       "campaign_name": campaign_name}
                                      for message, lead_name, campaign_name in rows]}


@router.get("/revenue", response_model=RevenueOut)
async def revenue(session: SessionDep) -> dict[str, Any]:
    """Money received (from the recorded Stripe payments), newest payments first."""
    return await queries.revenue(session)


__all__ = ["router"]
