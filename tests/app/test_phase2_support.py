"""Shared Phase 2 test helpers (no tests here): synthetic businesses and a scripted adapter.

Every business is fictional: "Example ..." names, 555-01xx phone numbers, .invalid/.test domains.
"""
from __future__ import annotations

import struct
from collections.abc import Sequence
from dataclasses import dataclass, field
from typing import Any

from wse.app.discovery.base import AdapterResult, DiscoveryRequest, RawBusiness
from wse.app.settings import Settings
from wse.app.taxonomy import sources_for

#: Fixture region (Exampleville): (min_lon, min_lat, max_lon, max_lat)
BBOX = (-83.10, 39.90, -82.90, 40.10)


def request_for(settings: Settings, profession: str = "plumber", **limits: Any) -> DiscoveryRequest:
    return DiscoveryRequest(bbox=BBOX, profession=sources_for(profession), settings=settings, limits=limits)


def raw(source: str, source_id: str, name: str, **over: Any) -> RawBusiness:
    values: dict[str, Any] = {"city": "Exampleville", "region": "OH", "country": "US", "lat": 39.9600,
                              "lon": -83.0000}
    values.update(over)
    return RawBusiness(source=source, source_id=source_id, name=name, **values)


def wkb_point(lon: float, lat: float) -> bytes:
    """Little-endian WKB Point, as Overture stores geometry."""
    return struct.pack("<BIdd", 1, 1, lon, lat)


async def no_sleep(seconds: float) -> None:
    return None


@dataclass
class ScriptedAdapter:
    """A discovery adapter returning fixed records (or raising) and recording its requests."""

    name: str
    businesses: Sequence[RawBusiness] = ()
    error: Exception | None = None
    is_enabled: bool = True
    cost_usd: float = 0.0
    requests: int = 1
    #: Returned as ``AdapterResult.error`` (a source that failed part-way).
    partial_error: str | None = None
    calls: list[DiscoveryRequest] = field(default_factory=list)

    def enabled(self, settings: Settings) -> bool:
        return self.is_enabled

    async def discover(self, request: DiscoveryRequest) -> AdapterResult:
        self.calls.append(request)
        if self.error is not None:
            raise self.error
        return AdapterResult(source=self.name, businesses=list(self.businesses), requests=self.requests,
                             cost_usd=self.cost_usd, error=self.partial_error)
