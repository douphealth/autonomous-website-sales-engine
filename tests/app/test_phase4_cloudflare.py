"""Phase 4: Cloudflare Worker + KV export (request payloads via httpx.MockTransport) and the Worker itself."""
from __future__ import annotations

import asyncio
import json
import re
import shutil
import subprocess
import sys
from dataclasses import replace
from pathlib import Path
from typing import Any

import httpx
import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from tests.app.factories import make_campaign, make_lead
from wse.app.models import BusinessLead, PreviewSite, Suppression, SuppressionKind
from wse.app.previews import cloudflare as cf
from wse.app.previews import render_preview
from wse.app.settings import Settings
from wse.app.states import LeadState
from wse.app.verify.net import FetchResult
from wse.sales.compliance import normalize

ACCOUNT = "0123456789abcdef0123456789abcdef"
TOKEN = "cf-test-token-0000"
NAMESPACE_ID = "fedcba9876543210fedcba9876543210"
API = f"https://api.cloudflare.com/client/v4/accounts/{ACCOUNT}"
REPO = Path(cf.__file__).resolve().parents[3]
HOST = "preview.example.com"
ZONE = "example.com"


def ok(result: Any = None, **extra: Any) -> httpx.Response:
    return httpx.Response(200, json={"success": True, "errors": [], "messages": [], "result": result, **extra})


class FakeCloudflare:
    """Records requests and answers like the documented v4 API."""

    def __init__(self, *, existing_namespace: bool = False, existing_keys: tuple[str, ...] = ()) -> None:
        self.requests: list[httpx.Request] = []
        self.existing_namespace = existing_namespace
        self.existing_keys = list(existing_keys)
        self.public_files: dict[str, str] = {}

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        path = request.url.path.removeprefix(f"/client/v4/accounts/{ACCOUNT}")
        if request.method == "GET" and path == "/storage/kv/namespaces":
            found = [{"id": NAMESPACE_ID, "title": "wse-previews"}] if self.existing_namespace else []
            return ok([{"id": "1" * 32, "title": "other"}, *found], result_info={"page": 1, "per_page": 100,
                                                                                 "count": 1, "total_count": 1})
        if request.method == "POST" and path == "/storage/kv/namespaces":
            return ok({"id": NAMESPACE_ID, "title": json.loads(request.content)["title"]})
        if request.method == "PUT" and path == f"/storage/kv/namespaces/{NAMESPACE_ID}/bulk":
            entries = json.loads(request.content)
            self.public_files.update({e["key"]: e["value"] for e in entries})
            return ok({"successful_key_count": len(entries), "unsuccessful_keys": []})
        if request.method == "GET" and path == f"/storage/kv/namespaces/{NAMESPACE_ID}/keys":
            if request.url.params.get("cursor") == "page2":
                return ok([{"name": k} for k in self.existing_keys[1:]], result_info={"count": 1, "cursor": ""})
            return ok([{"name": k} for k in self.existing_keys[:1]], result_info={"count": 1, "cursor": "page2"})
        if request.method == "POST" and path == f"/storage/kv/namespaces/{NAMESPACE_ID}/bulk/delete":
            return ok({"successful_key_count": len(json.loads(request.content)), "unsuccessful_keys": []})
        if request.method == "PUT" and path == "/workers/scripts/wse-previews":
            return ok({"id": "wse-previews"})
        if request.method == "POST" and path == "/workers/scripts/wse-previews/subdomain":
            return ok({"enabled": True, "previews_enabled": False})
        if request.method == "PUT" and path == "/workers/domains":
            return ok({"id": "d" * 32, **json.loads(request.content)})
        return httpx.Response(404, json={"success": False, "errors": [{"code": 7003, "message": "No route"}]})

    async def fetch_public(self, url: str, max_bytes: int) -> FetchResult:
        key = url.removeprefix(f"https://{HOST}/") + "index.html"
        body = self.public_files.get(key, "").encode("utf-8")
        return FetchResult(url=url, final_url=url, status=200 if key in self.public_files else 404,
                           headers={"content-type": "text/html", "x-robots-tag": "noindex, nofollow"},
                           body=body[:max_bytes], truncated=len(body) > max_bytes)

    def calls(self) -> list[tuple[str, str]]:
        return [(r.method, r.url.path.removeprefix(f"/client/v4/accounts/{ACCOUNT}")) for r in self.requests]


def cf_settings(settings: Settings) -> Settings:
    """Credentials set and DRY_RUN=false: the only settings under which a deploy may call the API."""
    return replace(settings, cloudflare_api_token=TOKEN, cloudflare_account_id=ACCOUNT, dry_run=False)


def public_settings(settings: Settings) -> Settings:
    """Settings a preview must be built with to work on https://preview.example.com/<slug>/."""
    return replace(settings, public_base_url="https://app.example.com", preview_base_url=f"https://{HOST}/")


def page(lead: BusinessLead, settings: Settings, tag: str) -> dict[str, str]:
    """A real rendered preview (with a marker so versions differ)."""
    html = render_preview(lead, settings)["index.html"]
    return {"index.html": html.replace("</body>", f"<!-- {tag} --></body>")}


