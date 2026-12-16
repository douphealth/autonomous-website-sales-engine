"""Read-only dashboard insights: overview, activity feed, attention list, cross-campaign leads and messages, revenue.

Everything here reads; nothing commits or writes. Counts are SQL aggregates (``GROUP BY`` on lead states, lead
transitions by day, messages by channel and status, conversion events by kind), so the cost does not grow with a
Python loop over every lead. Python only walks small sets: campaigns (for their discovery cost, kept in the
campaign's JSON), payments (amounts live in the stored Stripe payload) and the rows of one page.

The SQL works on SQLite and PostgreSQL. The one dialect-specific piece is :func:`utc_day` (the UTC calendar day of
a timestamp): ``substr(col, 1, 10)`` on SQLite, where :class:`~wse.app.models.UTCDateTime` stores normalized UTC
text, and ``to_char(col AT TIME ZONE 'UTC', 'YYYY-MM-DD')`` on PostgreSQL, whatever the session time zone is.

Meaning of the numbers (``overview``):

* ``totals`` is the board right now, across every campaign and all time: lead counts by *current* state (a lead that
  replied is counted under ``replied``, not ``pitched``), ``previews`` = leads with a QA-passed preview website,
  ``emails_sent`` = live emails sent, ``emails_sent_dry_run`` = practice emails (nothing left the machine),
  ``call_tasks_open`` = calls on the call list, ``revenue_cents`` = real payments in ``currency``, ``cost_usd`` = paid
  lookups (discovery plus verification), ``campaigns_running`` = campaigns created or running (not finished).
  ``test_payments`` / ``test_revenue_cents`` report Stripe test-mode payments (``livemode: false``) separately.

Stripe test-mode payments are not money: they never count toward revenue, paying customers, the ``paid`` series or
``checkouts_started`` (a checkout opened with a test key). They are reported in their own ``test_*`` fields, listed
with ``test_mode: true``, and named as test payments in the activity feed and the attention list.
* ``funnel`` is cumulative: leads that *ever* reached each state (``discovered`` = every lead).
* ``rates`` divide funnel steps: no_site = active_no_site/discovered, preview = preview_built/active_no_site,
  reply = replied/pitched, close = closed/pitched; ``None`` when the denominator is 0.
* ``series`` has exactly ``days`` UTC days ending today, oldest first, zero-filled. ``discovered`` counts new leads;
  ``previews``/``pitched``/``replied`` count leads that reached that state *for the first time* that day (a preview
  rebuild or a follow-up is not counted again); ``paid``/``revenue_cents`` count real payments; ``cost_usd`` adds the
  verification cost of the day and each campaign's discovery cost on the day it started.

Autopilot and after-sale integration (owned by other modules, imported lazily, optional; looked up in
:data:`HOOK_MODULES` order: ``wse.app.autopilot`` then ``wse.app.outreach.aftersale``): ``history_items(session, limit,
before)`` feeds activity items of kind ``autopilot``; ``delivered_lead_ids(session)`` hides delivered customers from
the attention list; ``autopilot_enabled(session)`` (or ``get_config``/``load_config`` returning something with
``enabled``, or else the stored ``system_state`` row ``autopilot``) limits the go-live ``setup`` item to an enabled
autopilot. A missing or failing hook is skipped (logged as its exception type only), never an error of these
endpoints.
"""
from __future__ import annotations

import hashlib
import importlib
import inspect
import logging
import re
from collections import Counter
from collections.abc import Awaitable, Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, date, datetime, time, timedelta
from typing import Any, Literal

from sqlalchemy import ColumnElement, String, and_, case, func, or_, select, true
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.ext.compiler import compiles
from sqlalchemy.sql.functions import FunctionElement

from wse import config as engine_config

from . import professions, spend
from .models import (
    BusinessLead,
    Campaign,
    CampaignStatus,
    Channel,
    ConversionEvent,
    ConversionKind,
    LeadTransition,
    OutreachMessage,
    OutreachStatus,
    PreviewSite,
    VerificationEvidence,
    utcnow,
)
from .outreach.orchestrator import DELIVERY_UNKNOWN
from .outreach.pitch import current_live_blockers, open_call_tasks
from .outreach.views import hot_leads
from .pipeline import RUN_KEY
from .selftest import is_self_test_limits, real_leads, test_lead_ids
from .settings import Settings
from .states import LeadState, ReasonCode

log = logging.getLogger("wse.app.insights")

MAX_DAYS = 365
MAX_ACTIVITY = 200
MAX_PAGE = 500
#: Newest payments listed by ``revenue`` (the totals cover all of them).
REVENUE_ITEMS = 200
#: Per-kind cap of attention items, and of message ids carried by one grouped item.
ATTENTION_PER_KIND = 50
ATTENTION_MESSAGE_IDS = 1000
#: A failed campaign stays on the attention list this long (it can be resumed; autopilot retries the pair later).
FAILED_CAMPAIGN_WINDOW = timedelta(days=7)
#: An unclear reply ("needs a look") on a lead still waiting for an answer stays on the list this long.
UNCLEAR_REPLY_WINDOW = timedelta(days=14)
#: Upper bound of items that share one exact timestamp at a page boundary (they are kept on one page).
TIE_CAP = 10_000
SNIPPET = 160
DEFAULT_CURRENCY = "USD"
LEAD_SORTS = ("commercial_score", "confidence_score", "name", "updated_at")
LeadSort = Literal["commercial_score", "confidence_score", "name", "updated_at"]

_S = LeadState
#: Funnel steps after discovery (cumulative, from LeadTransition).
FUNNEL_STAGES: Mapping[str, LeadState] = {
    "active_no_site": _S.ACTIVE_NO_SITE, "preview_built": _S.PREVIEW_BUILT, "pitched": _S.PITCHED,
    "replied": _S.REPLIED, "closed": _S.CLOSED}
#: Series columns counted as "first reached that day".
SERIES_STAGES: Mapping[LeadState, str] = {_S.PREVIEW_BUILT: "previews", _S.PITCHED: "pitched", _S.REPLIED: "replied"}
#: Per-profession / per-region cumulative columns.
PROFESSION_STAGES: Mapping[LeadState, str] = {_S.PREVIEW_BUILT: "previews", _S.PITCHED: "pitched",
                                              _S.REPLIED: "replied", _S.CLOSED: "closed"}
REGION_STAGES: Mapping[LeadState, str] = {_S.PREVIEW_BUILT: "previews", _S.PITCHED: "pitched"}
REPLY_LABELS: Mapping[str, str] = {"INTERESTED": "interested", "QUESTIONS": "has questions",
                                   "OTHER": "needs a look"}
_CURRENCY = re.compile(r"[A-Za-z]{3}")
_SPACES = re.compile(r"\s+")


# ------------------------------------------------------------------------------------------------ portable SQL
class UtcDay(FunctionElement[str]):
    """The UTC calendar day (``YYYY-MM-DD``) of a :class:`~wse.app.models.UTCDateTime` expression."""

    type = String()
    name = "utc_day"
    inherit_cache = True


def utc_day(column: Any) -> UtcDay:
    return UtcDay(column)


@compiles(UtcDay)
def _utc_day_generic(element: UtcDay, compiler: Any, **kw: Any) -> str:
    return f"CAST({compiler.process(element.clauses, **kw)} AS DATE)"


@compiles(UtcDay, "sqlite")
def _utc_day_sqlite(element: UtcDay, compiler: Any, **kw: Any) -> str:
    # UTCDateTime stores "YYYY-MM-DD HH:MM:SS.ffffff" in UTC on SQLite: the first ten characters are the day.
    return f"substr({compiler.process(element.clauses, **kw)}, 1, 10)"


@compiles(UtcDay, "postgresql")
def _utc_day_postgresql(element: UtcDay, compiler: Any, **kw: Any) -> str:
    # timestamptz AT TIME ZONE 'UTC' is the UTC wall time, independent of the session's TimeZone setting.
    return f"to_char(({compiler.process(element.clauses, **kw)}) AT TIME ZONE 'UTC', 'YYYY-MM-DD')"


def _add(series: Mapping[str, dict[str, Any]], raw_day: Any, column: str, amount: float) -> None:
    """Add ``amount`` to ``column`` of the series point of that day (days outside the window are ignored)."""
    key = _day_key(raw_day)
    if key is not None and key in series:
        series[key][column] += amount


def _day_key(value: Any) -> str | None:
    if isinstance(value, datetime):
        return value.astimezone(UTC).date().isoformat() if value.tzinfo else value.date().isoformat()
    if isinstance(value, date):
        return value.isoformat()
    if isinstance(value, str) and len(value) >= 10:
        return value[:10]
    return None


# ------------------------------------------------------------------------------------------------ small helpers
def aware(value: datetime | None) -> datetime | None:
    """``value`` as an aware UTC datetime (naive input is taken to be UTC)."""
    if value is None:
        return None
    return value.replace(tzinfo=UTC) if value.tzinfo is None else value.astimezone(UTC)


def _parse_at(value: Any) -> datetime | None:
    if isinstance(value, datetime):
        return aware(value)
    if isinstance(value, str) and value.strip():
        try:
            return aware(datetime.fromisoformat(value.strip().replace("Z", "+00:00")))
        except ValueError:
            return None
    return None


def rate(numerator: int, denominator: int) -> float | None:
    """``numerator / denominator`` in [0, 1] (4 decimals), or None when the denominator is 0."""
    if denominator <= 0:
        return None
    return round(min(1.0, max(0.0, numerator / denominator)), 4)


