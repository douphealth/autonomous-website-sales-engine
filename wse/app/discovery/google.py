"""Google Places API (New) Text Search adapter. Active only when ``GOOGLE_PLACES_API_KEY`` is set.

Request (https://developers.google.com/maps/documentation/places/web-service/text-search and
https://developers.google.com/maps/documentation/places/web-service/reference/rest/v1/places/searchText,
checked 2026-11-30): ``POST https://places.googleapis.com/v1/places:searchText`` with headers
``X-Goog-Api-Key`` and ``X-Goog-FieldMask`` (required, no spaces), JSON body ``textQuery``, optional
``includedType`` (one Table A type) with ``strictTypeFiltering`` ("If set to true, only results of the same
type will be returned"; without it the type only biases results), ``includePureServiceAreaBusinesses``
(service-area businesses such as plumbers and cleaners, which have no address or location, are returned
only when it is true), ``locationRestriction.rectangle.{low,high}.{latitude,longitude}``, ``pageSize``
(1-20) and ``pageToken`` (all other parameters must repeat the first call). A query returns at most 60
places over three pages, so a saturated area is split into quadrants while the request budget allows.

Place fields (https://developers.google.com/maps/documentation/places/web-service/reference/rest/v1/places):
``businessStatus`` is OPERATIONAL, CLOSED_TEMPORARILY, CLOSED_PERMANENTLY or FUTURE_OPENING;
``addressComponents[]`` carry ``longText``/``shortText``/``types``. Every place is checked against the
profession (:meth:`wse.app.taxonomy.ProfessionSources.google_match`); mismatches are counted in
``skipped["profession_mismatch"]``.

Storage: Google is a transient source (:data:`wse.app.discovery.base.TRANSIENT_SOURCES`). Its records
bridge merges and inform the liveness and website gates during the run, but only the place id is stored
(https://developers.google.com/maps/documentation/places/web-service/policies: "You must not pre-fetch,
cache, or store Places API content beyond the allowed exceptions, although the place_id is exempt from
caching restrictions").

Failures: a search that fails after its retries stops the run from starting further requests; requests
already in flight finish, and the places gathered so far are returned with ``AdapterResult.error`` set.
When nothing was gathered, :class:`SourceUnavailable` carries the requests made and their cost.

Cost: the field mask includes Enterprise fields (websiteUri, nationalPhoneNumber, regularOpeningHours,
rating, userRatingCount), so every request bills the "Text Search Enterprise" SKU, listed at USD 35 per
1,000 requests in the first volume tier (https://developers.google.com/maps/billing-and-pricing/pricing,
checked 2026-11-30). :data:`COST_PER_REQUEST_USD` records that list price per successful (HTTP 200)
request; free monthly usage and volume discounts are not subtracted.
"""
from __future__ import annotations

import asyncio
from collections import Counter
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any

import httpx

from .. import spend
from ..settings import Settings
from ..taxonomy import ProfessionSources
from .base import (
    FUTURE_OPENING,
    OPEN,
    PERMANENTLY_CLOSED,
    TEMPORARILY_CLOSED,
    AdapterResult,
    Bbox,
    DiscoveryRequest,
    RawBusiness,
    Sleep,
    SourceUnavailable,
    clean_text,
    client_scope,
    limit_int,
    normalize_phone,
    send_with_retry,
    split_web,
)

