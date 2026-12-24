"""Autopilot: start, finish and pitch Region x Profession campaigns on its own, inside the owner's limits.

Configuration (one document, ``system_state["autopilot"]``, edited with ``PATCH /api/autopilot``): ``enabled``,
``regions``, ``professions`` (registry keys), ``max_leads_per_campaign`` (60), ``max_running`` (1-3, 1),
``daily_new_campaigns`` (1-20, 3), ``refresh_days`` (1-180, 30), ``pitch_after_complete`` (true), ``auto_approve``
(false) and ``paid_budget_usd_per_day`` (0: never spend on paid providers).

:func:`autopilot_tick` runs from every scheduler tick (``wse.app.scheduler.run_tick``), in the API process or in the
ARQ worker. While enabled it:

1. handles finished autopilot campaigns: a COMPLETED one is pitched when ``pitch_after_complete`` (live only when
   DRY_RUN is off and every live blocker is clear, otherwise as a dry run; its messages are approved when
   ``auto_approve`` is on or REQUIRE_APPROVAL is off, otherwise they wait for the owner), a FAILED one is recorded.
   A RUNNING one whose only remaining work is retries that are not due (a website that did not answer) has its
   ready businesses pitched the same way at once (:func:`_pitch_waiting`), and the rest when it completes.
   A campaign rehearsed in practice mode (outcome ``rehearsed``: DRY_RUN was on; ``blocked``: live was wanted but
   blocked) is pitched again, live, once DRY_RUN is off and nothing blocks live sending: the live pitch queues a
   live first touch for every rehearsed lead, so businesses found while practising are contacted when the owner
   goes live. A campaign the owner resumed after it failed or was cancelled is handled like a new one when it
   completes. Each run is claimed with a compare-and-set on ``autopilot_runs.outcome`` before its pitch, so two
   processes never pitch the same campaign; a pitch that crashed is retried after :data:`PITCH_RETRY_AFTER`.
2. starts the next due region x profession pairs (never run first, then the oldest last run older than
   ``refresh_days``, or, when the pair's last campaign failed, after :data:`RETRY_AFTER`: 1 h, 6 h, then 24 h; a
   pair whose last campaign still runs is skipped) while fewer than ``max_running`` autopilot campaigns run (one that
   only repeats the checks of a few stragglers does not count: :func:`holding_ids`) and fewer than
   ``daily_new_campaigns`` started today (UTC). Campaigns are created like ``POST /api/campaigns``
   (``limits.max_leads``; a dry run unless the owner is live with nothing blocking, so the pipeline's duplicate
   check ignores practice history), carry ``limits["_autopilot"]`` and get an ``autopilot_runs`` row in the same
   transaction, then are enqueued (a campaign whose enqueue was lost is resumed by the scheduler's next tick). Their
   discovery skips businesses an earlier campaign already handled (``wse.app.discovery.run``), so a refresh only
   verifies, builds and pitches new businesses.
3. with ``auto_approve`` on, follow-ups and after-sale welcome emails of autopilot campaigns are approved as the
   scheduler drafts them (:func:`approve_drafts`), so a sequence never stalls waiting for the owner.

The whole tick holds a lease (``system_state["autopilot_runtime"]``, compare-and-set on its version, expiring after
:data:`LEASE_TTL`), so the API process and a worker never tick at the same time; a tick killed half way left either
nothing (its transaction rolled back) or complete rows, so the next tick continues without duplicates.

Paid providers (Google Places, Brave, Serper, and Hunter email lookups) are used by autopilot campaigns only while
today's paid cost of autopilot campaigns is below ``paid_budget_usd_per_day``: with a budget of 0 the campaign limits
exclude the Google source, and every run of an autopilot campaign re-checks the budget and drops the paid keys and
web search once it is spent (:func:`paid_lookups_allowed`, used by ``wse.app.pipeline``). Hunter reports no price
per lookup, so it reserves a nominal cost per lookup (``wse.app.enrich``); AI copywriting reserves against the same
budget, so with a budget of 0 previews use the template copy. Every paid call reserves its cost before it is made
(``wse.app.spend``), so the budget is never exceeded, even by concurrent runs.

History (``app_events``, ``source="autopilot"``; :func:`history_items`): started, completed, failed, pitched, blocked,
budget, paused and resumed. Failures are recorded (``GET /api/system`` recent errors) and never stop the loop.
"""
from __future__ import annotations

import dataclasses
import hashlib
import logging
import os
import uuid
from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Any

from sqlalchemy import and_, func, or_, select, update
from sqlalchemy.exc import DBAPIError, IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from . import professions
from .alerts import Alert, notify, record_error
from .models import (
    AppEvent,
    AutopilotRun,
    BusinessLead,
    Campaign,
    CampaignStatus,
    Channel,
    LeadTransition,
    OutreachMessage,
    OutreachStatus,
    SystemState,
    VerificationEvidence,
    utcnow,
)
from .outreach.aftersale import delivered_lead_ids
from .outreach.orchestrator import approve, reverify_pending
from .outreach.pitch import LiveNotReady, PitchMode, PitchSummary, current_live_blockers, pitch_campaign
from .outreach.templates import VARIANT_WELCOME
from .pipeline import (
    RUN_KEY,
    campaign_settings,
    create_campaign,
    enqueue_campaign,
    parse_region,
    settling,
    waiting_on_retries,
)
from .queue import JobQueue
from .settings import Settings
from .states import LeadState
from .taxonomy import SOURCES

log = logging.getLogger("wse.app.autopilot")

STATE_KEY = "autopilot"
RUNTIME_KEY = "autopilot_runtime"
#: Marker in ``Campaign.limits`` of a campaign the autopilot started (reserved "_" key: never shown as a limit).
MARKER = "_autopilot"
LEASE_TTL = timedelta(minutes=10)
PITCH_RETRY_AFTER = timedelta(minutes=30)
#: When a pair whose latest campaign failed is tried again: after the 1st, 2nd and 3rd (or later) failure in a row
#: (never later than ``refresh_days``). A short outage therefore costs an hour, not a month.
RETRY_AFTER: tuple[timedelta, ...] = (timedelta(hours=1), timedelta(hours=6), timedelta(hours=24))
HISTORY_LIMIT = 50
MAX_REGIONS = 50
MAX_REGION_LEN = 120
FREE_SOURCES = ["osm", "overture"]
ACTIVE = (CampaignStatus.CREATED, CampaignStatus.RUNNING)
FINISHED = (CampaignStatus.COMPLETED, CampaignStatus.FAILED, CampaignStatus.CANCELLED)
HISTORY_KINDS = ("started", "completed", "failed", "pitched", "blocked", "budget", "paused", "resumed")
#: Integer settings and their inclusive bounds.
BOUNDS: Mapping[str, tuple[int, int]] = {"max_leads_per_campaign": (1, 10_000), "max_running": (1, 3),
                                         "daily_new_campaigns": (1, 20), "refresh_days": (1, 180)}
