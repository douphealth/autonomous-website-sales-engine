"""Region text -> bounding box, via Nominatim with a database cache.

Accepted input: free text ("Austin, TX", a county, a US ZIP code) or a literal
``min_lon,min_lat,max_lon,max_lat``.

Nominatim usage policy (https://operations.osmfoundation.org/policies/nominatim/), applied here:

* at most one request per second, enforced process-wide by :data:`NOMINATIM_LIMITER`;
* an identifying User-Agent (``settings.nominatim_user_agent``), never a library default;
* results cached in :class:`~wse.app.models.GeocodeCache` (30 days; "not found" for one day), so a
  repeated query never reaches the service again;
* the service URL is a setting (``NOMINATIM_URL``), so a self-hosted instance can replace it;
* attribution: data (c) OpenStreetMap contributors, ODbL 1.0 (:data:`ATTRIBUTION`).

Search API: https://nominatim.org/release-docs/latest/api/Search/ (``format=jsonv2``, ``limit``,
``countrycodes``, structured ``postalcode``). Output: https://nominatim.org/release-docs/latest/api/Output/
(``boundingbox`` is ``[min lat, max lat, min lon, max lon]`` as strings).

Postcodes: Nominatim has no postcode areas. A postcode result (``type``/``addresstype`` ``postcode``) is
a centroid with a search extent derived from its rank, not the postcode's area: a live query for the
US ZIP 78701 (2026-11-30) returned a box of 0.45 x 0.52 degrees (about 50 x 50 km) around a ZIP a few
km across. Such a result is turned into a box of ``postcode_radius_km`` (default
:data:`DEFAULT_POSTCODE_RADIUS_KM`) around the centroid, never larger than Nominatim's box. The cache
keeps Nominatim's answer, so another radius needs no new request.
"""
from __future__ import annotations

import asyncio
import math
import re
import threading
import time
import unicodedata
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any

import httpx
from sqlalchemy.ext.asyncio import AsyncSession

from .models import GeocodeCache, utcnow
from .settings import Settings

#: Largest region accepted without ``allow_large`` (square degrees; a large US county is about 1-2).
DEFAULT_MAX_AREA_SQ_DEG = 2.5
CACHE_TTL = timedelta(days=30)
NEGATIVE_CACHE_TTL = timedelta(days=1)
#: Guard: results smaller than this (degrees per side) are widened around their centre, so a degenerate
#: box (a single point) still covers a usable area. Postcodes are handled by the radius below.
MIN_SPAN_DEG = 0.02
#: Radius of the box built around a postcode centroid (a typical urban US ZIP is a few km across).
DEFAULT_POSTCODE_RADIUS_KM = 4.0
KM_PER_DEG_LAT = 111.32
ATTRIBUTION = "Data (c) OpenStreetMap contributors, ODbL 1.0"
SOURCE_LITERAL = "literal"
SOURCE_NOMINATIM = "nominatim"

Bbox = tuple[float, float, float, float]


class GeocodeError(ValueError):
    """The region text cannot be turned into a usable bounding box."""


class RegionNotFound(GeocodeError):
    """Nominatim has no result for the query."""


class RegionTooLarge(GeocodeError):
    """The region exceeds the configured maximum area."""

    def __init__(self, label: str, area_sq_deg: float, max_area_sq_deg: float) -> None:
        super().__init__(
            f"region {label!r} covers {area_sq_deg:.2f} square degrees, above the maximum of {max_area_sq_deg:g}; "
            "narrow the region (a city, county or ZIP code) or override with allow_large / "
            "campaign limit allow_large_region")
        self.area_sq_deg = area_sq_deg
        self.max_area_sq_deg = max_area_sq_deg


class GeocodeUnavailable(RuntimeError):
    """Transient failure (network error, HTTP 429 or 5xx): retry later. Nothing is cached."""


@dataclass(frozen=True, slots=True)
class Region:
    label: str
    min_lon: float
    min_lat: float
    max_lon: float
    max_lat: float
    source: str
    #: True when the result came from the GeocodeCache rather than a request.
    cached: bool = False

    @property
    def bbox(self) -> Bbox:
        """(min_lon, min_lat, max_lon, max_lat)"""
        return (self.min_lon, self.min_lat, self.max_lon, self.max_lat)

    @property
    def area_sq_deg(self) -> float:
        return (self.max_lon - self.min_lon) * (self.max_lat - self.min_lat)


