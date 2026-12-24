"""Campaign pipeline: the background jobs that take a Region + Profession campaign from discovery to queued outreach.

Jobs (registered with :func:`wse.app.queue.job`; ids are deterministic, so a duplicate enqueue is a no-op):

* ``campaign_run(campaign_id)`` (id ``campaign_run:<campaign_id>``): CREATED -> RUNNING, then Phase 2
  :func:`~wse.app.discovery.run_discovery` once, then every actionable lead with bounded concurrency:
  Phase 3 :func:`~wse.app.verify.verify_lead` -> (ACTIVE_NO_SITE) Phase 4 :func:`~wse.app.previews.build_preview`
  with ``claim_url = PUBLIC_BASE_URL/claim/<slug>`` -> Phase 5 :func:`~wse.app.enrich.enrich_lead` -> queue
  outreach (email when a usable email exists, SMS only with recorded consent, otherwise a manual call task when a
  phone exists; never a cold text). After a QA-passed preview, desktop and mobile screenshots are captured when a
  browser is available (best effort; see :func:`capture_screenshots`). A lead whose step fails is isolated: the
  secret-free error is recorded in ``provenance["pipeline"]`` and the step is retried after an exponential backoff
  (``STEP_RETRY_BASE_S``); a step that works resets the count, and after ``MAX_RETRIES + 1`` consecutive failures
  the lead is left for the operator (the campaign's ``error`` says how many; resume retries them). Verify
  retries run when ``next_attempt_at`` is due. Leads that discovery flagged for re-verification (a new listing
  withdrew their "no website" claim) are re-checked before anything else and are never queued or sent until the
  re-check confirms the claim; a found site disqualifies them (HAS_WEBSITE). The campaign becomes COMPLETED once no
  lead is still pending, FAILED (with a secret-free error) when discovery fails for good. A CANCELLED campaign is
  left alone: workers stop taking its leads and the scheduler sends none of its outreach (cancel also applies to a
  finished campaign, to stop its outreach). Re-running (resume, restart, scheduler) continues where it stopped.
  One process at a time runs a campaign: a run takes a lease (``Campaign.limits["_run"]["lease"]``, renewed while
  it works), so the API, a CLI run and a worker on one database never duplicate discovery or paid lookups.
* ``preview_rebuild(lead_id)`` (id ``preview_rebuild:<lead_id>``): build a new preview version and continue the
  lead's pipeline when it passes QA.

State the jobs keep besides the lead columns: ``Campaign.limits["_run"]`` (discovery report aggregates, attempt and
error counters; keys starting with "_" are reserved and never shown as limits) and ``BusinessLead.provenance
["pipeline"]`` (step failures, outreach holds). Logs carry counts and ids only, never business names.
"""
from __future__ import annotations

import asyncio
import contextlib
import dataclasses
import logging
import os
import re
import time
import uuid
from collections import Counter
from collections.abc import Awaitable, Callable, Collection, Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, Literal, cast
from urllib.parse import quote

import httpx
from sqlalchemy import and_, case, func, select, update
from sqlalchemy.engine import CursorResult, make_url
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from .. import config as engine_config
from . import professions
from .alerts import Alert, notify, record_error
from .db import release_connection
from .discovery import DiscoveryAdapter, run_discovery
from .discovery.base import DiscoveryError
from .discovery.imported import import_path
from .enrich import HunterClient, enrich_lead
from .geocoding import DEFAULT_MAX_AREA_SQ_DEG, GeocodeError, GeocodeUnavailable, Region, check_area, parse_bbox
from .models import (
    BusinessLead,
    Campaign,
    CampaignStatus,
    Channel,
    LeadTransition,
    OutreachMessage,
    OutreachStatus,
    PreviewSite,
    VerificationEvidence,
    WebsiteStatus,
    utcnow,
)
from .outreach.orchestrator import cancel_pending
from .outreach.pitch import open_call_tasks, queue_lead_outreach
from .previews import Copywriter, SuppressedLeadError, build_preview
from .queue import JobContext, JobQueue, backoff_delay, job
from .settings import SECRET_FIELDS, Settings, get_settings, mask_url_password
from .settings_store import effective_settings
from .spend import SpendScope, spend_scope
from .states import LeadState, ReasonCode, transition
from .taxonomy import SOURCES
from .verify.candidates import DomainIndexLookup, default_domain_index
from .verify.net import Resolver, SafeHttpClient
from .verify.scoring import (
    Target,
    commercial_score,
    decide,
    min_confidence_from,
    poor_sites_from,
    review_signals,
    source_count,
)
from .verify.search import SearchProvider, search_from_settings
from .verify.service import (
    VERIFIER_VERSION,
    _evidence_rows,
    check_website,
    lead_retry_delay_s,
    shared,
    verify_lead,
)
from .verify.sites import BusinessFacts, profile_urls

log = logging.getLogger("wse.app.pipeline")

CAMPAIGN_RUN_JOB = "campaign_run"
PREVIEW_REBUILD_JOB = "preview_rebuild"
#: ARQ job timeouts (seconds); the in-process queue has none. A campaign run can take a while for a large region.
JOB_TIMEOUTS: Mapping[str, int] = {CAMPAIGN_RUN_JOB: 6 * 3600, PREVIEW_REBUILD_JOB: 600}
#: Reserved key in ``Campaign.limits`` for the pipeline's own bookkeeping.
RUN_KEY = "_run"
#: Reserved key in ``Campaign.limits`` marking a campaign the autopilot started (``wse.app.autopilot.MARKER``).
AUTOPILOT_MARKER = "_autopilot"
#: Transient discovery failures (geocoder or every source unavailable) tolerated before the campaign fails.
MAX_DISCOVERY_ATTEMPTS = 3
#: Consecutive unexpected campaign-run errors tolerated before the campaign fails.
MAX_RUN_ERRORS = 5
MAX_ROUNDS = 8
#: Website checks that run at once, as a multiple of the worker concurrency (which bounds previews, contact lookups
#: and messages): a check mostly waits for other servers, so a few slow hosts must not hold up everybody else's. The
#: HTTP and DNS limits (``HTTP_CONCURRENCY``, ``DNS_CONCURRENCY``) still bound the requests in flight.
CHECKS_PER_WORKER = 3
MAX_STEPS_PER_LEAD = 8
MAX_REGION_LEN = 200
#: Backoff after a failed lead step (doubles per consecutive failure, capped), so a short outage (a locked SQLite
#: file, a database restart) cannot use up a lead's retries within a few scheduler ticks.
STEP_RETRY_BASE_S = 60.0
STEP_RETRY_CAP_S = 1800.0
#: Cross-process run lease (``Campaign.limits["_run"]["lease"]``): one process runs a campaign at a time, so the
#: API, a CLI run and a worker on one database never duplicate discovery or paid lookups.
LEASE_TTL_S = 120.0
LEASE_RENEW_S = 30.0
#: Concurrent screenshot captures per campaign run (each starts a headless browser).
SCREENSHOT_CONCURRENCY = 2
SCREENSHOT_TIMEOUT_S = 120.0
_SLUG = re.compile(r"[a-z0-9][a-z0-9-]{0,150}")

_S = LeadState
_END_OF_TIME = datetime.max.replace(tzinfo=UTC)
#: States whose lead still carries a website claim that a re-check can withdraw (REPLIED leads are left to the
#: operator, as discovery does).
REVERIFY_STATES = frozenset({_S.ACTIVE_NO_SITE, _S.PREVIEW_BUILT, _S.ENRICHED, _S.OUTREACH_QUEUED, _S.PITCHED})
#: States the pipeline looks at when it picks work.
WORK_STATES = frozenset({_S.DISCOVERED, _S.VERIFYING}) | REVERIFY_STATES
TERMINAL_CAMPAIGN = frozenset({CampaignStatus.COMPLETED, CampaignStatus.FAILED, CampaignStatus.CANCELLED})
FUNNEL_ORDER: tuple[LeadState, ...] = (
    _S.DISCOVERED, _S.VERIFYING, _S.ACTIVE_NO_SITE, _S.PREVIEW_BUILT, _S.ENRICHED, _S.OUTREACH_QUEUED, _S.PITCHED,
    _S.REPLIED, _S.CLOSED, _S.DISQUALIFIED)
STAGE_STATES: Mapping[str, LeadState] = {"discovered": _S.DISCOVERED, "active_no_site": _S.ACTIVE_NO_SITE,
                                         "preview_built": _S.PREVIEW_BUILT, "pitched": _S.PITCHED}
MESSAGE_KEYS = ("queued", "approved", "sent_dry_run", "sent", "failed", "blocked", "call_tasks")


# ------------------------------------------------------------------------------------------------ dependencies
#: ``await screenshotter(html, out_dir)`` -> (desktop, mobile) PNG paths in ``out_dir``, or None.
Screenshotter = Callable[[str, Path], Awaitable[tuple[Path, Path] | None]]


