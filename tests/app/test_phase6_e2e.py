"""Phase 6 end to end through the HTTP API, fully offline.

A fake discovery adapter returns four fictional plumbers (deterministic fixtures, 555-01xx numbers, ``.invalid`` and
``.test`` domains); the Phase 3 verifier runs against a loopback web server through its test hook with a scripted
resolver and a mocked search API; previews use the deterministic copywriter. The flow: POST /api/campaigns ->
discovered -> verified (two without a website, one with a website, one closed) -> GET /preview/{slug} is 200 with the
claim bar -> POST pitch dry_run -> the email is SENT_DRY_RUN, the phone-only lead has a call task, and no outreach
provider was contacted (the app's provider HTTP client fails on any request).
"""
from __future__ import annotations

import asyncio
import dataclasses
from collections.abc import AsyncIterator
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import httpx
import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from api.main import create_app
from tests.app.test_phase3_support import FakeResolver, LocalWeb, business_page, make_client
from wse.app.discovery.base import AdapterResult, DiscoveryRequest, RawBusiness
from wse.app.models import ConversionEvent, ConversionKind, OutreachMessage
from wse.app.pipeline import PipelineDeps
from wse.app.settings import Settings
from wse.app.verify.search import SerperSearch

BBOX = "-97.80,30.20,-97.60,30.40"
NO_SITE_EMAIL = "Fixture Pipe Works"
NO_SITE_PHONE = "Sample Drain Co"
HAS_SITE = "Demo Plumbing"
CLOSED = "Closed Valve Plumbing"


def fixture_records() -> list[RawBusiness]:
    common: dict[str, Any] = {"source": "osm", "category": "plumber", "city": "Austin", "region": "TX",
                              "postcode": "78701", "country": "US", "operating_status": "open"}
    return [
        RawBusiness(source_id="node/9001", name=NO_SITE_EMAIL, street="100 Example Ave", lat=30.27, lon=-97.74,
                    phone="(512) 555-0101", email="office@fixturepipeworks.invalid", **common),
        RawBusiness(source_id="node/9002", name=NO_SITE_PHONE, street="200 Example Ave", lat=30.28, lon=-97.73,
                    phone="(512) 555-0102", **common),
        RawBusiness(source_id="node/9003", name=HAS_SITE, street="300 Example Ave", lat=30.29, lon=-97.72,
                    phone="(512) 555-0103", website="http://demoplumbing.test/", **common),
        RawBusiness(source_id="node/9004", name=CLOSED, street="400 Example Ave", lat=30.30, lon=-97.71,
                    phone="(512) 555-0104", **{**common, "operating_status": "permanently_closed"}),
    ]


@dataclass
class FixtureAdapter:
    """A discovery source that returns fixed records (no network)."""

    records: list[RawBusiness]
    name: str = "osm"
    calls: list[DiscoveryRequest] = field(default_factory=list)

    def enabled(self, settings: Settings) -> bool:
        return True

    async def discover(self, request: DiscoveryRequest) -> AdapterResult:
        self.calls.append(request)
        return AdapterResult(self.name, businesses=list(self.records), requests=1)


def directory_only_search() -> tuple[SerperSearch, httpx.AsyncClient]:
    """A search API (mocked transport) whose results are directory pages only: the absence check completes."""
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"organic": [{"title": "Yelp", "link": "https://www.yelp.com/biz/fixture"}]})

    api = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    return SerperSearch("serper-fixture-key", client=api), api


class ProviderTrap:
    """An outbound HTTP client for the app that records and refuses every request (proves nothing was contacted)."""

    def __init__(self) -> None:
        self.requests: list[str] = []
        self.client = httpx.AsyncClient(transport=httpx.MockTransport(self._refuse))

    def _refuse(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request.url.host)
        raise httpx.ConnectError("provider contact is not allowed in this test", request=request)


@pytest.fixture
async def web() -> AsyncIterator[LocalWeb]:
    server = LocalWeb()
    server.page("demoplumbing.test", business_page(HAS_SITE, phone="(512) 555-0103", city="Austin"))
    await server.start()
    yield server
    await server.stop()


