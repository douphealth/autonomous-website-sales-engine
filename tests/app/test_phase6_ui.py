"""Phase 6 web control plane (api/static): files, CSP safety, API contract and JS helpers.

Offline only. The node-based tests copy the pure modules into a temporary ES-module package and
run them with ``node --test`` (skipped when node is not installed). The app tests use
``api.main.create_app`` through httpx's ASGI transport and are skipped until that module exists.
"""
from __future__ import annotations

import importlib
import json
import re
import shutil
import subprocess
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any
from urllib.parse import quote

import httpx
import pytest
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from tests.app.factories import make_campaign, make_lead
from wse.app.models import Channel, OutreachMessage, OutreachStatus, PreviewSite, utcnow
from wse.app.settings import Settings, get_settings, reset_settings_cache
from wse.app.states import LeadState

REPO = Path(__file__).resolve().parents[2]
STATIC = REPO / "api" / "static"
BUILD_SCRIPT = REPO / "scripts" / "build-pages.mjs"
NODE = shutil.which("node")

UI_FILES = {
    "index.html", "app.css", "app.js", "favicon.svg",
    "js/api.js", "js/autopilot.js", "js/campaign.js", "js/campaigns.js", "js/charts.js", "js/connect.js",
    "js/dom.js", "js/helpers.js", "js/inbox.js", "js/lead.js", "js/leads.js", "js/outreach.js", "js/overview.js",
    "js/revenue.js", "js/scale.js", "js/search.js", "js/selftest.js", "js/services.js", "js/setup.js", "js/store.js",
    "js/system.js", "js/texts.js", "js/today.js", "js/vlist.js", "js/welcome.js", "js/widgets.js",
}
JS_FILES = sorted(p for p in UI_FILES if p.endswith(".js"))
CONTENT_TYPES = {".js": "javascript", ".css": "text/css", ".svg": "image/svg+xml"}

#: Contract D (phase 6): every (method, path) the campaign UI calls. Path parameters are written {id}.
CONTRACT_PHASE6 = {
    ("GET", "/api/health"), ("GET", "/api/config"),
    ("GET", "/api/campaigns"), ("POST", "/api/campaigns"),
    ("GET", "/api/campaigns/{id}"), ("GET", "/api/campaigns/{id}/leads"),
    ("GET", "/api/campaigns/{id}/events"), ("POST", "/api/campaigns/{id}/cancel"),
    ("POST", "/api/campaigns/{id}/resume"), ("POST", "/api/campaigns/{id}/pitch"),
    ("GET", "/api/campaigns/{id}/messages"), ("GET", "/api/campaigns/{id}/export"),
    ("POST", "/api/messages/approve"), ("POST", "/api/messages/{id}/resolve"),
    ("POST", "/api/messages/{id}/call-outcome"), ("GET", "/api/leads/{id}"),
    ("POST", "/api/leads/{id}/rebuild-preview"),
}
#: The phase 7 shared contract: dashboard settings, setup, autopilot, after-sale, system and insights.
CONTRACT_PHASE7 = {
    ("GET", "/api/settings"), ("PATCH", "/api/settings"), ("GET", "/api/setup"),
    ("GET", "/api/autopilot"), ("PATCH", "/api/autopilot"), ("POST", "/api/autopilot/run-now"),
    ("POST", "/api/leads/{id}/delivered"),
    ("GET", "/api/system"), ("POST", "/api/system/test-alert"), ("POST", "/api/system/backup"),
    ("GET", "/api/overview"), ("GET", "/api/activity"), ("GET", "/api/attention"), ("GET", "/api/leads"),
    ("GET", "/api/messages"), ("GET", "/api/revenue"),
    # What came of a reply (closes its inbox item) and an unsubscribe received by hand (phase 7 review fixes).
    ("POST", "/api/leads/{id}/reply-outcome"), ("POST", "/api/leads/{id}/opt-out"), ("POST", "/api/leads/{id}/time"),
}
#: Phase 8: pairing codes and per-device keys (the connect screen and the System page Devices card).
CONTRACT_PHASE8 = {
    ("POST", "/api/pair"), ("GET", "/api/devices"), ("POST", "/api/devices/pairing-code"),
    ("DELETE", "/api/devices/{id}"),
}
#: The self-test (wse/app/selftest.py, api/routes/selftest.py).
CONTRACT_SELF_TEST = {
    ("GET", "/api/self-test"), ("POST", "/api/self-test"), ("DELETE", "/api/self-test"),
    ("POST", "/api/self-test/send-pitch"), ("POST", "/api/self-test/reply"), ("POST", "/api/self-test/pay"),
    ("POST", "/api/self-test/send-welcome"), ("POST", "/api/self-test/deliver"),
}
#: Orders (wse/app/outreach/fulfilment.py, api/routes/orders.py): steps with evidence, final site, live check.
CONTRACT_ORDERS = {
    ("GET", "/api/leads/{id}/order"), ("POST", "/api/leads/{id}/order/steps"),
    ("POST", "/api/leads/{id}/order/final-site"), ("POST", "/api/leads/{id}/order/verify-delivery"),
    ("GET", "/api/leads/{id}/order/package"),
}
#: The owner's two lists (wse/app/worklist.py): called only when GET /api/config names the feature.
CONTRACT_WORKLIST = {
    ("GET", "/api/leads/today"), ("GET", "/api/leads/to-check"), ("POST", "/api/leads/{id}/site-check"),
    ("POST", "/api/leads/{id}/mark"),
}
CONTRACT = (CONTRACT_PHASE6 | CONTRACT_PHASE7 | CONTRACT_PHASE8 | CONTRACT_SELF_TEST | CONTRACT_ORDERS
            | CONTRACT_WORKLIST)

SVG_NAMESPACE = "http://www.w3.org/2000/svg"
LOOPBACK_HOST = re.compile(r"^(?:localhost|127(?:\.\d{1,3}){3}|\[::1\])(?::\d+)?$", re.I)
URL = re.compile(r"(?:\bhttps?:)?//[^\s\"'`<>)\\]+", re.I)
SINKS = ("innerHTML", "outerHTML", "insertAdjacentHTML", "document.write", "eval(", "new Function")


def read(rel: str) -> str:
    return (STATIC / rel).read_text(encoding="utf-8").replace("\r\n", "\n")


def without_comments(rel: str, text: str) -> str:
    """Drop comments: HTML <!-- -->, CSS /* */, and JS comment-only lines and /* */ blocks."""
    if rel.endswith(".html"):
        return re.sub(r"<!--.*?-->", "", text, flags=re.S)
    text = re.sub(r"/\*.*?\*/", "", text, flags=re.S)
    if rel.endswith(".js"):
        text = "\n".join(line for line in text.split("\n") if not re.match(r"^\s*(//|\*)", line))
    return text