SEEDED_FILES: dict[str, dict[str, str]] = {}


async def seed(session: AsyncSession, settings: Settings) -> dict[str, Any]:
    """Five leads: two publishable, one disqualified, one suppressed, one without a passing version.

    Every page is rendered for the public host, so URL checks pass; ``SEEDED_FILES`` keeps the
    files by "<name> v<version>".
    """
    campaign = make_campaign()
    leads = {name: make_lead(campaign, i=i, state=state) for i, (name, state) in enumerate([
        ("good", LeadState.PREVIEW_BUILT), ("rebuilt", LeadState.PITCHED), ("disqualified", LeadState.DISQUALIFIED),
        ("suppressed", LeadState.PREVIEW_BUILT), ("failing", LeadState.ACTIVE_NO_SITE)], start=1)}
    session.add(campaign)
    session.add_all(leads.values())
    public = public_settings(settings)
    SEEDED_FILES.clear()
    rows = [("good", 1, True), ("rebuilt", 1, True), ("rebuilt", 2, True), ("rebuilt", 3, False),
            ("disqualified", 1, True), ("suppressed", 1, True), ("failing", 1, False)]
    for name, version, passed in rows:
        files = page(leads[name], public, f"{name} v{version}")
        SEEDED_FILES[f"{name} v{version}"] = files
        session.add(PreviewSite(lead_id=leads[name].id, slug=leads[name].slug, version=version,
                                template="home_service", files=files, qa_passed=passed))
    session.add(Suppression(kind=SuppressionKind.LEAD, value=leads["suppressed"].id, reason="opt-out"))
    await session.commit()
    return {name: lead.slug for name, lead in leads.items()}


def refuse_network(request: httpx.Request) -> httpx.Response:
    raise AssertionError("a dry run must not call the API")


# ------------------------------------------------------------------------------------------ selection


async def test_load_previews_picks_latest_passing_publishable_version(session: AsyncSession,
                                                                    settings: Settings) -> None:
    slugs = await seed(session, settings)
    exports = await cf.load_previews(session)
    by_slug = {e.slug: e for e in exports}
    assert set(by_slug) == {slugs["good"], slugs["rebuilt"]}
    assert by_slug[slugs["rebuilt"]].version == 2
    assert by_slug[slugs["rebuilt"]].files == SEEDED_FILES["rebuilt v2"]
    only = await cf.load_previews(session, slugs=[slugs["good"]])
    assert [e.slug for e in only] == [slugs["good"]]


async def _suppression_case(session: AsyncSession, settings: Settings, *, kind: SuppressionKind, value: str,
                            **lead_over: Any) -> tuple[str, str]:
    """An opted-out business in campaign 1 and the same business re-discovered in campaign 2.

    Only one suppression row of ``kind`` exists (no LEAD row for the new lead). Returns the slugs of
    the re-discovered lead and of an unrelated control lead.
    """
    old_campaign, new_campaign = make_campaign(), make_campaign()
    old = make_lead(old_campaign, i=21, state=LeadState.DISQUALIFIED, **lead_over)
    again = make_lead(new_campaign, i=21, state=LeadState.PREVIEW_BUILT, **lead_over)
    control = make_lead(new_campaign, i=22, state=LeadState.PREVIEW_BUILT, email="owner22@control-plumbing.invalid")
    session.add_all([old_campaign, new_campaign, old, again, control])
    public = public_settings(settings)
    for lead in (again, control):
        session.add(PreviewSite(lead_id=lead.id, slug=lead.slug, version=1, template="home_service",
                                files=page(lead, public, "v1"), qa_passed=True))
    session.add(Suppression(kind=kind, value=value, reason="opt-out"))
    await session.commit()
    return again.slug, control.slug


@pytest.mark.parametrize("kind, raw, lead_over", [
    (SuppressionKind.EMAIL, "Owner21@Example-Plumbing.invalid ", {}),
    (SuppressionKind.PHONE, "+1 614 555 0121", {}),
    (SuppressionKind.DOMAIN, "joes-pipes.invalid", {"email": "office@joes-pipes.invalid"}),
    (SuppressionKind.DOMAIN, "joes-pipes.invalid", {"email": "joe@mail.joes-pipes.invalid"}),
    (SuppressionKind.DOMAIN, "joes-pipes.invalid", {"email": None, "listed_website": "http://www.joes-pipes.invalid/"}),
])
async def test_any_matching_suppression_keeps_a_preview_off_the_host(
        session: AsyncSession, session_factory: async_sessionmaker[AsyncSession], settings: Settings,
        kind: SuppressionKind, raw: str, lead_over: dict[str, Any]) -> None:
    # Suppressions are stored normalized, exactly as outreach writes them (engine compliance.normalize).
    again, control = await _suppression_case(session, settings, kind=kind, value=normalize(kind.value, raw),
                                             **lead_over)
    exported = {e.slug for e in await cf.load_previews(session)}
    assert again not in exported
    assert control in exported
    async with httpx.AsyncClient(transport=httpx.MockTransport(refuse_network)) as http:
        summary = await cf.deploy(session_factory, settings, cf.DeployOptions(dry_run=True), http=http)
    assert summary["suppressed"] == 1 and summary["previews"] == 1


