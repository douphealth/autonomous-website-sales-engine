"""Command line for the campaign app.

    python -m wse.app.cli campaign --region "Austin, TX" --profession plumber [--max-leads N] [--wait]
                                   [--pitch dry_run] [--timeout SECONDS]
    python -m wse.app.cli status <campaign_id>
    python -m wse.app.cli professions

``campaign`` creates a campaign and starts its pipeline. With ``REDIS_URL`` the job goes to the ARQ worker
(``python -m wse.app.worker``) and ``--wait`` follows it; without Redis the pipeline runs in this process, which
therefore always waits. ``--pitch dry_run`` then runs a dry-run pitch (queue, approve and record every message;
nothing is sent). Output is aggregate progress and a funnel summary, one line at a time (flushed, so it shows up
in CI logs, ``tee`` and redirects as it happens): never business names or contact details. Exit code 0 when the
campaign completed, 1 when it failed, was cancelled or the wait timed out, 2 for bad input.

Without Redis this command drives only its own campaign (verify retries and re-checks as they fall due); it never
runs the global scheduler, so it sends nothing for other campaigns and drafts no follow-ups. It is safe next to a
running API on the same database: a campaign run takes a lease, so whichever process holds it runs the campaign
and the other waits (this command then just follows the progress).
"""
from __future__ import annotations

import argparse
import asyncio
import contextlib
import json
import sys
import time
from collections.abc import Callable, Sequence
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from . import db, professions
from .models import Campaign, CampaignStatus
from .outreach.pitch import pitch_campaign
from .pipeline import (
    TERMINAL_CAMPAIGN,
    PipelineDeps,
    campaign_snapshots,
    create_campaign,
    enqueue_campaign,
    ensure_schema,
    get_deps,
)
from .queue import ArqQueue, InProcessQueue, JobQueue, autodiscover
from .settings import Settings, get_settings
from .taxonomy import SOURCES

Out = Callable[[str], Any]
FUNNEL_LABELS = (("discovered", "discovered"), ("verifying", "verifying"), ("active_no_site", "no-site"),
                 ("preview_built", "preview"), ("enriched", "enriched"), ("outreach_queued", "queued"),
                 ("pitched", "pitched"), ("replied", "replied"), ("closed", "closed"),
                 ("disqualified", "disqualified"))


def _positive_int(raw: str) -> int:
    value = int(raw)
    if value < 1:
        raise argparse.ArgumentTypeError("must be at least 1")
    return value


def _positive_float(raw: str) -> float:
    value = float(raw)
    if not value > 0:
        raise argparse.ArgumentTypeError("must be greater than 0")
    return value


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="python -m wse.app.cli",
                                     description="Region + Profession campaign app: create and follow campaigns.")
    sub = parser.add_subparsers(dest="command", required=True)
    campaign = sub.add_parser("campaign", help="create a campaign and run its pipeline")
    campaign.add_argument("--region", required=True,
                          help='city, county, postal code or bbox "min_lon,min_lat,max_lon,max_lat"')
    campaign.add_argument("--profession", required=True, help="profession key or alias (see: professions)")
    campaign.add_argument("--name", help="campaign name (default: profession and region)")
    campaign.add_argument("--max-leads", type=_positive_int, help="keep at most N live leads")
    campaign.add_argument("--limits", help="extra campaign limits as a JSON object, e.g. '{\"min_confidence\": 60}'")
    campaign.add_argument("--wait", action="store_true", help="follow the campaign until it finishes")
    campaign.add_argument("--pitch", choices=["dry_run"],
                          help="after completion, run a dry-run pitch (messages are recorded, never sent)")
    campaign.add_argument("--timeout", type=_positive_float, help="stop waiting after this many seconds")
    campaign.add_argument("--poll", type=_positive_float, default=2.0, help="seconds between progress checks")
    status = sub.add_parser("status", help="print a campaign's funnel")
    status.add_argument("campaign_id")
    sub.add_parser("professions", help="list the professions a campaign can target")
    return parser


def join_option_values(argv: Sequence[str], options: Sequence[str] = ("--region",)) -> list[str]:
    """``--region -97.8,30.2,-97.6,30.4`` -> ``--region=-97.8,...``: argparse would read a bbox that starts with a
    minus sign as another option."""
    out: list[str] = []
    items = list(argv)
    i = 0
    while i < len(items):
        item = items[i]
        if item in options and i + 1 < len(items) and items[i + 1].startswith("-") and items[i + 1][1:2].isdigit():
            out.append(f"{item}={items[i + 1]}")
            i += 2
            continue
        out.append(item)
        i += 1
    return out


