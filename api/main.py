"""FastAPI control plane: ``uvicorn api.main:app --host 127.0.0.1 --port 8000``.

* Without ``REDIS_URL`` the API process is the whole local app: its lifespan starts the in-process job queue and the
  scheduler, so campaigns run inside uvicorn. With ``REDIS_URL`` the API only enqueues to ARQ and
  ``python -m wse.app.worker`` runs the jobs and the scheduler.
* A local SQLite database is migrated to the Alembic head at startup; PostgreSQL is migrated by the operator
  (``alembic upgrade head``, the compose ``migrate`` service).
* ``/api/*`` needs ``Authorization: Bearer <API_TOKEN>`` (or a paired device's own ``wsed_`` key) when
  ``API_TOKEN`` is set, and is loopback-only (or a device key) when it is not (see :mod:`api.auth`);
  ``GET /api/health``, ``POST /api/pair`` (a single-use pairing code, failures rate-limited per client and in
  total) and the signed webhooks are public, as are the UI shell (``/``, ``/static``), previews
  (``/preview/{slug}``), the claim redirect (``/claim/{slug}``) and unsubscribe links (``/u/{token}``).
* CORS (with Private Network Access) only for origins in ``CORS_ORIGINS``. Request bodies are limited to 1 MiB.
* Settings are the environment's with the owner's dashboard values on top (:mod:`wse.app.settings_store`): the
  lifespan loads them, every request re-reads them when they are older than two seconds, and ``PATCH /api/settings``
  applies a change at once. ``GET /config.json`` (public) tells the bundled dashboard to use this origin.
* An unhandled error answers ``500 {"detail": "internal server error"}`` and is logged as its type and redacted path
  only (no traceback: SQL errors can carry business data); the engine also hides SQL parameters from errors.
* Event streams end after ``sse_max_s`` and at once when uvicorn starts shutting down (SIGINT/SIGTERM), so a
  watching browser never holds up a graceful shutdown; the UI reconnects.
"""
from __future__ import annotations

import asyncio
import contextlib
import logging
import os
import signal
import threading
import time
from collections.abc import AsyncIterator, Callable, Mapping
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

import anyio
import httpx
from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse, Response
from fastapi.staticfiles import StaticFiles
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker
from starlette.exceptions import HTTPException as StarletteHTTPException
from starlette.types import ASGIApp, Receive, Scope, Send

from wse import config as engine_config
from wse.app import alerts, db
from wse.app.models import Channel, utcnow
from wse.app.outreach.channels import OutreachChannel
from wse.app.pipeline import PipelineDeps, ensure_schema, get_deps
from wse.app.queue import ArqQueue, InProcessQueue, JobQueue, autodiscover
from wse.app.scheduler import run_scheduler
from wse.app.settings import API_TOKEN_RECOMMENDED_LENGTH, Settings, get_settings
from wse.app.settings_store import SettingsStore
from wse.app.verify.service import aclose_shared

from . import __version__
from .deps import STATIC_DIR, AppState
from .middleware import (
    CorsMiddleware,
    SecurityHeadersMiddleware,
    ServerErrorJsonMiddleware,
    install_access_log_redaction,
)
from .routes import autopilot as autopilot_routes
from .routes import campaigns, devices, leads, messages, orders, public, selftest, system, webhooks
from .routes import settings as settings_routes

try:  # the insights routes (overview, activity, attention, cross-campaign leads and messages, revenue)
    from .routes import insights
except ModuleNotFoundError as missing:  # pragma: no cover - only while that module does not exist
    if missing.name not in ("api.routes.insights", __name__.rsplit(".", 1)[0] + ".routes.insights"):
        raise
    insights = None  # type: ignore[assignment]

log = logging.getLogger("api")

MAX_BODY_BYTES = 1024 * 1024
#: Loggers whose INFO lines (ids and counts only, never business names) the app shows under a bare uvicorn.
APP_LOGGERS = ("wse", "api")


def configure_app_logging() -> bool:
    """Give the app's loggers an INFO stderr handler when nobody configured logging (uvicorn only configures its
    own loggers, so pipeline progress would otherwise be invisible). Leaves an existing configuration alone."""
    if logging.getLogger().handlers or any(logging.getLogger(name).handlers for name in APP_LOGGERS):
        return False
    handler = logging.StreamHandler()
    handler.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(name)s: %(message)s"))
    for name in APP_LOGGERS:
        logger = logging.getLogger(name)
        logger.addHandler(handler)
        logger.setLevel(logging.INFO)
        logger.propagate = False
    return True


