"""Phase 3 site probes, listed-URL classification and candidate domains (offline)."""
from __future__ import annotations

import asyncio
import threading
import time
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any

import pytest

from tests.app.factories import make_campaign, make_lead
from tests.app.test_phase3_support import (
    PARKED_PAGE,
    UNRELATED_PAGE,
    FakeResolver,
    LocalWeb,
    Route,
    business_page,
    make_client,
)
from wse.app.settings import Settings
from wse.app.verify import sites as sites_mod
from wse.app.verify.candidates import (
    MAX_CANDIDATES,
    Candidate,
    LocalDomainIndex,
    candidate_domains,
    candidate_labels,
    default_domain_index,
    scan_candidates,
    state_code,
)
from wse.app.verify.net import DnsStatus
from wse.app.verify.sites import (
    BusinessFacts,
    ListedCheck,
    ListedKind,
    Verdict,
    check_listed,
    classify_listed_url,
    external_kind,
    parent_site,
    parking_hits,
    probe_site,
    profile_urls,
    provenance_brand,
    site_key,
    site_root,
)
from wse.verify.page import parse

ACME = BusinessFacts(name="Acme Plumbing", city="Exampleville", region="OH", trade="plumbing", profession="plumber",
                     value_tier=5, phone_key="6145550101")
PHONE = "(614) 555-0101"


@pytest.fixture
async def web() -> AsyncIterator[LocalWeb]:
    server = LocalWeb()
    await server.start()
    yield server
    await server.stop()


async def probe(settings: Settings, web: LocalWeb, domain: str, resolver: FakeResolver | None = None,
                **kw: Any) -> Any:
    async with make_client(settings, web, resolver or FakeResolver()) as client:
        return await probe_site(client, ACME, domain, **kw)


# ----------------------------------------------------------------------------------- business facts


def test_facts_from_lead_resolve_profession_and_trade() -> None:
    campaign = make_campaign()
    lead = make_lead(campaign, 7, email="owner@acme-plumbing.test", country="us")
    facts = BusinessFacts.from_lead(lead)
    assert facts.profession == "plumber"
    assert facts.trade == "plumbing"
    assert facts.value_tier == 5
    assert facts.phone_key == "6145550107"
    assert facts.phone_display == "614-555-0107"
    assert facts.email_domain == "acme-plumbing.test"
    assert facts.country == "US"
    free = BusinessFacts.from_lead(make_lead(campaign, 8, email="someone@gmail.com", profession=None,
                                             category="restaurant"))
    assert free.email_domain == ""  # free-mail domains are never candidate sites
    assert free.profession == "restaurant" and free.trade == ""


# ------------------------------------------------------------------------------------------ probes


async def test_first_party_site_by_phone_and_name(settings: Settings, web: LocalWeb) -> None:
    web.page("acme.test", business_page("Acme Plumbing", phone=PHONE, city="Exampleville"))
    result = await probe(settings, web, "acme.test")
    assert result.verdict is Verdict.FIRST_PARTY
    assert result.identity == "verified_first_party"
    assert result.signals["phone_match"] is True
    assert result.final_url == "http://acme.test/"
    # https was tried first and refused (an http-only site), then plain http answered.
    assert result.attempts[0]["error"] == "connection_refused"


async def test_closed_tls_handshake_still_falls_back_to_http(settings: Settings, web: LocalWeb) -> None:
    web.https = "eof"
    web.page("acme.test", business_page("Acme Plumbing", phone=PHONE, city="Exampleville"))
    result = await probe(settings, web, "acme.test")
    assert result.verdict is Verdict.FIRST_PARTY
    assert result.attempts[0]["error"] == "tls_handshake_eof"


@pytest.mark.parametrize(("https", "verdict"), [("eof", Verdict.TRANSIENT), ("bad_cert", Verdict.UNVERIFIABLE)])
async def test_tls_trouble_behind_an_https_redirect_is_never_broken(settings: Settings, web: LocalWeb, https: str,
                                                                   verdict: Verdict) -> None:
    # http:// forwards to https:// as usual; only the TLS handshake fails (a closed handshake, or a
    # chain that browsers complete through AIA but OpenSSL cannot verify).
    web.https = https
    web.redirect("acme.test", "https://acme.test/", status=301)
    result = await probe(settings, web, "acme.test")
    assert result.verdict is verdict
    assert {a.get("error") for a in result.attempts} >= {"tls_handshake_eof" if https == "eof"
                                                          else "tls_invalid_certificate"}