async def test_social_website_host_is_not_a_suppression_key(session: AsyncSession, settings: Settings) -> None:
    again, control = await _suppression_case(
        session, settings, kind=SuppressionKind.DOMAIN, value="facebook.com",
        listed_website="https://www.facebook.com/some-page")
    assert {e.slug for e in await cf.load_previews(session)} == {again, control}


def test_kv_entries_and_chunking() -> None:
    exports = [cf.PreviewExport("p1", "l1", "a-slug", 3, {"index.html": "<p>a</p>", "contact/index.html": "c"})]
    entries = cf.kv_entries(exports)
    assert entries == [
        {"key": "a-slug/contact/index.html", "value": "c",
         "metadata": {"version": 3, "sha256": cf.content_hash("c")}, "expiration_ttl": cf.PREVIEW_TTL_S},
        {"key": "a-slug/index.html", "value": "<p>a</p>",
         "metadata": {"version": 3, "sha256": cf.content_hash("<p>a</p>")}, "expiration_ttl": cf.PREVIEW_TTL_S},
    ]
    many = [{"key": f"k{i}", "value": "v" * 10, "metadata": {}} for i in range(25)]
    assert [len(c) for c in cf.chunk_entries(many, max_keys=10)] == [10, 10, 5]
    by_size = cf.chunk_entries(many, max_bytes=200)
    assert len(by_size) > 1 and sum(len(c) for c in by_size) == 25
    assert all(len(json.dumps(c).encode()) <= 200 for c in by_size)
    with pytest.raises(ValueError):
        cf.kv_entries([cf.PreviewExport("p", "l", "s" * 600, 1, {"index.html": "x"})])


# ------------------------------------------------------------------------------------------- deploy


async def test_dry_run_plans_without_network(session: AsyncSession, session_factory: async_sessionmaker[AsyncSession],
                                             settings: Settings) -> None:
    await seed(session, settings)
    async with httpx.AsyncClient(transport=httpx.MockTransport(refuse_network)) as http:
        summary = await cf.deploy(session_factory, cf_settings(settings), cf.DeployOptions(dry_run=True), http=http)
    assert summary["dry_run"] is True and summary["dry_run_reasons"] == ["--dry-run"]
    assert summary["previews"] == 2 and summary["keys"] == 2
    assert summary["blocked"] == {} and summary["suppressed"] == 1
    assert summary["credentials"] == {"api_token": True, "account_id": True}
    assert any("bulk-write 2 keys in 1 request" in s for s in summary["steps"])


async def test_dry_run_setting_alone_prevents_publishing(session: AsyncSession,
                                                         session_factory: async_sessionmaker[AsyncSession],
                                                         settings: Settings) -> None:
    """Regression: DRY_RUN=true (the default) must keep a deploy off the network even without --dry-run."""
    await seed(session, settings)
    assert settings.dry_run is True
    with_keys = replace(cf_settings(settings), dry_run=True)
    opts = cf.DeployOptions(hostname=HOST, zone_name=ZONE, workers_dev=True)
    async with httpx.AsyncClient(transport=httpx.MockTransport(refuse_network)) as http:
        summary = await cf.deploy(session_factory, with_keys, opts, http=http)
        both = await cf.deploy(session_factory, with_keys, replace(opts, dry_run=True), http=http)
    assert summary["dry_run"] is True and summary["dry_run_reasons"] == ["DRY_RUN=true"]
    assert "written" not in summary and "pruned" not in summary
    assert any("set DRY_RUN=false to publish" in s for s in summary["steps"])
    assert both["dry_run_reasons"] == ["--dry-run", "DRY_RUN=true"]
    async with session_factory() as s:
        assert all(p.published_url is None for p in (await s.scalars(select(PreviewSite))).all())


def test_public_url_and_hostname_checks() -> None:
    for url in ("https://app.example.com/claim/x", "https://buy.stripe.com/test_00abc?client_reference_id=a",
                "https://8.8.8.8/x"):
        assert cf.is_public_https(url), url
    for url in ("http://app.example.com/claim/x", "http://localhost:8000/claim/x", "https://localhost/x",
                "https://127.0.0.1/x", "https://10.0.0.5/x", "https://[::1]/x", "https://app.localhost/x",
                "https://app.example.test/x", "https://printer.local/x", "https://intranet/x",
                "https://user:pw@app.example.com/x", "javascript:alert(1)", "https://[bad/x"):
        assert not cf.is_public_https(url), url
    assert cf.normalize_hostname(" Preview.Example.COM. ") == "preview.example.com"
    for bad in ("https://preview.example.com", "preview.example.com/x", "localhost", "preview.example.test",
                "127.0.0.1"):
        with pytest.raises(ValueError):
            cf.normalize_hostname(bad)


