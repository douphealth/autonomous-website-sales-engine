"""Phase 2 HTTP source adapters, fully offline: Overpass and Google Places via httpx.MockTransport."""
from __future__ import annotations

import dataclasses
import json
import re
from typing import Any

import httpx
import pytest

from wse.app.discovery.base import (
    INACTIVE,
    OPEN,
    PERMANENTLY_CLOSED,
    TEMPORARILY_CLOSED,
    SourceUnavailable,
    is_first_party_url,
    normalize_phone,
    send_with_retry,
    split_web,
)
from wse.app.discovery.google import COST_PER_REQUEST_USD, FIELD_MASK, SEARCH_URL, GooglePlacesAdapter
from wse.app.discovery.osm import DEFAULT_ENDPOINTS, OverpassAdapter, build_query, parse_response, value_regex
from wse.app.discovery.run import _run_adapter
from wse.app.settings import Settings
from wse.app.taxonomy import sources_for

from .test_phase2_support import BBOX, no_sleep, request_for

PLUMBER = sources_for("plumber")


# --------------------------------------------------------------------------------------------- helpers


def test_phone_and_web_normalization() -> None:
    assert normalize_phone("(614) 555-0101") == "+16145550101"
    assert normalize_phone("+1 614-555-0101") == "+16145550101"
    assert normalize_phone("  ") is None
    website, socials = split_web(["https://www.facebook.com/example.plumbing", "https://www.yelp.com/biz/x",
                                  "https://example-plumbing.invalid/", None])
    assert website == "https://example-plumbing.invalid/"
    assert socials == ("https://www.facebook.com/example.plumbing",)


@pytest.mark.parametrize("url", ["https://linktr.ee/exampleplumbing", "https://g.page/example-plumbing",
                                 "https://www.yelp.com/biz/example-plumbing-exampleville"])
def test_directory_or_profile_listing_is_kept_when_no_own_site(url: str) -> None:
    # Regression: these were dropped, so Phase 3 saw no listing at all and claimed NO_SITE.
    assert split_web([url]) == (url, ())
    assert not is_first_party_url(url)
    assert split_web([url, "https://example-plumbing.invalid"])[0] == "https://example-plumbing.invalid"


def test_google_sites_is_a_first_party_site() -> None:
    url = "https://sites.google.com/view/example-plumbing"
    assert is_first_party_url(url) and split_web([url]) == (url, ())
    assert not is_first_party_url("https://www.google.com/maps/place/example")
    assert split_web(["https://g.page/example", url])[0] == url  # own site wins over a listing page
    found, _, _ = parse_response({"elements": [
        {"type": "node", "id": 9, "lat": 39.95, "lon": -83.0,
         "tags": {"craft": "plumber", "name": "Example Plumbing 9", "website": url}},
        {"type": "node", "id": 10, "lat": 39.95, "lon": -83.0,
         "tags": {"craft": "plumber", "name": "Example Plumbing 10", "contact:website": "https://linktr.ee/ex10"}}]},
        PLUMBER)
    assert {b.source_id: b.website for b in found} == {"node/9": url, "node/10": "https://linktr.ee/ex10"}


async def test_send_with_retry_backs_off_then_gives_up() -> None:
    slept: list[float] = []

    async def record(seconds: float) -> None:
        slept.append(seconds)

    statuses = iter([503, 429, 200])

    async def send(attempt: int) -> httpx.Response:
        return httpx.Response(next(statuses))

    response, attempts = await send_with_retry(send, attempts=3, backoff_base_s=0.5, sleep=record)
    assert response.status_code == 200 and attempts == 3 and len(slept) == 2
    assert 0.25 <= slept[0] <= 0.5 and 0.5 <= slept[1] <= 1.0

    async def always_down(attempt: int) -> httpx.Response:
        raise httpx.ConnectError("down")

    with pytest.raises(SourceUnavailable, match="ConnectError"):
        await send_with_retry(always_down, attempts=2, backoff_base_s=0.0, sleep=record)