async def test_redirect_to_a_nonstandard_port_is_unverifiable(settings: Settings, web: LocalWeb) -> None:
    web.redirect("acme.test", "http://acme.test:8080/", status=301)
    result = await probe(settings, web, "acme.test")
    assert result.verdict is Verdict.UNVERIFIABLE
    assert result.error == "nonstandard_port"


async def test_phone_on_contact_page_confirms_identity(settings: Settings, web: LocalWeb) -> None:
    web.page("acme.test", business_page("Acme Plumbing", city="Exampleville", links=[("/contact", "Contact us")]))
    web.page("acme.test", business_page("Contact Acme Plumbing", phone=PHONE), path="/contact")
    result = await probe(settings, web, "acme.test")
    assert result.verdict is Verdict.FIRST_PARTY
    assert ("acme.test", "/contact") in web.requests


async def test_parked_page(settings: Settings, web: LocalWeb) -> None:
    web.page("acme.test", PARKED_PAGE)
    assert (await probe(settings, web, "acme.test")).verdict is Verdict.PARKED


async def test_registrar_parking_phrase(settings: Settings, web: LocalWeb) -> None:
    web.page("acme.test", "<html><title>acme.test</title><body>This domain is parked free of charge. "
                          "Related searches: plumbing</body></html>")
    result = await probe(settings, web, "acme.test")
    assert result.verdict is Verdict.PARKED


async def test_sale_page_titled_with_the_domain_is_parked(settings: Settings, web: LocalWeb) -> None:
    # The domain's own name repeats the business name's tokens; that is not evidence of a live site.
    web.page("acme-plumbing.test", "<html><title>Acme-Plumbing.test is for sale</title><body>"
                                   "<h1>acme-plumbing.test</h1><p>Buy this domain. Make an offer on this domain today."
                                   "</p></body></html>")
    result = await probe(settings, web, "acme-plumbing.test")
    assert result.verdict is Verdict.PARKED
    assert result.signals["parking"] == "sale_or_parking"


async def test_live_site_mentioning_coming_soon_is_not_parked(settings: Settings, web: LocalWeb) -> None:
    # Call tracking on the home page, the listing phone only on the contact page.
    home = ("<html><head><title>Acme Plumbing | Exampleville plumber</title></head><body><h1>Acme Plumbing</h1>"
            "<p>Plumbing repair and drain cleaning in Exampleville since 1998. Call (614) 555-0199. "
            'Our second location is coming soon!</p><a href="/contact">Contact us</a></body></html>')
    web.page("acmeplumbing.test", home)
    web.page("acmeplumbing.test", business_page("Acme Plumbing", phone=PHONE, city="Exampleville"), path="/contact")
    result = await probe(settings, web, "acmeplumbing.test")
    assert result.verdict is Verdict.FIRST_PARTY
    assert result.identity == "verified_first_party"
    assert ("acmeplumbing.test", "/contact") in web.requests


async def test_placeholder_phrase_with_the_business_name_is_ambiguous(settings: Settings, web: LocalWeb) -> None:
    web.page("acme.test", "<html><title>Acme Plumbing</title><body><h1>Acme Plumbing</h1>"
                          "<p>Our new website is coming soon!</p></body></html>")
    result = await probe(settings, web, "acme.test")
    assert result.verdict is Verdict.AMBIGUOUS  # never a PARKED claim while the page names the business
    assert result.signals["parking_phrase_ignored"] is True


async def test_placeholder_without_identity_is_parked(settings: Settings, web: LocalWeb) -> None:
    web.page("acme.test", "<html><title>Welcome to nginx!</title><body><h1>Welcome to nginx!</h1>"
                          "<p>If you see this page, the nginx web server is installed. It works!</p></body></html>")
    result = await probe(settings, web, "acme.test")
    assert result.verdict is Verdict.PARKED
    assert result.signals["parking"] == "placeholder"


async def test_one_generic_phrase_is_not_parking(settings: Settings, web: LocalWeb) -> None:
    page = ("<html><title>Northwind Bakery</title><body><h1>Northwind Bakery</h1><p>Fresh bread daily in "
            "Lakeside. Call 212-555-0199. Related searches: sourdough, rye, croissants.</p>"
            "<p>Shop at jordan.com for shoes.</p></body></html>")
    web.page("northwind.test", page)
    result = await probe(settings, web, "northwind.test")
    assert result.verdict is Verdict.UNRELATED
    assert parking_hits([parse(page)]).any is False  # "dan.com" inside "jordan.com" is not a phrase