Sleep = Callable[[float], Awaitable[None]]


class MinIntervalLimiter:
    """Spaces calls at least ``interval_s`` apart across every task and thread of the process.

    Each caller reserves the next free slot under a thread lock (never held across an await) and then
    sleeps until it, so concurrent callers queue up one interval apart.
    """

    def __init__(self, interval_s: float, *, clock: Callable[[], float] = time.monotonic,
                 sleep: Sleep = asyncio.sleep) -> None:
        self.interval_s = interval_s
        self._clock = clock
        self._sleep = sleep
        self._lock = threading.Lock()
        self._next = float("-inf")

    async def wait(self) -> float:
        """Wait for this caller's slot; returns the seconds waited."""
        with self._lock:
            now = self._clock()
            slot = max(now, self._next)
            self._next = slot + self.interval_s
        delay = slot - now
        if delay > 0:
            await self._sleep(delay)
        return max(0.0, delay)


#: Process-wide Nominatim limiter: the public service allows at most one request per second.
NOMINATIM_LIMITER = MinIntervalLimiter(1.0)

_NUMBER = r"\s*(-?\d+(?:\.\d+)?)\s*"
_BBOX_RE = re.compile(rf"^{_NUMBER},{_NUMBER},{_NUMBER},{_NUMBER}$")
_US_ZIP_RE = re.compile(r"^\s*(\d{5})(?:-\d{4})?\s*$")


def normalize_query(text: str) -> str:
    """Cache key for free text: NFKC, case-folded, single spaces, ``", "`` between parts."""
    value = unicodedata.normalize("NFKC", text).casefold()
    value = re.sub(r"\s*,\s*", ", ", value)
    value = re.sub(r"\s+", " ", value).strip(" ,")
    return value[:480]


def parse_bbox(text: str) -> Bbox | None:
    """``"min_lon,min_lat,max_lon,max_lat"`` -> tuple; None when the text is not four numbers.

    Raises :class:`GeocodeError` for four numbers that do not form a valid box.
    """
    match = _BBOX_RE.match(text)
    if match is None:
        return None
    min_lon, min_lat, max_lon, max_lat = (float(g) for g in match.groups())
    validate_bbox((min_lon, min_lat, max_lon, max_lat))
    return (min_lon, min_lat, max_lon, max_lat)


def validate_bbox(bbox: Bbox) -> None:
    min_lon, min_lat, max_lon, max_lat = bbox
    if not (-180.0 <= min_lon < max_lon <= 180.0):
        raise GeocodeError(f"bbox longitudes must satisfy -180 <= min_lon < max_lon <= 180, got {min_lon}, {max_lon}")
    if not (-90.0 <= min_lat < max_lat <= 90.0):
        raise GeocodeError(f"bbox latitudes must satisfy -90 <= min_lat < max_lat <= 90, got {min_lat}, {max_lat}")


def check_area(region: Region, *, max_area_sq_deg: float = DEFAULT_MAX_AREA_SQ_DEG, allow_large: bool = False) -> None:
    """Raise :class:`RegionTooLarge` unless the region is within the maximum (or ``allow_large``)."""
    if not allow_large and region.area_sq_deg > max_area_sq_deg:
        raise RegionTooLarge(region.label, region.area_sq_deg, max_area_sq_deg)


def _widen(bbox: Bbox) -> Bbox:
    min_lon, min_lat, max_lon, max_lat = bbox
    if max_lon - min_lon < MIN_SPAN_DEG:
        centre = (min_lon + max_lon) / 2
        min_lon, max_lon = max(-180.0, centre - MIN_SPAN_DEG / 2), min(180.0, centre + MIN_SPAN_DEG / 2)
    if max_lat - min_lat < MIN_SPAN_DEG:
        centre = (min_lat + max_lat) / 2
        min_lat, max_lat = max(-90.0, centre - MIN_SPAN_DEG / 2), min(90.0, centre + MIN_SPAN_DEG / 2)
    return (min_lon, min_lat, max_lon, max_lat)


