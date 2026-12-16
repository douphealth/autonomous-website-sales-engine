"""Phase 4: preview rendering, QA, claim bar, JSON-LD, Tailwind build and build_preview (offline)."""
from __future__ import annotations

import json
import re
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from tests.app.factories import make_campaign, make_lead
from wse.app import professions
from wse.app.models import BusinessLead, LeadTransition, PreviewSite, Suppression, SuppressionKind
from wse.app.previews import (
    FaqItem,
    PreviewFacts,
    ServiceItem,
    SiteCopy,
    SuppressedLeadError,
    build_preview,
    claim_url_for,
    deterministic_copy,
    facts_from_lead,
    palette_for,
    preview_url,
    render_preview,
    run_qa,
    screenshot,
    service_catalog,
    validate_copy,
)
from wse.app.previews import render as render_mod
from wse.app.previews import screenshots as shots_mod
from wse.app.previews.content import Palette
from wse.app.previews.qa import JSONLD_KEYS
from wse.app.professions import Family, Profession
from wse.app.settings import Settings
from wse.app.states import LeadState, ReasonCode
from wse.verify.page import parse

PREVIEWS_DIR = Path(render_mod.__file__).resolve().parent
OSM_HOURS = "Mo-Fr 08:00-17:00; Sa 09:00-12:00"

#: One fixture lead per template family (fictional names, 555-01xx numbers, .invalid emails).
FAMILY_LEADS: dict[str, dict[str, Any]] = {
    "home_service": {"name": "Example Plumbing 1", "profession": "plumber", "category": "plumbing",
                     "provenance": {"opening_hours": OSM_HOURS}},
    "restaurant": {"name": "Example Diner 2", "profession": "restaurant", "category": "restaurant",
                   "provenance": {"hours": ["Monday: Closed", "Tuesday: 11:00 AM – 9:00 PM"]}},
    "dental": {"name": "Example Dental 3", "profession": "dentist", "category": "dentist",
               "provenance": {"hours": ["Mon–Thu 8:00–17:00"]}},
    "auto": {"name": "Example Auto Repair 4", "profession": "auto_repair", "category": "auto_repair",
             "provenance": {}},
    "generic": {"name": "Example Florist 5", "profession": "florist", "category": "florist", "provenance": {}},
}


def fixture_lead(family: str, i: int = 1, **over: Any) -> BusinessLead:
    campaign = make_campaign()
    values = {**FAMILY_LEADS[family], **over}
    return make_lead(campaign, i=i, **values)


def qa_for(lead_or_facts: BusinessLead | PreviewFacts, settings: Settings, files: dict[str, str],
           claim_url: str | None = None) -> dict[str, Any]:
    facts = lead_or_facts if isinstance(lead_or_facts, PreviewFacts) else facts_from_lead(lead_or_facts)
    claim = claim_url_for(facts.slug, settings, claim_url)
    return run_qa(files, facts, palette=palette_for(facts.profession), claim_url=claim,
                  canonical=preview_url(facts.slug, settings), maker=render_mod.maker_name(settings),
                  offer=render_mod.offer_summary(settings))


def jsonld_of(html: str) -> dict[str, Any]:
    blocks = parse(html).jsonld
    assert len(blocks) == 1
    data = json.loads(blocks[0])
    assert isinstance(data, dict)
    return data


def claim_href(html: str) -> str:
    bar = re.search(r'<aside id="claim-bar".*?</aside>', html, re.DOTALL)
    assert bar is not None
    links = [(str(h), str(t)) for h, t in parse(bar.group(0)).links]
    assert len(links) == 1 and links[0][1] == "Claim this website"
    return links[0][0]


# --------------------------------------------------------------------------------------------- render


@pytest.mark.parametrize("family", sorted(FAMILY_LEADS))
def test_every_family_renders_and_passes_qa(family: str, settings: Settings) -> None:
    lead = fixture_lead(family)
    facts = facts_from_lead(lead)
    assert facts.family.value == family
    files = render_preview(lead, settings)
    assert set(files) == {"index.html"}
    html = files["index.html"]
    report = qa_for(lead, settings, files)
    assert report["passed"], report["errors"]
    page = parse(html)
    assert page.h1 == [facts.name]
    assert "noindex" in page.meta["robots"]
    assert facts.phone_display and facts.phone_display in page.text
    assert {re.sub(r"\D", "", t) for t in page.tel_links} == {"16145550101"}
    assert "Exampleville" in page.text
    # mobile-first scaffolding and accessibility basics
    assert 'name="viewport" content="width=device-width, initial-scale=1"' in html
    assert 'href="#main"' in html and '<main id="main">' in html
    assert re.search(r"<nav aria-label=\"Main\"", html)