def funnel_line(snapshot: dict[str, Any], elapsed_s: float) -> str:
    funnel = snapshot["funnel"]
    parts = " | ".join(f"{label} {int(funnel.get(key, 0))}" for key, label in FUNNEL_LABELS)
    return f"[{elapsed_s:6.0f}s] {snapshot['status']:<9} {parts}"


def summary_lines(snapshot: dict[str, Any], elapsed_s: float | None = None) -> list[str]:
    """Aggregate funnel summary of a campaign snapshot (counts only)."""
    lines = [f"campaign {snapshot['id']}: {snapshot['status']} ({snapshot['profession_label']}, region "
             f"{snapshot['region_label'] or snapshot['region_query']}, dry_run={snapshot['dry_run']})"]
    if snapshot.get("error"):
        lines.append(f"  error: {snapshot['error']}")
    lines.append("  funnel now:   " + ", ".join(f"{k} {v}" for k, v in snapshot["funnel"].items()))
    lines.append("  ever reached: " + ", ".join(f"{k} {v}" for k, v in snapshot["stages"].items()))
    if snapshot["disqualified_by_reason"]:
        lines.append("  disqualified: " + ", ".join(f"{k} {v}" for k, v in snapshot["disqualified_by_reason"].items()))
    if snapshot.get("sources"):
        lines.append("  sources:      " + ", ".join(
            f"{name} {info['status']} found={info['found']} requests={info['requests']}"
            for name, info in snapshot["sources"].items()))
    lines.append("  messages:     " + ", ".join(f"{k} {v}" for k, v in snapshot["messages"].items()))
    cost = f"  cost:         USD {snapshot['cost_usd']:.4f}"
    if elapsed_s is not None:
        cost += f"   elapsed {elapsed_s:.0f}s"
    lines.append(cost)
    return lines


async def _snapshot(session_factory: async_sessionmaker[AsyncSession], campaign_id: str) -> dict[str, Any] | None:
    async with session_factory() as session:
        campaign = await session.get(Campaign, campaign_id)
        if campaign is None:
            return None
        return (await campaign_snapshots(session, [campaign]))[0]


async def follow(session_factory: async_sessionmaker[AsyncSession], campaign_id: str, out: Out, *,
                 poll_s: float = 2.0, timeout_s: float | None = None) -> dict[str, Any] | None:
    """Print a progress line whenever the funnel changes until the campaign finishes (or ``timeout_s``)."""
    started = time.monotonic()
    last = ""
    while True:
        snapshot = await _snapshot(session_factory, campaign_id)
        if snapshot is None:
            return None
        key = json.dumps([snapshot["status"], snapshot["funnel"]], sort_keys=True)
        if key != last:
            out(funnel_line(snapshot, time.monotonic() - started))
            last = key
        if CampaignStatus(snapshot["status"]) in TERMINAL_CAMPAIGN:
            return snapshot
        if timeout_s is not None and time.monotonic() - started >= timeout_s:
            out(f"stopped waiting after {timeout_s:.0f}s; the campaign keeps running (resume it from the API)")
            return snapshot
        await asyncio.sleep(poll_s)


def _limits(args: argparse.Namespace) -> dict[str, Any]:
    limits: dict[str, Any] = {}
    if args.limits:
        parsed = json.loads(args.limits)
        if not isinstance(parsed, dict):
            raise ValueError("--limits must be a JSON object")
        limits.update(parsed)
    if args.max_leads is not None:
        limits["max_leads"] = args.max_leads
    return limits