def chain_shutdown_signals(event: asyncio.Event) -> Callable[[], None]:
    """Under a real uvicorn server (its own SIGINT/SIGTERM handler installed, main thread), wrap that handler so a
    shutdown signal also sets ``event``: open event streams end at once, so uvicorn's graceful shutdown (which waits
    for open connections before the lifespan shutdown stops the queue) is not held up by a watching UI. Returns a
    function that puts uvicorn's handlers back. Anywhere else (tests, other servers) it changes nothing."""
    if threading.current_thread() is not threading.main_thread():
        return lambda: None
    loop = asyncio.get_running_loop()
    installed: list[tuple[int, Any, Any]] = []
    for name in ("SIGINT", "SIGTERM", "SIGBREAK"):
        sig = getattr(signal, name, None)
        if sig is None:
            continue
        try:
            previous = signal.getsignal(sig)
        except (ValueError, OSError):  # pragma: no cover - not a valid signal here
            continue
        owner = getattr(previous, "__self__", None)
        if not callable(previous) or not type(owner).__module__.startswith("uvicorn"):
            continue

        def handler(signum: int, frame: Any, previous: Any = previous) -> None:
            loop.call_soon_threadsafe(event.set)
            previous(signum, frame)

        try:
            signal.signal(sig, handler)
        except (ValueError, OSError):  # pragma: no cover
            continue
        installed.append((sig, handler, previous))

    def restore() -> None:
        for sig, handler, previous in installed:
            with contextlib.suppress(ValueError, OSError):
                if signal.getsignal(sig) is handler:
                    signal.signal(sig, previous)

    return restore


class FreshSettingsMiddleware:
    """Before each request, re-read the dashboard settings when the app's copy is older than
    :data:`wse.app.settings_store.REFRESH_S` (one small query at most every two seconds; errors keep the last
    values), so several API processes follow a change made through any of them."""

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] == "http" and not str(scope.get("path", "")).startswith("/static/"):
            state = getattr(getattr(scope.get("app"), "state", None), "wse", None)
            if isinstance(state, AppState) and state.store is not None:
                await state.store.maybe_refresh()
        await self.app(scope, receive, send)


class _OptionalStaticFiles(StaticFiles):
    """``StaticFiles`` that answers 404 (instead of raising) while the UI directory does not exist yet."""

    async def check_config(self) -> None:
        if self.directory is not None and not await anyio.to_thread.run_sync(os.path.isdir, self.directory):
            return
        await super().check_config()

    def file_response(self, *args: Any, **kwargs: Any) -> Response:
        # UI modules are not fingerprinted, so browsers must revalidate them or an upgrade runs stale JS.
        response = super().file_response(*args, **kwargs)
        response.headers["Cache-Control"] = "no-cache"
        return response