@pytest.mark.parametrize("family", sorted(FAMILY_LEADS))
def test_no_external_requests(family: str, settings: Settings) -> None:
    lead = fixture_lead(family)
    facts = facts_from_lead(lead)
    html = render_preview(lead, settings)["index.html"]
    claim = claim_url_for(facts.slug, settings)
    canonical = preview_url(facts.slug, settings)
    # Nothing is loaded from anywhere: no remote src, stylesheet, font, @import or url().
    assert not re.search(r"\s(?:src|srcset|poster)=", html)
    assert not re.search(r"<link[^>]+rel=\"(?:stylesheet|preload|preconnect|dns-prefetch)", html)
    assert "<iframe" not in html and "cdn.tailwindcss.com" not in html
    style = re.search(r"<style>(.*?)</style>", html, re.DOTALL)
    assert style is not None and "@import" not in style.group(1) and "url(" not in style.group(1)
    # Every absolute URL in the document is a navigation target, an identifier or a licence notice.
    remove = f"{settings.public_base_url.rstrip('/')}/remove/{facts.slug}"  # the take-down page
    allowed = {canonical, claim, remove, "https://schema.org", "https://tailwindcss.com"}
    assert remove in html
    if facts.map_url:
        allowed.add(facts.map_url)
    urls = {u.replace("&amp;", "&") for u in re.findall(r"https?://[^\s\"'<>)]+", html)}
    assert urls <= allowed, urls - allowed


def test_canonical_noindex_and_title(settings: Settings) -> None:
    lead = fixture_lead("home_service")
    html = render_preview(lead, settings)["index.html"]
    page = parse(html)
    assert f'<link rel="canonical" href="http://localhost:8000/preview/{lead.slug}/">' in html
    assert page.meta["robots"] == "noindex, nofollow, noarchive"
    assert page.title == "Unofficial preview: Example Plumbing 1 | Plumber in Exampleville, OH"
    assert 50 <= len(page.meta["description"]) <= 160


def test_render_is_pure_and_deterministic(settings: Settings) -> None:
    lead = fixture_lead("dental")
    assert render_preview(lead, settings) == render_preview(lead, settings)
    facts = facts_from_lead(lead)
    assert render_preview(facts, settings) == render_preview(lead, settings)


def test_render_escapes_listing_text(settings: Settings) -> None:
    lead = fixture_lead("generic", name='Joe\'s <b>"Shop"</b> & Co')
    html = render_preview(lead, settings)["index.html"]
    assert "<b>" not in html
    assert "Joe&#39;s &lt;b&gt;&#34;Shop&#34;&lt;/b&gt; &amp; Co" in html
    data = jsonld_of(html)
    assert data["name"] == 'Joe\'s <b>"Shop"</b> & Co'
    script = re.search(r'<script type="application/ld\+json">(.*?)</script>', html, re.DOTALL)
    assert script is not None and "</b>" not in script.group(1) and r"\u003c/b\u003e" in script.group(1)


def test_footer_credits_the_listing_data_sources(settings: Settings) -> None:
    """OSM data is ODbL: a published page built from it must say "© OpenStreetMap contributors"."""
    osm = fixture_lead("home_service", provenance={"sources": {"osm": [{"id": "node/1"}], "overture": [{"id": "o1"}]}})
    assert facts_from_lead(osm).data_credits == (
        "\N{COPYRIGHT SIGN} OpenStreetMap contributors (ODbL, openstreetmap.org/copyright)", "Overture Maps Foundation")
    files = render_preview(osm, settings)
    assert "OpenStreetMap contributors (ODbL, openstreetmap.org/copyright); Overture Maps Foundation." in \
        parse(files["index.html"]).text
    assert qa_for(osm, settings, files)["passed"]
    google_only = fixture_lead("home_service", provenance={"sources": {"google": [{"id": "g1"}]}})
    assert facts_from_lead(google_only).data_credits == ()
    assert "Listing data:" not in render_preview(google_only, settings)["index.html"]


def test_restaurant_menu_is_an_empty_placeholder(settings: Settings) -> None:
    lead = fixture_lead("restaurant")
    html = render_preview(lead, settings)["index.html"]
    text = parse(html).text
    assert "Your menu goes here" in text
    assert "Monday: Closed" in text and "Tuesday: 11:00 AM" in text
    assert 'id="location"' in html and "https://www.openstreetmap.org/?mlat=39.96000&amp;mlon=-82.99000" in html
    copy = deterministic_copy(facts_from_lead(lead))
    assert copy.services == ()


def test_dental_services_are_categories_to_confirm(settings: Settings) -> None:
    lead = fixture_lead("dental")
    text = parse(render_preview(lead, settings)["index.html"]).text
    assert "Dental care categories" in text
    assert "confirms which of these categories apply" in text
    assert "Call for an appointment" in text


