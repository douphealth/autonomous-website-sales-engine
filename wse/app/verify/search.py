"""Optional independent search verification through Serper or Brave (only when a key is set).

Two queries per lead: ``"<name>" "<city>"`` and the quoted phone number. Directory, social and
parking hosts are dropped; the remaining sites are probed with the identity check like any other
candidate, at the domain level: the hit's home page (and its contact pages), never the deep page the
search returned. Reverse-phone lookups and member lists print the business's name and phone on deep
pages of sites that are not the business's, so a deep page alone proves nothing (the engine's SERP
path verifies the domain home page the same way). On a path-based builder (``sites.google.com``,
``user.wixsite.com``) the customer's site root stands in for the home page. Each call's cost is
recorded in the evidence.

API shapes (checked against the providers' own documentation, 2026-11-30):

* Serper: ``POST https://google.serper.dev/search`` with headers ``X-API-KEY`` and
  ``Content-Type: application/json``, body ``{"q", "gl", "hl", "num"}``; results in
  ``organic[]`` with ``title`` and ``link``. Source: the request builder and sample response in the
  official playground, https://serper.dev/playground. Price: Starter tier $50 for 50k credits
  ($1.00/1k), one credit per Google search, https://serper.dev/ (pricing section).
* Brave: ``GET https://api.search.brave.com/res/v1/web/search?q=...&count=...&country=...`` with
  header ``X-Subscription-Token``; results in ``web.results[]`` with ``title``, ``url`` and
  ``description``; ``count`` is at most 20. Source:
  https://api-dashboard.search.brave.com/app/documentation/web-search/get-started and
  https://api-dashboard.search.brave.com/app/documentation/web-search/query. Price: $5 per 1,000
  requests, https://brave.com/search/api/.

The API key only ever travels in a request header. It is never logged, stored or put in evidence.
"""
from __future__ import annotations

import asyncio
import random
import time
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass, field
from typing import Any, Protocol, runtime_checkable
from urllib.parse import urlsplit

import httpx

from wse.app import spend
from wse.app.queue import backoff_delay
from wse.app.settings import Settings
from wse.text import host_of, is_directory, is_social

from .candidates import candidate_labels
from .net import SafeHttpClient, redacted_logs
from .sites import BusinessFacts, SiteProbe, is_parking_host, is_shared_site_host, probe_site, site_key, site_root

SERPER_URL = "https://google.serper.dev/search"
BRAVE_URL = "https://api.search.brave.com/res/v1/web/search"
#: USD per successful call at list price (Serper Starter tier; Brave Search API).
SERPER_COST_USD = 0.001
BRAVE_COST_USD = 0.005
#: Distinct sites from search results that get an identity probe.
# Regression: only the first 4 sites were probed, so a business's own site ranked fifth or lower was never
# checked and the business could be pitched as having none. Probes are free page fetches.
MAX_SEARCH_PROBES = 8


@dataclass(frozen=True, slots=True)
class SearchHit:
    url: str
    title: str
    rank: int


@dataclass(slots=True)
class SearchResponse:
    provider: str
    kind: str
    query: str
    hits: list[SearchHit] = field(default_factory=list)
    status: int = 0
    error: str = ""
    attempts: int = 0
    latency_ms: int = 0
    cost_usd: float = 0.0

    @property
    def ok(self) -> bool:
        return not self.error and 200 <= self.status < 300

    @property
    def transient(self) -> bool:
        return self.error in ("timeout", "network_error") or self.status == 429 or self.status >= 500

    @property
    def outcome(self) -> str:
        return "ok" if self.ok else ("transient" if self.transient else "error")


@runtime_checkable
class SearchProvider(Protocol):
    name: str

    async def search(self, query: str, *, kind: str = "web") -> SearchResponse: ...

    async def aclose(self) -> None: ...


