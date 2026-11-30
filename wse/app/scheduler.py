"""The periodic scheduler: one ``scheduler_tick`` job every ``SCHEDULER_INTERVAL_S`` (default 60 s).

A tick

1. enqueues ``campaign_run`` for every CREATED or RUNNING campaign (deterministic job ids make this a no-op while a
   run is queued or running). This resumes campaigns after a restart, runs verify retries and re-checks once they
   are due, and finishes campaigns whose last pending lead completed;
   (Another process holding a campaign's run lease makes that run a no-op, so the API, a worker and a CLI run on
   one database never run a campaign twice.)
2. drafts due follow-ups (Phase 5 :func:`~wse.app.outreach.schedule_followups`);
3. settles sends that were interrupted mid-flight (process killed or stopped): a claim older than
   :data:`~wse.app.outreach.orchestrator.STALE_CLAIM_AFTER` becomes FAILED "delivery unknown" for the operator to
   resolve (a dry-run claim is released);
4. sends APPROVED, due messages per campaign with Phase 5 :func:`~wse.app.outreach.send_due`: dry run or live
   exactly as Phase 5 decides from the settings, with DRY_RUN forced on for a campaign created as a dry run.
   CANCELLED campaigns (including finished campaigns the operator cancelled to stop their outreach) send nothing.

Where it runs: without ``REDIS_URL`` the API process (``uvicorn api.main:app``) runs :func:`run_scheduler` next to
its in-process queue; with ``REDIS_URL`` the ARQ worker (``python -m wse.app.worker``) runs the tick as a cron job.
"""
from __future__ import annotations

import asyncio
import contextlib
import logging
from dataclasses import asdict, dataclass
from datetime import datetime

from sqlalchemy import or_, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from .models import Campaign, CampaignStatus, Channel, OutreachMessage, OutreachStatus, utcnow
from .outreach.orchestrator import release_stale_claims, schedule_followups, send_due
from .pipeline import campaign_settings, enqueue_campaign
from .queue import JobContext, JobQueue, job
from .settings import Settings

log = logging.getLogger("wse.app.scheduler")

SCHEDULER_JOB = "scheduler_tick"
#: Fixed job id: at most one tick is queued or running at a time.
SCHEDULER_JOB_ID = "scheduler_tick"


@dataclass
class TickReport:
    campaigns_enqueued: int = 0
    followups: int = 0
    sent: int = 0
    sent_dry_run: int = 0
    blocked: int = 0
    failed: int = 0
    stale_claims: int = 0
    errors: int = 0


async def run_tick(settings: Settings, session_factory: async_sessionmaker[AsyncSession], queue: JobQueue, *,
                   now: datetime | None = None) -> TickReport:
    """One scheduler pass (see the module docstring). Each part is isolated: a failure is logged and counted."""
    now = now or utcnow()
    report = TickReport()
    try:
        async with session_factory() as session:
            active = list(await session.scalars(select(Campaign.id).where(
                Campaign.status.in_([CampaignStatus.CREATED, CampaignStatus.RUNNING])).order_by(Campaign.created_at)))
        for campaign_id in active:
            if await enqueue_campaign(queue, campaign_id):
                report.campaigns_enqueued += 1
    except Exception as exc:
        report.errors += 1
        log.error("scheduler: resuming campaigns failed (%s)", type(exc).__name__)
    try:
        async with session_factory() as session:
            report.followups = len(await schedule_followups(session, settings, now=now))
            await session.commit()
    except Exception as exc:
        report.errors += 1
        log.error("scheduler: follow-ups failed (%s)", type(exc).__name__)
    try:
        async with session_factory() as session:
            report.stale_claims = await release_stale_claims(session, now=now)
            await session.commit()
    except Exception as exc:
        report.errors += 1
        log.error("scheduler: settling interrupted sends failed (%s)", type(exc).__name__)
    try:
        await _send(settings, session_factory, now, report)
    except Exception as exc:
        report.errors += 1
        log.error("scheduler: sending failed (%s)", type(exc).__name__)
    if report.campaigns_enqueued or report.followups or report.sent or report.sent_dry_run or report.errors:
        log.info("scheduler tick: %s", asdict(report))
    return report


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
            if campaign is None or campaign.status == CampaignStatus.CANCELLED:
                continue
            sent = await send_due(session, campaign_settings(campaign, settings), now=now, campaign_id=campaign_id)
        report.sent += sent.sent
        report.sent_dry_run += sent.sent_dry_run
        report.blocked += sent.blocked
        report.failed += sent.failed


@job(SCHEDULER_JOB)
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


__all__ = ["SCHEDULER_JOB", "SCHEDULER_JOB_ID", "TickReport", "run_scheduler", "run_tick", "scheduler_tick"]