async def wait_for(client: httpx.AsyncClient, campaign_id: str, status: str, timeout_s: float = 60.0
                   ) -> dict[str, Any]:
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout_s
    while True:
        response = await client.get(f"/api/campaigns/{campaign_id}")
        assert response.status_code == 200
        body: dict[str, Any] = response.json()
        if body["status"] == status:
            return body
        assert body["status"] not in ("FAILED", "CANCELLED"), body.get("error")
        assert loop.time() < deadline, f"campaign still {body['status']}: {body['funnel']}"
        await asyncio.sleep(0.05)


PNG = b"\x89PNG\r\n\x1a\nfixture-screenshot"


def _write_shots(folder: Path) -> tuple[Path, Path]:
    folder.mkdir(parents=True, exist_ok=True)
    shots = (folder / "shot-desktop.png", folder / "shot-mobile.png")
    for shot in shots:
        shot.write_bytes(PNG)
    return shots


async def fixture_screenshots(html: str, folder: Path) -> tuple[Path, Path]:
    """Stands in for the headless-browser capture (writes two small PNG files)."""
    return await asyncio.to_thread(_write_shots, folder)


async def test_campaign_to_dry_run_pitch_over_http(settings: Settings,
                                                   session_factory: async_sessionmaker[AsyncSession],
                                                   web: LocalWeb, tmp_path: Path) -> None:
    # Outreach providers are configured, so a dry run that reached for them would hit the trap.
    live_providers = dataclasses.replace(
        settings, resend_api_key="re_fixture_not_real", smtp_host="smtp.fixture.invalid",
        twilio_account_sid="AC" + "0" * 32, twilio_auth_token="fixture-token", twilio_from_number="+15125550100")
    trap = ProviderTrap()
    search, search_api = directory_only_search()
    adapter = FixtureAdapter(fixture_records())
    async with search_api, make_client(live_providers, web, FakeResolver()) as verifier:
        deps = PipelineDeps(adapters=[adapter], verify_client=verifier, search=search, domain_index=None,
                            screenshots=fixture_screenshots, screenshot_root=tmp_path)
        app = create_app(live_providers, session_factory=session_factory, pipeline_deps=deps, http=trap.client,
                         background=False, data_dir=tmp_path)
        async with app.router.lifespan_context(app):
            transport = httpx.ASGITransport(app=app, client=("127.0.0.1", 50123))
            async with httpx.AsyncClient(transport=transport, base_url="http://127.0.0.1:8000") as client:
                created = await client.post("/api/campaigns", json={
                    "region": BBOX, "profession": "Plumbers", "limits": {"max_leads": 10}})
                assert created.status_code == 201, created.text
                campaign = created.json()
                assert campaign["profession"] == "plumber" and campaign["status"] in ("CREATED", "RUNNING", "COMPLETED")
                assert campaign["bbox"] == [-97.8, 30.2, -97.6, 30.4] and campaign["dry_run"] is True

                done = await wait_for(client, campaign["id"], "COMPLETED")
                assert len(adapter.calls) == 1
                assert done["funnel"]["outreach_queued"] == 2 and done["funnel"]["disqualified"] == 2
                assert done["stages"] == {"discovered": 4, "active_no_site": 2, "preview_built": 2, "pitched": 0}
                assert done["disqualified_by_reason"] == {"CLOSED_PERMANENTLY": 1, "HAS_WEBSITE": 1}
                assert done["messages"]["queued"] == 1 and done["messages"]["call_tasks"] == 1
                assert done["sources"]["osm"] == {"status": "ok", "found": 4, "requests": 1, "cost_usd": 0.0}
                assert done["cost_usd"] > 0  # the mocked search calls are priced like Serper's

                leads = {lead["name"]: lead for lead in done["leads"]["items"]}
                assert leads[HAS_SITE]["reason_code"] == "HAS_WEBSITE" and leads[HAS_SITE]["preview_url"] is None
                assert leads[CLOSED]["state"] == "DISQUALIFIED"
                emailable = leads[NO_SITE_EMAIL]
                assert emailable["website_status"] == "NO_SITE" and emailable["state"] == "OUTREACH_QUEUED"
                assert emailable["preview_url"] == f"http://localhost:8000/preview/{emailable['slug']}/"

                page = await client.get(f"/preview/{emailable['slug']}")
                assert page.status_code == 200
                assert "Claim this website" in page.text
                assert f"/claim/{emailable['slug']}" in page.text
                assert "default-src 'none'" in page.headers["content-security-policy"]
                assert page.headers["x-robots-tag"].startswith("noindex")
                shot = await client.get(f"/preview/{emailable['slug']}/screenshot-desktop.png")
                assert shot.status_code == 200 and shot.content == PNG and shot.headers["content-type"] == "image/png"

                pitch = await client.post(f"/api/campaigns/{campaign['id']}/pitch",
                                          json={"mode": "dry_run", "approve": True})
                assert pitch.status_code == 200, pitch.text
                assert pitch.json() == {"mode": "dry_run", "queued": 0, "approved": 1, "sent": 0, "sent_dry_run": 1,
                                        "call_tasks": 1, "held": {}}

                listed = (await client.get(f"/api/campaigns/{campaign['id']}/messages")).json()
                by_channel = {m["channel"]: m for m in listed["items"]}
                assert listed["total"] == 2
                assert by_channel["email"]["status"] == "SENT_DRY_RUN" and by_channel["email"]["provider"] == "dry_run"
                assert by_channel["email"]["lead_name"] == NO_SITE_EMAIL
                # The pitch carries the preview link and a screenshot the API serves.
                shot_url = f"http://localhost:8000/preview/{emailable['slug']}/screenshot-desktop.png"
                assert shot_url in by_channel["email"]["body"]
                assert f"/preview/{emailable['slug']}" in by_channel["email"]["body"]
                call = by_channel["call"]
                assert call["status"] == "QUEUED" and call["to_address"] == "+15125550102"
                assert "/preview/" in call["body"] and NO_SITE_PHONE in call["body"]

                after = (await client.get(f"/api/campaigns/{campaign['id']}")).json()
                assert after["funnel"]["pitched"] == 1 and after["stages"]["pitched"] == 1
                assert after["messages"]["sent_dry_run"] == 1 and after["messages"]["queued"] == 0

                detail = (await client.get(f"/api/leads/{emailable['id']}")).json()
                moves = [(t["from_state"], t["to_state"], t["reason_code"]) for t in detail["transitions"]]
                assert moves[0] == (None, "DISCOVERED", "DISCOVERED")
                assert moves[-1] == ("OUTREACH_QUEUED", "PITCHED", "SENT_DRY_RUN")
                assert detail["previews"][0]["qa_passed"] is True
                assert detail["previews"][0]["screenshot_desktop_url"] == shot_url
                assert detail["previews"][0]["screenshot_mobile_url"].endswith("/screenshot-mobile.png")
                assert any(e["kind"] == "search_query" and e["outcome"] == "ok" for e in detail["evidence"])

                opened = await client.get(f"/claim/{emailable['slug']}")  # opening the link changes nothing
                assert opened.status_code == 200 and "Online checkout is not available" in opened.text
                claim = await client.post(f"/claim/{emailable['slug']}")  # the button records the claim
                assert claim.status_code == 200 and "Claim this website" in claim.text

                stream = await client.get(f"/api/campaigns/{campaign['id']}/events")
                assert stream.status_code == 200 and stream.text.count("event: snapshot") == 1
    await trap.client.aclose()
    assert trap.requests == []  # no outreach, payment or LLM provider was contacted
    async with session_factory() as session:
        sent = (await session.scalars(select(OutreachMessage).where(OutreachMessage.channel == "email"))).one()
        assert sent.dry_run is True and sent.provider == "dry_run"
        events = list(await session.scalars(select(ConversionEvent.kind)))
        assert events == [ConversionKind.CHECKOUT_STARTED]