# The only off-site addresses the page may name, exactly: the server guide and the Windows download on the
# connect screen, each as the href of an <a> opening in a new tab. Mirrors DOC_LINKS in scripts/build-pages.mjs.
DOC_LINKS = (
    "https://github.com/douphealth/autonomous-website-sales-engine/blob/main/docs/DEPLOY_VPS.md",
    "https://github.com/douphealth/autonomous-website-sales-engine/archive/refs/heads/main.zip",
)
DOC_ANCHOR = re.compile(r'<a href="([^"]+)" target="_blank" rel="noopener noreferrer">')


def without_doc_links(html: str) -> str:
    """index.html with each allowed documentation link's <a href> taken out (nothing else is exempt)."""
    return DOC_ANCHOR.sub(lambda m: "<a>" if m.group(1) in DOC_LINKS else m.group(0), html)


def external_urls(text: str) -> list[str]:
    found = []
    for url in URL.findall(text):
        if not re.match(r"^(?:https?:)?//[a-z0-9\[]", url, re.I) or url == SVG_NAMESPACE:
            continue
        host = re.split(r"[/?#]", re.sub(r"^(?:https?:)?//", "", url, flags=re.I))[0].rstrip(".,;:!")
        if not LOOPBACK_HOST.match(host):
            found.append(url)
    return found


def ui_routes() -> dict[str, tuple[str, str]]:
    """ROUTES from js/api.js: name -> (method, path)."""
    text = read("js/api.js")
    block = re.search(r"export const ROUTES = Object\.freeze\(\{(.*?)\}\);", text, re.S)
    assert block, "js/api.js must define ROUTES"
    pairs = re.findall(r"(\w+): '(GET|POST|PATCH|DELETE) (/api/[^']*)'", block.group(1))
    assert pairs, "ROUTES is empty"
    return {name: (method, path) for name, method, path in pairs}


# ---------------------------------------------------------------------------------------------
# Files and static safety scans
# ---------------------------------------------------------------------------------------------


def test_ui_files_exist_and_match_the_pages_allowlist() -> None:
    present = {p.relative_to(STATIC).as_posix() for p in STATIC.rglob("*") if p.is_file()}
    assert present == UI_FILES
    build = BUILD_SCRIPT.read_text(encoding="utf-8")
    allowlist = re.search(r"const PUBLISH = \{(.*?)\};", build, re.S)
    assert allowlist, "build-pages.mjs must define PUBLISH"
    published = dict(re.findall(r"'([^']+)': '([^']+)'", allowlist.group(1)))
    assert set(published) == UI_FILES
    # Pages publishes assets at the same /static/ paths FastAPI serves them on.
    assert published["index.html"] == "index.html"
    assert all(published[f] == f"static/{f}" for f in UI_FILES - {"index.html"})


def test_index_html_is_safe_under_a_strict_csp() -> None:
    html = read("index.html")
    assert '<meta name="robots" content="noindex, nofollow">' in html
    assert '<meta name="referrer" content="no-referrer">' in html
    assert '<script type="module" src="/static/app.js"></script>' in html
    assert '<link rel="stylesheet" href="/static/app.css">' in html
    assert not re.search(r"<script\b(?![^>]*\bsrc=)[^>]*>", html), "inline script"
    assert not re.search(r"<style\b|\sstyle\s*=", html, re.I), "inline style"
    assert not re.search(r"\son[a-z]+\s*=", html, re.I), "inline event handler"
    for value in re.findall(r"\b(?:src|href)=\"([^\"]*)\"", without_doc_links(html)):
        assert value == "" or value.startswith(("/static/", "#")), value
    # The two documentation links: each exactly once, only on an <a> that opens in a new tab.
    for link in DOC_LINKS:
        assert html.count(link) == 1, link
        assert f'<a href="{link}" target="_blank" rel="noopener noreferrer">' in html, link
    # Landmarks and live regions the UI relies on for accessibility.
    for marker in ('<main id="main"', "<header", "<nav", 'aria-live="polite"', 'role="tablist"',
                   'class="skip-link" href="#main"', '<html lang="en">'):
        assert marker in html, marker
    # Every form control has a label: a wrapping <label>, a <label for>, or an aria-label.
    controls = re.findall(r"<(?:input|select|textarea)\b[^>]*>", html)
    assert len(controls) > 15
    for control in controls:
        if re.search(r"<label\b[^>]*>\s*" + re.escape(control), html) or "aria-label=" in control:
            continue
        cid = re.search(r'\bid="([^"]+)"', control)
        assert cid and f'for="{cid.group(1)}"' in html, control


@pytest.mark.parametrize("rel", JS_FILES)
def test_scripts_have_no_html_or_code_sinks(rel: str) -> None:
    text = read(rel)
    for sink in SINKS:
        assert sink not in text, f"{rel} uses {sink}"
    code = without_comments(rel, text)
    assert not re.search(r"\beval\s*\(|\bnew\s+Function\b|set(?:Timeout|Interval)\s*\(\s*['\"`]", code)
    assert not re.search(r"setAttribute\(\s*['\"](?:style|on\w+|srcdoc)['\"]", code), rel
    assert ".cssText" not in code and "javascript:" not in code.lower(), rel
    if rel != "js/api.js":
        assert not re.search(r"\bfetch\s*\(", code), f"{rel} must call the API through js/api.js"
        assert "/api/" not in code, f"{rel} must take API paths from ROUTES"


@pytest.mark.parametrize("rel", sorted(UI_FILES))
def test_no_external_urls_outside_comments(rel: str) -> None:
    text = without_comments(rel, read(rel))
    if rel == "index.html":
        text = without_doc_links(text)
    assert external_urls(text) == [], rel
    if rel.endswith(".css"):
        assert "@import" not in text and not re.search(r"url\(\s*['\"]?(?!data:)", text), rel


def test_api_paths_come_only_from_routes_and_match_the_contract() -> None:
    routes = ui_routes()
    assert set(routes.values()) == CONTRACT
    code = without_comments("js/api.js", read("js/api.js"))
    block = re.search(r"export const ROUTES = Object\.freeze\(\{(.*?)\}\);", code, re.S)
    assert block
    outside = code.replace(block.group(0), "")
    assert "/api/" not in outside, "every API path must be listed in ROUTES"
    # Each route the client methods use is defined.
    used = set(re.findall(r"request\('(\w+)'", code))
    assert used and used <= set(routes), used - set(routes)
    assert used == set(routes), f"ROUTES not used by the client: {set(routes) - used}"


def test_preview_iframe_is_sandboxed_without_scripts() -> None:
    lead = without_comments("js/lead.js", read("js/lead.js"))
    frame = re.search(r"h\('iframe', \{(.*?)\}\)", lead, re.S)
    assert frame, "lead.js must build the preview iframe"
    props = frame.group(1)
    sandbox = re.search(r"sandbox: '([^']*)'", props)
    assert sandbox, "the preview iframe must be sandboxed"
    assert sandbox.group(1).split() == ["allow-same-origin"]  # never allow-scripts, -forms, -popups, -top-nav
    assert "allow-scripts" not in lead
    assert "referrerpolicy: 'no-referrer'" in props
    assert "noopener noreferrer" in read("js/dom.js")


