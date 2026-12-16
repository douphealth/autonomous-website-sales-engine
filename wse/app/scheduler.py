"""The periodic scheduler: one ``scheduler_tick`` job every ``SCHEDULER_INTERVAL_S`` (default 60 s).

A tick

1. enqueues ``campaign_run`` for every CREATED or RUNNING campaign (deterministic job ids make this a no-op while a
   run is queued or running). This resumes campaigns after a restart, runs verify retries and re-checks once they
   are due, and finishes campaigns whose last pending lead completed;
   (Another process holding a campaign's run lease makes that run a no-op, so the API, a worker and a CLI run on
   one database never run a campaign twice.)
2. drafts due follow-ups (Phase 5 :func:`~wse.app.outreach.schedule_followups`); with the autopilot on and its
   auto-approve switched on, follow-ups and welcome emails of autopilot campaigns are approved right away
   (:func:`~wse.app.autopilot.approve_drafts`);
3. settles sends that were interrupted mid-flight (process killed or stopped): a claim older than
   :data:`~wse.app.outreach.orchestrator.STALE_CLAIM_AFTER` becomes FAILED "delivery unknown" for the operator to
   resolve (a dry-run claim is released);
4. sends APPROVED, due messages per campaign with Phase 5 :func:`~wse.app.outreach.send_due`: dry run or live
   exactly as Phase 5 decides from the settings, with DRY_RUN forced on for a campaign created as a dry run.
   CANCELLED campaigns (including finished campaigns the operator cancelled to stop their outreach) send nothing
   but the welcome email of a customer who paid;
5. runs the autopilot (:func:`~wse.app.autopilot.autopilot_tick`: pitch finished autopilot campaigns, start the next
   due ones; a no-op while it is off);
6. makes the daily SQLite backup when one is due (:func:`~wse.app.backups.maybe_daily_backup`) and, on any
   database, prunes old error and backup events once a day (:func:`maybe_daily_prune`);
7. records the tick (``system_state["scheduler"]``: time and error count, for ``GET /api/system``); each failing part
   is also kept as a recent error.

The tick starts from the effective settings (:func:`~wse.app.settings_store.effective_settings`: the dashboard's
values over the environment, read at the start of every tick), so a change made in the dashboard applies from the next
tick on, in the API process and in an ARQ worker alike.

Where it runs: without ``REDIS_URL`` the API process (``uvicorn api.main:app``) runs :func:`run_scheduler` next to
its in-process queue; with ``REDIS_URL`` the ARQ worker (``python -m wse.app.worker``) runs the tick as a cron job.
"""
from __future__ import annotations

import asyncio
import contextlib
import logging
from dataclasses import asdict, dataclass
from datetime import datetime
from pathlib import Path

from sqlalchemy import or_, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from .alerts import prune_events, record_error
from .autopilot import approve_drafts, autopilot_tick
from .backups import maybe_daily_backup
from .models import Campaign, CampaignStatus, Channel, OutreachMessage, OutreachStatus, SystemState, utcnow
from .outreach.mailbox import poll_mailbox
from .outreach.orchestrator import release_stale_claims, schedule_followups, send_due
from .outreach.templates import VARIANT_WELCOME
from .pipeline import campaign_job_id, campaign_settings, enqueue_campaign, lease_expired
from .previews.cloudflare import unpublish_removed
from .queue import JobContext, JobQueue, job
from .registry import link_unlinked
from .settings import Settings
from .settings_store import effective_settings
from .spend import sweep_stale_reservations

log = logging.getLogger("wse.app.scheduler")

SCHEDULER_JOB = "scheduler_tick"
#: Fixed job id: at most one tick is queued or running at a time.
SCHEDULER_JOB_ID = "scheduler_tick"


@dataclass
class TickReport:
    campaigns_enqueued: int = 0
    followups: int = 0
    auto_approved: int = 0
    sent: int = 0
    sent_dry_run: int = 0
    blocked: int = 0
    failed: int = 0
    stale_claims: int = 0
    stale_runs: int = 0
    autopilot_started: int = 0
    autopilot_pitched: int = 0
    backups: int = 0
    pruned: int = 0
    stale_reservations: int = 0
    unpublished: int = 0
    linked: int = 0
    mailbox: int = 0
    errors: int = 0