@dataclass
class PipelineDeps:
    """Injectable clients for the pipeline (tests and custom deployments). ``None`` means the default: the real
    adapters and the shared per-loop verification client chosen from the settings."""

    adapters: Sequence[DiscoveryAdapter] | None = None
    discovery_client: httpx.AsyncClient | None = None
    verify_client: SafeHttpClient | None = None
    resolver: Resolver | None = None
    #: None: Serper/Brave from the settings keys; False: no search.
    search: SearchProvider | Literal[False] | None = None
    domain_index: DomainIndexLookup | Literal["auto"] | None = "auto"
    copywriter: Copywriter | None = None
    hunter: HunterClient | None = None
    #: Preview screenshots: "auto" (the process default) captures with Playwright or a local Chrome/Edge when one
    #: exists (best effort, time-bounded); False (the default for hand-built deps, so tests never start a
    #: browser) captures nothing; a callable replaces the capturer.
    screenshots: Screenshotter | Literal["auto", False] = False
    #: Where screenshots are written (default: the data directory, ``WSE_DATA_DIR``); the API serves them from its
    #: own data directory, so both must be the same place.
    screenshot_root: Path | None = None


def default_deps() -> PipelineDeps:
    """The production defaults: real adapters and clients, screenshots when a browser is available."""
    return PipelineDeps(screenshots="auto")


_DEPS = default_deps()


def get_deps() -> PipelineDeps:
    return _DEPS


def set_deps(deps: PipelineDeps | None) -> PipelineDeps:
    """Replace the process-wide defaults (None restores the real ones); returns the previous value."""
    global _DEPS
    previous, _DEPS = _DEPS, deps or default_deps()
    return previous


def deps_for(ctx: JobContext) -> PipelineDeps:
    """The job context's deps (a queue may carry them in its ``http`` slot), else the process-wide ones."""
    return ctx.http if isinstance(ctx.http, PipelineDeps) else _DEPS


# ------------------------------------------------------------------------------------------------ small helpers
def campaign_job_id(campaign_id: str) -> str:
    return f"{CAMPAIGN_RUN_JOB}:{campaign_id}"


def rebuild_job_id(lead_id: str) -> str:
    return f"{PREVIEW_REBUILD_JOB}:{lead_id}"


async def enqueue_campaign(queue: JobQueue, campaign_id: str) -> bool:
    """Queue a campaign run; False when one is already queued or running."""
    return await queue.enqueue(CAMPAIGN_RUN_JOB, job_id=campaign_job_id(campaign_id), campaign_id=campaign_id)


async def enqueue_rebuild(queue: JobQueue, lead_id: str) -> bool:
    return await queue.enqueue(PREVIEW_REBUILD_JOB, job_id=rebuild_job_id(lead_id), lead_id=lead_id)


def claim_url_for_slug(slug: str, settings: Settings) -> str:
    return f"{settings.public_base_url.rstrip('/')}/claim/{quote(slug, safe='')}"


def iso(value: datetime | None) -> str | None:
    return value.isoformat() if value is not None else None


def safe_error(exc: BaseException, settings: Settings | None = None, *, limit: int = 300) -> str:
    """``Type: first line`` with configured secrets and URL passwords masked (safe to store and show)."""
    text = str(exc).splitlines()[0] if str(exc) else ""
    message = f"{type(exc).__name__}: {text}" if text else type(exc).__name__
    if settings is not None:
        for name in sorted(SECRET_FIELDS):
            value = getattr(settings, name, None)
            if isinstance(value, str) and len(value) >= 4:
                message = message.replace(value, "***")
    message = re.sub(r"([A-Za-z][A-Za-z0-9+.-]*://[^\s:/?#@]*:)[^\s@]*@", r"\1***@", message)
    message = re.sub(r"(?i)((?:api[_-]?key|key|token|secret|password)=)[^\s&]+", r"\1***", message)
    return mask_url_password(message)[:limit]


def run_info(campaign: Campaign) -> dict[str, Any]:
    raw = (campaign.limits or {}).get(RUN_KEY)
    return dict(raw) if isinstance(raw, Mapping) else {}


def public_limits(limits: Mapping[str, Any] | None) -> dict[str, Any]:
    """The operator's limits without the pipeline's reserved keys (``self_test: true`` marks the self-test)."""
    from .selftest import is_self_test_limits

    out = {k: v for k, v in (limits or {}).items() if not str(k).startswith("_")}
    if is_self_test_limits(limits):
        out["self_test"] = True
    return out


def _with_run(campaign: Campaign, info: Mapping[str, Any]) -> None:
    campaign.limits = {**(campaign.limits or {}), RUN_KEY: dict(info)}  # reassign: JSON columns track assignment


# ------------------------------------------------------------------------------------------------ campaign input
LimitCheck = tuple[type | tuple[type, ...], float | None, float | None]
#: Campaign limits the phases read, with their type and bounds (inclusive).
LIMITS: Mapping[str, LimitCheck] = {
    "max_leads": (int, 1, 10_000),
    "sources": (list, None, None),
    "max_area_sq_deg": ((int, float), 1e-6, 50.0),
    "allow_large_region": (bool, None, None),
    "postcode_radius_km": ((int, float), 0.1, 100.0),
    "dedupe_radius_m": ((int, float), 1.0, 5000.0),
    "osm_timeout_s": (int, 1, 900),
    "osm_max_bytes": (int, 1024, 1 << 30),
    "google_max_requests": (int, 0, 1000),
    "min_confidence": (int, 0, 100),
    "confidence_threshold": (int, 0, 100),
    "verify_retry_base_s": ((int, float), 0.0, 86_400.0),
    "step_retry_base_s": ((int, float), 0.0, 86_400.0),
    "lead_concurrency": (int, 1, 64),
    "poor_sites": (bool, None, None),
    "import_file": (str, None, None),
}
SOURCE_NAMES = frozenset({"overture", "osm", "google", "import"})


def validate_limits(raw: Mapping[str, Any] | None) -> dict[str, Any]:
    """Checked copy of campaign limits; raises ``ValueError`` naming the bad key.

    Regression: ``import_file``, the source ``import`` and ``poor_sites`` were read by discovery and verification but
    refused here, so the documented campaign over an imported file (docs/PILOT_PLAN.md) could not be created."""
    out: dict[str, Any] = {}
    for key, value in (raw or {}).items():
        if key not in LIMITS:
            raise ValueError(f"unknown limit {key!r}; allowed: {', '.join(sorted(LIMITS))}")
        if value is None:
            continue
        types, low, high = LIMITS[key]
        if isinstance(value, bool) and types is not bool:
            raise ValueError(f"limit {key} must be a number, got {value!r}")
        if not isinstance(value, types):
            raise ValueError(f"limit {key} has the wrong type ({type(value).__name__})")
        if key == "sources" and isinstance(value, list):
            names = [str(v).strip().lower() for v in value if isinstance(v, str)]
            if len(names) != len(value) or not names or not set(names) <= SOURCE_NAMES:
                raise ValueError(f"limit sources must list some of {', '.join(sorted(SOURCE_NAMES))}")
            value = sorted(set(names))
        elif key == "import_file":
            import_path(str(value))  # a plain .json name inside the data folder's imports/, or ValueError
        elif isinstance(value, (int, float)) and not isinstance(value, bool):
            if value != value or (low is not None and value < low) or (high is not None and value > high):
                raise ValueError(f"limit {key} must be between {low} and {high}, got {value!r}")
        out[key] = value
    if "import" in out.get("sources", ()) and "import_file" not in out:
        raise ValueError("limit sources names import: set import_file to the file's name too")
    return out


_CONTROL = re.compile(r"[\x00-\x1f\x7f]")
_NUMERIC = re.compile(r"^[\d\s.,+-]+$")
_US_ZIP = re.compile(r"^\d{5}(?:-\d{4})?$")


def parse_region(text: str, limits: Mapping[str, Any] | None = None) -> tuple[str, Region | None]:
    """(normalized region text, bbox region or None). A literal ``min_lon,min_lat,max_lon,max_lat`` must be a valid
    box within the area limit; free text is geocoded later by the campaign run. Raises ``ValueError``."""
    if not isinstance(text, str):
        raise ValueError("region must be text")
    value = " ".join(text.split())
    if not value:
        raise ValueError("region is empty")
    if len(value) > MAX_REGION_LEN or _CONTROL.search(value):
        raise ValueError(f"region must be at most {MAX_REGION_LEN} printable characters")
    bbox = parse_bbox(value)  # GeocodeError (a ValueError) for four numbers that are not a valid box
    if bbox is not None:
        limits = limits or {}
        region = Region(f"bbox {value}", *bbox, source="literal")
        check_area(region, max_area_sq_deg=float(limits.get("max_area_sq_deg") or DEFAULT_MAX_AREA_SQ_DEG),
                   allow_large=bool(limits.get("allow_large_region")))
        return value, region
    if _NUMERIC.match(value) and not _US_ZIP.match(value):
        raise ValueError("a numeric region must be a US ZIP code or a bbox min_lon,min_lat,max_lon,max_lat")
    if not any(ch.isalnum() for ch in value):
        raise ValueError("region must name a place, a postal code or a bbox")
    return value, None


def profession_key(text: str) -> str:
    """The registry key for a profession name or alias; ``ValueError`` when unknown."""
    found = professions.resolve(text) if isinstance(text, str) else None
    if found is None or found.key not in SOURCES:
        raise ValueError(f"unknown profession {text!r}; see GET /api/config for the list")
    return found.key


async def create_campaign(session: AsyncSession, *, region: str, profession: str, name: str | None = None,
                          dry_run: bool = True, limits: Mapping[str, Any] | None = None) -> Campaign:
    """Validate and add a CREATED campaign (flushed, not committed). Raises ``ValueError`` for bad input."""
    key = profession_key(profession)
    checked = validate_limits(limits)
    region_text, literal = parse_region(region, checked)
    label = professions.get(key).label
    title = " ".join((name or "").split())[:200] or f"{label} - {region_text}"[:200]
    campaign = Campaign(name=title, region_query=region_text, profession=key, dry_run=bool(dry_run),
                        limits=checked, status=CampaignStatus.CREATED)
    if literal is not None:
        campaign.min_lon, campaign.min_lat, campaign.max_lon, campaign.max_lat = literal.bbox
        campaign.region_label = literal.label[:500]
    session.add(campaign)
    await session.flush()
    return campaign