def profession_info(raw: str | None) -> tuple[str, str]:
    """(registry key, label) for a stored profession; an unknown value is its own key and label."""
    text = (raw or "").strip()
    prof = professions.PROFESSIONS.get(text) or (professions.resolve(text) if text else None)
    return (prof.key, prof.label) if prof else (text, text)


def _plural(raw: str | None) -> str:
    text = (raw or "").strip()
    prof = professions.PROFESSIONS.get(text) or (professions.resolve(text) if text else None)
    return prof.plural if prof else (text or "businesses")


def snippet(text: Any, limit: int = SNIPPET) -> str | None:
    if not isinstance(text, str):
        return None
    flat = _SPACES.sub(" ", text).strip()
    if not flat:
        return None
    return flat if len(flat) <= limit else flat[:limit - 3].rstrip() + "..."


def _count(n: int, one: str, many: str) -> str:
    return f"{n} {one if n == 1 else many}"


def money(cents: int | None, currency: str | None) -> str | None:
    """``"499.00 USD"`` (None when the amount is unknown)."""
    if cents is None:
        return None
    return f"{cents / 100:,.2f} {currency or DEFAULT_CURRENCY}"


def _item_id(*parts: Any) -> str:
    """A stable 32-hex id for a derived item (the same event always gets the same id)."""
    return hashlib.sha256(":".join(str(p) for p in parts).encode("utf-8")).hexdigest()[:32]


def _like(text: str) -> str:
    escaped = text.lower().replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
    return f"%{escaped}%"


def _name(name: str | None, fallback: str = "a business") -> str:
    return name.strip() if isinstance(name, str) and name.strip() else fallback


# ------------------------------------------------------------------------------------------------ payments
@dataclass(frozen=True)
class Payment:
    """A PAYMENT conversion with the amount read from its stored Stripe payload."""

    id: str
    at: datetime
    lead_id: str | None
    lead_name: str | None
    campaign_id: str | None
    amount_cents: int | None
    currency: str | None
    source: str
    #: True only when the payload says the event came from Stripe test mode.
    test_mode: bool
    #: ``live`` | ``test`` | ``manual`` | ``unknown`` (see :func:`payment_mode`).
    mode: str = "live"


def payment_mode(payload: Mapping[str, Any] | None) -> str:
    """Never assume: ``live``/``test`` only from Stripe's explicit ``livemode``; ``manual`` for a win the operator
    recorded by hand; anything else is ``unknown`` and counts neither as real money nor as test money."""
    data = payload or {}
    livemode = data.get("livemode")
    if livemode is True:
        return "live"
    if livemode is False:
        return "test"
    return "manual" if data.get("manual") is True else "unknown"


REAL_MODES = frozenset({"live", "manual"})


def payload_amount(payload: Mapping[str, Any] | None) -> int | None:
    """``amount_total`` in the smallest currency unit, or None when it is missing or not a whole amount."""
    value = (payload or {}).get("amount_total")
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value if value >= 0 else None
    if isinstance(value, float) and value.is_integer() and value >= 0:
        return int(value)
    if isinstance(value, str) and value.strip().isdigit():
        return int(value.strip())
    return None


def payload_currency(payload: Mapping[str, Any] | None) -> str | None:
    value = (payload or {}).get("currency")
    if isinstance(value, str) and _CURRENCY.fullmatch(value.strip()):
        return value.strip().upper()
    return None


def default_currency() -> str:
    """The offer currency of the engine's pricing table (``usd`` by default), upper-case."""
    try:
        value = engine_config.settings()["pricing"]["currency"]
    except Exception:  # an unreadable override file must not break the dashboard
        return DEFAULT_CURRENCY
    return value.strip().upper() if isinstance(value, str) and _CURRENCY.fullmatch(value.strip()) else DEFAULT_CURRENCY


async def payments(session: AsyncSession) -> list[Payment]:
    """Every PAYMENT conversion, newest first, with the lead's name (payments are few: one per customer)."""
    rows = await session.execute(
        select(ConversionEvent.id, ConversionEvent.created_at, ConversionEvent.lead_id, ConversionEvent.campaign_id,
               ConversionEvent.source, ConversionEvent.payload, BusinessLead.name)
        .outerjoin(BusinessLead, BusinessLead.id == ConversionEvent.lead_id)
        .where(ConversionEvent.kind == ConversionKind.PAYMENT)
        .order_by(ConversionEvent.created_at.desc(), ConversionEvent.id.desc()))
    out: list[Payment] = []
    for event_id, at, lead_id, campaign_id, source, payload, lead_name in rows:
        data = payload if isinstance(payload, Mapping) else {}
        out.append(Payment(id=event_id, at=at, lead_id=lead_id, lead_name=lead_name, campaign_id=campaign_id,
                           amount_cents=payload_amount(data), currency=payload_currency(data), source=str(source),
                           test_mode=data.get("livemode") is False, mode=payment_mode(data)))
    return out


def primary_currency(items: Iterable[Payment]) -> str:
    """The most frequent payment currency (ties: alphabetical), else the pricing currency."""
    counts = Counter(p.currency for p in items if p.currency)
    if not counts:
        return default_currency()
    return sorted(counts.items(), key=lambda kv: (-kv[1], kv[0]))[0][0]


def split_test(items: Sequence[Payment]) -> tuple[list[Payment], list[Payment]]:
    """``(real, test)``: Stripe test-mode payments apart from real money (order kept). Payments of unknown mode are
    in neither: see :func:`unverified`."""
    return [p for p in items if p.mode in REAL_MODES], [p for p in items if p.mode == "test"]


def unverified(items: Iterable[Payment]) -> list[Payment]:
    """Payments whose mode is unknown, or real ones with an amount but no currency: shown, never totalled."""
    return [p for p in items if p.mode == "unknown" or (
        p.mode in REAL_MODES and p.amount_cents is not None and not p.currency)]


def main_currency(items: Sequence[Payment]) -> str:
    """The currency totals are shown in: that of the real payments, else of the test payments, else pricing."""
    real, _ = split_test(items)
    return primary_currency(real or items)


def in_currency(payment: Payment, currency: str) -> bool:
    """Whether the payment counts toward a total in ``currency``. A payment without a currency counts in none."""
    return payment.amount_cents is not None and payment.currency == currency


def total_in(items: Iterable[Payment], currency: str) -> int:
    return sum(p.amount_cents or 0 for p in items if in_currency(p, currency))


#: Conversion kinds that move money after the sale (wse.app.outreach.billing).
MONEY_KINDS = (ConversionKind.PAYMENT, ConversionKind.RENEWAL, ConversionKind.REFUND, ConversionKind.DISPUTE)


@dataclass(frozen=True)
class MoneyMove:
    """Money in (a payment or renewal, ``cents`` > 0) or back out (a refund or lost chargeback, ``cents`` < 0)."""

    at: datetime
    lead_id: str | None
    cents: int
    currency: str | None
    #: True for anything that is not real money: Stripe test mode, or a mode that is not stated (``payment_mode``).
    test_mode: bool
    kind: str  # payment | renewal | refund | chargeback


async def money_moves(session: AsyncSession) -> list[MoneyMove]:
    """Every movement of money, oldest first. A refund event carries the charge's cumulative refunded amount, so
    each charge only subtracts what it adds above its largest earlier amount (a redelivered or late event subtracts
    nothing twice); a chargeback subtracts its amount once, when it is lost."""
    rows = await session.execute(
        select(ConversionEvent.id, ConversionEvent.created_at, ConversionEvent.lead_id, ConversionEvent.kind,
               ConversionEvent.payload)
        .where(ConversionEvent.kind.in_(list(MONEY_KINDS)))
        .order_by(ConversionEvent.created_at, ConversionEvent.id))
    refunded: dict[str, int] = {}
    lost: set[str] = set()
    out: list[MoneyMove] = []
    for event_id, at, lead_id, raw_kind, payload in rows:
        data = payload if isinstance(payload, Mapping) else {}
        kind, test = ConversionKind(raw_kind), payment_mode(data) not in REAL_MODES
        currency = payload_currency(data)
        if kind in (ConversionKind.PAYMENT, ConversionKind.RENEWAL):
            cents = payload_amount(data)
            if cents:
                out.append(MoneyMove(at, lead_id, cents, currency, test, kind.value.lower()))
        elif kind == ConversionKind.REFUND:
            total = payload_amount({"amount_total": data.get("amount_refunded")})
            key = str(data.get("charge") or event_id)
            if total and total > refunded.get(key, 0):
                out.append(MoneyMove(at, lead_id, -(total - refunded.get(key, 0)), currency, test, "refund"))
                refunded[key] = total
        elif data.get("closed") and data.get("status") == "lost":
            key = str(data.get("dispute") or event_id)
            cents = payload_amount({"amount_total": data.get("amount")})
            if cents and key not in lost:
                lost.add(key)
                out.append(MoneyMove(at, lead_id, -cents, currency, test, "chargeback"))
    return out


def net_in(moves: Iterable[MoneyMove], currency: str) -> int:
    return sum(m.cents for m in moves if m.currency == currency)


def refunded_leads(moves: Sequence[MoneyMove]) -> set[str]:
    """Customers whose real money all went back (refunded in full or lost to chargebacks)."""
    net: Counter[str] = Counter()
    paid: set[str] = set()
    for move in moves:
        if move.lead_id and not move.test_mode:
            net[move.lead_id] += move.cents
            if move.cents > 0:
                paid.add(move.lead_id)
    return {lead_id for lead_id in paid if net[lead_id] <= 0}