def test_preview_iframe_frames_the_api_copy_not_the_public_url() -> None:
    """Regression: the drawer framed ``preview.url`` (PUBLIC_BASE_URL or a published Worker URL). That is another
    origin than the UI whenever the operator opens 127.0.0.1 while PUBLIC_BASE_URL says localhost, and a Worker
    sends frame-ancestors 'none', so the frame stayed blank. The frame now loads ``<api base>/preview/<slug>/``."""
    lead = without_comments("js/lead.js", read("js/lead.js"))
    frame = re.search(r"h\('iframe', \{(.*?)\}\)", lead, re.S)
    assert frame
    assert re.search(r"\bsrc: frameUrl,", frame.group(1)), "the iframe must load previewFrameUrl(...)"
    assert "previewFrameUrl(this.app.api.base, lead.slug, pageHref)" in lead
    assert not re.search(r"src: (?:url|preview\.url)\b", lead)
    # The public address stays available as the new-tab link.
    assert "extLink(url, 'Open preview in a new tab'" in lead


def test_pitch_approve_option_says_it_approves_every_queued_message() -> None:
    """Regression: "Approve the messages this run queues" approved every QUEUED email/SMS message in scope
    (pitch_campaign step 3), including ones queued earlier and follow-ups."""
    html = read("index.html")
    outreach = without_comments("js/outreach.js", read("js/outreach.js"))
    assert "this run queues" not in html and "this run queues" not in outreach
    label = re.search(r'<input type="checkbox" id="pitch-approve"[^>]*> <span id="pitch-approve-label">([^<]+)</span>',
                      html)
    assert label, "the approve option needs a label the UI can update with the queued count"
    assert label.group(1).startswith("Approve every queued email and SMS message")
    assert "byId('pitch-approve-label').textContent = pitchApproveLabel(" in outreach


def test_call_card_shows_attempts_and_next_try_not_touch() -> None:
    """Regression: the call card said "Attempt 1" forever (``touch`` is always 1 for call tasks), hid the next-try
    time, and claimed call tasks appear only during a pitch run (the pipeline creates them at enrichment)."""
    outreach = without_comments("js/outreach.js", read("js/outreach.js"))
    card = re.search(r"\n  card\(task\) \{(.*?)\n  \}\n", outreach, re.S)
    assert card, "CallList.card must exist"
    body = card.group(1)
    assert "task.touch" not in body
    assert "callTaskStatus(task)" in body and "status.attempt" in body and "status.retryAt" in body
    assert "Call again after" in body
    assert "during a pitch run" not in outreach
    assert "as soon as a lead with a preview and a phone number, but no usable email, is enriched" in outreach


def test_rehearsal_call_tasks_offer_no_dial_link_or_outcomes() -> None:
    """Regression: a call task from a dry-run pitch (its script may carry operator placeholders) showed a tel: link and
    outcome buttons, although the API refuses its outcomes with 409. A refused outcome now also names its blockers."""
    outreach = without_comments("js/outreach.js", read("js/outreach.js"))
    card = re.search(r"\n  card\(task\) \{(.*?)\n  \}\n", outreach, re.S)
    assert card, "CallList.card must exist"
    body = card.group(1)
    assert "const rehearsal = open && Boolean(task.dry_run);" in body
    assert "const href = rehearsal ? null : telHref(task.to_address);" in body
    assert "open && !rehearsal ? h('div', { class: 'call__outcomes'" in body
    assert "Dry run: do not call." in body
    record = re.search(r"\n  async record\(task, outcome, note, button\) \{(.*?)\n  \}\n", outreach, re.S)
    assert record and "err.body.blockers" in record.group(1)


def test_finished_campaigns_can_still_be_cancelled() -> None:
    """Cancel on a COMPLETED or FAILED campaign stops its approved messages and call list, so the control must show."""
    campaign = without_comments("js/campaign.js", read("js/campaign.js"))
    assert "byId('cv-cancel').hidden = !['CREATED', 'RUNNING', 'COMPLETED', 'FAILED'].includes(c.status);" in campaign


def test_package_json_describes_the_control_plane_build() -> None:
    """The Pages build publishes api/static (docs/CLOUDFLARE_PAGES.md section 1), not the old site-shell."""
    pkg = json.loads((REPO / "package.json").read_text(encoding="utf-8"))
    description = pkg["description"]
    assert "api/static" in description and "control-plane UI" in description
    assert "site-shell" not in description
    assert "api/static" in BUILD_SCRIPT.read_text(encoding="utf-8")


# ---------------------------------------------------------------------------------------------
# The app serves the UI (needs api.main.create_app from the backend phase)
# ---------------------------------------------------------------------------------------------


def create_app_or_skip() -> Callable[..., Any]:
    try:
        module = importlib.import_module("api.main")
    except ModuleNotFoundError as exc:
        if exc.name in {"api", "api.main"}:
            pytest.skip("api.main is not available yet (the backend phase provides create_app)")
        raise
    if not callable(getattr(module, "create_app", None)):
        pytest.skip("api.main has no create_app yet")
    factory: Callable[..., Any] = module.create_app
    return factory


class IdleQueue:
    """A job queue that runs nothing (the UI tests never start a pipeline)."""

    async def enqueue(self, name: str, /, *, job_id: str | None = None, defer_s: float = 0.0, **kwargs: Any) -> bool:
        return False

    async def start(self) -> None:
        return None

    async def stop(self) -> None:
        return None

    async def join(self, timeout: float | None = None) -> None:  # noqa: ASYNC109 - JobQueue signature
        return None


def no_network(request: httpx.Request) -> httpx.Response:
    raise httpx.ConnectError("the UI tests contact no provider", request=request)


@asynccontextmanager
async def running_app(settings: Settings, session_factory: async_sessionmaker[AsyncSession], data_dir: Path, *,
                      client: tuple[str, int] = ("127.0.0.1", 50123),
                      base_url: str = "http://127.0.0.1:8000") -> AsyncIterator[httpx.AsyncClient]:
    """The real app with its lifespan, an in-memory test database, no queue and no outbound network."""
    factory = create_app_or_skip()
    outbound = httpx.AsyncClient(transport=httpx.MockTransport(no_network))
    try:
        app = factory(settings, session_factory=session_factory, queue=IdleQueue(), http=outbound, background=False,
                      data_dir=data_dir)
        async with app.router.lifespan_context(app):
            transport = httpx.ASGITransport(app=app, client=client)
            async with httpx.AsyncClient(transport=transport, base_url=base_url) as http:
                yield http
    finally:
        await outbound.aclose()