BOOLS = ("enabled", "pitch_after_complete", "auto_approve")
EDITABLE = (*BOOLS, "regions", "professions", *BOUNDS, "paid_budget_usd_per_day")
MAX_BUDGET_USD = 10_000.0


# ------------------------------------------------------------------------------------------------ configuration
@dataclass
class AutopilotConfig:
    enabled: bool = False
    regions: list[str] = field(default_factory=list)
    professions: list[str] = field(default_factory=list)
    max_leads_per_campaign: int = 60
    max_running: int = 1
    daily_new_campaigns: int = 3
    refresh_days: int = 30
    pitch_after_complete: bool = True
    auto_approve: bool = False
    paid_budget_usd_per_day: float = 0.0

    @property
    def configured(self) -> bool:
        return bool(self.regions and self.professions)

    def as_dict(self) -> dict[str, Any]:
        return dataclasses.asdict(self)

    @classmethod
    def from_value(cls, raw: Mapping[str, Any] | None) -> AutopilotConfig:
        """Tolerant read of the stored document (unknown keys ignored, bad values back to defaults)."""
        config = cls()
        raw = raw or {}
        for name in BOOLS:
            if isinstance(raw.get(name), bool):
                setattr(config, name, raw[name])
        for name, (low, high) in BOUNDS.items():
            value = raw.get(name)
            if isinstance(value, int) and not isinstance(value, bool):
                setattr(config, name, min(high, max(low, value)))
        budget = raw.get("paid_budget_usd_per_day")
        if isinstance(budget, int | float) and not isinstance(budget, bool) and budget == budget:
            config.paid_budget_usd_per_day = float(min(MAX_BUDGET_USD, max(0.0, budget)))
        regions = raw.get("regions")
        if isinstance(regions, list):
            config.regions = [r for r in regions if isinstance(r, str) and r.strip()][:MAX_REGIONS]
        found = raw.get("professions")
        if isinstance(found, list):
            config.professions = [p for p in found if isinstance(p, str) and p in professions.PROFESSIONS]
        return config


class AutopilotValidationError(ValueError):
    """``errors``: ``[{"loc": [...], "msg", "type"}]`` in the API's 422 shape."""

    def __init__(self, errors: list[dict[str, Any]]) -> None:
        super().__init__("; ".join(str(e["msg"]) for e in errors))
        self.errors = errors


def region_key(text: str) -> str:
    return " ".join(text.split()).lower()


def _error(loc: Sequence[Any], msg: str) -> dict[str, Any]:
    return {"loc": ["body", *loc], "msg": msg, "type": "value_error"}


def validate_changes(changes: Mapping[str, Any]) -> dict[str, Any]:
    """Checked copy of a ``PATCH /api/autopilot`` body. Raises :class:`AutopilotValidationError`."""
    errors: list[dict[str, Any]] = []
    out: dict[str, Any] = {}
    for name, value in changes.items():
        if name not in EDITABLE:
            errors.append(_error([name], "is not an autopilot setting"))
        elif name in BOOLS:
            if not isinstance(value, bool):
                errors.append(_error([name], "must be true or false"))
            else:
                out[name] = value
        elif name in BOUNDS:
            low, high = BOUNDS[name]
            if not isinstance(value, int) or isinstance(value, bool) or not low <= value <= high:
                errors.append(_error([name], f"must be a whole number from {low} to {high}"))
            else:
                out[name] = value
        elif name == "paid_budget_usd_per_day":
            if (not isinstance(value, int | float) or isinstance(value, bool) or value != value
                    or not 0 <= value <= MAX_BUDGET_USD):
                errors.append(_error([name], f"must be a number from 0 to {MAX_BUDGET_USD:g}"))
            else:
                out[name] = float(value)
        elif name == "regions":
            regions = _check_regions(value, errors)
            if regions is not None:
                out[name] = regions
        elif name == "professions":
            keys = _check_professions(value, errors)
            if keys is not None:
                out[name] = keys
    if errors:
        raise AutopilotValidationError(errors)
    return out


def _check_regions(value: Any, errors: list[dict[str, Any]]) -> list[str] | None:
    if not isinstance(value, list):
        errors.append(_error(["regions"], "must be a list of areas"))
        return None
    if len(value) > MAX_REGIONS:
        errors.append(_error(["regions"], f"at most {MAX_REGIONS} areas"))
        return None
    out: list[str] = []
    seen: set[str] = set()
    for i, raw in enumerate(value):
        if not isinstance(raw, str) or not " ".join(raw.split()):
            errors.append(_error(["regions", i], "must be a place name, a postal code or a bounding box"))
            continue
        text = " ".join(raw.split())
        if len(text) > MAX_REGION_LEN:
            errors.append(_error(["regions", i], f"must be at most {MAX_REGION_LEN} characters"))
            continue
        try:
            parse_region(text)
        except ValueError as exc:
            errors.append(_error(["regions", i], str(exc)))
            continue
        if region_key(text) not in seen:
            seen.add(region_key(text))
            out.append(text)
    return out


def _check_professions(value: Any, errors: list[dict[str, Any]]) -> list[str] | None:
    if not isinstance(value, list):
        errors.append(_error(["professions"], "must be a list of trade keys"))
        return None
    out: list[str] = []
    for i, raw in enumerate(value):
        if not isinstance(raw, str) or raw not in professions.PROFESSIONS or raw not in SOURCES:
            errors.append(_error(["professions", i], "unknown trade; use one of the keys GET /api/config lists"))
        elif raw not in out:
            out.append(raw)
    return out


# ------------------------------------------------------------------------------------------------ state documents
def _parse(raw: Any) -> datetime | None:
    if not isinstance(raw, str):
        return None
    try:
        value = datetime.fromisoformat(raw)
    except ValueError:
        return None
    return value if value.tzinfo is not None else value.replace(tzinfo=UTC)


async def _get(session: AsyncSession, key: str) -> tuple[dict[str, Any], int]:
    row = await session.get(SystemState, key, populate_existing=True)
    return (dict(row.value or {}), row.version) if row is not None else ({}, 0)


Mutate = Callable[[dict[str, Any]], dict[str, Any] | None]
Extra = Callable[[AsyncSession], Awaitable[None]]


async def _cas(session_factory: async_sessionmaker[AsyncSession], key: str, mutate: Mutate, *, now: datetime,
               extra: Extra | None = None) -> dict[str, Any] | None:
    """Compare-and-set a state document: ``mutate(current)`` returns the new value (None: leave it). ``extra`` adds
    rows in the same transaction. Returns the value written, or None (refused, or lost every race)."""
    for _ in range(8):
        try:
            async with session_factory() as session:
                current, version = await _get(session, key)
                value = mutate(dict(current))
                if value is None:
                    return None
                if version == 0:
                    session.add(SystemState(key=key, value=value, version=1, updated_at=now))
                else:
                    result = await session.execute(
                        update(SystemState).where(SystemState.key == key, SystemState.version == version)
                        .values(value=value, version=version + 1, updated_at=now)
                        .execution_options(synchronize_session=False))
                    if int(getattr(result, "rowcount", 0) or 0) != 1:
                        await session.rollback()
                        continue
                if extra is not None:
                    await extra(session)
                await session.commit()
                return value
        except (IntegrityError, DBAPIError):  # a concurrent writer: read again
            continue
    return None


