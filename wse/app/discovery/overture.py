"""Overture Maps Places adapter.

Reads the release's places GeoParquet on S3 for the campaign bbox through the ``overturemaps`` package
(a pyarrow dataset restricted by the release's STAC index, so only intersecting files and row groups are
fetched; the engine's :func:`wse.sources.overture.live_rows` uses the same reader). The profession's
categories are filtered vectorised in Arrow and only matching rows are converted to Python. DuckDB is not
used for the S3 read: its httpfs extension is not installed here and installing it downloads a native
binary at run time, while this path needs nothing beyond the pinned packages.

* Releases: https://stac.overturemaps.org/catalog.json (``latest`` plus one ``child`` link per release;
  see https://docs.overturemaps.org/getting-data/). A configured release that has been retired falls back
  to ``latest`` and the report says so.
* Schema: https://docs.overturemaps.org/schema/reference/places/place/ ; ``taxonomy`` and
  ``basic_category`` (``categories`` was removed in September 2026, still read if a release has it):
  https://docs.overturemaps.org/guides/places/
* Licence: CDLA Permissive 2.0 / ODbL per source, https://docs.overturemaps.org/attribution/
"""
from __future__ import annotations

import asyncio
import importlib
import importlib.util
import time
from collections import Counter
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any
from urllib.parse import urlparse

import httpx

from wse import config
from wse.sources.overture import COLUMNS as ENGINE_COLUMNS
from wse.sources.overture import point

from ..settings import Settings
from ..taxonomy import OvertureMatch, ProfessionSources
from .area_cache import AreaCache, TradeFilter
from .base import (
    OPEN,
    PERMANENTLY_CLOSED,
    TEMPORARILY_CLOSED,
    AdapterResult,
    Bbox,
    DiscoveryRequest,
    RawBusiness,
    SourceUnavailable,
    clean_text,
    client_scope,
    first_email,
    normalize_phone,
    split_web,
)

SOURCE = "overture"
STAC_CATALOG_URL = "https://stac.overturemaps.org/catalog.json"
#: Columns read from the release (the engine's list plus the legacy ``categories`` when a release has it).
COLUMNS: tuple[str, ...] = (*ENGINE_COLUMNS, "categories")
REQUIRED_COLUMNS = frozenset({"id", "geometry", "names"})
_STATUS = {"open": OPEN, "permanently_closed": PERMANENTLY_CLOSED, "temporarily_closed": TEMPORARILY_CLOSED,
           "closed": PERMANENTLY_CLOSED}

#: ``reader_factory(bbox, release)`` returns a pyarrow RecordBatchReader of place rows for the bbox.
ReaderFactory = Callable[[Bbox, str], Any]


def default_reader(bbox: Bbox, release: str) -> Any:
    """Bbox-filtered place reader from the ``overturemaps`` package (pyarrow + anonymous S3)."""
    core: Any = importlib.import_module("overturemaps.core")
    reader = core.record_batch_reader("place", bbox=bbox, release=release, stac=True,
                                      connect_timeout=15, request_timeout=90)
    if reader is None:
        raise SourceUnavailable("Overture returned no reader")
    return reader


@dataclass(slots=True)
class ScanResult:
    rows: list[dict[str, Any]] = field(default_factory=list)
    scanned: int = 0


def _indices_scalar(pc: Any, array: Any, value_set: Any) -> set[int]:
    mask = pc.fill_null(pc.is_in(array, value_set=value_set), False)
    return set(pc.indices_nonzero(mask).to_pylist())


def _indices_list(pc: Any, list_array: Any, value_set: Any) -> set[int]:
    flat = pc.list_flatten(list_array)
    if len(flat) == 0:
        return set()
    parents = pc.list_parent_indices(list_array)
    hit = pc.fill_null(pc.is_in(flat, value_set=value_set), False)
    return set(pc.filter(parents, hit).to_pylist())


def _candidate_indices(pa: Any, pc: Any, batch: Any, names: set[str],
                       sources: ProfessionSources | TradeFilter) -> list[int]:
    """Rows whose category fields can match (a superset check; :meth:`ProfessionSources.match_overture` decides)."""
    exact = pa.array(sorted(sources.overture_categories), type=pa.string())
    hits: set[int] = set()
    if "taxonomy" in names:
        taxonomy = batch.column("taxonomy")
        hits |= _indices_scalar(pc, pc.struct_field(taxonomy, "primary"), exact)
        hits |= _indices_list(pc, pc.struct_field(taxonomy, "alternates"), exact)
        if sources.overture_roots:
            roots = pa.array(sorted(sources.overture_roots), type=pa.string())
            hits |= _indices_list(pc, pc.struct_field(taxonomy, "hierarchy"), roots)
    if "basic_category" in names and sources.overture_basic:
        basic = pa.array(sorted(sources.overture_basic), type=pa.string())
        hits |= _indices_scalar(pc, batch.column("basic_category"), basic)
    if "categories" in names:  # releases before September 2026
        legacy = batch.column("categories")
        hits |= _indices_scalar(pc, pc.struct_field(legacy, "primary"), exact)
        hits |= _indices_list(pc, pc.struct_field(legacy, "alternate"), exact)
    return sorted(hits)