def over_collected(moves: Sequence[MoneyMove]) -> dict[str, tuple[int, str | None]]:
    """Customers who paid at checkout more than once and still hold the extra: lead id -> (extra cents, currency).
    The extra is what is left after refunds and lost chargebacks above the largest single checkout payment; it
    clears when the duplicate is refunded. Renewals are not checkout payments and never count."""
    paid: dict[str, list[int]] = {}
    back: Counter[str] = Counter()
    currency: dict[str, str | None] = {}
    for move in moves:
        if not move.lead_id or move.test_mode:
            continue
        if move.kind == "payment":
            paid.setdefault(move.lead_id, []).append(move.cents)
            currency.setdefault(move.lead_id, move.currency)
        elif move.cents < 0:
            back[move.lead_id] += move.cents
    out: dict[str, tuple[int, str | None]] = {}
    for lead_id, amounts in paid.items():
        extra = sum(amounts) + back[lead_id] - max(amounts)
        if len(amounts) > 1 and extra > 0:
            out[lead_id] = (extra, currency[lead_id])
    return out


async def subscriptions(session: AsyncSession) -> tuple[int, int, str | None]:
    """``(active subscriptions, monthly recurring revenue in cents, its currency)`` from real payments: a checkout that
    started a subscription counts until Stripe reports it ended. Its monthly price is the offer's, else its latest
    renewal's amount."""
    started: dict[str, tuple[int, str | None]] = {}
    ended: set[str] = set()
    renewed: dict[str, tuple[int, str | None]] = {}
    rows = await session.execute(
        select(ConversionEvent.kind, ConversionEvent.payload)
        .where(ConversionEvent.kind.in_([ConversionKind.PAYMENT, ConversionKind.RENEWAL,
                                         ConversionKind.SUBSCRIPTION_ENDED]))
        .order_by(ConversionEvent.created_at, ConversionEvent.id))
    try:
        offers = engine_config.settings()["pricing"]["offers"]
    except Exception:  # an unreadable override file must not break the dashboard
        offers = {}
    for raw_kind, payload in rows:
        data = payload if isinstance(payload, Mapping) else {}
        sub = data.get("subscription")
        if data.get("livemode") is False or not isinstance(sub, str) or not sub:
            continue
        kind = ConversionKind(raw_kind)
        if kind == ConversionKind.SUBSCRIPTION_ENDED:
            ended.add(sub)
        elif kind == ConversionKind.RENEWAL:
            renewed[sub] = (payload_amount(data) or 0, payload_currency(data))
        else:
            spec = offers.get(data.get("offer")) if isinstance(data.get("offer"), str) else None
            monthly = int(spec.get("monthly_cents") or 0) if isinstance(spec, Mapping) else 0
            started[sub] = (monthly, payload_currency(data))
    active = [sub for sub in started if sub not in ended]
    currencies = Counter(c for sub in active for c in (started[sub][1],) if c)
    currency = sorted(currencies.items(), key=lambda kv: (-kv[1], kv[0]))[0][0] if currencies else None
    mrr = 0
    for sub in active:
        cents, code = started[sub] if started[sub][0] else renewed.get(sub, (0, None))
        if (code or currency) == currency:
            mrr += cents
    return len(active), mrr, currency


def checkouts_stmt() -> Any:
    """``(checkouts started, of which with a Stripe test key)``; the mode is in the event's JSON payload."""
    test = case((ConversionEvent.payload["mode"].as_string() == "test", 1), else_=0)
    return (select(func.count(), func.coalesce(func.sum(test), 0)).select_from(ConversionEvent)
            .where(ConversionEvent.kind == ConversionKind.CHECKOUT_STARTED))


async def revenue(session: AsyncSession) -> dict[str, Any]:
    """Net revenue in the main currency (payments and renewals less refunds and lost chargebacks), monthly recurring
    revenue, payment and checkout counts, and the newest payments.

    Real money only: Stripe test-mode payments and checkouts are counted in the ``test_*`` fields instead."""
    paid = await payments(session)
    real, test = split_test(paid)
    currency = main_currency(paid)
    row = (await session.execute(checkouts_stmt())).first()
    checkouts, test_checkouts = (int(row[0] or 0), int(row[1] or 0)) if row is not None else (0, 0)
    moves = [m for m in await money_moves(session) if not m.test_mode]
    active, mrr, mrr_currency = await subscriptions(session)
    # The recent-items list is truncated for display. Average sale uses ALL live checkout
    # payments with an explicit matching currency and known amount, never an FX guess.
    amounts = [p.amount_cents for p in real if p.amount_cents is not None and p.currency == currency]
    return {
        # Net: payments and renewals, less refunds and lost chargebacks.
        "total_cents": net_in(moves, currency),
        "gross_cents": net_in([m for m in moves if m.cents > 0], currency),
        "refunded_cents": -net_in([m for m in moves if m.kind == "refund"], currency),
        "chargeback_cents": -net_in([m for m in moves if m.kind == "chargeback"], currency),
        "renewal_count": sum(1 for m in moves if m.kind == "renewal"),
        "renewal_cents": net_in([m for m in moves if m.kind == "renewal"], currency),
        "active_subscriptions": active,
        "mrr_cents": mrr if mrr_currency in (None, currency) else 0,
        "currency": currency,
        "paid_count": len(real),
        #: Payments that are not totalled: mode not stated by Stripe, or a real amount without a currency.
        "unverified_payments": len(unverified(paid)),
        "average_sale_cents": round(sum(amounts) / len(amounts)) if amounts else None,
        "average_sale_count": len(amounts),
        "refunded_customers": len(refunded_leads(moves)),
        "checkouts_started": checkouts - test_checkouts,
        "test_total_cents": total_in(test, currency),
        "test_paid_count": len(test),
        "test_checkouts_started": test_checkouts,
        "items": [{"at": p.at, "lead_id": p.lead_id, "lead_name": p.lead_name, "campaign_id": p.campaign_id,
                   "amount_cents": p.amount_cents, "currency": p.currency or currency, "source": p.source,
                   "test_mode": p.test_mode} for p in paid[:REVENUE_ITEMS]],
    }


# ------------------------------------------------------------------------------------------------ overview
def series_discovered_stmt(start: datetime) -> Any:
    day = utc_day(BusinessLead.created_at)
    return select(day, func.count()).where(BusinessLead.created_at >= start, real_leads()).group_by(day)


def real_pitch() -> ColumnElement[bool]:
    """Excludes practice pitches: a DRY_RUN send moves the lead to PITCHED (SENT_DRY_RUN) but nothing was sent,
    so it never counts as pitched in the funnel, the series or the rates (``pitched_dry_run`` counts them)."""
    return or_(LeadTransition.to_state != LeadState.PITCHED, LeadTransition.reason_code.is_(None),
               LeadTransition.reason_code != ReasonCode.SENT_DRY_RUN)


def practice_pitches_stmt() -> Any:
    """Leads that were ever practice-pitched (DRY_RUN)."""
    return select(func.count(func.distinct(LeadTransition.lead_id))).where(
        LeadTransition.to_state == LeadState.PITCHED, LeadTransition.reason_code == ReasonCode.SENT_DRY_RUN,
        LeadTransition.lead_id.not_in(test_lead_ids()))


def series_stages_stmt(start: datetime) -> Any:
    """Leads that reached a series stage for the first time, per UTC day and stage."""
    first = (select(LeadTransition.lead_id, LeadTransition.to_state,
                    func.min(LeadTransition.at).label("first_at"))
             .where(LeadTransition.to_state.in_(list(SERIES_STAGES)), LeadTransition.lead_id.not_in(test_lead_ids()),
                    real_pitch())
             .group_by(LeadTransition.lead_id, LeadTransition.to_state).subquery())
    day = utc_day(first.c.first_at)
    return (select(day, first.c.to_state, func.count()).where(first.c.first_at >= start)
            .group_by(day, first.c.to_state))


def series_cost_stmt(start: datetime) -> Any:
    day = utc_day(VerificationEvidence.created_at)
    return (select(day, func.coalesce(func.sum(VerificationEvidence.cost_usd), 0.0))
            .where(VerificationEvidence.created_at >= start).group_by(day))


def funnel_stmt() -> Any:
    return (select(LeadTransition.to_state, func.count(func.distinct(LeadTransition.lead_id)))
            .where(LeadTransition.to_state.in_(list(FUNNEL_STAGES.values())),
                   LeadTransition.lead_id.not_in(test_lead_ids()), real_pitch())
            .group_by(LeadTransition.to_state))


def _region_expr() -> ColumnElement[Any]:
    return func.coalesce(Campaign.region_label, Campaign.region_query)


def grouped_leads_stmt(key: Any) -> Any:
    return (select(key, func.count(BusinessLead.id)).join(BusinessLead, BusinessLead.campaign_id == Campaign.id)
            .where(real_leads()).group_by(key))


def grouped_stages_stmt(key: Any, stages: Iterable[LeadState]) -> Any:
    return (select(key, LeadTransition.to_state, func.count(func.distinct(LeadTransition.lead_id)))
            .select_from(LeadTransition)
            .join(BusinessLead, BusinessLead.id == LeadTransition.lead_id)
            .join(Campaign, Campaign.id == BusinessLead.campaign_id)
            .where(LeadTransition.to_state.in_(list(stages)), real_leads(), real_pitch())
            .group_by(key, LeadTransition.to_state))


def discovery_cost(limits: Any) -> float:
    """The discovery cost the pipeline keeps in a campaign's ``limits`` JSON (``_run.discovery.cost_usd``)."""
    run = limits.get(RUN_KEY) if isinstance(limits, Mapping) else None
    info = run.get("discovery") if isinstance(run, Mapping) else None
    if not isinstance(info, Mapping):
        return 0.0
    try:
        cost = float(info.get("cost_usd") or 0.0)
    except (TypeError, ValueError):
        return 0.0
    return cost if cost > 0 else 0.0