async def load_config(session: AsyncSession) -> AutopilotConfig:
    value, _ = await _get(session, STATE_KEY)
    return AutopilotConfig.from_value(value)


async def autopilot_enabled(session: AsyncSession) -> bool:
    """Whether the owner switched the autopilot on (read by the insights' attention list)."""
    return (await load_config(session)).enabled


async def update_config(session_factory: async_sessionmaker[AsyncSession], changes: Mapping[str, Any], *,
                        actor: str = "dashboard", now: datetime | None = None) -> AutopilotConfig:
    """Validate and save a partial update (raises :class:`AutopilotValidationError`). Writes an audit row with the
    changed setting names, and a paused/resumed history entry when ``enabled`` changes."""
    now = now or utcnow()
    checked = validate_changes(changes)
    if not checked:
        async with session_factory() as session:
            return await load_config(session)
    seen: list[tuple[AutopilotConfig, AutopilotConfig]] = []

    def mutate(current: dict[str, Any]) -> dict[str, Any]:
        before = AutopilotConfig.from_value(current)
        after = AutopilotConfig.from_value({**before.as_dict(), **checked})
        seen.append((before, after))
        return after.as_dict()

    async def extra(session: AsyncSession) -> None:
        before, after = seen[-1]
        changed = sorted(k for k in checked if getattr(before, k) != getattr(after, k))
        if changed:
            session.add(AppEvent(source="audit", kind="autopilot", at=now, keys=changed,
                                 message="Autopilot settings changed: " + ", ".join(changed) + f" (by {actor})",
                                 detail={"actor": actor}))
        if before.enabled != after.enabled:
            session.add(AppEvent(source="autopilot", kind="resumed" if after.enabled else "paused", at=_stamp(now),
                                 message="Autopilot switched on." if after.enabled else
                                 "Autopilot paused: no new campaigns start and finished ones wait to be pitched."))

    if await _cas(session_factory, STATE_KEY, mutate, now=now, extra=extra) is None:
        raise RuntimeError("the autopilot settings changed at the same time; try again")
    return seen[-1][1]


async def _runtime(session: AsyncSession) -> dict[str, Any]:
    value, _ = await _get(session, RUNTIME_KEY)
    return value


async def _take_lease(session_factory: async_sessionmaker[AsyncSession], owner: str, now: datetime) -> bool:
    def mutate(value: dict[str, Any]) -> dict[str, Any] | None:
        until = _parse(value.get("lease_until"))
        if value.get("lease_owner") not in (None, owner) and until is not None and until > now:
            return None
        return {**value, "lease_owner": owner, "lease_until": (now + LEASE_TTL).isoformat()}

    return await _cas(session_factory, RUNTIME_KEY, mutate, now=now) is not None


async def _release_lease(session_factory: async_sessionmaker[AsyncSession], owner: str, now: datetime,
                         *, ticked: bool, started: bool) -> None:
    def mutate(value: dict[str, Any]) -> dict[str, Any] | None:
        out = dict(value)
        if out.get("lease_owner") == owner:
            out.pop("lease_owner", None)
            out.pop("lease_until", None)
        if ticked:
            out["last_tick_at"] = now.isoformat()
        if started:
            out["last_run_at"] = now.isoformat()
        return out

    try:
        await _cas(session_factory, RUNTIME_KEY, mutate, now=now)
    except Exception as exc:  # the lease expires on its own
        log.warning("autopilot: could not release the lease (%s)", type(exc).__name__)


async def _notice(session_factory: async_sessionmaker[AsyncSession], name: str, token: str, now: datetime,
                  extra: Extra | None = None) -> bool:
    """Record notice ``name`` = ``token`` once; True when it was new (the caller then tells the owner)."""
    def mutate(value: dict[str, Any]) -> dict[str, Any] | None:
        notices = dict(value.get("notices") or {})
        if notices.get(name) == token:
            return None
        notices[name] = token
        return {**value, "notices": notices}

    return await _cas(session_factory, RUNTIME_KEY, mutate, now=now, extra=extra) is not None


_LAST_STAMP: datetime | None = None


def _stamp(now: datetime) -> datetime:
    """``now``, or one microsecond after the previous history stamp when that one is not earlier (every event of a
    tick shares the tick's clock), so the history sorts in the order it was written: finished before pitched, the
    previous campaign's end before the next one's start. A clock that moved back by a second or more is taken as
    is."""
    global _LAST_STAMP
    at, last = now, _LAST_STAMP
    if last is not None and at <= last < at + timedelta(seconds=1):
        at = last + timedelta(microseconds=1)
    _LAST_STAMP = at
    return at


def _history(kind: str, message: str, now: datetime, campaign_id: str | None = None) -> Extra:
    async def add(session: AsyncSession) -> None:
        session.add(AppEvent(source="autopilot", kind=kind, message=message[:1000], at=_stamp(now),
                             campaign_id=campaign_id))

    return add


async def add_history(session_factory: async_sessionmaker[AsyncSession], kind: str, message: str, now: datetime,
                      campaign_id: str | None = None) -> None:
    async with session_factory() as session:
        await _history(kind, message, now, campaign_id)(session)
        await session.commit()


# ------------------------------------------------------------------------------------------------ queries
def day_start(now: datetime) -> datetime:
    return now.astimezone(UTC).replace(hour=0, minute=0, second=0, microsecond=0)


def label_for(key: str) -> str:
    prof = professions.PROFESSIONS.get(key)
    return prof.label if prof is not None else key


def plural_for(key: str) -> str:
    prof = professions.PROFESSIONS.get(key)
    return prof.plural if prof is not None else key


@dataclass
class PairInfo:
    region: str
    region_key: str
    profession: str
    last_run_at: datetime | None = None
    last_campaign_id: str | None = None
    last_status: str | None = None
    next_due_at: datetime | None = None
    due: bool = False
    running: bool = False
    #: Consecutive failed campaigns of this pair (the latest first); the pair is retried after :data:`RETRY_AFTER`.
    failures: int = 0

    def as_dict(self) -> dict[str, Any]:
        return {"region": self.region, "profession": self.profession, "profession_label": label_for(self.profession),
                "last_run_at": self.last_run_at, "next_due_at": self.next_due_at,
                "last_campaign_id": self.last_campaign_id, "last_status": self.last_status}