# ------------------------------------------------------------------------------------------------- OSM

OSM_ELEMENTS: dict[str, Any] = {
    "osm3s": {"timestamp_osm_base": "2026-11-30T00:00:00Z"},
    "elements": [
        {"type": "node", "id": 1, "lat": 39.95, "lon": -83.01,
         "tags": {"craft": "plumber", "name": "Example Plumbing 1", "phone": "+1 614 555 0101",
                  "website": "https://example-plumbing-1.invalid", "contact:facebook": "https://facebook.com/ex1",
                  "addr:housenumber": "100", "addr:street": "Example St", "addr:city": "Exampleville",
                  "addr:state": "OH", "addr:postcode": "43215"}},
        {"type": "way", "id": 2, "center": {"lat": 39.97, "lon": -82.98},
         "tags": {"disused:craft": "plumber", "was:name": "Example Plumbing 2"}},
        {"type": "node", "id": 3, "lat": 39.96, "lon": -83.0, "tags": {"craft": "plumber"}},
        {"type": "node", "id": 4, "lat": 39.96, "lon": -83.0,
         "tags": {"craft": "plumber", "name": "Example Rooter Franchise", "brand": "Example Rooter",
                  "brand:wikidata": "Q0"}},
        {"type": "node", "id": 5, "lat": 39.96, "lon": -83.0,
         "tags": {"craft": "plumber", "name": "Example Plumbing 5", "was:shop": "hardware"}},
    ],
}


def test_overpass_query_uses_south_west_north_east_and_lifecycle_keys() -> None:
    query = build_query(BBOX, PLUMBER.osm_tags, timeout_s=90)
    assert query.startswith("[out:json][timeout:90];")
    assert '(39.900000,-83.100000,40.100000,-82.900000)' in query
    values = "(^|;) *(plumber|plumbing) *(;|$)"
    assert f'nwr["craft"~"{values}"]["name"]' in query
    assert f'nwr[~"^(disused|abandoned|was|removed|demolished|razed|destroyed):craft$"~"{values}"]' in query
    assert query.endswith("out center tags;")
    with pytest.raises(ValueError):
        build_query(BBOX, (("craft", 'x"];out;'),))


@pytest.mark.parametrize(("value", "hit"), [
    ("plumber", True), ("electrician;plumber", True), ("plumbing; electrician", True), ("hvac ; plumber ", True),
    ("electrician", False), ("plumbers", False), ("master_plumber", False), ("", False)])
def test_overpass_value_regex_accepts_multi_values(value: str, hit: bool) -> None:
    # Regression: "^(plumber|plumbing)$" never fetched craft=electrician;plumber, which osm_match accepts.
    # The pattern is POSIX ERE (Overpass); Python's re agrees on this subset.
    assert bool(re.search(value_regex(["plumber", "plumbing"]), value)) is hit
    assert (PLUMBER.osm_match({"craft": value}) is not None) is hit


def test_overpass_elements_become_raw_businesses() -> None:
    found, skipped, timestamp = parse_response(OSM_ELEMENTS, PLUMBER)
    by_id = {b.source_id: b for b in found}
    assert timestamp == "2026-11-30T00:00:00Z"
    assert set(by_id) == {"node/1", "way/2", "node/4", "node/5"} and skipped["missing_identity"] == 1
    one = by_id["node/1"]
    assert (one.name, one.phone, one.street, one.postcode) == ("Example Plumbing 1", "+16145550101",
                                                              "100 Example St", "43215")
    assert one.website == "https://example-plumbing-1.invalid" and one.socials == ("https://facebook.com/ex1",)
    assert one.operating_status is None and one.category == "craft=plumber"
    two = by_id["way/2"]
    assert two.name == "Example Plumbing 2" and (two.lat, two.lon) == (39.97, -82.98)
    assert two.operating_status == INACTIVE and two.provenance["lifecycle"] == ["disused:craft=plumber"]
    assert by_id["node/4"].provenance["brand_wikidata"] == "Q0"
    assert by_id["node/5"].operating_status is None  # was:shop is history of another use, not inactivity