async def _by_profession(session: AsyncSession) -> list[dict[str, Any]]:
    rows: dict[str, dict[str, Any]] = {}

    def row(raw: str | None) -> dict[str, Any]:
        key, label = profession_info(raw)
        return rows.setdefault(key, {"profession": key, "label": label, "leads": 0, "previews": 0, "pitched": 0,
                                     "replied": 0, "closed": 0})

    for raw, count in await session.execute(grouped_leads_stmt(Campaign.profession)):
        row(raw)["leads"] += int(count)
    for raw, to_state, count in await session.execute(grouped_stages_stmt(Campaign.profession, PROFESSION_STAGES)):
        row(raw)[PROFESSION_STAGES[LeadState(to_state)]] += int(count)
    ranked = sorted(rows.values(), key=lambda r: (-r["leads"], -r["previews"], r["label"].lower(), r["profession"]))
    return [r for r in ranked if r["leads"] > 0][:10]


async def _by_region(session: AsyncSession) -> list[dict[str, Any]]:
    region = _region_expr()
    rows: dict[str, dict[str, Any]] = {}

    def row(label: str | None) -> dict[str, Any]:
        text = (label or "").strip() or "Unknown area"
        return rows.setdefault(text, {"region_label": text, "leads": 0, "previews": 0, "pitched": 0})

    for label, count in await session.execute(grouped_leads_stmt(region)):
        row(label)["leads"] += int(count)
    for label, to_state, count in await session.execute(grouped_stages_stmt(region, REGION_STAGES)):
        row(label)[REGION_STAGES[LeadState(to_state)]] += int(count)
    ranked = sorted(rows.values(), key=lambda r: (-r["leads"], -r["previews"], r["region_label"].lower()))
    return [r for r in ranked if r["leads"] > 0][:10]


async def overview(session: AsyncSession, *, days: int = 30, now: datetime | None = None) -> dict[str, Any]:
    """The dashboard home: totals, cumulative funnel, rates, a zero-filled daily series and top professions and
    regions (see the module docstring for what each number means)."""
    if not 1 <= days <= MAX_DAYS:
        raise ValueError(f"days must be between 1 and {MAX_DAYS}")
    now = aware(now) or utcnow()
    first_day = now.date() - timedelta(days=days - 1)
    start = datetime.combine(first_day, time.min, tzinfo=UTC)
    series: dict[str, dict[str, Any]] = {}
    for n in range(days):
        key = (first_day + timedelta(days=n)).isoformat()
        series[key] = {"date": key, "discovered": 0, "previews": 0, "pitched": 0, "replied": 0, "paid": 0,
                       "revenue_cents": 0, "cost_usd": 0.0}

    # Campaigns are few: statuses and discovery cost (kept in the campaign's JSON) in one pass.
    campaigns = 0
    running = 0
    cost_total = 0.0
    for status, created_at, started_at, limits in await session.execute(
            select(Campaign.status, Campaign.created_at, Campaign.started_at, Campaign.limits)):
        if is_self_test_limits(limits):  # the owner's self-test is not part of the business's numbers
            continue
        campaigns += 1
        if CampaignStatus(status) in (CampaignStatus.CREATED, CampaignStatus.RUNNING):
            running += 1
        cost = discovery_cost(limits)
        cost_total += cost
        if cost:
            _add(series, started_at or created_at, "cost_usd", cost)

    states: Counter[LeadState] = Counter()
    for state, count in await session.execute(
            select(BusinessLead.state, func.count()).where(real_leads()).group_by(BusinessLead.state)):
        states[LeadState(state)] += int(count)
    leads = sum(states.values())
    # Leads sitting at PITCHED only because of a practice send (nothing went out): not counted as pitched.
    practice_now = int(await session.scalar(select(func.count()).select_from(BusinessLead).where(
        real_leads(), BusinessLead.state == LeadState.PITCHED,
        BusinessLead.reason_code == ReasonCode.SENT_DRY_RUN)) or 0)

    previews = int(await session.scalar(select(func.count(func.distinct(PreviewSite.lead_id))).where(
        PreviewSite.qa_passed.is_(True), PreviewSite.lead_id.not_in(test_lead_ids()))) or 0)

    emails: Counter[OutreachStatus] = Counter()
    for status, count in await session.execute(
            select(OutreachMessage.status, func.count()).where(OutreachMessage.channel == Channel.EMAIL,
                                                               OutreachMessage.lead_id.not_in(test_lead_ids()))
            .group_by(OutreachMessage.status)):
        emails[OutreachStatus(status)] += int(count)
    call_tasks = int(await session.scalar(open_call_tasks()) or 0)

    cost_total += float(await session.scalar(
        select(func.coalesce(func.sum(VerificationEvidence.cost_usd), 0.0))) or 0.0)

    funnel = {"discovered": leads, **dict.fromkeys(FUNNEL_STAGES, 0)}
    stage_names = {state: name for name, state in FUNNEL_STAGES.items()}
    for to_state, count in await session.execute(funnel_stmt()):
        funnel[stage_names[LeadState(to_state)]] = int(count)
    funnel["pitched_dry_run"] = int(await session.scalar(practice_pitches_stmt()) or 0)

    for day, count in await session.execute(series_discovered_stmt(start)):
        _add(series, day, "discovered", int(count))
    for day, to_state, count in await session.execute(series_stages_stmt(start)):
        _add(series, day, SERIES_STAGES[LeadState(to_state)], int(count))
    for day, cost in await session.execute(series_cost_stmt(start)):
        _add(series, day, "cost_usd", float(cost or 0.0))

    paid = await payments(session)
    real, test = split_test(paid)
    currency = main_currency(paid)
    for payment in real:  # test-mode payments are not money: never in the series
        _add(series, payment.at, "paid", 1)
    moves = [m for m in await money_moves(session) if not m.test_mode]
    for move in moves:  # renewals add, refunds and lost chargebacks subtract, on the day they happened
        if move.currency == currency:
            _add(series, move.at, "revenue_cents", move.cents)
    for point in series.values():
        point["cost_usd"] = round(point["cost_usd"], 4)

    return {
        "generated_at": now,
        "totals": {
            "campaigns": campaigns, "campaigns_running": running, "leads": leads,
            "active_no_site": states[_S.ACTIVE_NO_SITE], "previews": previews,
            "pitched": states[_S.PITCHED] - practice_now, "pitched_dry_run": practice_now,
            "replied": states[_S.REPLIED], "closed": states[_S.CLOSED], "disqualified": states[_S.DISQUALIFIED],
            "emails_sent": emails[OutreachStatus.SENT], "emails_sent_dry_run": emails[OutreachStatus.SENT_DRY_RUN],
            "call_tasks_open": call_tasks,
            "revenue_cents": net_in(moves, currency),
            "currency": currency, "cost_usd": round(cost_total, 4),
            "test_payments": len(test), "test_revenue_cents": total_in(test, currency),
        },
        "funnel": funnel,
        "rates": {
            "no_site_rate": rate(funnel["active_no_site"], funnel["discovered"]),
            "preview_rate": rate(funnel["preview_built"], funnel["active_no_site"]),
            "reply_rate": rate(funnel["replied"], funnel["pitched"]),
            "close_rate": rate(funnel["closed"], funnel["pitched"]),
        },
        "series": list(series.values()),
        "provider_spend": await spend.ledger_summary(session, days=days, now=now),
        "by_profession": await _by_profession(session),
        "by_region": await _by_region(session),
    }


# ------------------------------------------------------------------------------------------------ autopilot hooks
#: Modules that may provide the optional hooks, first match wins (the after-sale helpers live in
#: ``wse.app.outreach.aftersale``; the autopilot module may re-export them).
HOOK_MODULES = ("wse.app.autopilot", "wse.app.outreach.aftersale")


def _hook_modules() -> list[Any]:
    modules: list[Any] = []
    for name in HOOK_MODULES:
        try:
            modules.append(importlib.import_module(name))
        except ImportError:
            continue
        except Exception as exc:  # a broken module must not take the dashboard down
            log.warning("insights hook module unavailable (%s)", type(exc).__name__)
    return modules


async def _autopilot_call(session: AsyncSession, name: str, *args: Any) -> tuple[bool, Any]:
    """``(True, result)`` from the first hook module's ``<name>(session, *args)`` (awaited when it is a coroutine),
    or ``(False, None)`` when no module has it or it fails (the failure is logged as its type only)."""
    function = next((f for f in (getattr(m, name, None) for m in _hook_modules()) if callable(f)), None)
    if function is None:
        return False, None
    try:
        result = function(session, *args)
        if inspect.isawaitable(result):
            result = await result
    except Exception as exc:
        log.warning("insights hook %s failed (%s)", name, type(exc).__name__)
        await session.rollback()  # read-only: only clears a failed transaction (PostgreSQL)
        return False, None
    return True, result


async def delivered_ids(session: AsyncSession) -> set[str]:
    """Leads the owner marked delivered (``delivered_lead_ids``; empty while no module provides it)."""
    found, result = await _autopilot_call(session, "delivered_lead_ids")
    if not found or result is None:
        return set()
    try:
        return {str(v) for v in result}
    except TypeError:
        return set()


def _enabled_flag(config: Any) -> bool | None:
    enabled = config.get("enabled") if isinstance(config, Mapping) else getattr(config, "enabled", None)
    return enabled if isinstance(enabled, bool) else None