# ------------------------------------------------------------------------------------------------ lifecycle
async def _set_status(session: AsyncSession, campaign_id: str, to: CampaignStatus,
                      allowed_from: Iterable[CampaignStatus], **values: Any) -> bool:
    result = await session.execute(
        update(Campaign).where(Campaign.id == campaign_id, Campaign.status.in_(list(allowed_from)))
        .values(status=to, updated_at=utcnow(), **values).execution_options(synchronize_session=False))
    return bool(getattr(result, "rowcount", 0) == 1)


#: Statuses cancel applies to: a finished campaign is cancelled too, which stops its outreach (the scheduler sends
#: nothing for a CANCELLED campaign; pitches and call outcomes are refused) until it is resumed.
CANCELLABLE = (CampaignStatus.CREATED, CampaignStatus.RUNNING, CampaignStatus.COMPLETED, CampaignStatus.FAILED)


async def cancel_campaign(session: AsyncSession, campaign_id: str) -> bool:
    """CREATED/RUNNING/COMPLETED/FAILED -> CANCELLED: pipeline work stops and so does the campaign's outreach (its
    approved messages are not sent, pitches and call outcomes are refused) until :func:`resume_campaign`. False
    when it was already CANCELLED (or does not exist). Does not commit."""
    return await _set_status(session, campaign_id, CampaignStatus.CANCELLED, CANCELLABLE,
                             finished_at=func.coalesce(Campaign.finished_at, utcnow()))


async def resume_campaign(session: AsyncSession, campaign_id: str) -> bool:
    """CANCELLED/FAILED/COMPLETED -> RUNNING (error cleared, campaign and per-lead failure counters reset, so leads
    that stopped after repeated errors are retried) so a new run continues where the last one stopped. True when
    the status changed. Does not commit; enqueue a run afterwards."""
    campaign = await session.get(Campaign, campaign_id, populate_existing=True)
    if campaign is None or campaign.status not in TERMINAL_CAMPAIGN:
        return False
    info = run_info(campaign)
    info.pop("errors", None)
    info.pop("discovery_attempts", None)
    _with_run(campaign, info)
    await session.flush()
    failed = [row.id for row in await lead_rows(session, campaign_id)
              if row.pipeline.get("failures") or row.pipeline.get("retry_at")]
    for start in range(0, len(failed), 500):  # in blocks: one query per failed lead held the write lock for long
        for lead in await session.scalars(select(BusinessLead).where(BusinessLead.id.in_(failed[start:start + 500]))):
            _clear_failures(lead)
    await session.flush()
    return await _set_status(session, campaign_id, CampaignStatus.RUNNING, TERMINAL_CAMPAIGN, error=None,
                             finished_at=None, started_at=campaign.started_at or utcnow())


# ------------------------------------------------------------------------------------------------ run lease
def _lease(limits: Mapping[str, Any] | None) -> tuple[str | None, datetime | None]:
    info = (limits or {}).get(RUN_KEY)
    lease = info.get("lease") if isinstance(info, Mapping) else None
    if not isinstance(lease, Mapping):
        return None, None
    owner = lease.get("owner") if isinstance(lease.get("owner"), str) else None
    until: datetime | None = None
    with contextlib.suppress(TypeError, ValueError):
        until = datetime.fromisoformat(str(lease.get("until")))
    return owner, until


def lease_expired(limits: Mapping[str, Any] | None, now: datetime) -> bool:
    """True when a run took this campaign's lease and stopped renewing it: the process running it died."""
    holder, until = _lease(limits)
    if holder is None or until is None:
        return False
    if until.tzinfo is None:
        until = until.replace(tzinfo=UTC)
    return until < now


async def _update_lease(session_factory: async_sessionmaker[AsyncSession], campaign_id: str, owner: str, *,
                        take: bool, ttl_s: float, now: datetime | None) -> bool:
    """Compare-and-set the lease (optimistic: the row must still have the ``updated_at`` that was read)."""
    for _ in range(8):
        async with session_factory() as session:
            row = (await session.execute(select(Campaign.limits, Campaign.updated_at)
                                         .where(Campaign.id == campaign_id))).one_or_none()
            if row is None:
                return False
            limits, stamp = dict(row[0] or {}), row[1]
            holder, until = _lease(limits)
            current = now or utcnow()
            if take and holder not in (None, owner) and until is not None and until > current:
                return False  # another process runs this campaign
            if not take and holder != owner:
                return True  # nothing of ours to release
            info = dict(limits.get(RUN_KEY) or {}) if isinstance(limits.get(RUN_KEY), Mapping) else {}
            if take:
                info["lease"] = {"owner": owner, "until": (current + timedelta(seconds=ttl_s)).isoformat()}
            else:
                info.pop("lease", None)
            limits[RUN_KEY] = info
            stamped = utcnow()
            if stamp is not None and stamped <= stamp:
                stamped = stamp + timedelta(microseconds=1)
            result = await session.execute(
                update(Campaign).where(Campaign.id == campaign_id, Campaign.updated_at == stamp)
                .values(limits=limits, updated_at=stamped).execution_options(synchronize_session=False))
            if cast("CursorResult[Any]", result).rowcount == 1:
                await session.commit()
                return True
            await session.rollback()  # the row changed meanwhile: read it again
    return False


async def acquire_run_lease(session_factory: async_sessionmaker[AsyncSession], campaign_id: str, owner: str, *,
                            ttl_s: float = LEASE_TTL_S, now: datetime | None = None) -> bool:
    """Take (or renew) the campaign's run lease for ``owner``; False while another owner holds an unexpired one."""
    return await _update_lease(session_factory, campaign_id, owner, take=True, ttl_s=ttl_s, now=now)


async def release_run_lease(session_factory: async_sessionmaker[AsyncSession], campaign_id: str, owner: str) -> None:
    await _update_lease(session_factory, campaign_id, owner, take=False, ttl_s=0.0, now=None)


async def _keep_lease(session_factory: async_sessionmaker[AsyncSession], campaign_id: str, owner: str,
                      lost: asyncio.Event, every_s: float) -> None:
    """Renew the lease until cancelled; ``lost`` is set when another process took it over (this run then stops)."""
    while True:
        await asyncio.sleep(every_s)
        try:
            if not await acquire_run_lease(session_factory, campaign_id, owner):
                lost.set()
                log.warning("campaign %s: run lease taken over by another process; stopping this run", campaign_id)
                return
        except Exception as exc:  # the database may be briefly unavailable: try again next time
            log.warning("campaign %s: lease renewal failed (%s)", campaign_id, type(exc).__name__)


async def _fail(session_factory: async_sessionmaker[AsyncSession], campaign_id: str, message: str,
                settings: Settings | None = None) -> None:
    """CREATED/RUNNING -> FAILED with a secret-free ``message``; the owner is alerted (ALERT_WEBHOOK_URL) and the
    error is kept for ``GET /api/system``."""
    async with session_factory() as session:
        failed = await _set_status(session, campaign_id, CampaignStatus.FAILED,
                                   (CampaignStatus.CREATED, CampaignStatus.RUNNING), error=message[:1000],
                                   finished_at=utcnow())
        name = await session.scalar(select(Campaign.name).where(Campaign.id == campaign_id))
        await session.commit()
    log.warning("campaign %s failed: %s", campaign_id, message.split(":", 1)[0])
    if not failed:
        return
    await record_error(session_factory, "campaign", f"A campaign failed: {message}"[:500])
    if settings is not None:
        notify(settings, Alert("campaign_failed", f"Campaign failed: {name or 'a campaign'}"[:200],
                               f"{message[:300]}. Open the campaign and press Resume to try again."),
               session_factory=session_factory)


# ------------------------------------------------------------------------------------------------ lead selection
def needs_reverify(state: LeadState, website_status: WebsiteStatus, provenance: Mapping[str, Any]) -> bool:
    """A claimed lead whose "no website" claim was withdrawn by a new listing and not re-checked yet."""
    return state in REVERIFY_STATES and (bool(provenance.get("reverify"))
                                         or website_status == WebsiteStatus.UNRESOLVED)