def scan_places(bbox: Bbox, release: str, sources: ProfessionSources,
                reader_factory: ReaderFactory = default_reader) -> ScanResult:
    """Read the bbox and return the rows that may match the profession (blocking; run in a thread)."""
    pa: Any = importlib.import_module("pyarrow")
    pc: Any = importlib.import_module("pyarrow.compute")
    reader = reader_factory(bbox, release)
    result = ScanResult()
    try:
        names = set(reader.schema.names)
        missing = REQUIRED_COLUMNS - names
        if missing or not names & {"taxonomy", "basic_category", "categories"}:
            raise SourceUnavailable("Overture schema mismatch: missing " + ", ".join(sorted(missing) or ["categories"]))
        columns = [c for c in COLUMNS if c in names]
        for batch in reader:
            result.scanned += batch.num_rows
            indices = _candidate_indices(pa, pc, batch, names, sources)
            if indices:
                taken = batch.select(columns).take(pa.array(indices, type=pa.int64()))
                result.rows.extend(taken.to_pylist())
    finally:
        close = getattr(reader, "close", None)
        if callable(close):
            close()
    return result


def match_row(row: Mapping[str, Any], sources: ProfessionSources) -> OvertureMatch | None:
    taxonomy = row.get("taxonomy") or {}
    legacy = row.get("categories") or {}
    match = sources.match_overture(primary=taxonomy.get("primary"), alternates=taxonomy.get("alternates"),
                                   hierarchy=taxonomy.get("hierarchy"), basic_category=row.get("basic_category"))
    if match is None and legacy:
        match = sources.match_overture(primary=legacy.get("primary"), alternates=legacy.get("alternate"))
    return match


def _strings(values: Any) -> list[str]:
    return [v for v in values or () if isinstance(v, str) and v.strip()]


def _address(addresses: Sequence[Mapping[str, Any]] | None) -> Mapping[str, Any]:
    usable = [a for a in addresses or () if isinstance(a, Mapping)]
    return next((a for a in usable if (a.get("country") or "").upper() == "US"), usable[0] if usable else {})


def row_to_raw(row: Mapping[str, Any], release: str, match: OvertureMatch) -> RawBusiness | None:
    """One Overture row -> RawBusiness (None without an id or a name)."""
    names = row.get("names") or {}
    name = clean_text(names.get("primary"))
    row_id = row.get("id")
    if not name or not row_id:
        return None
    geometry = row.get("geometry")
    lat, lon = point(bytes(geometry)) if isinstance(geometry, (bytes, bytearray)) else (None, None)
    if lat is None:
        box = row.get("bbox") or {}
        if all(isinstance(box.get(k), (int, float)) for k in ("xmin", "xmax", "ymin", "ymax")):
            lat = (float(box["ymin"]) + float(box["ymax"])) / 2
            lon = (float(box["xmin"]) + float(box["xmax"])) / 2
    address = _address(row.get("addresses"))
    region = clean_text(address.get("region"), 200)
    if region and region.upper().startswith("US-"):
        region = region[3:]
    website, socials = split_web([*_strings(row.get("websites")), *_strings(row.get("socials"))])
    phones = _strings(row.get("phones"))
    brand = row.get("brand") or {}
    brand_name = clean_text((brand.get("names") or {}).get("primary"))
    taxonomy = row.get("taxonomy") or {}
    datasets = sorted({str(s.get("dataset")) for s in row.get("sources") or () if isinstance(s, Mapping)
                       and s.get("dataset")})
    raw_status = row.get("operating_status")
    confidence = row.get("confidence")
    provenance: dict[str, Any] = {
        "release": release, "datasets": datasets, "match_via": match.via,
        "taxonomy_primary": taxonomy.get("primary"), "basic_category": row.get("basic_category"),
        "raw_status": raw_status,
    }
    if match.generic_only:
        provenance["generic_category"] = True
    if brand_name or brand.get("wikidata"):
        provenance["brand"] = brand_name
        provenance["brand_wikidata"] = brand.get("wikidata")
    return RawBusiness(
        source=SOURCE, source_id=str(row_id), name=name, category=match.category,
        street=clean_text(address.get("freeform")), city=clean_text(address.get("locality"), 200),
        region=region, postcode=clean_text(address.get("postcode"), 32),
        country=clean_text(address.get("country"), 8),
        lat=lat, lon=lon, phone=normalize_phone(phones[0]) if phones else None,
        email=first_email(_strings(row.get("emails"))), website=website, socials=socials,
        operating_status=_STATUS.get(str(raw_status)) if raw_status else None,
        confidence=float(confidence) if isinstance(confidence, (int, float)) else None,
        provenance=provenance,
    )


