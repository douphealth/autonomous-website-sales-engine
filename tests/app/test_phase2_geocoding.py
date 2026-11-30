"""Phase 2 geocoding: literal boxes, Nominatim via httpx.MockTransport, cache, TTL, area guard, rate limit."""
from __future__ import annotations

import math
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from typing import Any

import httpx
import pytest
from sqlalchemy.ext.asyncio import AsyncSession

from wse.app import geocoding
from wse.app.geocoding import (
    CACHE_TTL,
    DEFAULT_POSTCODE_RADIUS_KM,
    MIN_SPAN_DEG,
    GeocodeError,
    GeocodeUnavailable,
    MinIntervalLimiter,
    RegionNotFound,
    RegionTooLarge,
    geocode,
    normalize_query,
    parse_bbox,
)
from wse.app.models import GeocodeCache
from wse.app.settings import Settings

T0 = datetime(2026, 11, 1, 12, 0, tzinfo=UTC)
#: Fictional place; the box is roughly a mid-sized US city.
CITY = {"display_name": "Exampleville, Example County, Ohio, United States", "osm_type": "relation",
        "osm_id": 1, "boundingbox": ["39.90", "40.10", "-83.10", "-82.90"], "licence": "ODbL"}
STATE = {"display_name": "Example State, United States", "boundingbox": ["36.0", "42.0", "-90.0", "-80.0"]}


def nominatim(calls: list[httpx.Request], body: Any, status: int = 200) -> httpx.AsyncClient:
    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request)
        return httpx.Response(status, json=body)

    return httpx.AsyncClient(transport=httpx.MockTransport(handler))


def no_wait() -> MinIntervalLimiter:
    return MinIntervalLimiter(0.0)


async def test_free_text_converts_bbox_and_sends_policy_headers(session: AsyncSession, settings: Settings) -> None:
    calls: list[httpx.Request] = []
    async with nominatim(calls, [CITY]) as client:
        region = await geocode(session, settings, "Exampleville, OH", client=client, limiter=no_wait(), now=T0)
    assert region.bbox == (-83.10, 39.90, -82.90, 40.10)
    assert region.label.startswith("Exampleville")
    assert region.source == "nominatim" and not region.cached
    request = calls[0]
    assert request.url.path == "/search"
    assert str(request.url).startswith(settings.nominatim_url)
    assert request.url.params["q"] == "Exampleville, OH"
    assert request.url.params["format"] == "jsonv2"
    assert request.url.params["limit"] == "1"
    assert request.headers["User-Agent"] == settings.nominatim_user_agent
    row = await session.get(GeocodeCache, "exampleville, oh")
    assert row is not None and row.min_lon == -83.10 and row.fetched_at == T0


async def test_cache_hit_needs_no_request_and_normalizes_the_key(session: AsyncSession, settings: Settings) -> None:
    calls: list[httpx.Request] = []
    async with nominatim(calls, [CITY]) as client:
        first = await geocode(session, settings, "Exampleville, OH", client=client, limiter=no_wait(), now=T0)
        second = await geocode(session, settings, "  exampleville ,OH ", client=client, limiter=no_wait(),
                               now=T0 + timedelta(days=1))
    assert len(calls) == 1
    assert second.cached and second.bbox == first.bbox


async def test_cache_expires_after_ttl(session: AsyncSession, settings: Settings) -> None:
    calls: list[httpx.Request] = []
    async with nominatim(calls, [CITY]) as client:
        await geocode(session, settings, "Exampleville, OH", client=client, limiter=no_wait(), now=T0)
        await geocode(session, settings, "Exampleville, OH", client=client, limiter=no_wait(),
                      now=T0 + CACHE_TTL - timedelta(minutes=1))
        assert len(calls) == 1
        refreshed = await geocode(session, settings, "Exampleville, OH", client=client, limiter=no_wait(),
                                  now=T0 + CACHE_TTL + timedelta(minutes=1))
    assert len(calls) == 2 and not refreshed.cached