async def _store_preview(session: AsyncSession, settings: Settings, i: int, **render_over: Any) -> str:
    campaign = make_campaign()
    lead = make_lead(campaign, i=i, state=LeadState.PREVIEW_BUILT)
    session.add_all([campaign, lead])
    files = render_preview(lead, replace(settings, **render_over)) if render_over else render_preview(lead, settings)
    session.add(PreviewSite(lead_id=lead.id, slug=lead.slug, version=1, template="home_service", files=files,
                            qa_passed=True))
    await session.commit()
    return lead.slug


async def test_previews_with_app_local_urls_are_blocked(session: AsyncSession,
                                                        session_factory: async_sessionmaker[AsyncSession],
                                                        settings: Settings) -> None:
    """Regression: a preview built with the default settings links to http://localhost:8000 and must not go live."""
    good = await _store_preview(session, settings, 31, public_base_url="https://app.example.com",
                                preview_base_url=f"https://{HOST}/")
    local = await _store_preview(session, settings, 32)  # defaults: claim + canonical on http://localhost:8000
    other_host = await _store_preview(session, settings, 33, stripe_payment_link="https://buy.stripe.com/test_00x",
                                      preview_base_url="https://previews.example.net/")
    local_claim_only = await _store_preview(session, settings, 34, preview_base_url=f"https://{HOST}/")
    exports = {e.slug: e for e in await cf.load_previews(session)}
    assert cf.publish_problem(exports[good], HOST) is None
    assert cf.publish_problem(exports[local], HOST) == "claim_url_not_public"
    assert cf.publish_problem(exports[local_claim_only], HOST) == "claim_url_not_public"
    assert cf.publish_problem(exports[other_host], HOST) == "canonical_not_on_hostname"
    assert cf.publish_problem(exports[other_host], None) is None  # workers.dev only: any public canonical
    assert cf.publish_problem(cf.PreviewExport("p", "l", "s", 1, {}), HOST) == "no_index_html"

    opts = cf.DeployOptions(hostname=HOST, zone_name=ZONE)
    async with httpx.AsyncClient(transport=httpx.MockTransport(refuse_network)) as http:
        plan = await cf.deploy(session_factory, settings, opts, http=http)
        assert plan["previews"] == 1 and plan["keys"] == 1
        assert plan["blocked"] == {"canonical_not_on_hostname": 1, "claim_url_not_public": 2}
        assert plan["steps"][0].startswith("3 preview(s) blocked") and "refuses" in plan["steps"][0]
        with pytest.raises(cf.CloudflareError, match="3 preview.s. would be broken") as info:
            await cf.deploy(session_factory, cf_settings(settings), opts, http=http)
    for slug in (good, local, other_host, local_claim_only):
        assert slug not in str(info.value)

    fake = FakeCloudflare(existing_keys=(f"{local}/index.html",))
    async with httpx.AsyncClient(transport=httpx.MockTransport(fake)) as http:
        summary = await cf.deploy(session_factory, cf_settings(settings), replace(opts, skip_blocked=True),
                                  http=http, fetch_public=fake.fetch_public)
    bulk = next(r for r in fake.requests if r.url.path.endswith("/bulk"))
    assert [e["key"] for e in json.loads(bulk.content)] == [f"{good}/index.html"]
    delete = next(r for r in fake.requests if r.url.path.endswith("/bulk/delete"))
    assert json.loads(delete.content) == [f"{local}/index.html"]  # a broken page already online is removed
    assert summary["written"] == 1 and summary["published_urls"] == 1
    async with session_factory() as s:
        urls = {p.slug: p.published_url for p in (await s.scalars(select(PreviewSite))).all()}
    assert urls == {good: f"https://{HOST}/{good}/", local: None, other_host: None, local_claim_only: None}