def test_parking_tiers() -> None:
    lander = parse("<html><body>Sponsored listings. Related searches: plumbing, drains</body></html>")
    assert parking_hits([lander]).sale_signature  # two generic phrases together: a parking lander
    assert parking_hits([parse("<html><body>This domain is for sale</body></html>")]).sale_signature
    soon = parking_hits([parse("<html><body>Website coming soon</body></html>")])
    assert soon.placeholder and not soon.sale_signature


async def test_js_shell_on_the_name_domain_is_unverifiable(settings: Settings, web: LocalWeb) -> None:
    web.page("acmeplumbing.test", '<!doctype html><html><head><title>Home</title></head><body><div id="root"></div>'
                                  '<script src="/static/js/main.3f2a.js"></script></body></html>')
    result = await probe(settings, web, "acmeplumbing.test")
    assert result.verdict is Verdict.UNVERIFIABLE  # live, but nothing to judge: never "unrelated"
    assert result.identity == "thin_page"
    assert not result.page_judged


async def test_deep_link_to_a_profile_lets_the_home_page_decide(settings: Settings, web: LocalWeb) -> None:
    web.page("acme.test", business_page("Acme Plumbing", phone=PHONE, city="Exampleville"))
    web.redirect("acme.test", "https://www.facebook.com/acmeplumbing", path="/fb")
    result = await probe(settings, web, "acme.test", start_url="http://acme.test/fb")
    assert result.verdict is Verdict.FIRST_PARTY
    assert result.signals["deep_link_redirect"] == "social"


async def test_deep_link_to_a_profile_on_a_dead_home_is_social(settings: Settings, web: LocalWeb) -> None:
    web.redirect("acme.test", "https://www.facebook.com/acmeplumbing", path="/fb")  # "/" is 404
    result = await probe(settings, web, "acme.test", start_url="http://acme.test/fb")
    assert result.verdict is Verdict.SOCIAL


async def test_redirect_to_marketplace_is_parked(settings: Settings, web: LocalWeb) -> None:
    web.redirect("acme.test", "https://sedo.com/search/details/?domain=acme.test")
    result = await probe(settings, web, "acme.test")
    assert result.verdict is Verdict.PARKED
    assert result.final_url.startswith("https://sedo.com/")


async def test_redirect_to_social_profile(settings: Settings, web: LocalWeb) -> None:
    web.redirect("acme.test", "https://www.facebook.com/acmeplumbing")
    result = await probe(settings, web, "acme.test")
    assert result.verdict is Verdict.SOCIAL


async def test_unrelated_site(settings: Settings, web: LocalWeb) -> None:
    web.page("northwind.test", UNRELATED_PAGE)
    assert (await probe(settings, web, "northwind.test")).verdict is Verdict.UNRELATED


async def test_name_without_corroboration_is_ambiguous(settings: Settings, web: LocalWeb) -> None:
    web.page("acmeplumbing.test", "<html><title>Welcome</title><body><p>Plumbing and drain service.</p></body></html>")
    result = await probe(settings, web, "acmeplumbing.test")
    assert result.verdict is Verdict.AMBIGUOUS


async def test_nxdomain_is_broken_without_further_attempts(settings: Settings, web: LocalWeb) -> None:
    resolver = FakeResolver()
    result = await probe(settings, web, "gone.test", resolver)
    assert result.verdict is Verdict.BROKEN
    assert result.error == "dns_nxdomain"
    assert len(result.attempts) == 1  # RFC 8020: nothing exists below an NXDOMAIN name
    assert set(resolver.calls) == {"gone.test"}


@pytest.mark.parametrize(("status", "verdict"), [(404, Verdict.BROKEN), (410, Verdict.BROKEN),
                                                 (503, Verdict.TRANSIENT), (403, Verdict.UNVERIFIABLE)])
async def test_failure_verdicts(settings: Settings, web: LocalWeb, status: int, verdict: Verdict) -> None:
    web.add("acme.test", "/", Route(status=status, body="error"))
    result = await probe(settings, web, "acme.test")
    assert result.verdict is verdict
    assert result.status == status


