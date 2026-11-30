"""Profession -> source taxonomy: Overture categories, OSM tags and Google Places (New) types.

Every key in :data:`wse.app.professions.PROFESSIONS` has a :class:`ProfessionSources` entry; use
:func:`sources_for`.

Overture
    Ids come from the Overture Places taxonomy (``taxonomy.primary`` / ``taxonomy.alternates`` /
    ``taxonomy.hierarchy`` and the newer ``basic_category``; the old ``categories`` property was
    removed in the September 2026 release). Docs: https://docs.overturemaps.org/guides/places/ and the
    taxonomy CSV linked from https://docs.overturemaps.org/guides/places/taxonomy-explorer/ (release
    2026-10-21.0). Existing engine trades start from :data:`wse.config.TRADE_CATEGORIES`; the rest
    (dentist, restaurant, the auto-repair family) were taken from that CSV and checked against live
    2026-11-18.0 rows (Austin, TX: e.g. 531 ``dental_clinic``, 910 ``automotive_repair`` and 1141
    ``restaurant`` primaries). ``overture_roots`` match anywhere in ``taxonomy.hierarchy``, so every
    descendant counts (``restaurant`` covers its ~230 cuisine subcategories). ``basic_category`` is
    matched only against ``overture_basic``, because most trades share the broad basic label
    ``home_service``.

OSM
    ``key=value`` pairs on craft/shop/amenity/healthcare/office, chosen from
    https://wiki.openstreetmap.org/wiki/Key:craft (and the shop/amenity/healthcare/office pages) and
    confirmed in use with https://taginfo.openstreetmap.org/api/4/tag/stats (2026-11-30).

Google Places (New)
    ``google_types`` holds only Table A types (usable as ``includedType``) from
    https://developers.google.com/maps/documentation/places/web-service/place-types (page updated
    2026-11-09; rechecked 2026-11-30: it lists no type for HVAC, pest control, landscaping or cleaning).
    Trades without a Table A type (those four, and general contractors, whose ``general_contractor``
    type is Table B only) use a text query alone. Every returned place is checked with
    :meth:`ProfessionSources.google_match`: its ``types``/``primaryType`` must include one of
    ``google_response_types`` (the Table A types plus response-only Table B types such as
    ``general_contractor``), or its name must carry a trade word.
"""
from __future__ import annotations

from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from types import MappingProxyType

from wse import config
from wse.text import tokens

from . import professions

#: Table A types this module uses (all verified present in Table A). ``includedType`` accepts only these.
GOOGLE_TABLE_A_TYPES: frozenset[str] = frozenset({
    "plumber", "electrician", "roofing_contractor", "car_repair", "dentist", "dental_clinic", "locksmith",
    "painter", "restaurant",
})
#: Types that exist only in Table B (response-only), so they cannot filter a Text Search.
GOOGLE_TABLE_B_ONLY: frozenset[str] = frozenset({"general_contractor"})

#: OSM keys a profession tag may use.
OSM_KEYS: frozenset[str] = frozenset({"craft", "shop", "amenity", "healthcare", "office"})
#: OSM lifecycle prefixes (https://wiki.openstreetmap.org/wiki/Lifecycle_prefix) marking a feature that is no
#: longer active, e.g. ``disused:craft=plumber``.
OSM_LIFECYCLE_PREFIXES: tuple[str, ...] = ("disused", "abandoned", "was", "removed", "demolished", "razed",
                                           "destroyed")


@dataclass(frozen=True, slots=True)
class OvertureMatch:
    """Why an Overture row matched: the reported category id, the field it matched on, and whether only
    generic categories (which need the business name to corroborate the trade) matched."""

    category: str
    via: str
    generic_only: bool


@dataclass(frozen=True, slots=True)
class OsmMatch:
    """The ``key=value`` that matched (with its lifecycle prefix, if any) and whether it is a lifecycle tag."""

    tag: str
    lifecycle: bool