async def test_deploy_request_payloads(session: AsyncSession, session_factory: async_sessionmaker[AsyncSession],
                                       settings: Settings) -> None:
    slugs = await seed(session, settings)
    fake = FakeCloudflare(existing_keys=(f"{slugs['good']}/index.html", "gone-slug/index.html",
                                         f"{slugs['disqualified']}/index.html"))
    opts = cf.DeployOptions(hostname=HOST, zone_name=ZONE, workers_dev=True)
    async with httpx.AsyncClient(transport=httpx.MockTransport(fake)) as http:
        summary = await cf.deploy(session_factory, cf_settings(settings), opts, http=http,
                                  fetch_public=fake.fetch_public)

    assert fake.calls() == [
        ("GET", "/storage/kv/namespaces"),
        ("POST", "/storage/kv/namespaces"),
        ("GET", f"/storage/kv/namespaces/{NAMESPACE_ID}/keys"),  # what is stored: skip unchanged files, prune
        ("GET", f"/storage/kv/namespaces/{NAMESPACE_ID}/keys"),
        ("PUT", f"/storage/kv/namespaces/{NAMESPACE_ID}/bulk"),
        ("PUT", "/workers/scripts/wse-previews"),
        ("POST", "/workers/scripts/wse-previews/subdomain"),
        ("PUT", "/workers/domains"),
        ("POST", f"/storage/kv/namespaces/{NAMESPACE_ID}/bulk/delete"),
    ]
    for request in fake.requests:
        assert request.headers["authorization"] == f"Bearer {TOKEN}"
        assert str(request.url).startswith(API)
    list_ns, create_ns, keys1, keys2, bulk, script, subdomain, domain, delete = fake.requests
    assert dict(list_ns.url.params) == {"page": "1", "per_page": "100"}
    assert json.loads(create_ns.content) == {"title": "wse-previews"}
    expected: list[dict[str, Any]] = [
        {"key": f"{slugs['good']}/index.html", "value": SEEDED_FILES["good v1"]["index.html"],
         "metadata": {"version": 1, "sha256": cf.content_hash(SEEDED_FILES["good v1"]["index.html"])},
         "expiration_ttl": cf.PREVIEW_TTL_S},
        {"key": f"{slugs['rebuilt']}/index.html", "value": SEEDED_FILES["rebuilt v2"]["index.html"],
         "metadata": {"version": 2, "sha256": cf.content_hash(SEEDED_FILES["rebuilt v2"]["index.html"])},
         "expiration_ttl": cf.PREVIEW_TTL_S},
    ]
    sent: list[dict[str, Any]] = json.loads(bulk.content)
    assert sorted(sent, key=lambda e: str(e["key"])) == sorted(expected, key=lambda e: str(e["key"]))
    assert bulk.headers["content-type"] == "application/json"

    # Worker upload: multipart with a metadata part and the ES module part.
    assert script.headers["content-type"].startswith("multipart/form-data; boundary=")
    body = script.content.decode("utf-8")
    meta_part = re.search(r'Content-Disposition: form-data; name="metadata"\r\n'
                          r'Content-Type: application/json\r\n\r\n(.*?)\r\n--', body, re.DOTALL)
    assert meta_part is not None
    assert json.loads(meta_part.group(1)) == {
        "main_module": "worker.js", "compatibility_date": cf.COMPATIBILITY_DATE,
        "bindings": [{"type": "kv_namespace", "name": "PREVIEWS", "namespace_id": NAMESPACE_ID}]}
    module = re.search(r'Content-Disposition: form-data; name="worker.js"; filename="worker.js"\r\n'
                       r'Content-Type: application/javascript\+module\r\n\r\n(.*?)\r\n--', body, re.DOTALL)
    assert module is not None
    assert module.group(1) == (REPO / "cf-worker" / "worker.js").read_text(encoding="utf-8")

    assert json.loads(subdomain.content) == {"enabled": True}
    assert json.loads(domain.content) == {"hostname": HOST, "service": "wse-previews", "zone_name": ZONE}
    assert keys1.url.params["limit"] == "1000" and keys2.url.params["cursor"] == "page2"
    assert sorted(json.loads(delete.content)) == sorted(["gone-slug/index.html",
                                                         f"{slugs['disqualified']}/index.html"])
    assert summary["written"] == 2 and summary["pruned"] == 2 and summary["namespace_created"] is True

    async with session_factory() as s:
        urls = {p.slug: (p.version, p.published_url) for p in (await s.scalars(select(PreviewSite))).all()
                if p.published_url}
    assert urls == {slugs["good"]: (1, f"https://{HOST}/{slugs['good']}/"),
                    slugs["rebuilt"]: (2, f"https://{HOST}/{slugs['rebuilt']}/")}


async def test_deploy_reuses_namespace_and_prunes_only_selected_slugs(
        session: AsyncSession, session_factory: async_sessionmaker[AsyncSession], settings: Settings) -> None:
    """Regression: --slug skipped pruning, so naming a suppressed preview never took its public copy down."""
    slugs = await seed(session, settings)
    fake = FakeCloudflare(existing_namespace=True, existing_keys=(
        f"{slugs['good']}/old.html", f"{slugs['suppressed']}/index.html", "another-slug/index.html"))
    opts = cf.DeployOptions(slugs=(slugs["good"], slugs["suppressed"]))
    async with httpx.AsyncClient(transport=httpx.MockTransport(fake)) as http:
        summary = await cf.deploy(session_factory, cf_settings(settings), opts, http=http)
    keys = f"/storage/kv/namespaces/{NAMESPACE_ID}/keys"
    assert fake.calls() == [("GET", "/storage/kv/namespaces"), ("GET", keys), ("GET", keys),
                            ("PUT", f"/storage/kv/namespaces/{NAMESPACE_ID}/bulk"),
                            ("PUT", "/workers/scripts/wse-previews"),
                            ("POST", f"/storage/kv/namespaces/{NAMESPACE_ID}/bulk/delete")]
    assert sorted(json.loads(fake.requests[-1].content)) == sorted(
        [f"{slugs['good']}/old.html", f"{slugs['suppressed']}/index.html"])  # never another slug's keys
    assert summary["namespace_created"] is False and summary["written"] == 1 and summary["pruned"] == 2


async def _mark_published(session_factory: async_sessionmaker[AsyncSession], *slugs: str) -> None:
    async with session_factory() as s:
        for row in await s.scalars(select(PreviewSite).where(PreviewSite.slug.in_(list(slugs)))):
            row.published_url = f"https://{HOST}/{row.slug}/"
        await s.commit()