def test_home_service_has_urgent_click_to_call(settings: Settings) -> None:
    lead = fixture_lead("home_service")
    html = render_preview(lead, settings)["index.html"]
    call = r'<a [^>]*href="tel:\+16145550101"[^>]*><svg[^>]*>.*?</svg><span>Call now: \(614\) 555-0101</span>'
    assert re.search(call, html)
    assert "Urgent problem? Call and describe what is happening." in parse(html).text
    assert 'class="fixed inset-x-0 bottom-0' in html  # mobile call bar


def test_lead_without_phone_still_renders(settings: Settings) -> None:
    lead = fixture_lead("home_service", phone=None)
    files = render_preview(lead, settings)
    report = qa_for(lead, settings, files)
    assert report["passed"], report["errors"]
    assert "tel:" not in files["index.html"]
    assert "mailto:owner1@example-plumbing.invalid" in files["index.html"]


@pytest.mark.parametrize("family", sorted(FAMILY_LEADS))
def test_minimal_listing_renders_without_broken_anchors(family: str, settings: Settings) -> None:
    lead = fixture_lead(family, street=None, city=None, region=None, postcode=None, lat=None, lon=None,
                        email=None, provenance={})
    files = render_preview(lead, settings)
    report = qa_for(lead, settings, files)
    assert report["passed"], report["errors"]
    assert 'id="location"' not in files["index.html"]


# ------------------------------------------------------------------------------------------ claim bar


def test_claim_bar_uses_caller_url(settings: Settings) -> None:
    lead = fixture_lead("home_service")
    html = render_preview(lead, settings, claim_url="https://app.example.test/claim/abc")["index.html"]
    assert claim_href(html) == "https://app.example.test/claim/abc"
    assert ("Unofficial free preview made for <strong>Example Plumbing 1</strong> by a web designer. "
            "Not created or endorsed by Example Plumbing 1.") in html
    assert "checks and confirms every detail" not in html  # regression: implied the business was involved
    assert re.search(r'<aside id="claim-bar" aria-label="Preview notice" class="sticky top-0', html)


def test_claim_bar_stripe_link_gets_client_reference_id(settings: Settings) -> None:
    lead = fixture_lead("home_service")
    s = replace(settings, stripe_payment_link="https://buy.stripe.com/test_00abc?prefilled_email=x%40y.test",
                cal_booking_url="https://cal.example.test/me")
    html = render_preview(lead, s)["index.html"]
    assert claim_href(html) == (f"https://buy.stripe.com/test_00abc?prefilled_email=x%40y.test"
                                f"&client_reference_id={lead.slug}")
    report = qa_for(lead, s, render_preview(lead, s))
    assert report["passed"], report["errors"]


def test_claim_url_replaces_existing_reference_and_sanitizes(settings: Settings) -> None:
    s = replace(settings, stripe_payment_link="https://buy.stripe.com/x?client_reference_id=old#frag")
    assert claim_url_for("ab.c d", s) == "https://buy.stripe.com/x?client_reference_id=ab_c_d#frag"
    assert claim_url_for("x" * 300, s).endswith("client_reference_id=" + "x" * 200 + "#frag")


def test_claim_url_falls_back_to_booking_then_claim_route(settings: Settings) -> None:
    assert claim_url_for("slug-1", replace(settings, cal_booking_url="https://cal.example.test/me")) == \
        "https://cal.example.test/me"
    assert claim_url_for("slug-1", settings) == "http://localhost:8000/claim/slug-1"
    with pytest.raises(ValueError):
        claim_url_for("slug-1", settings, "javascript:alert(1)")


# -------------------------------------------------------------------------------------------- JSON-LD


@pytest.mark.parametrize("family", sorted(FAMILY_LEADS))
def test_jsonld_is_valid_and_has_only_real_fields(family: str, settings: Settings) -> None:
    lead = fixture_lead(family)
    facts = facts_from_lead(lead)
    data = jsonld_of(render_preview(lead, settings)["index.html"])
    assert set(data) <= JSONLD_KEYS
    for invented in ("aggregateRating", "review", "priceRange", "award", "foundingDate", "sameAs", "areaServed"):
        assert invented not in data
    assert data["@context"] == "https://schema.org"
    assert data["@type"] == facts.profession.schema_type
    assert data["name"] == lead.name
    assert data["telephone"] == "+16145550101"
    assert data["email"] == lead.email
    assert data["url"] == preview_url(lead.slug, settings)
    assert data["address"] == {"@type": "PostalAddress", "streetAddress": "100 Example St",
                               "addressLocality": "Exampleville", "addressRegion": "OH", "postalCode": "43215",
                               "addressCountry": "US"}
    assert data["geo"] == {"@type": "GeoCoordinates", "latitude": 39.96, "longitude": -82.99}


