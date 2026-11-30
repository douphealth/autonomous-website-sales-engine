"""OpenStreetMap adapter over the Overpass API.

One Overpass QL query per run: every profession tag
(``nwr["craft"~"(^|;) *(plumber|plumbing) *(;|$)"]["name"]``) plus the same tags behind lifecycle prefixes
(``disused:craft=plumber``), so a business that OSM marks as no longer active can be disqualified even
when another source still lists it. The value regex matches one entry of a ``;``-separated multi-value
(``craft=electrician;plumber``), the form :meth:`~wse.app.taxonomy.ProfessionSources.osm_match` accepts.
``out center tags`` gives nodes their coordinates and ways/relations a centre point.

* Overpass QL (bbox order south,west,north,east; ``[timeout:]``; ``out center``; key/value regex, POSIX
  extended syntax): https://wiki.openstreetmap.org/wiki/Overpass_API/Overpass_QL
* Multi-valued tags: https://wiki.openstreetmap.org/wiki/Semi-colon_value_separator
* Public instances and their usage limits: https://wiki.openstreetmap.org/wiki/Overpass_API
  (overpass-api.de: under 10,000 queries and 1 GB a day; overpass.private.coffee, no rate limit).
  Failed or overloaded calls (429/5xx, network errors, a ``remark`` with a runtime error) are retried with
  exponential backoff, alternating endpoints.
* Data (c) OpenStreetMap contributors, ODbL 1.0, https://www.openstreetmap.org/copyright
"""
from __future__ import annotations

import asyncio
import re
from collections import Counter, defaultdict
from collections.abc import Mapping, Sequence
from typing import Any
from urllib.parse import urlsplit

import httpx

from ..settings import Settings
from ..taxonomy import OSM_LIFECYCLE_PREFIXES, ProfessionSources
from .base import (
    INACTIVE,
    AdapterResult,
    Bbox,
    DiscoveryRequest,
    RawBusiness,
    Sleep,
    SourceUnavailable,
    clean_text,
    client_scope,
    first_email,
    limit_int,
    normalize_phone,
    send_with_retry,
    split_values,
    split_web,
)

SOURCE = "osm"
DEFAULT_ENDPOINTS: tuple[str, ...] = (
    "https://overpass-api.de/api/interpreter",
    "https://overpass.private.coffee/api/interpreter",
)
#: Server-side query timeout in seconds (campaign limit ``osm_timeout_s`` overrides it).
DEFAULT_TIMEOUT_S = 120
#: Response bodies above this many bytes are refused (campaign limit ``osm_max_bytes`` overrides it). The
#: body is streamed: an answer is refused before reading when its Content-Length is larger, and otherwise as
#: soon as the bytes received or decoded pass the limit, so neither memory nor transfer grows past it.
DEFAULT_MAX_BYTES = 64 * 1024 * 1024
#: Headers describing the wire encoding; dropped once the body has been read and decoded.
_WIRE_HEADERS = frozenset({"content-encoding", "content-length", "transfer-encoding"})
WEBSITE_KEYS = ("website", "contact:website", "url")
SOCIAL_KEYS = ("contact:facebook", "facebook", "contact:instagram", "instagram", "contact:linkedin",
               "contact:twitter", "contact:youtube", "contact:tiktok")
PHONE_KEYS = ("phone", "contact:phone", "contact:mobile", "mobile")
EMAIL_KEYS = ("email", "contact:email")
NAME_KEYS = ("name", *(f"{p}:name" for p in OSM_LIFECYCLE_PREFIXES), "old_name")
_SAFE_VALUE = re.compile(r"^[a-z0-9_]+$")


def value_regex(values: Sequence[str]) -> str:
    """POSIX ERE matching any of ``values`` as one entry of a ``;``-separated OSM value."""
    return f"(^|;) *({'|'.join(sorted(set(values)))}) *(;|$)"


def build_query(bbox: Bbox, tags: Sequence[tuple[str, str]], *, timeout_s: int = DEFAULT_TIMEOUT_S) -> str:
    """Overpass QL for the profession tags (active ones must carry a name) and their lifecycle variants."""
    west, south, east, north = bbox
    box = f"{south:.6f},{west:.6f},{north:.6f},{east:.6f}"
    by_key: dict[str, set[str]] = defaultdict(set)
    for key, value in tags:
        if not _SAFE_VALUE.match(key) or not _SAFE_VALUE.match(value):
            raise ValueError(f"unsafe OSM tag {key}={value}")
        by_key[key].add(value)
    prefixes = "|".join(OSM_LIFECYCLE_PREFIXES)
    parts: list[str] = []
    for key in sorted(by_key):
        values = value_regex(sorted(by_key[key]))
        parts.append(f'nwr["{key}"~"{values}"]["name"]({box});')
        parts.append(f'nwr[~"^({prefixes}):{key}$"~"{values}"]({box});')
    return f"[out:json][timeout:{int(timeout_s)}];(" + "".join(parts) + ");out center tags;"