async def test_suppressed_published_preview_is_taken_down(
        session: AsyncSession, session_factory: async_sessionmaker[AsyncSession], settings: Settings) -> None:
    """Regression: suppressing a business hid only the engine's copy; the Cloudflare copy that pitch emails link
    stayed up until someone ran a full deploy by hand."""
    slugs = await seed(session, settings)
    async with httpx.AsyncClient(transport=httpx.MockTransport(refuse_network)) as http:
        assert await cf.unpublish_removed(session_factory, cf_settings(settings), http=http) == 0  # nothing published
    await _mark_published(session_factory, slugs["good"], slugs["suppressed"], slugs["disqualified"])
    fake = FakeCloudflare(existing_namespace=True, existing_keys=(
        f"{slugs['good']}/index.html", f"{slugs['suppressed']}/index.html", f"{slugs['disqualified']}/index.html"))
    async with httpx.AsyncClient(transport=httpx.MockTransport(fake)) as http:
        assert await cf.unpublish_removed(session_factory, cf_settings(settings), http=http) == 2
    assert sorted(json.loads(fake.requests[-1].content)) == sorted(
        [f"{slugs['suppressed']}/index.html", f"{slugs['disqualified']}/index.html"])
    async with session_factory() as s:
        still = {p.slug for p in await s.scalars(select(PreviewSite).where(PreviewSite.published_url.is_not(None)))}
    assert still == {slugs["good"]}
    async with httpx.AsyncClient(transport=httpx.MockTransport(refuse_network)) as http:
        assert await cf.unpublish_removed(session_factory, cf_settings(settings), http=http) == 0  # done once


async def test_take_down_without_credentials_is_an_error(
        session: AsyncSession, session_factory: async_sessionmaker[AsyncSession], settings: Settings) -> None:
    slugs = await seed(session, settings)
    await _mark_published(session_factory, slugs["suppressed"])
    with pytest.raises(cf.CloudflareError, match="1 published preview"):
        await cf.unpublish_removed(session_factory, settings)


async def test_deploy_errors_name_codes_not_secrets(session: AsyncSession,
                                                    session_factory: async_sessionmaker[AsyncSession],
                                                    settings: Settings) -> None:
    await seed(session, settings)

    def denied(request: httpx.Request) -> httpx.Response:
        errors = [{"code": 10000, "message": "Authentication error"}]
        return httpx.Response(403, json={"success": False, "errors": errors})

    async with httpx.AsyncClient(transport=httpx.MockTransport(denied)) as http:
        with pytest.raises(cf.CloudflareError) as info:
            await cf.deploy(session_factory, cf_settings(settings), cf.DeployOptions(), http=http)
    message = str(info.value)
    assert "HTTP 403" in message and "10000: Authentication error" in message
    assert TOKEN not in message and ACCOUNT not in message
    with pytest.raises(cf.CloudflareError, match="CLOUDFLARE_API_TOKEN"):
        await cf.deploy(session_factory, replace(settings, dry_run=False), cf.DeployOptions())
    with pytest.raises(cf.CloudflareError, match="zone"):
        await cf.deploy(session_factory, cf_settings(settings), cf.DeployOptions(hostname=HOST))
    with pytest.raises(ValueError, match="public host name"):
        await cf.deploy(session_factory, cf_settings(settings), cf.DeployOptions(hostname="localhost"))


def _prepare_db(settings: Settings) -> dict[str, Any]:
    async def prepare() -> dict[str, Any]:
        from wse.app import db

        engine = db.create_engine_for(settings)
        await db.init_models(engine)
        try:
            async with db.session_factory(engine=engine)() as s:
                return await seed(s, settings)
        finally:
            await engine.dispose()

    return asyncio.run(prepare())


def test_main_dry_run_prints_aggregates_only(settings: Settings) -> None:
    slugs = _prepare_db(settings)
    lines: list[str] = []
    assert cf.main(["--dry-run"], out=lines.append) == 0
    output = "\n".join(lines)
    summary = json.loads(output)
    assert summary["previews"] == 2 and summary["dry_run"] is True
    for slug in slugs.values():
        assert slug not in output
    assert "Example Plumbing" not in output


def test_main_without_flag_honours_dry_run_setting(settings: Settings, monkeypatch: pytest.MonkeyPatch) -> None:
    """Regression: `deploy_preview_cf.py --hostname ...` with credentials but DRY_RUN unset publishes nothing."""
    _prepare_db(settings)
    monkeypatch.setenv("CLOUDFLARE_API_TOKEN", TOKEN)
    monkeypatch.setenv("CLOUDFLARE_ACCOUNT_ID", ACCOUNT)
    lines: list[str] = []

    async def run() -> int:
        async with httpx.AsyncClient(transport=httpx.MockTransport(refuse_network)) as http:
            return await asyncio.to_thread(cf.main, ["--hostname", HOST, "--zone-name", ZONE], http=http,
                                           out=lines.append)

    assert asyncio.run(run()) == 0
    summary = json.loads("\n".join(lines))
    assert summary["dry_run"] is True and summary["dry_run_reasons"] == ["DRY_RUN=true"]
    assert TOKEN not in "\n".join(lines)