@dataclass(frozen=True, slots=True)
class LeadRow:
    id: str
    state: LeadState
    reason_code: str | None
    website_status: WebsiteStatus
    provenance: Mapping[str, Any]
    next_attempt_at: datetime | None

    @property
    def pipeline(self) -> Mapping[str, Any]:
        raw = self.provenance.get("pipeline")
        return raw if isinstance(raw, Mapping) else {}

    def stalled(self, settings: Settings) -> bool:
        """More than ``MAX_RETRIES`` consecutive step failures: left for the operator (resume retries it)."""
        return int(self.pipeline.get("failures") or 0) > settings.max_retries

    def retry_waiting(self, now: datetime) -> bool:
        """A failed step is backing off (``provenance["pipeline"]["retry_at"]`` still in the future)."""
        raw = self.pipeline.get("retry_at")
        if not isinstance(raw, str):
            return False
        try:
            return datetime.fromisoformat(raw) > now
        except ValueError:
            return False

    def reverify_due(self, now: datetime) -> bool:
        info = self.provenance.get("reverify")
        due = info.get("next_attempt_at") if isinstance(info, Mapping) else None
        if not isinstance(due, str):
            return True
        try:
            return datetime.fromisoformat(due) <= now
        except ValueError:
            return True

    def step(self, settings: Settings, now: datetime) -> str | None:
        """The next pipeline step for this lead now, or None (done, waiting, held or stalled)."""
        if self.stalled(settings) or self.retry_waiting(now):
            return None
        return self._next(now)

    def _next(self, now: datetime) -> str | None:
        if self.state == _S.DISCOVERED:
            return "verify"
        if self.state == _S.VERIFYING:
            return "verify" if self.next_attempt_at is None or self.next_attempt_at <= now else None
        if needs_reverify(self.state, self.website_status, self.provenance):
            return "reverify" if self.reverify_due(now) else None
        if self.state == _S.ACTIVE_NO_SITE:
            return None if self.reason_code == ReasonCode.PREVIEW_QA_FAILED else "preview"
        if self.state == _S.PREVIEW_BUILT:
            return "enrich"
        if self.state == _S.ENRICHED:
            held = self.reason_code == ReasonCode.NO_CONTACT or bool(self.pipeline.get("outreach_hold"))
            return None if held else "queue"
        return None

    def waits_for_retry(self) -> bool:
        """Tried at least once and waiting for (or in the middle of) another try: a website that did not answer, a
        re-check, a failed step."""
        if self.pipeline.get("failures"):
            return True
        if self.state == _S.VERIFYING:
            return self.next_attempt_at is not None
        info = self.provenance.get("reverify")
        return isinstance(info, Mapping) and bool(info.get("attempts"))

    def retry_at(self) -> datetime | None:
        """When the next try is due (None: at once, or unknown)."""
        info = self.provenance.get("reverify")
        raw = self.pipeline.get("retry_at") or (info.get("next_attempt_at") if isinstance(info, Mapping) else None)
        if isinstance(raw, str):
            with contextlib.suppress(ValueError):
                at = datetime.fromisoformat(raw)
                return at if at.tzinfo is not None else at.replace(tzinfo=UTC)
        return self.next_attempt_at if self.state == _S.VERIFYING else None

    def pending(self, settings: Settings) -> bool:
        """Still in the pipeline (keeps the campaign RUNNING): unverified, waiting for a retry (a verify retry, a
        re-check or the backoff after a failed step), or not yet through preview and enrichment. Held, stalled and
        QA-failed leads wait for the operator instead."""
        if self.stalled(settings):
            return False
        if self.pipeline.get("failures") and self._next(_END_OF_TIME) is not None:
            return True  # a failed step will be retried after its backoff
        if self.state in (_S.DISCOVERED, _S.VERIFYING, _S.PREVIEW_BUILT):
            return True
        if needs_reverify(self.state, self.website_status, self.provenance):
            return True
        return self.state == _S.ACTIVE_NO_SITE and self.reason_code != ReasonCode.PREVIEW_QA_FAILED


#: The only parts of ``provenance`` that picking work reads (LeadRow): selected alone, so a campaign's whole
#: evidence trail (about 1.5 KB a lead) is not re-read on every scheduler tick.
ROW_PROVENANCE_KEYS = ("pipeline", "reverify")


#: The order in which leads that were not checked yet are looked at (they have no score before their check): a
#: business whose listing names no website and gives a phone number first, because it is the likeliest lead and the
#: quickest to check; one with a listed website, which mostly turns out to have one, last.
_CHECK_ORDER = case((and_(BusinessLead.listed_website.is_(None), BusinessLead.phone.is_not(None)), 0),
                    (BusinessLead.listed_website.is_(None), 1), else_=2)


async def lead_rows(session: AsyncSession, campaign_id: str) -> list[LeadRow]:
    """The campaign's leads in the pipeline's own states, the most worthwhile first.

    Regression: unchecked leads were taken in the order of their random ids, so the first usable business of a run
    came whenever chance had it, behind businesses that have a website."""
    rows = await session.execute(
        select(BusinessLead.id, BusinessLead.state, BusinessLead.reason_code, BusinessLead.website_status,
               BusinessLead.next_attempt_at, *(BusinessLead.provenance[key] for key in ROW_PROVENANCE_KEYS))
        .where(BusinessLead.campaign_id == campaign_id, BusinessLead.state.in_(sorted(WORK_STATES)))
        .order_by(BusinessLead.commercial_score.desc().nulls_last(), _CHECK_ORDER, BusinessLead.id))
    out: list[LeadRow] = []
    for r in rows:
        provenance = {key: value for key, value in zip(ROW_PROVENANCE_KEYS, r[5:], strict=True) if value is not None}
        out.append(LeadRow(r[0], LeadState(r[1]), r[2], WebsiteStatus(r[3]), provenance, r[4]))
    return out


@dataclass(frozen=True, slots=True)
class RetryWait:
    """A RUNNING campaign whose only remaining pipeline work is retries: ``ready`` leads can be pitched now (ENRICHED
    or OUTREACH_QUEUED) while ``waiting`` leads wait, the next one until ``next_at`` (see :func:`settling`)."""

    ready: tuple[str, ...]
    waiting: int
    next_at: datetime | None = None


def _retry_wait(rows: Sequence[LeadRow], settings: Settings) -> RetryWait | None:
    pending = [row for row in rows if row.pending(settings)]
    if not pending or not all(row.waits_for_retry() for row in pending):
        return None
    return RetryWait(ready=tuple(row.id for row in rows if row.state in (_S.ENRICHED, _S.OUTREACH_QUEUED)),
                     waiting=len(pending), next_at=min((at for row in pending if (at := row.retry_at())), default=None))


async def settling(session: AsyncSession, campaign: Campaign, settings: Settings) -> RetryWait | None:
    """The stragglers of a RUNNING campaign that has been through all its businesses once and only repeats the checks
    that could not finish (a website that did not answer, a failed step), else None. Everything else about the
    campaign is done: the dashboard says so, and the autopilot does not keep its next campaign waiting for them."""
    if campaign.status != CampaignStatus.RUNNING or not run_info(campaign).get("discovery"):
        return None  # not started, or discovery not finished: the lead list is not complete yet
    return _retry_wait(await lead_rows(session, campaign.id), campaign_settings(campaign, settings))


async def waiting_on_retries(session: AsyncSession, campaign: Campaign, settings: Settings,
                             now: datetime) -> RetryWait | None:
    """The campaign's pitch-ready leads when everything still in its pipeline only waits for a retry that is not due
    (a website that did not answer, a re-check, a failed step's backoff), else None.

    Regression: a campaign stays RUNNING until its last retry settles (up to 5 + 10 + 20 minutes for a website that
    never answers), and the autopilot pitched only COMPLETED campaigns, so in the Austin run 7 unreachable websites
    held the 5 ready businesses back for about 35 minutes. The autopilot pitches the ready ones while the rest wait
    (``wse.app.autopilot``); the campaign still completes, and is pitched again for the stragglers, as before."""
    if campaign.status != CampaignStatus.RUNNING or not run_info(campaign).get("discovery"):
        return None  # not started, or discovery not finished: the lead list is not complete yet
    effective = campaign_settings(campaign, settings)
    rows = await lead_rows(session, campaign.id)
    if any(row.step(effective, now) is not None for row in rows):
        return None  # work is due now (the run is still going)
    wait = _retry_wait(rows, effective)  # None: finished (the COMPLETED pitch handles it)
    return wait if wait is not None and wait.ready else None


# ------------------------------------------------------------------------------------------------ re-verification
@dataclass
class _Verifier:
    client: SafeHttpClient
    resolver: Resolver
    search: SearchProvider | None
    own_client: bool = False
    own_search: bool = False

    async def aclose(self) -> None:
        if self.own_client:
            await self.client.aclose()
        if self.own_search and self.search is not None:
            await self.search.aclose()


def _verifier(settings: Settings, deps: PipelineDeps) -> _Verifier:
    """Client, resolver and search provider chosen the way :func:`verify_lead` chooses them."""
    if deps.verify_client is None and deps.resolver is None:
        client, shared_search = shared(settings)
        return _Verifier(client, client.resolver, None if deps.search is False else (deps.search or shared_search))
    own_client = deps.verify_client is None
    client = deps.verify_client or SafeHttpClient(settings, resolver=deps.resolver)
    resolver = client.resolver if own_client or deps.resolver is None else deps.resolver
    if deps.search is False:
        return _Verifier(client, resolver, None, own_client)
    if deps.search is not None:
        return _Verifier(client, resolver, deps.search, own_client)
    provider = search_from_settings(settings)
    return _Verifier(client, resolver, provider, own_client, own_search=provider is not None)