def _overpass_failed(response: httpx.Response) -> bool:
    """A 200 whose ``remark`` reports a runtime error (timeout, out of memory) is a failed query."""
    if response.status_code != 200:
        return False
    try:
        data = response.json()
    except ValueError:
        return True
    remark = data.get("remark") if isinstance(data, dict) else None
    return isinstance(remark, str) and "error" in remark.lower()


def _too_large(attempt: int) -> SourceUnavailable:
    return SourceUnavailable("Overpass response exceeds osm_max_bytes", requests=attempt)


async def read_capped(response: httpx.Response, max_bytes: int, *, attempt: int = 1) -> bytes:
    """The decoded body of a streamed ``response``; raises :class:`SourceUnavailable` (no retry: a smaller
    answer will not come back) once the declared length, the bytes received or the bytes decoded pass
    ``max_bytes``. Nothing beyond the chunk that crossed the limit is read."""
    declared = response.headers.get("content-length", "").strip()
    if declared.isdigit() and int(declared) > max_bytes:
        raise _too_large(attempt)
    parts: list[bytes] = []
    size = 0
    async for chunk in response.aiter_bytes():
        size += len(chunk)
        if size > max_bytes or response.num_bytes_downloaded > max_bytes:
            raise _too_large(attempt)
        parts.append(chunk)
    return b"".join(parts)


def _first(tags: Mapping[str, str], keys: Sequence[str]) -> str | None:
    for key in keys:
        for value in split_values(tags.get(key)):
            return value
    return None


def lifecycle_tags(tags: Mapping[str, str], matched_tag: str, matched_lifecycle: bool) -> list[str]:
    """Markers saying the matched business is no longer active: the profession tag itself behind a lifecycle
    prefix (``disused:craft=plumber``), or a ``disused=yes`` / ``abandoned=yes`` flag. Prefixed tags of some
    other former use (``was:shop=hardware`` on an active plumber) are history, not inactivity."""
    found = [matched_tag] if matched_lifecycle else []
    found += [f"{k}={tags[k]}" for k in ("disused", "abandoned") if tags.get(k) == "yes"]
    return sorted(found)


def element_to_raw(element: Mapping[str, Any], sources: ProfessionSources) -> tuple[RawBusiness | None, str]:
    """One Overpass element -> (RawBusiness, "ok") or (None, skip reason)."""
    tags = element.get("tags") or {}
    if not isinstance(tags, Mapping):
        return None, "bad_element"
    match = sources.osm_match(tags)
    if match is None:
        return None, "tag_mismatch"
    name = clean_text(_first(tags, NAME_KEYS))
    osm_type, osm_id = element.get("type"), element.get("id")
    if not name or osm_type not in ("node", "way", "relation") or osm_id is None:
        return None, "missing_identity"
    centre = element.get("center") or {}
    lat = element.get("lat", centre.get("lat"))
    lon = element.get("lon", centre.get("lon"))
    street = " ".join(p for p in (tags.get("addr:housenumber"), tags.get("addr:street")) if p) or tags.get("addr:full")
    website, socials = split_web([*(v for k in WEBSITE_KEYS for v in split_values(tags.get(k))),
                                  *(v for k in SOCIAL_KEYS for v in split_values(tags.get(k)))])
    lifecycle = lifecycle_tags(tags, match.tag, match.lifecycle)
    # Run-level facts (endpoint, data timestamp) go to the adapter notes, not here, so re-runs stay unchanged.
    provenance: dict[str, Any] = {"osm_type": osm_type, "osm_id": osm_id, "tag": match.tag}
    if lifecycle:
        provenance["lifecycle"] = lifecycle
    if tags.get("brand") or tags.get("brand:wikidata"):
        provenance["brand"] = clean_text(tags.get("brand"))
        provenance["brand_wikidata"] = tags.get("brand:wikidata")
    for key in ("opening_hours", "check_date"):
        if tags.get(key):
            provenance[key] = clean_text(tags.get(key), 200)
    raw = RawBusiness(
        source=SOURCE, source_id=f"{osm_type}/{osm_id}", name=name, category=match.tag,
        street=clean_text(street), city=clean_text(tags.get("addr:city"), 200),
        region=clean_text(tags.get("addr:state"), 200), postcode=clean_text(tags.get("addr:postcode"), 32),
        country=clean_text(tags.get("addr:country"), 8),
        lat=float(lat) if isinstance(lat, (int, float)) else None,
        lon=float(lon) if isinstance(lon, (int, float)) else None,
        phone=normalize_phone(_first(tags, PHONE_KEYS)),
        email=first_email(v for k in EMAIL_KEYS for v in split_values(tags.get(k))),
        website=website, socials=socials,
        operating_status=INACTIVE if lifecycle else None,
        provenance=provenance,
    )
    return raw, "ok"