async def test_servfail_is_transient_not_broken(settings: Settings, web: LocalWeb) -> None:
    resolver = FakeResolver({"flaky.test": DnsStatus.SERVFAIL, "www.flaky.test": DnsStatus.SERVFAIL})
    result = await probe(settings, web, "flaky.test", resolver)
    assert result.verdict is Verdict.TRANSIENT


async def test_www_host_used_when_apex_has_no_address(settings: Settings, web: LocalWeb) -> None:
    web.page("www.acme.test", business_page("Acme Plumbing", phone=PHONE))
    resolver = FakeResolver({"acme.test": DnsStatus.NODATA})
    result = await probe(settings, web, "acme.test", resolver)
    assert result.verdict is Verdict.FIRST_PARTY
    assert result.final_url == "http://www.acme.test/"


def test_external_kinds() -> None:
    assert external_kind("https://m.facebook.com/acme") is Verdict.SOCIAL
    assert external_kind("https://www.yelp.com/biz/acme") is Verdict.DIRECTORY
    assert external_kind("https://www.hugedomains.com/domain_profile.cfm?d=acme") is Verdict.PARKED
    assert external_kind("https://acme.test/") is None
    assert external_kind("https://maps.google.com/?cid=1") is Verdict.DIRECTORY
    # Google Sites is a website builder under google.com, not a directory; its sign-in wall is private.
    assert external_kind("https://sites.google.com/view/acmeplumbing") is None
    assert external_kind("https://accounts.google.com/ServiceLogin") is Verdict.UNVERIFIABLE


def test_site_keys_and_roots() -> None:
    assert site_key("https://www.acme.test/contact") == "acme.test"
    assert site_key("shop.acme.test") == "shop.acme.test"  # never the registrable parent
    assert site_key("https://sites.google.com/view/AcmePlumbing/contact") == "sites.google.com/view/acmeplumbing"
    assert site_root("https://sites.google.com/view/acme/contact?x=1") == "https://sites.google.com/view/acme"
    assert site_root("https://pipes.wixsite.com/acme/services") == "https://pipes.wixsite.com/acme"
    assert site_root("https://www.acme.test/a/b") == "https://www.acme.test/"


async def test_listed_google_site_is_probed_without_the_hosts_home(settings: Settings, web: LocalWeb) -> None:
    web.page("sites.google.com", business_page("Acme Plumbing", phone=PHONE), path="/view/acmeplumbing")
    web.page("sites.google.com", UNRELATED_PAGE)
    async with make_client(settings, web, FakeResolver()) as client:
        check = await check_listed(client, ACME, "https://sites.google.com/view/acmeplumbing")
    assert check.kind is ListedKind.SITE
    assert check.probe is not None and check.probe.verdict is Verdict.FIRST_PARTY
    assert web.hits("sites.google.com") == 1 and ("sites.google.com", "/") not in web.requests


async def test_deleted_google_site_is_broken_not_googles_home(settings: Settings, web: LocalWeb) -> None:
    web.page("sites.google.com", UNRELATED_PAGE)  # only Google's own home page exists
    async with make_client(settings, web, FakeResolver()) as client:
        check = await check_listed(client, ACME, "https://sites.google.com/view/acmeplumbing")
    assert check.probe is not None and check.probe.verdict is Verdict.BROKEN
    assert ("sites.google.com", "/") not in web.requests


def test_parent_of_a_listed_subdomain() -> None:
    assert parent_site(ListedCheck(kind=ListedKind.SITE, url="http://shop.acme.test/")) == "acme.test"
    assert parent_site(ListedCheck(kind=ListedKind.SITE, url="http://www.acme.test/")) is None
    assert parent_site(ListedCheck(kind=ListedKind.SITE, url="https://sites.google.com/view/acme")) is None
    assert parent_site(ListedCheck(kind=ListedKind.SITE, url="https://acme.wixsite.com/acme")) is None
    assert parent_site(ListedCheck(kind=ListedKind.EMPTY)) is None
    assert parent_site(ListedCheck(kind=ListedKind.SITE, url="http://93.184.216.34/")) is None


# -------------------------------------------------------------------------------------- listed URL


