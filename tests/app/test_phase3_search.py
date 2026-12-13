"""Phase 3 optional search verification: Serper and Brave through httpx.MockTransport (offline)."""
from __future__ import annotations

import dataclasses
import json
import logging
from collections.abc import AsyncIterator, Callable
from typing import Any

import httpx
import pytest

from tests.app.test_phase3_support import FakeResolver, LocalWeb, business_page, make_client
from wse.app.settings import Settings
from wse.app.verify.search import (
    BRAVE_COST_USD,
    BRAVE_URL,
    SERPER_COST_USD,
    SERPER_URL,
    BraveSearch,
    SearchHit,
    SearchResponse,
    SerperSearch,
    candidate_sites,
    search_check,
    search_from_settings,
    search_queries,
)
from wse.app.verify.sites import BusinessFacts, Verdict

#: These call paid providers directly, so they need the spend scope production code always opens.
pytestmark = pytest.mark.usefixtures("paid_scope")

FAKE_KEY = "test-key-not-real-123"
ACME = BusinessFacts(name="Acme Plumbing", city="Exampleville", region="OH", trade="plumbing", phone_key="6145550101")


async def _no_sleep(_s: float) -> None:
    return None


def mock(handler: Callable[[httpx.Request], httpx.Response]) -> httpx.AsyncClient:
    return httpx.AsyncClient(transport=httpx.MockTransport(handler))


@pytest.fixture
async def web() -> AsyncIterator[LocalWeb]:
    server = LocalWeb()
    await server.start()
    yield server
    await server.stop()


async def test_serper_request_shape_and_parsing() -> None:
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(200, json={"organic": [
            {"title": "Acme Plumbing - Exampleville", "link": "https://acme.test/", "position": 1},
            {"title": "no link"}, {"title": "Yelp", "link": "https://www.yelp.com/biz/acme"}]})

    async with mock(handler) as client:
        provider = SerperSearch(FAKE_KEY, client=client)
        response = await provider.search('"Acme Plumbing" "Exampleville"', kind="name_city")
    request = seen[0]
    assert request.method == "POST" and str(request.url) == SERPER_URL
    assert request.headers["X-API-KEY"] == FAKE_KEY
    assert json.loads(request.content) == {"q": '"Acme Plumbing" "Exampleville"', "gl": "us", "hl": "en", "num": 10}
    assert response.ok and response.cost_usd == SERPER_COST_USD
    assert response.hits == [SearchHit("https://acme.test/", "Acme Plumbing - Exampleville", 1),
                             SearchHit("https://www.yelp.com/biz/acme", "Yelp", 3)]


async def test_brave_request_shape_and_parsing() -> None:
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(200, json={"web": {"results": [
            {"title": "Acme Plumbing", "url": "https://acme.test/contact", "description": "Call us"}]}})

    async with mock(handler) as client:
        response = await BraveSearch(FAKE_KEY, client=client).search('"614-555-0101"', kind="phone")
    request = seen[0]
    assert request.method == "GET"
    assert str(request.url).split("?")[0] == BRAVE_URL
    assert dict(request.url.params) == {"q": '"614-555-0101"', "count": "20", "country": "US"}
    assert request.headers["X-Subscription-Token"] == FAKE_KEY
    assert response.ok and response.cost_usd == BRAVE_COST_USD
    assert [h.url for h in response.hits] == ["https://acme.test/contact"]


async def test_rate_limit_is_retried_and_billed_once() -> None:
    replies = [httpx.Response(429), httpx.Response(503), httpx.Response(200, json={"organic": []})]

    async with mock(lambda request: replies.pop(0)) as client:
        response = await SerperSearch(FAKE_KEY, client=client, max_retries=3, sleep=_no_sleep).search("q")
    assert response.ok and response.attempts == 3
    assert response.cost_usd == SERPER_COST_USD


async def test_persistent_5xx_is_transient_and_free() -> None:
    async with mock(lambda request: httpx.Response(502)) as client:
        response = await BraveSearch(FAKE_KEY, client=client, max_retries=2, sleep=_no_sleep).search("q")
    assert not response.ok and response.transient
    assert response.outcome == "transient" and response.attempts == 3 and response.cost_usd == 0.0


async def test_timeouts_are_transient() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ReadTimeout("slow", request=request)

    async with mock(handler) as client:
        response = await SerperSearch(FAKE_KEY, client=client, max_retries=1, sleep=_no_sleep).search("q")
    assert response.error == "timeout" and response.transient and response.attempts == 2


