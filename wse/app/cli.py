"""Command line for the campaign app.

    python -m wse.app.cli campaign --region "Austin, TX" --profession plumber [--max-leads N] [--wait]
                                   [--pitch dry_run] [--timeout SECONDS]
    python -m wse.app.cli status <campaign_id>
    python -m wse.app.cli professions
    python -m wse.app.cli pair [--minutes N] [--json]
    python -m wse.app.cli domain-book --source <domain-vertices.txt.gz | ->

``domain-book`` builds the local index that lets the free checks settle more businesses (wse.app.verify.domainbook)
from Common Crawl's public domain list; ``-`` reads the download from standard input, so it is never stored.

``pair`` makes a single-use pairing code (valid 15 minutes by default, 1 to 60) for connecting a browser or phone
to this engine, and prints it with ready links to the connect screen: the engine's own dashboard when
PUBLIC_BASE_URL is https or this machine, and each https dashboard in CORS_ORIGINS (with ``engine=`` set). The links
come from the server's environment (.env) only, never from a PUBLIC_BASE_URL saved on the dashboard: any paired
device can change dashboard settings, and a link the server prints must not send a fresh code somewhere else. When
the dashboard value differs, ``pair`` says so instead (``--json`` adds ``dashboard_public_base_url_ignored``). It
never prints API_TOKEN; the paired device gets its own key. ``--json`` prints ``{"code", "expires_at", "links"}``.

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
import ipaddress
import json
import sys
import time
from collections.abc import Callable, Sequence
from datetime import timedelta
from pathlib import Path
from typing import Any
from urllib.parse import quote, urlsplit

from sqlalchemy import select
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from . import calibration, db, professions, release_gates
from .devices import DEFAULT_TTL, MAX_TTL, MIN_TTL, create_pairing_code
from .discovery.imported import export_legacy
from .models import Campaign, CampaignStatus
from .outreach.pitch import pitch_campaign
from .pilot import pilot_report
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
from .settings import Settings, get_settings, normalize_origin
from .settings_store import effective_settings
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
    pair = sub.add_parser("pair", help="make a one-time code that connects a browser or phone to this engine")
    pair.add_argument("--minutes", type=_pair_minutes, default=int(DEFAULT_TTL.total_seconds() // 60),
                      help="how long the code stays valid (1 to 60 minutes, default 15)")
    pair.add_argument("--json", action="store_true", help="print JSON: code, expires_at, links")
    export = sub.add_parser("audit-export", help="write a blinded, stratified lead-accuracy worksheet")
    export.add_argument("--out", required=True, type=Path, help="folder for worksheet.csv and mapping.private.json")
    export.add_argument("--n", type=_positive_int, default=100, help="sample size (default 100)")
    export.add_argument("--seed", type=int, default=1, help="random seed (default 1)")
    export.add_argument("--campaign", action="append", default=[], help="limit to this campaign id (repeatable)")
    report = sub.add_parser("pilot-report", help="the supervised pilot's live funnel, owner time and stop rules")
    report.add_argument("--campaign", action="append", default=[], help="limit to this campaign id (repeatable)")
    legacy = sub.add_parser("legacy-export",
                            help="write the legacy evidence store's verified leads to a file for an import campaign")
    legacy.add_argument("--store", type=Path, default=Path("data/wse.sqlite3"), help="legacy store (read-only)")
    legacy.add_argument("--out", required=True, type=Path, help="JSON file to write (copy it to <data>/imports/)")
    book = sub.add_parser("domain-book", help="build the local domain index for the free website checks (once)")
    what = book.add_mutually_exclusive_group(required=True)
    what.add_argument("--source", help="Common Crawl's domain-vertices.txt.gz, or - for standard input")
    what.add_argument("--url", action="store_true", help="only print the public address of that file")
    scored = sub.add_parser("audit-score", help="score a filled-in audit worksheet against its private mapping")
    scored.add_argument("--worksheet", required=True, type=Path)
    scored.add_argument("--mapping", required=True, type=Path)
    scored.add_argument("--max-false-absence", type=float, default=0.10,
                        help="owner's pilot threshold for the false-absence rate (default 0.10)")
    return parser


def _domain_book(source: str | None, out: Out) -> int:
    from .verify import domainbook

    if source is None:
        out(domainbook.source_url())
        return 0
    try:
        if source == "-":
            report = domainbook.build(sys.stdin.buffer, domainbook.book_path())
        else:
            with open(source, "rb") as stream:
                report = domainbook.build(stream, domainbook.book_path())
    except (OSError, ValueError) as exc:
        out(f"error: {exc}")
        return 1
    out(json.dumps(report, indent=1))
    return 0


def _pair_minutes(raw: str) -> int:
    try:
        value = int(raw)
    except ValueError:
        raise argparse.ArgumentTypeError("must be a whole number of minutes") from None
    if not MIN_TTL <= timedelta(minutes=value) <= MAX_TTL:
        raise argparse.ArgumentTypeError("must be between 1 and 60")
    return value


def _serves_dashboard_safely(url: str) -> bool:
    """https, or plain http on this machine (a browser treats loopback as secure)."""
    parts = urlsplit(url)
    if parts.scheme == "https":
        return True
    host = (parts.hostname or "").lower()
    if parts.scheme != "http" or not host:
        return False
    if host == "localhost" or host.endswith(".localhost"):
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


def pairing_links(settings: Settings, code: str) -> list[str]:
    """Connect-screen links for ``code``: the engine's own dashboard (PUBLIC_BASE_URL), then each https dashboard
    in CORS_ORIGINS pointed at this engine. None when PUBLIC_BASE_URL is plain http on another machine (an https
    page cannot call it, and the code would cross the network in clear)."""
    base = settings.public_base_url.rstrip("/")
    if not _serves_dashboard_safely(base):
        return []
    links = [f"{base}/#/connect?code={code}"]
    own = normalize_origin(base)
    engine = quote(base, safe="")
    for origin in settings.cors_origins:
        if origin.startswith("https://") and origin != own:
            links.append(f"{origin}/#/connect?engine={engine}&code={code}")
    return links


async def _ignored_dashboard_base_url(session_factory: async_sessionmaker[AsyncSession], settings: Settings
                                      ) -> str | None:
    """A PUBLIC_BASE_URL saved on the dashboard that differs from the environment's, else None. Pairing links never
    use it (any paired device may edit dashboard settings); ``pair`` only reports it, so a change nobody made is
    noticed and a dashboard-only address explains why a link is missing."""
    dashboard = (await effective_settings(session_factory, settings)).public_base_url.rstrip("/")
    return dashboard if dashboard != settings.public_base_url.rstrip("/") else None


async def _pair(args: argparse.Namespace, settings: Settings, session_factory: async_sessionmaker[AsyncSession],
                out: Out) -> int:
    try:
        async with session_factory() as session:
            issued = await create_pairing_code(session, created_by="cli", ttl=timedelta(minutes=args.minutes))
    except SQLAlchemyError as exc:
        out(f"error: could not create a pairing code ({type(exc).__name__}). Is the database up to date? "
            "Run: alembic upgrade head")
        return 1
    links = pairing_links(settings, issued.code)  # the environment only: see the module docstring
    ignored = await _ignored_dashboard_base_url(session_factory, settings)
    if args.json:
        doc: dict[str, Any] = {"code": issued.code, "expires_at": issued.expires_at.isoformat(), "links": links}
        if ignored is not None:
            doc["dashboard_public_base_url_ignored"] = ignored
        out(json.dumps(doc))
        return 0
    minutes = args.minutes
    out(f"Pairing code: {issued.code} (valid {minutes} minute{'s' if minutes != 1 else ''}, works once)")
    out("Enter it on your dashboard's connect screen.")
    if links:
        out("Or open one of these links on the device you want to connect:")
        for link in links:
            out(f"  {link}")
    else:
        out("(Set PUBLIC_BASE_URL in the server's .env to this engine's https address to get a ready link as well.)")
    if ignored is not None:
        out(f"Note: PUBLIC_BASE_URL was changed on the dashboard to {ignored}. Pairing links use only the "
            f"server's own setting ({settings.public_base_url.rstrip('/')}). If you did not make that change, "
            "clear it in Settings and revoke any device you do not recognise (System > Devices).")
    return 0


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
    if args.command == "legacy-export":  # reads the legacy store only; needs no campaign database
        out(json.dumps(export_legacy(args.store, args.out), indent=1))
        return 0
    if args.command == "domain-book":  # writes one file in the data folder; needs no campaign database
        return _domain_book(args.source, out)  # --url: no source
    s = settings or get_settings()
    autodiscover()
    # hide_parameters: a database error never carries row values (business names, contacts) into a message or log.
    engine = db.create_engine_for(s, hide_parameters=True)
    factory = db.session_factory(engine=engine)
    try:
        await ensure_schema(s, engine=engine)
        if args.command == "pair":
            return await _pair(args, s, factory, out)
        if args.command == "audit-score":
            mapping = json.loads(args.mapping.read_text(encoding="utf-8"))
            report = calibration.score(calibration.read_worksheet(args.worksheet), mapping,
                                       max_false_absence=args.max_false_absence)
            async with factory() as session:  # the lead-accuracy release gate reads this (aggregates only)
                await release_gates.record_calibration(session, report, args.worksheet.read_bytes())
                await session.commit()
            out(json.dumps(report, indent=1))
            return 0 if report["status"] == "ok" else 1
        if args.command == "pilot-report":
            async with factory() as session:
                out(json.dumps(await pilot_report(session, campaigns=args.campaign), indent=1))
            return 0
        if args.command == "audit-export":
            async with factory() as session:
                pool = await calibration.candidates(session, args.campaign)
            summary = calibration.write_audit(calibration.draw(pool, args.n, args.seed), args.out,
                                              seed=args.seed, n=args.n)
            out(json.dumps({**summary, "available": len(pool)}, indent=1))
            return 0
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