async def autopilot_enabled(session: AsyncSession) -> bool | None:
    """Whether the autopilot is on: ``autopilot_enabled(session)``, else ``get_config``/``load_config`` (anything
    with ``enabled``), else the stored ``system_state`` row ``autopilot``; None when nothing says."""
    found, result = await _autopilot_call(session, "autopilot_enabled")
    if found and isinstance(result, bool):
        return result
    for name in ("get_config", "load_config"):
        found, result = await _autopilot_call(session, name)
        if found and _enabled_flag(result) is not None:
            return _enabled_flag(result)
    return await _stored_autopilot_flag(session)


async def _stored_autopilot_flag(session: AsyncSession) -> bool | None:
    from . import models

    table = getattr(models, "SystemState", None)
    if table is None:
        return None
    try:
        value = await session.scalar(select(table.value).where(table.key == "autopilot"))
    except Exception as exc:  # the table may not be migrated yet
        log.warning("autopilot state unreadable for insights (%s)", type(exc).__name__)
        await session.rollback()
        return None
    return _enabled_flag(value)


async def _autopilot_history(session: AsyncSession, limit: int, before: datetime | None) -> list[dict[str, Any]]:
    found, result = await _autopilot_call(session, "history_items", limit, before)
    if not found or not isinstance(result, Iterable):
        return []
    items: list[dict[str, Any]] = []
    for entry in result:
        fields = entry if isinstance(entry, Mapping) else {k: getattr(entry, k, None)
                                                            for k in ("at", "kind", "message", "campaign_id")}
        at = _parse_at(fields.get("at"))
        message = fields.get("message")
        if at is None or not isinstance(message, str) or not message.strip():
            continue
        if before is not None and at >= before:
            continue
        kind = str(fields.get("kind") or "")
        campaign_id = fields.get("campaign_id")
        items.append(_activity(
            "autopilot", at, message.strip()[:300], None, campaign_id if isinstance(campaign_id, str) else None, None,
            _item_id("autopilot", at.isoformat(), kind, message.strip(), campaign_id)))
    return items


# ------------------------------------------------------------------------------------------------ campaign failures
#: What the owner should do about a failed campaign. Resuming re-runs the same region, trade and limits, so it only
#: helps when the failure was passing (a source or the map service down, a database hiccup).
RESUME_ADVICE = "Open it to see what happened, then resume it."
NEW_AREA_ADVICE = "Start a new campaign with a city, county or ZIP code that exists."
SMALLER_AREA_ADVICE = "Start a new campaign with a smaller area, such as a city, county or ZIP code."
SOURCES_ADVICE = "Check that a source of business listings is switched on, then start a new campaign."
SETUP_ADVICE = "Start a new campaign with a listed trade; resuming this one would stop the same way."
RETRY_ADVICE = "Resume it later to try again."

# Matched against the stored error (``discovery failed: <Type>: <first line>``, see wse.app.pipeline._discover), most
# specific first. Region problems are permanent for that campaign: geocoding caches the miss.
_FAILURES: tuple[tuple[re.Pattern[str], str, str], ...] = (
    (re.compile(r"GeocodeUnavailable", re.I),
     "The map service did not answer, so the area{region} could not be looked up.", RETRY_ADVICE),
    (re.compile(r"every discovery source failed", re.I),
     "Every source of business listings failed to answer.", RETRY_ADVICE),
    (re.compile(r"RegionTooLarge|square degrees, above the maximum|region is too (?:big|large)", re.I),
     "The area{region} is too big to search in one campaign.", SMALLER_AREA_ADVICE),
    (re.compile(r"RegionNotFound|no geocoding result|region (?:could not be|was not|not) found", re.I),
     "The area{region} could not be found on the map.", NEW_AREA_ADVICE),
    (re.compile(r"GeocodeError|region text is empty|bbox (?:longitudes|latitudes)", re.I),
     "The area{region} could not be used for a search.", NEW_AREA_ADVICE),
    (re.compile(r"no discovery source is enabled", re.I),
     "No source of business listings was switched on for it.", SOURCES_ADVICE),
    (re.compile(r"^discovery failed: (?:ValueError|KeyError)\b"),
     "Its trade or limits could not be used.", SETUP_ADVICE),
)


def sentence(text: str) -> str:
    """``text`` ending with exactly one sentence mark (``"found."`` and ``"found"`` both give ``"found."``)."""
    flat = text.rstrip()
    return flat if flat.endswith((".", "!", "?")) else f"{flat.rstrip(':;,')}."


def campaign_failure(error: str | None, region: str | None) -> tuple[str | None, str]:
    """``(reason, advice)`` for a failed campaign, in plain words: a known failure (region not found or too big,
    no listing source, an unusable trade, a service that did not answer) gets a plain reason and the step that
    fixes it; anything else keeps the stored error as the reason and the advice to resume."""
    stored = snippet(error, 200)
    if stored:
        place = snippet(region, 80)
        for pattern, reason, advice in _FAILURES:
            if pattern.search(stored):
                return reason.format(region=f' "{place}"' if place else ""), advice
    return (sentence(stored) if stored else None), RESUME_ADVICE


# ------------------------------------------------------------------------------------------------ activity
ActivityItem = dict[str, Any]
Window = Callable[[Any], Any]
Source = Callable[[AsyncSession, Window, int | None], Awaitable[list[ActivityItem]]]


def _activity(kind: str, at: datetime, title: str, detail: str | None, campaign_id: str | None,
              lead_id: str | None, item_id: str) -> ActivityItem:
    return {"id": item_id, "at": at, "kind": kind, "title": title, "detail": detail, "campaign_id": campaign_id,
            "lead_id": lead_id}


async def _campaign_activity(session: AsyncSession, window: Window, limit: int | None) -> list[ActivityItem]:
    items: list[ActivityItem] = []
    specs: tuple[tuple[str, Any, Any], ...] = (
        ("campaign_started", Campaign.started_at, None),
        ("campaign_completed", Campaign.finished_at, Campaign.status == CampaignStatus.COMPLETED),
        ("campaign_failed", Campaign.finished_at, Campaign.status == CampaignStatus.FAILED),
    )
    for kind, column, extra in specs:
        stmt = (select(Campaign.id, Campaign.name, Campaign.region_label, Campaign.region_query, Campaign.profession,
                       Campaign.error, column)
                .where(column.is_not(None), window(column)))
        if extra is not None:
            stmt = stmt.where(extra)
        stmt = stmt.order_by(column.desc(), Campaign.id.desc())
        if limit is not None:
            stmt = stmt.limit(limit)
        for cid, name, region_label, region_query, profession, error, at in await session.execute(stmt):
            campaign = _name(name, "a campaign")
            area = (region_label or region_query or "").strip()
            if kind == "campaign_started":
                title = f"Campaign started: {campaign}"
                detail: str | None = f"Looking for {_plural(profession)} in {area}" if area else None
            elif kind == "campaign_completed":
                title, detail = f"Campaign finished: {campaign}", None
            else:
                title = f"Campaign stopped with a problem: {campaign}"
                detail = campaign_failure(error, region_query or region_label)[0]
            items.append(_activity(kind, at, title, detail, cid, None, _item_id(kind, cid)))
    return items


async def _transition_activity(session: AsyncSession, window: Window, limit: int | None) -> list[ActivityItem]:
    stmt = (select(LeadTransition.id, LeadTransition.at, LeadTransition.from_state, LeadTransition.to_state,
                   LeadTransition.reason_code, LeadTransition.lead_id, BusinessLead.name, BusinessLead.campaign_id)
            .join(BusinessLead, BusinessLead.id == LeadTransition.lead_id)
            .where(LeadTransition.to_state.in_([_S.ACTIVE_NO_SITE, _S.PREVIEW_BUILT]), window(LeadTransition.at))
            .order_by(LeadTransition.at.desc(), LeadTransition.id.desc()))
    if limit is not None:
        stmt = stmt.limit(limit)
    items: list[ActivityItem] = []
    for tid, at, from_state, to_state, reason, lead_id, name, campaign_id in await session.execute(stmt):
        business = _name(name)
        if LeadState(to_state) == _S.ACTIVE_NO_SITE:
            outdated = reason == ReasonCode.WEBSITE_OUTDATED
            kind = "lead_qualified"
            title = (f"Found a business with an outdated website: {business}" if outdated
                     else f"Found a business with no website: {business}")
            detail: str | None = ("A redesign preview will be built for them next." if outdated
                                  else "A preview website will be built for them next.")
        else:
            kind = "preview_built"
            rebuilt = from_state is not None and LeadState(from_state) == _S.PREVIEW_BUILT
            title = f"Preview website {'rebuilt' if rebuilt else 'built'} for {business}"
            detail = None
        items.append(_activity(kind, at, title, detail, campaign_id, lead_id, _item_id("transition", tid)))
    return items


