"""Importing the legacy evidence engine's verified leads into a campaign (wse.app.discovery.imported)."""
from __future__ import annotations

import json
import sqlite3
from pathlib import Path

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from wse.app.discovery import run_discovery
from wse.app.discovery.base import DiscoveryRequest, SourceUnavailable
from wse.app.discovery.imported import FORMAT_VERSION, ImportFileAdapter, export_legacy, import_path
from wse.app.models import BusinessLead
from wse.app.settings import Settings
from wse.app.taxonomy import sources_for

from .factories import make_campaign

BBOX = (-83.10, 39.90, -82.90, 40.10)


def _legacy_store(path: Path) -> Path:
    con = sqlite3.connect(path)
    con.executescript("""
        create table businesses (id text, source text, source_id text, name text, category text, trade text,
            street text, city text, region text, postcode text, lat real, lon real, phone text, email text,
            listed_websites text, listed_socials text, operating_status text, market text);
        create table opportunities (business_id text, qualified int, verified int);
        create table resolutions (business_id text, website_state text, website text, resolved_at text);
    """)
    site = '["https://example-plumbing.invalid"]'
    rows = [("b1", "plumbing", 1, 1, "verified_website_poor", site, "a@example.invalid"),
            ("b2", "pool_service", 1, 1, "probable_no_website", "[]", None),
            ("b3", "plumbing", 1, 0, "probable_no_website", "[]", None)]
    for bid, trade, qualified, verified, state, sites, email in rows:
        con.execute("insert into businesses values (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                    (bid, "overture", f"ov-{bid}", f"Example {bid}", trade, trade, "1 Main St", "Columbus", "OH",
                     "43215", 40.0, -83.0, "+16145550100", email, sites, "[]", "open", "columbus"))
        con.execute("insert into opportunities values (?,?,?)", (bid, qualified, verified))
        con.execute("insert into resolutions values (?,?,?,?)", (bid, state, None, "2026-11-29T14:25:30Z"))
    con.commit()
    con.close()
    return path


def _write(data_dir: Path, records: list[dict[str, object]], name: str = "pilot.json") -> None:
    folder = data_dir / "imports"
    folder.mkdir(parents=True, exist_ok=True)
    (folder / name).write_text(json.dumps({"format": FORMAT_VERSION, "records": records}), encoding="utf-8")


def _record(source_id: str, profession: str = "plumber", lat: float = 40.0, **over: object) -> dict[str, object]:
    return {"source": "overture", "source_id": source_id, "name": f"Example Plumbing {source_id}",
            "profession": profession, "city": "Columbus", "region": "OH", "country": "US", "lat": lat, "lon": -83.0,
            "phone": "+16145550100", "email": None, "website": None, "socials": [],
            "legacy": {"website_state": "probable_no_website"}, **over}


def test_export_keeps_verified_qualified_leads_of_known_trades(tmp_path: Path) -> None:
    store = _legacy_store(tmp_path / "wse.sqlite3")
    report = export_legacy(store, tmp_path / "out.json")
    assert report["records"] == 1 and report["with_email"] == 1 and report["skipped_trades"] == {"pool_service": 1}
    record = json.loads((tmp_path / "out.json").read_text(encoding="utf-8"))["records"][0]
    assert (record["source"], record["source_id"], record["profession"]) == ("overture", "ov-b1", "plumber")
    assert record["website"] == "https://example-plumbing.invalid"
    assert record["legacy"]["website_state"] == "verified_website_poor"


@pytest.mark.parametrize("name", ["../app.sqlite3", "sub/x.json", "x.txt", ".hidden.json", ""])
def test_import_file_must_be_a_json_name_in_the_imports_folder(name: str, tmp_path: Path) -> None:
    with pytest.raises(ValueError):
        import_path(name, tmp_path)


async def test_adapter_returns_only_the_campaigns_profession_inside_its_region(tmp_path: Path,
                                                                               settings: Settings) -> None:
    _write(tmp_path, [_record("1"), _record("2", profession="roofer"), _record("3", lat=45.0)])
    request = DiscoveryRequest(bbox=BBOX, profession=sources_for("plumber"), settings=settings,
                               limits={"import_file": "pilot.json"})
    result = await ImportFileAdapter(tmp_path).discover(request)
    assert [b.ref for b in result.businesses] == ["overture:1"]
    assert result.skipped["outside_region"] == 1
    assert result.businesses[0].provenance["legacy"] == {"website_state": "probable_no_website"}
    with pytest.raises(SourceUnavailable):
        await ImportFileAdapter(tmp_path).discover(DiscoveryRequest(
            bbox=BBOX, profession=sources_for("plumber"), settings=settings, limits={"import_file": "missing.json"}))


async def test_import_campaign_creates_fresh_leads_keyed_by_the_original_source(
        session: AsyncSession, settings: Settings, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """The imported business keeps its Overture id, so a later Overture campaign finds the same business; no other
    source runs and nothing is fetched."""
    monkeypatch.setenv("WSE_DATA_DIR", str(tmp_path))
    _write(tmp_path, [_record("1"), _record("2")])
    campaign = make_campaign(profession="plumber", limits={"sources": ["import"], "import_file": "pilot.json"})
    session.add(campaign)
    await session.commit()
    report = await run_discovery(session, campaign, settings)
    assert report.sources["import"].found == 2 and report.inserted == 2
    assert {name: s.status for name, s in report.sources.items() if name != "import"} == {
        "overture": "excluded", "osm": "excluded", "google": "excluded"}
    leads = (await session.scalars(select(BusinessLead).where(BusinessLead.campaign_id == campaign.id))).all()
    assert all("src:overture:1" in lead.provenance["keys"] or "src:overture:2" in lead.provenance["keys"]
               for lead in leads)
