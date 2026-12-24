"""Phase 6 HTTP API: auth, CORS/PNA, every route's contract, public pages and webhooks. Fully offline.

The app runs in-process (``httpx.ASGITransport``) with the lifespan entered explicitly, a recording job queue (no
background work), the test database from conftest, and an outbound HTTP client that refuses every request unless a
test injects a mocked provider. Fixture data is synthetic (555-01xx numbers, .invalid/.test domains).
"""
from __future__ import annotations

import asyncio
import csv
import dataclasses
import io
import json
import logging
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from datetime import timedelta
from pathlib import Path
from typing import Any, cast

import httpx
import pytest
from fastapi import FastAPI, Request
from sqlalchemy import func, select, update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from api.main import APP_LOGGERS, chain_shutdown_signals, configure_app_logging, create_app
from api.middleware import AccessLogRedactor, redact_path
from api.routes.campaigns import event_stream
from api.serialize import csv_safe
from tests.app.factories import make_campaign, make_lead
from tests.app.test_phase5_support import OPERATOR_ADDRESS, REPLY_SECRET, STRIPE_SECRET, live_settings
from wse.app.insights import attention
from wse.app.models import (
    BusinessLead,
    Campaign,
    CampaignStatus,
    Channel,
    ConversionEvent,
    ConversionKind,
    LeadTransition,
    OutreachMessage,
    OutreachStatus,
    PreviewSite,
    Suppression,
    SuppressionKind,
    VerificationEvidence,
    WebsiteStatus,
    utcnow,
)
from wse.app.outreach.inbound import sign_generic
from wse.app.outreach.orchestrator import DELIVERY_UNKNOWN
from wse.app.outreach.tokens import make_unsubscribe_token
from wse.app.outreach.views import record_view
from wse.app.previews.cloudflare import PREVIEW_TTL_DAYS
from wse.app.settings import Settings, normalize_origin
from wse.app.states import LeadState, ReasonCode

TOKEN = "fixture-api-token-0123456789"
LOOPBACK = ("127.0.0.1", 50000)
REMOTE = ("203.0.113.7", 50000)
BASE = "http://127.0.0.1:8000"
UI_ORIGIN = "https://fixture-ui.pages.dev"
PREVIEW_HTML = ("<!doctype html><html lang=\"en\"><head><title>Unofficial preview: Example Plumbing 1</title></head>"
                "<body>"
                "<a href=\"http://localhost:8000/claim/x\">Claim this website</a><h1>Example Plumbing 1</h1>"
                "</body></html>")
CAMPAIGN_KEYS = {"id", "name", "region_query", "region_label", "bbox", "profession", "profession_label", "status",
                 "dry_run", "limits", "error", "created_at", "started_at", "finished_at", "funnel", "stages",
                 "disqualified_by_reason", "sources", "messages", "cost_usd", "settling"}
LEAD_KEYS = {"id", "slug", "name", "city", "region", "postcode", "phone", "email", "listed_website", "state",
             "reason_code", "website_status", "confidence_score", "commercial_score", "preview_url", "updated_at",
             "absence_check"}
MESSAGE_KEYS = {"id", "lead_id", "lead_name", "channel", "to_address", "subject", "body", "variant", "touch",
                "status", "dry_run", "provider", "error", "scheduled_at", "sent_at", "created_at"}


class RecordingQueue:
    """A job queue that only records what was enqueued (job ids stay "active" until ``release``)."""

    def __init__(self) -> None:
        self.jobs: list[tuple[str, str | None, dict[str, Any]]] = []
        self.active: set[str] = set()

    async def enqueue(self, name: str, /, *, job_id: str | None = None, defer_s: float = 0.0, **kwargs: Any) -> bool:
        if job_id is not None and job_id in self.active:
            return False
        if job_id is not None:
            self.active.add(job_id)
        self.jobs.append((name, job_id, kwargs))
        return True

    async def start(self) -> None:
        return None

    async def stop(self) -> None:
        return None

    async def join(self, timeout: float | None = None) -> None:  # noqa: ASYNC109 - protocol signature
        return None