async def test_too_large_region_is_refused_unless_overridden(session: AsyncSession, settings: Settings) -> None:
    calls: list[httpx.Request] = []
    async with nominatim(calls, [STATE]) as client:
        with pytest.raises(RegionTooLarge) as info:
            await geocode(session, settings, "Example State", client=client, limiter=no_wait(), now=T0)
        assert info.value.area_sq_deg == pytest.approx(60.0)
        assert "allow_large" in str(info.value)
        # the answer is cached, so the override needs no second request
        region = await geocode(session, settings, "Example State", client=client, limiter=no_wait(), now=T0,
                               allow_large=True)
        with pytest.raises(RegionTooLarge):
            await geocode(session, settings, "Example State", client=client, limiter=no_wait(), now=T0,
                          max_area_sq_deg=59.0)
        bigger = await geocode(session, settings, "Example State", client=client, limiter=no_wait(), now=T0,
                               max_area_sq_deg=61.0)
    assert len(calls) == 1
    assert region.area_sq_deg == pytest.approx(60.0) and bigger.bbox == region.bbox


async def test_not_found_is_cached_for_a_day(session: AsyncSession, settings: Settings) -> None:
    calls: list[httpx.Request] = []
    async with nominatim(calls, []) as client:
        with pytest.raises(RegionNotFound):
            await geocode(session, settings, "Nowhere Example", client=client, limiter=no_wait(), now=T0)
        with pytest.raises(RegionNotFound):
            await geocode(session, settings, "Nowhere Example", client=client, limiter=no_wait(),
                          now=T0 + timedelta(hours=23))
        assert len(calls) == 1
        with pytest.raises(RegionNotFound):
            await geocode(session, settings, "Nowhere Example", client=client, limiter=no_wait(),
                          now=T0 + timedelta(days=2))
    assert len(calls) == 2