async def pair_queue(session: AsyncSession, config: AutopilotConfig, now: datetime) -> list[PairInfo]:
    """Every configured region x profession pair in start order: due pairs first (never run, in the configured
    order, then the oldest last run), then the rest by when they fall due."""
    keys = sorted({region_key(r) for r in config.regions})
    latest: dict[tuple[str, str], tuple[str, datetime, str]] = {}
    if keys and config.professions:
        last = (select(AutopilotRun.region_key, AutopilotRun.profession,
                       func.max(AutopilotRun.started_at).label("last"))
                .where(AutopilotRun.region_key.in_(keys), AutopilotRun.profession.in_(config.professions))
                .group_by(AutopilotRun.region_key, AutopilotRun.profession).subquery())
        rows = await session.execute(
            select(AutopilotRun.region_key, AutopilotRun.profession, AutopilotRun.campaign_id,
                   AutopilotRun.started_at, Campaign.status)
            .join(last, and_(AutopilotRun.region_key == last.c.region_key,
                             AutopilotRun.profession == last.c.profession, AutopilotRun.started_at == last.c.last))
            .join(Campaign, Campaign.id == AutopilotRun.campaign_id))
        for rkey, prof, cid, started, status in rows:
            latest[(rkey, prof)] = (cid, started, CampaignStatus(status).value)
    pairs: list[PairInfo] = []
    for region in config.regions:
        for prof in config.professions:
            info = PairInfo(region=region, region_key=region_key(region), profession=prof)
            found = latest.get((info.region_key, prof))
            if found is not None:
                campaign_id, last_run, last_status = found
                info.last_campaign_id, info.last_run_at, info.last_status = campaign_id, last_run, last_status
                info.running = last_status in {s.value for s in ACTIVE}
                wait = timedelta(days=config.refresh_days)
                if last_status == CampaignStatus.FAILED.value:
                    # A failed search (often a short network outage) is retried soon, not after refresh_days.
                    info.failures = await _consecutive_failures(session, info.region_key, prof)
                    wait = min(wait, RETRY_AFTER[min(max(info.failures, 1), len(RETRY_AFTER)) - 1])
                next_due = last_run + wait
                info.next_due_at = next_due
                info.due = not info.running and next_due <= now
            else:
                info.next_due_at, info.due = now, True
            pairs.append(info)
    order = {id(p): n for n, p in enumerate(pairs)}
    far = datetime.max.replace(tzinfo=UTC)

    def sort_key(p: PairInfo) -> tuple[int, datetime, int]:
        if p.due:
            return (0 if p.last_run_at is None else 1, p.last_run_at or far, order[id(p)])
        return (2, p.next_due_at or far, order[id(p)]) if not p.running else (3, far, order[id(p)])

    return sorted(pairs, key=sort_key)


async def _consecutive_failures(session: AsyncSession, rkey: str, profession: str) -> int:
    """How many of the pair's latest campaigns failed in a row (a few rows: only for a pair whose last one did)."""
    statuses = await session.scalars(
        select(Campaign.status).join(AutopilotRun, AutopilotRun.campaign_id == Campaign.id)
        .where(AutopilotRun.region_key == rkey, AutopilotRun.profession == profession)
        .order_by(AutopilotRun.started_at.desc()).limit(len(RETRY_AFTER) + 1))
    count = 0
    for status in statuses:
        if CampaignStatus(status) != CampaignStatus.FAILED:
            break
        count += 1
    return count


async def running_ids(session: AsyncSession) -> list[str]:
    return list(await session.scalars(
        select(AutopilotRun.campaign_id).join(Campaign, Campaign.id == AutopilotRun.campaign_id)
        .where(Campaign.status.in_(ACTIVE)).order_by(AutopilotRun.started_at)))


#: The largest share of its businesses a campaign may still have waiting for a retry without holding up the next
#: campaign. More than that is an outage rather than a few stragglers: starting another search would not help.
STRAGGLER_SHARE = 0.25


async def holding_ids(session: AsyncSession, settings: Settings) -> list[str]:
    """The running campaigns that use up a ``max_running`` slot: all except those that have been through every
    business and only repeat the checks of a few that did not answer (:func:`wse.app.pipeline.settling`).

    Regression: one unreachable website kept its campaign RUNNING, and with ``max_running`` 1 the next campaign
    waiting, until its last retry (about 35 minutes)."""
    out: list[str] = []
    for campaign_id in await running_ids(session):
        campaign = await session.get(Campaign, campaign_id)
        wait = await settling(session, campaign, settings) if campaign is not None else None
        if wait is not None:
            total = int(await session.scalar(select(func.count()).select_from(BusinessLead)
                                             .where(BusinessLead.campaign_id == campaign_id)) or 0)
            if wait.waiting <= total * STRAGGLER_SHARE:
                continue
        out.append(campaign_id)
    return out


async def started_since(session: AsyncSession, since: datetime) -> int:
    return int(await session.scalar(select(func.count()).select_from(AutopilotRun)
                                     .where(AutopilotRun.started_at >= since)) or 0)


async def paid_cost_today(session: AsyncSession, now: datetime) -> float:
    """Paid lookups (evidence and discovery cost) of autopilot campaigns since 00:00 UTC."""
    start = day_start(now)
    evidence = await session.scalar(
        select(func.coalesce(func.sum(VerificationEvidence.cost_usd), 0.0))
        .join(BusinessLead, BusinessLead.id == VerificationEvidence.lead_id)
        .join(AutopilotRun, AutopilotRun.campaign_id == BusinessLead.campaign_id)
        .where(VerificationEvidence.created_at >= start))
    total = float(evidence or 0.0)
    limits_rows = await session.scalars(
        select(Campaign.limits).join(AutopilotRun, AutopilotRun.campaign_id == Campaign.id)
        .where(AutopilotRun.started_at >= start - timedelta(days=2)))
    for limits in limits_rows:  # today's autopilot campaigns only (a handful), not every lead
        info = (limits or {}).get(RUN_KEY) if isinstance(limits, Mapping) else None
        discovery = info.get("discovery") if isinstance(info, Mapping) else None
        if isinstance(discovery, Mapping) and (_parse(discovery.get("at")) or start) >= start:
            cost = discovery.get("cost_usd")
            if isinstance(cost, int | float) and not isinstance(cost, bool):
                total += float(cost)
    return round(total, 4)


async def paid_lookups_allowed(session: AsyncSession, *, now: datetime | None = None) -> bool:
    """Whether autopilot campaigns may use paid providers right now (budget set and not yet spent today)."""
    config = await load_config(session)
    if config.paid_budget_usd_per_day <= 0:
        return False
    return await paid_cost_today(session, now or utcnow()) < config.paid_budget_usd_per_day


def search_key_unused(config: AutopilotConfig, settings: Settings) -> bool:
    """The owner saved a Brave or Serper key, but the autopilot (on) never uses it: its paid budget is $0."""
    return bool(config.enabled and config.paid_budget_usd_per_day <= 0
                and (settings.brave_api_key or settings.serper_api_key))


def without_paid(settings: Settings) -> Settings:
    """``settings`` without the paid lookup keys: Google Places, Serper, Brave and Hunter (billed per lookup).
    AI copywriting keys stay: the owner adds one to have every preview written by AI, which the daily budget does
    not cover (see the Autopilot and AI copywriting help)."""
    return dataclasses.replace(settings, google_places_api_key=None, serper_api_key=None, brave_api_key=None,
                               hunter_api_key=None)