async def test_overpass_retries_on_the_alternate_endpoint(settings: Settings) -> None:
    calls: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request)
        if len(calls) == 1:
            return httpx.Response(429, text="Too Many Requests")
        return httpx.Response(200, json=OSM_ELEMENTS)

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        adapter = OverpassAdapter(client=client, sleep=no_sleep)
        result = await adapter.discover(request_for(settings))
    assert [str(c.url) for c in calls] == list(DEFAULT_ENDPOINTS)
    assert calls[0].headers["User-Agent"] == settings.nominatim_user_agent
    body = calls[0].content.decode()
    assert body.startswith("data=") and "craft" in body
    assert result.requests == 2 and len(result.businesses) == 4
    assert result.notes["endpoint"] == "overpass.private.coffee"


async def test_overpass_runtime_error_remark_is_a_failure(settings: Settings) -> None:
    calls: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request)
        return httpx.Response(200, json={"elements": [], "remark": "runtime error: Query timed out"})

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        with pytest.raises(SourceUnavailable):
            await OverpassAdapter(client=client, sleep=no_sleep).discover(request_for(settings))
    assert len(calls) == settings.max_retries + 1


async def test_overpass_bad_request_is_not_retried(settings: Settings) -> None:
    calls: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request)
        return httpx.Response(400, text="parse error")

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        with pytest.raises(SourceUnavailable, match="400"):
            await OverpassAdapter(client=client, sleep=no_sleep).discover(request_for(settings))
    assert len(calls) == 1


# ---------------------------------------------------------------------------------------------- Google


def place(i: int, status: str = "OPERATIONAL", **over: Any) -> dict[str, Any]:
    data: dict[str, Any] = {
        "id": f"gp-{i}", "displayName": {"text": f"Example Plumbing {i}", "languageCode": "en"},
        "addressComponents": [
            {"longText": "100", "shortText": "100", "types": ["street_number"]},
            {"longText": "Example Street", "shortText": "Example St", "types": ["route"]},
            {"longText": "Exampleville", "shortText": "Exampleville", "types": ["locality", "political"]},
            {"longText": "Ohio", "shortText": "OH", "types": ["administrative_area_level_1", "political"]},
            {"longText": "43215", "shortText": "43215", "types": ["postal_code"]},
            {"longText": "United States", "shortText": "US", "types": ["country", "political"]}],
        "location": {"latitude": 39.95 + i / 10000, "longitude": -83.0},
        "businessStatus": status, "types": ["plumber", "point_of_interest"], "primaryType": "plumber",
        "nationalPhoneNumber": f"(614) 555-01{i % 100:02d}", "rating": 4.5, "userRatingCount": 10,
    }
    data.update(over)
    return data


def with_key(settings: Settings) -> Settings:
    return dataclasses.replace(settings, google_places_api_key="test-places-key")


async def test_google_disabled_without_key(settings: Settings) -> None:
    assert not GooglePlacesAdapter().enabled(settings)
    assert GooglePlacesAdapter().enabled(with_key(settings))
    with pytest.raises(SourceUnavailable):
        await GooglePlacesAdapter().discover(request_for(settings))