@pytest.mark.parametrize(("raw", "kind"), [
    (None, ListedKind.EMPTY), ("", ListedKind.EMPTY), ("  ", ListedKind.EMPTY), ("N/A", ListedKind.INVALID),
    ("facebook.com/acmeplumbing", ListedKind.SOCIAL), ("https://www.instagram.com/acme/", ListedKind.SOCIAL),
    ("https://www.yelp.com/biz/acme-plumbing", ListedKind.DIRECTORY), ("acme.test", ListedKind.SITE),
    ("https://www.facebook.com/acme https://acme.test/", ListedKind.SITE),
    ("https://www.facebook.com/acme; https://www.yelp.com/biz/acme", ListedKind.SOCIAL),
    ("https://sites.google.com/view/acmeplumbing", ListedKind.SITE),
    ("sites.google.com/view/acmeplumbing", ListedKind.SITE),
    ("https://www.google.com/maps/place/acme", ListedKind.DIRECTORY),
])
def test_classify_listed_url(raw: str | None, kind: ListedKind) -> None:
    assert classify_listed_url(raw)[0] is kind


def test_google_sites_are_not_profiles() -> None:
    assert profile_urls(["https://sites.google.com/view/acme", "https://www.facebook.com/acme"]) == [
        "https://www.facebook.com/acme"]


async def test_check_listed_probes_the_given_path_first(settings: Settings, web: LocalWeb) -> None:
    web.page("acme.test", business_page("Acme Plumbing", phone=PHONE), path="/plumbing")
    async with make_client(settings, web, FakeResolver()) as client:
        check = await check_listed(client, ACME, "http://acme.test/plumbing")
    assert check.kind is ListedKind.SITE and check.domain == "acme.test"
    assert check.probe is not None and check.probe.verdict is Verdict.FIRST_PARTY
    assert web.requests[0] == ("acme.test", "/plumbing")


async def test_check_listed_social_makes_no_request(settings: Settings, web: LocalWeb) -> None:
    async with make_client(settings, web, FakeResolver()) as client:
        check = await check_listed(client, ACME, "https://www.facebook.com/acmeplumbing")
    assert check.kind is ListedKind.SOCIAL and check.probe is None
    assert check.outcome == "social"
    assert web.requests == []


# -------------------------------------------------------------------------------- candidate domains


def test_state_codes() -> None:
    assert state_code("OH") == "oh"
    assert state_code("Ohio") == "oh"
    assert state_code("US-TX") == "tx"
    assert state_code("new york") == "ny"
    assert state_code("Ontario") == ""
    assert state_code("") == ""


def test_labels_use_the_leads_state_not_ohio() -> None:
    texas = BusinessFacts(name="Lone Star Plumbing LLC", city="Austin", region="TX", trade="plumbing")
    labels = dict(candidate_labels(texas))
    assert "lonestarplumbing" in labels
    assert "lonestarplumbingtx" in labels
    assert not any(label.endswith(("oh", "ohio")) for label in labels)
    ohio = dict(candidate_labels(ACME))
    assert "acmeplumbingoh" in ohio


def test_candidate_domains_order_dedupe_and_cap() -> None:
    facts = BusinessFacts(name="Acme Plumbing", city="Exampleville", region="OH", trade="plumbing",
                          email_domain="mail.acme-plumbing.test")
    labels = candidate_labels(facts)
    hits = [Candidate("acmeplumbing.co", "acmeplumbing", "full", "cc_index"),
            Candidate("acmeplumbing.com", "acmeplumbing", "full", "cc_index")]
    out = candidate_domains(facts, labels, hits, exclude=["acmeplumbing.net"])
    domains = [c.domain for c in out]
    assert domains[0] == "acme-plumbing.test" and out[0].source == "email"
    assert domains[1:3] == ["acmeplumbing.co", "acmeplumbing.com"]
    assert "acmeplumbing.net" not in domains
    assert len(domains) == len(set(domains)) <= MAX_CANDIDATES


def test_a_probed_subdomain_never_hides_its_parent() -> None:
    labels = candidate_labels(ACME)
    out = [c.domain for c in candidate_domains(ACME, labels, exclude=["shop.acmeplumbing.com"])]
    assert "acmeplumbing.com" in out  # only the exact host that was probed is skipped
    seeded = candidate_domains(ACME, labels, exclude=["shop.joes-pipes.test"], seeds=["joes-pipes.test"])
    assert (seeded[0].domain, seeded[0].source) == ("joes-pipes.test", "listed")