async def reverify_lead(session: AsyncSession, lead: BusinessLead, settings: Settings, deps: PipelineDeps, *,
                        now: datetime | None = None) -> str:
    """Re-check a claimed lead whose website claim discovery withdrew. Returns ``confirmed`` (claim restored, flag
    cleared, fresh evidence), ``disqualified`` (a site was found: HAS_WEBSITE; or LOW_CONFIDENCE), ``retry``
    (transient; backed off) or ``unresolved`` (out of retries: DISQUALIFIED UNRESOLVED). Does not commit."""
    now = now or utcnow()
    campaign = await session.get(Campaign, lead.campaign_id)
    limits = dict(campaign.limits or {}) if campaign is not None else {}
    facts = BusinessFacts.from_lead(lead, campaign.profession if campaign is not None else None)
    provenance = dict(lead.provenance or {})
    flag = provenance.get("reverify") if isinstance(provenance.get("reverify"), Mapping) else {}
    attempt = int((flag or {}).get("attempts") or 0) + 1
    tools = _verifier(settings, deps)
    client = tools.client
    index = default_domain_index() if isinstance(deps.domain_index, str) else deps.domain_index
    await release_connection(session)  # network waits: no pooled connection held (as verify_lead does)
    try:
        listed, scan, search = await check_website(client, tools.resolver, facts, lead.listed_website, index=index,
                                                   search=tools.search, poor_sites=poor_sites_from(limits))
    finally:
        await tools.aclose()
    sources = source_count(lead.source, provenance)
    decision = decide(listed, scan, search, facts=facts,
                      has_profiles=bool(profile_urls(list(lead.socials or [])) or profile_urls(listed.urls)),
                      sources=sources, min_confidence=min_confidence_from(limits),
                      poor_sites=poor_sites_from(limits))
    rating, reviews = review_signals(provenance)
    commercial = commercial_score(value_tier=facts.value_tier, phone_known=bool(facts.phone_key),
                                  email_known=bool(lead.email), rating=rating, review_count=reviews, sources=sources)
    run_id = uuid.uuid4().hex
    run = {"run_id": run_id, "attempt": attempt, "version": VERIFIER_VERSION, "reverify": True}
    session.add_all(_evidence_rows(lead.id, run, listed, scan, search, decision, commercial.detail(), facts))
    detail = {"rule": "reverify", "run_id": run_id, "attempt": attempt, "website_status": decision.status.value,
              "confidence": decision.confidence.value}
    values = {"website_status": decision.status, "confidence_score": decision.confidence.value}

    if decision.target is Target.ACTIVE:
        provenance.pop("reverify", None)
        provenance["reverified"] = {"at": now.isoformat(), "run_id": run_id, "status": decision.status.value}
        if decision.site is not None:  # still outdated: keep the fresh audit (the pitch cites it)
            provenance["website_audit"] = {**decision.site, "checked_at": now.isoformat()}
        else:
            provenance.pop("website_audit", None)
        lead.provenance = provenance
        lead.website_status = decision.status
        lead.confidence_score = decision.confidence.value
        await session.flush()
        return "confirmed"
    if decision.target is Target.DISQUALIFY or attempt > settings.max_retries:
        reason = decision.reason if decision.target is Target.DISQUALIFY else ReasonCode.UNRESOLVED
        await cancel_pending(session, lead.id, reason="website re-verification")
        await transition(session, lead, LeadState.DISQUALIFIED, reason, detail=detail, values=values)
        return "disqualified" if decision.target is Target.DISQUALIFY else "unresolved"
    due = now + timedelta(seconds=lead_retry_delay_s(attempt, limits))
    provenance["reverify"] = {**(flag or {}), "attempts": attempt, "next_attempt_at": due.isoformat()}
    lead.provenance = provenance
    await session.flush()
    return "retry"


# ------------------------------------------------------------------------------------------------ one lead
@dataclass
class _Run:
    settings: Settings
    session_factory: async_sessionmaker[AsyncSession]
    campaign_id: str
    deps: PipelineDeps
    #: False: work only while the campaign is RUNNING. True (an operator's single-lead rebuild): unless CANCELLED.
    finished_ok: bool = False
    check_interval_s: float = 2.0
    #: Backoff base after a failed lead step (campaign limit ``step_retry_base_s``).
    retry_base_s: float = STEP_RETRY_BASE_S
    #: Set when another process took over this campaign's run lease.
    lease_lost: asyncio.Event | None = None
    shots: asyncio.Semaphore = field(default_factory=lambda: asyncio.Semaphore(SCREENSHOT_CONCURRENCY))
    #: Leads that may be at a website check, and at any other step, at the same time (None: no limit).
    checks: asyncio.Semaphore | None = None
    builds: asyncio.Semaphore | None = None
    _checked_at: float = -1e9
    _stopped: bool = False

    def slot(self, checking: bool) -> contextlib.AbstractAsyncContextManager[Any]:
        return (self.checks if checking else self.builds) or contextlib.nullcontext()

    async def stopped(self, *, force: bool = False) -> bool:
        """True once the campaign stops taking work (re-read every few seconds)."""
        if self._stopped:
            return True
        if self.lease_lost is not None and self.lease_lost.is_set():
            self._stopped = True
            return True
        now = time.monotonic()
        if force or now - self._checked_at >= self.check_interval_s:
            self._checked_at = now
            async with self.session_factory() as session:
                status = await session.scalar(select(Campaign.status).where(Campaign.id == self.campaign_id))
            if self.finished_ok:
                self._stopped = status is None or status == CampaignStatus.CANCELLED
            else:
                self._stopped = status != CampaignStatus.RUNNING
        return self._stopped


async def _step(session: AsyncSession, lead: BusinessLead, step: str, run: _Run) -> bool:
    """Run one step; True when the lead moved on (another step may follow)."""
    settings, deps = run.settings, run.deps
    if step == "verify":
        outcome = await verify_lead(session, lead, settings, client=deps.verify_client, resolver=deps.resolver,
                                    search=deps.search, domain_index=deps.domain_index)
        return outcome.changed
    if step == "reverify":
        return await reverify_lead(session, lead, settings, deps) == "confirmed"
    if step == "preview":
        preview = await build_preview(session, lead, settings, copywriter=deps.copywriter,
                                      claim_url=claim_url_for_slug(lead.slug, settings))
        return preview.qa_passed
    if step == "enrich":
        await enrich_lead(session, lead, settings, hunter=deps.hunter)
        return True
    if step == "queue":
        result = await queue_lead_outreach(session, lead, settings)
        if result.kind == "held":
            await session.refresh(lead)
            if lead.state == LeadState.ENRICHED:
                provenance = dict(lead.provenance or {})
                pipeline = dict(provenance.get("pipeline") or {})
                pipeline["outreach_hold"] = result.reason or "held"
                pipeline["hold_at"] = utcnow().isoformat()
                provenance["pipeline"] = pipeline
                lead.provenance = provenance
                await session.flush()
            return False
        return True
    raise ValueError(f"unknown step {step!r}")


def _clear_failures(lead: BusinessLead) -> bool:
    """Forget the consecutive-failure count and backoff after a step succeeded (``last_error`` stays as history).
    True when something changed."""
    provenance = dict(lead.provenance or {})
    pipeline = provenance.get("pipeline")
    if not isinstance(pipeline, Mapping) or not (pipeline.get("failures") or pipeline.get("retry_at")):
        return False
    provenance["pipeline"] = {k: v for k, v in pipeline.items() if k not in ("failures", "retry_at")}
    lead.provenance = provenance
    return True


async def _record_failure(run: _Run, lead_id: str, step: str, exc: BaseException, *, count: bool = True) -> None:
    """Store a secret-free ``last_error`` and, when ``count``, one more consecutive failure with an exponential
    backoff (``retry_at``) before the step is tried again."""
    now = utcnow()
    try:
        async with run.session_factory() as session:
            lead = await session.get(BusinessLead, lead_id)
            if lead is None:
                return
            provenance = dict(lead.provenance or {})
            pipeline = dict(provenance.get("pipeline") or {})
            if count:
                failures = int(pipeline.get("failures") or 0) + 1
                delay = backoff_delay(failures, run.retry_base_s, cap_s=STEP_RETRY_CAP_S)
                pipeline["failures"] = failures
                pipeline["retry_at"] = (now + timedelta(seconds=delay)).isoformat()
            pipeline["last_error"] = {"step": step, "error": safe_error(exc, run.settings), "at": now.isoformat()}
            provenance["pipeline"] = pipeline
            lead.provenance = provenance
            await session.commit()
    except Exception as write_error:  # the database itself may be what failed: the next run tries again
        log.warning("lead %s: could not record a failure (%s)", lead_id, type(write_error).__name__)
    log.warning("lead %s: step %s failed (%s)", lead_id, step, type(exc).__name__)


#: Steps that wait for other servers most of the time (their own, larger slot: see :data:`CHECKS_PER_WORKER`).
CHECK_STEPS = frozenset({"verify", "reverify"})


async def process_lead(run: _Run, lead_id: str, *, checking: bool = False) -> str:
    """Take one lead through as many steps as it can go now; returns the last step's outcome label. ``checking``:
    its first step is a website check. Checks and the other steps have slots of their own, so a confirmed business
    gets its preview at once instead of waiting behind everybody else's website checks."""
    outcome = "idle"
    for _ in range(MAX_STEPS_PER_LEAD):
        async with run.slot(checking):
            if await run.stopped():
                return "stopped"
            step, moved, label = await _advance(run, lead_id)
        if step is None:
            return label or outcome
        outcome, checking = step, False
        if not moved:
            return outcome
    return outcome


