"""Phase 2 cross-source merge/dedupe and the liveness gate (synthetic businesses only)."""
from __future__ import annotations

from wse.app.discovery.base import INACTIVE, OPEN, PERMANENTLY_CLOSED, TEMPORARILY_CLOSED
from wse.app.discovery.merge import dedupe_key_for, distance_m, merge_businesses, names_compatible
from wse.app.liveness import assess
from wse.app.states import ReasonCode

from .test_phase2_support import raw

# ~0.00045 degrees of latitude is about 50 m.
NEAR = 0.00027   # ~30 m
FAR = 0.0018     # ~200 m


def test_names_and_distance_helpers() -> None:
    assert names_compatible("Example Plumbing LLC", "Example Plumbing")
    assert names_compatible("Example Plumbing", "Example Plumbing & Drain")
    assert not names_compatible("Example Plumbing", "Sample Electric")
    assert distance_m(39.96, -83.0, 39.96 + NEAR, -83.0) < 50 < distance_m(39.96, -83.0, 39.96 + FAR, -83.0)


def test_same_phone_merges_across_sources_even_when_positions_differ() -> None:
    merged = merge_businesses([
        raw("overture", "o1", "Example Plumbing LLC", phone="+16145550101", lat=39.96, confidence=0.8,
            provenance={"release": "r"}),
        raw("osm", "node/1", "Example Plumbing", phone="+1 614 555 0101", lat=39.98, website="https://ex.invalid",
            socials=("https://facebook.com/ex",)),
    ])
    assert len(merged) == 1
    item = merged[0]
    assert item.sources == ("osm", "overture")
    assert item.record.source == "overture"  # Overture outranks OSM as the canonical record
    assert item.record.website == "https://ex.invalid" and item.record.socials == ("https://facebook.com/ex",)
    assert {"src:overture:o1", "src:osm:node/1", item.dedupe_key} <= item.keys
    assert item.dedupe_key == "np:6145550101:exampleplumbing"


def test_name_plus_proximity_merges_within_50_m_only() -> None:
    near = merge_businesses([raw("overture", "o1", "Example Plumbing", lat=39.96),
                             raw("osm", "node/1", "Example Plumbing", lat=39.96 + NEAR)])
    far = merge_businesses([raw("overture", "o1", "Example Plumbing", lat=39.96),
                            raw("osm", "node/1", "Example Plumbing", lat=39.96 + FAR)])
    assert len(near) == 1 and len(far) == 2


def test_different_names_with_one_phone_stay_apart() -> None:
    merged = merge_businesses([raw("overture", "o1", "Example Plumbing", phone="+16145550101"),
                               raw("overture", "o2", "Sample Electric", phone="+16145550101")])
    assert len(merged) == 2


def test_google_content_never_fills_the_stored_record_and_missing_coordinates_match_by_city() -> None:
    # Regression: Google was the canonical record, so its name, address and phone were stored indefinitely.
    merged = merge_businesses([
        raw("osm", "node/1", "Example Plumbing", lat=39.96, lon=-83.0, postcode="43215"),
        raw("google", "gp-1", "Example Plumbing", lat=None, lon=None, phone="+16145550101", street="1 Example St",
            website="https://example-plumbing.invalid"),
    ])
    assert len(merged) == 1
    item = merged[0]
    record = item.record
    assert record.source == "osm" and (record.lat, record.lon) == (39.96, -83.0) and record.postcode == "43215"
    assert record.street is None and record.phone is None and record.website is None
    assert item.storable and "src:google:gp-1" in item.keys  # the place id may be kept
    assert item.transient_site is not None and item.transient_site.source_id == "gp-1"

    google_only = merge_businesses([raw("google", "gp-2", "Example Electric", phone="+16145550102")])
    assert not google_only[0].storable


def test_own_site_wins_over_a_listing_page_across_members() -> None:
    merged = merge_businesses([
        raw("overture", "o1", "Example Plumbing", phone="+16145550101", website="https://linktr.ee/example"),
        raw("osm", "n1", "Example Plumbing", phone="+16145550101", website="https://example-plumbing.invalid"),
    ])
    assert merged[0].record.source == "overture" and merged[0].record.website == "https://example-plumbing.invalid"
    listing_only = merge_businesses([
        raw("overture", "o1", "Example Plumbing", phone="+16145550101"),
        raw("osm", "n1", "Example Plumbing", phone="+16145550101", website="https://g.page/example")])
    assert listing_only[0].record.website == "https://g.page/example"