async def test_scan_finds_a_first_party_candidate(settings: Settings, web: LocalWeb) -> None:
    web.page("acmeplumbing.com", business_page("Acme Plumbing", phone=PHONE, city="Exampleville"))
    web.page("www.acmeplumbing.net", UNRELATED_PAGE)
    resolver = FakeResolver({"acmeplumbing.net": DnsStatus.NODATA, "acmeplumbing.us": DnsStatus.SERVFAIL})
    async with make_client(settings, web, resolver) as client:
        scan = await scan_candidates(client, client.resolver, ACME)
    assert scan.dns["acmeplumbing.com"] == "ok"
    assert scan.dns["acmeplumbing.net"] == "www_ok"
    assert scan.dns["acmeplumbing.us"] == "servfail"
    verdicts = {p.target: p.verdict for p in scan.probes}
    assert verdicts == {"acmeplumbing.com": Verdict.FIRST_PARTY, "acmeplumbing.net": Verdict.UNRELATED}
    assert scan.transient_dns == 1
    assert 0.9 < scan.completeness < 1.0
    detail = scan.detail()
    assert detail["candidates"][0]["domain"] == "acmeplumbing.com"
    assert scan.index_used is False


async def test_scan_with_no_resolving_candidate(settings: Settings) -> None:
    async with make_client(settings, None, FakeResolver()) as client:
        scan = await scan_candidates(client, client.resolver, ACME)
    assert scan.probes == []
    assert set(scan.dns.values()) == {"nxdomain"}
    assert scan.completeness == 1.0


def _parquet(path: Path, columns: tuple[str, str, str], rows: list[tuple[str, str, int]]) -> Path:
    """A tiny index file in the test's temp dir, in the engine's schema (label, tld|platform, hosts)."""
    import duckdb

    con = duckdb.connect()
    con.execute(f"CREATE TABLE t({columns[0]} VARCHAR, {columns[1]} VARCHAR, {columns[2]} INTEGER)")
    con.executemany("INSERT INTO t VALUES (?, ?, ?)", rows)
    con.execute(f"COPY t TO '{path.as_posix()}' (FORMAT PARQUET)")
    con.close()
    return path


async def test_local_common_crawl_index_lookup(tmp_path: Path) -> None:
    domains = _parquet(tmp_path / "cc-domains.parquet", ("label", "tld", "hosts"),
                       [("acmeplumbing", "com", 3), ("acmeplumbing", "biz", 1), ("zzzother", "com", 1)])
    builders = _parquet(tmp_path / "cc-builders.parquet", ("label", "platform", "hosts"),
                        [("acmeplumbing", "wixsite.com", 1)])
    index = LocalDomainIndex(domains, builders)
    assert index.available
    found = await index.lookup(candidate_labels(ACME))
    by_domain = {c.domain: c.source for c in found}
    assert by_domain == {"acmeplumbing.com": "cc_index", "acmeplumbing.biz": "cc_index",
                         "acmeplumbing.wixsite.com": "cc_builder"}
    assert not LocalDomainIndex(tmp_path / "missing.parquet").available


def test_default_index_absent_in_a_fresh_data_dir() -> None:
    assert default_domain_index() is None


async def test_scan_consults_the_index(settings: Settings, web: LocalWeb, tmp_path: Path) -> None:
    domains = _parquet(tmp_path / "cc.parquet", ("label", "tld", "hosts"), [("acmeplumbing", "pro", 2)])
    web.page("acmeplumbing.pro", business_page("Acme Plumbing", phone=PHONE))
    async with make_client(settings, web, FakeResolver()) as client:
        scan = await scan_candidates(client, client.resolver, ACME, index=LocalDomainIndex(domains))
    assert scan.index_used
    assert scan.candidates[0].domain == "acmeplumbing.pro"
    assert [p.verdict for p in scan.probes] == [Verdict.FIRST_PARTY]


def test_brand_from_provenance() -> None:
    assert provenance_brand({"brand": " Pipewell "}) == "Pipewell"
    assert provenance_brand({"sources": {"osm": [{"id": "n1"}], "overture": [{"id": "o1", "brand": "Pipewell"}]}}) \
        == "Pipewell"
    assert provenance_brand({"sources": {"overture": [{"brand": None}]}}) is None
    lead = make_lead(make_campaign(), 3, provenance={"sources": {"overture": [{"brand": "Pipewell"}]}})
    assert BusinessFacts.from_lead(lead).brand == "Pipewell"