async def _advance(run: _Run, lead_id: str) -> tuple[str | None, bool, str | None]:
    """One step of one lead: ``(step, moved on, None)``, or ``(None, False, why it ended)`` (None: nothing to do)."""
    async with run.session_factory() as session:
        lead = await session.get(BusinessLead, lead_id)
        if lead is None:
            return None, False, "gone"
        row = LeadRow(lead.id, LeadState(lead.state), lead.reason_code, WebsiteStatus(lead.website_status),
                      dict(lead.provenance or {}), lead.next_attempt_at)
        step = row.step(run.settings, utcnow())
        if step is None:
            return None, False, None
        try:
            moved = await _step(session, lead, step, run)
            _clear_failures(lead)  # failures count consecutively: a step that worked resets them
            await session.commit()
        except SuppressedLeadError:
            await session.commit()  # keeps the move to DISQUALIFIED (SUPPRESSED)
            return None, False, "suppressed"
        except Exception as exc:  # one lead's failure never stops the campaign
            await session.rollback()
            await _record_failure(run, lead_id, step, exc)
            return None, False, "error"
    if step == "preview" and moved:
        await capture_screenshots(run, lead_id)  # best effort, outside any transaction
    return step, moved, None


#: Served names (``api.serialize.SCREENSHOT_NAMES``): desktop, then mobile.
SCREENSHOT_FILES = ("screenshot-desktop.png", "screenshot-mobile.png")


def _store_screenshots(shots: tuple[Path, Path], root: Path, folder: Path) -> list[str]:
    """Move the captured files to their served names; returns their paths relative to ``root``."""
    stored: list[str] = []
    for path, name in zip(shots, SCREENSHOT_FILES, strict=True):
        final = folder / name
        if path.resolve() != final.resolve():
            path.replace(final)
        stored.append(final.relative_to(root).as_posix())
    (folder / "screenshot.html").unlink(missing_ok=True)  # the capture's input page
    return stored


async def _browser_screenshots(html: str, folder: Path) -> tuple[Path, Path] | None:
    from .previews.screenshots import screenshot

    return await screenshot(html, folder, name="screenshot", timeout_s=SCREENSHOT_TIMEOUT_S / 3)


async def capture_screenshots(run: _Run, lead_id: str) -> bool:
    """Desktop and mobile screenshots of the lead's latest QA-passed preview, stored as
    ``preview/<slug>/screenshot-{desktop,mobile}.png`` under the data directory: the API serves that path at
    ``/preview/<slug>/screenshot-desktop.png`` and pitches link it (``PUBLIC_BASE_URL/<stored path>``). Best effort
    and time-bounded: no browser, a failure or a timeout leaves the preview without screenshots. True when stored."""
    capturer = run.deps.screenshots
    if capturer is False:
        return False
    try:
        async with run.session_factory() as session:
            row = (await session.execute(
                select(PreviewSite.id, PreviewSite.slug, PreviewSite.files)
                .where(PreviewSite.lead_id == lead_id, PreviewSite.qa_passed.is_(True))
                .order_by(PreviewSite.version.desc()).limit(1))).one_or_none()
        if row is None:
            return False
        preview_id, slug, files = row
        html = (files or {}).get("index.html") if isinstance(files, Mapping) else None
        if not isinstance(html, str) or not _SLUG.fullmatch(slug or ""):
            return False
        shoot: Screenshotter = _browser_screenshots if capturer == "auto" else capturer
        root = run.deps.screenshot_root or engine_config.data_dir()
        folder = root / "preview" / slug
        async with run.shots:
            shots = await asyncio.wait_for(shoot(html, folder), SCREENSHOT_TIMEOUT_S)
        if shots is None:
            return False
        stored = await asyncio.to_thread(_store_screenshots, shots, root, folder)
        async with run.session_factory() as session:
            await session.execute(update(PreviewSite).where(PreviewSite.id == preview_id).values(
                screenshot_desktop=stored[0], screenshot_mobile=stored[1]))
            await session.commit()
    except Exception as exc:  # screenshots are never required
        log.info("lead %s: screenshots unavailable (%s)", lead_id, type(exc).__name__)
        return False
    return True


async def _process_all(run: _Run, lead_ids: Sequence[str], concurrency: int, *, to_check: Collection[str] = (),
                       check_concurrency: int | None = None) -> Counter[str]:
    """Take every lead as far as it goes now, in the given order. ``to_check``: the leads whose first step is a
    website check (``check_concurrency`` of them at once; the other steps: ``concurrency``)."""
    run.builds = asyncio.Semaphore(max(1, concurrency))
    run.checks = asyncio.Semaphore(max(1, check_concurrency or concurrency))
    counts: Counter[str] = Counter()

    async def one(lead_id: str) -> None:
        try:
            counts[await process_lead(run, lead_id, checking=lead_id in to_check)] += 1
        except Exception as exc:  # e.g. no database connection free in time: recorded, tried next run
            counts["crashed"] += 1
            log.error("lead %s: task crashed (%s)", lead_id, type(exc).__name__)
            await _record_failure(run, lead_id, "run", exc, count=False)

    results = await asyncio.gather(*(one(lead_id) for lead_id in lead_ids), return_exceptions=True)
    for result in results:
        if isinstance(result, BaseException):
            if isinstance(result, asyncio.CancelledError):
                raise result
            counts["crashed"] += 1
            log.error("lead task crashed (%s)", type(result).__name__)
    return counts


# ------------------------------------------------------------------------------------------------ discovery step
_PERMANENT_DISCOVERY = ("no discovery source is enabled",)


async def _discover(run: _Run, campaign_settings: Settings) -> bool:
    """Run discovery once per campaign; True when it succeeded (now or earlier)."""
    sf, campaign_id = run.session_factory, run.campaign_id
    async with sf() as session:
        campaign = await session.get(Campaign, campaign_id)
        if campaign is None:
            return False
        info = run_info(campaign)
        if (info.get("discovery") or {}).get("ok"):
            return True
        from .selftest import is_self_test

        if is_self_test(campaign):  # the owner's test business is the campaign's only lead: nothing to discover
            return True
        attempts = int(info.get("discovery_attempts") or 0) + 1
        _with_run(campaign, {**info, "discovery_attempts": attempts})
        await session.commit()
        # An autopilot campaign re-runs a region and trade every refresh_days: businesses an earlier campaign
        # already handled are skipped, not verified, previewed and pitched again.
        skip_known = isinstance((campaign.limits or {}).get(AUTOPILOT_MARKER), Mapping)
        try:
            report = await run_discovery(session, campaign, campaign_settings, adapters=run.deps.adapters,
                                         client=run.deps.discovery_client, skip_known=skip_known)
        except (GeocodeUnavailable, DiscoveryError) as exc:
            await session.rollback()
            message = safe_error(exc, run.settings)
            permanent = isinstance(exc, DiscoveryError) and str(exc).startswith(_PERMANENT_DISCOVERY)
            if permanent or attempts >= MAX_DISCOVERY_ATTEMPTS:
                await _fail(sf, campaign_id, f"discovery failed: {message}", run.settings)
            else:
                log.warning("campaign %s: discovery attempt %d failed (%s); will retry", campaign_id, attempts,
                            type(exc).__name__)
            return False
        except (GeocodeError, ValueError, KeyError) as exc:  # bad region, limits or profession: permanent
            await session.rollback()
            await _fail(sf, campaign_id, f"discovery failed: {safe_error(exc, run.settings)}", run.settings)
            return False
        await session.refresh(campaign, ["limits"])
        summary = report.as_dict()
        for key in ("campaign_id", "profession", "region_label", "bbox"):
            summary.pop(key, None)
        summary["ok"] = True
        summary["at"] = utcnow().isoformat()
        _with_run(campaign, {**run_info(campaign), "discovery": summary, "discovery_attempts": attempts})
        await session.commit()
    log.info("campaign %s: discovered raw=%d deduped=%d inserted=%d disqualified=%d cost=%.4f", campaign_id,
             report.raw_total, report.deduped_total, report.inserted, sum(report.disqualified.values()),
             report.cost_usd)
    return True


# ------------------------------------------------------------------------------------------------ campaign run
@dataclass
class RunReport:
    campaign_id: str
    status: str = ""
    rounds: int = 0
    outcomes: Counter[str] = field(default_factory=Counter)
    pending: int = 0
    stalled: int = 0

    def as_dict(self) -> dict[str, Any]:
        return {"campaign_id": self.campaign_id, "status": self.status, "rounds": self.rounds,
                "outcomes": dict(sorted(self.outcomes.items())), "pending": self.pending, "stalled": self.stalled}


def campaign_settings(campaign: Campaign, settings: Settings) -> Settings:
    """The settings a campaign's own work runs with: DRY_RUN forced on for a dry-run campaign, and practice mode
    with approval required for the self-test (wse.app.selftest), whatever the owner's settings."""
    from .selftest import is_self_test, self_test_settings

    if is_self_test(campaign):
        return self_test_settings(settings)
    return settings if settings.dry_run or not campaign.dry_run else dataclasses.replace(settings, dry_run=True)


