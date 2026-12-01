"""Phase 2 Overture adapter, offline: an in-memory Arrow reader with the release's column layout stands in
for the S3 GeoParquet, and the STAC release catalog is served by httpx.MockTransport."""
from __future__ import annotations

import dataclasses
from typing import Any

import httpx
import pytest

from wse.app.discovery.base import OPEN, PERMANENTLY_CLOSED, TEMPORARILY_CLOSED, SourceUnavailable
from wse.app.discovery.overture import (
    STAC_CATALOG_URL,
    OvertureAdapter,
    convert_rows,
    releases_from_catalog,
    scan_places,
)
from wse.app.discovery.run import _run_adapter
from wse.app.settings import Settings
from wse.app.taxonomy import sources_for

from .test_phase2_support import BBOX, request_for, wkb_point

PLUMBER = sources_for("plumber")

pa = pytest.importorskip("pyarrow")
STR = pa.string()
NAMES = pa.struct([("primary", STR)])
TAXONOMY = pa.struct([("primary", STR), ("hierarchy", pa.list_(STR)), ("alternates", pa.list_(STR))])
ADDRESS = pa.struct([("freeform", STR), ("locality", STR), ("postcode", STR), ("region", STR), ("country", STR)])
SCHEMA = pa.schema([
    ("id", STR), ("geometry", pa.binary()), ("confidence", pa.float64()), ("websites", pa.list_(STR)),
    ("emails", pa.list_(STR)), ("socials", pa.list_(STR)), ("phones", pa.list_(STR)),
    ("brand", pa.struct([("wikidata", STR), ("names", NAMES)])), ("addresses", pa.list_(ADDRESS)),
    ("names", NAMES), ("sources", pa.list_(pa.struct([("dataset", STR), ("record_id", STR)]))),
    ("operating_status", STR), ("basic_category", STR), ("taxonomy", TAXONOMY),
])


def overture_row(i: int, primary: str | None, *, alternates: list[str] | None = None,
                 hierarchy: list[str] | None = None, basic: str | None = None, status: str | None = "open",
                 name: str | None = None, brand: str | None = None, **over: Any) -> dict[str, Any]:
    row: dict[str, Any] = {
        "id": f"ovt-{i}", "geometry": wkb_point(-83.0 + i / 1000, 39.95), "confidence": 0.9,
        "websites": [f"https://example-{i}.invalid"], "emails": [f"owner{i}@example-{i}.invalid"],
        "socials": ["https://www.facebook.com/example"], "phones": [f"+1 (614) 555-01{i:02d}"],
        "brand": {"wikidata": None, "names": {"primary": brand}} if brand else None,
        "addresses": [{"freeform": f"{i} Example St", "locality": "Exampleville", "postcode": "43215",
                       "region": "US-OH", "country": "US"}],
        "names": {"primary": name or f"Example Plumbing {i}"},
        "sources": [{"dataset": "meta", "record_id": str(i)}], "operating_status": status, "basic_category": basic,
        "taxonomy": {"primary": primary, "hierarchy": hierarchy or ([primary] if primary else []),
                     "alternates": alternates or []} if primary or alternates else None,
    }
    row.update(over)
    return row


ROWS = [
    overture_row(1, "plumbing"),
    overture_row(2, "hardware_store", alternates=["plumbing"]),
    overture_row(3, "backflow_service", hierarchy=["services_and_business", "home_service", "plumbing",
                                                   "backflow_service"], status="permanently_closed"),
    overture_row(4, "electrician"),
    overture_row(5, None, basic="home_service"),
    overture_row(6, "plumbing", status="temporarily_closed", brand="Example Brand"),
]


def table_reader(rows: list[dict[str, Any]], schema: Any = SCHEMA) -> Any:
    table = pa.Table.from_pylist(rows, schema=schema)
    return lambda bbox, release: table.to_reader(max_chunksize=2)


def test_scan_filters_categories_vectorised_across_batches() -> None:
    scan = scan_places(BBOX, "2026-11-18.0", PLUMBER, table_reader(ROWS))
    assert scan.scanned == 6
    assert sorted(r["id"] for r in scan.rows) == ["ovt-1", "ovt-2", "ovt-3", "ovt-6"]


def test_overture_rows_become_raw_businesses() -> None:
    scan = scan_places(BBOX, "2026-11-18.0", PLUMBER, table_reader(ROWS))
    found, skipped = convert_rows(scan.rows, "2026-11-18.0", PLUMBER)
    by_id = {b.source_id: b for b in found}
    one = by_id["ovt-1"]
    assert one.lat == pytest.approx(39.95) and one.lon == pytest.approx(-82.999)
    assert (one.street, one.city, one.region, one.postcode, one.country) == (
        "1 Example St", "Exampleville", "OH", "43215", "US")
    assert one.phone == "+16145550101" and one.email == "owner1@example-1.invalid"
    assert one.website == "https://example-1.invalid" and one.socials == ("https://www.facebook.com/example",)
    assert one.operating_status == OPEN and one.confidence == 0.9 and one.category == "plumbing"
    assert one.provenance["release"] == "2026-11-18.0" and one.provenance["datasets"] == ["meta"]
    assert by_id["ovt-2"].provenance["match_via"] == "alternate"
    assert by_id["ovt-3"].operating_status == PERMANENTLY_CLOSED
    assert by_id["ovt-6"].operating_status == TEMPORARILY_CLOSED
    assert by_id["ovt-6"].provenance["brand"] == "Example Brand"
    assert not skipped