def create_app(
    settings: Settings | None = None,
    *,
    session_factory: async_sessionmaker[AsyncSession] | None = None,
    queue: JobQueue | None = None,
    http: httpx.AsyncClient | None = None,
    pipeline_deps: PipelineDeps | None = None,
    channels: Mapping[Channel, OutreachChannel] | None = None,
    background: bool | None = None,
    migrate: bool | None = None,
    static_dir: Path | None = None,
    data_dir: Path | None = None,
    sse_poll_s: float = 1.0,
    sse_keepalive_s: float = 15.0,
    sse_max_s: float = 60.0,
) -> FastAPI:
    """Build the app. Every keyword exists for tests and embedding; the defaults are the production wiring.

    ``settings`` defaults to :func:`get_settings` at startup (not at import). ``session_factory`` and ``queue``
    replace the database and job queue the lifespan would create; ``http`` is the outbound client for providers;
    ``pipeline_deps`` the pipeline's clients; ``channels`` live senders. ``background`` (default: when the queue is
    in-process) runs the scheduler in this process; ``migrate`` (default: when the app opens its own database)
    brings a SQLite database to the Alembic head.
    """
    statics = static_dir or STATIC_DIR

    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        s = settings or get_settings()
        install_access_log_redaction()
        configure_app_logging()
        engine: AsyncEngine | None = None
        factory = session_factory
        if factory is None:
            # hide_parameters: database errors never carry row values (names, contacts, reply text) into a log.
            engine = db.create_engine_for(s, hide_parameters=True)
            factory = db.session_factory(engine=engine)
            if migrate is not False:
                await ensure_schema(s, engine=engine)
        data_path = data_dir or engine_config.data_dir()
        store = SettingsStore(s, factory, data_dir=data_path)
        try:
            await store.refresh()
        except Exception as exc:  # an unmigrated database: the environment's settings apply until it is
            log.warning("dashboard settings not loaded (%s); using the environment's", type(exc).__name__)
        deps = pipeline_deps or get_deps()
        autodiscover()
        job_queue: JobQueue = queue if queue is not None else (
            ArqQueue(s) if s.redis_url else InProcessQueue(s, session_factory=factory, http=deps))
        kind = "arq" if isinstance(job_queue, ArqQueue) else "inprocess"
        if isinstance(job_queue, InProcessQueue):
            await job_queue.start()
        client = http or httpx.AsyncClient(timeout=max(s.http_timeout_s, 10.0), follow_redirects=False)
        stop = asyncio.Event()
        scheduler: asyncio.Task[None] | None = None
        run_background = background if background is not None else kind == "inprocess"
        if run_background:
            scheduler = asyncio.create_task(run_scheduler(job_queue, s, stop), name="wse-api-scheduler")
        shutting_down = asyncio.Event()
        restore_signals = chain_shutdown_signals(shutting_down)
        app.state.wse = AppState(
            base_settings=s, session_factory=factory, queue=job_queue, queue_kind=kind, http=client,
            pipeline_deps=deps, channels=channels, static_dir=statics, sse_poll_s=sse_poll_s,
            sse_keepalive_s=sse_keepalive_s, sse_max_s=sse_max_s, shutdown=shutting_down, store=store,
            extras={"data_dir": data_path, "started_at": utcnow(), "started_monotonic": time.monotonic()})
        log.info("campaign app started (queue=%s, dry_run=%s, scheduler=%s)", kind, store.current().dry_run,
                 run_background)
        if s.api_token and len(s.api_token) < API_TOKEN_RECOMMENDED_LENGTH:
            log.warning("API_TOKEN is shorter than %d characters: use a long random token before exposing the API "
                        "beyond this machine", API_TOKEN_RECOMMENDED_LENGTH)
        try:
            yield
        finally:
            shutting_down.set()
            restore_signals()
            app.state.wse = None
            stop.set()
            if scheduler is not None:
                with contextlib.suppress(asyncio.CancelledError):
                    await scheduler
            if queue is None:
                await job_queue.stop()
            await alerts.drain(timeout=5.0)
            if http is None:
                await client.aclose()
            with contextlib.suppress(Exception):
                await aclose_shared()
            if engine is not None:
                await engine.dispose()

    app = FastAPI(title="Website Sales Engine", version=__version__, lifespan=lifespan, docs_url=None,
                  redoc_url=None, openapi_url=None, max_body_size=MAX_BODY_BYTES)
    app.state.wse = None
    # Innermost first: unhandled errors become a JSON 500 without a logged traceback (see ServerErrorJsonMiddleware).
    app.add_middleware(FreshSettingsMiddleware)
    app.add_middleware(ServerErrorJsonMiddleware)
    app.add_middleware(SecurityHeadersMiddleware)
    app.add_middleware(CorsMiddleware)  # outermost: preflights are answered before anything else
    app.include_router(system.public)
    app.include_router(system.router)
    app.include_router(devices.public)  # the pairing limiter and device-key cache live on AppState
    app.include_router(devices.router)
    app.include_router(webhooks.router)
    app.include_router(campaigns.router)
    app.include_router(leads.router)
    app.include_router(orders.router)
    app.include_router(messages.router)
    app.include_router(settings_routes.router)
    app.include_router(autopilot_routes.router)
    app.include_router(selftest.router)
    if insights is not None:
        app.include_router(insights.router)
    app.include_router(public.router)
    app.mount("/static", _OptionalStaticFiles(directory=str(statics), check_dir=False), name="static")

    @app.exception_handler(StarletteHTTPException)
    async def http_error(request: Request, exc: StarletteHTTPException) -> JSONResponse:
        headers = dict(exc.headers) if exc.headers else None
        return JSONResponse({"detail": exc.detail}, status_code=exc.status_code, headers=headers)

    @app.exception_handler(RequestValidationError)
    async def validation_error(request: Request, exc: RequestValidationError) -> JSONResponse:
        errors: list[dict[str, Any]] = []
        for error in exc.errors():
            errors.append({k: error[k] for k in ("loc", "msg", "type") if k in error})
        return JSONResponse({"detail": errors}, status_code=422)

    return app


app = create_app()

__all__ = ["MAX_BODY_BYTES", "FreshSettingsMiddleware", "app", "create_app"]