async def test_transient_errors_are_not_cached(session: AsyncSession, settings: Settings) -> None:
    calls: list[httpx.Request] = []
    async with nominatim(calls, {"error": "busy"}, status=503) as client:
        with pytest.raises(GeocodeUnavailable):
            await geocode(session, settings, "Exampleville, OH", client=client, limiter=no_wait(), now=T0)
    assert await session.get(GeocodeCache, "exampleville, oh") is None

    def broken(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("offline", request=request)

    async with httpx.AsyncClient(transport=httpx.MockTransport(broken)) as client:
        with pytest.raises(GeocodeUnavailable):
            await geocode(session, settings, "Exampleville, OH", client=client, limiter=no_wait(), now=T0)


async def test_us_zip_uses_structured_postalcode_query(session: AsyncSession, settings: Settings) -> None:
    calls: list[httpx.Request] = []
    async with nominatim(calls, [CITY]) as client:
        await geocode(session, settings, "43215-1234", client=client, limiter=no_wait(), now=T0)
    params = calls[0].url.params
    assert params["postalcode"] == "43215" and params["countrycodes"] == "us" and "q" not in params


#: Shaped like a live Nominatim answer for a US ZIP (2026-11-30): a centroid with a rank-derived search
#: extent of about +/-0.23 degrees (roughly 50 x 50 km), not the ZIP's area. Fictional values.
POSTCODE = {"place_id": 1, "lat": "39.9600000", "lon": "-83.0000000", "category": "place", "type": "postcode",
            "place_rank": 21, "addresstype": "postcode", "name": "43299",
            "display_name": "43299, Exampleville, Example County, Ohio, United States",
            "boundingbox": ["39.7345", "40.1855", "-83.2940", "-82.7060"]}


async def test_postcode_result_becomes_a_radius_box_not_the_metro(session: AsyncSession, settings: Settings) -> None:
    # Regression: the rank-derived extent was used as is, so a ZIP campaign covered the whole metro.
    calls: list[httpx.Request] = []
    async with nominatim(calls, [POSTCODE]) as client:
        region = await geocode(session, settings, "43299", client=client, limiter=no_wait(), now=T0)
        wider = await geocode(session, settings, "43299", client=client, limiter=no_wait(), now=T0,
                              postcode_radius_km=10.0)
        with pytest.raises(GeocodeError):
            await geocode(session, settings, "43299", client=client, limiter=no_wait(), postcode_radius_km=0)
    assert len(calls) == 1 and wider.cached  # another radius is served from the cached answer
    lat_km = (region.max_lat - region.min_lat) * 111.32
    lon_km = (region.max_lon - region.min_lon) * 111.32 * math.cos(math.radians(39.96))
    assert lat_km == pytest.approx(2 * DEFAULT_POSTCODE_RADIUS_KM, rel=1e-3)
    assert lon_km == pytest.approx(2 * DEFAULT_POSTCODE_RADIUS_KM, rel=1e-3)
    assert (region.min_lat + region.max_lat) / 2 == pytest.approx(39.96)
    assert region.area_sq_deg < 0.01 and wider.area_sq_deg > region.area_sq_deg
    assert (wider.max_lat - wider.min_lat) * 111.32 == pytest.approx(20.0, rel=1e-3)
    huge = await geocode(session, settings, "43299", client=None, limiter=no_wait(), now=T0, postcode_radius_km=500)
    assert huge.bbox == (-83.2940, 39.7345, -82.7060, 40.1855)  # never larger than Nominatim's own extent


async def test_free_text_postcode_answer_is_also_a_radius_box(session: AsyncSession, settings: Settings) -> None:
    calls: list[httpx.Request] = []
    async with nominatim(calls, [POSTCODE]) as client:
        region = await geocode(session, settings, "43299 Exampleville", client=client, limiter=no_wait(), now=T0)
    assert "q" in calls[0].url.params and region.area_sq_deg < 0.01


async def test_degenerate_box_is_widened(session: AsyncSession, settings: Settings) -> None:
    # Guard for a zero-size box on a non-postcode result (Nominatim normally gives an extent).
    point = {"display_name": "Example Hamlet, Ohio, United States", "type": "hamlet",
             "boundingbox": ["39.96", "39.96", "-83.00", "-83.00"]}
    calls: list[httpx.Request] = []
    async with nominatim(calls, [point]) as client:
        region = await geocode(session, settings, "Example Hamlet", client=client, limiter=no_wait(), now=T0)
    assert region.max_lon - region.min_lon == pytest.approx(MIN_SPAN_DEG)
    assert region.max_lat - region.min_lat == pytest.approx(MIN_SPAN_DEG)


async def test_literal_bbox_needs_no_request(session: AsyncSession, settings: Settings) -> None:
    def fail(request: httpx.Request) -> httpx.Response:
        raise AssertionError("no request expected")

    async with httpx.AsyncClient(transport=httpx.MockTransport(fail)) as client:
        region = await geocode(session, settings, "-83.1, 39.9, -82.9, 40.1", client=client, limiter=no_wait())
        assert region.bbox == (-83.1, 39.9, -82.9, 40.1) and region.source == "literal"
        with pytest.raises(RegionTooLarge):
            await geocode(session, settings, "-100,30,-90,40", client=client, limiter=no_wait())
        with pytest.raises(GeocodeError):
            await geocode(session, settings, "-82.9,39.9,-83.1,40.1", client=client, limiter=no_wait())
        with pytest.raises(GeocodeError):
            await geocode(session, settings, "   ", client=client, limiter=no_wait())


def test_parse_bbox_and_normalize_query() -> None:
    assert parse_bbox("1,2,3,4") == (1.0, 2.0, 3.0, 4.0)
    assert parse_bbox("Austin, TX") is None
    with pytest.raises(GeocodeError):
        parse_bbox("0,95,1,96")
    assert normalize_query("  Exampleville ,OH  ") == "exampleville, oh"
    assert normalize_query("EXAMPLE   County") == "example county"


async def test_limiter_spaces_calls_process_wide() -> None:
    clock_value = [100.0]
    slept: list[float] = []

    async def fake_sleep(seconds: float) -> None:
        slept.append(seconds)

    clock: Callable[[], float] = lambda: clock_value[0]  # noqa: E731
    limiter = MinIntervalLimiter(1.0, clock=clock, sleep=fake_sleep)
    assert await limiter.wait() == 0.0
    assert await limiter.wait() == pytest.approx(1.0)
    assert await limiter.wait() == pytest.approx(2.0)
    clock_value[0] = 110.0  # long after the last slot: no wait
    assert await limiter.wait() == 0.0
    assert slept == [pytest.approx(1.0), pytest.approx(2.0)]
    assert geocoding.NOMINATIM_LIMITER.interval_s == 1.0