async def today_stats(session: AsyncSession, now: datetime) -> dict[str, Any]:
    start = day_start(now)
    leads = await session.scalar(
        select(func.count()).select_from(BusinessLead)
        .join(AutopilotRun, AutopilotRun.campaign_id == BusinessLead.campaign_id)
        .where(BusinessLead.created_at >= start))
    previews = await session.scalar(
        select(func.count(func.distinct(LeadTransition.lead_id)))
        .join(BusinessLead, BusinessLead.id == LeadTransition.lead_id)
        .join(AutopilotRun, AutopilotRun.campaign_id == BusinessLead.campaign_id)
        .where(LeadTransition.to_state == LeadState.PREVIEW_BUILT, LeadTransition.at >= start))
    sent: dict[str, int] = {}
    rows = await session.execute(
        select(OutreachMessage.status, func.count()).select_from(OutreachMessage)
        .join(AutopilotRun, AutopilotRun.campaign_id == OutreachMessage.campaign_id)
        .where(OutreachMessage.sent_at >= start,
               OutreachMessage.status.in_([OutreachStatus.SENT, OutreachStatus.SENT_DRY_RUN]))
        .group_by(OutreachMessage.status))
    for status, count in rows:
        sent[OutreachStatus(status).value] = int(count)
    return {"campaigns_started": await started_since(session, start), "leads_found": int(leads or 0),
            "previews_built": int(previews or 0), "messages_sent": sent.get(OutreachStatus.SENT.value, 0),
            "messages_sent_dry_run": sent.get(OutreachStatus.SENT_DRY_RUN.value, 0),
            "cost_usd": await paid_cost_today(session, now)}


async def history_items(session: AsyncSession, limit: int = HISTORY_LIMIT, before: datetime | None = None
                        ) -> list[dict[str, Any]]:
    """Autopilot history, newest first: ``[{at, kind, message, campaign_id}]`` (also read by the insights)."""
    stmt = select(AppEvent).where(AppEvent.source == "autopilot")
    if before is not None:
        stmt = stmt.where(AppEvent.at < before)
    rows = await session.scalars(stmt.order_by(AppEvent.at.desc(), AppEvent.id.desc()).limit(max(1, limit)))
    return [{"at": row.at, "kind": row.kind, "message": row.message, "campaign_id": row.campaign_id} for row in rows]


# ------------------------------------------------------------------------------------------------ the tick
@dataclass
class TickResult:
    started: list[str] = field(default_factory=list)
    pitched: int = 0
    handled: int = 0
    busy: bool = False
    message: str = ""


async def autopilot_tick(settings: Settings, session_factory: async_sessionmaker[AsyncSession], queue: JobQueue, *,
                         now: datetime | None = None, force: bool = False, handle_finished: bool = True
                         ) -> TickResult:
    """One autopilot pass (see the module docstring). ``force`` starts due campaigns even while the autopilot is
    off (``POST /api/autopilot/run-now``). Never raises for a single failure: each is recorded."""
    now = now or utcnow()
    result = TickResult()
    async with session_factory() as session:
        config = await load_config(session)
    if not config.enabled and not force:
        result.message = "Autopilot is off."
        return result
    owner = f"{os.getpid()}-{uuid.uuid4().hex[:10]}"
    if not await _take_lease(session_factory, owner, now):
        result.busy = True
        result.message = ("Autopilot is busy finishing another step; it starts the next campaign on its own within "
                          "a minute.")
        return result
    try:
        if config.enabled:
            await _guarded(session_factory, now, "autopilot notices", _notices(settings, session_factory, config, now))
            if handle_finished:
                await _guarded(session_factory, now, "autopilot pitching",
                               _handle_finished(settings, session_factory, config, now, result))
                await _guarded(session_factory, now, "autopilot early pitching",
                               _pitch_waiting(settings, session_factory, config, now, result))
        await _guarded(session_factory, now, "autopilot start",
                       _start_due(settings, session_factory, config, now, result))
    finally:
        await _release_lease(session_factory, owner, now, ticked=handle_finished, started=bool(result.started))
    for campaign_id in result.started:
        try:
            await enqueue_campaign(queue, campaign_id)
        except Exception as exc:  # the scheduler resumes CREATED campaigns on its next tick
            log.warning("autopilot: enqueue failed (%s); the scheduler will start it", type(exc).__name__)
    if result.started or result.pitched:
        log.info("autopilot: started=%d pitched=%d", len(result.started), result.pitched)
    return result


async def _guarded(session_factory: async_sessionmaker[AsyncSession], now: datetime, where: str,
                   step: Awaitable[None]) -> None:
    try:
        await step
    except Exception as exc:
        log.error("%s failed (%s)", where, type(exc).__name__)
        # Stamp the tick's clock, like every other autopilot event, so pruning and "recent errors" agree with it.
        await record_error(session_factory, "autopilot", f"{where} failed ({type(exc).__name__})", now=now)


async def live_allowed(session: AsyncSession, settings: Settings) -> bool:
    """Live sending is on (DRY_RUN off) and nothing blocks it."""
    return not settings.dry_run and not await current_live_blockers(session, settings)


async def _start_due(settings: Settings, session_factory: async_sessionmaker[AsyncSession], config: AutopilotConfig,
                     now: datetime, result: TickResult) -> None:
    if not config.configured:
        result.message = "Add at least one area and one trade first."
        return
    async with session_factory() as session:
        running = len(await holding_ids(session, settings))
        started_today = await started_since(session, day_start(now))
        free = min(config.max_running - running, config.daily_new_campaigns - started_today)
        pairs = await pair_queue(session, config, now)
        due = [p for p in pairs if p.due]
        if free <= 0 or not due:
            result.message = _waiting_message(config, running, started_today, pairs, now)
            return
        paid = config.paid_budget_usd_per_day > 0 and (
            await paid_cost_today(session, now) < config.paid_budget_usd_per_day)
        # Live once the owner went live with nothing blocking (and the autopilot pitches it): the pipeline's
        # duplicate check then ignores practice-mode history. Otherwise a practice (dry-run) campaign.
        dry_run = not (config.pitch_after_complete and await live_allowed(session, settings))
        limits: dict[str, Any] = {"max_leads": config.max_leads_per_campaign}
        if config.paid_budget_usd_per_day <= 0:
            limits["sources"] = list(FREE_SOURCES)
        started: list[tuple[str, PairInfo]] = []
        problems: list[str] = []
        for pair in due[:free]:
            label = label_for(pair.profession)
            try:
                async with session.begin_nested():
                    campaign = await create_campaign(
                        session, region=pair.region, profession=pair.profession, dry_run=dry_run, limits=limits,
                        name=f"{label} - {pair.region} (autopilot)")
                    campaign.limits = {**campaign.limits, MARKER: {"region_key": pair.region_key, "paid": paid,
                                                                   "at": now.isoformat()}}
                    session.add(AutopilotRun(campaign_id=campaign.id, region=pair.region, region_key=pair.region_key,
                                             profession=pair.profession, started_at=now))
                    retry = (f" (search {pair.failures + 1}, after the last one failed)" if pair.failures else "")
                    session.add(AppEvent(source="autopilot", kind="started", at=_stamp(now), campaign_id=campaign.id,
                                         message=f"Started looking for {plural_for(pair.profession)} without a "
                                                 f"website in {pair.region}{retry}."))
                    await session.flush()
            except ValueError as exc:
                problems.append(f"could not start a campaign: {exc}"[:300])
                continue
            started.append((campaign.id, pair))
        await session.commit()
    for problem in problems:  # after the commit: SQLite allows one writer at a time
        await record_error(session_factory, "autopilot", problem)
    result.started = [cid for cid, _ in started]
    names = ", ".join(f"{label_for(p.profession)} in {p.region}" for _, p in started)
    result.message = f"Started {len(started)} campaign{'s' if len(started) != 1 else ''}: {names}." if started else (
        "No campaign could be started; see the recent errors on the System page.")


