"""Business discovery for a region and profession: source adapters, merge/dedupe and the orchestration.

Sources: Overture Maps Places (:mod:`.overture`), OpenStreetMap via Overpass (:mod:`.osm`) and, only when
``GOOGLE_PLACES_API_KEY`` is set, Google Places Text Search (New) (:mod:`.google`). Every adapter takes
an optional ``httpx.AsyncClient`` so tests run offline.
"""
from __future__ import annotations

from .base import (
    AdapterResult,
    DiscoveryAdapter,
    DiscoveryError,
    DiscoveryRequest,
    RawBusiness,
    SourceUnavailable,
)
from .google import GooglePlacesAdapter
from .merge import MergedBusiness, merge_businesses
from .osm import OverpassAdapter
from .overture import OvertureAdapter
from .run import DiscoveryReport, SourceReport, default_adapters, make_slug, run_discovery

__all__ = [
    "AdapterResult", "DiscoveryAdapter", "DiscoveryError", "DiscoveryReport", "DiscoveryRequest",
    "GooglePlacesAdapter", "MergedBusiness", "OverpassAdapter", "OvertureAdapter", "RawBusiness", "SourceReport",
    "SourceUnavailable", "default_adapters", "make_slug", "merge_businesses", "run_discovery",
]