def test_jsonld_omits_unknown_fields(settings: Settings) -> None:
    lead = fixture_lead("generic", street=None, postcode=None, email=None, lat=None, lon=None, country=None)
    data = jsonld_of(render_preview(lead, settings)["index.html"])
    assert set(data) == {"@context", "@type", "name", "url", "telephone", "address"}
    assert data["address"] == {"@type": "PostalAddress", "addressLocality": "Exampleville", "addressRegion": "OH"}
    assert data["@type"] == "LocalBusiness"


def test_jsonld_opening_hours_only_from_simple_osm_hours(settings: Settings) -> None:
    simple = jsonld_of(render_preview(fixture_lead("home_service"), settings)["index.html"])
    assert simple["openingHours"] == ["Mo-Fr 08:00-17:00", "Sa 09:00-12:00"]
    complex_hours = fixture_lead("home_service", provenance={"opening_hours": "Mo-Fr 08:00-17:00; PH off"})
    html = render_preview(complex_hours, settings)["index.html"]
    assert "openingHours" not in jsonld_of(html)
    assert "Mo-Fr 08:00-17:00; PH off" in parse(html).text
    display_lines = jsonld_of(render_preview(fixture_lead("restaurant"), settings)["index.html"])
    assert "openingHours" not in display_lines  # free-text lines never become schema.org values


def test_hours_from_the_discovery_layout(settings: Settings) -> None:
    """Regression: hours that discovery keeps per source member (provenance["sources"]) were never read."""
    stored = {"sources": {"osm": [{"id": "node/1", "opening_hours": " Mo-Fr 08:00-17:00 ;Sa 09:00-12:00"},
                                  {"id": "way/2", "opening_hours": "Mo-Fr 08:00-17:00; Sa 09:00-12:00"}],
                          "overture": [{"id": "o1", "category": "plumbing"}], "google": [{"id": "gp-1"}]}}
    facts = facts_from_lead(fixture_lead("home_service", provenance=stored))
    assert facts.schema_hours == ("Mo-Fr 08:00-17:00", "Sa 09:00-12:00")
    assert facts.hours == ("Mon\N{EN DASH}Fri: 08:00 \N{EN DASH} 17:00", "Sat: 09:00 \N{EN DASH} 12:00")
    # Explicit display lines and a top-level OSM value win over the per-source layout.
    assert facts_from_lead(fixture_lead("home_service", provenance={**stored, "hours": ["By appointment"]})).hours \
        == ("By appointment",)
    assert facts_from_lead(fixture_lead("home_service", provenance={**stored, "opening_hours": "Mo 09:00-10:00"})) \
        .schema_hours == ("Mo 09:00-10:00",)

    conflicting = {"sources": {"osm": [{"id": "node/1", "opening_hours": "Mo-Fr 08:00-17:00"},
                                       {"id": "way/2", "opening_hours": "Mo-Sa 07:00-19:00"}]}}
    assert facts_from_lead(fixture_lead("home_service", provenance=conflicting)).hours == ()


@pytest.mark.parametrize("provenance", [
    {"regularOpeningHours": {"weekdayDescriptions": ["Monday: 7:00 AM – 9:00 PM"]}},
    {"google_places": {"regularOpeningHours": {"weekdayDescriptions": ["Monday: 7:00 AM – 9:00 PM"]}}},
    {"sources": {"google": [{"id": "gp-1", "opening_hours": "Mo 07:00-21:00"}]}},
])
def test_google_hours_are_never_shown(settings: Settings, provenance: dict[str, Any]) -> None:
    # Google content may not be stored, and a built preview is stored HTML.
    lead = fixture_lead("home_service", provenance=provenance)
    assert facts_from_lead(lead).hours == ()
    html = render_preview(lead, settings)["index.html"]
    assert "7:00 AM" not in html and "07:00" not in html


# ------------------------------------------------------------------------------------------------- QA


def test_qa_rejects_an_invented_claim_in_the_copy(settings: Settings) -> None:
    lead = fixture_lead("home_service")
    facts = facts_from_lead(lead)
    good = deterministic_copy(facts)
    bad = replace(good, about="Licensed and insured, with 20 years of experience and 5-star reviews.")
    report = qa_for(lead, settings, render_preview(lead, settings, copy=bad))
    assert not report["passed"]
    joined = " ".join(report["errors"])
    for word in ("Licensed", "insured", "years", "'20'", "reviews"):
        assert word in joined