class Trap:
    """Outbound HTTP for the app: records every request and answers with ``respond`` (default: refuse)."""

    def __init__(self, respond: Callable[[httpx.Request], httpx.Response] | None = None) -> None:
        self.requests: list[httpx.Request] = []
        self._respond = respond
        self.client = httpx.AsyncClient(transport=httpx.MockTransport(self._handle))

    def _handle(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        if self._respond is None:
            raise httpx.ConnectError("no provider may be contacted here", request=request)
        return self._respond(request)


@dataclass
class Api:
    app: FastAPI
    client: httpx.AsyncClient
    queue: RecordingQueue
    trap: Trap
    sf: async_sessionmaker[AsyncSession]
    settings: Settings
    clients: dict[tuple[str, int], httpx.AsyncClient] = field(default_factory=dict)

    def as_client(self, addr: tuple[str, int], base_url: str = BASE) -> httpx.AsyncClient:
        key = (addr[0], hash(base_url) & 0xFFFF)
        if key not in self.clients:
            self.clients[key] = httpx.AsyncClient(transport=httpx.ASGITransport(app=self.app, client=addr),
                                                  base_url=base_url)
        return self.clients[key]


@asynccontextmanager
async def serve(settings: Settings, sf: async_sessionmaker[AsyncSession], tmp: Path, *,
                trap: Trap | None = None, static_dir: Path | None = None, **kw: Any) -> AsyncIterator[Api]:
    queue = RecordingQueue()
    trap = trap or Trap()
    static = static_dir or tmp / "no-static"
    app = create_app(settings, session_factory=sf, queue=queue, http=trap.client, background=False,
                     static_dir=static, data_dir=tmp, **kw)
    async with app.router.lifespan_context(app):
        transport = httpx.ASGITransport(app=app, client=LOOPBACK)
        async with httpx.AsyncClient(transport=transport, base_url=BASE) as client:
            api = Api(app, client, queue, trap, sf, settings)
            try:
                yield api
            finally:
                for extra in api.clients.values():
                    await extra.aclose()
    await trap.client.aclose()


@pytest.fixture
async def api(settings: Settings, session_factory: async_sessionmaker[AsyncSession], tmp_path: Path
              ) -> AsyncIterator[Api]:
    async with serve(settings, session_factory, tmp_path) as running:
        yield running


# ------------------------------------------------------------------------------------------------ seeding
async def add_campaign(sf: async_sessionmaker[AsyncSession], **over: Any) -> Campaign:
    over.setdefault("status", CampaignStatus.COMPLETED)
    campaign = make_campaign(**over)
    async with sf() as session:
        session.add(campaign)
        await session.commit()
    return campaign


async def add_lead(sf: async_sessionmaker[AsyncSession], campaign: Campaign, i: int = 1, *,
                   preview: bool | None = None, history: tuple[LeadState, ...] = (), **over: Any) -> BusinessLead:
    over.setdefault("state", LeadState.ENRICHED)
    over.setdefault("reason_code", ReasonCode.CONTACT_FOUND)
    over.setdefault("website_status", WebsiteStatus.NO_SITE)
    lead = make_lead(campaign, i, **over)
    async with sf() as session:
        session.add(lead)
        await session.flush()
        previous: LeadState | None = None
        at = utcnow() - timedelta(minutes=10)
        for n, state in enumerate((LeadState.DISCOVERED, *history)):
            session.add(LeadTransition(lead_id=lead.id, from_state=previous, to_state=state, reason_code="MANUAL",
                                       detail={}, at=at + timedelta(seconds=n)))
            previous = state
        if preview if preview is not None else lead.state not in (LeadState.DISCOVERED, LeadState.VERIFYING):
            session.add(PreviewSite(lead_id=lead.id, slug=lead.slug, version=1, template="home_service",
                                    files={"index.html": PREVIEW_HTML, "notes.txt": "fixture"}, qa_passed=True,
                                    qa_report={"passed": True, "errors": [], "warnings": [],
                                               "copy": {"source": "template", "rejected": []}}))
        await session.commit()
    return lead


async def add_message(sf: async_sessionmaker[AsyncSession], lead: BusinessLead, **over: Any) -> OutreachMessage:
    values: dict[str, Any] = {"lead_id": lead.id, "campaign_id": lead.campaign_id, "channel": Channel.EMAIL,
                              "to_address": lead.email or "owner@example-plumbing.invalid", "subject": "Preview",
                              "body": "Hello", "touch": 1, "status": OutreachStatus.QUEUED, "dry_run": True,
                              "idempotency_key": f"fixture:{lead.id}:{over.get('channel', 'email')}"}
    values.update(over)
    message = OutreachMessage(**values)
    async with sf() as session:
        session.add(message)
        await session.commit()
    return message


async def lead_state(sf: async_sessionmaker[AsyncSession], lead_id: str) -> tuple[LeadState, str | None]:
    async with sf() as session:
        row = (await session.execute(select(BusinessLead.state, BusinessLead.reason_code)
                                     .where(BusinessLead.id == lead_id))).one()
        return LeadState(row[0]), row[1]


# ------------------------------------------------------------------------------------------------ settings
def test_phase6_settings_parse_and_hide_the_token() -> None:
    s = Settings.from_env({"WSE_DOTENV": "", "API_TOKEN": TOKEN, "SCHEDULER_INTERVAL_S": "15",
                           "CORS_ORIGINS": " https://Fixture-UI.pages.dev/ , http://localhost:5173,https://a.test:443"})
    assert s.api_token == TOKEN and TOKEN not in repr(s) and s.redacted()["api_token"] == "<set>"
    assert s.cors_origins == ("https://fixture-ui.pages.dev", "http://localhost:5173", "https://a.test")
    assert s.scheduler_interval_s == 15.0
    defaults = Settings.from_env({"WSE_DOTENV": ""})
    assert (defaults.api_token, defaults.cors_origins, defaults.scheduler_interval_s) == (None, (), 60.0)
    for bad in ("*", "https://ui.test/path", "ftp://ui.test", "https://user@ui.test"):
        with pytest.raises(ValueError, match="CORS_ORIGINS"):
            Settings.from_env({"WSE_DOTENV": "", "CORS_ORIGINS": bad})
    with pytest.raises(ValueError, match="SCHEDULER_INTERVAL_S"):
        Settings.from_env({"WSE_DOTENV": "", "SCHEDULER_INTERVAL_S": "0"})
    assert normalize_origin("HTTP://LocalHost:80") == "http://localhost"


@pytest.mark.parametrize("weak", ["a", "changeme", "password12345", "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa",
                                  "abababababababababababababab", "has a space 0123456789abcdef"])
def test_guessable_api_tokens_are_refused(weak: str) -> None:
    """Regression: any non-empty API_TOKEN was accepted, so a short one could be brute-forced over a tunnel."""
    with pytest.raises(ValueError, match="API_TOKEN") as refused:
        Settings.from_env({"WSE_DOTENV": "", "API_TOKEN": weak})
    assert (len(weak) < 4 or weak not in str(refused.value)) and "token_urlsafe(32)" in str(refused.value)
    strong = "Zq3" + "x7K-pL0_mN9vB2cR5tY8wE1aS4dF6gH"
    assert Settings.from_env({"WSE_DOTENV": "", "API_TOKEN": strong}).api_token == strong


# ------------------------------------------------------------------------------------------------ auth
async def test_token_auth(settings: Settings, session_factory: async_sessionmaker[AsyncSession],
                          tmp_path: Path) -> None:
    async with serve(dataclasses.replace(settings, api_token=TOKEN), session_factory, tmp_path) as api:
        missing = await api.client.get("/api/campaigns")
        assert missing.status_code == 401 and missing.headers["www-authenticate"] == "Bearer"
        assert missing.json() == {"detail": "missing or invalid API token"}
        assert (await api.client.get("/api/campaigns", headers={"Authorization": "Bearer wrong"})).status_code == 401
        assert (await api.client.get("/api/campaigns", headers={"Authorization": TOKEN})).status_code == 401
        good = {"Authorization": f"Bearer {TOKEN}"}
        assert (await api.client.get("/api/campaigns", headers=good)).json() == {"items": []}
        remote = api.as_client(REMOTE)
        assert (await remote.get("/api/campaigns", headers=good)).status_code == 200  # a token works from anywhere
        assert (await remote.get("/api/config")).status_code == 401
        assert (await remote.get("/api/health")).status_code == 200  # public
        assert (await remote.get("/api/campaigns/x/events")).status_code == 401
        assert (await remote.get("/api/openapi.json", headers=good)).json()["info"]["title"]


async def test_without_a_token_only_loopback_is_served(api: Api) -> None:
    assert (await api.client.get("/api/campaigns")).status_code == 200
    for addr, base, headers in ((REMOTE, BASE, {}),
                                (LOOPBACK, BASE, {"X-Forwarded-For": "198.51.100.4"}),
                                (LOOPBACK, "http://rebind.example:8000", {})):
        refused = await api.as_client(addr, base).get("/api/campaigns", headers=headers)
        assert refused.status_code == 403
        assert "API_TOKEN" in refused.json()["detail"]
    assert (await api.as_client(("::1", 50000), "http://[::1]:8000").get("/api/campaigns")).status_code == 200
    assert (await api.as_client(LOOPBACK, "http://localhost:8000").get("/api/campaigns")).status_code == 200
    # Public routes stay public for remote clients.
    remote = api.as_client(REMOTE)
    assert (await remote.get("/api/health")).status_code == 200
    assert (await remote.post("/api/webhooks/reply", content=b"{}")).status_code == 503  # no secret configured
    assert (await remote.get("/api/openapi.json")).status_code == 403


async def test_cross_site_writes_are_refused(api: Api) -> None:
    body = {"region": "-83.1,39.9,-82.9,40.1", "profession": "plumber"}
    evil = await api.client.post("/api/campaigns", json=body, headers={"Origin": "https://evil.example"})
    assert evil.status_code == 403 and "CORS_ORIGINS" in evil.json()["detail"]
    same = await api.client.post("/api/campaigns", json=body, headers={"Origin": BASE})
    assert same.status_code == 201
    assert (await api.client.get("/api/campaigns", headers={"Origin": "https://evil.example"})).status_code == 200


async def test_cors_and_private_network_preflight(settings: Settings, session_factory: async_sessionmaker[AsyncSession],
                                                  tmp_path: Path) -> None:
    configured = dataclasses.replace(settings, cors_origins=(UI_ORIGIN,), api_token=TOKEN)
    async with serve(configured, session_factory, tmp_path) as api:
        preflight = await api.client.options("/api/campaigns", headers={
            "Origin": UI_ORIGIN, "Access-Control-Request-Method": "POST",
            "Access-Control-Request-Headers": "authorization, content-type",
            "Access-Control-Request-Private-Network": "true"})
        assert preflight.status_code == 204
        assert preflight.headers["access-control-allow-origin"] == UI_ORIGIN
        assert preflight.headers["access-control-allow-private-network"] == "true"
        assert preflight.headers["access-control-allow-methods"] == "GET, POST, PATCH, DELETE, OPTIONS"
        assert preflight.headers["access-control-allow-headers"] == "Authorization, Content-Type"
        no_pna = await api.client.options("/api/campaigns", headers={
            "Origin": UI_ORIGIN, "Access-Control-Request-Method": "GET"})
        assert no_pna.status_code == 204 and "access-control-allow-private-network" not in no_pna.headers
        for headers in ({"Origin": "https://other.pages.dev", "Access-Control-Request-Method": "GET",
                         "Access-Control-Request-Private-Network": "true"},
                        {"Origin": UI_ORIGIN, "Access-Control-Request-Method": "PUT"},
                        {"Origin": UI_ORIGIN, "Access-Control-Request-Method": "GET",
                         "Access-Control-Request-Headers": "x-custom"}):
            refused = await api.client.options("/api/campaigns", headers=headers)
            assert refused.status_code == 403
            assert "access-control-allow-origin" not in refused.headers
            assert "access-control-allow-private-network" not in refused.headers
        auth = {"Authorization": f"Bearer {TOKEN}"}
        simple = await api.client.get("/api/campaigns", headers={"Origin": UI_ORIGIN, **auth})
        assert simple.headers["access-control-allow-origin"] == UI_ORIGIN and "Origin" in simple.headers["vary"]
        other = await api.client.get("/api/campaigns", headers={"Origin": "https://other.pages.dev", **auth})
        assert other.status_code == 200 and "access-control-allow-origin" not in other.headers
        write = await api.client.post("/api/campaigns", headers={"Origin": UI_ORIGIN, **auth},
                                      json={"region": "-83.1,39.9,-82.9,40.1", "profession": "plumber"})
        assert write.status_code == 201


def test_pages_deployment_addresses_follow_their_project() -> None:
    ui = "fixture-ui.pages.dev"
    s = Settings.from_env(env={"CORS_ORIGINS": f"https://{ui},https://b.other.pages.dev,https://plain.example.com",
                               "API_TOKEN": TOKEN}, dotenv_path=None)
    for origin in (f"https://{ui}", f"https://a86daaa0.{ui}", f"https://my-branch.{ui}", f"HTTPS://A86DAAA0.{ui}:443",
                   "https://b.other.pages.dev"):
        assert s.allows_origin(origin), origin
    for refused in (None, "", "null", "https://pages.dev", "https://evil.pages.dev", f"http://a86daaa0.{ui}",
                   f"https://a86daaa0.{ui}:8443", f"https://x.y.{ui}", f"https://evil-{ui}", f"https://evil{ui}",
                   f"https://.{ui}", f"https://a86daaa0.{ui}.evil.example", f"https://evil.example/a86daaa0.{ui}",
                   f"https://a86daaa0.{ui}@evil.example", f"https://evil.example\n.{ui}", f"https://a86daaa0.{ui}.",
                   "https://other.pages.dev", "https://c.other.pages.dev", "https://x.b.other.pages.dev",
                   "https://x.plain.example.com"):
        assert not s.allows_origin(refused), refused
    assert s.frame_origins == (*s.cors_origins, f"https://*.{ui}")
    # Without a key, pages on this machine's browser need none: only the exact list counts.
    keyless = dataclasses.replace(s, api_token=None)
    assert keyless.allows_origin(f"https://{ui}") and not keyless.allows_origin(f"https://a86daaa0.{ui}")
    assert keyless.frame_origins == keyless.cors_origins


async def test_pages_deployment_address_may_call_the_api(settings: Settings, tmp_path: Path,
                                                         session_factory: async_sessionmaker[AsyncSession]) -> None:
    configured = dataclasses.replace(settings, cors_origins=(UI_ORIGIN,), api_token=TOKEN)
    deployment = UI_ORIGIN.replace("https://", "https://a86daaa0.")
    body = {"region": "-83.1,39.9,-82.9,40.1", "profession": "plumber"}
    async with serve(configured, session_factory, tmp_path) as api:
        preflight = await api.client.options("/api/pair", headers={
            "Origin": deployment, "Access-Control-Request-Method": "POST",
            "Access-Control-Request-Headers": "content-type"})
        assert preflight.status_code == 204 and preflight.headers["access-control-allow-origin"] == deployment
        # Allowed by origin only: the key is still required.
        for auth, status in (({}, 401), ({"Authorization": f"Bearer {TOKEN}"}, 201)):
            res = await api.client.post("/api/campaigns", headers={"Origin": deployment, **auth}, json=body)
            assert res.status_code == status and res.headers["access-control-allow-origin"] == deployment
        stranger = await api.client.post("/api/campaigns", json=body, headers={
            "Origin": "https://evil.pages.dev", "Authorization": f"Bearer {TOKEN}"})
        assert stranger.status_code == 403 and "access-control-allow-origin" not in stranger.headers


async def test_without_cors_origins_nothing_is_allowed(api: Api) -> None:
    preflight = await api.client.options("/api/campaigns", headers={
        "Origin": UI_ORIGIN, "Access-Control-Request-Method": "GET"})
    assert preflight.status_code == 403 and "access-control-allow-origin" not in preflight.headers


# ------------------------------------------------------------------------------------------------ system
@pytest.mark.sqlite_only
async def test_health_and_config(settings: Settings, session_factory: async_sessionmaker[AsyncSession],
                                 tmp_path: Path) -> None:
    async with serve(settings, session_factory, tmp_path) as api:
        health = await api.client.get("/api/health")
        assert health.json() == {"ok": True, "db": "sqlite", "queue": "inprocess", "dry_run": True,
                                 "version": "1.0.0", "pairing": True}
        config = (await api.client.get("/api/config")).json()
        assert config["dry_run"] is True and config["require_approval"] is True
        keys = [p["key"] for p in config["professions"]]
        assert "plumber" in keys and {"key": "dentist", "label": "Dentist", "family": "dental"} in config["professions"]
        assert config["providers"] == {"google_places": False, "serper": False, "brave": False, "llm": None,
                                       "hunter": False, "resend": False, "smtp": False, "twilio": False,
                                       "stripe": False, "cloudflare": False}
        assert config["live_ready"] is False
        assert any("DRY_RUN" in b for b in config["live_blockers"])
        assert any("OPERATOR_POSTAL_ADDRESS" in b for b in config["live_blockers"])
        assert any("PUBLIC_BASE_URL" in b for b in config["live_blockers"])
    ready = live_settings(settings, anthropic_api_key="sk-ant-fixture", serper_api_key="serper-fixture")
    async with serve(ready, session_factory, tmp_path) as api:
        config = (await api.client.get("/api/config")).json()
        assert config["live_ready"] is True and config["live_blockers"] == []
        assert config["providers"]["llm"] == "anthropic" and config["providers"]["resend"] is True
        assert config["providers"]["serper"] is True
        assert "sk-ant-fixture" not in json.dumps(config)


async def test_health_reports_a_broken_database(settings: Settings, tmp_path: Path) -> None:
    from wse.app import db

    engine = db.create_engine_for(settings, url="sqlite+aiosqlite:///" + (tmp_path / "x" / "y.db").as_posix())
    sf = db.session_factory(engine=engine)
    await engine.dispose()
    (tmp_path / "x").rename(tmp_path / "gone")
    (tmp_path / "x").write_text("not a directory", encoding="utf-8")  # the database file can no longer open
    async with serve(settings, sf, tmp_path) as api:
        response = await api.client.get("/api/health")
        assert response.status_code == 503 and response.json()["ok"] is False
    await engine.dispose()


async def test_ui_shell_and_static_files(settings: Settings, session_factory: async_sessionmaker[AsyncSession],
                                         tmp_path: Path) -> None:
    async with serve(settings, session_factory, tmp_path) as api:
        fallback = await api.client.get("/")
        assert fallback.status_code == 200 and "index.html is missing" in fallback.text
        assert (await api.client.get("/static/app.js")).status_code == 404
    static = tmp_path / "static"
    static.mkdir()
    (static / "index.html").write_text("<!doctype html><title>UI</title>", encoding="utf-8")
    (static / "app.js").write_text("console.log('ui')", encoding="utf-8")
    async with serve(settings, session_factory, tmp_path, static_dir=static) as api:
        page = await api.as_client(REMOTE).get("/")  # public
        assert page.status_code == 200 and "<title>UI</title>" in page.text
        # The same strict policy the Cloudflare Pages build sends (scripts/build-pages.mjs).
        csp = page.headers["content-security-policy"]
        for directive in ("default-src 'self'", "script-src 'self'", "style-src 'self'", "object-src 'none'",
                          "base-uri 'none'", "frame-ancestors 'none'", "connect-src 'self' http: https:"):
            assert directive in csp, directive
        assert "unsafe-inline" not in csp and "unsafe-eval" not in csp
        assert page.headers["permissions-policy"] == "camera=(), microphone=(), geolocation=(), payment=()"
        assert page.headers["cross-origin-opener-policy"] == "same-origin"
        assert page.headers["x-frame-options"] == "DENY"
        asset = await api.client.get("/static/app.js")
        assert asset.status_code == 200 and "javascript" in asset.headers["content-type"]


def test_app_logging_is_configured_only_when_nobody_did(monkeypatch: pytest.MonkeyPatch) -> None:
    assert configure_app_logging() is False  # pytest's capture handler is on the root logger
    root = logging.getLogger()
    monkeypatch.setattr(root, "handlers", [])
    for name in APP_LOGGERS:
        logger = logging.getLogger(name)
        monkeypatch.setattr(logger, "handlers", [])
        monkeypatch.setattr(logger, "level", logger.level)
        monkeypatch.setattr(logger, "propagate", logger.propagate)
    assert configure_app_logging() is True
    assert logging.getLogger("wse.app.pipeline").getEffectiveLevel() == logging.INFO
    assert configure_app_logging() is False  # idempotent


def test_access_log_never_shows_slugs_tokens_or_queries() -> None:
    assert redact_path("/preview/example-plumbing-1-austin-ab12cd34/") == "/preview/<redacted>"
    shot = "/preview/example-plumbing-1-austin-ab12cd34/screenshot-desktop.png"
    assert redact_path(shot) == "/preview/<redacted>/..."
    assert redact_path("/claim/example-plumbing-1") == "/claim/<redacted>"
    assert redact_path("/u/" + "a" * 32 + ".sig") == "/u/<redacted>"
    assert redact_path("/api/campaigns/abc/leads?q=Example%20Plumbing") == "/api/campaigns/abc/leads"
    record = logging.LogRecord("uvicorn.access", logging.INFO, __file__, 1, '%s - "%s %s HTTP/%s" %d',
                               ("127.0.0.1:5000", "GET", "/preview/example-plumbing-1/", "1.1", 200), None)
    assert AccessLogRedactor().filter(record) and record.getMessage().endswith('"GET /preview/<redacted> HTTP/1.1" 200')


# ------------------------------------------------------------------------------------------------ campaigns
async def test_create_campaign_validates_and_enqueues(api: Api) -> None:
    created = await api.client.post("/api/campaigns", json={
        "region": "  -97.80, 30.20,-97.60,30.40 ", "profession": "Plumbers", "limits": {"max_leads": 40}})
    assert created.status_code == 201, created.text
    body = created.json()
    assert set(body) == CAMPAIGN_KEYS
    assert len(body["id"]) == 32 and body["status"] == "CREATED" and body["dry_run"] is True
    assert body["profession"] == "plumber" and body["profession_label"] == "Plumber"
    assert body["bbox"] == [-97.8, 30.2, -97.6, 30.4] and body["limits"] == {"max_leads": 40}
    assert body["funnel"]["discovered"] == 0 and body["sources"] is None and body["cost_usd"] == 0.0
    assert body["created_at"].endswith("Z")
    assert api.queue.jobs == [("campaign_run", f"campaign_run:{body['id']}", {"campaign_id": body["id"]})]
    named = await api.client.post("/api/campaigns", json={"region": "Austin, TX", "profession": "hvac",
                                                          "name": "Spring push", "dry_run": False})
    assert named.status_code == 201
    assert named.json()["name"] == "Spring push" and named.json()["bbox"] is None and named.json()["dry_run"] is False

    for payload in ({"region": "Austin, TX", "profession": "astronaut"},
                    {"region": "   ", "profession": "plumber"},
                    {"region": "-200,0,1,1", "profession": "plumber"},
                    {"region": "1,2,3", "profession": "plumber"},
                    {"region": "-120,20,-70,50", "profession": "plumber"},  # larger than the area limit
                    {"region": "Austin, TX", "profession": "plumber", "limits": {"max_leads": 0}},
                    {"region": "Austin, TX", "profession": "plumber", "limits": {"surprise": 1}},
                    {"region": "Austin, TX", "profession": "plumber", "limits": {"_run": {}}},
                    {"region": "Austin, TX", "profession": "plumber", "extra": True},
                    {"profession": "plumber"}):
        refused = await api.client.post("/api/campaigns", json=payload)
        assert refused.status_code == 422, payload
    assert len(api.queue.jobs) == 2


async def test_campaign_list_detail_and_aggregates(api: Api) -> None:
    campaign = await add_campaign(api.sf, region_query="Exampleville, OH")
    queued = await add_lead(api.sf, campaign, 1, state=LeadState.OUTREACH_QUEUED, reason_code=ReasonCode.QUEUED,
                            commercial_score=80, confidence_score=60,
                            history=(LeadState.VERIFYING, LeadState.ACTIVE_NO_SITE, LeadState.PREVIEW_BUILT,
                                     LeadState.ENRICHED, LeadState.OUTREACH_QUEUED))
    await add_lead(api.sf, campaign, 2, state=LeadState.DISQUALIFIED, reason_code=ReasonCode.HAS_WEBSITE,
                   website_status=WebsiteStatus.VERIFIED_SITE, commercial_score=90, preview=False,
                   history=(LeadState.VERIFYING, LeadState.DISQUALIFIED))
    await add_lead(api.sf, campaign, 3, state=LeadState.DISQUALIFIED, reason_code=ReasonCode.SUPPRESSED,
                   commercial_score=10, name="Zeta Drains", city="Otherton",
                   history=(LeadState.VERIFYING, LeadState.ACTIVE_NO_SITE, LeadState.PREVIEW_BUILT,
                            LeadState.DISQUALIFIED))
    await add_lead(api.sf, campaign, 4, state=LeadState.DISCOVERED, reason_code=ReasonCode.DISCOVERED,
                   website_status=WebsiteStatus.UNKNOWN, preview=False)
    await add_message(api.sf, queued, status=OutreachStatus.QUEUED)
    await add_message(api.sf, queued, channel=Channel.CALL, to_address="+16145550101",
                      idempotency_key="fixture:call")
    async with api.sf() as session:
        session.add(VerificationEvidence(lead_id=queued.id, kind="search_query", source="serper", outcome="ok",
                                         cost_usd=0.002))
        stored = await session.get(Campaign, campaign.id)
        assert stored is not None
        stored.limits = {"max_leads": 50, "_run": {"discovery": {"ok": True, "cost_usd": 0.07, "sources": {
            "osm": {"status": "ok", "found": 4, "requests": 1, "cost_usd": 0.0, "elapsed_s": 1.0},
            "google": {"status": "disabled", "found": 0, "requests": 0, "cost_usd": 0.0}}}}}
        await session.commit()

    items = (await api.client.get("/api/campaigns")).json()["items"]
    assert [c["id"] for c in items] == [campaign.id]
    detail = (await api.client.get(f"/api/campaigns/{campaign.id}")).json()
    assert set(detail) == CAMPAIGN_KEYS | {"leads"}
    assert detail["limits"] == {"max_leads": 50}  # the pipeline's own bookkeeping is never shown
    assert detail["funnel"] == {"discovered": 1, "verifying": 0, "active_no_site": 0, "preview_built": 0,
                                "enriched": 0, "outreach_queued": 1, "pitched": 0, "replied": 0, "closed": 0,
                                "disqualified": 2}
    assert detail["stages"] == {"discovered": 4, "active_no_site": 2, "preview_built": 2, "pitched": 0}
    assert detail["disqualified_by_reason"] == {"HAS_WEBSITE": 1, "SUPPRESSED": 1}
    assert detail["messages"] == {"queued": 1, "approved": 0, "sent_dry_run": 0, "sent": 0, "failed": 0,
                                  "blocked": 0, "call_tasks": 1}
    assert detail["sources"] == {"google": {"status": "disabled", "found": 0, "requests": 0, "cost_usd": 0.0},
                                 "osm": {"status": "ok", "found": 4, "requests": 1, "cost_usd": 0.0}}
    assert detail["cost_usd"] == pytest.approx(0.072)
    leads = detail["leads"]
    assert leads["total"] == 4 and set(leads["items"][0]) == LEAD_KEYS
    assert [lead["commercial_score"] for lead in leads["items"]] == [90, 80, 10, None]
    first = next(lead for lead in leads["items"] if lead["id"] == queued.id)
    assert first["preview_url"] == f"http://localhost:8000/preview/{queued.slug}/"
    disqualified = next(lead for lead in leads["items"] if lead["commercial_score"] == 90)
    assert disqualified["preview_url"] is None

    page = (await api.client.get(f"/api/campaigns/{campaign.id}/leads",
                                 params={"state": "disqualified", "sort": "name", "limit": 1, "offset": 1})).json()
    assert page["total"] == 2 and [lead["name"] for lead in page["items"]] == ["Zeta Drains"]
    found = (await api.client.get(f"/api/campaigns/{campaign.id}/leads", params={"q": "otherTON"})).json()
    assert [lead["name"] for lead in found["items"]] == ["Zeta Drains"]
    assert (await api.client.get(f"/api/campaigns/{campaign.id}/leads", params={"q": "%"})).json()["total"] == 0
    by_update = (await api.client.get(f"/api/campaigns/{campaign.id}",
                                      params={"sort": "updated_at", "state": "DISCOVERED,OUTREACH_QUEUED"})).json()
    assert by_update["leads"]["total"] == 2
    assert (await api.client.get(f"/api/campaigns/{campaign.id}/leads", params={"state": "NOPE"})).status_code == 422
    assert (await api.client.get(f"/api/campaigns/{campaign.id}/leads", params={"sort": "x"})).status_code == 422
    assert (await api.client.get(f"/api/campaigns/{campaign.id}/leads", params={"limit": 501})).status_code == 422
    assert (await api.client.get("/api/campaigns/" + "0" * 32)).status_code == 404
    assert (await api.client.get("/api/campaigns/" + "0" * 32 + "/leads")).status_code == 404


async def test_cancel_and_resume(api: Api) -> None:
    campaign = await add_campaign(api.sf, status=CampaignStatus.RUNNING)
    cancelled = (await api.client.post(f"/api/campaigns/{campaign.id}/cancel")).json()
    assert cancelled["status"] == "CANCELLED" and cancelled["finished_at"] is not None
    assert (await api.client.post(f"/api/campaigns/{campaign.id}/cancel")).json()["status"] == "CANCELLED"
    resumed = (await api.client.post(f"/api/campaigns/{campaign.id}/resume")).json()
    assert resumed["status"] == "RUNNING" and resumed["finished_at"] is None and resumed["error"] is None
    assert api.queue.jobs[-1][1] == f"campaign_run:{campaign.id}"
    again = await api.client.post(f"/api/campaigns/{campaign.id}/resume")  # idempotent
    assert again.json()["status"] == "RUNNING" and len(api.queue.jobs) == 1
    assert (await api.client.post("/api/campaigns/" + "0" * 32 + "/cancel")).status_code == 404
    # Regression: cancel was a silent no-op on a finished campaign whose approved outreach kept going out.
    finished = await add_campaign(api.sf)
    stopped = (await api.client.post(f"/api/campaigns/{finished.id}/cancel")).json()
    assert stopped["status"] == "CANCELLED" and stopped["finished_at"] is not None
    assert (await api.client.post(f"/api/campaigns/{finished.id}/pitch", json={"mode": "dry_run"})).status_code == 409


async def test_export_csv_is_formula_safe_and_json_matches(api: Api) -> None:
    campaign = await add_campaign(api.sf)
    await add_lead(api.sf, campaign, 1, name="=HYPERLINK(\"http://evil.example\",\"x\")", city="@Exampleville",
                   phone="+16145550101", street="-1 Example St", commercial_score=70)
    await add_lead(api.sf, campaign, 2, name="\tTabbed Plumbing", email=None, preview=False, commercial_score=20,
                   provenance={"sources": {"osm": [{"id": "node/2"}], "overture": [{"id": "o2"}]}})
    csv_response = await api.client.get(f"/api/campaigns/{campaign.id}/export")
    assert csv_response.status_code == 200 and csv_response.headers["content-type"].startswith("text/csv")
    assert csv_response.headers["content-disposition"] == f'attachment; filename="campaign-{campaign.id}-leads.csv"'
    rows = list(csv.DictReader(io.StringIO(csv_response.text)))
    assert len(rows) == 2
    assert rows[0]["name"] == "'=HYPERLINK(\"http://evil.example\",\"x\")"
    assert rows[0]["city"] == "'@Exampleville" and rows[0]["phone"] == "'+16145550101"
    assert rows[0]["street"] == "'-1 Example St" and rows[0]["preview_url"].startswith("http://localhost:8000/")
    assert rows[1]["name"] == "'\tTabbed Plumbing" and rows[1]["sources"] == "fixture;osm;overture"
    for row in rows:
        assert not any(value.startswith(("=", "+", "-", "@", "\t", "\r")) for value in row.values())
    json_response = await api.client.get(f"/api/campaigns/{campaign.id}/export", params={"format": "json"})
    assert json_response.headers["content-disposition"].endswith('-leads.json"')
    records = json_response.json()
    assert records[0]["name"].startswith("=HYPERLINK") and records[1]["sources"] == ["fixture", "osm", "overture"]
    assert set(records[0]) >= LEAD_KEYS - {"absence_check"} | {"street", "country", "sources"}
    assert (await api.client.get(f"/api/campaigns/{campaign.id}/export", params={"format": "xml"})).status_code == 422


def test_csv_cells_cover_every_owasp_formula_prefix() -> None:
    """Regression: line feed and the full-width = + - @ (OWASP's list) were exported unquoted."""
    for risky in ("=1+1", "+1", "-1", "@SUM(1)", "\t1", "\r1", "\n=1+1", "＝1+1 Plumbing", "＋HYPERLINK",
                  "－2+3", "＠SUM(1)", "﹦1+1"):
        assert csv_safe(risky) == "'" + risky, ascii(risky)
    for plain in ("Example Plumbing", "1 Main St", "", "été Plumbing", "(614) 555-0101"):
        assert csv_safe(plain) == plain
    assert csv_safe(None) == "" and csv_safe(["osm", "=x"]) == "osm;=x"


async def test_export_and_lists_never_link_a_preview_that_is_not_served(api: Api) -> None:
    """Regression: an opted-out (DISQUALIFIED) lead still advertised its preview URL, which answers 404."""
    campaign = await add_campaign(api.sf)
    served = await add_lead(api.sf, campaign, 1, commercial_score=50)
    gone = await add_lead(api.sf, campaign, 2, state=LeadState.DISQUALIFIED, reason_code=ReasonCode.OPTED_OUT,
                          preview=True, commercial_score=40)
    items = {lead["id"]: lead for lead in (await api.client.get(f"/api/campaigns/{campaign.id}/leads")).json()["items"]}
    assert items[served.id]["preview_url"] and items[gone.id]["preview_url"] is None
    assert (await api.client.get(f"/preview/{gone.slug}")).status_code == 404
    rows = {row["id"]: row for row in csv.DictReader(io.StringIO(
        (await api.client.get(f"/api/campaigns/{campaign.id}/export")).text))}
    assert rows[served.id]["preview_url"] and rows[gone.id]["preview_url"] == ""
    assert (await api.client.get(f"/api/leads/{gone.id}")).json()["lead"]["preview_url"] is None
    suppressed = await add_lead(api.sf, campaign, 3)  # suppressed but not (yet) disqualified
    async with api.sf() as session:
        session.add(Suppression(kind=SuppressionKind.LEAD, value=suppressed.id, reason="fixture"))
        await session.commit()
    assert (await api.client.get(f"/api/leads/{suppressed.id}")).json()["lead"]["preview_url"] is None
    assert (await api.client.get(f"/preview/{suppressed.slug}")).status_code == 404


# ------------------------------------------------------------------------------------------------ live events
class _Connected:
    """The one thing event_stream asks of the request: whether the client went away."""

    async def is_disconnected(self) -> bool:
        return False


async def test_events_stream_snapshots_and_closes(settings: Settings, session_factory: async_sessionmaker[AsyncSession],
                                                  tmp_path: Path) -> None:
    async with serve(settings, session_factory, tmp_path, sse_poll_s=0.02, sse_keepalive_s=0.05) as api:
        done = await add_campaign(api.sf)
        finished = await api.client.get(f"/api/campaigns/{done.id}/events")
        assert finished.headers["content-type"].startswith("text/event-stream")
        assert finished.text.count("event: snapshot") == 1
        event = finished.text.split("\n\n")[0].splitlines()
        assert event[0] == "event: snapshot"
        snapshot = json.loads(event[1].removeprefix("data: "))
        assert set(snapshot) == CAMPAIGN_KEYS and snapshot["status"] == "COMPLETED"

        # The running case drives the stream itself, so the order of events is fixed instead of timed: the first
        # snapshot, then (with the campaign unchanged) a keepalive, and only then does the campaign finish.
        running = await add_campaign(api.sf, status=CampaignStatus.RUNNING)
        stream = event_stream(api.app.state.wse, running.id, cast(Request, _Connected()))
        chunks = [await asyncio.wait_for(anext(stream), 10)]
        assert chunks[0].startswith("event: snapshot")
        while chunks[-1] != ":keepalive\n\n":
            chunks.append(await asyncio.wait_for(anext(stream), 10))
        async with api.sf() as session:
            await session.execute(update(Campaign).where(Campaign.id == running.id)
                                  .values(status=CampaignStatus.COMPLETED))
            await session.commit()
        while True:  # the stream ends by itself once it has sent the finished snapshot
            try:
                chunks.append(await asyncio.wait_for(anext(stream), 10))
            except StopAsyncIteration:
                break
        text = "".join(chunks)
        assert text.count("event: snapshot") == 2 and ":keepalive" in text
        statuses = [json.loads(line.removeprefix("data: "))["status"] for line in text.splitlines()
                    if line.startswith("data: ")]
        assert statuses == ["RUNNING", "COMPLETED"]
        assert (await api.client.get("/api/campaigns/" + "0" * 32 + "/events")).status_code == 404


async def test_event_streams_end_for_a_shutdown_and_after_their_lifetime(
        settings: Settings, session_factory: async_sessionmaker[AsyncSession], tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch) -> None:
    """Regression: a UI watching a RUNNING campaign kept uvicorn's graceful shutdown waiting forever."""
    async with serve(settings, session_factory, tmp_path, sse_poll_s=0.02, sse_max_s=0.3) as api:
        running = await add_campaign(api.sf, status=CampaignStatus.RUNNING)
        started = asyncio.get_running_loop().time()
        bounded = await asyncio.wait_for(api.client.get(f"/api/campaigns/{running.id}/events"), 10)
        assert bounded.text.count("event: snapshot") == 1 and asyncio.get_running_loop().time() - started < 5
    async with serve(settings, session_factory, tmp_path, sse_poll_s=0.02, sse_max_s=600) as api:
        shutdown, waiting = api.app.state.wse.shutdown, asyncio.Event()
        wait = shutdown.wait

        async def between_polls() -> bool:
            waiting.set()  # the stream has sent its first snapshot
            return bool(await wait())

        monkeypatch.setattr(shutdown, "wait", between_polls)
        stream = asyncio.create_task(api.client.get(f"/api/campaigns/{running.id}/events"))
        await asyncio.wait_for(waiting.wait(), 10)
        assert not stream.done()
        shutdown.set()  # what SIGINT/SIGTERM under uvicorn does (see chain_shutdown_signals)
        ended = await asyncio.wait_for(stream, 5)
        assert ended.status_code == 200 and ended.text.count("event: snapshot") == 1


async def test_shutdown_signals_reach_open_streams_only_under_uvicorn() -> None:
    import signal

    import uvicorn

    event = asyncio.Event()
    original = signal.getsignal(signal.SIGINT)
    try:
        assert chain_shutdown_signals(event)() is None  # not uvicorn's handler: nothing is wrapped
        assert signal.getsignal(signal.SIGINT) is original
        server = uvicorn.Server(uvicorn.Config(create_app()))
        signal.signal(signal.SIGINT, server.handle_exit)
        restore = chain_shutdown_signals(event)
        wrapped = signal.getsignal(signal.SIGINT)
        assert callable(wrapped) and wrapped != server.handle_exit
        wrapped(signal.SIGINT, None)  # called directly: no real signal is raised
        await asyncio.sleep(0)
        assert event.is_set() and server.should_exit is True  # uvicorn still starts its shutdown
        restore()
        assert signal.getsignal(signal.SIGINT) == server.handle_exit
    finally:
        signal.signal(signal.SIGINT, original)


# ------------------------------------------------------------------------------------------------ leads
async def test_lead_detail_and_rebuild(api: Api) -> None:
    campaign = await add_campaign(api.sf)
    lead = await add_lead(api.sf, campaign, 1, state=LeadState.PITCHED, reason_code=ReasonCode.SENT_DRY_RUN,
                          socials=["https://www.facebook.com/exampleplumbing1"], history=(LeadState.VERIFYING,))
    message = await add_message(api.sf, lead, status=OutreachStatus.SENT_DRY_RUN, provider="dry_run")
    async with api.sf() as session:
        session.add(VerificationEvidence(lead_id=lead.id, kind="decision", source="verifier", outcome="NO_WEBSITE",
                                         detail={"confidence": 85}, latency_ms=12))
        session.add(PreviewSite(lead_id=lead.id, slug=lead.slug, version=2, template="home_service", files={},
                                qa_passed=False, qa_report={"passed": False, "errors": ["contrast"], "error_count": 1}))
        session.add(ConversionEvent(lead_id=lead.id, campaign_id=campaign.id, kind=ConversionKind.REPLY,
                                    source="reply_webhook", intent="QUESTIONS", payload={"text": "hidden"}))
        await session.commit()
    detail = (await api.client.get(f"/api/leads/{lead.id}")).json()
    assert set(detail) == {"lead", "absence_check", "transitions", "evidence", "previews", "messages", "conversions",
                           "same_business"}
    assert set(detail["lead"]) == LEAD_KEYS | {"street", "country", "lat", "lon", "socials", "operating_status",
                                               "sources", "website_audit"}
    assert detail["lead"]["socials"] == ["https://www.facebook.com/exampleplumbing1"]
    assert detail["lead"]["sources"] == ["fixture"]
    assert detail["lead"]["preview_url"] == f"http://localhost:8000/preview/{lead.slug}/"
    assert [(t["from_state"], t["to_state"]) for t in detail["transitions"]] == [(None, "DISCOVERED"),
                                                                                  ("DISCOVERED", "VERIFYING")]
    assert detail["evidence"][0]["outcome"] == "NO_WEBSITE" and detail["evidence"][0]["latency_ms"] == 12
    assert [p["version"] for p in detail["previews"]] == [2, 1]
    assert detail["previews"][0]["qa_passed"] is False and detail["previews"][0]["url"] is None
    assert detail["previews"][0]["qa_summary"]["errors"] == ["contrast"]
    assert detail["previews"][1]["url"] == detail["lead"]["preview_url"]
    assert detail["previews"][1]["screenshot_desktop_url"] is None
    assert [m["id"] for m in detail["messages"]] == [message.id] and set(detail["messages"][0]) == MESSAGE_KEYS
    assert detail["conversions"] == [{"kind": "REPLY", "intent": "QUESTIONS", "source": "reply_webhook",
                                      "created_at": detail["conversions"][0]["created_at"], "text": "hidden"}]
    assert (await api.client.get("/api/leads/" + "0" * 32)).status_code == 404

    # Regression: every QA-passed version got the newest page's URL; only the served (newest) version has one.
    async with api.sf() as session:
        session.add(PreviewSite(lead_id=lead.id, slug=lead.slug, version=3, template="home_service",
                                files={"index.html": PREVIEW_HTML}, qa_passed=True, qa_report={"passed": True}))
        await session.commit()
    versions = (await api.client.get(f"/api/leads/{lead.id}")).json()["previews"]
    assert [(p["version"], p["qa_passed"], p["url"] is not None) for p in versions] == [
        (3, True, True), (2, False, False), (1, True, False)]

    assert (await api.client.post(f"/api/leads/{lead.id}/rebuild-preview")).json() == {"queued": True}
    assert (await api.client.post(f"/api/leads/{lead.id}/rebuild-preview")).json() == {"queued": False}
    assert api.queue.jobs[-1] == ("preview_rebuild", f"preview_rebuild:{lead.id}", {"lead_id": lead.id})
    fresh = await add_lead(api.sf, campaign, 2, state=LeadState.VERIFYING, preview=False)
    assert (await api.client.post(f"/api/leads/{fresh.id}/rebuild-preview")).status_code == 409


# ------------------------------------------------------------------------------------------------ previews
async def test_preview_pages_and_headers(settings: Settings, session_factory: async_sessionmaker[AsyncSession],
                                         tmp_path: Path) -> None:
    configured = dataclasses.replace(settings, cors_origins=(UI_ORIGIN,))
    async with serve(configured, session_factory, tmp_path) as api:
        campaign = await add_campaign(api.sf)
        lead = await add_lead(api.sf, campaign, 1)
        shots = tmp_path / "shots"
        shots.mkdir()
        (shots / "one.png").write_bytes(b"\x89PNG\r\n\x1a\nfixture")
        async with api.sf() as session:
            await session.execute(update(PreviewSite).where(PreviewSite.lead_id == lead.id)
                                  .values(screenshot_desktop="shots/one.png", screenshot_mobile="../outside.png"))
            await session.commit()
        remote = api.as_client(REMOTE)  # public: no token, any client
        for path in (f"/preview/{lead.slug}", f"/preview/{lead.slug}/", f"/preview/{lead.slug}/index.html"):
            page = await remote.get(path)
            assert page.status_code == 200 and page.text == PREVIEW_HTML, path
            assert page.headers["content-type"].startswith("text/html")
            csp = page.headers["content-security-policy"]
            assert "default-src 'none'" in csp and "style-src 'unsafe-inline'" in csp and "img-src 'self' data:" in csp
            assert f"frame-ancestors 'self' {UI_ORIGIN}" in csp and "script-src" not in csp
            assert page.headers["x-robots-tag"] == "noindex, nofollow"
            assert page.headers["referrer-policy"] == "no-referrer"
        notes = await remote.get(f"/preview/{lead.slug}/notes.txt")
        assert notes.text == "fixture" and notes.headers["content-type"].startswith("text/plain")
        shot = await remote.get(f"/preview/{lead.slug}/screenshot-desktop.png")
        assert shot.status_code == 200 and shot.headers["content-type"] == "image/png"
        assert (await remote.get(f"/preview/{lead.slug}/screenshot-mobile.png")).status_code == 404  # outside data
        detail = (await api.client.get(f"/api/leads/{lead.id}")).json()
        assert detail["previews"][0]["screenshot_desktop_url"].endswith(f"/preview/{lead.slug}/screenshot-desktop.png")
        assert detail["previews"][0]["screenshot_mobile_url"] is None

        missing = await remote.get("/preview/no-such-business")
        assert missing.status_code == 404 and "<!doctype html>" in missing.text and "Traceback" not in missing.text
        assert missing.headers["x-robots-tag"].startswith("noindex")
        assert (await remote.get(f"/preview/{lead.slug}/other.css")).status_code == 404
        failed_only = await add_lead(api.sf, campaign, 2, preview=False)
        async with api.sf() as session:
            session.add(PreviewSite(lead_id=failed_only.id, slug=failed_only.slug, version=1, template="generic",
                                    files={"index.html": "<html>draft</html>"}, qa_passed=False))
            await session.commit()
        assert (await remote.get(f"/preview/{failed_only.slug}")).status_code == 404
        gone = await add_lead(api.sf, campaign, 3, state=LeadState.DISQUALIFIED, reason_code=ReasonCode.OPTED_OUT,
                              preview=True)
        assert (await remote.get(f"/preview/{gone.slug}")).status_code == 404
        suppressed = await add_lead(api.sf, campaign, 4)
        async with api.sf() as session:
            session.add(Suppression(kind=SuppressionKind.PHONE, value="6145550104", reason="fixture"))
            await session.commit()
        assert (await remote.get(f"/preview/{suppressed.slug}")).status_code == 404


# ------------------------------------------------------------------------------------------------ claim
async def test_claim_without_checkout_records_one_event_per_day(api: Api) -> None:
    campaign = await add_campaign(api.sf)
    lead = await add_lead(api.sf, campaign, 1, state=LeadState.PITCHED)
    page = await api.as_client(REMOTE).get(f"/claim/{lead.slug}")
    assert page.status_code == 200 and "Online checkout is not available" in page.text
    for _ in range(2):
        page = await api.as_client(REMOTE).post(f"/claim/{lead.slug}")
        assert page.status_code == 200 and "Claim this website" in page.text
    async with api.sf() as session:
        events = list(await session.scalars(select(ConversionEvent).where(ConversionEvent.lead_id == lead.id)))
    assert [(e.kind, e.source) for e in events] == [(ConversionKind.CHECKOUT_STARTED, "claim_page")]
    assert (await api.client.get("/claim/no-such-business")).status_code == 404
    closed = await add_lead(api.sf, campaign, 2, state=LeadState.CLOSED, reason_code=ReasonCode.PAID)
    assert "already been claimed" in (await api.client.get(f"/claim/{closed.slug}")).text
    assert api.trap.requests == []


@pytest.mark.parametrize(("over", "target"), [
    ({"stripe_payment_link": "https://buy.stripe.com/test_fixture"}, "https://buy.stripe.com/test_fixture?client_reference_id="),
    ({"cal_booking_url": "https://cal.com/fixture/intro"}, "https://cal.com/fixture/intro"),
])
async def test_claim_redirects_to_payment_link_or_booking(settings: Settings,
                                                          session_factory: async_sessionmaker[AsyncSession],
                                                          tmp_path: Path, over: dict[str, Any], target: str) -> None:
    async with serve(dataclasses.replace(settings, **over), session_factory, tmp_path) as api:
        lead = await add_lead(api.sf, await add_campaign(api.sf), 1, state=LeadState.PITCHED)
        page = await api.client.get(f"/claim/{lead.slug}")
        assert page.status_code == 200 and '<form method="post" action="">' in page.text
        response = await api.client.post(f"/claim/{lead.slug}")
        assert response.status_code == 303 and response.headers["location"].startswith(target)
        if "client_reference_id" in target:
            assert response.headers["location"].endswith(lead.slug)
        assert response.headers["referrer-policy"] == "no-referrer"
        async with api.sf() as session:
            assert await session.scalar(select(func.count()).select_from(ConversionEvent)) == 1


async def test_claim_creates_a_stripe_checkout_session(settings: Settings,
                                                       session_factory: async_sessionmaker[AsyncSession],
                                                       tmp_path: Path) -> None:
    def stripe(request: httpx.Request) -> httpx.Response:
        assert request.url.path == "/v1/checkout/sessions"
        return httpx.Response(200, json={"id": "cs_test_fixture", "url": "https://checkout.stripe.com/c/pay/cs_test"})

    trap = Trap(stripe)
    configured = dataclasses.replace(settings, stripe_secret_key="sk_test_fixture",
                                     stripe_payment_link="https://buy.stripe.com/test_fixture")
    async with serve(configured, session_factory, tmp_path, trap=trap) as api:
        lead = await add_lead(api.sf, await add_campaign(api.sf), 1, state=LeadState.PITCHED)
        response = await api.client.post(f"/claim/{lead.slug}")
        assert response.status_code == 303 and response.headers["location"] == "https://checkout.stripe.com/c/pay/cs_test"
        assert len(trap.requests) == 1 and f"client_reference_id={lead.slug}" in trap.requests[0].content.decode()
        async with api.sf() as session:
            events = list(await session.scalars(select(ConversionEvent)))
        assert [(e.kind, e.source, e.external_id) for e in events] == [
            (ConversionKind.CHECKOUT_STARTED, "stripe", "stripe:cs_test_fixture")]


async def test_opening_a_claim_link_changes_nothing(settings: Settings,
                                                    session_factory: async_sessionmaker[AsyncSession],
                                                    tmp_path: Path) -> None:
    """Regression: GET /claim created a Stripe Checkout Session and recorded "checkout started", so email security
    scanners (which open every link) created sessions and inflated the numbers. Now a GET shows the business, the
    offer and its price, and only the button (a POST) starts checkout."""
    trap = Trap()
    configured = dataclasses.replace(settings, stripe_secret_key="sk_test_fixture")
    async with serve(configured, session_factory, tmp_path, trap=trap) as api:
        lead = await add_lead(api.sf, await add_campaign(api.sf), 1, state=LeadState.PITCHED)
        for _ in range(3):
            page = await api.as_client(REMOTE).get(f"/claim/{lead.slug}")
            assert page.status_code == 200 and "Claim your website" in page.text
        assert lead.name in page.text and "Managed site, no setup fee: $99.00 a month." in page.text
        assert '<form method="post" action=""><button type="submit">Continue to secure checkout</button>' in page.text
        assert page.headers["cache-control"] == "no-store" and "noindex" in page.headers["x-robots-tag"]
        assert trap.requests == []
        async with api.sf() as session:
            assert await session.scalar(select(func.count()).select_from(ConversionEvent)) == 0


async def test_checkout_success_page_exists(api: Api) -> None:
    """Regression: Stripe returns a paying customer to /checkout/success, which did not exist (404)."""
    page = await api.as_client(REMOTE).get("/checkout/success?session_id=cs_test_fixture")
    assert page.status_code == 200 and "Your payment went through" in page.text
    assert "cs_test_fixture" not in page.text  # the query is not echoed or trusted
    async with api.sf() as session:
        assert await session.scalar(select(func.count()).select_from(ConversionEvent)) == 0


async def test_claim_falls_back_when_stripe_is_down(settings: Settings,
                                                    session_factory: async_sessionmaker[AsyncSession],
                                                    tmp_path: Path) -> None:
    configured = dataclasses.replace(settings, stripe_secret_key="sk_test_fixture",
                                     cal_booking_url="https://cal.com/fixture/intro")
    async with serve(configured, session_factory, tmp_path) as api:  # the trap refuses: Stripe is unreachable
        lead = await add_lead(api.sf, await add_campaign(api.sf), 1, state=LeadState.PITCHED)
        response = await api.client.post(f"/claim/{lead.slug}")
        assert response.status_code == 303 and response.headers["location"] == "https://cal.com/fixture/intro"


# ------------------------------------------------------------------------------------------------ unsubscribe
async def test_unsubscribe_confirm_post_and_one_click(settings: Settings,
                                                      session_factory: async_sessionmaker[AsyncSession],
                                                      tmp_path: Path) -> None:
    configured = dataclasses.replace(settings, reply_webhook_secret=REPLY_SECRET)
    async with serve(configured, session_factory, tmp_path) as api:
        campaign = await add_campaign(api.sf)
        lead = await add_lead(api.sf, campaign, 1, state=LeadState.PITCHED, reason_code=ReasonCode.SENT_DRY_RUN)
        message = await add_message(api.sf, lead, status=OutreachStatus.SENT_DRY_RUN)
        token = make_unsubscribe_token(message.id, configured)
        remote = api.as_client(REMOTE)
        confirm = await remote.get(f"/u/{token}")
        assert confirm.status_code == 200 and '<form method="post" action="">' in confirm.text
        assert "form-action 'self'" in confirm.headers["content-security-policy"]
        assert await lead_state(api.sf, lead.id) == (LeadState.PITCHED, ReasonCode.SENT_DRY_RUN)  # GET changes nothing
        done = await remote.post(f"/u/{token}")
        assert done.status_code == 200 and "unsubscribed" in done.text
        assert await lead_state(api.sf, lead.id) == (LeadState.DISQUALIFIED, ReasonCode.OPTED_OUT)
        async with api.sf() as session:
            kinds = {s.kind for s in await session.scalars(select(Suppression))}
        assert {SuppressionKind.LEAD, SuppressionKind.EMAIL} <= kinds
        one_click = await remote.post(f"/u/{token}", content=b"List-Unsubscribe=One-Click",
                                      headers={"Content-Type": "application/x-www-form-urlencoded"})
        assert one_click.status_code == 200 and "unsubscribed" in one_click.text  # replay: still fine
        async with api.sf() as session:
            assert await session.scalar(select(func.count()).select_from(ConversionEvent)) == 1

        other = await add_message(api.sf, await add_lead(api.sf, campaign, 2, state=LeadState.PITCHED),
                                  status=OutreachStatus.SENT_DRY_RUN)
        clicked = await remote.post(f"/u/{make_unsubscribe_token(other.id, configured)}",
                                    content=b"List-Unsubscribe=One-Click",
                                    headers={"Content-Type": "application/x-www-form-urlencoded"})
        assert clicked.status_code == 200 and "unsubscribed" in clicked.text
        for bad in ("garbage", "unsigned." + "0" * 32, message.id + ".AAAAAAAAAAAAAAAAAAAAAA"):
            for method in ("GET", "POST"):
                neutral = await remote.request(method, f"/u/{bad}")
                assert neutral.status_code == 200 and "not valid" in neutral.text and "Traceback" not in neutral.text


# ------------------------------------------------------------------------------------------------ webhooks
def _signed(payload: dict[str, Any], secret: str, header: str) -> tuple[bytes, dict[str, str]]:
    raw = json.dumps(payload).encode()
    return raw, {header: sign_generic(raw, secret), "Content-Type": "application/json"}


async def test_reply_webhook_signature_and_replay(settings: Settings,
                                                  session_factory: async_sessionmaker[AsyncSession],
                                                  tmp_path: Path) -> None:
    async with serve(settings, session_factory, tmp_path) as api:
        assert (await api.client.post("/api/webhooks/reply", content=b"{}")).status_code == 503
    configured = dataclasses.replace(settings, reply_webhook_secret=REPLY_SECRET)
    async with serve(configured, session_factory, tmp_path) as api:
        lead = await add_lead(api.sf, await add_campaign(api.sf), 1, state=LeadState.PITCHED)
        await add_message(api.sf, lead, status=OutreachStatus.SENT_DRY_RUN,
                          to_address="owner1@example-plumbing.invalid")
        payload = {"from": "Owner <owner1@example-plumbing.invalid>", "to": ["hello@studio.example.com"],
                   "subject": "Re: preview", "text": "Yes, I'm interested! How much is it?",
                   "message_id": "<reply-1@example-plumbing.invalid>"}
        raw, headers = _signed(payload, REPLY_SECRET, "X-WSE-Signature")
        remote = api.as_client(REMOTE)  # webhooks need no token: the signature is the authentication
        bad = await remote.post("/api/webhooks/reply", content=raw,
                                headers={**headers, "X-WSE-Signature": sign_generic(raw, "wrong-secret")})
        assert bad.status_code == 401
        assert (await remote.post("/api/webhooks/reply", content=raw)).status_code == 401
        first = await remote.post("/api/webhooks/reply", content=raw, headers=headers)
        assert first.status_code == 200 and first.json()["kind"] == "reply"
        assert first.json()["intent"] in ("INTERESTED", "QUESTIONS")
        assert (await lead_state(api.sf, lead.id))[0] == LeadState.REPLIED
        again = await remote.post("/api/webhooks/reply", content=raw, headers=headers)
        assert again.status_code == 200 and again.json()["kind"] == "duplicate"
        not_json, not_json_headers = b"[1, 2]", {"X-WSE-Signature": sign_generic(b"[1, 2]", REPLY_SECRET)}
        assert (await remote.post("/api/webhooks/reply", content=not_json, headers=not_json_headers)).status_code == 400
        huge = b"{" + b" " * (1024 * 1024 + 10) + b"}"
        assert (await remote.post("/api/webhooks/reply", content=huge)).status_code == 413


async def test_stripe_webhook_signature_and_replay(settings: Settings,
                                                   session_factory: async_sessionmaker[AsyncSession],
                                                   tmp_path: Path) -> None:
    async with serve(settings, session_factory, tmp_path) as api:
        assert (await api.client.post("/api/webhooks/stripe", content=b"{}")).status_code == 503
    configured = dataclasses.replace(settings, stripe_webhook_secret=STRIPE_SECRET)
    async with serve(configured, session_factory, tmp_path) as api:
        lead = await add_lead(api.sf, await add_campaign(api.sf), 1, state=LeadState.PITCHED)
        follow_up = await add_message(api.sf, lead, touch=2, status=OutreachStatus.APPROVED)
        call = await add_message(api.sf, lead, channel=Channel.CALL, to_address="+16145550101",
                                 idempotency_key="fixture:paid-call")
        event = {"id": "evt_fixture_1", "type": "checkout.session.completed", "livemode": True,
                 "data": {"object": {"id": "cs_live_1", "payment_status": "paid", "client_reference_id": lead.slug,
                                     "amount_total": 9900, "currency": "usd"}}}
        raw, headers = _signed(event, STRIPE_SECRET, "Stripe-Signature")
        remote = api.as_client(REMOTE)
        bad = await remote.post("/api/webhooks/stripe", content=raw,
                                headers={"Stripe-Signature": sign_generic(raw, "whsec_wrong")})
        assert bad.status_code == 400
        assert (await remote.post("/api/webhooks/stripe", content=raw)).status_code == 400
        paid = await remote.post("/api/webhooks/stripe", content=raw, headers=headers)
        assert paid.json() == {"received": True, "status": "paid"}
        assert await lead_state(api.sf, lead.id) == (LeadState.CLOSED, ReasonCode.PAID)
        async with api.sf() as session:  # a paying customer is pitched no more: open work is cancelled
            for pending in (follow_up, call):
                stored = await session.get(OutreachMessage, pending.id)
                assert stored is not None and stored.status == OutreachStatus.CANCELLED and stored.error == "paid"
        replay = await remote.post("/api/webhooks/stripe", content=raw, headers=headers)
        assert replay.json() == {"received": True, "status": "duplicate"}
        ignored_raw, ignored_headers = _signed({"id": "evt_other", "type": "customer.created"}, STRIPE_SECRET,
                                               "Stripe-Signature")
        ignored = await remote.post("/api/webhooks/stripe", content=ignored_raw, headers=ignored_headers)
        assert ignored.json() == {"received": True, "status": "ignored"}


# ------------------------------------------------------------------------------------------------ pitch
async def test_pitch_dry_run_contacts_no_provider(settings: Settings,
                                                  session_factory: async_sessionmaker[AsyncSession],
                                                  tmp_path: Path) -> None:
    # Every provider is configured; the trap would record any attempt to reach one.
    configured = live_settings(settings, dry_run=True, require_approval=True, smtp_host="smtp.fixture.invalid",
                               twilio_account_sid="AC" + "1" * 32, twilio_auth_token="tw-fixture",
                               twilio_from_number="+16145550100", stripe_secret_key="sk_test_fixture")
    async with serve(configured, session_factory, tmp_path) as api:
        campaign = await add_campaign(api.sf)
        emailable = await add_lead(api.sf, campaign, 1, email="office@exampleplumbing1.invalid")
        callable_lead = await add_lead(api.sf, campaign, 2, email=None)
        await add_lead(api.sf, campaign, 3, email=None, phone=None, reason_code=ReasonCode.NO_CONTACT)
        summary = await api.client.post(f"/api/campaigns/{campaign.id}/pitch",
                                        json={"mode": "dry_run", "approve": True})
        assert summary.status_code == 200, summary.text
        assert summary.json() == {"mode": "dry_run", "queued": 1, "approved": 1, "sent": 0, "sent_dry_run": 1,
                                  "call_tasks": 1, "held": {"NO_CONTACT": 1}}
        assert api.trap.requests == []
        assert (await lead_state(api.sf, emailable.id))[0] == LeadState.PITCHED
        assert (await lead_state(api.sf, callable_lead.id))[0] == LeadState.OUTREACH_QUEUED
        messages = (await api.client.get(f"/api/campaigns/{campaign.id}/messages",
                                         params={"status": "sent_dry_run"})).json()
        assert messages["total"] == 1 and messages["items"][0]["provider"] == "dry_run"
        calls = (await api.client.get(f"/api/campaigns/{campaign.id}/messages", params={"channel": "call"})).json()
        assert calls["total"] == 1 and calls["items"][0]["status"] == "QUEUED"
        assert (await api.client.get(f"/api/campaigns/{campaign.id}/messages",
                                     params={"channel": "fax"})).status_code == 422
        # A second run finds nothing new to queue or send.
        again = (await api.client.post(f"/api/campaigns/{campaign.id}/pitch", json={"mode": "dry_run"})).json()
        assert again == {"mode": "dry_run", "queued": 0, "approved": 0, "sent": 0, "sent_dry_run": 0,
                         "call_tasks": 1, "held": {"NO_CONTACT": 1}}


async def test_pitch_without_approval_leaves_messages_queued(api: Api) -> None:
    campaign = await add_campaign(api.sf)
    await add_lead(api.sf, campaign, 1)
    body = (await api.client.post(f"/api/campaigns/{campaign.id}/pitch", json={"mode": "dry_run"})).json()
    assert body == {"mode": "dry_run", "queued": 1, "approved": 0, "sent": 0, "sent_dry_run": 0, "call_tasks": 0,
                    "held": {"AWAITING_APPROVAL": 1}}


async def test_pitch_live_is_refused_with_blockers(api: Api) -> None:
    campaign = await add_campaign(api.sf)
    await add_lead(api.sf, campaign, 1)
    refused = await api.client.post(f"/api/campaigns/{campaign.id}/pitch", json={"mode": "live", "approve": True})
    assert refused.status_code == 409
    body = refused.json()
    assert body["detail"] == "live outreach is not ready" and any("DRY_RUN" in b for b in body["blockers"])
    assert any("no mailbox for pitches: set SMTP_HOST" in b for b in body["blockers"])
    async with api.sf() as session:
        assert await session.scalar(select(func.count()).select_from(OutreachMessage)) == 0  # nothing was queued
    cancelled = await add_campaign(api.sf, status=CampaignStatus.CANCELLED)
    assert (await api.client.post(f"/api/campaigns/{cancelled.id}/pitch",
                                  json={"mode": "dry_run"})).status_code == 409
    assert (await api.client.post(f"/api/campaigns/{campaign.id}/pitch", json={"mode": "loud"})).status_code == 422
    assert (await api.client.post("/api/campaigns/" + "0" * 32 + "/pitch",
                                  json={"mode": "dry_run"})).status_code == 404


async def test_pitch_respects_lead_ids(api: Api) -> None:
    campaign = await add_campaign(api.sf)
    chosen = await add_lead(api.sf, campaign, 1)
    await add_lead(api.sf, campaign, 2)
    body = (await api.client.post(f"/api/campaigns/{campaign.id}/pitch",
                                  json={"mode": "dry_run", "approve": True, "lead_ids": [chosen.id]})).json()
    assert body["queued"] == 1 and body["sent_dry_run"] == 1
    async with api.sf() as session:
        assert await session.scalar(select(func.count()).select_from(OutreachMessage)) == 1


# ------------------------------------------------------------------------------------------------ messages
IDENTITY: dict[str, Any] = {"operator_business_name": "Fixture Web Studio", "operator_postal_address": OPERATOR_ADDRESS,
            "operator_reply_email": "hello@studio.example.com"}


async def test_approve_resolve_and_call_outcomes(settings: Settings, session_factory: async_sessionmaker[AsyncSession],
                                                 tmp_path: Path) -> None:
    async with serve(dataclasses.replace(settings, **IDENTITY), session_factory, tmp_path) as api:
        await _approve_resolve_and_call_outcomes(api)


async def _approve_resolve_and_call_outcomes(api: Api) -> None:
    campaign = await add_campaign(api.sf)
    emailed = await add_lead(api.sf, campaign, 1, state=LeadState.OUTREACH_QUEUED, reason_code=ReasonCode.QUEUED)
    queued = await add_message(api.sf, emailed)
    called = await add_lead(api.sf, campaign, 2, email=None)
    await api.client.post(f"/api/campaigns/{campaign.id}/pitch", json={"mode": "dry_run"})  # creates the call task
    async with api.sf() as session:
        call = (await session.scalars(select(OutreachMessage).where(OutreachMessage.channel == Channel.CALL))).one()
    approved = await api.client.post("/api/messages/approve", json={"ids": [queued.id, call.id, "0" * 32]})
    assert approved.json() == {"approved": 1}  # call tasks are never approved

    no_answer = await api.client.post(f"/api/messages/{call.id}/call-outcome", json={"outcome": "no_answer"})
    assert no_answer.status_code == 200 and set(no_answer.json()) == MESSAGE_KEYS
    assert no_answer.json()["status"] == "QUEUED" and no_answer.json()["error"].startswith("no answer (1 attempt)")
    second = (await api.client.post(f"/api/messages/{call.id}/call-outcome", json={"outcome": "no_answer"})).json()
    assert second["error"].startswith("no answer (2 attempts)")
    # A dry-run pitch's task is a rehearsal: no conversation is recorded on it (a live pitch makes it workable).
    rehearsal = await api.client.post(f"/api/messages/{call.id}/call-outcome", json={"outcome": "reached"})
    assert rehearsal.status_code == 409 and any("dry-run" in b for b in rehearsal.json()["blockers"])
    assert (await lead_state(api.sf, called.id))[0] == LeadState.OUTREACH_QUEUED
    async with api.sf() as session:  # what a live pitch's re-render does (covered in test_phase6_pipeline)
        await session.execute(update(OutreachMessage).where(OutreachMessage.id == call.id).values(dry_run=False))
        await session.commit()
    interested = await api.client.post(f"/api/messages/{call.id}/call-outcome",
                                       json={"outcome": "interested", "note": "call back Tuesday"})
    assert interested.json()["status"] == "SENT" and interested.json()["provider"] == "manual_call"
    assert await lead_state(api.sf, called.id) == (LeadState.REPLIED, ReasonCode.REPLY_INTERESTED)
    async with api.sf() as session:
        intent = (await session.scalars(select(ConversionEvent).where(ConversionEvent.lead_id == called.id))).one()
    assert (intent.kind, intent.intent, intent.source) == (ConversionKind.INTENT, "INTERESTED", "call")
    assert (await api.client.post(f"/api/messages/{call.id}/call-outcome",
                                  json={"outcome": "reached"})).status_code == 409
    assert (await api.client.post(f"/api/messages/{queued.id}/call-outcome",
                                  json={"outcome": "reached"})).status_code == 409
    assert (await api.client.post(f"/api/messages/{call.id}/call-outcome",
                                  json={"outcome": "maybe"})).status_code == 422
    assert (await api.client.post("/api/messages/" + "0" * 32 + "/call-outcome",
                                  json={"outcome": "reached"})).status_code == 404

    unknown = await add_message(api.sf, emailed, status=OutreachStatus.FAILED, dry_run=False, sent_at=utcnow(),
                                error=f"{DELIVERY_UNKNOWN}: resend delivery unknown (ReadTimeout)",
                                idempotency_key="fixture:unknown")
    delivered = await api.client.post(f"/api/messages/{unknown.id}/resolve", json={"outcome": "delivered"})
    assert delivered.json()["status"] == "SENT" and delivered.json()["sent_at"] is not None
    assert (await lead_state(api.sf, emailed.id))[0] == LeadState.PITCHED
    assert (await api.client.post(f"/api/messages/{unknown.id}/resolve",
                                  json={"outcome": "delivered"})).status_code == 409
    other = await add_lead(api.sf, campaign, 3, state=LeadState.OUTREACH_QUEUED, reason_code=ReasonCode.QUEUED)
    lost = await add_message(api.sf, other, status=OutreachStatus.FAILED, dry_run=False, sent_at=utcnow(),
                             error=f"{DELIVERY_UNKNOWN}: smtp", idempotency_key="fixture:lost")
    requeued = (await api.client.post(f"/api/messages/{lost.id}/resolve", json={"outcome": "not_delivered"})).json()
    assert requeued["status"] == "QUEUED" and requeued["sent_at"] is None
    assert (await lead_state(api.sf, other.id))[0] == LeadState.OUTREACH_QUEUED
    assert (await api.client.post(f"/api/messages/{queued.id}/resolve",
                                  json={"outcome": "delivered"})).status_code == 409
    assert (await api.client.post("/api/messages/" + "0" * 32 + "/resolve",
                                  json={"outcome": "delivered"})).status_code == 404


async def test_do_not_contact_suppresses_the_phone(api: Api) -> None:
    campaign = await add_campaign(api.sf)
    lead = await add_lead(api.sf, campaign, 1, email=None, phone="(614) 555-0107")
    await api.client.post(f"/api/campaigns/{campaign.id}/pitch", json={"mode": "dry_run"})
    async with api.sf() as session:
        call = (await session.scalars(select(OutreachMessage))).one()
    response = await api.client.post(f"/api/messages/{call.id}/call-outcome", json={"outcome": "do_not_contact"})
    assert response.status_code == 200
    assert await lead_state(api.sf, lead.id) == (LeadState.DISQUALIFIED, ReasonCode.OPTED_OUT)
    async with api.sf() as session:
        values = {(s.kind, s.value) for s in await session.scalars(select(Suppression))}
    assert (SuppressionKind.PHONE, "6145550107") in values and (SuppressionKind.LEAD, lead.id) in values


async def test_unexpected_errors_are_json_without_a_trace(settings: Settings,
                                                          session_factory: async_sessionmaker[AsyncSession],
                                                          tmp_path: Path, caplog: pytest.LogCaptureFixture,
                                                          monkeypatch: pytest.MonkeyPatch) -> None:
    """Regression: the 500 handler sat on Starlette's ServerErrorMiddleware, which re-raises, so uvicorn logged
    the full traceback, SQL parameters (business names, contacts, reply text) included. Now nothing escapes the
    app (the default transport re-raises anything that does) and the log carries the type and path only."""
    from sqlalchemy.exc import OperationalError

    from api.routes import messages as message_routes

    caplog.set_level(logging.INFO)
    async with serve(dataclasses.replace(settings, cors_origins=(UI_ORIGIN,)), session_factory, tmp_path) as api:
        original = api.app.state.wse.session_factory

        def broken() -> Any:
            raise RuntimeError("database exploded with secret sk-ant-fixture")

        api.app.state.wse.session_factory = broken
        try:
            response = await api.client.get("/api/campaigns/" + "0" * 32 + "/events", headers={"Origin": UI_ORIGIN})
        finally:
            api.app.state.wse.session_factory = original
        assert response.status_code == 500 and response.json() == {"detail": "internal server error"}
        assert response.headers["access-control-allow-origin"] == UI_ORIGIN  # still a readable error for the UI

        async def locked(*args: Any, **kwargs: Any) -> Any:
            raise OperationalError("UPDATE business_leads SET name=?", ("Example Plumbing 1", "(614) 555-0101"),
                                   Exception("database is locked"))

        monkeypatch.setattr(message_routes, "record_call_outcome", locked)
        failed = await api.client.post("/api/messages/" + "0" * 32 + "/call-outcome", json={"outcome": "reached"})
        assert failed.status_code == 500 and failed.json() == {"detail": "internal server error"}
    logged = "\n".join(f"{r.getMessage()} {r.exc_text or ''}" for r in caplog.records)
    assert "unhandled error on POST /api/messages/" in logged and "(OperationalError)" in logged
    for leaked in ("Example Plumbing", "555-0101", "sk-ant-fixture", "Traceback", "database is locked"):
        assert leaked not in logged
    assert not any(r.exc_info for r in caplog.records if r.name.startswith(("api", "uvicorn")))


async def test_the_app_engine_never_puts_sql_parameters_in_errors(settings: Settings, tmp_path: Path) -> None:
    app = create_app(settings, queue=RecordingQueue(), background=False, static_dir=tmp_path, data_dir=tmp_path)
    async with app.router.lifespan_context(app):
        bind = app.state.wse.session_factory.kw["bind"]
        assert bind.sync_engine.hide_parameters is True


async def test_old_previews_stop_being_served_unless_the_business_is_a_customer(
        settings: Settings, session_factory: async_sessionmaker[AsyncSession], tmp_path: Path) -> None:
    """Regression: a preview was served for ever; it now expires with its public copy (PREVIEW_TTL_DAYS)."""
    async with serve(settings, session_factory, tmp_path) as api:
        lead = await add_lead(api.sf, await add_campaign(api.sf), 1)
        remote = api.as_client(REMOTE)
        assert (await remote.get(f"/preview/{lead.slug}/")).status_code == 200
        async with api.sf() as session:
            await session.execute(update(PreviewSite).where(PreviewSite.lead_id == lead.id).values(
                created_at=utcnow() - timedelta(days=PREVIEW_TTL_DAYS + 1)))
            await session.commit()
        assert (await remote.get(f"/preview/{lead.slug}/")).status_code == 404
        async with api.sf() as session:
            await session.execute(update(BusinessLead).where(BusinessLead.id == lead.id)
                                  .values(state=LeadState.CLOSED))
            await session.commit()
        assert (await remote.get(f"/preview/{lead.slug}/")).status_code == 200  # a customer keeps theirs


async def test_remove_this_preview_takes_it_down_and_stops_contact(
        settings: Settings, session_factory: async_sessionmaker[AsyncSession], tmp_path: Path) -> None:
    """Regression: a business had no way to have its preview taken down."""
    async with serve(settings, session_factory, tmp_path) as api:
        lead = await add_lead(api.sf, await add_campaign(api.sf), 1)
        remote = api.as_client(REMOTE)
        confirm = await remote.get(f"/remove/{lead.slug}")
        assert confirm.status_code == 200 and "<form method=\"post\"" in confirm.text
        assert (await remote.get(f"/preview/{lead.slug}/")).status_code == 200  # a GET removes nothing
        assert (await remote.post(f"/remove/{lead.slug}")).status_code == 200
        assert (await remote.get(f"/preview/{lead.slug}/")).status_code == 404
        assert (await remote.post(f"/remove/{lead.slug}")).status_code == 200  # idempotent
        async with api.sf() as session:
            fresh = await session.get(BusinessLead, lead.id)
            assert fresh is not None and fresh.state == LeadState.DISQUALIFIED
            assert fresh.reason_code == ReasonCode.OPTED_OUT
            kinds = list(await session.scalars(select(Suppression.kind).where(Suppression.value == lead.id)))
            assert kinds == [SuppressionKind.LEAD]
            events = list(await session.scalars(select(ConversionEvent.source).where(
                ConversionEvent.lead_id == lead.id)))
            assert events == ["preview_removal"]
        assert (await remote.get("/remove/no-such-business")).status_code == 404

        customer = await add_lead(api.sf, await add_campaign(api.sf), 2, state=LeadState.CLOSED)
        assert "belongs to a customer" in (await remote.post(f"/remove/{customer.slug}")).text
        assert (await remote.get(f"/preview/{customer.slug}/")).status_code == 200


async def test_a_preview_built_before_the_unofficial_label_is_not_served(
        settings: Settings, session_factory: async_sessionmaker[AsyncSession], tmp_path: Path) -> None:
    """Regression: previews built before the unofficial label kept being served with the old wording after an update."""
    async with serve(settings, session_factory, tmp_path) as api:
        lead = await add_lead(api.sf, await add_campaign(api.sf), 1)
        remote = api.as_client(REMOTE)
        assert (await remote.get(f"/preview/{lead.slug}/")).status_code == 200
        old = PREVIEW_HTML.replace("Unofficial preview: ", "")
        async with api.sf() as session:
            await session.execute(update(PreviewSite).where(PreviewSite.lead_id == lead.id)
                                  .values(files={"index.html": old, "notes.txt": "fixture"}))
            await session.commit()
        for path in ("/", "/index.html", "/notes.txt"):
            assert (await remote.get(f"/preview/{lead.slug}{path}")).status_code == 404


async def test_lead_detail_says_whether_a_web_search_confirmed_no_website(api: Api) -> None:
    """Regression: a lead qualified on the free checks alone looked as verified as one a web search confirmed."""
    campaign = await add_campaign(api.sf)
    lead = await add_lead(api.sf, campaign, 1, state=LeadState.PREVIEW_BUILT)
    async with api.sf() as session:
        await session.execute(update(BusinessLead).where(BusinessLead.id == lead.id)
                              .values(website_status=WebsiteStatus.NO_SITE))
        session.add(VerificationEvidence(lead_id=lead.id, kind="common_crawl", source="index", outcome="no_match"))
        await session.commit()
    detail = (await api.client.get(f"/api/leads/{lead.id}")).json()
    assert detail["absence_check"] == "free_checks_only"
    async with api.sf() as session:
        session.add(VerificationEvidence(lead_id=lead.id, kind="search_query", source="serper", outcome="ok"))
        await session.commit()
    assert (await api.client.get(f"/api/leads/{lead.id}")).json()["absence_check"] == "web_search"
    async with api.sf() as session:
        await session.execute(update(BusinessLead).where(BusinessLead.id == lead.id)
                              .values(website_status=WebsiteStatus.POOR_SITE))
        await session.commit()
    assert (await api.client.get(f"/api/leads/{lead.id}")).json()["absence_check"] == "not_applicable"


BROWSER = {"user-agent": "Mozilla/5.0 (iPhone; CPU iPhone OS 17_0 like Mac OS X) AppleWebKit/605.1.15 Mobile/15E148"}


async def test_preview_views_count_people_after_a_live_send_and_flag_a_call(
        settings: Settings, session_factory: async_sessionmaker[AsyncSession], tmp_path: Path) -> None:
    """A person opening a pitched business's preview is counted once per hour; bots, link scanners, the dashboard's
    frame and views before any live send are not. Views in two different hours put "call now" on the attention list.
    """
    async with serve(settings, session_factory, tmp_path) as api:
        lead = await add_lead(api.sf, await add_campaign(api.sf), 1, state=LeadState.PITCHED, phone="+16145550101")
        remote = api.as_client(REMOTE)

        async def views() -> int:
            async with api.sf() as session:
                return int(await session.scalar(select(func.count()).select_from(ConversionEvent).where(
                    ConversionEvent.lead_id == lead.id, ConversionEvent.kind == ConversionKind.PREVIEW_VIEW)) or 0)

        assert (await remote.get(f"/preview/{lead.slug}/", headers=BROWSER)).status_code == 200
        assert await views() == 0  # nothing was sent for real yet: the owner checking it is not interest
        sent = utcnow() - timedelta(hours=3)
        async with api.sf() as session:
            session.add(OutreachMessage(lead_id=lead.id, campaign_id=lead.campaign_id, channel=Channel.EMAIL, touch=1,
                                        status=OutreachStatus.SENT, dry_run=False, to_address="owner@example.invalid",
                                        subject="s", body="b", idempotency_key=f"view-test-{lead.id}", sent_at=sent))
            await session.commit()
        for headers in ({"user-agent": "Mozilla/5.0 (compatible; Googlebot/2.1)"},
                        {"user-agent": "Proofpoint URL Defense"}, {**BROWSER, "sec-fetch-dest": "iframe"}, {}):
            assert (await remote.get(f"/preview/{lead.slug}/", headers=headers)).status_code == 200
        assert await views() == 0
        assert (await remote.get(f"/preview/{lead.slug}/", headers=BROWSER)).status_code == 200
        assert (await remote.get(f"/preview/{lead.slug}", headers=BROWSER)).status_code == 200
        assert await views() == 1  # once per hour
        async with api.sf() as session:
            assert all(i["kind"] != "preview_viewed" for i in (await attention(session, api.settings))["items"])
            fresh = await session.get(BusinessLead, lead.id)
            assert fresh is not None
            assert await record_view(session, fresh, BROWSER, now=utcnow() + timedelta(hours=1))
            await session.commit()
            items = [i for i in (await attention(session, api.settings))["items"]
                     if i["kind"] == "preview_viewed"]
        assert len(items) == 1 and items[0]["lead_id"] == lead.id and items[0]["priority"] == "high"
        assert "call now" in items[0]["title"]