def test_large_phone_groups_are_not_merged() -> None:
    shared = [raw("overture", f"o{i}", "Example Answering Service", phone="+16145550199", lat=39.9 + i / 100)
              for i in range(30)]
    assert len(merge_businesses(shared)) == 30


def test_merge_is_deterministic() -> None:
    records = [raw("overture", "o1", "Example Plumbing", lat=39.96),
               raw("osm", "node/1", "Example Plumbing", lat=39.96),
               raw("overture", "o2", "Example Electric", lat=39.97, phone="+16145550102")]
    first = [(m.dedupe_key, m.keys) for m in merge_businesses(records)]
    second = [(m.dedupe_key, m.keys) for m in merge_businesses(list(reversed(records)))]
    assert first == second
    assert dedupe_key_for(raw("osm", "x", "Example", lat=None, lon=None, city=None, postcode=None)) == "src:osm:x"


# ----------------------------------------------------------------------------------------------- liveness


def test_overture_closures_disqualify() -> None:
    closed = assess(raw("overture", "o1", "Example Plumbing", operating_status=PERMANENTLY_CLOSED,
                        provenance={"raw_status": "permanently_closed"}))
    assert not closed.ok and closed.reason_code == ReasonCode.CLOSED_PERMANENTLY
    assert closed.detail["evidence"][0]["provider_status"] == "permanently_closed"
    temp = assess(raw("overture", "o1", "Example Plumbing", operating_status=TEMPORARILY_CLOSED))
    assert temp.reason_code == ReasonCode.CLOSED_TEMPORARILY


def test_osm_lifecycle_is_inactive_source() -> None:
    result = assess(raw("osm", "way/2", "Example Plumbing", operating_status=INACTIVE,
                        provenance={"lifecycle": ["disused:craft=plumber"]}))
    assert result.reason_code == ReasonCode.INACTIVE_SOURCE
    assert result.detail["evidence"][0]["lifecycle"] == ["disused:craft=plumber"]


def test_google_status_is_authoritative() -> None:
    closed = assess(raw("google", "g1", "Example Plumbing", operating_status=PERMANENTLY_CLOSED))
    assert closed.reason_code == ReasonCode.CLOSED_PERMANENTLY
    merged = merge_businesses([
        raw("google", "g1", "Example Plumbing", operating_status=OPEN, phone="+16145550101"),
        raw("overture", "o1", "Example Plumbing", operating_status=PERMANENTLY_CLOSED, phone="+16145550101"),
        raw("osm", "n1", "Example Plumbing", operating_status=INACTIVE, phone="+16145550101",
            provenance={"lifecycle": ["disused=yes"]}),
    ])
    assert len(merged) == 1
    result = assess(merged[0])
    assert result.ok and result.detail["overridden_by_google"] is True
    assert "google:g1" not in result.detail["statuses"]  # Google content is not stored
    without_google = assess([m for m in merged[0].members if m.source != "google"])
    assert without_google.reason_code == ReasonCode.CLOSED_PERMANENTLY
    closed_by_google = assess(raw("google", "g9", "Example Plumbing", operating_status=PERMANENTLY_CLOSED,
                                  provenance={"business_status": "CLOSED_PERMANENTLY", "rating": 4.0}))
    assert closed_by_google.detail["evidence"] == [{"source": "google", "source_id": "g9"}]


def test_chains_and_franchises() -> None:
    branded = assess(raw("overture", "o1", "Example Plumbing 7", provenance={"brand": "Example Brand"}))
    assert branded.reason_code == ReasonCode.CHAIN_OR_FRANCHISE and branded.detail["rule"] == "brand"
    franchise = assess(raw("osm", "n1", "Mr. Rooter Plumbing of Exampleville"))
    assert franchise.reason_code == ReasonCode.CHAIN_OR_FRANCHISE and franchise.detail["rule"] == "franchise_name"
    closed_chain = assess(raw("overture", "o1", "Example", operating_status=PERMANENTLY_CLOSED,
                              provenance={"brand": "Example Brand"}))
    assert closed_chain.reason_code == ReasonCode.CLOSED_PERMANENTLY  # closure is reported first


def test_missing_data_never_disqualifies() -> None:
    bare = raw("osm", "n9", "Example Plumbing", lat=None, lon=None, city=None, region=None, country=None)
    result = assess(bare)
    assert result.ok and result.reason_code is None
    assert assess(raw("overture", "o9", "Example Plumbing", operating_status=None, confidence=None)).ok