async def test_bad_key_is_not_retried() -> None:
    calls: list[int] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(1)
        return httpx.Response(403, json={"message": "Unauthorized"})

    async with mock(handler) as client:
        response = await SerperSearch(FAKE_KEY, client=client, max_retries=3, sleep=_no_sleep).search("q")
    assert response.error == "unauthorized" and response.outcome == "error"
    assert calls == [1]


async def test_malformed_json_is_an_error() -> None:
    async with mock(lambda request: httpx.Response(200, content=b"not json")) as client:
        response = await SerperSearch(FAKE_KEY, client=client).search("q")
    assert response.error == "bad_response" and not response.ok


@pytest.mark.parametrize("provider,payload", [
    (SerperSearch, {}), (SerperSearch, {"organic": None}),
    (SerperSearch, {"organic": [{"title": "invalid"}]}),
    (SerperSearch, {"error": "quota exceeded", "organic": []}),
    (BraveSearch, {}), (BraveSearch, {"web": {"results": {}}}),
    (BraveSearch, {"web": {"results": [{"url": "not a URL"}]}}),
    (BraveSearch, {"error": {"code": "quota"}, "web": {"results": []}}),
])
async def test_success_status_with_invalid_payload_is_not_absence_evidence(
        provider: type[SerperSearch] | type[BraveSearch], payload: dict[str, Any]) -> None:
    async with mock(lambda request: httpx.Response(200, json=payload)) as client:
        response = await provider(FAKE_KEY, client=client).search("q")
    assert response.status == 200 and not response.ok
    assert response.outcome == "error" and response.error == "bad_response"
    assert response.cost_usd > 0  # an invalid answer can still be billed


@pytest.mark.parametrize("provider,payload", [
    (SerperSearch, {"organic": []}), (BraveSearch, {"web": {"results": []}}),
    # Real zero-result replies leave the section out entirely; they must still count as a completed search.
    (SerperSearch, {"searchParameters": {"q": "x"}}),
    (BraveSearch, {"type": "search", "query": {"original": "x"}}),
])
async def test_explicit_empty_results_are_distinct_from_invalid_payload(
        provider: type[SerperSearch] | type[BraveSearch], payload: dict[str, Any]) -> None:
    async with mock(lambda request: httpx.Response(200, json=payload)) as client:
        response = await provider(FAKE_KEY, client=client).search("q")
    assert response.ok and response.hits == []


async def test_key_never_appears_in_repr_or_logs(caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.DEBUG)
    async with mock(lambda request: httpx.Response(200, json={"web": {"results": []}})) as client:
        provider = BraveSearch(FAKE_KEY, client=client)
        await provider.search('"Acme Plumbing" "Exampleville"')
    assert FAKE_KEY not in repr(provider)
    assert FAKE_KEY not in caplog.text
    assert "Acme" not in caplog.text  # request URLs (which carry the query) are redacted in logs


def test_provider_selection(settings: Settings) -> None:
    assert search_from_settings(settings) is None
    both = dataclasses.replace(settings, serper_api_key=FAKE_KEY, brave_api_key=FAKE_KEY)
    assert isinstance(search_from_settings(both), SerperSearch)
    brave = dataclasses.replace(settings, brave_api_key=FAKE_KEY)
    assert isinstance(search_from_settings(brave), BraveSearch)
    with pytest.raises(ValueError, match="API key"):
        SerperSearch("")


def test_queries() -> None:
    assert search_queries(ACME) == [("phone", '"614-555-0101"'), ("name_city", '"Acme Plumbing" "Exampleville"')]
    no_phone = dataclasses.replace(ACME, phone_key="", city="")
    assert search_queries(no_phone) == [("name_city", '"Acme Plumbing" "OH"')]


def test_candidate_sites_drop_directories_and_duplicates() -> None:
    responses = [
        SearchResponse("serper", "phone", "q", hits=[
            SearchHit("https://www.yelp.com/biz/acme", "", 1), SearchHit("https://www.facebook.com/acme", "", 2),
            SearchHit("https://acme.test/contact", "", 3), SearchHit("https://www.acme.test/", "", 4)]),
        SearchResponse("serper", "name_city", "q", hits=[
            SearchHit("https://sedo.com/x", "", 1), SearchHit("https://listed.test/", "", 2),
            SearchHit("https://other.test/", "", 3)]),
    ]
    sites, dropped = candidate_sites(responses, exclude=["listed.test"])
    assert sites == [("acme.test", "https://acme.test/contact"), ("other.test", "https://other.test/")]
    assert dropped == 3