async def run_tick(settings: Settings, session_factory: async_sessionmaker[AsyncSession], queue: JobQueue, *,
                   now: datetime | None = None, data_dir: Path | None = None) -> TickReport:
    """One scheduler pass (see the module docstring). Each part is isolated: a failure is logged, counted and kept
    as a recent error. ``data_dir`` (default ``WSE_DATA_DIR``) holds the backups and the settings key file."""
    now = now or utcnow()
    report = TickReport()
    settings = await effective_settings(session_factory, settings, data_dir=data_dir)
    problems: list[str] = []
    try:  # before sending: the cross-campaign opt-out and contact checks need every lead linked to its business
        async with session_factory() as session:
            report.linked = await link_unlinked(session)
    except Exception as exc:
        report.errors += 1
        problems.append(f"linking leads to the business registry failed ({type(exc).__name__})")
        log.error("scheduler: linking leads to the business registry failed (%s)", type(exc).__name__)
    try:  # before sending: a bounce or opt-out in the pitch mailbox stops the next message to that address
        polled = await poll_mailbox(settings, session_factory, now=now)
        report.mailbox = polled.relevant if polled is not None else 0
    except Exception as exc:
        report.errors += 1
        problems.append(f"reading the pitch mailbox for bounces and replies failed ({type(exc).__name__})")
        log.error("scheduler: reading the pitch mailbox failed (%s)", type(exc).__name__)
    try:
        async with session_factory() as session:
            active = list((await session.execute(select(Campaign.id, Campaign.limits).where(
                Campaign.status.in_([CampaignStatus.CREATED, CampaignStatus.RUNNING]))
                .order_by(Campaign.created_at))).all())
        release_stale = getattr(queue, "release_stale", None)  # Redis (ARQ) only
        for campaign_id, limits in active:
            if release_stale is not None and lease_expired(limits, now) \
                    and await release_stale(campaign_job_id(campaign_id)):
                report.stale_runs += 1
                log.warning("scheduler: campaign %s: its worker stopped mid-run; resuming it now", campaign_id)
            if await enqueue_campaign(queue, campaign_id):
                report.campaigns_enqueued += 1
    except Exception as exc:
        report.errors += 1
        problems.append(f"resuming campaigns failed ({type(exc).__name__})")
        log.error("scheduler: resuming campaigns failed (%s)", type(exc).__name__)
    try:
        async with session_factory() as session:
            report.followups = len(await schedule_followups(session, settings, now=now))
            # The autopilot's "approve messages automatically" covers its follow-ups and welcome emails too.
            report.auto_approved = await approve_drafts(session, settings)
            await session.commit()
    except Exception as exc:
        report.errors += 1
        problems.append(f"drafting follow-ups failed ({type(exc).__name__})")
        log.error("scheduler: follow-ups failed (%s)", type(exc).__name__)
    try:
        async with session_factory() as session:
            report.stale_claims = await release_stale_claims(session, now=now)
            await session.commit()
    except Exception as exc:
        report.errors += 1
        problems.append(f"settling interrupted sends failed ({type(exc).__name__})")
        log.error("scheduler: settling interrupted sends failed (%s)", type(exc).__name__)
    try:
        await _send(settings, session_factory, now, report)
    except Exception as exc:
        report.errors += 1
        problems.append(f"sending failed ({type(exc).__name__})")
        log.error("scheduler: sending failed (%s)", type(exc).__name__)
    try:
        auto = await autopilot_tick(settings, session_factory, queue, now=now)
        report.autopilot_started, report.autopilot_pitched = len(auto.started), auto.pitched
    except Exception as exc:
        report.errors += 1
        problems.append(f"autopilot failed ({type(exc).__name__})")
        log.error("scheduler: autopilot failed (%s)", type(exc).__name__)
    try:
        backup = await maybe_daily_backup(settings, session_factory, data_dir=data_dir, now=now)
        if backup is not None:
            report.backups += 1 if backup.ok else 0
    except Exception as exc:
        report.errors += 1
        problems.append(f"the daily backup failed ({type(exc).__name__})")
        log.error("scheduler: backup failed (%s)", type(exc).__name__)
    try:
        # Cheap when nothing is published (one query); calls Cloudflare only when a public copy must come down.
        report.unpublished = await unpublish_removed(session_factory, settings)
    except Exception as exc:
        report.errors += 1
        problems.append(f"taking down removed public previews failed ({type(exc).__name__}: {str(exc)[:160]})")
        log.error("scheduler: unpublishing previews failed (%s)", type(exc).__name__)
    try:  # reservations a crashed or killed call never settled: kept counted, no longer shown as in flight
        report.stale_reservations = await sweep_stale_reservations(session_factory, now=now)
    except Exception as exc:
        report.errors += 1
        problems.append(f"closing stale budget reservations failed ({type(exc).__name__})")
        log.error("scheduler: closing stale budget reservations failed (%s)", type(exc).__name__)
    try:
        report.pruned = await maybe_daily_prune(session_factory, now)
    except Exception as exc:
        report.errors += 1
        problems.append(f"pruning old events failed ({type(exc).__name__})")
        log.error("scheduler: pruning failed (%s)", type(exc).__name__)
    for problem in problems:
        await record_error(session_factory, "scheduler", problem, now=now)
    await _record_tick(session_factory, now, report)
    if (report.campaigns_enqueued or report.followups or report.sent or report.sent_dry_run or report.errors
            or report.autopilot_started or report.autopilot_pitched):
        log.info("scheduler tick: %s", asdict(report))
    return report


