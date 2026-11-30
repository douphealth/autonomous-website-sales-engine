"""Cross-source merge and dedupe of :class:`RawBusiness` records, keeping per-source provenance.

Two records are the same business when their names are compatible (same normalized name, one name
containing the other, or most distinctive words shared; :mod:`wse.text` does the normalizing) and

* they share a phone number (groups larger than :data:`MAX_PHONE_GROUP` are skipped: call centres and
  answering services), or
* they lie within ``radius_m`` (default 50 m) of each other, or
* one has no coordinates and both name the same city (or postcode).

Matches are joined transitively (union-find). Records of every source, transient ones (Google) included,
take part in matching, so a Google record can bridge an Overture and an OSM record of the same business.

The canonical record of a group (what :mod:`.run` stores) is built from the storable members only
(:data:`~wse.app.discovery.base.TRANSIENT_SOURCES` are excluded): the Overture member first, then OSM
(higher confidence first), with missing fields filled from the other storable members. The website is
the first member's own site when any member lists one, else the first directory or profile page listed.
A group with only transient members keeps a transient canonical record and ``storable`` is False: it
is not stored.
"""
from __future__ import annotations

import math
from collections import defaultdict
from collections.abc import Iterable, Sequence
from dataclasses import dataclass, replace
from typing import Any

from wse.config import TRADE_WORDS
from wse.text import distinctive, jaccard, name_key, phone_key

from .base import RawBusiness

_TRADE_WORDS: frozenset[str] = frozenset().union(*TRADE_WORDS.values())
DEFAULT_RADIUS_M = 50.0
MAX_PHONE_GROUP = 25
EARTH_RADIUS_M = 6_371_008.8
METRES_PER_DEG_LAT = 111_320.0
#: Canonical-record order among storable sources (transient sources never supply stored fields).
SOURCE_PRIORITY = {"overture": 0, "osm": 1, "google": 2}
_FILL_FIELDS = ("category", "street", "city", "region", "postcode", "country", "lat", "lon", "phone", "email",
                "confidence")


@dataclass(frozen=True, slots=True)
class MergedBusiness:
    """One real-world business: a canonical record plus every source record behind it."""

    dedupe_key: str
    #: Identity keys (``src:<source>:<id>`` per member, plus the dedupe key) used to find the lead again.
    keys: frozenset[str]
    record: RawBusiness
    members: tuple[RawBusiness, ...]

    @property
    def sources(self) -> tuple[str, ...]:
        return tuple(sorted({m.source for m in self.members}))

    @property
    def storable(self) -> bool:
        """True when at least one member comes from a source whose content may be stored."""
        return any(not m.transient for m in self.members)

    @property
    def transient_site(self) -> RawBusiness | None:
        """A transient member listing the business's own site (used during the run, never stored)."""
        return next((m for m in self.members if m.transient and m.has_own_site), None)