def _nominatim_params(text: str) -> tuple[str, dict[str, str]]:
    """(cache key, query parameters). A bare US ZIP code uses the structured ``postalcode`` form."""
    zip_match = _US_ZIP_RE.match(text)
    if zip_match:
        code = zip_match.group(1)
        return f"postalcode:{code}|us", {"postalcode": code, "countrycodes": "us", "format": "jsonv2", "limit": "1"}
    return normalize_query(text), {"q": text.strip(), "format": "jsonv2", "limit": "1"}


def is_postcode_result(result: Any) -> bool:
    return isinstance(result, dict) and "postcode" in (result.get("type"), result.get("addresstype"))


def _postcode_box(result: dict[str, Any], outer: Bbox, radius_km: float) -> Bbox:
    """``radius_km`` around the result's centroid, clipped to Nominatim's own box."""
    try:
        lat, lon = float(result["lat"]), float(result["lon"])
    except (KeyError, TypeError, ValueError):
        return outer
    d_lat = radius_km / KM_PER_DEG_LAT
    d_lon = radius_km / (KM_PER_DEG_LAT * max(math.cos(math.radians(lat)), 0.01))
    min_lon, min_lat, max_lon, max_lat = outer
    box = (max(min_lon, lon - d_lon, -180.0), max(min_lat, lat - d_lat, -90.0),
           min(max_lon, lon + d_lon, 180.0), min(max_lat, lat + d_lat, 90.0))
    return box if box[0] < box[2] and box[1] < box[3] else outer


def _region_from_result(result: Any, *, postcode_radius_km: float = DEFAULT_POSTCODE_RADIUS_KM) -> tuple[str, Bbox]:
    if not isinstance(result, dict):
        raise GeocodeError("unexpected Nominatim result")
    raw_box = result.get("boundingbox")
    if not isinstance(raw_box, list) or len(raw_box) != 4:
        raise GeocodeError("Nominatim result has no bounding box")
    try:
        south, north, west, east = (float(v) for v in raw_box)
    except (TypeError, ValueError):
        raise GeocodeError("Nominatim bounding box is not numeric") from None
    bbox: Bbox = (west, south, east, north)
    if is_postcode_result(result):
        bbox = _postcode_box(result, bbox, postcode_radius_km)
    bbox = _widen(bbox)
    validate_bbox(bbox)
    label = str(result.get("display_name") or "").strip() or "unnamed region"
    return label[:500], bbox


async def _cached(session: AsyncSession, key: str, now: datetime) -> GeocodeCache | None:
    row = await session.get(GeocodeCache, key)
    if row is None:
        return None
    ttl = CACHE_TTL if row.min_lon is not None else NEGATIVE_CACHE_TTL
    return row if row.fetched_at >= now - ttl else None


async def _store(session: AsyncSession, key: str, values: dict[str, Any]) -> None:
    row = await session.get(GeocodeCache, key)
    if row is None:
        session.add(GeocodeCache(query=key, **values))
    else:
        for name, value in values.items():
            setattr(row, name, value)
    await session.flush()