def _waiting_message(config: AutopilotConfig, running: int, started_today: int, pairs: Sequence[PairInfo],
                     now: datetime) -> str:
    if running >= config.max_running:
        return (f"{running} campaign{'s are' if running != 1 else ' is'} already running (your limit is "
                f"{config.max_running}); the next one starts when one finishes.")
    if started_today >= config.daily_new_campaigns:
        return (f"Today's limit of {config.daily_new_campaigns} new campaign"
                f"{'s' if config.daily_new_campaigns != 1 else ''} is reached; the next one starts tomorrow.")
    upcoming = [p for p in pairs if not p.running and p.next_due_at is not None]
    if upcoming:
        first = min(upcoming, key=lambda p: p.next_due_at or now)
        due_at = first.next_due_at or now
        if first.failures:
            return (f"The last search for {label_for(first.profession)} in {first.region} failed (often a short "
                    f"network problem); it is tried again at {due_at.strftime('%H:%M UTC on %b %d')}.")
        return (f"Every area and trade was searched in the last {config.refresh_days} days; the next search is due "
                f"on {due_at.strftime('%b %d')}.")
    return "Waiting for the running campaigns to finish."


async def _notices(settings: Settings, session_factory: async_sessionmaker[AsyncSession], config: AutopilotConfig,
                   now: datetime) -> None:
    """Tell the owner once (history, and an alert for live blockers) about what holds the autopilot back."""
    day = day_start(now).date().isoformat()
    if not config.configured:
        await _notice(session_factory, "unconfigured", day, now, extra=_history(
            "blocked", "Autopilot is on but has nothing to do: add at least one area and one trade.", now))
        return
    if not settings.dry_run:
        async with session_factory() as session:
            blockers = await current_live_blockers(session, settings)
        if blockers:
            token = day + ":" + hashlib.sha256("|".join(blockers).encode()).hexdigest()[:12]
            text = ("Live sending is blocked, so pitches are rehearsed in practice mode until you fix: "
                    + "; ".join(blockers))
            if await _notice(session_factory, "live_blocked", token, now, extra=_history("blocked", text, now)):
                notify(settings, Alert("autopilot_blocked", "Autopilot cannot send live yet",
                                       f"{len(blockers)} setup item{'s' if len(blockers) != 1 else ''} still block "
                                       "live sending. Open Setup in the dashboard to finish them."),
                       session_factory=session_factory)
    if config.paid_budget_usd_per_day > 0:
        async with session_factory() as session:
            spent = await paid_cost_today(session, now)
        if spent >= config.paid_budget_usd_per_day:
            await _notice(session_factory, "budget", day, now, extra=_history(
                "budget", f"Today's budget for paid lookups (${config.paid_budget_usd_per_day:.2f}) is spent; "
                          "autopilot campaigns use free sources until tomorrow.", now))


async def _claim_run(session_factory: async_sessionmaker[AsyncSession], campaign_id: str, expected: str | None,
                     handled_at: datetime | None, outcome: str, now: datetime, extra: Extra | None = None) -> bool:
    """Compare-and-set a run's outcome from ``expected`` (and its ``handled_at``) to ``outcome``."""
    async with session_factory() as session:
        conditions = [AutopilotRun.campaign_id == campaign_id,
                      AutopilotRun.outcome.is_(None) if expected is None else AutopilotRun.outcome == expected]
        if expected is not None:
            conditions.append(AutopilotRun.handled_at.is_(None) if handled_at is None
                              else AutopilotRun.handled_at == handled_at)
        result = await session.execute(update(AutopilotRun).where(*conditions)
                                       .values(outcome=outcome, handled_at=now)
                                       .execution_options(synchronize_session=False))
        if int(getattr(result, "rowcount", 0) or 0) != 1:
            await session.rollback()
            return False
        if extra is not None:
            await extra(session)
        await session.commit()
        return True


#: Run outcomes: rehearsed in practice mode (``rehearsed``: DRY_RUN was on; ``blocked``: live was wanted but
#: blocked). Both are pitched again, live, once DRY_RUN is off and nothing blocks live sending.
REHEARSED = ("rehearsed", "blocked")
#: Outcomes of a campaign that did not complete; one the owner resumed to completion is handled like a new one.
UNFINISHED = ("failed", "cancelled")


async def _handle_finished(settings: Settings, session_factory: async_sessionmaker[AsyncSession],
                           config: AutopilotConfig, now: datetime, result: TickResult) -> None:
    async with session_factory() as session:
        rows = (await session.execute(
            select(AutopilotRun.campaign_id, AutopilotRun.outcome, AutopilotRun.handled_at, AutopilotRun.region,
                   AutopilotRun.profession, Campaign.status, Campaign.error)
            .join(Campaign, Campaign.id == AutopilotRun.campaign_id)
            .where(Campaign.status.in_(FINISHED),
                   or_(AutopilotRun.outcome.is_(None), AutopilotRun.outcome.in_([*REHEARSED, "pitching"]),
                       and_(AutopilotRun.outcome.in_(UNFINISHED), Campaign.status == CampaignStatus.COMPLETED)))
            .order_by(AutopilotRun.started_at))).all()
    if not rows:
        return
    live_wanted = not settings.dry_run
    blockers: list[str] | None = None
    going_live = 0
    for campaign_id, outcome, handled_at, region, prof, raw_status, error in rows:
        what = f"{label_for(prof)} in {region}"
        status = CampaignStatus(raw_status)
        first_finish = outcome is None or outcome in UNFINISHED  # resumed by the owner after a failure: news too
        if outcome == "pitching" and handled_at is not None and now - handled_at < PITCH_RETRY_AFTER:
            continue  # another process is pitching it (or crashed doing so: retried later)
        if status == CampaignStatus.FAILED:
            if outcome is None and await _claim_run(session_factory, campaign_id, None, None, "failed", now, extra=(
                    _history("failed", f"The {what} campaign failed: {(error or 'unknown error')[:300]}", now,
                             campaign_id))):
                result.handled += 1
            continue
        if status == CampaignStatus.CANCELLED:
            if outcome is None:
                await _claim_run(session_factory, campaign_id, None, None, "cancelled", now)
            continue
        if not config.pitch_after_complete:
            if first_finish and await _claim_run(session_factory, campaign_id, outcome, handled_at, "completed", now,
                                                 extra=_history("completed", await _completed_text(
                                                     session_factory, campaign_id, what), now, campaign_id)):
                result.handled += 1
            continue
        if blockers is None:
            async with session_factory() as session:
                blockers = await current_live_blockers(session, settings) if live_wanted else []
        live = live_wanted and not blockers
        if outcome in REHEARSED:
            if not live:
                continue  # rehearsed already; pitched live once DRY_RUN is off and the blockers are cleared
            if going_live == 0:
                count = sum(1 for row in rows if row[1] in REHEARSED and CampaignStatus(row[5])
                            == CampaignStatus.COMPLETED)
                await add_history(session_factory, "pitched",
                                  f"You are live: the businesses of {count} campaign{'s' if count != 1 else ''} "
                                  "rehearsed in practice mode now have live first pitches waiting for your approval "
                                  "(approve them in small batches; nothing from practice mode is sent live on its "
                                  "own).", now)
            going_live += 1
        completed_extra = (_history("completed", await _completed_text(session_factory, campaign_id, what), now,
                                    campaign_id) if first_finish else None)
        if not await _claim_run(session_factory, campaign_id, outcome, handled_at, "pitching", now,
                                extra=completed_extra):
            continue
        await _pitch(settings, session_factory, config, campaign_id, what, live=live, live_wanted=live_wanted,
                     blockers=blockers, now=now, result=result)