def test_generic_category_needs_a_trade_word_in_the_name() -> None:
    gc = sources_for("general_contractor")
    rows = [overture_row(1, "contractor", name="Example Holdings"),
            overture_row(2, "contractor", name="Example Construction"),
            overture_row(3, "flooring_contractor", name="Example Floors",
                         hierarchy=["services_and_business", "home_service", "contractor", "flooring_contractor"])]
    scan = scan_places(BBOX, "r", gc, table_reader(rows))
    found, skipped = convert_rows(scan.rows, "r", gc)
    assert sorted(b.source_id for b in found) == ["ovt-2", "ovt-3"] and skipped["generic_unconfirmed"] == 1


def test_legacy_categories_column_is_supported() -> None:
    legacy_schema = pa.schema([("id", STR), ("geometry", pa.binary()), ("names", NAMES),
                               ("categories", pa.struct([("primary", STR), ("alternate", pa.list_(STR))]))])
    rows = [{"id": "a", "geometry": wkb_point(-83.0, 39.95), "names": {"primary": "Example Plumbing"},
             "categories": {"primary": "plumbing", "alternate": []}},
            {"id": "b", "geometry": wkb_point(-83.0, 39.95), "names": {"primary": "Example Bakery"},
             "categories": {"primary": "bakery", "alternate": ["plumbing"]}},
            {"id": "c", "geometry": wkb_point(-83.0, 39.95), "names": {"primary": "Example Bank"},
             "categories": {"primary": "bank", "alternate": []}}]
    scan = scan_places(BBOX, "old", PLUMBER, table_reader(rows, legacy_schema))
    found, _ = convert_rows(scan.rows, "old", PLUMBER)
    assert sorted(b.source_id for b in found) == ["a", "b"]


def test_schema_mismatch_is_reported() -> None:
    bad = pa.schema([("id", STR), ("names", NAMES)])
    with pytest.raises(SourceUnavailable, match="schema"):
        scan_places(BBOX, "r", PLUMBER, table_reader([], bad))


CATALOG = {"latest": "2026-11-18.0", "links": [
    {"rel": "root", "href": STAC_CATALOG_URL},
    {"rel": "child", "href": "https://stac.overturemaps.org/2026-10-21.0/catalog.json"},
    {"rel": "child", "href": "./2026-11-18.0/catalog.json", "latest": True}]}


def test_releases_from_catalog() -> None:
    assert releases_from_catalog(CATALOG) == (["2026-10-21.0", "2026-11-18.0"], "2026-11-18.0")
    assert releases_from_catalog([]) == ([], None)


@pytest.mark.parametrize(("configured", "status", "expected", "note"), [
    ("2026-10-21.0", 200, "2026-10-21.0", ("release_verified", True)),
    ("2025-01-01.0", 200, "2026-11-18.0", ("release_fallback_from", "2025-01-01.0")),
    ("2026-10-21.0", 503, "2026-10-21.0", ("release_verified", False)),
])
async def test_overture_adapter_checks_the_release(settings: Settings, configured: str, status: int, expected: str,
                                                   note: tuple[str, Any]) -> None:
    seen: list[str] = []
    table = pa.Table.from_pylist(ROWS, schema=SCHEMA)

    def reader(bbox: Any, release: str) -> Any:
        seen.append(release)
        assert bbox == BBOX
        return table.to_reader()

    def handler(request: httpx.Request) -> httpx.Response:
        assert str(request.url) == STAC_CATALOG_URL
        return httpx.Response(status, json=CATALOG)

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        adapter = OvertureAdapter(client=client, reader_factory=reader)
        assert adapter.enabled(settings)
        result = await adapter.discover(request_for(dataclasses.replace(settings, overture_release=configured)))
    assert seen == [expected] and result.notes["release"] == expected
    assert result.notes[note[0]] == note[1]
    assert result.notes["rows_scanned"] == 6 and len(result.businesses) == 4


@pytest.mark.parametrize("failure", ["unlisted-release", "schema-mismatch", "read-error"])
async def test_overture_failure_reports_the_catalog_request(settings: Settings, failure: str) -> None:
    # Regression: a failed Overture run reported requests=0 although the release catalog had been fetched.
    def reader(bbox: Any, release: str) -> Any:
        if failure == "read-error":
            raise OSError("S3 read timed out")
        return pa.Table.from_pylist([], schema=pa.schema([("id", STR), ("names", NAMES)])).to_reader()

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"links": []} if failure == "unlisted-release" else CATALOG)

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        adapter = OvertureAdapter(client=client, reader_factory=reader)
        with pytest.raises(SourceUnavailable) as info:
            await adapter.discover(request_for(dataclasses.replace(settings, overture_release="2026-11-18.0")))
        _, report = await _run_adapter(adapter, request_for(settings))
    assert info.value.requests == 1 and report.status == "error" and report.requests == 1
    assert {"unlisted-release": "not listed", "schema-mismatch": "schema", "read-error": "OSError"}[failure] in str(
        info.value)