async def test_app_serves_the_ui_at_root_and_static(settings: Settings,
                                                    session_factory: async_sessionmaker[AsyncSession],
                                                    tmp_path: Path) -> None:
    async with running_app(settings, session_factory, tmp_path) as client:
        root = await client.get("/")
        assert root.status_code == 200
        assert root.headers["content-type"].startswith("text/html")
        assert '<script type="module" src="/static/app.js"></script>' in root.text
        assert "<title>Sales Engine" in root.text
        for rel in sorted(UI_FILES - {"index.html"}):
            res = await client.get(f"/static/{rel}")
            assert res.status_code == 200, rel
            expected = CONTENT_TYPES[Path(rel).suffix]
            # A module script served with the wrong type (e.g. text/plain from a Windows registry
            # mapping) is refused by browsers, so the type is part of the contract.
            assert expected in res.headers["content-type"], (rel, res.headers["content-type"])
            assert res.content == (STATIC / rel).read_bytes(), rel
            # Unfingerprinted modules must be revalidated, or an upgrade keeps running stale JS.
            assert res.headers.get("cache-control") == "no-cache", rel


async def test_ui_stays_public_when_the_api_requires_a_token(monkeypatch: pytest.MonkeyPatch,
                                                            session_factory: async_sessionmaker[AsyncSession],
                                                            tmp_path: Path) -> None:
    monkeypatch.setenv("API_TOKEN", "phase6-ui-test-token")
    reset_settings_cache()
    settings = get_settings()
    async with running_app(settings, session_factory, tmp_path, client=("203.0.113.9", 4242),
                           base_url="http://api.example.test") as client:
        assert (await client.get("/")).status_code == 200
        assert (await client.get("/static/app.js")).status_code == 200
        health = await client.get("/api/health")  # the UI's same-origin probe needs no token
        assert health.status_code == 200
        assert {"ok", "db", "queue", "dry_run", "version"} <= set(health.json())
        denied = await client.get("/api/config")  # the UI shows its token prompt on this
        assert denied.status_code == 401
        assert isinstance(denied.json().get("detail"), str)
        allowed = await client.get("/api/config", headers={"Authorization": "Bearer phase6-ui-test-token"})
        assert allowed.status_code == 200
        config = allowed.json()
        assert {"dry_run", "require_approval", "professions", "providers", "live_ready", "live_blockers"} <= set(config)
        assert config["professions"] and {"key", "label", "family"} <= set(config["professions"][0])


async def test_ui_origin_on_pages_gets_cors_and_private_network_access(
        monkeypatch: pytest.MonkeyPatch, session_factory: async_sessionmaker[AsyncSession], tmp_path: Path) -> None:
    """The headers the Pages-hosted UI sends (Authorization, Content-Type, Accept) pass the API's preflight."""
    monkeypatch.setenv("API_TOKEN", "phase6-ui-test-token")
    monkeypatch.setenv("CORS_ORIGINS", "https://control.example.pages.dev")
    reset_settings_cache()
    async with running_app(get_settings(), session_factory, tmp_path) as client:
        preflight = await client.options("/api/campaigns", headers={
            "Origin": "https://control.example.pages.dev", "Access-Control-Request-Method": "POST",
            "Access-Control-Request-Headers": "authorization,content-type",
            "Access-Control-Request-Private-Network": "true"})
        assert preflight.status_code in (200, 204)
        assert preflight.headers["access-control-allow-origin"] == "https://control.example.pages.dev"
        assert preflight.headers.get("access-control-allow-private-network") == "true"
        stream_pre = await client.options("/api/campaigns/" + "0" * 32 + "/events", headers={
            "Origin": "https://control.example.pages.dev", "Access-Control-Request-Method": "GET",
            "Access-Control-Request-Headers": "accept,authorization"})
        assert stream_pre.status_code in (200, 204)
        res = await client.get("/api/config", headers={"Origin": "https://control.example.pages.dev",
                                                       "Authorization": "Bearer phase6-ui-test-token"})
        assert res.status_code == 200
        assert res.headers["access-control-allow-origin"] == "https://control.example.pages.dev"


FIXTURE_PAGE = ("<!doctype html><html lang=\"en\"><head><meta charset=\"utf-8\"><title>Unofficial preview: Fixture"
                "</title></head>"
                "<body><h1>Fixture preview</h1></body></html>")


async def test_preview_frame_target_is_served_frameable_by_the_ui(
        monkeypatch: pytest.MonkeyPatch, session_factory: async_sessionmaker[AsyncSession], tmp_path: Path) -> None:
    """Regression for the blank preview frame: the README setup (PUBLIC_BASE_URL=http://localhost:8000, UI opened on
    http://127.0.0.1:8000) and a published preview both give a ``preview.url`` on another origin. The address the
    drawer frames instead (``previewFrameUrl``: the API origin plus /preview/<slug>/) is served for both leads with
    frame-ancestors 'self' and the CORS_ORIGINS UI origin, and without X-Frame-Options."""
    monkeypatch.setenv("PUBLIC_BASE_URL", "http://localhost:8000")
    monkeypatch.setenv("CORS_ORIGINS", "https://control.example.pages.dev")
    reset_settings_cache()
    campaign = make_campaign()
    local = make_lead(campaign, 1, state=LeadState.PREVIEW_BUILT)
    published = make_lead(campaign, 2, state=LeadState.PREVIEW_BUILT)
    async with session_factory() as s:
        s.add(campaign)
        s.add_all([local, published])
        await s.flush()
        s.add_all([
            PreviewSite(lead_id=local.id, slug=local.slug, version=1, template="home_service",
                        files={"index.html": FIXTURE_PAGE}, qa_passed=True),
            PreviewSite(lead_id=published.id, slug=published.slug, version=1, template="home_service",
                        files={"index.html": FIXTURE_PAGE}, qa_passed=True,
                        published_url="https://previews.example.test/fixture/"),
        ])
        await s.commit()
    expected = {local.id: f"http://localhost:8000/preview/{local.slug}/",
                published.id: "https://previews.example.test/fixture/"}
    async with running_app(get_settings(), session_factory, tmp_path) as client:  # the UI origin: 127.0.0.1:8000
        for lead_id, slug in ((local.id, local.slug), (published.id, published.slug)):
            res = await client.get(f"/api/leads/{lead_id}")
            assert res.status_code == 200
            detail = res.json()
            assert detail["lead"]["slug"] == slug
            public = detail["previews"][0]["url"]
            assert public == expected[lead_id]
            assert not public.startswith("http://127.0.0.1:8000/")  # what the old code framed: another origin
            frame = await client.get(f"/preview/{quote(slug, safe='')}/")
            assert frame.status_code == 200, slug
            assert "Fixture preview" in frame.text
            csp = frame.headers["content-security-policy"]
            ancestors = re.search(r"frame-ancestors ([^;]+)", csp)
            assert ancestors and ancestors.group(1).split() == ["'self'", "https://control.example.pages.dev"]
            assert "x-frame-options" not in frame.headers
            assert "default-src 'none'" in csp and "script-src" not in csp  # no scripts even if sandboxing failed