def convert_rows(rows: Iterable[Mapping[str, Any]], release: str, sources: ProfessionSources
                 ) -> tuple[list[RawBusiness], Counter[str]]:
    out: list[RawBusiness] = []
    skipped: Counter[str] = Counter()
    seen: set[str] = set()
    for row in rows:
        match = match_row(row, sources)
        if match is None:
            skipped["category_mismatch"] += 1
            continue
        raw = row_to_raw(row, release, match)
        if raw is None:
            skipped["missing_identity"] += 1
            continue
        if match.generic_only and not sources.name_corroborates(raw.name):
            skipped["generic_unconfirmed"] += 1
            continue
        if raw.source_id in seen:
            skipped["duplicate_id"] += 1
            continue
        seen.add(raw.source_id)
        out.append(raw)
    return out, skipped


def releases_from_catalog(catalog: Any) -> tuple[list[str], str | None]:
    """(release ids, latest) from the STAC root catalog."""
    if not isinstance(catalog, Mapping):
        return [], None
    releases: list[str] = []
    for link in catalog.get("links") or ():
        if isinstance(link, Mapping) and link.get("rel") == "child":
            parts = [p for p in urlparse(str(link.get("href") or "")).path.split("/") if p and p != "."]
            if parts:
                releases.append(parts[0])
    latest = catalog.get("latest")
    return releases, str(latest) if latest else None


async def resolve_release(settings: Settings, *, client: httpx.AsyncClient | None = None
                          ) -> tuple[str, dict[str, Any]]:
    """(release to read, notes). Falls back to the latest release when the configured one is gone; when
    the catalog cannot be read the configured release is used unverified."""
    configured = settings.overture_release
    try:
        async with client_scope(client, settings.http_timeout_s) as http:
            response = await http.get(STAC_CATALOG_URL, headers={"User-Agent": settings.nominatim_user_agent},
                                      timeout=settings.http_timeout_s)
        response.raise_for_status()
        releases, latest = releases_from_catalog(response.json())
    except (httpx.HTTPError, ValueError) as exc:
        return configured, {"release_verified": False, "release_check_error": type(exc).__name__}
    if configured in releases:
        return configured, {"release_verified": True, "latest_release": latest}
    if latest:
        return latest, {"release_verified": True, "release_fallback_from": configured}
    raise SourceUnavailable(f"Overture release {configured} is not listed and the catalog names no latest release",
                            requests=1)


class OvertureAdapter:
    """Overture Places for the bbox and the profession's categories (no key needed)."""

    name = SOURCE

    def __init__(self, *, client: httpx.AsyncClient | None = None, reader_factory: ReaderFactory | None = None,
                 verify_release: bool = True) -> None:
        self._client = client
        self._reader_factory = reader_factory
        self._verify_release = verify_release

    def enabled(self, settings: Settings) -> bool:
        if self._reader_factory is not None:
            return True
        return importlib.util.find_spec("overturemaps") is not None and importlib.util.find_spec("pyarrow") is not None

    async def discover(self, request: DiscoveryRequest) -> AdapterResult:
        settings = request.settings
        notes: dict[str, Any] = {}
        release = settings.overture_release
        if self._verify_release:
            release, notes = await resolve_release(settings, client=self._client)
        requests = 1 if self._verify_release else 0  # the catalog request (S3 reads are not counted)
        started = time.monotonic()
        cache = AreaCache(config.data_dir() / "cache" / "overture", default_reader, COLUMNS, _candidate_indices)
        try:
            scan = await asyncio.to_thread(scan_places, request.bbox, release, request.profession,
                                           self._reader_factory or cache)
        except SourceUnavailable as exc:  # report the catalog request made before the read failed
            raise SourceUnavailable(str(exc), requests=exc.requests + requests, cost_usd=exc.cost_usd) from None
        except Exception as exc:
            first = str(exc).splitlines()[0] if str(exc) else ""
            raise SourceUnavailable(f"Overture read failed: {type(exc).__name__}: {first}"[:300],
                                    requests=requests) from exc
        businesses, skipped = convert_rows(scan.rows, release, request.profession)
        notes.update({"release": release, "rows_scanned": scan.scanned, "rows_matched": len(scan.rows),
                      "scan_s": round(time.monotonic() - started, 2)})
        if self._reader_factory is None:
            notes["area_cache"] = cache.state  # "hit": the rows of an earlier campaign in this area were used again
        return AdapterResult(source=SOURCE, businesses=businesses, requests=requests, skipped=skipped, notes=notes)


__all__ = ["COLUMNS", "OvertureAdapter", "STAC_CATALOG_URL", "ScanResult", "convert_rows", "default_reader",
           "match_row", "releases_from_catalog", "resolve_release", "row_to_raw", "scan_places"]