def distance_m(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    """Great-circle distance in metres (haversine)."""
    p1, p2 = math.radians(lat1), math.radians(lat2)
    dp, dl = p2 - p1, math.radians(lon2 - lon1)
    h = math.sin(dp / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2) ** 2
    return 2 * EARTH_RADIUS_M * math.asin(min(1.0, math.sqrt(h)))


def names_compatible(a: str, b: str) -> bool:
    """Same normalized name, one containing the other, or at least half of the distinctive words shared
    (legal, generic and trade words do not count: "Joe Smith Plumbing" is not "Joe Brown Plumbing")."""
    ka, kb = name_key(a), name_key(b)
    if not ka or not kb:
        return False
    if ka == kb:
        return True
    shorter, longer = sorted((ka, kb), key=len)
    if len(shorter) >= 6 and shorter in longer:
        return True
    da, db = set(distinctive(a, _TRADE_WORDS)), set(distinctive(b, _TRADE_WORDS))
    return bool(da and db) and jaccard(da, db) >= 0.5


def dedupe_key_for(record: RawBusiness) -> str:
    """Stable key for a canonical record: name + phone, else name + ~100 m cell, else name + city, else source id."""
    nk = name_key(record.name)[:80]
    pk = phone_key(record.phone or "")
    if nk and pk:
        key = f"np:{pk}:{nk}"
    elif nk and record.lat is not None and record.lon is not None:
        key = f"ng:{record.lat:.3f},{record.lon:.3f}:{nk}"
    elif nk and (record.city or record.postcode):
        key = f"nc:{name_key(record.city or '') or record.postcode}:{nk}"
    else:
        key = f"src:{record.source}:{record.source_id}"
    return key[:255]


class _UnionFind:
    def __init__(self, n: int) -> None:
        self.parent = list(range(n))

    def find(self, x: int) -> int:
        while self.parent[x] != x:
            self.parent[x] = self.parent[self.parent[x]]
            x = self.parent[x]
        return x

    def union(self, a: int, b: int) -> None:
        ra, rb = self.find(a), self.find(b)
        if ra != rb:
            self.parent[max(ra, rb)] = min(ra, rb)


def _sort_key(record: RawBusiness) -> tuple[Any, ...]:
    return (SOURCE_PRIORITY.get(record.source, 9), -(record.confidence or 0.0), record.source, record.source_id)


def _canonical(members: Sequence[RawBusiness]) -> RawBusiness:
    """Canonical record from the storable members (all members when every one is transient)."""
    ordered = sorted([m for m in members if not m.transient] or members, key=_sort_key)
    best = ordered[0]
    updates: dict[str, Any] = {}
    for name in _FILL_FIELDS:
        if getattr(best, name) is None:
            value = next((getattr(m, name) for m in ordered[1:] if getattr(m, name) is not None), None)
            if value is not None:
                updates[name] = value
    if best.lat is None and "lat" in updates:  # take both coordinates from the same member
        donor = next(m for m in ordered[1:] if m.lat is not None and m.lon is not None)
        updates["lat"], updates["lon"] = donor.lat, donor.lon
    own = next((m.website for m in ordered if m.has_own_site), None)
    updates["website"] = own or next((m.website for m in ordered if m.website), None)
    socials: list[str] = []
    for member in ordered:
        socials.extend(s for s in member.socials if s not in socials)
    updates["socials"] = tuple(socials[:20])
    return replace(best, **updates)


def merge_businesses(records: Iterable[RawBusiness], *, radius_m: float = DEFAULT_RADIUS_M) -> list[MergedBusiness]:
    """Group records describing the same business; deterministic for the same input set."""
    items = sorted({(r.source, r.source_id): r for r in records}.values(), key=lambda r: (r.source, r.source_id))
    n = len(items)
    uf = _UnionFind(n)
    keys = [name_key(r.name) for r in items]

    def try_union(i: int, j: int, *, require_distance: bool) -> None:
        if uf.find(i) == uf.find(j):
            return
        a, b = items[i], items[j]
        if not names_compatible(a.name, b.name):
            return
        if require_distance:
            if a.lat is None or a.lon is None or b.lat is None or b.lon is None:
                return
            if distance_m(a.lat, a.lon, b.lat, b.lon) > radius_m:
                return
        uf.union(i, j)

    by_phone: dict[str, list[int]] = defaultdict(list)
    for i, r in enumerate(items):
        pk = phone_key(r.phone or "")
        if pk:
            by_phone[pk].append(i)
    for members in by_phone.values():
        if 1 < len(members) <= MAX_PHONE_GROUP:
            for x, i in enumerate(members):
                for j in members[x + 1:]:
                    try_union(i, j, require_distance=False)

    # Spatial grid: cells of radius_m in latitude; longitude neighbours widen with latitude.
    cell_deg = max(radius_m, 1.0) / METRES_PER_DEG_LAT
    grid: dict[tuple[int, int], list[int]] = defaultdict(list)
    for i, r in enumerate(items):
        if r.lat is not None and r.lon is not None:
            grid[(math.floor(r.lat / cell_deg), math.floor(r.lon / cell_deg))].append(i)
    for (cy, cx), members in grid.items():
        lat = (cy + 0.5) * cell_deg
        reach = int(math.ceil(1 / max(math.cos(math.radians(lat)), 0.05)))
        for dy in (-1, 0, 1):
            for dx in range(-reach, reach + 1):
                for j in grid.get((cy + dy, cx + dx), ()):
                    for i in members:
                        if i < j:
                            try_union(i, j, require_distance=True)

    # Same name in the same city/postcode when at least one record has no coordinates.
    by_place: dict[tuple[str, str], list[int]] = defaultdict(list)
    for i, r in enumerate(items):
        place = name_key(r.city or "") or (r.postcode or "")
        if keys[i] and place:
            by_place[(keys[i], place)].append(i)
    for members in by_place.values():
        for x, i in enumerate(members):
            for j in members[x + 1:]:
                a, b = items[i], items[j]
                if a.lat is None or b.lat is None:
                    try_union(i, j, require_distance=False)

    groups: dict[int, list[RawBusiness]] = defaultdict(list)
    for i, r in enumerate(items):
        groups[uf.find(i)].append(r)
    merged: list[MergedBusiness] = []
    for group in groups.values():
        record = _canonical(group)
        dedupe_key = dedupe_key_for(record)
        identity = frozenset({dedupe_key, *(f"src:{m.source}:{m.source_id}"[:255] for m in group)})
        merged.append(MergedBusiness(dedupe_key=dedupe_key, keys=identity, record=record,
                                     members=tuple(sorted(group, key=_sort_key))))
    merged.sort(key=lambda m: m.dedupe_key)
    return merged


__all__ = ["DEFAULT_RADIUS_M", "MergedBusiness", "dedupe_key_for", "distance_m", "merge_businesses",
           "names_compatible"]