async def _message_activity(session: AsyncSession, window: Window, limit: int | None) -> list[ActivityItem]:
    shown = or_(
        and_(OutreachMessage.channel == Channel.EMAIL,
             OutreachMessage.status.in_([OutreachStatus.SENT, OutreachStatus.SENT_DRY_RUN])),
        and_(OutreachMessage.channel == Channel.CALL, OutreachMessage.status == OutreachStatus.SENT))
    stmt = (select(OutreachMessage.id, OutreachMessage.sent_at, OutreachMessage.channel, OutreachMessage.status,
                   OutreachMessage.subject, OutreachMessage.lead_id, OutreachMessage.campaign_id, BusinessLead.name)
            .join(BusinessLead, BusinessLead.id == OutreachMessage.lead_id)
            .where(OutreachMessage.sent_at.is_not(None), shown, window(OutreachMessage.sent_at))
            .order_by(OutreachMessage.sent_at.desc(), OutreachMessage.id.desc()))
    if limit is not None:
        stmt = stmt.limit(limit)
    rows = (await session.execute(stmt)).all()
    # What a call led to is recorded as a conversion keyed by the task ("call:<id>:<outcome>").
    call_ids = [r[0] for r in rows if Channel(r[2]) == Channel.CALL]
    outcomes: dict[str, str] = {}
    if call_ids:
        keys = [f"call:{mid}:{outcome}" for mid in call_ids for outcome in ("interested", "do_not_contact")]
        for external_id in await session.scalars(
                select(ConversionEvent.external_id).where(ConversionEvent.external_id.in_(keys))):
            _, task_id, recorded = str(external_id).split(":", 2)
            outcomes[task_id] = recorded
    items: list[ActivityItem] = []
    for mid, at, channel, status, subject, lead_id, campaign_id, name in rows:
        if at is None:  # pragma: no cover - filtered in SQL
            continue
        business = _name(name)
        detail = snippet(subject, 200)
        if Channel(channel) == Channel.CALL:
            kind = "call_outcome"
            outcome = outcomes.get(mid)
            title = (f"Call with {business}: interested" if outcome == "interested"
                     else f"Call with {business}: asked not to be contacted" if outcome == "do_not_contact"
                     else f"Call with {business} recorded")
            detail = None
        elif OutreachStatus(status) == OutreachStatus.SENT:
            kind, title = "email_sent", f"Email sent to {business}"
        else:
            kind, title = "email_sent_dry_run", f"Practice email for {business} (dry run: nothing was sent)"
        items.append(_activity(kind, at, title, detail, campaign_id, lead_id, _item_id("message", mid, kind)))
    return items


async def _conversion_activity(session: AsyncSession, window: Window, limit: int | None) -> list[ActivityItem]:
    # Call results are shown by the call item itself, so call-sourced conversions are not repeated here.
    stmt = (select(ConversionEvent.id, ConversionEvent.created_at, ConversionEvent.kind, ConversionEvent.intent,
                   ConversionEvent.payload, ConversionEvent.lead_id, ConversionEvent.campaign_id, BusinessLead.name)
            .outerjoin(BusinessLead, BusinessLead.id == ConversionEvent.lead_id)
            .where(ConversionEvent.kind.in_([ConversionKind.REPLY, ConversionKind.PAYMENT, ConversionKind.OPT_OUT,
                                             *BILLING_ACTIVITY]),
                   ConversionEvent.source != "call", window(ConversionEvent.created_at))
            .order_by(ConversionEvent.created_at.desc(), ConversionEvent.id.desc()))
    if limit is not None:
        stmt = stmt.limit(limit)
    items: list[ActivityItem] = []
    for eid, at, kind, intent, payload, lead_id, campaign_id, name in await session.execute(stmt):
        data = payload if isinstance(payload, Mapping) else {}
        detail: str | None
        if ConversionKind(kind) == ConversionKind.REPLY:
            label = REPLY_LABELS.get(str(intent or "").upper(), "needs a look")
            who = _name(name, "an unknown sender")
            item_kind, title, detail = "reply", f"Reply from {who}: {label}", snippet(data.get("text"))
        elif ConversionKind(kind) == ConversionKind.PAYMENT:
            amount, currency = payload_amount(data), payload_currency(data)
            item_kind = "payment"
            payer = _name(name, "an unmatched customer")
            detail = money(amount, currency or default_currency())
            if data.get("livemode") is False:
                title = f"Test payment from {payer} (Stripe test mode)"
                detail = f"{detail}, not real money" if detail else "Not real money"
            else:
                title = f"Payment received from {payer}"
        elif ConversionKind(kind) in BILLING_ACTIVITY:
            item_kind, title, detail = _billing_activity(ConversionKind(kind), data,
                                                         _name(name, "an unmatched customer"))
        else:
            item_kind = "opt_out"
            title = f"{_name(name, 'Someone')} asked not to be contacted again"
            detail = None
        items.append(_activity(item_kind, at, title, detail, campaign_id, lead_id, _item_id("conversion", eid)))
    return items


BILLING_ACTIVITY = (ConversionKind.RENEWAL, ConversionKind.RENEWAL_FAILED, ConversionKind.SUBSCRIPTION_ENDED,
                    ConversionKind.REFUND, ConversionKind.DISPUTE)


def _billing_activity(kind: ConversionKind, data: Mapping[str, Any], who: str) -> tuple[str, str, str | None]:
    """``(item kind, title, detail)`` for a billing event after the sale (wse.app.outreach.billing)."""
    currency = payload_currency(data) or default_currency()
    test = data.get("livemode") is False
    note = "Stripe test mode, not real money" if test else None
    if kind == ConversionKind.RENEWAL:
        return "renewal", f"Renewal paid by {who}", money(payload_amount(data), currency) or note
    if kind == ConversionKind.RENEWAL_FAILED:
        return "renewal_failed", f"Renewal payment failed for {who}", "Stripe retries it automatically"
    if kind == ConversionKind.SUBSCRIPTION_ENDED:
        return "subscription_ended", f"Monthly plan ended for {who}", note
    if kind == ConversionKind.REFUND:
        amount = money(payload_amount({"amount_total": data.get("amount_refunded")}), currency)
        title = f"{'Full' if data.get('full') else 'Partial'} refund for {who}"
        return "refund", title, (f"{amount} refunded in total" if amount else None) if not test else note
    amount = money(payload_amount({"amount_total": data.get("amount")}), currency)
    if not data.get("closed"):
        return "chargeback", f"Chargeback opened by {who}", amount or note
    outcome = "lost" if data.get("status") == "lost" else str(data.get("status") or "closed")
    return "chargeback", f"Chargeback {outcome} for {who}", amount or note


SOURCES: tuple[Source, ...] = (_campaign_activity, _transition_activity, _message_activity, _conversion_activity)


def _newest_first(items: Iterable[ActivityItem]) -> list[ActivityItem]:
    return sorted(items, key=lambda i: (i["at"], i["id"]), reverse=True)


async def _label_self_test(session: AsyncSession, items: list[ActivityItem]) -> list[ActivityItem]:
    """Say which lines are the owner's self-test, so they are never read as real businesses. Campaign lines already
    carry it through the self-test campaign's name."""
    lead_ids = {item["lead_id"] for item in items if item["lead_id"]}
    if not lead_ids:
        return items
    test_ids = set(await session.scalars(test_lead_ids())) & lead_ids
    for item in items:
        if item["lead_id"] in test_ids:
            item["title"] = f"Self-test: {item['title']}"
    return items


async def activity(session: AsyncSession, *, limit: int = 50, before: datetime | None = None) -> dict[str, Any]:
    """Recent events, newest first. Pass ``next_before`` back as ``before`` for the next page.

    The cursor is the timestamp of the page's last item: every item sharing that exact timestamp is kept on the same
    page (so a page can hold a few more than ``limit`` items), which makes the pages stable, with no gaps and no
    repeats, even when a batch of events shares one instant."""
    if not 1 <= limit <= MAX_ACTIVITY:
        raise ValueError(f"limit must be between 1 and {MAX_ACTIVITY}")
    before = aware(before)

    def page_window(column: Any) -> Any:
        return column < before if before is not None else true()

    batches = [await source(session, page_window, limit) for source in SOURCES]
    batches.append(await _autopilot_history(session, limit, before))
    candidates = _newest_first(item for batch in batches for item in batch)
    truncated = any(len(batch) >= limit for batch in batches)
    if not candidates:
        return {"items": [], "next_before": None}
    if len(candidates) <= limit and not truncated:
        return {"items": await _label_self_test(session, candidates), "next_before": None}
    page = candidates[:limit]
    boundary: datetime = page[-1]["at"]

    def tie_window(column: Any) -> Any:
        return column == boundary

    seen = {item["id"] for item in page}
    ties = [item for source in SOURCES for item in await source(session, tie_window, TIE_CAP)]
    ties += [item for item in await _autopilot_history(session, TIE_CAP, boundary + timedelta(microseconds=1))
             if item["at"] == boundary]
    for item in ties:
        if item["id"] not in seen:
            seen.add(item["id"])
            page.append(item)
    return {"items": await _label_self_test(session, _newest_first(page)), "next_before": boundary}


# ------------------------------------------------------------------------------------------------ attention
AttentionItem = dict[str, Any]


def _attention(item_id: str, kind: str, priority: str, title: str, detail: str | None, at: datetime | None,
               action: str, *, campaign_id: str | None = None, lead_id: str | None = None,
               message_ids: Sequence[str] = ()) -> AttentionItem:
    return {"id": item_id, "kind": kind, "priority": priority, "title": title, "detail": detail, "at": at,
            "campaign_id": campaign_id, "lead_id": lead_id, "message_ids": list(message_ids), "action": action}