SCHEDULER_STATE_KEY = "scheduler"


async def _record_tick(session_factory: async_sessionmaker[AsyncSession], now: datetime, report: TickReport) -> None:
    """``system_state["scheduler"]`` = when the last tick ran and how many of its parts failed (best effort)."""
    try:
        async with session_factory() as session:
            row = await session.get(SystemState, SCHEDULER_STATE_KEY)
            value = {"last_tick_at": now.isoformat(), "errors": report.errors, "report": asdict(report)}
            if row is None:
                session.add(SystemState(key=SCHEDULER_STATE_KEY, value=value, version=1, updated_at=now))
            else:
                row.value, row.version, row.updated_at = value, row.version + 1, now
            await session.commit()
    except Exception as exc:
        log.warning("scheduler: could not record the tick (%s)", type(exc).__name__)


PRUNE_STATE_KEY = "maintenance"


async def maybe_daily_prune(session_factory: async_sessionmaker[AsyncSession], now: datetime) -> int:
    """Delete old error and backup events once per UTC day (any database: claimed with a compare-and-set on
    ``system_state["maintenance"]``, so one process prunes per day). Returns the rows removed (0 when not due)."""
    day = now.date().isoformat()
    async with session_factory() as session:
        row = await session.get(SystemState, PRUNE_STATE_KEY)
        value = dict(row.value or {}) if row is not None else {}
        if value.get("pruned_on") == day:
            return 0
        value["pruned_on"] = day
        if row is None:
            session.add(SystemState(key=PRUNE_STATE_KEY, value=value, version=1, updated_at=now))
        else:
            claimed = await session.execute(
                update(SystemState).where(SystemState.key == PRUNE_STATE_KEY, SystemState.version == row.version)
                .values(value=value, version=row.version + 1, updated_at=now)
                .execution_options(synchronize_session=False))
            if int(getattr(claimed, "rowcount", 0) or 0) != 1:
                return 0  # another process pruned today
        try:
            removed = await prune_events(session, now=now)
            await session.commit()
        except IntegrityError:  # another process created the row first: it prunes today
            await session.rollback()
            return 0
    return removed


async def _send(settings: Settings, session_factory: async_sessionmaker[AsyncSession], now: datetime,
                report: TickReport) -> None:
    async with session_factory() as session:
        due = list(await session.scalars(select(OutreachMessage.campaign_id).where(
            OutreachMessage.status == OutreachStatus.APPROVED, OutreachMessage.sent_at.is_(None),
            OutreachMessage.channel != Channel.CALL,
            or_(OutreachMessage.scheduled_at.is_(None), OutreachMessage.scheduled_at <= now)).distinct()))
    for campaign_id in sorted(due):
        async with session_factory() as session:
            campaign = await session.get(Campaign, campaign_id)
            if campaign is None:
                continue
            leads: list[str] | None = None
            if campaign.status == CampaignStatus.CANCELLED:
                # A cancelled campaign sends nothing, except the welcome email of a customer who paid (a payment
                # already cancelled that lead's pitches; suppression and the payment check still apply).
                leads = list(await session.scalars(select(OutreachMessage.lead_id).where(
                    OutreachMessage.campaign_id == campaign_id, OutreachMessage.status == OutreachStatus.APPROVED,
                    OutreachMessage.sent_at.is_(None), OutreachMessage.variant == VARIANT_WELCOME)))
                if not leads:
                    continue
            sent = await send_due(session, campaign_settings(campaign, settings), now=now, campaign_id=campaign_id,
                                  lead_ids=leads)
        report.sent += sent.sent
        report.sent_dry_run += sent.sent_dry_run
        report.blocked += sent.blocked
        report.failed += sent.failed


@job(SCHEDULER_JOB, own_worker=True)
async def scheduler_tick(ctx: JobContext) -> dict[str, int]:
    return asdict(await run_tick(ctx.settings, ctx.session_factory, ctx.queue))


async def run_scheduler(queue: JobQueue, settings: Settings, stop: asyncio.Event, *,
                        interval_s: float | None = None) -> None:
    """Enqueue a tick now and then every ``interval_s`` (default ``SCHEDULER_INTERVAL_S``) until ``stop`` is set."""
    interval = interval_s if interval_s is not None else settings.scheduler_interval_s
    while not stop.is_set():
        try:
            await queue.enqueue(SCHEDULER_JOB, job_id=SCHEDULER_JOB_ID)
        except RuntimeError:  # the queue was stopped
            return
        except Exception as exc:
            log.error("scheduler: could not enqueue a tick (%s)", type(exc).__name__)
        with contextlib.suppress(TimeoutError):
            await asyncio.wait_for(stop.wait(), interval)


__all__ = ["SCHEDULER_JOB", "SCHEDULER_JOB_ID", "TickReport", "maybe_daily_prune", "run_scheduler", "run_tick",
           "scheduler_tick"]