@pytest.mark.parametrize("region, claim, word", [
    ("IN", "Fully insured plumbing in Exampleville. Financing available on every job.", "insured"),
    ("AR", "Award-winning plumbing with a warranty on every job.", "Award"),
    ("OR", "Affordable plumbing in Exampleville.", "Affordable"),
    ("ME", "Emergency plumbing, call-outs welcome.", "Emergency"),
    ("CO", "Competitive rates and coupons.", "Competitive"),
])
def test_qa_catches_claims_for_short_region_codes(region: str, claim: str, word: str, settings: Settings) -> None:
    """Regression: a two-letter region must not switch the page claim scan off (it was blanked as a substring)."""
    lead = fixture_lead("home_service", region=region)
    facts = facts_from_lead(lead)
    clean = render_preview(lead, settings)
    assert qa_for(lead, settings, clean)["passed"], region
    files = render_preview(lead, settings, copy=replace(deterministic_copy(facts), subheadline=claim))
    report = qa_for(lead, settings, files)
    assert not report["passed"]
    assert any(word in e for e in report["errors"]), report["errors"]


def test_qa_rejects_external_resources_and_wrong_phone(settings: Settings) -> None:
    lead = fixture_lead("home_service")
    html = render_preview(lead, settings)["index.html"]
    tampered = html.replace("</head>", '<script src="https://cdn.example.test/x.js"></script>'
                                       '<link rel="stylesheet" href="https://fonts.example.test/a.css"></head>')
    tampered = tampered.replace("tel:+16145550101", "tel:+16145550199", 1)
    report = qa_for(lead, settings, {"index.html": tampered})
    errors = " ".join(report["errors"])
    assert "external script request" in errors
    assert "link rel=stylesheet" in errors
    assert "tel links do not all match" in errors


def test_qa_rejects_missing_claim_bar_and_noindex(settings: Settings) -> None:
    lead = fixture_lead("auto")
    html = render_preview(lead, settings)["index.html"]
    stripped = re.sub(r'<aside id="claim-bar".*?</aside>', "", html, flags=re.DOTALL)
    stripped = stripped.replace('<meta name="robots" content="noindex, nofollow, noarchive">', "")
    errors = qa_for(lead, settings, {"index.html": stripped})["errors"]
    assert "claim bar missing" in errors and "preview must be noindex" in errors


def test_qa_checks_contrast_of_every_palette(settings: Settings) -> None:
    for key in professions.KEYS:
        pal = palette_for(professions.get(key))
        lead = fixture_lead("generic", profession=key, category=key)
        report = run_qa(render_preview(lead, settings), facts_from_lead(lead), palette=pal,
                        claim_url=claim_url_for(lead.slug, settings), canonical=preview_url(lead.slug, settings),
                        offer=render_mod.offer_summary(settings))
        assert report["passed"], (key, report["errors"])
    low = Palette(brand="#9fc5e8", brand_dark="#6fa8dc", accent="#ffe599", accent_ink="#ffffff")
    lead = fixture_lead("home_service")
    report = run_qa(render_preview(lead, settings), facts_from_lead(lead), palette=low,
                    claim_url=claim_url_for(lead.slug, settings), canonical=preview_url(lead.slug, settings))
    assert any(e.startswith("contrast white on brand ") for e in report["errors"])


def test_qa_nap_detects_jsonld_mismatch(settings: Settings) -> None:
    lead = fixture_lead("dental")
    html = render_preview(lead, settings)["index.html"]
    tampered = html.replace('"telephone":"+16145550101"', '"telephone":"+16145550199"')
    tampered = tampered.replace('"name":"Example Dental 3"', '"name":"Example Dental 3","aggregateRating":{}')
    errors = " ".join(qa_for(lead, settings, {"index.html": tampered})["errors"])
    assert "JSON-LD telephone does not match" in errors
    assert "unsupported keys ['aggregateRating']" in errors


# --------------------------------------------------------------------------------- deterministic copy


@pytest.mark.parametrize("key", professions.KEYS)
def test_deterministic_copy_is_localized_and_claim_free(key: str) -> None:
    lead = fixture_lead("generic", profession=key, category=key)
    facts = facts_from_lead(lead)
    assert facts.profession.key == key
    copy = deterministic_copy(facts)
    assert copy.source == "template" and copy.rejected == ()
    assert validate_copy(copy, facts, service_catalog(facts.profession)) == []
    assert "Exampleville" in copy.headline and "Exampleville" in copy.subheadline
    assert facts.name in copy.about and "(614) 555-0101" in copy.about
    assert len(copy.faqs) >= 3
    if facts.family in (Family.HOME_SERVICE, Family.DENTAL, Family.AUTO):
        assert len(copy.services) >= 3


def test_deterministic_headlines_are_profession_specific() -> None:
    headlines = set()
    for key in professions.KEYS:
        facts = facts_from_lead(fixture_lead("generic", profession=key, category=key))
        headlines.add(deterministic_copy(facts).headline)
    assert len(headlines) == len(professions.KEYS)


def test_catalog_service_names_are_not_claims(settings: Settings) -> None:
    # "Indoor air quality" names an HVAC service; the claim scan must not flag "quality" there.
    lead = fixture_lead("home_service", profession="hvac", category="hvac")
    files = render_preview(lead, settings)
    assert "Indoor air quality" in files["index.html"]
    assert qa_for(lead, settings, files)["passed"]