def test_candidate_sites_keep_builder_sites_and_exact_hosts() -> None:
    responses = [SearchResponse("serper", "name_city", "q", hits=[
        SearchHit("https://sites.google.com/view/acme/contact", "", 1),
        SearchHit("https://sites.google.com/view/acme", "", 2),           # same Google Site
        SearchHit("https://sites.google.com/view/other-business", "", 3),  # a different customer's site
        SearchHit("https://www.google.com/maps/place/acme", "", 4),
        SearchHit("https://acme.test/", "", 5),
    ])]
    sites, dropped = candidate_sites(responses, exclude=["shop.acme.test"])
    assert sites == [("sites.google.com", "https://sites.google.com/view/acme/contact"),
                     ("sites.google.com", "https://sites.google.com/view/other-business"),
                     ("acme.test", "https://acme.test/")]  # a dead listed subdomain never hides the apex
    assert dropped == 1


async def test_search_check_verifies_a_found_site(settings: Settings, web: LocalWeb) -> None:
    web.page("acme.test", business_page("Acme Plumbing", city="Exampleville", links=[("/contact", "Contact")]))
    web.page("acme.test", business_page("Acme Plumbing", phone="(614) 555-0101"), path="/contact")

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"organic": [{"title": "Acme", "link": "http://acme.test/contact"},
                                                     {"title": "BBB", "link": "https://www.bbb.org/acme"}]})

    async with mock(handler) as api, make_client(settings, web, FakeResolver()) as client:
        check = await search_check(client, SerperSearch(FAKE_KEY, client=api), ACME)
    assert check.completed == 2 and check.failed_transient == 0
    assert check.cost_usd == pytest.approx(2 * SERPER_COST_USD)
    assert [(p.target, p.verdict) for p in check.probes] == [("acme.test", Verdict.FIRST_PARTY)]
    assert check.probes[0].via == "search"
    assert web.requests[0] == ("acme.test", "/")  # the domain's home page first, then its contact page


async def test_third_party_listing_page_is_not_the_business_site(settings: Settings, web: LocalWeb) -> None:
    # A reverse-phone page names the business and its phone, on a site that is not the business's.
    web.page("phonelookup.test", "<html><head><title>Reverse phone lookup</title></head><body><h1>Who called me?</h1>"
                                 "<p>Search any US phone number to see the caller name, carrier and location. Free "
                                 "reverse phone lookup with millions of community reports about unknown callers and "
                                 "spam numbers.</p></body></html>")
    web.page("phonelookup.test", "<html><head><title>614-555-0101</title></head><body><h2>Acme Plumbing</h2>"
                                 "<p>(614) 555-0101 - Exampleville OH - plumbing</p><h2>Northwind Bakery</h2>"
                                 "<p>(614) 555-0177</p></body></html>", path="/614-555-0101")

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"organic": [{"title": "614-555-0101",
                                                      "link": "http://phonelookup.test/614-555-0101"}]})

    async with mock(handler) as api, make_client(settings, web, FakeResolver()) as client:
        check = await search_check(client, SerperSearch(FAKE_KEY, client=api), ACME)
    assert [(p.target, p.verdict) for p in check.probes] == [("phonelookup.test", Verdict.UNRELATED)]
    assert ("phonelookup.test", "/614-555-0101") not in web.requests  # the deep page alone proves nothing


def test_candidate_sites_probe_the_business_named_host_first() -> None:
    """Regression: only the first 4 sites were probed, so the business's own site ranked sixth was never checked."""
    others = [SearchHit(f"https://news{i}.test/story", "", i) for i in range(1, 10)]
    own = SearchHit("https://www.acmeplumbingco.test/", "", 10)
    responses = [SearchResponse("serper", "name_city", "q", hits=[*others[:5], own, *others[5:]])]
    sites, _ = candidate_sites(responses, labels=["acmeplumbing", "acme"])
    assert sites[0] == ("acmeplumbingco.test", "https://www.acmeplumbingco.test/")
    assert len(sites) == 8 and [h for h, _ in sites[1:]] == [f"news{i}.test" for i in range(1, 8)]
    # Without labels the rank order stands (first 8).
    plain, _ = candidate_sites(responses)
    assert [h for h, _ in plain][:5] == [f"news{i}.test" for i in range(1, 6)] and len(plain) == 8