async def _completed_text(session_factory: async_sessionmaker[AsyncSession], campaign_id: str, what: str) -> str:
    async with session_factory() as session:
        found = int(await session.scalar(select(func.count()).select_from(BusinessLead)
                                         .where(BusinessLead.campaign_id == campaign_id)) or 0)
        previews = int(await session.scalar(
            select(func.count(func.distinct(LeadTransition.lead_id)))
            .join(BusinessLead, BusinessLead.id == LeadTransition.lead_id)
            .where(BusinessLead.campaign_id == campaign_id, LeadTransition.to_state == LeadState.PREVIEW_BUILT)) or 0)
    return (f"Finished {what}: {found} business{'es' if found != 1 else ''} checked, {previews} preview "
            f"website{'s' if previews != 1 else ''} built.")


async def _pitch(settings: Settings, session_factory: async_sessionmaker[AsyncSession], config: AutopilotConfig,
                 campaign_id: str, what: str, *, live: bool, live_wanted: bool, blockers: list[str], now: datetime,
                 result: TickResult) -> None:
    mode: PitchMode = "live" if live else "dry_run"
    approve = config.auto_approve or not settings.require_approval
    try:
        summary = await pitch_campaign(session_factory, campaign_id, settings, mode=mode, approve_messages=approve,
                                       now=now)
    except LiveNotReady as exc:  # a blocker appeared since the check: rehearse instead next time
        await _set_outcome(session_factory, campaign_id, "blocked", now, _history(
            "blocked", f"Could not pitch {what} live: " + "; ".join(exc.blockers), now, campaign_id))
        return
    except Exception as exc:  # left "pitching": retried after PITCH_RETRY_AFTER
        await record_error(session_factory, "autopilot", f"pitching a finished campaign failed ({type(exc).__name__})")
        return
    detail = _pitch_detail(summary)
    if live or not live_wanted:
        # A practice-mode pitch is "rehearsed": it is pitched again, live, once the owner goes live.
        await _set_outcome(session_factory, campaign_id, "pitched" if live else "rehearsed", now, _history(
            "pitched", f"Pitched {what}{' live' if live else ' in practice mode'}: {detail}.", now, campaign_id))
        result.pitched += 1
        return
    await _set_outcome(session_factory, campaign_id, "blocked", now, _history(
        "blocked", f"Rehearsed {what} in practice mode ({detail}) because live sending is blocked: "
                   + "; ".join(blockers), now, campaign_id))
    result.pitched += 1


def _pitch_detail(summary: PitchSummary) -> str:
    held = summary.held
    waiting = held.get("AWAITING_APPROVAL", 0)
    parts = []
    if summary.sent:
        parts.append(f"{summary.sent} email{'s' if summary.sent != 1 else ''} sent")
    if summary.sent_dry_run:
        parts.append(f"{summary.sent_dry_run} recorded in practice mode (nothing sent)")
    if waiting:
        parts.append(f"{waiting} waiting for your approval")
    if summary.call_tasks:
        parts.append(f"{summary.call_tasks} to call")
    if held.get("OUTSIDE_SEND_WINDOW"):
        parts.append(f"{held['OUTSIDE_SEND_WINDOW']} waiting for the weekday send window")
    if held.get("DEFERRED"):
        parts.append(f"{held['DEFERRED']} waiting for tomorrow's daily limit")
    return ", ".join(parts) if parts else "nobody new to contact"


async def _pitch_waiting(settings: Settings, session_factory: async_sessionmaker[AsyncSession],
                         config: AutopilotConfig, now: datetime, result: TickResult) -> None:
    """Pitch the ready businesses of RUNNING autopilot campaigns whose only remaining work is retries that are not due
    (:func:`wse.app.pipeline.waiting_on_retries`), instead of holding them until the last retry settles. The same
    mode rules as a finished campaign apply (live only when nothing blocks it, otherwise practice mode); the run's
    outcome is left alone, so the campaign is still pitched, for the stragglers, when it completes. A pass that
    queues, approves and sends nothing new is not recorded (the tick repeats every minute)."""
    if not config.pitch_after_complete:
        return
    async with session_factory() as session:
        runs = (await session.execute(
            select(AutopilotRun.campaign_id, AutopilotRun.region, AutopilotRun.profession)
            .join(Campaign, Campaign.id == AutopilotRun.campaign_id)
            .where(Campaign.status == CampaignStatus.RUNNING, AutopilotRun.outcome.is_(None))
            .order_by(AutopilotRun.started_at))).all()
    live_wanted = not settings.dry_run
    blockers: list[str] | None = None
    for campaign_id, region, prof in runs:
        async with session_factory() as session:
            campaign = await session.get(Campaign, campaign_id)
            wait = None if campaign is None else await waiting_on_retries(session, campaign, settings, now)
        if wait is None:
            continue
        if blockers is None:
            async with session_factory() as session:
                blockers = await current_live_blockers(session, settings) if live_wanted else []
        live = live_wanted and not blockers
        try:
            summary = await pitch_campaign(session_factory, campaign_id, settings, mode="live" if live else "dry_run",
                                           approve_messages=config.auto_approve or not settings.require_approval,
                                           lead_ids=wait.ready, now=now)
        except LiveNotReady:
            continue  # a blocker appeared: the finished campaign's pitch reports it
        except Exception as exc:
            await record_error(session_factory, "autopilot",
                               f"pitching a waiting campaign failed ({type(exc).__name__})", now=now)
            continue
        if not (summary.queued or summary.approved or summary.sent or summary.sent_dry_run):
            continue
        what = f"{label_for(prof)} in {region}"
        others = f"{wait.waiting} business{'es' if wait.waiting != 1 else ''}"
        await add_history(session_factory, "pitched",
                          f"Pitched the ready businesses of {what}{' live' if live else ' in practice mode'} while "
                          f"{others} wait{'s' if wait.waiting == 1 else ''} for a website check to be retried: "
                          f"{_pitch_detail(summary)}.", now, campaign_id)
        result.pitched += 1