def test_unknown_profession_uses_generic_family() -> None:
    facts = facts_from_lead(fixture_lead("generic", profession=None, category=None))
    assert facts.profession.family is Family.GENERIC
    assert facts.profession.schema_type == "LocalBusiness"


def test_facts_normalize_listing_values() -> None:
    lead = fixture_lead("home_service", name="NORTH STAR PLUMBING LLC", city="EXAMPLEVILLE",
                        phone="+1 614.555.0142", email="not-an-email", lat=200.0)
    facts = facts_from_lead(lead)
    assert facts.name == "North Star Plumbing LLC"
    assert facts.city == "Exampleville"
    assert facts.phone_display == "(614) 555-0142" and facts.phone_e164 == "+16145550142"
    assert facts.email is None and facts.lat is None and facts.map_url is not None
    assert facts.map_url.startswith("https://www.openstreetmap.org/search?query=")
    gb = facts_from_lead(fixture_lead("generic", phone="020 7946 0018", country="GB"))
    assert gb.phone_e164 is None
    intl = facts_from_lead(fixture_lead("generic", phone="+44 20 7946 0018", country="GB"))
    assert intl.phone_e164 == "+442079460018"


# ------------------------------------------------------------------------------------------- tailwind


def _template_classes() -> set[str]:
    classes: set[str] = set()
    for path in (PREVIEWS_DIR / "templates").glob("*.j2"):
        text = path.read_text(encoding="utf-8")
        for attr in re.findall(r'class="([^"]*)"', text):
            static = re.sub(r"\{\{.*?\}\}|\{%.*?%\}", " ", attr)
            classes.update(static.split())
        for literal in re.findall(r"\{\{ '([\w-]+)' if .*? else '([\w-]+)' \}\}", text):
            classes.update(literal)
        for arg in re.findall(r"icon\('\w+', '([^']+)'\)", text):
            classes.update(arg.split())
    return classes


def _selector(cls: str) -> str:
    return "." + re.sub(r"([:./\[\]()%#,!])", r"\\\1", cls)


def test_compiled_tailwind_css_covers_every_template_class() -> None:
    css = (PREVIEWS_DIR / "static" / "preview.css").read_text(encoding="utf-8")
    assert css.startswith("/*! tailwindcss v4.")
    assert css.strip().count("\n") <= 1  # minified; only the licence comment ends with a newline
    missing = sorted(c for c in _template_classes() - {"group"} if _selector(c) not in css)
    assert not missing, f"rebuild the CSS (npm run build in wse/app/previews/tailwind): {missing}"
    assert "@import" not in css and "url(" not in css
    assert len(css.encode()) < 40_000


def test_tailwind_tooling_is_pinned_and_separate() -> None:
    tw = PREVIEWS_DIR / "tailwind"
    pkg = json.loads((tw / "package.json").read_text(encoding="utf-8"))
    assert pkg["private"] is True
    assert pkg["scripts"]["build"] == "tailwindcss --input ./input.css --output ../static/preview.css --minify"
    for name, version in pkg["devDependencies"].items():
        assert re.fullmatch(r"\d+\.\d+\.\d+", version), (name, version)
    lock = json.loads((tw / "package-lock.json").read_text(encoding="utf-8"))
    assert lock["packages"][""]["devDependencies"] == pkg["devDependencies"]
    source = (tw / "input.css").read_text(encoding="utf-8")
    assert '@import "tailwindcss" source(none);' in source and '@source "../templates";' in source


def test_page_inlines_the_compiled_css(settings: Settings) -> None:
    html = render_preview(fixture_lead("auto"), settings)["index.html"]
    css = (PREVIEWS_DIR / "static" / "preview.css").read_text(encoding="utf-8").strip()
    assert css in html
    assert re.search(r"<style>:root\{--brand:#[0-9a-f]{6};--brand-dark:#[0-9a-f]{6};--accent:#[0-9a-f]{6};"
                     r"--accent-ink:#[0-9a-f]{6}\}", html)
    assert len(html.encode()) < 60_000


# ---------------------------------------------------------------------------------------- screenshots