def parse_response(data: Any, sources: ProfessionSources) -> tuple[list[RawBusiness], Counter[str], str | None]:
    if not isinstance(data, Mapping) or not isinstance(data.get("elements"), list):
        raise SourceUnavailable("Overpass response has no elements")
    remark = data.get("remark")
    if isinstance(remark, str) and "error" in remark.lower():
        raise SourceUnavailable("Overpass query failed: runtime error")
    timestamp = (data.get("osm3s") or {}).get("timestamp_osm_base")
    out: list[RawBusiness] = []
    skipped: Counter[str] = Counter()
    seen: set[str] = set()
    for element in data["elements"]:
        if not isinstance(element, Mapping):
            skipped["bad_element"] += 1
            continue
        raw, reason = element_to_raw(element, sources)
        if raw is None:
            skipped[reason] += 1
        elif raw.source_id in seen:
            skipped["duplicate_id"] += 1
        else:
            seen.add(raw.source_id)
            out.append(raw)
    return out, skipped, timestamp


class OverpassAdapter:
    """OSM businesses with the profession's tags in the bbox (no key needed)."""

    name = SOURCE

    def __init__(self, *, client: httpx.AsyncClient | None = None,
                 endpoints: Sequence[str] = DEFAULT_ENDPOINTS, sleep: Sleep = asyncio.sleep) -> None:
        if not endpoints:
            raise ValueError("at least one Overpass endpoint is required")
        self._client = client
        self._endpoints = tuple(endpoints)
        self._sleep = sleep

    def enabled(self, settings: Settings) -> bool:
        return bool(self._endpoints)

    async def discover(self, request: DiscoveryRequest) -> AdapterResult:
        settings = request.settings
        timeout_s = limit_int(request.limits, "osm_timeout_s", DEFAULT_TIMEOUT_S, minimum=1) or DEFAULT_TIMEOUT_S
        max_bytes = limit_int(request.limits, "osm_max_bytes", DEFAULT_MAX_BYTES, minimum=1) or DEFAULT_MAX_BYTES
        query = build_query(request.bbox, request.profession.osm_tags, timeout_s=timeout_s)
        headers = {"User-Agent": settings.nominatim_user_agent, "Accept": "application/json"}
        used: list[str] = []

        async with client_scope(self._client, timeout_s + 30) as client:
            async def send(attempt: int) -> httpx.Response:
                url = self._endpoints[(attempt - 1) % len(self._endpoints)]
                used.append(url)
                async with client.stream("POST", url, data={"data": query}, headers=headers,
                                         timeout=timeout_s + 30) as streamed:
                    body = await read_capped(streamed, max_bytes, attempt=attempt)
                kept = [(k, v) for k, v in streamed.headers.multi_items() if k.lower() not in _WIRE_HEADERS]
                return httpx.Response(streamed.status_code, headers=kept, content=body, request=streamed.request)

            response, attempts = await send_with_retry(
                send, attempts=settings.max_retries + 1, backoff_base_s=settings.backoff_base_s, sleep=self._sleep,
                retryable=_overpass_failed, what="Overpass query")
        # Every failure from here on reports the attempts already made (the run report's request count).
        if response.status_code != 200:
            raise SourceUnavailable(f"Overpass HTTP {response.status_code}", requests=attempts)
        try:
            data = response.json()
        except ValueError:
            raise SourceUnavailable("Overpass returned invalid JSON", requests=attempts) from None
        try:
            businesses, skipped, timestamp = parse_response(data, request.profession)
            elements = len(data["elements"])
        except SourceUnavailable as exc:
            raise SourceUnavailable(str(exc), requests=attempts) from None
        except Exception as exc:  # malformed elements must not hide the requests made
            raise SourceUnavailable(f"Overpass response could not be read: {type(exc).__name__}",
                                    requests=attempts) from exc
        endpoint = urlsplit(used[-1]).hostname if used else None
        return AdapterResult(source=SOURCE, businesses=businesses, requests=attempts, skipped=skipped,
                             notes={"endpoint": endpoint, "timestamp_osm_base": timestamp, "elements": elements})


__all__ = ["DEFAULT_ENDPOINTS", "OverpassAdapter", "build_query", "element_to_raw", "lifecycle_tags",
           "parse_response", "read_capped", "value_regex"]