def run_node_module(tmp_path: Path, script: str, payload: Any) -> Any:
    """Run ``script`` (an ES module next to a copy of js/helpers.js) with ``payload`` as JSON on argv[2]."""
    assert NODE is not None
    pkg = tmp_path / "probe"
    (pkg / "js").mkdir(parents=True)
    (pkg / "package.json").write_text(json.dumps({"type": "module", "private": True}), encoding="utf-8")
    shutil.copyfile(STATIC / "js" / "helpers.js", pkg / "js" / "helpers.js")
    (pkg / "probe.js").write_text(script, encoding="utf-8")
    (pkg / "payload.json").write_text(json.dumps(payload), encoding="utf-8")
    result = subprocess.run([NODE, "probe.js", "payload.json"], cwd=pkg, capture_output=True, text=True, timeout=60,
                            encoding="utf-8", errors="replace", check=False)
    assert result.returncode == 0, result.stderr[-2000:]
    return json.loads(result.stdout)


CALL_PROBE = r"""
import { readFileSync } from 'node:fs';
import { callTaskStatus, isNoAnswerNote } from './js/helpers.js';

const tasks = JSON.parse(readFileSync(process.argv[2], 'utf8'));
process.stdout.write(JSON.stringify(tasks.map((t) => ({ ...callTaskStatus(t), note: isNoAnswerNote(t.error) }))));
"""


@pytest.mark.skipif(NODE is None, reason="node is not installed")
async def test_call_card_reads_the_attempts_and_retry_time_the_api_records(
        settings: Settings, session_factory: async_sessionmaker[AsyncSession], tmp_path: Path) -> None:
    """Regression: after "No answer" the card still said "Attempt 1" and never showed when to call again. The UI
    helper reads the count and the next-try time from the Message JSON that the real call-outcome route returns."""
    campaign = make_campaign()
    lead = make_lead(campaign, 3, state=LeadState.OUTREACH_QUEUED, email=None)
    async with session_factory() as s:
        s.add(campaign)
        s.add(lead)
        await s.flush()
        task = OutreachMessage(lead_id=lead.id, campaign_id=campaign.id, channel=Channel.CALL,
                               to_address="+16145550103", subject="Call Example Plumbing 3",
                               body="Call script (fixture)", variant="call_script", touch=1,
                               status=OutreachStatus.QUEUED, dry_run=True, idempotency_key=f"{lead.id}:call:1",
                               scheduled_at=utcnow())
        s.add(task)
        await s.commit()
        task_id = task.id
    async with running_app(settings, session_factory, tmp_path) as client:
        listed = await client.get(f"/api/campaigns/{campaign.id}/messages", params={"channel": "call"})
        assert listed.status_code == 200
        fresh = listed.json()["items"][0]
        snapshots = [fresh]
        for _ in range(2):
            res = await client.post(f"/api/messages/{task_id}/call-outcome", json={"outcome": "no_answer"})
            assert res.status_code == 200, res.text
            snapshots.append(res.json())
    assert [m["touch"] for m in snapshots] == [1, 1, 1]  # why the old "Attempt {touch}" never moved
    probe = run_node_module(tmp_path, CALL_PROBE, snapshots)
    assert probe[0] == {"attempt": 1, "noAnswers": 0, "retryAt": None, "note": False}
    for status, message, n in ((probe[1], snapshots[1], 1), (probe[2], snapshots[2], 2)):
        assert status["noAnswers"] == n and status["attempt"] == n + 1
        assert status["retryAt"] == message["scheduled_at"]  # +20 h: "Call again after ..."
        assert status["note"] is True  # the raw bookkeeping text is replaced by that line


def test_app_routes_cover_every_ui_call() -> None:
    app = create_app_or_skip()()
    served: set[tuple[str, str]] = set()
    for path, operations in app.openapi()["paths"].items():
        for method in operations:
            served.add((method.upper(), re.sub(r"\{[^}]+\}", "{id}", path)))
    missing = sorted(set(ui_routes().values()) - served)
    assert not missing, f"the UI calls routes the app does not serve: {missing}"


# ---------------------------------------------------------------------------------------------
# Pure JS helpers and the API client, under node --test
# ---------------------------------------------------------------------------------------------