async def test_google_text_search_request_shape_pagination_and_cost(settings: Settings) -> None:
    calls: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request)
        body = json.loads(request.content)
        if body.get("pageToken") == "page-2":
            return httpx.Response(200, json={"places": [place(3, "CLOSED_PERMANENTLY"), place(4, websiteUri=None)]})
        return httpx.Response(200, json={"places": [place(1), place(2, "CLOSED_TEMPORARILY",
                                                                   websiteUri="https://example-2.invalid")],
                                         "nextPageToken": "page-2"})

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        result = await GooglePlacesAdapter(client=client, sleep=no_sleep).discover(request_for(with_key(settings)))
    assert len(calls) == 2 and str(calls[0].url) == SEARCH_URL
    headers = calls[0].headers
    assert headers["X-Goog-Api-Key"] == "test-places-key" and headers["X-Goog-FieldMask"] == FIELD_MASK
    assert " " not in FIELD_MASK
    for needed in ("places.businessStatus", "places.websiteUri", "places.nationalPhoneNumber",
                   "places.regularOpeningHours", "places.rating", "places.userRatingCount", "nextPageToken"):
        assert needed in FIELD_MASK.split(",")
    first = json.loads(calls[0].content)
    assert first["textQuery"] == "plumber" and first["includedType"] == "plumber" and first["pageSize"] == 20
    assert first["locationRestriction"] == {"rectangle": {"low": {"latitude": 39.90, "longitude": -83.10},
                                                          "high": {"latitude": 40.10, "longitude": -82.90}}}
    # Regression: without these, service-area plumbers are never returned and includedType only biases.
    assert first["includePureServiceAreaBusinesses"] is True and first["strictTypeFiltering"] is True
    second = json.loads(calls[1].content)
    assert second["pageToken"] == "page-2" and {k: v for k, v in second.items() if k != "pageToken"} == first
    by_id = {b.source_id: b for b in result.businesses}
    assert by_id["gp-1"].operating_status == OPEN and by_id["gp-2"].operating_status == TEMPORARILY_CLOSED
    assert by_id["gp-3"].operating_status == PERMANENTLY_CLOSED
    one = by_id["gp-1"]
    assert (one.street, one.city, one.region, one.postcode, one.country) == (
        "100 Example Street", "Exampleville", "OH", "43215", "US")
    assert one.phone == "+16145550101" and by_id["gp-2"].website == "https://example-2.invalid"
    assert result.requests == 2 and result.cost_usd == pytest.approx(2 * COST_PER_REQUEST_USD)
    assert "test-places-key" not in repr(result)


async def test_google_splits_saturated_areas_within_budget(settings: Settings) -> None:
    calls: list[dict[str, Any]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        calls.append(body)
        low = body["locationRestriction"]["rectangle"]["low"]
        if low == {"latitude": 39.90, "longitude": -83.10} and \
                body["locationRestriction"]["rectangle"]["high"]["latitude"] == 40.10:
            page = int(body.get("pageToken") or 0)
            places = [place(page * 20 + i) for i in range(20)]
            token = {"nextPageToken": str(page + 1)} if page < 2 else {}
            return httpx.Response(200, json={"places": places, **token})
        return httpx.Response(200, json={"places": [place(1000 + len(calls))]})

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        adapter = GooglePlacesAdapter(client=client, sleep=no_sleep)
        result = await adapter.discover(request_for(with_key(settings)))
        assert result.requests == 7 and result.notes["saturated_tiles"] == 1
        assert len(result.businesses) == 64
        capped = await adapter.discover(request_for(with_key(settings), google_max_requests=3))
    assert capped.requests == 3 and len(capped.businesses) == 60


async def test_google_text_only_profession_sends_no_type(settings: Settings) -> None:
    bodies: list[dict[str, Any]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        bodies.append(json.loads(request.content))
        return httpx.Response(200, json={})

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        result = await GooglePlacesAdapter(client=client, sleep=no_sleep).discover(
            request_for(with_key(settings), "hvac"))
    assert [b["textQuery"] for b in bodies] == list(sources_for("hvac").google_queries)
    assert all("includedType" not in b and "strictTypeFiltering" not in b for b in bodies)
    assert all(b["includePureServiceAreaBusinesses"] is True for b in bodies) and result.businesses == []


async def test_google_places_of_another_trade_are_dropped(settings: Settings) -> None:
    # Regression: includedType only biases results and a text query can return anything.
    answers = {
        "plumber": [place(1), place(2, displayName={"text": "Example Supply Co"}, types=["hardware_store", "store"],
                                       primaryType="hardware_store")],
        "HVAC contractor": [place(3, displayName={"text": "Example Heating & Air"}, types=["point_of_interest"],
                                  primaryType=None),
                            place(4, displayName={"text": "Example Holdings"}, types=["store"], primaryType="store")],
        "general contractor": [place(5, displayName={"text": "Example Holdings"}, types=["general_contractor"],
                                     primaryType="general_contractor")],
    }

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"places": answers.get(json.loads(request.content)["textQuery"], [])})

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        adapter = GooglePlacesAdapter(client=client, sleep=no_sleep)
        plumber = await adapter.discover(request_for(with_key(settings)))
        hvac = await adapter.discover(request_for(with_key(settings), "hvac"))
        builder = await adapter.discover(request_for(with_key(settings), "general_contractor"))
    assert [b.source_id for b in plumber.businesses] == ["gp-1"] and plumber.skipped["profession_mismatch"] == 1
    assert [b.source_id for b in hvac.businesses] == ["gp-3"] and hvac.skipped["profession_mismatch"] == 1
    assert [b.source_id for b in builder.businesses] == ["gp-5"]  # a Table B response type confirms the trade