async def _campaign(args: argparse.Namespace, settings: Settings, session_factory: async_sessionmaker[AsyncSession],
                    out: Out, deps: PipelineDeps) -> int:
    try:
        limits = _limits(args)
        async with session_factory() as session:
            campaign = await create_campaign(session, region=args.region, profession=args.profession,
                                             name=args.name, dry_run=True, limits=limits)
            await session.commit()
            campaign_id, label = campaign.id, professions.get(campaign.profession).label
    except ValueError as exc:
        out(f"error: {exc}")
        return 2
    out(f"campaign {campaign_id} created: {label}, region {args.region!r}, dry run")
    inprocess = not settings.redis_url
    queue: JobQueue = (InProcessQueue(settings, session_factory=session_factory, http=deps) if inprocess
                       else ArqQueue(settings))
    wait = args.wait or args.pitch is not None or inprocess
    stop = asyncio.Event()
    driver: asyncio.Task[None] | None = None
    started = time.monotonic()
    try:
        if isinstance(queue, InProcessQueue):
            await queue.start()
            driver = asyncio.create_task(drive_campaign(queue, session_factory, campaign_id, stop,
                                                        settings.scheduler_interval_s), name="wse-cli-driver")
            if not args.wait:
                out("REDIS_URL is not set: the pipeline runs in this process, so this command waits for it")
        await enqueue_campaign(queue, campaign_id)
        if not wait:
            out(f"queued for the worker; follow it with: python -m wse.app.cli status {campaign_id}")
            return 0
        snapshot = await follow(session_factory, campaign_id, out, poll_s=args.poll, timeout_s=args.timeout)
        if snapshot is None:
            out("error: the campaign disappeared")
            return 1
        completed = snapshot["status"] == CampaignStatus.COMPLETED.value
        if args.pitch == "dry_run" and completed:
            summary = await pitch_campaign(session_factory, campaign_id, settings, mode="dry_run",
                                           approve_messages=True)
            out("dry-run pitch: " + json.dumps(summary.as_dict(), sort_keys=True))
            snapshot = await _snapshot(session_factory, campaign_id) or snapshot
        for line in summary_lines(snapshot, time.monotonic() - started):
            out(line)
        return 0 if completed else 1
    finally:
        stop.set()
        if driver is not None:
            with contextlib.suppress(asyncio.CancelledError):
                await driver
        await queue.stop()


async def drive_campaign(queue: JobQueue, session_factory: async_sessionmaker[AsyncSession], campaign_id: str,
                         stop: asyncio.Event, interval_s: float) -> None:
    """Re-enqueue this campaign's run every ``interval_s`` while it is CREATED or RUNNING (a no-op while a run is
    queued or running; verify retries and re-checks run once due). Only this campaign: no sends, no follow-ups."""
    while not stop.is_set():
        try:
            async with session_factory() as session:
                status = await session.scalar(select(Campaign.status).where(Campaign.id == campaign_id))
            if status in (CampaignStatus.CREATED, CampaignStatus.RUNNING):
                await enqueue_campaign(queue, campaign_id)
        except RuntimeError:  # the queue was stopped
            return
        except Exception as exc:
            print(f"warning: could not re-check the campaign ({type(exc).__name__})", file=sys.stderr, flush=True)
        with contextlib.suppress(TimeoutError):
            await asyncio.wait_for(stop.wait(), interval_s)


def emit(line: str) -> None:
    """Print one line and flush it (progress must show up in CI logs and redirects while the run goes on)."""
    print(line, flush=True)


async def run_cli(argv: Sequence[str] | None = None, *, out: Out = emit, settings: Settings | None = None,
                  deps: PipelineDeps | None = None) -> int:
    """The CLI as a coroutine (tests call this; :func:`main` wraps it in ``asyncio.run``)."""
    args = build_parser().parse_args(join_option_values(sys.argv[1:] if argv is None else argv))
    if args.command == "professions":
        for p in professions.PROFESSIONS.values():
            if p.key in SOURCES:
                out(f"{p.key:<20} {p.label:<22} {p.family.value}")
        return 0
    s = settings or get_settings()
    autodiscover()
    # hide_parameters: a database error never carries row values (business names, contacts) into a message or log.
    engine = db.create_engine_for(s, hide_parameters=True)
    factory = db.session_factory(engine=engine)
    try:
        await ensure_schema(s, engine=engine)
        if args.command == "status":
            snapshot = await _snapshot(factory, args.campaign_id)
            if snapshot is None:
                out("error: no such campaign")
                return 1
            for line in summary_lines(snapshot):
                out(line)
            return 0
        return await _campaign(args, s, factory, out, deps or get_deps())
    finally:
        from .verify.service import aclose_shared

        with contextlib.suppress(Exception):
            await aclose_shared()
        await engine.dispose()


def main(argv: Sequence[str] | None = None) -> int:
    with contextlib.suppress(AttributeError, ValueError):  # a replaced or closed stdout: keep it as it is
        sys.stdout.reconfigure(line_buffering=True)  # type: ignore[union-attr]
    try:
        return asyncio.run(run_cli(argv))
    except KeyboardInterrupt:
        print("interrupted; a running campaign stays RUNNING and resumes when a worker or the API starts",
              file=sys.stderr)
        return 130


if __name__ == "__main__":
    raise SystemExit(main())
