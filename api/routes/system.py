"""``GET /api/health`` (public), ``GET /config.json`` (public), ``GET /api/config``, ``GET /api/openapi.json`` and the
system routes: ``GET /api/system``, ``POST /api/system/test-alert`` and ``POST /api/system/backup``."""
from __future__ import annotations

import asyncio
import time
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from fastapi import APIRouter, Depends, Request
from fastapi.responses import JSONResponse
from sqlalchemy import text
from sqlalchemy.engine import make_url

from wse.app import autopilot, backups, professions
from wse.app.alerts import Alert, recent_errors, record_alert_outcome, send_alert
from wse.app.models import SystemState, utcnow
from wse.app.outreach.pitch import current_live_blockers
from wse.app.previews import choose_provider
from wse.app.settings import Settings
from wse.app.taxonomy import SOURCES

from .. import __version__
from ..auth import require_api
from ..deps import AppState
from ..schemas import (
    AlertTestOut,
    BackupOut,
    ConfigOut,
    HealthOut,
    ProfessionOut,
    ProvidersOut,
    RuntimeConfigOut,
    SystemOut,
)
from . import SessionDep, StateDep

public = APIRouter()
router = APIRouter(prefix="/api", dependencies=[Depends(require_api)])

TEST_ALERT = Alert("test", "Test alert from your Sales Engine",
                   "Alerts reach you. You will hear here when a prospect replies, a customer pays or something needs "
                   "your attention.")


#: ``ConfigOut.features``: today (/api/leads/today), to_check (/api/leads/to-check and .../site-check), settling (the
#: campaign field), marks (/api/leads/{id}/mark), absence_check (on every lead row), leads_2000 (limit of /api/leads).
FEATURES = ("today", "to_check", "settling", "marks", "absence_check", "leads_2000")


def _backend(settings: Settings) -> str:
    try:
        return make_url(settings.database_url).get_backend_name()
    except Exception:  # an unparsable URL: never echo it
        return "unknown"


@public.get("/api/health", response_model=HealthOut, tags=["system"])
async def health(request: Request) -> JSONResponse:
    """Liveness for load balancers and Docker: ``ok`` is true when the database answers. ``pairing`` tells the
    dashboard that this engine accepts pairing codes (older engines lack it)."""
    state = getattr(request.app.state, "wse", None)
    if not isinstance(state, AppState):
        body = HealthOut(ok=False, db="unknown", queue="none", dry_run=True, version=__version__)
        return JSONResponse(body.model_dump(), status_code=503)
    ok = True
    try:
        async with state.session_factory() as session:
            await session.execute(text("SELECT 1"))
    except Exception:
        ok = False
    body = HealthOut(ok=ok, db=_backend(state.settings), queue=state.queue_kind, dry_run=state.settings.dry_run,
                     version=__version__)
    return JSONResponse(body.model_dump(), status_code=200 if ok else 503)


@public.get("/config.json", response_model=RuntimeConfigOut, tags=["system"])
async def runtime_config() -> JSONResponse:
    """The dashboard's runtime configuration when the engine serves the dashboard itself: talk to this origin.
    (The Cloudflare Pages build writes its own ``config.json`` with the engine's address.)"""
    return JSONResponse({"api_url": ""}, headers={"Cache-Control": "no-cache"})


def providers(settings: Settings) -> ProvidersOut:
    """Which optional providers are configured (booleans; never the keys)."""
    return ProvidersOut(
        google_places=bool(settings.google_places_api_key), serper=bool(settings.serper_api_key),
        brave=bool(settings.brave_api_key), llm=choose_provider(settings), hunter=bool(settings.hunter_api_key),
        resend=bool(settings.resend_api_key), smtp=bool(settings.smtp_host),
        twilio=bool(settings.twilio_account_sid and settings.twilio_auth_token and settings.twilio_from_number),
        stripe=bool(settings.stripe_secret_key or settings.stripe_payment_link),
        cloudflare=bool(settings.cloudflare_api_token and settings.cloudflare_account_id))