async def test_google_failure_mid_run_keeps_paid_results_and_cost(settings: Settings) -> None:
    # Regression: one failing quadrant used to discard every place already paid for and report cost 0.
    statuses: list[int] = []

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        rect = body["locationRestriction"]["rectangle"]
        if rect == {"low": {"latitude": 39.90, "longitude": -83.10}, "high": {"latitude": 40.10, "longitude": -82.90}}:
            page = int(body.get("pageToken") or 0)
            token = {"nextPageToken": str(page + 1)} if page < 2 else {}
            statuses.append(200)
            return httpx.Response(200, json={"places": [place(page * 20 + i) for i in range(20)], **token})
        if rect["low"] == {"latitude": 39.90, "longitude": -83.10}:  # the south-west quadrant fails
            statuses.append(400)
            return httpx.Response(400, json={"error": {"status": "INVALID_ARGUMENT"}})
        statuses.append(200)
        return httpx.Response(200, json={"places": [place(500 + len(statuses))], "nextPageToken": "more"})

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        adapter = GooglePlacesAdapter(client=client, sleep=no_sleep)
        result, report = await _run_adapter(adapter, request_for(with_key(settings)))
    assert result is not None and result.error is not None and "400" in result.error
    billed = statuses.count(200)
    assert result.requests == len(statuses) and result.notes["billed_requests"] == billed >= 3
    assert result.cost_usd == pytest.approx(billed * COST_PER_REQUEST_USD)
    assert len(result.businesses) == 60 + billed - 3  # the root pages plus every quadrant answered before the stop
    assert len(statuses) <= 3 + 4  # quadrants offer a next page, but none is requested after the failure
    assert report.status == "partial" and report.cost_usd == pytest.approx(result.cost_usd)
    assert report.requests == result.requests and "400" in (report.error or "")


async def test_google_http_error_is_reported_without_the_key(settings: Settings) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(403, json={"error": {"status": "PERMISSION_DENIED"}})

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        with pytest.raises(SourceUnavailable) as info:
            await GooglePlacesAdapter(client=client, sleep=no_sleep).discover(request_for(with_key(settings)))
        _, report = await _run_adapter(GooglePlacesAdapter(client=client, sleep=no_sleep),
                                       request_for(with_key(settings)))
    assert "403" in str(info.value) and "test-places-key" not in str(info.value)
    assert info.value.requests == 1 and info.value.cost_usd == 0.0  # a refused request is not billed
    assert report.status == "error" and report.requests == 1 and report.cost_usd == 0.0