NODE_TESTS = r"""
import { test } from 'node:test';
import assert from 'node:assert/strict';
import * as H from './js/helpers.js';
import { ApiClient, ApiError, ROUTES } from './js/api.js';

const ID = '0123456789abcdef0123456789abcdef';

function parse(chunks) {
  const events = [];
  const comments = [];
  const parser = H.createSSEParser({ onEvent: (e) => events.push(e), onComment: (c) => comments.push(c) });
  for (const chunk of chunks) parser.push(chunk);
  parser.end();
  return { events, comments, parser };
}

test('sse: a snapshot event with JSON data', () => {
  const { events } = parse(['event: snapshot\ndata: {"id":"a","status":"RUNNING"}\n\n']);
  assert.deepEqual(events, [{ type: 'snapshot', data: '{"id":"a","status":"RUNNING"}', id: '' }]);
  assert.equal(JSON.parse(events[0].data).status, 'RUNNING');
});

test('sse: multi-line data is joined with LF and the default type is message', () => {
  const { events } = parse(['data: one\ndata: two\n\n']);
  assert.deepEqual(events, [{ type: 'message', data: 'one\ntwo', id: '' }]);
});

test('sse: CRLF, CR and LF line endings, including a CRLF split across chunks', () => {
  const { events } = parse(['data: a\r', '\n\r\n', 'data: b\r\rdata: c\n\n', 'event: snapshot\r\ndata: d\r\n\r\n']);
  assert.deepEqual(events.map((e) => e.data), ['a', 'b', 'c', 'd']);
  assert.equal(events[3].type, 'snapshot');
});

test('sse: fields split at any chunk boundary', () => {
  const text = 'event: snapshot\ndata: {"n":1}\n\n';
  for (let cut = 1; cut < text.length; cut += 1) {
    const { events } = parse([text.slice(0, cut), text.slice(cut)]);
    assert.deepEqual(events, [{ type: 'snapshot', data: '{"n":1}', id: '' }], `cut at ${cut}`);
  }
  const { events } = parse(['ev', 'ent: snap', 'shot\nda', 'ta: héllo\n', '\n']);
  assert.deepEqual(events, [{ type: 'snapshot', data: 'héllo', id: '' }]);
});

test('sse: comments are keepalives and never dispatch', () => {
  const { events, comments } = parse([':keepalive\n\n', ': ping\n', '\n']);
  assert.deepEqual(events, []);
  assert.deepEqual(comments, ['keepalive', 'ping']);
});

test('sse: a leading BOM is ignored once', () => {
  const { events } = parse(['﻿data: x\n\n', '﻿data: y\n\n']);
  assert.deepEqual(events.map((e) => e.data), ['x']);
});

test('sse: colon handling, id and retry fields', () => {
  const { events, parser } = parse(['data:x\ndata\nid: 7\nretry: 1500\nretry: soon\n\n']);
  assert.deepEqual(events, [{ type: 'message', data: 'x\n', id: '7' }]);
  assert.equal(parser.retry, 1500);
  const nul = parse(['id: 8\ndata: a\n\nid: 9\u0000\ndata: b\n\n']);
  assert.deepEqual(nul.events.map((e) => e.id), ['8', '8']);
});

test('sse: an event without data, and an unterminated event at the end, dispatch nothing', () => {
  const { events } = parse(['event: snapshot\n\n', 'event: snapshot\ndata: partial']);
  assert.deepEqual(events, []);
  const second = parse(['event: other\n\ndata: z\n\n']);
  assert.deepEqual(second.events, [{ type: 'message', data: 'z', id: '' }]);
});

test('safeHttpUrl only returns absolute http(s) URLs without credentials', () => {
  assert.equal(H.safeHttpUrl('https://example.test/a?b=1'), 'https://example.test/a?b=1');
  assert.equal(H.safeHttpUrl('  http://localhost:8000/preview/x/ '), 'http://localhost:8000/preview/x/');
  const bad = ['javascript:alert(1)', ' JavaScript:alert(1)', 'java\tscript:alert(1)', 'jav\nascript:x',
    'data:text/html,<b>x</b>', 'vbscript:msgbox', 'file:///etc/passwd', 'ftp://example.test/', 'blob:https://a.test/x',
    '//evil.test/x', '/relative/path', 'relative', '', '   ', 'https://user:pass@example.test/', 'https://',
    null, undefined, 42, {}, ['https://example.test/']];
  for (const value of bad) assert.equal(H.safeHttpUrl(value), null, JSON.stringify(String(value)));
  assert.equal(H.safeHttpUrl('https://example.test/' + 'a'.repeat(5000)), null);
});

test('safeHttpUrl resolves relative values only against an explicit base', () => {
  assert.equal(H.safeHttpUrl('/preview/x/', 'http://127.0.0.1:8000'), 'http://127.0.0.1:8000/preview/x/');
  assert.equal(H.safeHttpUrl('javascript:alert(1)', 'http://127.0.0.1:8000'), null);
  assert.equal(H.safeHttpUrl('//evil.test/', 'https://ui.test/'), 'https://evil.test/');
});

test('previewFrameUrl frames the API copy on the API origin, never the public preview address', () => {
  // Same origin (UI served by the API): the page's own origin, whatever PUBLIC_BASE_URL says.
  assert.equal(H.previewFrameUrl('', 'example-plumbing-1', 'http://127.0.0.1:8000/#/campaigns/x'),
    'http://127.0.0.1:8000/preview/example-plumbing-1/');
  assert.equal(H.previewFrameUrl(undefined, 'example-plumbing-1', 'http://localhost:8000/'),
    'http://localhost:8000/preview/example-plumbing-1/');
  // UI on Pages: the connected API (whose preview CSP lists the UI origin in CORS_ORIGINS).
  assert.equal(H.previewFrameUrl('http://localhost:8000', 'a b?c#d', 'https://ui.pages.dev/'),
    'http://localhost:8000/preview/a%20b%3Fc%23d/');
  assert.equal(H.previewFrameUrl('https://tunnel.example.test/engine/', 'x', 'https://ui.pages.dev/'),
    'https://tunnel.example.test/engine/preview/x/');
  assert.equal(H.previewFrameUrl('', 'a/../../api', 'http://127.0.0.1:8000/'),
    'http://127.0.0.1:8000/preview/a%2F..%2F..%2Fapi/');
  const bad = [['', '..'], ['', '.'], ['', ''], ['', '   '], ['', null], ['', 42], ['', 'x'.repeat(301)],
    ['javascript:alert(1)', 'x'], ['https://u:p@api.example.test', 'x'], ['ftp://api.example.test', 'x']];
  for (const [base, slug] of bad) {
    assert.equal(H.previewFrameUrl(base, slug, 'http://127.0.0.1:8000/'), null, `${base} ${String(slug)}`);
  }
  assert.equal(H.previewFrameUrl('', 'x', undefined), null);
  assert.equal(H.previewFrameUrl('', 'x', 'javascript:alert(1)'), null);
});

test('callTaskStatus reads unanswered attempts and the next-try time from a call task', () => {
  const now = Date.parse('2026-11-30T12:00:00Z');
  const one = 'no answer (1 attempt); call again';
  const earlier = '2026-11-30T09:00:00Z';
  const later = '2026-12-01T08:00:00Z';
  assert.deepEqual(H.callTaskStatus({ status: 'QUEUED', touch: 1, error: null, scheduled_at: earlier }, now),
    { attempt: 1, noAnswers: 0, retryAt: null });
  assert.deepEqual(H.callTaskStatus({ status: 'QUEUED', touch: 1, error: one, scheduled_at: later }, now),
    { attempt: 2, noAnswers: 1, retryAt: later });
  assert.deepEqual(H.callTaskStatus({ status: 'QUEUED', touch: 1, error: 'no answer (3 attempts); call again',
    scheduled_at: earlier }, now), { attempt: 4, noAnswers: 3, retryAt: null });
  assert.equal(H.callTaskStatus({ status: 'SENT', error: one, scheduled_at: later }, now).retryAt, null);
  for (const task of [null, undefined, {}, { error: 42 }, { error: 'delivery unknown: timeout' }]) {
    assert.deepEqual(H.callTaskStatus(task, now), { attempt: 1, noAnswers: 0, retryAt: null });
  }
  assert.equal(H.callTaskStatus({ status: 'QUEUED', error: one, scheduled_at: 'soon' }, now).retryAt, null);
  assert.ok(H.isNoAnswerNote(one));
  assert.ok(H.isNoAnswerNote('no answer (12 attempts); call again'));
  for (const other of ['delivery unknown: timeout', 'no answer', '', null, undefined]) {
    assert.ok(!H.isNoAnswerNote(other));
  }
});

test('pitchApproveLabel says it approves every queued email and SMS message in scope', () => {
  assert.equal(H.pitchApproveLabel({ queued: 2 }),
    'Approve every queued email and SMS message in this campaign (2 queued now), plus the ones this run adds');
  assert.match(H.pitchApproveLabel({}), /\(0 queued now\)/);
  assert.match(H.pitchApproveLabel({ queued: 'x', selectedLeads: -1 }), /\(0 queued now\)/);
  assert.equal(H.pitchApproveLabel({ queued: 9, selectedLeads: 3 }),
    'Approve every queued email and SMS message of the 3 selected leads, including ones queued before this run');
  assert.match(H.pitchApproveLabel({ selectedLeads: 1 }), /the 1 selected lead,/);
  for (const label of [H.pitchApproveLabel({ queued: 5 }), H.pitchApproveLabel({ selectedLeads: 2 })]) {
    assert.doesNotMatch(label, /this run queues/);
  }
});

test('normalizeBaseUrl accepts API addresses and explains bad ones', () => {
  assert.deepEqual(H.normalizeBaseUrl('localhost:8000'), { url: 'http://localhost:8000' });
  assert.deepEqual(H.normalizeBaseUrl(' http://127.0.0.1:8000/ '), { url: 'http://127.0.0.1:8000' });
  assert.deepEqual(H.normalizeBaseUrl('127.0.0.1:8000'), { url: 'http://127.0.0.1:8000' });
  assert.deepEqual(H.normalizeBaseUrl('[::1]:8000'), { url: 'http://[::1]:8000' });
  assert.deepEqual(H.normalizeBaseUrl('api.example.test'), { url: 'https://api.example.test' });
  assert.deepEqual(H.normalizeBaseUrl('https://tunnel.example.test/engine//'),
    { url: 'https://tunnel.example.test/engine' });
  // A copied address bar keeps only the address: its ?query, #page and index.html are dropped.
  assert.deepEqual(H.normalizeBaseUrl('https://x.test/?a=1'), { url: 'https://x.test' });
  assert.deepEqual(H.normalizeBaseUrl('https://x.test/#f'), { url: 'https://x.test' });
  assert.deepEqual(H.normalizeBaseUrl('https://x.test/index.html#/overview'), { url: 'https://x.test' });
  const bads = ['', 'ftp://x.test', 'https://u:p@x.test', 'javascript:x'];
  for (const bad of bads) {
    const result = H.normalizeBaseUrl(bad);
    assert.ok(result.error && !result.url, bad);
  }
});

test('mixedContentProblem flags plain-http APIs on other hosts from an https page', () => {
  assert.equal(H.mixedContentProblem('https://ui.pages.dev/', 'http://localhost:8000'), null);
  assert.equal(H.mixedContentProblem('https://ui.pages.dev/', 'http://127.0.0.1:8000'), null);
  assert.equal(H.mixedContentProblem('https://ui.pages.dev/', 'http://192.168.1.20:8000'), null);
  assert.equal(H.mixedContentProblem('https://ui.pages.dev/', 'https://api.example.test'), null);
  assert.equal(H.mixedContentProblem('http://localhost:8000/', 'http://api.example.test'), null);
  assert.match(H.mixedContentProblem('https://ui.pages.dev/', 'http://api.example.test'), /https/);
});

test('telHref builds dialable tel: links or nothing', () => {
  assert.equal(H.telHref('(512) 555-0101'), 'tel:5125550101');
  assert.equal(H.telHref('+1 512-555-0101'), 'tel:+15125550101');
  assert.equal(H.telHref('512-555-0101 ext. 3'), 'tel:5125550101');
  for (const bad of ['1-800-FLOWERS', '123', '', null, 'javascript:alert(1)']) {
    assert.equal(H.telHref(bad), null, String(bad));
  }
});

test('exportFilename is a safe, descriptive download name', () => {
  const day = new Date('2026-11-30T12:00:00Z');
  const name = (n, format = 'csv') => H.exportFilename({ id: ID, name: n }, format, day);
  assert.equal(name('Austin, TX — Plumber'), 'austin-tx-plumber-leads-2026-11-30.csv');
  assert.equal(name('Austin, TX — Plumber', 'json'), 'austin-tx-plumber-leads-2026-11-30.json');
  assert.equal(name(''), 'campaign-01234567-leads-2026-11-30.csv');
  assert.equal(H.exportFilename({ name: '***' }, 'csv', day), 'campaign-leads-2026-11-30.csv');
  assert.equal(name('../../etc/passwd'), 'etc-passwd-leads-2026-11-30.csv');
  assert.equal(name('Café Déjà Vu & Sons'), 'cafe-deja-vu-and-sons-leads-2026-11-30.csv');
  const long = H.exportFilename({ id: ID, name: 'word '.repeat(40) }, 'csv', day);
  assert.ok(long.length <= 60 + '-leads-2026-11-30.csv'.length, long);
  for (const file of [long, H.exportFilename({ name: 'a/b\\c:d*e?f"g<h>i|j' }, 'json', day)]) {
    assert.match(file, /^[a-z0-9-]+\.(csv|json)$/);
  }
  assert.throws(() => H.exportFilename({ name: 'x' }, 'xlsx', day));
});

test('parseBbox tells a literal bounding box from a place name', () => {
  assert.deepEqual(H.parseBbox('-97.94, 30.10, -97.56, 30.52'), { bbox: [-97.94, 30.1, -97.56, 30.52] });
  for (const place of ['Austin, TX', 'Travis County, TX', '78701', '1,2,3', '']) {
    assert.equal(H.parseBbox(place), null, place);
  }
  assert.ok(H.parseBbox('-97.5,30.1,-97.9,30.5').error);
  assert.ok(H.parseBbox('-200,0,0,1').error);
  assert.ok(H.parseBbox('0,-95,1,1').error);
});

test('backoffDelay doubles from the base and is capped', () => {
  assert.deepEqual([0, 1, 2, 3, 4, 5, 6].map((n) => H.backoffDelay(n)), [1000, 2000, 4000, 8000, 16000, 30000, 30000]);
  assert.equal(H.backoffDelay(-3), 1000);
  assert.equal(H.backoffDelay(Number.NaN), 1000);
  assert.equal(H.backoffDelay(1000), 30000);
  assert.equal(H.backoffDelay(2, { baseMs: 500, maxMs: 1500 }), 1500);
});

test('errorMessage reads FastAPI error bodies', () => {
  const invalid = { detail: [{ loc: ['body', 'region'], msg: 'Field required' }] };
  assert.equal(H.errorMessage(422, invalid), 'region: Field required');
  assert.equal(H.errorMessage(409, { detail: 'Live is blocked', blockers: ['x'] }), 'Live is blocked');
  assert.equal(H.errorMessage(403, { detail: { message: 'Set API_TOKEN' } }), 'Set API_TOKEN');
  assert.equal(H.errorMessage(401, null), 'The API needs a valid token.');
  assert.equal(H.errorMessage(500, '<html><body>Oops</body></html>'), 'The API failed (HTTP 500).');
  assert.ok(H.errorMessage(400, { detail: 'x'.repeat(1000) }).length <= 400);
});

test('formatting helpers', () => {
  assert.equal(H.buildQuery({ state: '', q: 'a b', limit: 50, offset: 0, x: null }), '?q=a+b&limit=50&offset=0');
  assert.equal(H.buildQuery({}), '');
  assert.equal(H.humanize('ACTIVE_NO_SITE'), 'Worth pitching');
  assert.equal(H.humanize('POOR_SITE'), 'Outdated website');
  assert.equal(H.humanize('CLOSED_PERMANENTLY'), 'Closed permanently');
  assert.equal(H.humanize(''), '');
  assert.equal(H.formatUSD(0), '$0.00');
  assert.equal(H.formatUSD(0.004), '<$0.01');
  assert.equal(H.formatUSD(12.5), '$12.50');
  assert.equal(H.formatUSD(null), '–');
  assert.equal(H.percent(1, 3), 33);
  assert.equal(H.percent(5, 0), 0);
  assert.equal(H.relativeTime('2026-11-30T11:55:00Z', Date.parse('2026-11-30T12:00:00Z')), '5 min ago');
  assert.ok(H.isId(ID));
  assert.ok(!H.isId(ID.toUpperCase()) && !H.isId(ID.slice(1)) && !H.isId('../' + ID.slice(3)));
  assert.ok(H.isTerminalStatus('COMPLETED') && !H.isTerminalStatus('RUNNING'));
});

// ----- API client ------------------------------------------------------------------------------

function mockFetch(handler) {
  const calls = [];
  globalThis.fetch = async (url, init) => {
    calls.push({ url, init });
    return handler(url, init);
  };
  return calls;
}

const json = (body, status = 200) => new Response(JSON.stringify(body),
  { status, headers: { 'content-type': 'application/json' } });

test('client builds URLs from ROUTES and sends the token only when set', async () => {
  const calls = mockFetch(() => json({ total: 0, items: [] }));
  const api = new ApiClient({ base: 'http://127.0.0.1:8000', token: 'tok' });
  await api.leads(ID, { state: 'PITCHED', q: '', limit: 50, offset: 0 });
  assert.equal(calls[0].url, `http://127.0.0.1:8000/api/campaigns/${ID}/leads?state=PITCHED&limit=50&offset=0`);
  assert.equal(calls[0].init.method, 'GET');
  assert.equal(calls[0].init.headers.Authorization, 'Bearer tok');
  assert.equal(calls[0].init.credentials, 'omit');
  await api.pitch(ID, { mode: 'dry_run', approve: false });
  assert.equal(calls[1].init.method, 'POST');
  assert.equal(calls[1].init.headers['Content-Type'], 'application/json');
  assert.deepEqual(JSON.parse(calls[1].init.body), { mode: 'dry_run', approve: false });
  const local = new ApiClient({});
  await local.config();
  assert.equal(calls[2].url, '/api/config');
  assert.ok(!('Authorization' in calls[2].init.headers));
  assert.equal(calls[2].init.credentials, 'same-origin');
});

test('client refuses ids that are not 32-character hex before any request', async () => {
  const calls = mockFetch(() => json({}));
  const api = new ApiClient({});
  for (const bad of ['../../api/config', ID.toUpperCase(), '', undefined]) {
    await assert.rejects(api.lead(bad), ApiError);
  }
  assert.equal(calls.length, 0);
});

test('client turns HTTP and network errors into ApiError and reports auth failures', async () => {
  const seen = [];
  mockFetch(() => json({ detail: 'Missing or invalid bearer token' }, 401));
  const api = new ApiClient({ base: 'https://api.example.test', token: 'bad' },
    { onAuthError: (e) => seen.push(e.status) });
  await assert.rejects(api.config(), (err) => err instanceof ApiError && err.status === 401
    && err.isAuth && err.message === 'Missing or invalid bearer token');
  assert.deepEqual(seen, [401]);
  mockFetch(() => json({ detail: 'blocked', blockers: ['DRY_RUN is true'] }, 409));
  await assert.rejects(api.pitch(ID, { mode: 'live' }),
    (err) => err.status === 409 && err.body.blockers[0] === 'DRY_RUN is true');
  mockFetch(() => { throw new TypeError('Failed to fetch'); });
  await assert.rejects(api.health(),
    (err) => err instanceof ApiError && err.status === 0 && /Check that it is running\.$/.test(err.message));
});

test('client streams snapshot events from a chunked text/event-stream body', async () => {
  const encoder = new TextEncoder();
  const chunks = ['event: snap', 'shot\ndata: {"id":"x","status":"RUNNING"}\n\n:keepalive\n\n',
    'event: snapshot\r\ndata: {"id":"x","status":"COMPLETED"}\r\n\r\nevent: snapshot\ndata: not json\n\n'];
  const calls = mockFetch(() => new Response(new ReadableStream({
    start(controller) {
      for (const c of chunks) controller.enqueue(encoder.encode(c));
      controller.close();
    },
  }), { headers: { 'content-type': 'text/event-stream; charset=utf-8' } }));
  const snapshots = [];
  let activity = 0;
  await new ApiClient({ token: 't' }).stream(ID, {
    onSnapshot: (c) => snapshots.push(c.status),
    onActivity: () => { activity += 1; },
  });
  assert.deepEqual(snapshots, ['RUNNING', 'COMPLETED']);
  assert.ok(activity >= 1 && activity <= chunks.length, String(activity));
  assert.equal(calls[0].url, `/api/campaigns/${ID}/events`);
  assert.equal(calls[0].init.headers.Accept, 'text/event-stream');
  assert.equal(calls[0].init.headers.Authorization, 'Bearer t');
});

test('health returns the body of a 503 (database down) but still rejects other failures', async () => {
  mockFetch(() => json({ ok: false, db: 'sqlite', queue: 'inprocess', dry_run: true, version: 'x' }, 503));
  assert.equal((await new ApiClient({}).health()).ok, false);
  mockFetch(() => new Response('<html>Bad gateway</html>', { status: 503, headers: { 'content-type': 'text/html' } }));
  await assert.rejects(new ApiClient({}).health(), (err) => err instanceof ApiError && err.status === 503);
});

test('client refuses a response that is not an event stream', async () => {
  mockFetch(() => json({ id: 'x' }));
  await assert.rejects(new ApiClient({}).stream(ID, {}), ApiError);
});

test('ROUTES are GET, POST, PATCH or DELETE paths under /api', () => {
  for (const spec of Object.values(ROUTES)) assert.match(spec, /^(GET|POST|PATCH|DELETE) \/api\/[a-z{}/-]*$/);
});
"""


@pytest.mark.skipif(NODE is None, reason="node is not installed")
def test_js_helpers_and_client_under_node(tmp_path: Path) -> None:
    pkg = tmp_path / "ui"
    (pkg / "js").mkdir(parents=True)
    (pkg / "package.json").write_text(json.dumps({"type": "module", "private": True}), encoding="utf-8")
    for rel in ("js/helpers.js", "js/api.js"):
        shutil.copyfile(STATIC / rel, pkg / rel)
    (pkg / "ui.test.js").write_text(NODE_TESTS, encoding="utf-8")
    assert NODE is not None
    result = subprocess.run([NODE, "--test", "--test-reporter=tap", "ui.test.js"], cwd=pkg, capture_output=True,
                            text=True, timeout=120, encoding="utf-8", errors="replace", check=False)
    assert result.returncode == 0, result.stdout[-6000:] + result.stderr[-2000:]
    assert re.search(r"# fail 0\b", result.stdout), result.stdout[-2000:]
    passed = re.search(r"# pass (\d+)", result.stdout)
    assert passed and int(passed.group(1)) == NODE_TESTS.count("\ntest("), result.stdout[-2000:]
