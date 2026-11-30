"""Phase 2 taxonomy: every profession maps to Overture, OSM and Google, and matching behaves."""
from __future__ import annotations

import pytest

from wse import config
from wse.app import professions
from wse.app.taxonomy import (
    GOOGLE_TABLE_A_TYPES,
    GOOGLE_TABLE_B_ONLY,
    OSM_KEYS,
    SOURCES,
    sources_for,
)


def test_every_profession_has_all_three_sources() -> None:
    assert set(SOURCES) == set(professions.KEYS)
    for key, src in SOURCES.items():
        assert src.profession == key
        assert src.overture_categories, key
        assert src.osm_tags, key
        assert src.google_queries, key
        assert all(k in OSM_KEYS for k, _ in src.osm_tags), key


def test_google_types_are_table_a_only() -> None:
    assert not GOOGLE_TABLE_A_TYPES & GOOGLE_TABLE_B_ONLY
    for src in SOURCES.values():
        assert set(src.google_types) <= GOOGLE_TABLE_A_TYPES
    assert sources_for("general_contractor").google_types == ()  # Table B only: text query
    assert sources_for("hvac").google_types == ()
    assert sources_for("plumber").google_types == ("plumber",)
    assert sources_for("auto_repair").google_types == ("car_repair",)


def test_engine_trades_keep_their_overture_categories() -> None:
    for key, src in SOURCES.items():
        trade = professions.get(key).engine_trade
        if trade:
            assert config.TRADE_CATEGORIES[trade] <= src.overture_categories, key
    assert "dental_clinic" in sources_for("dentist").overture_roots
    assert "restaurant" in sources_for("restaurant").overture_roots
    assert "automotive_repair" in sources_for("auto_repair").overture_categories


def test_aliases_resolve_and_unknown_raises() -> None:
    assert sources_for("plumbing").profession == "plumber"
    assert sources_for("Plumbers").profession == "plumber"
    assert sources_for("auto repair").profession == "auto_repair"
    with pytest.raises(KeyError):
        sources_for("astronaut")


def test_overture_matching_fields() -> None:
    plumber = sources_for("plumber")
    assert plumber.match_overture(primary="plumbing") is not None
    alt = plumber.match_overture(primary="hardware_store", alternates=["plumbing"])
    assert alt is not None and alt.via == "alternate" and alt.category == "plumbing"
    child = plumber.match_overture(primary="backflow_service",
                                   hierarchy=["services_and_business", "home_service", "plumbing", "backflow_service"])
    assert child is not None and child.category == "backflow_service"
    # the broad basic label shared by most trades never matches a trade on its own
    assert plumber.match_overture(primary="electrician", basic_category="home_service") is None

    restaurant = sources_for("restaurant")
    sushi = restaurant.match_overture(
        primary="sushi_restaurant", hierarchy=["food_and_drink", "restaurant", "asian_restaurant", "sushi_restaurant"])
    assert sushi is not None and sushi.via == "hierarchy"
    basic = sources_for("dentist").match_overture(primary=None, basic_category="dental_clinic")
    assert basic is not None and basic.via == "basic_category"


def test_generic_categories_need_name_corroboration() -> None:
    gc = sources_for("general_contractor")
    generic = gc.match_overture(primary="contractor")
    assert generic is not None and generic.generic_only
    specific = gc.match_overture(primary="flooring_contractor",
                                 hierarchy=["services_and_business", "home_service", "contractor",
                                            "flooring_contractor"])
    assert specific is not None and not specific.generic_only
    assert gc.name_corroborates("Example Construction Co")
    assert not gc.name_corroborates("Example Holdings")


def test_google_places_must_match_the_trade() -> None:
    plumber = sources_for("plumber")
    assert plumber.google_match(types=["plumber", "point_of_interest"], primary_type="plumber", name="Example Co")
    assert not plumber.google_match(types=["hardware_store"], primary_type="hardware_store", name="Example Supply")
    assert plumber.google_match(types=["hardware_store"], primary_type=None, name="Example Plumbing Supply")
    hvac = sources_for("hvac")
    assert hvac.google_response_types == frozenset()
    assert hvac.google_match(types=None, primary_type=None, name="Example Heating & Cooling")
    assert not hvac.google_match(types=["store"], primary_type="store", name="Example Holdings")
    assert "general_contractor" in sources_for("general_contractor").google_response_types
    for src in SOURCES.values():
        assert set(src.google_types) <= src.google_response_types <= GOOGLE_TABLE_A_TYPES | GOOGLE_TABLE_B_ONLY


def test_osm_matching_active_lifecycle_and_multivalue() -> None:
    plumber = sources_for("plumber")
    active = plumber.osm_match({"craft": "plumber", "name": "x"})
    assert active is not None and active.tag == "craft=plumber" and not active.lifecycle
    multi = plumber.osm_match({"craft": "electrician;plumber"})
    assert multi is not None and multi.tag == "craft=plumber"
    old = plumber.osm_match({"disused:craft": "plumber"})
    assert old is not None and old.lifecycle and old.tag == "disused:craft=plumber"
    assert plumber.osm_match({"craft": "electrician"}) is None
    assert sources_for("dentist").osm_match({"healthcare": "dentist"}) is not None