async def run_campaign(settings: Settings, session_factory: async_sessionmaker[AsyncSession], campaign_id: str, *,
                       deps: PipelineDeps | None = None) -> RunReport:
    """One campaign run (the body of the ``campaign_run`` job; see the module docstring).

    Only one process runs a campaign at a time: the run takes the campaign's lease first (status ``leased``
    when another process holds it: the API, a CLI run or a worker on the same database) and renews it while it
    works."""
    report = RunReport(campaign_id)
    async with session_factory() as session:
        campaign = await session.get(Campaign, campaign_id)
        if campaign is None:
            report.status = "missing"
            return report
        if campaign.status in TERMINAL_CAMPAIGN:
            report.status = campaign.status.value
            return report
    owner = f"{os.getpid()}-{uuid.uuid4().hex[:12]}"
    try:
        leased = await acquire_run_lease(session_factory, campaign_id, owner)
    except Exception as exc:  # database trouble: the scheduler tries again on its next tick
        log.warning("campaign %s: could not take the run lease (%s)", campaign_id, type(exc).__name__)
        report.status = "error"
        return report
    if not leased:
        log.info("campaign %s: another process is running it; skipped", campaign_id)
        report.status = "leased"
        return report
    lost = asyncio.Event()
    keeper = asyncio.create_task(_keep_lease(session_factory, campaign_id, owner, lost, LEASE_RENEW_S),
                                 name=f"wse-lease-{campaign_id[:8]}")
    try:
        return await _run_leased(settings, session_factory, campaign_id, deps or _DEPS, report, lost)
    finally:
        keeper.cancel()
        await asyncio.wait([keeper])  # never raises the keeper's own CancelledError
        with contextlib.suppress(Exception):  # an expired lease is taken over anyway
            await release_run_lease(session_factory, campaign_id, owner)


async def _spend_scope_for(settings: Settings, session_factory: async_sessionmaker[AsyncSession],
                           campaign_id: str | None) -> SpendScope:
    """The caps paid calls of this campaign reserve against (wse.app.spend)."""
    autopilot, cap = False, None
    if campaign_id is not None:
        async with session_factory() as session:
            campaign = await session.get(Campaign, campaign_id)
            if campaign is not None and isinstance((campaign.limits or {}).get(AUTOPILOT_MARKER), Mapping):
                from .autopilot import load_config

                autopilot, cap = True, (await load_config(session)).paid_budget_usd_per_day
    return SpendScope(session_factory, campaign_id=campaign_id, autopilot=autopilot, autopilot_cap_usd=cap,
                      global_cap_usd=settings.paid_spend_cap_usd_per_day)


async def _run_leased(settings: Settings, session_factory: async_sessionmaker[AsyncSession], campaign_id: str,
                      deps: PipelineDeps, report: RunReport, lost: asyncio.Event) -> RunReport:
    async with spend_scope(await _spend_scope_for(settings, session_factory, campaign_id)):
        return await _run_leased_scoped(settings, session_factory, campaign_id, deps, report, lost)


async def _run_leased_scoped(settings: Settings, session_factory: async_sessionmaker[AsyncSession],
                             campaign_id: str, deps: PipelineDeps, report: RunReport, lost: asyncio.Event
                             ) -> RunReport:
    async with session_factory() as session:
        campaign = await session.get(Campaign, campaign_id, populate_existing=True)
        if campaign is None or campaign.status in TERMINAL_CAMPAIGN:  # finished while we waited for the lease
            report.status = "missing" if campaign is None else campaign.status.value
            return report
        if campaign.status == CampaignStatus.CREATED:
            await _set_status(session, campaign_id, CampaignStatus.RUNNING, (CampaignStatus.CREATED,),
                              started_at=utcnow())
            await session.commit()
        effective = campaign_settings(campaign, settings)
        limits = dict(campaign.limits or {})
        if isinstance(limits.get(AUTOPILOT_MARKER), Mapping):
            # An autopilot campaign uses paid lookups only within the owner's daily budget (wse.app.autopilot).
            from .autopilot import paid_lookups_allowed, without_paid

            if not await paid_lookups_allowed(session):
                effective = without_paid(effective)
                deps = dataclasses.replace(deps, search=False)
    retry_base = limits.get("step_retry_base_s")
    run = _Run(effective, session_factory, campaign_id, deps, lease_lost=lost,
               retry_base_s=float(retry_base) if isinstance(retry_base, (int, float)) else STEP_RETRY_BASE_S)
    try:
        if not await _discover(run, effective):
            report.status = "discovery_pending"
            return report
        concurrency = int(limits.get("lead_concurrency") or settings.worker_concurrency)
        # A campaign's own lead_concurrency bounds its checks too.
        checks = concurrency if limits.get("lead_concurrency") else min(
            max(concurrency, settings.http_concurrency), concurrency * CHECKS_PER_WORKER)
        previous: set[str] | None = None
        while report.rounds < MAX_ROUNDS and not await run.stopped(force=True):
            async with session_factory() as session:
                rows = await lead_rows(session, campaign_id)
            now = utcnow()
            work = {row.id: step for row in rows if (step := row.step(effective, now)) is not None}
            if not work or set(work) == previous:
                break
            previous = set(work)
            report.rounds += 1
            report.outcomes.update(await _process_all(
                run, list(work), concurrency, check_concurrency=checks,
                to_check={lead_id for lead_id, step in work.items() if step in CHECK_STEPS}))
        async with session_factory() as session:
            rows = await lead_rows(session, campaign_id)
            report.pending = sum(1 for row in rows if row.pending(effective))
            report.stalled = sum(1 for row in rows if row.stalled(effective))
            note = (f"{report.stalled} lead(s) stopped after repeated errors (see each lead's last error); resume "
                    "the campaign to retry them") if report.stalled else None
            if (report.pending == 0 and not lost.is_set()
                    and await _set_status(session, campaign_id, CampaignStatus.COMPLETED, (CampaignStatus.RUNNING,),
                                          finished_at=utcnow(), error=note)):
                await session.commit()
                report.status = CampaignStatus.COMPLETED.value
            campaign = await session.get(Campaign, campaign_id, populate_existing=True)
            if campaign is not None:
                info = run_info(campaign)
                if info.pop("errors", None) is not None:
                    _with_run(campaign, info)
                    await session.commit()
                report.status = report.status or campaign.status.value
    except Exception as exc:  # unexpected (database trouble, a bug): counted; the scheduler retries the run
        errors = await _count_run_error(session_factory, campaign_id)
        log.error("campaign %s: run error %d (%s)", campaign_id, errors, type(exc).__name__)
        if errors >= MAX_RUN_ERRORS:
            await _fail(session_factory, campaign_id, f"internal error: {safe_error(exc, settings)}", settings)
        report.status = "error"
    log.info("campaign %s: run %s rounds=%d pending=%d outcomes=%s", campaign_id, report.status, report.rounds,
             report.pending, dict(report.outcomes))
    return report


async def _count_run_error(session_factory: async_sessionmaker[AsyncSession], campaign_id: str) -> int:
    try:
        async with session_factory() as session:
            campaign = await session.get(Campaign, campaign_id)
            if campaign is None:
                return 0
            info = run_info(campaign)
            info["errors"] = int(info.get("errors") or 0) + 1
            _with_run(campaign, info)
            await session.commit()
            return int(info["errors"])
    except Exception:  # the database itself may be the problem
        return 0


@job(CAMPAIGN_RUN_JOB)
async def campaign_run(ctx: JobContext, campaign_id: str) -> dict[str, Any]:
    # The dashboard's values on top of the process's environment, read now (no restart needed after a change).
    settings = await effective_settings(ctx.session_factory, ctx.settings)
    report = await run_campaign(settings, ctx.session_factory, campaign_id, deps=deps_for(ctx))
    return report.as_dict()


async def rebuild_preview(settings: Settings, session_factory: async_sessionmaker[AsyncSession], lead_id: str, *,
                          deps: PipelineDeps | None = None) -> str:
    """Build a new preview version; when it passes QA, continue the lead's pipeline. Returns an outcome label."""
    deps = deps or _DEPS
    async with session_factory() as session:
        lead = await session.get(BusinessLead, lead_id)
        campaign_id = lead.campaign_id if lead is not None else None
    async with spend_scope(await _spend_scope_for(settings, session_factory, campaign_id)):
        return await _rebuild_preview_scoped(settings, session_factory, lead_id, deps)


async def _rebuild_preview_scoped(settings: Settings, session_factory: async_sessionmaker[AsyncSession],
                                  lead_id: str, deps: PipelineDeps) -> str:
    async with session_factory() as session:
        lead = await session.get(BusinessLead, lead_id)
        if lead is None:
            return "missing"
        campaign = await session.get(Campaign, lead.campaign_id)
        effective = campaign_settings(campaign, settings) if campaign is not None else settings
        run = _Run(effective, session_factory, lead.campaign_id, deps, finished_ok=True)
        try:
            preview = await build_preview(session, lead, effective, copywriter=deps.copywriter,
                                          claim_url=claim_url_for_slug(lead.slug, effective))
        except SuppressedLeadError:
            await session.commit()
            return "suppressed"
        except ValueError:
            await session.rollback()
            return "state"
        except Exception as exc:  # recorded secret-free on the lead; never a raw error in the queue's log
            await session.rollback()
            await _record_failure(run, lead_id, "rebuild", exc, count=False)
            return "error"
        if preview.qa_passed:
            _clear_failures(lead)
        await session.commit()
        passed = preview.qa_passed
        running = campaign is not None and campaign.status != CampaignStatus.CANCELLED
    if passed:
        await capture_screenshots(run, lead_id)
    if passed and running:
        try:
            await process_lead(run, lead_id)
        except Exception as exc:
            log.warning("lead %s: continuing after a rebuild failed (%s)", lead_id, type(exc).__name__)
    return "built" if passed else "qa_failed"


@job(PREVIEW_REBUILD_JOB)
async def preview_rebuild(ctx: JobContext, lead_id: str) -> str:
    settings = await effective_settings(ctx.session_factory, ctx.settings)
    return await rebuild_preview(settings, ctx.session_factory, lead_id, deps=deps_for(ctx))