@router.get("/config", response_model=ConfigOut, tags=["system"])
async def config(state: StateDep, session: SessionDep) -> ConfigOut:
    settings = state.settings
    blockers = await current_live_blockers(session, settings)
    return ConfigOut(
        dry_run=settings.dry_run, require_approval=settings.require_approval,
        professions=[ProfessionOut(key=p.key, label=p.label, family=p.family.value)
                     for p in professions.PROFESSIONS.values() if p.key in SOURCES],
        providers=providers(settings), live_ready=not blockers, live_blockers=blockers, features=list(FEATURES))


@router.get("/openapi.json", include_in_schema=False)
async def openapi(request: Request) -> dict[str, Any]:
    schema: dict[str, Any] = request.app.openapi()
    return schema


def _db_size(settings: Settings) -> int | None:
    path = backups.sqlite_path(settings)
    if path is None:
        return None
    total = 0
    for part in (path, Path(str(path) + "-wal")):
        try:
            total += part.stat().st_size
        except OSError:
            continue
    return total


def _when(raw: Any) -> datetime | None:
    if not isinstance(raw, str):
        return None
    try:
        value = datetime.fromisoformat(raw)
    except ValueError:
        return None
    return value if value.tzinfo is not None else value.replace(tzinfo=UTC)


@router.get("/system", response_model=SystemOut, tags=["system"])
async def system(state: StateDep, session: SessionDep) -> dict[str, Any]:
    """Engine health for the owner: uptime, database, queue, scheduler, autopilot, backups and recent errors
    (secret-free, no business names)."""
    settings = state.settings
    now = utcnow()
    started_at: datetime = state.extras.get("started_at") or now
    tick = await session.get(SystemState, "scheduler")
    tick_value = dict(tick.value or {}) if tick is not None else {}
    last_tick = _when(tick_value.get("last_tick_at"))
    stale_after = timedelta(seconds=max(180.0, 3 * settings.scheduler_interval_s))
    scheduler_ok = last_tick is not None and now - last_tick <= stale_after and not tick_value.get("errors")
    status = await autopilot.describe(session, settings, now=now)
    errors = [{"at": now, "where": "settings", "message": problem}
              for problem in (state.store.problems() if state.store is not None else [])]
    errors += await recent_errors(session, 20)
    size = await asyncio.to_thread(_db_size, settings)
    return {
        "version": __version__, "started_at": started_at,
        "uptime_s": round(time.monotonic() - float(state.extras.get("started_monotonic") or time.monotonic()), 1),
        "dry_run": settings.dry_run, "db": {"kind": _backend(settings), "size_bytes": size},
        "queue": state.queue_kind, "scheduler": {"last_tick_at": last_tick, "ok": scheduler_ok},
        "autopilot_state": status["status"]["state"],
        "backups": await backups.status(session, settings, data_dir=state.extras.get("data_dir")),
        "recent_errors": errors[:20],
    }


@router.post("/system/test-alert", response_model=AlertTestOut, tags=["system"])
async def test_alert(state: StateDep) -> dict[str, Any]:
    """Send one test alert to ALERT_WEBHOOK_URL now and say whether it arrived."""
    if state.store is not None:
        await state.store.maybe_refresh()
    sent, error = await send_alert(state.settings, TEST_ALERT)
    if state.settings.alert_webhook_url:  # a working test clears the Setup warning; a failing one shows it
        await record_alert_outcome(state.session_factory, sent, error)
    return {"sent": sent, "error": error}


@router.post("/system/backup", response_model=BackupOut, tags=["system"])
async def backup(state: StateDep) -> dict[str, Any]:
    """Back the SQLite database up now (the file name only is returned)."""
    result = await backups.run_backup(state.settings, state.session_factory, data_dir=state.extras.get("data_dir"))
    return {"ok": result.ok, "file": result.file, "size_bytes": result.size_bytes, "error": result.error}


__all__ = ["FEATURES", "providers", "public", "router"]