async def _reply_attention(session: AsyncSession, now: datetime) -> list[AttentionItem]:
    """Leads waiting for the owner's answer (REPLIED: interested or with questions), and recent unclear replies on
    leads still waiting for an answer of their own."""
    items: list[AttentionItem] = []
    leads = (await session.execute(
        select(BusinessLead.id, BusinessLead.name, BusinessLead.campaign_id, BusinessLead.state_changed_at)
        .where(BusinessLead.state == _S.REPLIED)
        .order_by(BusinessLead.state_changed_at.desc(), BusinessLead.id).limit(ATTENTION_PER_KIND))).all()
    latest: dict[str, tuple[datetime, str | None, Mapping[str, Any]]] = {}
    if leads:
        for lead_id, at, intent, payload in await session.execute(
                select(ConversionEvent.lead_id, ConversionEvent.created_at, ConversionEvent.intent,
                       ConversionEvent.payload)
                .where(ConversionEvent.lead_id.in_([r[0] for r in leads]),
                       ConversionEvent.kind.in_([ConversionKind.REPLY, ConversionKind.INTENT]))
                .order_by(ConversionEvent.created_at.desc(), ConversionEvent.id.desc())):
            if lead_id not in latest:
                latest[lead_id] = (at, intent, payload if isinstance(payload, Mapping) else {})
    for lead_id, name, campaign_id, changed_at in leads:
        business = _name(name)
        at, intent, payload = latest.get(lead_id, (changed_at, None, {}))
        said = snippet(payload.get("text"))
        if str(intent or "").upper() == "QUESTIONS":
            title, guidance = f"Reply from {business}: has questions", "Answer their questions"
        else:
            title, guidance = f"Reply from {business}: interested", "Get back to them"
        detail = f'{guidance}. They wrote: "{said}"' if said else f"{guidance} soon while they are interested."
        items.append(_attention(f"reply:{lead_id}", "reply", "high", title, detail, at, "open_lead",
                                campaign_id=campaign_id, lead_id=lead_id))
    unclear = await session.execute(
        select(ConversionEvent.id, ConversionEvent.created_at, ConversionEvent.payload, ConversionEvent.lead_id,
               BusinessLead.campaign_id, BusinessLead.name)
        .join(BusinessLead, BusinessLead.id == ConversionEvent.lead_id)
        .where(ConversionEvent.kind == ConversionKind.REPLY, ConversionEvent.intent == "OTHER",
               ConversionEvent.created_at >= now - UNCLEAR_REPLY_WINDOW, BusinessLead.state == _S.PITCHED)
        .order_by(ConversionEvent.created_at.desc(), ConversionEvent.id.desc()).limit(ATTENTION_PER_KIND))
    unclear_leads: set[str] = set()
    for eid, at, payload, lead_id, campaign_id, name in unclear:
        if lead_id in unclear_leads:
            continue  # newest first: one item per lead
        unclear_leads.add(lead_id)
        said = snippet(payload.get("text") if isinstance(payload, Mapping) else None)
        detail = (f'Read it and decide what to do. They wrote: "{said}"' if said
                  else "Read it and decide what to do.")
        items.append(_attention(f"reply:{eid}", "reply", "high", f"Reply from {_name(name)}: needs a look", detail,
                                at, "open_lead", campaign_id=campaign_id, lead_id=lead_id))
    return items


async def _customer_attention(session: AsyncSession) -> list[AttentionItem]:
    """Paying customers whose website is not marked delivered yet. A lead whose payments were all Stripe test-mode
    payments is listed as a test (no money arrived), so the owner can try the after-sale flow and clear it."""
    # A customer refunded in full (or who won a chargeback) has nothing left to deliver.
    moves = await money_moves(session)  # read once: refunds, and duplicate charges below
    delivered = await delivered_ids(session) | refunded_leads(moves)
    paid = await payments(session)
    currency = main_currency(paid)
    newest: dict[str, Payment] = {}
    for payment in sorted(paid, key=lambda p: p.test_mode):  # stable: real payments first, newest first within
        if payment.lead_id and payment.lead_id not in delivered and payment.lead_id not in newest:
            newest[payment.lead_id] = payment
    ordered = sorted(newest.items(), key=lambda kv: (kv[1].at, kv[1].id), reverse=True)
    items: list[AttentionItem] = []
    latest = {p.lead_id: p for p in sorted(paid, key=lambda p: (p.at, p.id)) if p.lead_id and not p.test_mode}
    for lead_id, (extra, cur) in sorted(over_collected(moves).items()):
        last = latest.get(lead_id)
        if last is None:
            continue
        items.append(_attention(
            f"duplicate_charge:{lead_id}", "duplicate_charge", "high",
            f"Possible duplicate payment from {_name(last.lead_name)}: refund {money(extra, cur or currency)}",
            "They paid more than once. Unless they meant to buy twice, refund the extra payment in Stripe; this "
            "clears when the refund arrives.", last.at, "open_lead", campaign_id=last.campaign_id,
            lead_id=lead_id))
    for lead_id, payment in ordered[:ATTENTION_PER_KIND]:
        business = _name(payment.lead_name)
        amount = money(payment.amount_cents, payment.currency or currency)
        if payment.test_mode:
            title = f"Test payment from {business}: no money was received"
            detail = (f"Stripe test mode{f' ({amount})' if amount else ''}. If you were trying out payments, mark it "
                      "delivered to clear it.")
        else:
            title = f"New customer: deliver the website for {business}"
            detail = (f"{f'Paid {amount}' if amount else 'Payment received'}. Build and hand over their website, "
                      "then mark it delivered.")
        items.append(_attention(f"new_customer:{lead_id}", "new_customer", "high", title, detail, payment.at,
                                "mark_delivered", campaign_id=payment.campaign_id, lead_id=lead_id))
    return items


async def _campaign_names(session: AsyncSession, ids: Iterable[str]) -> dict[str, str]:
    wanted = sorted(set(ids))
    if not wanted:
        return {}
    rows = await session.execute(select(Campaign.id, Campaign.name).where(Campaign.id.in_(wanted)))
    return {cid: name for cid, name in rows}


async def _approval_attention(session: AsyncSession) -> list[AttentionItem]:
    waiting = (OutreachMessage.status == OutreachStatus.QUEUED, OutreachMessage.channel == Channel.EMAIL)
    groups = (await session.execute(
        select(OutreachMessage.campaign_id, func.count(), func.min(OutreachMessage.created_at),
               func.sum(case((OutreachMessage.dry_run.is_(True), 1), else_=0)))
        .where(*waiting).group_by(OutreachMessage.campaign_id))).all()
    if not groups:
        return []
    shown = sorted(groups, key=lambda g: (-int(g[1]), g[0]))[:ATTENTION_PER_KIND]
    ids: dict[str, list[str]] = {}
    for cid, *_ in shown:  # the oldest few of each listed campaign only, not every queued email
        ids[cid] = list(await session.scalars(
            select(OutreachMessage.id).where(*waiting, OutreachMessage.campaign_id == cid)
            .order_by(OutreachMessage.created_at, OutreachMessage.id).limit(ATTENTION_MESSAGE_IDS)))
    names = await _campaign_names(session, (g[0] for g in shown))
    items: list[AttentionItem] = []
    for cid, count, oldest, dry in shown:
        total = int(count)
        practice = int(dry or 0) == total
        verb = "is" if total == 1 else "are"
        title = f"{_count(total, 'email', 'emails')} {verb} waiting for your approval"
        campaign = _name(names.get(cid), "a campaign")
        detail = (f"{campaign}. These are practice emails (dry run): approving them sends nothing." if practice
                  else f"{campaign}. Read them, then approve to send them.")
        items.append(_attention(f"approval:{cid}", "approval", "normal", title, detail, oldest, "approve",
                                campaign_id=cid, message_ids=ids.get(cid, [])))
    return items


async def _call_attention(session: AsyncSession, now: datetime) -> list[AttentionItem]:
    """Live call tasks that are due (a dry-run rehearsal task is not worked, so it is not listed)."""
    due = (OutreachMessage.dry_run.is_(False),
           or_(OutreachMessage.scheduled_at.is_(None), OutreachMessage.scheduled_at <= now))
    groups = (await session.execute(
        open_call_tasks().with_only_columns(OutreachMessage.campaign_id, func.count(),
                                            func.min(OutreachMessage.created_at))
        .where(*due).group_by(OutreachMessage.campaign_id))).all()
    if not groups:
        return []
    shown = sorted(groups, key=lambda g: (-int(g[1]), g[0]))[:ATTENTION_PER_KIND]
    ids: dict[str, list[str]] = {}
    for cid, *_ in shown:  # the oldest few of each listed campaign only, not every open task
        ids[cid] = list(await session.scalars(
            open_call_tasks().with_only_columns(OutreachMessage.id).where(*due, OutreachMessage.campaign_id == cid)
            .order_by(OutreachMessage.created_at, OutreachMessage.id).limit(ATTENTION_MESSAGE_IDS)))
    names = await _campaign_names(session, (g[0] for g in shown))
    items: list[AttentionItem] = []
    for cid, count, oldest in shown:
        total = int(count)
        title = f"{_count(total, 'business', 'businesses')} to call"
        detail = (f"{_name(names.get(cid), 'a campaign')}. They have a phone number but no email: call them, "
                  "then record how it went.")
        items.append(_attention(f"call:{cid}", "call", "normal", title, detail, oldest, "open_calls",
                                campaign_id=cid, message_ids=ids.get(cid, [])))
    return items


async def _view_attention(session: AsyncSession) -> list[AttentionItem]:
    """Pitched businesses that opened their preview in two or more different hours and have not replied: call now."""
    items: list[AttentionItem] = []
    for lead_id, name, campaign_id, hours, latest in await hot_leads(session, limit=ATTENTION_PER_KIND):
        items.append(_attention(f"view:{lead_id}", "preview_viewed", "high",
                                f"{_name(name)} opened their preview {hours} times: call now",
                                "A person opened it in different hours (bots and link scanners are not counted). "
                                "Call while it is fresh, then record how it went.", aware(latest), "open_lead",
                                campaign_id=campaign_id, lead_id=lead_id))
    return items