SOURCE = "google"
SEARCH_URL = "https://places.googleapis.com/v1/places:searchText"
FIELD_MASK = ",".join((
    "places.id", "places.displayName", "places.formattedAddress", "places.addressComponents", "places.location",
    "places.businessStatus", "places.types", "places.primaryType", "places.googleMapsUri",
    "places.pureServiceAreaBusiness", "places.websiteUri", "places.nationalPhoneNumber",
    "places.internationalPhoneNumber", "places.regularOpeningHours", "places.rating", "places.userRatingCount",
    "nextPageToken",
))
COST_PER_REQUEST_USD = 0.035
PAGE_SIZE = 20
MAX_PAGES = 3
MAX_RESULTS_PER_QUERY = 60
#: Request budget per run unless the campaign limit ``google_max_requests`` sets one (about USD 1.40).
DEFAULT_MAX_REQUESTS = 40
#: Quadrants are not split below this span (degrees).
MIN_TILE_DEG = 0.01
_STATUS = {"OPERATIONAL": OPEN, "CLOSED_TEMPORARILY": TEMPORARILY_CLOSED, "CLOSED_PERMANENTLY": PERMANENTLY_CLOSED,
           "FUTURE_OPENING": FUTURE_OPENING}


class _Stopped(SourceUnavailable):
    """A search stopped, unsent, because another search of the same run had already failed."""


@dataclass(slots=True)
class _Run:
    budget: int
    #: Pages started, the budget counter (retries of the same page are not counted again).
    requests: int = 0
    #: HTTP requests sent, retries included: what the run report shows as the source's requests.
    sent: int = 0
    #: Requests answered with HTTP 200 (billed).
    billed: int = 0
    exhausted: bool = False
    saturated_tiles: int = 0
    #: First failure; once set no further request starts.
    error: str | None = None
    failed_searches: int = 0
    places: dict[str, Mapping[str, Any]] = field(default_factory=dict)
    #: Place ids dropped as another trade (counted once even when several tiles return them).
    rejected: set[str] = field(default_factory=set)
    skipped: Counter[str] = field(default_factory=Counter)

    def fail(self, error: str) -> None:
        """Record the first failure at once, so no other search starts a page while this one cleans up."""
        if self.error is None:
            self.error = error

    def stopped(self) -> bool:
        return self.error is not None

    def take(self, n: int = 1) -> bool:
        if self.error is not None:
            return False
        if self.requests + n > self.budget:
            self.exhausted = True
            return False
        self.requests += n
        return True

    @property
    def cost_usd(self) -> float:
        return round(self.billed * COST_PER_REQUEST_USD, 4)


def _component(components: Sequence[Mapping[str, Any]], kind: str, text: str = "longText") -> str | None:
    for component in components:
        if kind in (component.get("types") or ()):
            value = component.get(text) or component.get("longText")
            return str(value) if value else None
    return None


def place_to_raw(place: Mapping[str, Any], *, query: str, included_type: str | None) -> RawBusiness | None:
    """One place -> RawBusiness (None without an id or a name). The record is used during the run only:
    :mod:`wse.app.discovery.run` stores nothing from it but the place id."""
    place_id = place.get("id")
    name = clean_text((place.get("displayName") or {}).get("text"))
    if not place_id or not name:
        return None
    components = [c for c in place.get("addressComponents") or () if isinstance(c, Mapping)]
    street = " ".join(p for p in (_component(components, "street_number"), _component(components, "route")) if p)
    location = place.get("location") or {}
    lat, lon = location.get("latitude"), location.get("longitude")
    website, socials = split_web([place.get("websiteUri")])
    status = place.get("businessStatus")
    provenance: dict[str, Any] = {
        "business_status": status, "pure_service_area": place.get("pureServiceAreaBusiness"),
        "query": query, "included_type": included_type,
    }
    return RawBusiness(
        source=SOURCE, source_id=str(place_id), name=name, category=place.get("primaryType") or included_type,
        street=clean_text(street) or None, city=clean_text(_component(components, "locality"), 200),
        region=clean_text(_component(components, "administrative_area_level_1", "shortText"), 200),
        postcode=clean_text(_component(components, "postal_code"), 32),
        country=clean_text(_component(components, "country", "shortText"), 8),
        lat=float(lat) if isinstance(lat, (int, float)) else None,
        lon=float(lon) if isinstance(lon, (int, float)) else None,
        phone=normalize_phone(place.get("nationalPhoneNumber") or place.get("internationalPhoneNumber")),
        website=website, socials=socials,
        operating_status=_STATUS.get(str(status)) if status else None,
        provenance=provenance,
    )