@dataclass(frozen=True, slots=True)
class ProfessionSources:
    profession: str
    #: Exact ids matched against ``taxonomy.primary`` and ``taxonomy.alternates`` (and legacy ``categories``).
    overture_categories: frozenset[str]
    #: Ids matched anywhere in ``taxonomy.hierarchy`` (the id and all its descendants).
    overture_roots: frozenset[str]
    #: Ids matched against ``basic_category``.
    overture_basic: frozenset[str]
    #: Subset of ids too broad to trust alone (:data:`wse.config.GENERIC_CATEGORIES`).
    overture_generic: frozenset[str]
    osm_tags: tuple[tuple[str, str], ...]
    #: Google Places (New) Table A types for ``includedType``; empty means text query only.
    google_types: tuple[str, ...]
    #: Text queries for Google Text Search (the first one is used with each type).
    google_queries: tuple[str, ...]
    #: Name words that corroborate the trade when only a generic category matched.
    name_words: frozenset[str]
    #: Google place types (Table A or B) that confirm a returned place is of this trade.
    google_response_types: frozenset[str] = frozenset()

    @property
    def overture_ids(self) -> frozenset[str]:
        return self.overture_categories | self.overture_roots | self.overture_basic

    def match_overture(self, *, primary: str | None = None, alternates: Sequence[str] | None = None,
                       hierarchy: Sequence[str] | None = None, basic_category: str | None = None
                       ) -> OvertureMatch | None:
        """Match one row's category fields; None when nothing matches."""
        alternates = [a for a in alternates or () if a]
        hierarchy = [h for h in hierarchy or () if h]
        matched: list[tuple[str, str]] = []  # (id, via)
        if primary and primary in self.overture_categories:
            matched.append((primary, "primary"))
        if primary and self.overture_roots.intersection(hierarchy):
            matched.append((primary, "hierarchy"))
        matched.extend((alt, "alternate") for alt in alternates if alt in self.overture_categories)
        if basic_category and basic_category in self.overture_basic:
            matched.append((basic_category, "basic_category"))
        if not matched:
            return None
        generic_only = all(cat in self.overture_generic for cat, _ in matched)
        category, via = matched[0]
        return OvertureMatch(category=category, via=via, generic_only=generic_only)

    def name_corroborates(self, name: str) -> bool:
        """True when ``name`` contains a word of this trade (used for generic-category matches)."""
        return bool(set(tokens(name)) & self.name_words)

    def google_match(self, *, types: Sequence[str] | None, primary_type: str | None, name: str) -> bool:
        """True when a Google place is of this trade: one of its types (or its primary type) is in
        ``google_response_types``, or its name carries a trade word. ``includedType`` only biases Text
        Search results, and a text-only query can return anything."""
        returned = {t for t in (*(types or ()), primary_type) if isinstance(t, str)}
        return bool(returned & self.google_response_types) or self.name_corroborates(name)

    def osm_match(self, tags: Mapping[str, str]) -> OsmMatch | None:
        """The first profession tag on ``tags``: an active ``key=value`` first, then a lifecycle-prefixed one.
        Multi-valued tags (``craft=electrician;plumber``) match on any of their values; the Overpass query
        fetches them too (:func:`wse.app.discovery.osm.build_query`)."""
        for key, value in self.osm_tags:
            if _osm_values(tags.get(key)) & {value}:
                return OsmMatch(f"{key}={value}", lifecycle=False)
        for key, value in self.osm_tags:
            for prefix in OSM_LIFECYCLE_PREFIXES:
                if _osm_values(tags.get(f"{prefix}:{key}")) & {value}:
                    return OsmMatch(f"{prefix}:{key}={value}", lifecycle=True)
        return None


def _osm_values(raw: str | None) -> set[str]:
    """OSM multi-values are ``;``-separated."""
    return {part.strip() for part in raw.split(";")} if raw else set()