# ------------------------------------------------------------------------------------------------ statistics
@dataclass
class CampaignStats:
    """SQL aggregates for one campaign (no per-row work)."""

    funnel: dict[str, int] = field(default_factory=lambda: {s.value.lower(): 0 for s in FUNNEL_ORDER})
    stages: dict[str, int] = field(default_factory=lambda: dict.fromkeys(STAGE_STATES, 0))
    disqualified_by_reason: dict[str, int] = field(default_factory=dict)
    messages: dict[str, int] = field(default_factory=lambda: dict.fromkeys(MESSAGE_KEYS, 0))
    evidence_cost_usd: float = 0.0


_MESSAGE_STATUS_KEYS: Mapping[OutreachStatus, str] = {
    OutreachStatus.QUEUED: "queued", OutreachStatus.APPROVED: "approved", OutreachStatus.SENT_DRY_RUN: "sent_dry_run",
    OutreachStatus.SENT: "sent", OutreachStatus.FAILED: "failed", OutreachStatus.BLOCKED: "blocked"}


async def campaign_stats(session: AsyncSession, campaign_ids: Sequence[str]) -> dict[str, CampaignStats]:
    """Funnel (leads per state now), cumulative stages (from LeadTransition), disqualified-by-reason, message counts
    and verification cost for each campaign, in six grouped queries."""
    ids = sorted(set(campaign_ids))
    out = {cid: CampaignStats() for cid in ids}
    if not ids:
        return out
    funnel = await session.execute(
        select(BusinessLead.campaign_id, BusinessLead.state, func.count()).where(BusinessLead.campaign_id.in_(ids))
        .group_by(BusinessLead.campaign_id, BusinessLead.state))
    for cid, state, count in funnel:
        out[cid].funnel[LeadState(state).value.lower()] = int(count)
    stages = await session.execute(
        select(BusinessLead.campaign_id, LeadTransition.to_state, func.count(func.distinct(LeadTransition.lead_id)))
        .join(BusinessLead, BusinessLead.id == LeadTransition.lead_id)
        .where(BusinessLead.campaign_id.in_(ids), LeadTransition.to_state.in_(list(STAGE_STATES.values())))
        .group_by(BusinessLead.campaign_id, LeadTransition.to_state))
    stage_names = {state: name for name, state in STAGE_STATES.items()}
    for cid, to_state, count in stages:
        out[cid].stages[stage_names[LeadState(to_state)]] = int(count)
    reasons = await session.execute(
        select(BusinessLead.campaign_id, BusinessLead.reason_code, func.count())
        .where(BusinessLead.campaign_id.in_(ids), BusinessLead.state == LeadState.DISQUALIFIED)
        .group_by(BusinessLead.campaign_id, BusinessLead.reason_code))
    for cid, reason, count in reasons:
        key = str(reason or "UNKNOWN")
        out[cid].disqualified_by_reason[key] = out[cid].disqualified_by_reason.get(key, 0) + int(count)
    messages = await session.execute(
        select(OutreachMessage.campaign_id, OutreachMessage.channel, OutreachMessage.status, func.count())
        .where(OutreachMessage.campaign_id.in_(ids))
        .group_by(OutreachMessage.campaign_id, OutreachMessage.channel, OutreachMessage.status))
    for cid, channel, status, count in messages:
        if Channel(channel) == Channel.CALL:
            continue  # counted below: only tasks still on the call list
        bucket = _MESSAGE_STATUS_KEYS.get(OutreachStatus(status))
        if bucket is not None:
            out[cid].messages[bucket] += int(count)
    calls = await session.execute(
        open_call_tasks().with_only_columns(OutreachMessage.campaign_id, func.count())
        .where(OutreachMessage.campaign_id.in_(ids)).group_by(OutreachMessage.campaign_id))
    for cid, count in calls:
        out[cid].messages["call_tasks"] = int(count)
    costs = await session.execute(
        select(BusinessLead.campaign_id, func.coalesce(func.sum(VerificationEvidence.cost_usd), 0.0))
        .join(BusinessLead, BusinessLead.id == VerificationEvidence.lead_id)
        .where(BusinessLead.campaign_id.in_(ids)).group_by(BusinessLead.campaign_id))
    for cid, cost in costs:
        out[cid].evidence_cost_usd = float(cost or 0.0)
    for stats in out.values():
        stats.disqualified_by_reason = dict(sorted(stats.disqualified_by_reason.items()))
    return out


def campaign_snapshot(campaign: Campaign, stats: CampaignStats | None = None, wait: RetryWait | None = None
                      ) -> dict[str, Any]:
    """The Campaign JSON of the API contract (datetimes as aware ``datetime`` objects). ``wait``: its stragglers
    (:func:`settling`)."""
    stats = stats or CampaignStats()
    prof = professions.PROFESSIONS.get(campaign.profession) or professions.resolve(campaign.profession)
    discovery = run_info(campaign).get("discovery")
    discovery = discovery if isinstance(discovery, Mapping) else {}
    sources: dict[str, dict[str, Any]] | None = None
    raw_sources = discovery.get("sources")
    if isinstance(raw_sources, Mapping):
        sources = {str(name): {"status": str(item.get("status") or ""), "found": int(item.get("found") or 0),
                               "requests": int(item.get("requests") or 0),
                               "cost_usd": round(float(item.get("cost_usd") or 0.0), 4)}
                   for name, item in sorted(raw_sources.items()) if isinstance(item, Mapping)}
    cost = round(float(discovery.get("cost_usd") or 0.0) + stats.evidence_cost_usd, 4)
    return {
        "id": campaign.id, "name": campaign.name, "region_query": campaign.region_query,
        "region_label": campaign.region_label, "bbox": list(campaign.bbox) if campaign.bbox else None,
        "profession": campaign.profession, "profession_label": prof.label if prof else campaign.profession,
        "status": CampaignStatus(campaign.status).value, "dry_run": bool(campaign.dry_run),
        "limits": public_limits(campaign.limits), "error": campaign.error, "created_at": campaign.created_at,
        "started_at": campaign.started_at, "finished_at": campaign.finished_at, "funnel": dict(stats.funnel),
        "stages": dict(stats.stages), "disqualified_by_reason": dict(stats.disqualified_by_reason),
        "sources": sources, "messages": dict(stats.messages), "cost_usd": cost,
        "settling": None if wait is None else {"count": wait.waiting, "ready": len(wait.ready),
                                               "next_at": wait.next_at},
    }


async def campaign_snapshots(session: AsyncSession, campaigns: Sequence[Campaign], settings: Settings | None = None
                             ) -> list[dict[str, Any]]:
    stats = await campaign_stats(session, [c.id for c in campaigns])
    settings = settings or get_settings()
    out = []
    for campaign in campaigns:  # settling() reads the leads of a RUNNING campaign only (a few at most)
        out.append(campaign_snapshot(campaign, stats.get(campaign.id), await settling(session, campaign, settings)))
    return out


# ------------------------------------------------------------------------------------------------ schema
ALEMBIC_INI = Path(__file__).resolve().parents[2] / "alembic.ini"


def _migrate_sqlite(url: str) -> str:
    """Bring a SQLite database to the Alembic head (stamping one that ``create_all`` made). Runs in a thread."""
    import sqlalchemy as sa
    from alembic import command
    from alembic.config import Config

    from .db import ensure_sqlite_dir

    ensure_sqlite_dir(url)
    cfg = Config(str(ALEMBIC_INI))
    cfg.attributes["configure_logger"] = False
    cfg.attributes["database_url"] = url
    sync_url = make_url(url).set(drivername="sqlite")
    engine = sa.create_engine(sync_url)
    try:
        tables = set(sa.inspect(engine).get_table_names())
    finally:
        engine.dispose()
    if "campaigns" in tables and "alembic_version" not in tables:
        command.stamp(cfg, "head")
        return "stamped"
    command.upgrade(cfg, "head")
    return "upgraded"


async def ensure_schema(settings: Settings, *, engine: Any = None) -> str:
    """Make the local database usable: Alembic ``upgrade head`` for a SQLite file, ``create_all`` for in-memory
    SQLite (with ``engine``). Other backends are migrated by the operator (``alembic upgrade head``)."""
    if not settings.is_sqlite:
        return "skipped"
    url = make_url(settings.database_url)
    if url.database in (None, "", ":memory:") or "mode=memory" in str(url.query):
        if engine is not None:
            from .db import init_models

            await init_models(engine)
            return "created"
        return "skipped"
    return await asyncio.to_thread(_migrate_sqlite, settings.database_url)


__all__ = [
    "CAMPAIGN_RUN_JOB", "CANCELLABLE", "JOB_TIMEOUTS", "LIMITS", "PREVIEW_REBUILD_JOB", "RUN_KEY", "CampaignStats",
    "LeadRow", "PipelineDeps", "RunReport", "Screenshotter", "acquire_run_lease", "campaign_job_id", "campaign_run",
    "lease_expired",
    "campaign_settings", "campaign_snapshot", "campaign_snapshots", "campaign_stats", "cancel_campaign",
    "capture_screenshots", "claim_url_for_slug", "create_campaign", "default_deps", "deps_for", "enqueue_campaign",
    "enqueue_rebuild", "ensure_schema", "get_deps", "lead_rows", "needs_reverify", "parse_region", "preview_rebuild",
    "process_lead", "profession_key", "public_limits", "rebuild_job_id", "rebuild_preview", "release_run_lease",
    "resume_campaign", "reverify_lead", "run_campaign", "run_info", "safe_error", "set_deps", "validate_limits",
    "RetryWait", "settling", "waiting_on_retries",
]