async def test_screenshot_returns_none_without_a_browser(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(shots_mod, "playwright_available", lambda: False)
    monkeypatch.setattr(shots_mod, "find_browser", lambda: None)
    assert await screenshot("<!doctype html><title>x</title>", tmp_path / "shots") is None
    assert (tmp_path / "shots" / "preview.html").is_file()


@pytest.mark.skipif(shots_mod.find_browser() is None, reason="no local Chrome/Chromium/Edge")
async def test_screenshot_with_local_browser(tmp_path: Path, settings: Settings,
                                             monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(shots_mod, "playwright_available", lambda: False)
    html = render_preview(fixture_lead("home_service"), settings)["index.html"]
    result = await screenshot(html, tmp_path, timeout_s=90)
    assert result is not None
    desktop, mobile = result
    for path, width in ((desktop, 1366), (mobile, 500)):
        head = path.read_bytes()[:24]
        assert head[:8] == b"\x89PNG\r\n\x1a\n"
        assert int.from_bytes(head[16:20], "big") == width


# -------------------------------------------------------------------------------------- build_preview


async def _persist(session: AsyncSession, family: str = "home_service", state: LeadState = LeadState.ACTIVE_NO_SITE,
                   **over: Any) -> BusinessLead:
    campaign = make_campaign()
    lead = make_lead(campaign, i=7, state=state, **{**FAMILY_LEADS[family], **over})
    session.add_all([campaign, lead])
    await session.commit()
    return lead


async def test_build_preview_stores_version_and_moves_state(session: AsyncSession, settings: Settings) -> None:
    lead = await _persist(session)
    preview = await build_preview(session, lead, settings)
    await session.commit()
    assert isinstance(preview, PreviewSite)
    assert preview.version == 1 and preview.qa_passed and preview.slug == lead.slug
    assert preview.template == "home_service" and preview.copy_source == "template"
    assert set(preview.files) == {"index.html"}
    assert preview.qa_report["state_change"] == "PREVIEW_BUILT"
    assert preview.qa_report["claim_url"] == f"http://localhost:8000/claim/{lead.slug}"
    assert lead.state == LeadState.PREVIEW_BUILT and lead.reason_code == ReasonCode.PREVIEW_OK
    moves = (await session.scalars(select(LeadTransition).where(LeadTransition.lead_id == lead.id))).all()
    assert [(m.from_state, m.to_state, m.reason_code) for m in moves] == [
        (LeadState.ACTIVE_NO_SITE, LeadState.PREVIEW_BUILT, "PREVIEW_OK")]

    again = await build_preview(session, lead, settings, claim_url="https://app.example.test/claim/x")
    await session.commit()
    assert again.version == 2 and again.qa_passed
    assert claim_href(again.files["index.html"]) == "https://app.example.test/claim/x"
    assert lead.state == LeadState.PREVIEW_BUILT
    count = len((await session.scalars(select(LeadTransition).where(LeadTransition.lead_id == lead.id))).all())
    assert count == 2  # PREVIEW_BUILT -> PREVIEW_BUILT rebuild self-loop recorded


async def test_build_preview_qa_failure_keeps_state(session: AsyncSession, settings: Settings) -> None:
    lead = await _persist(session)

    async def boastful(facts: PreviewFacts, profession: Profession, s: Settings) -> SiteCopy:
        base = deterministic_copy(facts)
        return replace(base, headline="The best licensed plumber in town", source="test:boastful",
                       faqs=(FaqItem("Do you guarantee your work?", "Yes, a lifetime guarantee."),))

    preview = await build_preview(session, lead, settings, copywriter=boastful)
    await session.commit()
    assert not preview.qa_passed and preview.version == 1
    assert preview.copy_source == "test:boastful"
    assert any("best" in e for e in preview.qa_report["errors"])
    assert preview.qa_report["reason_code"] == "PREVIEW_QA_FAILED"
    assert preview.qa_report["lead_reason_recorded"] is True
    assert lead.state == LeadState.ACTIVE_NO_SITE
    assert lead.reason_code == ReasonCode.PREVIEW_QA_FAILED
    moves = (await session.scalars(select(LeadTransition).where(LeadTransition.lead_id == lead.id))).all()
    assert moves == []


async def test_build_preview_later_state_stores_without_transition(session: AsyncSession,
                                                                   settings: Settings) -> None:
    lead = await _persist(session, "restaurant", state=LeadState.ENRICHED)
    preview = await build_preview(session, lead, settings)
    await session.commit()
    assert preview.qa_passed and preview.qa_report["state_change"] == "none"
    assert lead.state == LeadState.ENRICHED

    async def invents(facts: PreviewFacts, profession: Profession, s: Settings) -> SiteCopy:
        return replace(deterministic_copy(facts), about="Award-winning food since 1990.")

    failed = await build_preview(session, lead, settings, copywriter=invents)
    await session.commit()
    assert failed.version == 2 and not failed.qa_passed
    assert failed.qa_report["lead_reason_recorded"] is False
    assert lead.state == LeadState.ENRICHED and lead.reason_code is None


@pytest.mark.parametrize("state", [LeadState.DISCOVERED, LeadState.VERIFYING, LeadState.DISQUALIFIED,
                                   LeadState.CLOSED])
async def test_build_preview_refuses_unverified_or_terminal_leads(session: AsyncSession, settings: Settings,
                                                                  state: LeadState) -> None:
    lead = await _persist(session, state=state)
    with pytest.raises(ValueError, match="cannot build a preview"):
        await build_preview(session, lead, settings)
    assert (await session.scalars(select(PreviewSite))).all() == []


@pytest.mark.parametrize("kind, value", [
    (SuppressionKind.EMAIL, "owner7@example-plumbing.invalid"),
    (SuppressionKind.PHONE, "6145550107"),
    (SuppressionKind.DOMAIN, "example-plumbing.invalid"),
])
async def test_build_preview_refuses_a_suppressed_contact(session: AsyncSession, settings: Settings,
                                                          kind: SuppressionKind, value: str) -> None:
    """Regression: a business that opted out elsewhere (new lead id, same contact) gets no preview."""
    lead = await _persist(session)
    session.add(Suppression(kind=kind, value=value, reason="opt-out"))
    await session.commit()

    async def must_not_run(facts: PreviewFacts, profession: Profession, s: Settings) -> SiteCopy:
        raise AssertionError("no copy is generated for a suppressed lead")

    with pytest.raises(SuppressedLeadError) as info:
        await build_preview(session, lead, settings, copywriter=must_not_run)
    assert isinstance(info.value, ValueError)
    assert info.value.kind == kind and info.value.disqualified is True
    assert "example" not in str(info.value).lower()
    await session.commit()
    assert lead.state == LeadState.DISQUALIFIED and lead.reason_code == ReasonCode.SUPPRESSED
    assert (await session.scalars(select(PreviewSite))).all() == []


async def test_build_preview_ignores_unrelated_suppressions(session: AsyncSession, settings: Settings) -> None:
    lead = await _persist(session)
    session.add_all([Suppression(kind=SuppressionKind.EMAIL, value="someone@else.invalid", reason="x"),
                     Suppression(kind=SuppressionKind.PHONE, value="6145550199", reason="x"),
                     Suppression(kind=SuppressionKind.LEAD, value="0" * 32, reason="x")])
    await session.commit()
    preview = await build_preview(session, lead, settings)
    assert preview.qa_passed and lead.state == LeadState.PREVIEW_BUILT


async def test_build_preview_uses_the_copywriter_output(session: AsyncSession, settings: Settings) -> None:
    lead = await _persist(session, "auto")

    async def writer(facts: PreviewFacts, profession: Profession, s: Settings) -> SiteCopy:
        catalog = service_catalog(profession)
        return SiteCopy(headline="Car trouble in Exampleville?", subheadline=f"Call {facts.name}.",
                        about=f"{facts.name} fixes cars in Exampleville.",
                        services=(ServiceItem(catalog[0].name, "Finding the cause of a warning light."),),
                        faqs=(), source="anthropic:test-model")

    preview = await build_preview(session, lead, settings, copywriter=writer)
    assert preview.qa_passed, preview.qa_report["errors"]
    assert preview.copy_source == "anthropic:test-model"
    assert "Car trouble in Exampleville?" in preview.files["index.html"]


def test_preview_names_the_operator_and_is_never_presented_as_the_business(settings: Settings) -> None:
    """Regression: the bar said only "Free preview made for X", the footer said X "checks and confirms every
    detail", and the title presented the page as X's own site."""
    lead = fixture_lead("home_service")
    named = replace(settings, operator_business_name="Owner Web Studio LLC")  # "Owner" alone reads as a claim
    html = render_preview(lead, named)["index.html"]
    assert "made for <strong>Example Plumbing 1</strong> by Owner Web Studio LLC." in html
    assert "unofficial sample made by Owner Web Studio LLC, not by Example Plumbing 1" in html
    assert qa_for(lead, named, {"index.html": html})["passed"]

    old_bar = html.replace("Unofficial free preview made for", "Free preview made for")
    assert "claim bar must say the preview is unofficial and not from the business" in \
        qa_for(lead, named, {"index.html": old_bar})["errors"]
    old_title = html.replace("<title>Unofficial preview: ", "<title>")
    assert "title must say the page is an unofficial preview" in \
        qa_for(lead, named, {"index.html": old_title})["errors"]


def test_claim_bar_states_the_offer_and_qa_allows_only_that_price(settings: Settings) -> None:
    """The price is on the preview so a business never meets it first at checkout; QA accepts our offer text and
    still refuses any other price on the page."""
    lead = fixture_lead("home_service")
    files = render_preview(lead, settings)
    assert "Managed site, no setup fee: $99.00 a month" in files["index.html"]
    assert qa_for(lead, settings, files)["passed"]
    tampered = {"index.html": files["index.html"].replace("</main>", "<p>Only $49 a month!</p></main>", 1)}
    assert not qa_for(lead, settings, tampered)["passed"]