def matches_profession(place: Mapping[str, Any], profession: ProfessionSources) -> bool:
    types = [t for t in place.get("types") or () if isinstance(t, str)]
    primary = place.get("primaryType")
    name = clean_text((place.get("displayName") or {}).get("text")) or ""
    return profession.google_match(types=types, primary_type=primary if isinstance(primary, str) else None,
                                   name=name)


def search_body(query: str, included_type: str | None, bbox: Bbox) -> dict[str, Any]:
    """First-page request body; later pages add ``pageToken`` and repeat everything else."""
    body: dict[str, Any] = {"textQuery": query, "pageSize": PAGE_SIZE, "locationRestriction": _rectangle(bbox),
                            "includePureServiceAreaBusinesses": True}
    if included_type:
        body["includedType"] = included_type
        body["strictTypeFiltering"] = True
    return body


def _rectangle(bbox: Bbox) -> dict[str, Any]:
    west, south, east, north = bbox
    return {"rectangle": {"low": {"latitude": south, "longitude": west},
                          "high": {"latitude": north, "longitude": east}}}


def _quadrants(bbox: Bbox) -> list[Bbox]:
    west, south, east, north = bbox
    mid_lon, mid_lat = (west + east) / 2, (south + north) / 2
    return [(west, south, mid_lon, mid_lat), (mid_lon, south, east, mid_lat),
            (west, mid_lat, mid_lon, north), (mid_lon, mid_lat, east, north)]


