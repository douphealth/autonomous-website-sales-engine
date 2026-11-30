"""``GET /api/health`` (public), ``GET /api/config`` and ``GET /api/openapi.json``."""
from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Depends, Request
from fastapi.responses import JSONResponse
from sqlalchemy import text
from sqlalchemy.engine import make_url

from wse.app import professions
from wse.app.outreach.pitch import current_live_blockers
from wse.app.previews import choose_provider
from wse.app.settings import Settings
from wse.app.taxonomy import SOURCES

from .. import __version__
from ..auth import require_api
from ..deps import AppState
from ..schemas import ConfigOut, HealthOut, ProfessionOut, ProvidersOut
from . import SessionDep, StateDep

public = APIRouter()
router = APIRouter(prefix="/api", dependencies=[Depends(require_api)])


def _backend(settings: Settings) -> str:
    try:
        return make_url(settings.database_url).get_backend_name()
    except Exception:  # an unparsable URL: never echo it
        return "unknown"


@public.get("/api/health", response_model=HealthOut, tags=["system"])
async def health(request: Request) -> JSONResponse:
    """Liveness for load balancers and Docker: ``ok`` is true when the database answers."""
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
        providers=providers(settings), live_ready=not blockers, live_blockers=blockers)


@router.get("/openapi.json", include_in_schema=False)
async def openapi(request: Request) -> dict[str, Any]:
    schema: dict[str, Any] = request.app.openapi()
    return schema


__all__ = ["providers", "public", "router"]