class _HttpSearch:
    name = "search"
    cost_per_call_usd = 0.0

    def __init__(self, api_key: str, *, client: httpx.AsyncClient | None = None, timeout_s: float = 10.0,
                 max_retries: int = 3, backoff_base_s: float = 0.5, concurrency: int = 8,
                 cost_per_call_usd: float | None = None, country: str = "US", rng: random.Random | None = None,
                 sleep: Callable[[float], Awaitable[None]] | None = None) -> None:
        if not api_key:
            raise ValueError(f"{type(self).__name__} needs an API key")
        self._key = api_key
        self._own_client = client is None
        self._client = client or httpx.AsyncClient(timeout=httpx.Timeout(timeout_s), trust_env=False)
        self.max_retries = max(0, max_retries)
        self.backoff_base_s = backoff_base_s
        self.country = country.upper()
        if cost_per_call_usd is not None:
            self.cost_per_call_usd = cost_per_call_usd
        self._sem = asyncio.Semaphore(concurrency)
        self._rng = rng
        self._sleep = sleep or asyncio.sleep

    def __repr__(self) -> str:  # never show the key
        return f"{type(self).__name__}(country={self.country!r})"

    async def aclose(self) -> None:
        if self._own_client:
            await self._client.aclose()

    def _build(self, query: str) -> httpx.Request:
        raise NotImplementedError

    def _parse(self, data: Any) -> list[SearchHit]:
        raise NotImplementedError

    async def search(self, query: str, *, kind: str = "web") -> SearchResponse:
        response = SearchResponse(provider=self.name, kind=kind, query=query)
        started = time.monotonic()
        with redacted_logs():
            for attempt in range(1, self.max_retries + 2):
                response.attempts = attempt
                response.error, response.status = "", 0
                try:  # every attempt may be billed, so each reserves its cost first (wse.app.spend)
                    reservation = await spend.reserve(self.name, "search", self.cost_per_call_usd)
                except spend.BudgetExceeded:
                    response.error = "budget_exhausted"
                    break
                try:
                    async with self._sem:
                        reply = await self._client.send(self._build(query))
                    response.status = reply.status_code
                    if reply.is_success:
                        try:
                            response.hits = self._parse(reply.json())
                        except ValueError:
                            response.error = "bad_response"
                        response.cost_usd = self.cost_per_call_usd
                        if reservation is not None:
                            await reservation.settle(self.cost_per_call_usd)
                        break
                    if reservation is not None:  # an error answer: 4xx are not billed, 5xx may be
                        await (reservation.release() if reply.status_code < 500 else reservation.unknown())
                    if reply.status_code in (401, 402, 403):
                        response.error = "unauthorized"  # bad key or no credit: retrying will not help
                        break
                except httpx.HTTPError as exc:  # never sent: released; sent but no answer: counted
                    response.error = "timeout" if isinstance(exc, httpx.TimeoutException) else "network_error"
                    if reservation is not None:
                        await reservation.finish_after(exc)
                except BaseException:  # cancelled mid-call: it may have reached the provider
                    if reservation is not None:
                        await reservation.unknown()
                    raise
                if not response.transient or attempt > self.max_retries:
                    break
                await self._sleep(backoff_delay(attempt, self.backoff_base_s, cap_s=30.0, rng=self._rng))
        response.latency_ms = int((time.monotonic() - started) * 1000)
        return response


def _hits(items: Any, url_key: str) -> list[SearchHit]:
    out: list[SearchHit] = []
    # A missing or malformed result collection is not evidence that a search found nothing.
    if not isinstance(items, list):
        raise ValueError("search response missing a result collection")
    for rank, item in enumerate(items, start=1):
        if not isinstance(item, dict):
            continue
        url, title = item.get(url_key), item.get("title")
        if isinstance(url, str) and url.startswith(("http://", "https://")):
            out.append(SearchHit(url=url, title=title if isinstance(title, str) else "", rank=rank))
    if items and not out:
        raise ValueError("search response contained no usable result URLs")
    return out


class SerperSearch(_HttpSearch):
    """Google results through Serper (https://serper.dev/playground)."""

    name = "serper"
    cost_per_call_usd = SERPER_COST_USD

    def _build(self, query: str) -> httpx.Request:
        return self._client.build_request(
            "POST", SERPER_URL, json={"q": query, "gl": self.country.lower(), "hl": "en", "num": 10},
            headers={"X-API-KEY": self._key, "Content-Type": "application/json"})

    def _parse(self, data: Any) -> list[SearchHit]:
        if not isinstance(data, dict) or data.get("error") or data.get("errors"):
            raise ValueError("invalid Serper response")
        organic = data.get("organic")
        if organic is None and isinstance(data.get("searchParameters"), dict):
            return []  # a well-formed reply that found nothing omits "organic": the strongest absence evidence
        return _hits(organic, "link")


class BraveSearch(_HttpSearch):
    """Brave Web Search API (https://api-dashboard.search.brave.com/app/documentation/web-search/query)."""

    name = "brave"
    cost_per_call_usd = BRAVE_COST_USD

    def _build(self, query: str) -> httpx.Request:
        return self._client.build_request(
            "GET", BRAVE_URL, params={"q": query, "count": 20, "country": self.country},
            headers={"X-Subscription-Token": self._key, "Accept": "application/json"})

    def _parse(self, data: Any) -> list[SearchHit]:
        if not isinstance(data, dict) or data.get("error") or data.get("errors"):
            raise ValueError("invalid Brave response")
        web = data.get("web")
        if web is None and data.get("type") == "search" and isinstance(data.get("query"), dict):
            return []  # Brave leaves out the "web" section when there are no web results
        return _hits(web.get("results") if isinstance(web, dict) else None, "url")