async def _set_outcome(session_factory: async_sessionmaker[AsyncSession], campaign_id: str, outcome: str,
                       now: datetime, extra: Extra | None = None) -> None:
    async with session_factory() as session:
        await session.execute(update(AutopilotRun).where(AutopilotRun.campaign_id == campaign_id,
                                                         AutopilotRun.outcome == "pitching")
                              .values(outcome=outcome, handled_at=now).execution_options(synchronize_session=False))
        if extra is not None:
            await extra(session)
        await session.commit()


async def approve_drafts(session: AsyncSession, settings: Settings) -> int:
    """With the autopilot on and its auto-approve switched on: approve the QUEUED follow-ups (touch 2 and later) and
    after-sale welcome emails of autopilot campaigns, in the mode the campaign sends in (a dry-run message of a
    live campaign is left for the owner). Messages carrying an error (put back for a human, for example "not
    delivered") and leads whose website claim is being re-checked wait. First touches are approved by the pitch.
    Called by the scheduler right after it drafts follow-ups. Does not commit; returns how many were approved."""
    config = await load_config(session)
    if not (config.enabled and config.auto_approve):
        return 0
    rows = (await session.execute(
        select(OutreachMessage.id, OutreachMessage.dry_run, Campaign, BusinessLead)
        .join(AutopilotRun, AutopilotRun.campaign_id == OutreachMessage.campaign_id)
        .join(Campaign, Campaign.id == OutreachMessage.campaign_id)
        .join(BusinessLead, BusinessLead.id == OutreachMessage.lead_id)
        .where(OutreachMessage.status == OutreachStatus.QUEUED, OutreachMessage.channel == Channel.EMAIL,
               OutreachMessage.error.is_(None), OutreachMessage.sent_at.is_(None),
               or_(OutreachMessage.touch > 1, OutreachMessage.variant == VARIANT_WELCOME)))).all()
    ids = [message_id for message_id, dry_run, campaign, lead in rows
           if bool(dry_run) == campaign_settings(campaign, settings).dry_run and not reverify_pending(lead)]
    return await approve(session, ids)


async def run_now(settings: Settings, session_factory: async_sessionmaker[AsyncSession], queue: JobQueue, *,
                  now: datetime | None = None) -> TickResult:
    """Start the next due campaigns at once, within the limits (``POST /api/autopilot/run-now``)."""
    result = await autopilot_tick(settings, session_factory, queue, now=now, force=True, handle_finished=False)
    if result.started:
        async with session_factory() as session:
            config = await load_config(session)
        if not config.enabled:
            result.message += (" Autopilot itself is off, so these campaigns will not be pitched automatically; "
                               "pitch them from their campaign page or switch autopilot on.")
    return result


# ------------------------------------------------------------------------------------------------ status document
async def describe(session: AsyncSession, settings: Settings, *, now: datetime | None = None) -> dict[str, Any]:
    """The ``GET /api/autopilot`` document."""
    now = now or utcnow()
    config = await load_config(session)
    runtime = await _runtime(session)
    running = await running_ids(session)
    holding = len(await holding_ids(session, settings)) if running else 0
    pairs = await pair_queue(session, config, now)
    started_today = await started_since(session, day_start(now))
    last_run_at = await session.scalar(select(func.max(AutopilotRun.started_at)))
    blockers = await current_live_blockers(session, settings) if not settings.dry_run else []
    state, message, next_run_at = _state(config, settings, running, holding, started_today, pairs, blockers, runtime,
                                         now)
    return {
        **config.as_dict(),
        "status": {"state": state, "message": message, "next_run_at": next_run_at, "running_campaign_ids": running,
                   "last_run_at": last_run_at, "today": await today_stats(session, now)},
        "queue": [p.as_dict() for p in pairs],
        "history": await history_items(session, HISTORY_LIMIT),
    }


def _state(config: AutopilotConfig, settings: Settings, running: Sequence[str], holding: int, started_today: int,
           pairs: Sequence[PairInfo], blockers: Sequence[str], runtime: Mapping[str, Any], now: datetime
           ) -> tuple[str, str, datetime | None]:
    """``holding``: how many of the ``running`` campaigns use up a ``max_running`` slot (:func:`holding_ids`)."""
    if not config.enabled:
        hint = "Turn it on to find, build and pitch on its own." if config.configured else (
            "Add the areas and trades you want, then turn it on.")
        return "off", f"Autopilot is off. {hint}", None
    if not config.configured:
        return "blocked", "Add at least one area and one trade so autopilot knows where to look.", None
    if settings.dry_run:
        mode = (" Practice mode (dry run) is on: pitches are recorded, nothing is sent; businesses found now are "
                "emailed for real once you go live.")
    elif blockers:
        mode = (f" Live sending is blocked by {len(blockers)} setup item{'s' if len(blockers) != 1 else ''}, so "
                "pitches are rehearsed in practice mode.")
    else:
        mode = " Live: approvals, the daily limit and the send window still apply."
    if search_key_unused(config, settings):
        mode += (" Your web-search key is not used while the daily budget for paid lookups is $0: businesses "
                 "are checked with the free checks only.")
    interval = timedelta(seconds=max(1.0, settings.scheduler_interval_s))
    last_tick = _parse(runtime.get("last_tick_at"))
    next_tick = max(now, last_tick + interval) if last_tick is not None else now
    due = [p for p in pairs if p.due]
    free = min(config.max_running - holding, config.daily_new_campaigns - started_today)
    if running:
        n = len(running)
        text = f"Working on {n} campaign{'s' if n != 1 else ''} right now."
        return "running", text + mode, next_tick if free > 0 and due else None
    if started_today >= config.daily_new_campaigns:
        tomorrow = day_start(now) + timedelta(days=1)
        return "waiting", _waiting_message(config, 0, started_today, pairs, now) + mode, tomorrow
    if not due:
        upcoming = [p.next_due_at for p in pairs if p.next_due_at is not None]
        return "waiting", _waiting_message(config, 0, started_today, pairs, now) + mode, min(upcoming, default=None)
    return "idle", "Ready: the next campaign starts within a minute." + mode, next_tick


__all__ = [
    "BOUNDS", "EDITABLE", "HISTORY_KINDS", "MARKER", "REHEARSED", "RETRY_AFTER", "AutopilotConfig",
    "AutopilotValidationError", "PairInfo", "TickResult", "add_history", "approve_drafts", "autopilot_enabled",
    "autopilot_tick", "day_start", "delivered_lead_ids", "describe", "history_items", "live_allowed", "load_config",
    "pair_queue", "paid_cost_today", "paid_lookups_allowed", "region_key", "run_now", "running_ids",
    "search_key_unused", "today_stats", "update_config", "validate_changes", "without_paid",
]