def test_script_entry_point_help() -> None:
    result = subprocess.run([sys.executable, str(REPO / "scripts" / "deploy_preview_cf.py"), "--help"],
                            capture_output=True, text=True, timeout=60, cwd=REPO, check=False)
    assert result.returncode == 0, result.stderr
    assert "--dry-run" in result.stdout and "--hostname" in result.stdout


# ------------------------------------------------------------------------------------------- worker

WORKER_HARNESS = r"""
import worker, { route, SECURITY_HEADERS } from './worker.mjs';
const store = new Map([['acme-1/index.html', '<!doctype html><p>acme</p>'], ['acme-1/contact/index.html', 'c']]);
const env = { PREVIEWS: { async get(key, opts) { return store.has(key) ? store.get(key) : null; } } };
const cases = [['GET', '/acme-1/'], ['GET', '/acme-1'], ['GET', '/acme-1/?x=1'], ['GET', '/acme-1/contact/'],
  ['HEAD', '/acme-1/'], ['GET', '/'], ['GET', '/robots.txt'], ['GET', '/missing-2/'], ['GET', '/acme-1/../x/'],
  ['GET', '/acme-1/%2e%2e/secret.html'], ['GET', '/Acme-1/'], ['POST', '/acme-1/'], ['GET', '/acme-1/index.php']];
const out = [];
for (const [method, path] of cases) {
  const res = await worker.fetch(new Request('https://preview.example.test' + path, { method }), env);
  out.push({ method, path, status: res.status, headers: Object.fromEntries(res.headers), body: await res.text() });
}
console.log(JSON.stringify({ out, route: route('/a/b/'), headers: SECURITY_HEADERS }));
"""


@pytest.mark.skipif(shutil.which("node") is None, reason="node is not installed")
def test_worker_routes_and_headers(tmp_path: Path) -> None:
    shutil.copyfile(REPO / "cf-worker" / "worker.js", tmp_path / "worker.mjs")
    (tmp_path / "harness.mjs").write_text(WORKER_HARNESS, encoding="utf-8")
    result = subprocess.run(["node", str(tmp_path / "harness.mjs")], capture_output=True, text=True, timeout=60,
                            check=False)
    assert result.returncode == 0, result.stderr
    data = json.loads(result.stdout)
    res: dict[tuple[str, str], dict[str, Any]] = {(r["method"], r["path"]): r for r in data["out"]}
    page = res[("GET", "/acme-1/")]
    assert page["status"] == 200 and page["body"] == "<!doctype html><p>acme</p>"
    assert page["headers"]["content-type"] == "text/html; charset=utf-8"
    assert page["headers"]["x-robots-tag"] == "noindex, nofollow, noarchive"
    assert "default-src 'none'" in page["headers"]["content-security-policy"]
    assert page["headers"]["referrer-policy"] == "no-referrer"
    assert page["headers"]["x-content-type-options"] == "nosniff"
    assert res[("GET", "/acme-1")]["status"] == 301 and res[("GET", "/acme-1")]["headers"]["location"] == "/acme-1/"
    assert res[("GET", "/acme-1/contact/")]["body"] == "c"
    assert res[("HEAD", "/acme-1/")]["status"] == 200 and res[("HEAD", "/acme-1/")]["body"] == ""
    # Regression: crawling stays allowed so crawlers can see the noindex on every page (a robots.txt
    # "Disallow: /" would hide it and let linked preview URLs be indexed as bare URLs).
    robots = res[("GET", "/robots.txt")]
    assert robots["status"] == 200 and robots["body"] == "User-agent: *\nAllow: /\n"
    assert "Disallow: /" not in robots["body"]
    for key in [("GET", "/"), ("GET", "/missing-2/"), ("GET", "/acme-1/../x/"), ("GET", "/acme-1/%2e%2e/secret.html"),
                ("GET", "/Acme-1/"), ("GET", "/acme-1/index.php")]:
        assert res[key]["status"] == 404, key
        assert res[key]["headers"]["x-robots-tag"].startswith("noindex")
    assert res[("POST", "/acme-1/")]["status"] == 405
    assert data["route"] == {"slug": "a", "key": "a/b/index.html"}



def test_a_preview_without_the_unofficial_label_is_never_published() -> None:
    """Regression: a preview built before the unofficial label could still be uploaded to the public host."""
    page = (f'<!doctype html><html><head><title>Example</title><link rel="canonical" href="https://{HOST}/ex/">'
            '</head><body><a href="https://claims.example.com/claim/ex">Claim</a></body></html>')
    export = cf.PreviewExport(preview_id="p", lead_id="l", slug="ex", version=1, files={"index.html": page})
    assert cf.publish_problem(export, HOST) == "old_label_rebuild_needed"
    labelled = cf.PreviewExport(preview_id="p", lead_id="l", slug="ex", version=1,
                                files={"index.html": page.replace("<title>", "<title>Unofficial preview: ")})
    assert cf.publish_problem(labelled, HOST) != "old_label_rebuild_needed"


