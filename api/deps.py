"""Shared request dependencies: the app state built by the lifespan and a database session per request."""
from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import httpx
from fastapi import HTTPException, Request
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from wse.app.devices import DeviceKeys, PairingLimiter
from wse.app.models import Channel
from wse.app.outreach.channels import OutreachChannel
from wse.app.pipeline import PipelineDeps
from wse.app.queue import JobQueue
from wse.app.settings import Settings
from wse.app.settings_store import SettingsStore

STATIC_DIR = Path(__file__).resolve().parent / "static"


@dataclass
class AppState:
    """Everything a request handler needs, created once per app in the lifespan.

    ``settings`` is the effective configuration: ``base_settings`` (environment and .env) with the owner's dashboard
    values on top, kept fresh by ``store`` (:class:`wse.app.settings_store.SettingsStore`; the app re-reads it at
    most every two seconds and at once after ``PATCH /api/settings``)."""

    base_settings: Settings
    session_factory: async_sessionmaker[AsyncSession]
    queue: JobQueue
    #: "inprocess" or "arq"
    queue_kind: str
    #: Outbound HTTP for providers (Stripe checkout, live senders). Never used in DRY_RUN pitches.
    http: httpx.AsyncClient
    pipeline_deps: PipelineDeps = field(default_factory=PipelineDeps)
    #: Injected live senders (tests); None builds them from the settings.
    channels: Mapping[Channel, OutreachChannel] | None = None
    static_dir: Path = STATIC_DIR
    sse_poll_s: float = 1.0
    sse_keepalive_s: float = 15.0
    #: An event stream ends after this long (the UI reconnects at once), so open streams never hold up a shutdown
    #: for longer than this.
    sse_max_s: float = 60.0
    #: Set when the server starts shutting down (SIGINT/SIGTERM under uvicorn): open event streams end at once.
    shutdown: asyncio.Event = field(default_factory=asyncio.Event)
    extras: dict[str, Any] = field(default_factory=dict)
    store: SettingsStore | None = None
    #: Device-key lookups for :func:`api.auth.require_api` (short cache; revocations here apply at once).
    devices: DeviceKeys = field(default_factory=DeviceKeys)
    #: Failed ``POST /api/pair`` attempts per client address and in total (in memory, this process only).
    pair_limiter: PairingLimiter = field(default_factory=PairingLimiter)

    @property
    def settings(self) -> Settings:
        return self.store.current() if self.store is not None else self.base_settings


def get_state(request: Request) -> AppState:
    state = getattr(request.app.state, "wse", None)
    if not isinstance(state, AppState):
        raise HTTPException(503, "the app is starting or stopping")
    return state


async def get_session(request: Request) -> AsyncIterator[AsyncSession]:
    """A session per request; rolled back on error (handlers commit what they change)."""
    state = get_state(request)
    async with state.session_factory() as session:
        try:
            yield session
        except BaseException:
            await session.rollback()
            raise


__all__ = ["STATIC_DIR", "AppState", "get_session", "get_state"]