async def _delivery_attention(session: AsyncSession) -> list[AttentionItem]:
    rows = await session.execute(
        select(OutreachMessage.id, OutreachMessage.lead_id, OutreachMessage.campaign_id, OutreachMessage.sent_at,
               OutreachMessage.created_at, BusinessLead.name)
        .join(BusinessLead, BusinessLead.id == OutreachMessage.lead_id)
        .where(OutreachMessage.status == OutreachStatus.FAILED, OutreachMessage.error.like(DELIVERY_UNKNOWN + "%"))
        .order_by(OutreachMessage.created_at.desc(), OutreachMessage.id).limit(ATTENTION_PER_KIND))
    items: list[AttentionItem] = []
    for mid, lead_id, cid, sent_at, created_at, name in rows:
        detail = ("The email service did not confirm it. Check your sending account, then mark it delivered or not "
                  "delivered (not delivered puts it back in the queue).")
        items.append(_attention(f"delivery_unknown:{mid}", "delivery_unknown", "high",
                                f"Check whether the email to {_name(name)} was delivered", detail,
                                sent_at or created_at, "resolve_message", campaign_id=cid, lead_id=lead_id,
                                message_ids=[mid]))
    return items


async def _failed_campaign_attention(session: AsyncSession, now: datetime) -> list[AttentionItem]:
    ended = func.coalesce(Campaign.finished_at, Campaign.updated_at)
    rows = await session.execute(
        select(Campaign.id, Campaign.name, Campaign.error, Campaign.region_query, Campaign.region_label, ended)
        .where(Campaign.status == CampaignStatus.FAILED, ended >= now - FAILED_CAMPAIGN_WINDOW)
        .order_by(ended.desc(), Campaign.id).limit(ATTENTION_PER_KIND))
    items: list[AttentionItem] = []
    for cid, name, error, region_query, region_label, at in rows:
        reason, advice = campaign_failure(error, region_query or region_label)
        detail = f"{reason} {advice}" if reason else advice
        items.append(_attention(f"campaign_failed:{cid}", "campaign_failed", "high",
                                f"Campaign stopped with a problem: {_name(name, 'a campaign')}", detail,
                                aware(at) if isinstance(at, datetime) else _parse_at(at), "open_campaign",
                                campaign_id=cid))
    return items


async def _setup_attention(session: AsyncSession, settings: Settings, now: datetime) -> list[AttentionItem]:
    """One short item when the owner switched to live (DRY_RUN off) but going live is blocked, and the autopilot is
    on (or the autopilot module does not say)."""
    if settings.dry_run:
        return []
    blockers = await current_live_blockers(session, settings)
    if not blockers or await autopilot_enabled(session) is False:
        return []
    shown = "; ".join(blockers[:3])
    more = len(blockers) - 3
    detail = f"{shown}{f'; and {more} more' if more > 0 else ''}. Until then, outreach runs as a dry run."
    return [_attention("setup:go_live", "setup", "normal", "Finish setup to go live", detail, now, "open_setup")]


async def attention(session: AsyncSession, settings: Settings, *, now: datetime | None = None) -> dict[str, Any]:
    """What needs the owner now: high priority first (replies, new customers, unknown deliveries, failed campaigns),
    then approvals, calls and setup; newest first within a priority."""
    now = aware(now) or utcnow()
    items: list[AttentionItem] = []
    items += await _reply_attention(session, now)
    items += await _customer_attention(session)
    items += await _delivery_attention(session)
    items += await _failed_campaign_attention(session, now)
    items += await _approval_attention(session)
    items += await _call_attention(session, now)
    items += await _view_attention(session)
    items += await _setup_attention(session, settings, now)
    epoch = datetime.min.replace(tzinfo=UTC)
    items.sort(key=lambda i: (i["at"] or epoch, i["id"]), reverse=True)
    items.sort(key=lambda i: 0 if i["priority"] == "high" else 1)  # stable: newest first within a priority
    return {"count": len(items), "items": items}


# ------------------------------------------------------------------------------------------------ cross-campaign lists
def parse_states(raw: str | None) -> list[LeadState] | None:
    """``"pitched,replied"`` -> states (any case); ValueError names the allowed values."""
    if not raw or not raw.strip():
        return None
    try:
        return [LeadState(part.strip().upper()) for part in raw.split(",") if part.strip()]
    except ValueError:
        raise ValueError(f"state must be one or more of {', '.join(s.value for s in LeadState)}") from None


def parse_statuses(raw: str | None) -> list[OutreachStatus] | None:
    if not raw or not raw.strip():
        return None
    try:
        return [OutreachStatus(part.strip().upper()) for part in raw.split(",") if part.strip()]
    except ValueError:
        raise ValueError(f"status must be one or more of {', '.join(s.value for s in OutreachStatus)}") from None


def parse_channels(raw: str | None) -> list[Channel] | None:
    if not raw or not raw.strip():
        return None
    try:
        return [Channel(part.strip().lower()) for part in raw.split(",") if part.strip()]
    except ValueError:
        raise ValueError(f"channel must be one or more of {', '.join(c.value for c in Channel)}") from None


def profession_values(raw: str | None) -> list[str] | None:
    """Stored profession values that match a filter (the text as given and its registry key)."""
    text = (raw or "").strip()
    if not text:
        return None
    key, _ = profession_info(text)
    return sorted({text, text.lower(), key})


def _lead_order(sort: str) -> list[Any]:
    if sort == "name":
        return [func.lower(BusinessLead.name), BusinessLead.id]
    if sort == "updated_at":
        return [BusinessLead.updated_at.desc(), BusinessLead.id]
    if sort == "confidence_score":
        return [BusinessLead.confidence_score.desc().nulls_last(), BusinessLead.commercial_score.desc().nulls_last(),
                BusinessLead.id]
    if sort == "commercial_score":
        return [BusinessLead.commercial_score.desc().nulls_last(), BusinessLead.confidence_score.desc().nulls_last(),
                BusinessLead.id]
    raise ValueError(f"sort must be one of {', '.join(LEAD_SORTS)}")


async def leads_page(session: AsyncSession, *, states: Sequence[LeadState] | None = None, q: str | None = None,
                     profession: str | None = None, campaign_id: str | None = None, limit: int = 50, offset: int = 0,
                     sort: str = "commercial_score") -> tuple[int, list[tuple[BusinessLead, str, str]]]:
    """Leads across every campaign: (total, [(lead, campaign name, campaign profession)])."""
    order = _lead_order(sort)
    filters: list[Any] = []
    if states:
        filters.append(BusinessLead.state.in_(list(states)))
    if q and q.strip():
        pattern = _like(q.strip()[:200])
        filters.append(or_(*(func.lower(column).like(pattern, escape="\\") for column in (
            BusinessLead.name, BusinessLead.city, BusinessLead.slug, BusinessLead.phone, BusinessLead.email,
            BusinessLead.postcode))))
    values = profession_values(profession)
    if values:
        filters.append(Campaign.profession.in_(values))
    if campaign_id:
        filters.append(BusinessLead.campaign_id == campaign_id)
    joined = select(BusinessLead, Campaign.name, Campaign.profession).join(
        Campaign, Campaign.id == BusinessLead.campaign_id).where(*filters)
    total = int(await session.scalar(
        select(func.count()).select_from(BusinessLead).join(Campaign, Campaign.id == BusinessLead.campaign_id)
        .where(*filters)) or 0)
    rows = (await session.execute(joined.order_by(*order).limit(limit).offset(offset))).all()
    return total, [(lead, name, prof) for lead, name, prof in rows]


async def messages_page(session: AsyncSession, *, statuses: Sequence[OutreachStatus] | None = None,
                        channels: Sequence[Channel] | None = None, campaign_id: str | None = None, limit: int = 50,
                        offset: int = 0) -> tuple[int, list[tuple[OutreachMessage, str | None, str | None]]]:
    """Messages across every campaign, newest first: (total, [(message, lead name, campaign name)])."""
    filters: list[Any] = []
    if statuses:
        filters.append(OutreachMessage.status.in_(list(statuses)))
    if channels:
        filters.append(OutreachMessage.channel.in_(list(channels)))
    if campaign_id:
        filters.append(OutreachMessage.campaign_id == campaign_id)
    total = int(await session.scalar(select(func.count()).select_from(OutreachMessage).where(*filters)) or 0)
    rows = (await session.execute(
        select(OutreachMessage, BusinessLead.name, Campaign.name)
        .outerjoin(BusinessLead, BusinessLead.id == OutreachMessage.lead_id)
        .outerjoin(Campaign, Campaign.id == OutreachMessage.campaign_id)
        .where(*filters).order_by(OutreachMessage.created_at.desc(), OutreachMessage.id)
        .limit(limit).offset(offset))).all()
    return total, [(message, lead_name, campaign_name) for message, lead_name, campaign_name in rows]


__all__ = [
    "FUNNEL_STAGES", "LEAD_SORTS", "MAX_ACTIVITY", "MAX_DAYS", "MAX_PAGE", "Payment", "UtcDay", "activity",
    "attention", "autopilot_enabled", "aware", "campaign_failure", "checkouts_stmt", "default_currency",
    "delivered_ids", "discovery_cost", "funnel_stmt", "grouped_leads_stmt", "grouped_stages_stmt", "leads_page",
    "main_currency", "messages_page", "money", "overview", "parse_channels", "parse_states", "parse_statuses",
    "payload_amount", "payload_currency", "payments", "primary_currency", "profession_info", "profession_values",
    "rate", "revenue", "sentence", "series_cost_stmt", "series_discovered_stmt", "series_stages_stmt", "snippet",
    "split_test", "total_in", "utc_day",
]