class GooglePlacesAdapter:
    """Google Places Text Search (New) over the bbox, split into quadrants while results saturate."""

    name = SOURCE

    def __init__(self, *, client: httpx.AsyncClient | None = None, sleep: Sleep = asyncio.sleep) -> None:
        self._client = client
        self._sleep = sleep

    def enabled(self, settings: Settings) -> bool:
        return bool(settings.google_places_api_key)

    async def discover(self, request: DiscoveryRequest) -> AdapterResult:
        settings = request.settings
        key = settings.google_places_api_key
        if not key:
            raise SourceUnavailable("GOOGLE_PLACES_API_KEY is not set")
        budget = limit_int(request.limits, "google_max_requests", DEFAULT_MAX_REQUESTS, minimum=1)
        run = _Run(budget=budget or DEFAULT_MAX_REQUESTS)
        profession = request.profession
        searches: list[tuple[str, str | None]] = (
            [(profession.google_queries[0], t) for t in profession.google_types] if profession.google_types
            else [(q, None) for q in profession.google_queries])
        headers = {"Content-Type": "application/json", "X-Goog-Api-Key": key, "X-Goog-FieldMask": FIELD_MASK}
        semaphore = asyncio.Semaphore(max(1, settings.http_concurrency))

        async with client_scope(self._client, settings.http_timeout_s) as client:
            async def post(body: Mapping[str, Any]) -> Mapping[str, Any]:
                async with semaphore:
                    async def send(attempt: int) -> httpx.Response:
                        return await client.post(SEARCH_URL, json=dict(body), headers=headers,
                                                 timeout=settings.http_timeout_s)

                    if run.stopped():  # another search failed while this one waited: start nothing new
                        raise _Stopped(run.error or "stopped")
                    try:  # reserved before sending (wse.app.spend); billed once, on HTTP 200
                        reservation = await spend.reserve(SOURCE, "discovery", COST_PER_REQUEST_USD)
                    except spend.BudgetExceeded as exc:
                        run.fail(str(exc))
                        raise SourceUnavailable(str(exc)) from None
                    if run.stopped():  # another search failed during the reservation: release it unsent
                        if reservation is not None:
                            await reservation.release()
                        raise _Stopped(run.error or "stopped")
                    try:
                        response, attempts = await send_with_retry(
                            send, attempts=settings.max_retries + 1, backoff_base_s=settings.backoff_base_s,
                            sleep=self._sleep, what="Google Places Text Search")
                    except SourceUnavailable as exc:  # retries used up: they were still sent
                        run.sent += exc.requests
                        run.fail(str(exc))  # stop other searches before awaiting the bookkeeping
                        if reservation is not None:
                            await reservation.unknown()
                        raise
                    except BaseException:
                        if reservation is not None:
                            await reservation.unknown()
                        raise
                run.sent += attempts
                if response.status_code != 200:
                    run.fail(f"Google Places HTTP {response.status_code}")  # before any await, so no new page starts
                    if reservation is not None:
                        await (reservation.release() if response.status_code < 500 else reservation.unknown())
                    raise SourceUnavailable(f"Google Places HTTP {response.status_code}")
                if reservation is not None:
                    await reservation.settle(COST_PER_REQUEST_USD)
                run.billed += 1
                try:
                    data = response.json()
                except ValueError:
                    raise SourceUnavailable("Google Places returned invalid JSON") from None
                if not isinstance(data, Mapping):
                    raise SourceUnavailable("unexpected Google Places response")
                return data

            async def search(bbox: Bbox, query: str, included_type: str | None) -> None:
                body = search_body(query, included_type, bbox)
                found = 0
                token: str | None = None
                try:
                    for _page in range(MAX_PAGES):
                        if not run.take():
                            return
                        data = await post({**body, "pageToken": token} if token else body)
                        places = [p for p in data.get("places") or () if isinstance(p, Mapping)]
                        found += len(places)
                        for place in places:
                            place_id = place.get("id")
                            if not isinstance(place_id, str) or place_id in run.places or place_id in run.rejected:
                                continue
                            if not matches_profession(place, profession):
                                run.rejected.add(place_id)
                                run.skipped["profession_mismatch"] += 1
                                continue
                            run.places[place_id] = {**place, "_query": query, "_included_type": included_type}
                        token = data.get("nextPageToken") if isinstance(data.get("nextPageToken"), str) else None
                        if not token:
                            break
                except _Stopped:  # another search failed first: this one only stops
                    return
                except SourceUnavailable as exc:  # keep what was gathered (and paid for); start nothing new
                    run.failed_searches += 1
                    if run.error is None:
                        run.error = str(exc)
                    return
                west, south, east, north = bbox
                splittable = min(east - west, north - south) / 2 >= MIN_TILE_DEG
                if found >= MAX_RESULTS_PER_QUERY or token:
                    run.saturated_tiles += 1
                    if splittable and run.error is None and run.requests + 4 <= run.budget:
                        await asyncio.gather(*(search(q, query, included_type) for q in _quadrants(bbox)))

            for query, included_type in searches:
                if run.error is not None:
                    break
                await search(request.bbox, query, included_type)

        businesses: list[RawBusiness] = []
        for place in run.places.values():
            raw = place_to_raw(place, query=str(place.get("_query")),
                               included_type=place.get("_included_type"))
            if raw is None:
                run.skipped["missing_identity"] += 1
            else:
                businesses.append(raw)
        notes: dict[str, Any] = {"budget": run.budget, "budget_used": run.requests, "budget_exhausted": run.exhausted,
                                 "saturated_tiles": run.saturated_tiles, "searches": len(searches),
                                 "billed_requests": run.billed}
        if run.error is not None:
            notes["failed_searches"] = run.failed_searches
            if not businesses:
                raise SourceUnavailable(run.error, requests=run.sent, cost_usd=run.cost_usd)
        return AdapterResult(source=SOURCE, businesses=businesses, requests=run.sent, cost_usd=run.cost_usd,
                             skipped=run.skipped, notes=notes, error=run.error)


__all__ = ["COST_PER_REQUEST_USD", "DEFAULT_MAX_REQUESTS", "FIELD_MASK", "GooglePlacesAdapter", "SEARCH_URL",
           "matches_profession", "place_to_raw", "search_body"]