def _words(texts: Iterable[str]) -> frozenset[str]:
    ignore = config.LEGAL_WORDS | config.STOP_WORDS | config.GENERIC_BUSINESS_WORDS
    return frozenset(t for text in texts for t in tokens(text) if t not in ignore and len(t) > 2)


@dataclass(frozen=True, slots=True)
class _Spec:
    extra_categories: frozenset[str] = frozenset()
    roots: frozenset[str] = frozenset()
    basic: frozenset[str] = frozenset()
    osm: tuple[tuple[str, str], ...] = ()
    google_types: tuple[str, ...] = ()
    #: Extra response types (Table B, or Table A types not used as ``includedType``) that confirm the trade.
    google_response: tuple[str, ...] = ()
    queries: tuple[str, ...] = ()
    words: tuple[str, ...] = ()


_DENTAL = frozenset({"dental_clinic", "general_dentistry", "cosmetic_dentistry", "orthodontics", "endodontics",
                     "periodontics", "pediatric_dentistry", "prosthodontics", "dental_hygiene"})
_AUTO_REPAIR = frozenset({"automotive_repair", "auto_body_shop", "auto_electrical_repair", "brake_service_and_repair",
                          "engine_repair_service", "exhaust_and_muffler_repair", "hybrid_car_repair",
                          "tire_dealer_and_repair", "transmission_repair", "wheel_and_rim_repair", "truck_repair",
                          "oil_change_station"})
_RESTAURANT = frozenset({"restaurant", "diner", "bistro", "gastropub", "cafe", "fast_food_restaurant", "sandwich_shop",
                         "delicatessen", "tapas_bar", "food_truck_stand"})

_SPECS: Mapping[str, _Spec] = MappingProxyType({
    "plumber": _Spec(extra_categories=frozenset({"backflow_service"}), roots=frozenset({"plumbing"}),
                     osm=(("craft", "plumber"), ("craft", "plumbing")), google_types=("plumber",),
                     queries=("plumber",)),
    "electrician": _Spec(roots=frozenset({"electrician"}), osm=(("craft", "electrician"),),
                         google_types=("electrician",), queries=("electrician",)),
    "hvac": _Spec(roots=frozenset({"hvac_service"}),
                  osm=(("craft", "hvac"), ("craft", "heating_engineer"), ("shop", "hvac")),
                  queries=("HVAC contractor", "heating and air conditioning repair")),
    "roofer": _Spec(roots=frozenset({"roofing"}), osm=(("craft", "roofer"),), google_types=("roofing_contractor",),
                    queries=("roofing contractor",)),
    "general_contractor": _Spec(
        roots=frozenset({"contractor"}),
        osm=(("craft", "builder"), ("office", "construction_company"), ("craft", "carpenter"), ("craft", "floorer"),
             ("craft", "plasterer"), ("craft", "insulation")),
        google_response=("general_contractor",),
        queries=("general contractor", "home remodeling contractor")),
    "auto_repair": _Spec(extra_categories=_AUTO_REPAIR, roots=frozenset({"automotive_repair", "auto_body_shop"}),
                         osm=(("shop", "car_repair"), ("craft", "car_repair")), google_types=("car_repair",),
                         queries=("auto repair shop",), words=("auto", "automotive", "mechanic", "garage", "car")),
    "dentist": _Spec(extra_categories=_DENTAL, roots=frozenset({"dental_clinic"}), basic=frozenset({"dental_clinic"}),
                     osm=(("amenity", "dentist"), ("healthcare", "dentist")), google_types=("dentist",),
                     google_response=("dental_clinic",),
                     queries=("dentist",), words=("dental", "dentist", "dentistry", "orthodontics", "smile")),
    "pest_control": _Spec(roots=frozenset({"pest_control_service"}),
                          osm=(("craft", "pest_control"), ("shop", "pest_control"), ("office", "pest_control")),
                          queries=("pest control",)),
    "locksmith": _Spec(roots=frozenset({"key_and_locksmith"}), osm=(("shop", "locksmith"), ("craft", "locksmith")),
                       google_types=("locksmith",), queries=("locksmith",)),
    "landscaper": _Spec(roots=frozenset({"landscaping"}), osm=(("craft", "gardener"), ("craft", "landscaper")),
                        queries=("landscaping", "lawn care service")),
    "painter": _Spec(roots=frozenset({"painting"}), osm=(("craft", "painter"),), google_types=("painter",),
                     queries=("house painter",)),
    "cleaner": _Spec(roots=frozenset({"home_cleaning", "cleaning_service", "carpet_cleaning"}),
                     osm=(("craft", "cleaning"), ("office", "cleaning"), ("shop", "cleaning")),
                     queries=("house cleaning service",)),
    "restaurant": _Spec(extra_categories=_RESTAURANT, roots=frozenset({"restaurant"}),
                        basic=frozenset({"restaurant", "cafe", "fast_food_restaurant", "food_truck_stand"}),
                        osm=(("amenity", "restaurant"), ("amenity", "fast_food"), ("amenity", "cafe")),
                        google_types=("restaurant",), queries=("restaurant",),
                        words=("restaurant", "grill", "kitchen", "cafe", "diner", "bistro", "eatery")),
})