async def geocode(
    session: AsyncSession,
    settings: Settings,
    region_text: str,
    *,
    client: httpx.AsyncClient | None = None,
    max_area_sq_deg: float = DEFAULT_MAX_AREA_SQ_DEG,
    allow_large: bool = False,
    postcode_radius_km: float = DEFAULT_POSTCODE_RADIUS_KM,
    limiter: MinIntervalLimiter | None = None,
    now: datetime | None = None,
) -> Region:
    """Bounding box for ``region_text``.

    A literal ``min_lon,min_lat,max_lon,max_lat`` is used as given. Anything else goes to Nominatim
    ``/search`` (one result) unless a fresh :class:`GeocodeCache` row exists; the row is written (flushed,
    not committed: the caller commits) for hits and misses alike. A postcode result becomes a box of
    ``postcode_radius_km`` around its centroid (see the module docstring). Raises :class:`RegionNotFound`,
    :class:`RegionTooLarge` (above ``max_area_sq_deg`` unless ``allow_large``), :class:`GeocodeError`
    for bad input and :class:`GeocodeUnavailable` for transient failures.
    """
    text = (region_text or "").strip()
    if not text:
        raise GeocodeError("region text is empty")
    if not (isinstance(postcode_radius_km, (int, float)) and math.isfinite(postcode_radius_km)
            and postcode_radius_km > 0):
        raise GeocodeError(f"postcode_radius_km must be a positive number, got {postcode_radius_km!r}")
    literal = parse_bbox(text)
    if literal is not None:
        region = Region(f"bbox {text}", *literal, source=SOURCE_LITERAL)
        check_area(region, max_area_sq_deg=max_area_sq_deg, allow_large=allow_large)
        return region

    now = now or utcnow()
    key, params = _nominatim_params(text)
    row = await _cached(session, key, now)
    if row is not None:
        if row.min_lon is None or row.min_lat is None or row.max_lon is None or row.max_lat is None:
            raise RegionNotFound(f"no geocoding result for {text!r} (cached)")
        if is_postcode_result(row.raw):  # the box depends on the requested radius
            label, bbox = _region_from_result(row.raw, postcode_radius_km=postcode_radius_km)
            region = Region(row.label or label, *bbox, source=SOURCE_NOMINATIM, cached=True)
        else:
            region = Region(row.label or text, row.min_lon, row.min_lat, row.max_lon, row.max_lat,
                            source=SOURCE_NOMINATIM, cached=True)
        check_area(region, max_area_sq_deg=max_area_sq_deg, allow_large=allow_large)
        return region

    results = await _search(settings, params, client=client, limiter=limiter or NOMINATIM_LIMITER)
    if not results:
        await _store(session, key, {"label": None, "min_lon": None, "min_lat": None, "max_lon": None,
                                    "max_lat": None, "raw": {"results": []}, "fetched_at": now})
        raise RegionNotFound(f"no geocoding result for {text!r}")
    label, bbox = _region_from_result(results[0], postcode_radius_km=postcode_radius_km)
    await _store(session, key, {"label": label, "min_lon": bbox[0], "min_lat": bbox[1], "max_lon": bbox[2],
                                "max_lat": bbox[3], "raw": results[0], "fetched_at": now})
    region = Region(label, *bbox, source=SOURCE_NOMINATIM)
    check_area(region, max_area_sq_deg=max_area_sq_deg, allow_large=allow_large)
    return region


async def _search(settings: Settings, params: dict[str, str], *, client: httpx.AsyncClient | None,
                  limiter: MinIntervalLimiter) -> list[Any]:
    url = settings.nominatim_url + "/search"
    headers = {"User-Agent": settings.nominatim_user_agent, "Accept": "application/json"}
    await limiter.wait()
    try:
        if client is not None:
            response = await client.get(url, params=params, headers=headers, timeout=settings.http_timeout_s)
        else:
            async with httpx.AsyncClient(timeout=settings.http_timeout_s) as own:
                response = await own.get(url, params=params, headers=headers)
    except httpx.HTTPError as exc:
        raise GeocodeUnavailable(f"Nominatim request failed: {type(exc).__name__}") from None
    if response.status_code == 429 or response.status_code >= 500:
        raise GeocodeUnavailable(f"Nominatim HTTP {response.status_code}")
    if response.status_code != 200:
        raise GeocodeError(f"Nominatim HTTP {response.status_code}")
    try:
        data = response.json()
    except ValueError:
        raise GeocodeUnavailable("Nominatim returned invalid JSON") from None
    if not isinstance(data, list):
        raise GeocodeError("unexpected Nominatim response")
    return data


__all__ = [
    "ATTRIBUTION", "CACHE_TTL", "DEFAULT_MAX_AREA_SQ_DEG", "DEFAULT_POSTCODE_RADIUS_KM", "GeocodeError",
    "GeocodeUnavailable", "MinIntervalLimiter", "NEGATIVE_CACHE_TTL", "NOMINATIM_LIMITER", "Region", "RegionNotFound",
    "RegionTooLarge", "check_area", "geocode", "is_postcode_result", "normalize_query", "parse_bbox", "validate_bbox",
]