def search_from_settings(settings: Settings, *, client: httpx.AsyncClient | None = None,
                         **kwargs: Any) -> SearchProvider | None:
    """Serper when ``SERPER_API_KEY`` is set, else Brave when ``BRAVE_API_KEY`` is set, else None."""
    common: dict[str, Any] = {"client": client, "timeout_s": max(settings.http_timeout_s, 5.0),
                              "max_retries": settings.max_retries, "backoff_base_s": settings.backoff_base_s,
                              "concurrency": settings.http_concurrency, **kwargs}
    if settings.serper_api_key:
        return SerperSearch(settings.serper_api_key, **common)
    if settings.brave_api_key:
        return BraveSearch(settings.brave_api_key, **common)
    return None


def search_queries(facts: BusinessFacts) -> list[tuple[str, str]]:
    """(kind, query) pairs: the quoted phone (strongest identity signal) and ``"<name>" "<city>"``."""
    out: list[tuple[str, str]] = []
    if facts.phone_display:
        out.append(("phone", f'"{facts.phone_display}"'))
    place = facts.city or facts.region
    name = facts.name.replace('"', "").strip()
    if name:
        out.append(("name_city", f'"{name}" "{place}"' if place else f'"{name}"'))
    return out


@dataclass(slots=True)
class SearchCheck:
    provider: str
    responses: list[SearchResponse] = field(default_factory=list)
    probes: list[SiteProbe] = field(default_factory=list)
    skipped_hosts: int = 0

    @property
    def completed(self) -> int:
        return sum(1 for r in self.responses if r.ok)

    @property
    def failed_transient(self) -> int:
        return sum(1 for r in self.responses if not r.ok and r.transient)

    @property
    def cost_usd(self) -> float:
        return round(sum(r.cost_usd for r in self.responses), 6)


def _names_business(host: str, labels: Sequence[str]) -> bool:
    """Whether the host's own label matches one of the business-name domain labels (either contains the other)."""
    parts = host.lower().removeprefix("www.").split(".")
    own = "".join(ch for ch in parts[0] if ch.isalnum())
    return bool(own) and any(len(label) >= 4 and (label in own or own in label) for label in labels)


def candidate_sites(responses: Sequence[SearchResponse], *, exclude: Sequence[str] = (),
                    limit: int = MAX_SEARCH_PROBES, labels: Sequence[str] = ()) -> tuple[list[tuple[str, str]], int]:
    """Distinct (host, url) pairs worth probing, best first, and how many hits were dropped
    (directories, social profiles, parking). Sites already checked (``exclude``: listed URL and
    candidate domains) are skipped by :func:`~wse.app.verify.sites.site_key`, the exact host, so a
    dead listed subdomain never hides the live apex. Hosts named like the business (``labels``: its
    candidate domain labels) go first, so the limit never drops the site most likely to be theirs."""
    seen = {site_key(d) for d in exclude if d}
    found: list[tuple[str, str]] = []
    dropped = 0
    for response in responses:
        for hit in response.hits:
            host = host_of(hit.url)
            if (not host or is_parking_host(host)
                    or (not is_shared_site_host(host) and (is_directory(host) or is_social(host)))):
                dropped += 1
                continue
            key = site_key(hit.url)
            if key in seen:
                continue
            seen.add(key)
            found.append((host, hit.url))
    found.sort(key=lambda site: not _names_business(site[0], labels))  # stable: rank order otherwise
    return found[:limit], dropped


def _probe_hit(http: SafeHttpClient, facts: BusinessFacts, host: str, url: str) -> Awaitable[SiteProbe]:
    """Domain-level identity probe of a search hit: the host's home page, or the customer's site root
    on a path-based builder (only that root on a shared builder host)."""
    root = site_root(url)
    if urlsplit(root).path in ("", "/"):
        return probe_site(http, facts, host, via="search")
    return probe_site(http, facts, host, start_url=root, via="search", home_fallback=not is_shared_site_host(host))


async def search_check(http: SafeHttpClient, provider: SearchProvider, facts: BusinessFacts, *,
                       exclude: Sequence[str] = ()) -> SearchCheck:
    check = SearchCheck(provider=provider.name)
    queries = search_queries(facts)
    check.responses = list(await asyncio.gather(*(provider.search(q, kind=k) for k, q in queries)))
    labels = [label for label, _ in candidate_labels(facts)]
    sites, check.skipped_hosts = candidate_sites(check.responses, exclude=exclude, labels=labels)
    if sites:
        check.probes = list(await asyncio.gather(*(_probe_hit(http, facts, host, url) for host, url in sites)))
    return check


__all__ = [
    "BRAVE_COST_USD", "BRAVE_URL", "MAX_SEARCH_PROBES", "SERPER_COST_USD", "SERPER_URL", "BraveSearch",
    "SearchCheck", "SearchHit", "SearchProvider", "SearchResponse", "SerperSearch", "candidate_sites",
    "search_check", "search_from_settings", "search_queries",
]