def _build(key: str) -> ProfessionSources:
    prof = professions.get(key)
    spec = _SPECS[key]
    engine = config.TRADE_CATEGORIES.get(prof.engine_trade or "", frozenset())
    categories = frozenset(engine | spec.extra_categories | spec.roots)
    for tag_key, value in spec.osm:
        if tag_key not in OSM_KEYS or not value.replace("_", "").isalnum():
            raise ValueError(f"bad OSM tag for {key}: {tag_key}={value}")
    bad_types = set(spec.google_types) - GOOGLE_TABLE_A_TYPES
    if bad_types:
        raise ValueError(f"{key}: {sorted(bad_types)} are not Google Table A types")
    unknown = set(spec.google_response) - GOOGLE_TABLE_A_TYPES - GOOGLE_TABLE_B_ONLY
    if unknown:
        raise ValueError(f"{key}: {sorted(unknown)} are not listed Google place types")
    trade_words = config.TRADE_WORDS.get(prof.engine_trade or "", frozenset())
    words = _words((prof.key.replace("_", " "), prof.label, prof.plural, *prof.aliases, *spec.words)) | trade_words
    return ProfessionSources(
        profession=key,
        overture_categories=categories,
        overture_roots=spec.roots,
        overture_basic=spec.basic,
        overture_generic=frozenset(categories & config.GENERIC_CATEGORIES),
        osm_tags=spec.osm,
        google_types=spec.google_types,
        google_queries=spec.queries or (prof.label,),
        name_words=words,
        google_response_types=frozenset(spec.google_types) | frozenset(spec.google_response),
    )


SOURCES: Mapping[str, ProfessionSources] = MappingProxyType({key: _build(key) for key in professions.KEYS})


def sources_for(profession_key: str) -> ProfessionSources:
    """Source mappings for a profession key; aliases such as "plumbing" or "Plumbers" are resolved too.

    Raises ``KeyError`` for an unknown profession.
    """
    if profession_key in SOURCES:
        return SOURCES[profession_key]
    resolved = professions.resolve(profession_key)
    if resolved is None:
        raise KeyError(f"unknown profession {profession_key!r}")
    return SOURCES[resolved.key]


__all__ = [
    "GOOGLE_TABLE_A_TYPES", "GOOGLE_TABLE_B_ONLY", "OSM_KEYS", "OSM_LIFECYCLE_PREFIXES", "OsmMatch", "OvertureMatch",
    "ProfessionSources", "SOURCES", "sources_for",
]