# --- incremental publishing and retries (finalization) -------------------------------------------------------


def test_unchanged_files_are_not_rewritten_until_their_expiry_needs_renewing() -> None:
    exports = [cf.PreviewExport("p1", "l1", "a-slug", 3, {"index.html": "<p>a</p>", "contact/index.html": "c"})]
    entries = cf.kv_entries(exports)
    now = 1_000_000.0
    far, near = int(now + cf.PREVIEW_TTL_S * 0.9), int(now + cf.PREVIEW_TTL_S * 0.2)
    same = {"a-slug/index.html": (cf.content_hash("<p>a</p>"), far),
            "a-slug/contact/index.html": (cf.content_hash("c"), far)}
    assert cf.changed_entries(entries, same, now=now) == []  # nothing to write: no KV write spent
    edited = {**same, "a-slug/contact/index.html": (cf.content_hash("old"), far)}
    assert [e["key"] for e in cf.changed_entries(entries, edited, now=now)] == ["a-slug/contact/index.html"]
    expiring = {**same, "a-slug/index.html": (cf.content_hash("<p>a</p>"), near)}
    assert [e["key"] for e in cf.changed_entries(entries, expiring, now=now)] == ["a-slug/index.html"]
    assert len(cf.changed_entries(entries, {}, now=now)) == 2  # not stored yet (or stored before hashes)


async def test_key_states_read_hash_and_expiry_from_the_listing() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return ok([{"name": "s/index.html", "expiration": 1234, "metadata": {"version": 1, "sha256": "ab"}},
                   {"name": "s/old.html"}], result_info={"count": 2, "cursor": ""})

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http:
        client = cf.CloudflareClient(http, token=TOKEN, account_id=ACCOUNT)
        assert await client.key_states(NAMESPACE_ID) == {"s/index.html": ("ab", 1234), "s/old.html": (None, None)}


async def test_rate_limits_and_server_errors_are_retried_but_namespace_creation_is_not() -> None:
    answers = [httpx.Response(429, headers={"retry-after": "7"}), httpx.Response(503, json={}), ok([])]
    slept: list[float] = []

    async def sleep(seconds: float) -> None:
        slept.append(seconds)

    def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "POST":
            return httpx.Response(500, json={"success": False, "errors": [{"code": 10000, "message": "boom"}]})
        return answers.pop(0)

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http:
        client = cf.CloudflareClient(http, token=TOKEN, account_id=ACCOUNT, sleep=sleep)
        assert await client.find_namespace("wse-previews") is None  # third answer: success
        assert slept == [7.0, 2.0]  # Cloudflare's Retry-After, then the backoff
        with pytest.raises(cf.CloudflareError, match="HTTP 500"):
            await client.create_namespace("wse-previews")
    assert slept == [7.0, 2.0]  # the create was tried once: a lost answer may mean it exists


@pytest.mark.parametrize("problem", ["content_mismatch", "missing_noindex", "public_url_unavailable"])
async def test_unverified_public_preview_is_not_marked_published(
        session: AsyncSession, session_factory: async_sessionmaker[AsyncSession], settings: Settings,
        problem: str) -> None:
    slugs = await seed(session, settings)
    fake = FakeCloudflare()
    async def fetch(url: str, max_bytes: int) -> FetchResult:
        result = await fake.fetch_public(url, max_bytes)
        if f"/{slugs['good']}/" in url:
            if problem == "content_mismatch":
                result.body = b"old content"
            elif problem == "missing_noindex":
                result.headers.pop("x-robots-tag")
            else:
                result.status = 503
        return result

    async with httpx.AsyncClient(transport=httpx.MockTransport(fake)) as http:
        summary = await cf.deploy(session_factory, cf_settings(settings),
                                  cf.DeployOptions(hostname=HOST, zone_name=ZONE), http=http, fetch_public=fetch)
    assert summary["published_urls"] == 1
    assert summary["verification_complete"] is False
    assert summary["verification_failures"] == {problem: 1}
    async with session_factory() as s:
        good = (await s.scalars(select(PreviewSite).where(PreviewSite.slug == slugs["good"]))).one()
        assert good.published_url is None
        assert good.qa_report[cf.EXPORT_NAMESPACE_KEY] == cf.DEFAULT_NAMESPACE
        # A failed verification can still mean bytes were uploaded. Suppression must remove them.
        s.add(Suppression(kind=SuppressionKind.LEAD, value=good.lead_id, reason="opt-out"))
        await s.commit()
    removal = FakeCloudflare(existing_namespace=True, existing_keys=(f"{slugs['good']}/index.html",))
    async with httpx.AsyncClient(transport=httpx.MockTransport(removal)) as http:
        assert await cf.unpublish_removed(session_factory, cf_settings(settings), http=http) == 1
        assert await cf.unpublish_removed(session_factory, cf_settings(settings), http=http) == 0
    assert any(r.url.path.endswith("/bulk/delete") for r in removal.requests)