class _SlowWork:
    """Wraps a CPU step with a blocking sleep and records the threads it ran on and its concurrency."""

    def __init__(self, func: Any, delay_s: float) -> None:
        self.func, self.delay_s = func, delay_s
        self.threads: list[int] = []
        self.active = self.max_active = 0
        self._lock = threading.Lock()

    def __call__(self, *args: Any, **kw: Any) -> Any:
        with self._lock:
            self.threads.append(threading.get_ident())
            self.active += 1
            self.max_active = max(self.max_active, self.active)
        try:
            time.sleep(self.delay_s)
            return self.func(*args, **kw)
        finally:
            with self._lock:
                self.active -= 1


async def test_page_parsing_and_identity_run_off_the_event_loop(settings: Settings, web: LocalWeb,
                                                                monkeypatch: pytest.MonkeyPatch) -> None:
    # Regression: parse() and the identity classifier ran inline (about 0.6 s on a 1.5 MB page), stalling
    # every other fetch on the loop while their timeouts kept running.
    slow_parse = _SlowWork(parse, 0.3)
    slow_judge = _SlowWork(sites_mod.judge_identity, 0.2)
    monkeypatch.setattr(sites_mod, "parse", slow_parse)
    monkeypatch.setattr(sites_mod, "judge_identity", slow_judge)
    web.page("acme.test", business_page("Acme Plumbing", city="Exampleville", links=[("/contact", "Contact")]))
    web.page("acme.test", business_page("Acme Plumbing", phone=PHONE), path="/contact")
    ticks: list[float] = []

    async def ticker() -> None:
        while True:
            ticks.append(time.monotonic())
            await asyncio.sleep(0.01)

    task = asyncio.create_task(ticker())
    try:
        result = await probe(settings, web, "acme.test")
    finally:
        task.cancel()
    assert result.verdict is Verdict.FIRST_PARTY and result.identity == "verified_first_party"
    assert len(slow_parse.threads) == 2 and len(slow_judge.threads) == 2  # home page, then with the contact page
    loop_thread = threading.get_ident()
    assert loop_thread not in slow_parse.threads + slow_judge.threads
    # The loop kept running (inline, each page would have stalled it for 0.5 s: 0.3 s parse + 0.2 s judge).
    assert max(b - a for a, b in zip(ticks, ticks[1:], strict=False)) < 0.25


async def test_offloaded_parsing_is_bounded_and_deterministic(settings: Settings, web: LocalWeb,
                                                              monkeypatch: pytest.MonkeyPatch) -> None:
    kinds = [business_page("Acme Plumbing", phone=PHONE), business_page("Acme Plumbing", city="Exampleville"),
             PARKED_PAGE, UNRELATED_PAGE]
    pages = {f"acme{i}.test": kinds[i % len(kinds)] for i in range(12)}
    record = ACME.identity_record()
    # Reference: the same pure judgement made inline, before the monkeypatch slows the pool's work down.
    inline = {host: sites_mod.judge_identity(record, parse(html), host) for host, html in pages.items()}
    slow_parse = _SlowWork(parse, 0.05)
    monkeypatch.setattr(sites_mod, "parse", slow_parse)
    for host, html in pages.items():
        web.page(host, html)
    async with make_client(settings, web, FakeResolver()) as client:
        first = await asyncio.gather(*(probe_site(client, ACME, host, follow_contact=False) for host in pages))
        again = await asyncio.gather(*(probe_site(client, ACME, host, follow_contact=False) for host in pages))
    assert 1 <= slow_parse.max_active <= sites_mod.CPU_WORKERS
    assert [(p.identity, p.signals) for p in first] == [inline[host] for host in pages]
    assert [(p.verdict, p.identity, p.signals) for p in first] == [(p.verdict, p.identity, p.signals) for p in again]
    assert {p.verdict for p in first} == {Verdict.FIRST_PARTY, Verdict.PARKED, Verdict.UNRELATED}


async def test_franchisor_site_is_not_the_local_business(settings: Settings, web: LocalWeb) -> None:
    facts = BusinessFacts(name="Pipewell Plumbing of Exampleville", city="Exampleville", region="OH",
                          trade="plumbing", phone_key="6145550101", brand="Pipewell")
    web.page("pipewell.test", business_page("Pipewell Plumbing", phone=PHONE, title="Pipewell Plumbing | Nationwide"))
    async with make_client(settings, web, FakeResolver()) as client:
        result = await probe_site(client, facts, "pipewell.test")
    assert result.identity == "franchise_or_brand"
    assert result.verdict is Verdict.UNRELATED
