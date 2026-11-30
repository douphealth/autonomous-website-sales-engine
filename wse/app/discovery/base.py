"""Shared discovery types: the source-neutral :class:`RawBusiness`, the adapter interface and HTTP helpers."""
from __future__ import annotations

import asyncio
import email.utils
import random
import re
from collections import Counter
from collections.abc import AsyncIterator, Awaitable, Callable, Iterable, Mapping
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any, Protocol, runtime_checkable

import httpx

from wse.text import host_matches, host_of, is_directory, is_social, phone_key

from ..queue import backoff_delay
from ..settings import Settings
from ..taxonomy import ProfessionSources

Bbox = tuple[float, float, float, float]

#: Sources whose content may be used during a run but never stored. Google Maps Platform terms allow
#: storing only the place id ("You must not pre-fetch, cache, or store Places API content beyond the
#: allowed exceptions, although the place_id is exempt from caching restrictions";
#: https://developers.google.com/maps/documentation/places/web-service/policies, checked 2026-11-30).
#: Their records still bridge merges and inform the liveness and website gates; stored lead columns and
#: provenance come from the other sources, and a business only they know is not stored.
TRANSIENT_SOURCES: frozenset[str] = frozenset({"google"})

#: Hosts that :func:`wse.text.is_directory` matches (``google.com``) but that serve a business's own
#: site, like the builder platforms in :data:`wse.config.BUILDER_PLATFORMS`.
FIRST_PARTY_HOSTS: tuple[str, ...] = ("sites.google.com",)

# Normalized operating statuses carried on RawBusiness.operating_status (provider values stay in provenance).
OPEN = "open"
PERMANENTLY_CLOSED = "permanently_closed"
TEMPORARILY_CLOSED = "temporarily_closed"
#: A source marks the feature as no longer active (OSM lifecycle tags such as ``disused:craft``).
INACTIVE = "inactive"
FUTURE_OPENING = "future_opening"
STATUSES = frozenset({OPEN, PERMANENTLY_CLOSED, TEMPORARILY_CLOSED, INACTIVE, FUTURE_OPENING})

#: HTTP statuses worth retrying (rate limited or server-side trouble).
RETRY_STATUSES = frozenset({429, 500, 502, 503, 504})
#: Longest single wait between retries, including one requested by a Retry-After header.
MAX_RETRY_WAIT_S = 60.0


class DiscoveryError(RuntimeError):
    """Discovery could not run (for example every source failed)."""


class SourceUnavailable(DiscoveryError):
    """One source failed after its retries, or answered with an error.

    ``requests`` and ``cost_usd`` carry what the source had already used (and billed) before failing,
    so the run report records the cost even when the source returns nothing.
    """

    def __init__(self, message: str, *, requests: int = 0, cost_usd: float = 0.0) -> None:
        super().__init__(message)
        self.requests = requests
        self.cost_usd = cost_usd


@dataclass(frozen=True, slots=True)
class RawBusiness:
    """One business as one source describes it. Statuses use the normalized vocabulary above."""

    source: str
    source_id: str
    name: str
    category: str | None = None
    street: str | None = None
    city: str | None = None
    region: str | None = None
    postcode: str | None = None
    country: str | None = None
    lat: float | None = None
    lon: float | None = None
    phone: str | None = None
    email: str | None = None
    #: The website the source lists: the business's own site when it lists one, otherwise a directory or
    #: profile page it gives as the website (Yelp, g.page, linktr.ee ...). :func:`is_first_party_url` tells
    #: them apart.
    website: str | None = None
    socials: tuple[str, ...] = ()
    operating_status: str | None = None
    confidence: float | None = None
    provenance: Mapping[str, Any] = field(default_factory=dict)

    @property
    def ref(self) -> str:
        """Stable ``source:source_id`` reference."""
        return f"{self.source}:{self.source_id}"

    @property
    def transient(self) -> bool:
        """True for a source whose content must not be stored (:data:`TRANSIENT_SOURCES`)."""
        return self.source in TRANSIENT_SOURCES

    @property
    def has_own_site(self) -> bool:
        """True when the listed website is the business's own site, not a directory or profile page."""
        return is_first_party_url(self.website)


@dataclass(frozen=True, slots=True)
class DiscoveryRequest:
    bbox: Bbox
    profession: ProfessionSources
    settings: Settings
    #: The campaign's ``limits`` (JSON): adapters read their own optional keys from it.
    limits: Mapping[str, Any] = field(default_factory=dict)


@dataclass(slots=True)
class AdapterResult:
    source: str
    businesses: list[RawBusiness] = field(default_factory=list)
    #: HTTP API requests made (S3 reads are not counted).
    requests: int = 0
    cost_usd: float = 0.0
    #: Why source records were dropped (aggregate counts only).
    skipped: Counter[str] = field(default_factory=Counter)
    #: Aggregate facts worth reporting (release used, endpoint used, budget exhausted, ...).
    notes: dict[str, Any] = field(default_factory=dict)
    #: Set when the source failed part-way: ``businesses``, ``requests`` and ``cost_usd`` hold what it got first.
    error: str | None = None


@runtime_checkable
class DiscoveryAdapter(Protocol):
    """A discovery source. ``enabled`` is False when its key or library is missing."""

    name: str

    def enabled(self, settings: Settings) -> bool: ...

    async def discover(self, request: DiscoveryRequest) -> AdapterResult: ...


Sleep = Callable[[float], Awaitable[None]]


def limit_int(limits: Mapping[str, Any], key: str, default: int | None, *, minimum: int = 0) -> int | None:
    """Integer campaign limit ``key`` (None/missing -> ``default``); bad values raise ``ValueError``."""
    raw = limits.get(key)
    if raw is None:
        return default
    if isinstance(raw, bool) or not isinstance(raw, (int, float, str)):
        raise ValueError(f"campaign limit {key} must be an integer, got {raw!r}")
    try:
        value = int(raw)
    except ValueError:
        raise ValueError(f"campaign limit {key} must be an integer, got {raw!r}") from None
    if value < minimum:
        raise ValueError(f"campaign limit {key} must be >= {minimum}, got {value}")
    return value


def limit_float(limits: Mapping[str, Any], key: str, default: float, *, minimum: float = 0.0) -> float:
    raw = limits.get(key)
    if raw is None:
        return default
    if isinstance(raw, bool) or not isinstance(raw, (int, float, str)):
        raise ValueError(f"campaign limit {key} must be a number, got {raw!r}")
    try:
        value = float(raw)
    except ValueError:
        raise ValueError(f"campaign limit {key} must be a number, got {raw!r}") from None
    if value != value or value < minimum:
        raise ValueError(f"campaign limit {key} must be >= {minimum}, got {raw!r}")
    return value


def limit_bool(limits: Mapping[str, Any], key: str, default: bool) -> bool:
    raw = limits.get(key)
    if raw is None:
        return default
    if isinstance(raw, bool):
        return raw
    if isinstance(raw, str) and raw.strip().lower() in {"1", "true", "yes", "on", "0", "false", "no", "off"}:
        return raw.strip().lower() in {"1", "true", "yes", "on"}
    raise ValueError(f"campaign limit {key} must be a boolean, got {raw!r}")


def clean_text(value: Any, max_len: int = 300) -> str | None:
    """Trimmed single-spaced text, or None for empty/non-string values."""
    if not isinstance(value, str):
        return None
    text = re.sub(r"\s+", " ", value).strip()
    return text[:max_len] or None


def normalize_phone(raw: Any) -> str | None:
    """North American numbers become ``+1XXXXXXXXXX``; other numbers are kept trimmed."""
    text = clean_text(raw, 64)
    if text is None:
        return None
    key = phone_key(text)
    return "+1" + key if key else text


def split_values(raw: Any) -> list[str]:
    """OSM-style ``a;b`` multi-values (and plain strings) -> list of trimmed parts."""
    if not isinstance(raw, str):
        return []
    return [part.strip() for part in raw.split(";") if part.strip()]


def is_first_party_url(url: str | None) -> bool:
    """True for a URL that can be the business's own site: not a social profile and not a directory or
    listing host, except the builder hosts in :data:`FIRST_PARTY_HOSTS` (``sites.google.com``)."""
    host = host_of(url) if isinstance(url, str) and url.strip() else ""
    if not host or is_social(host):
        return False
    return not is_directory(host) or any(host_matches(host, h) for h in FIRST_PARTY_HOSTS)


def split_web(urls: Iterable[Any]) -> tuple[str | None, tuple[str, ...]]:
    """(listed website, social profile URLs).

    The listed website is the first first-party URL; when there is none, the first directory or profile
    page the source gives (Yelp, g.page, linktr.ee ...) is kept instead, so later phases see that a
    listing exists (Phase 3 classifies it as a directory) rather than an empty field.
    """
    own: str | None = None
    listing: str | None = None
    socials: list[str] = []
    for url in urls:
        if not isinstance(url, str) or not url.strip():
            continue
        url = url.strip()[:2048]
        host = host_of(url)
        if not host:
            continue
        if is_social(host):
            if url not in socials:
                socials.append(url)
        elif is_first_party_url(url):
            own = own or url
        else:
            listing = listing or url
    return own or listing, tuple(socials[:20])


def first_email(values: Iterable[Any]) -> str | None:
    for value in values:
        text = clean_text(value, 320)
        if text and re.fullmatch(r"[^@\s]+@[^@\s]+\.[A-Za-z]{2,}", text):
            return text.lower()
    return None


def utc_iso(now: datetime | None = None) -> str:
    return (now or datetime.now(UTC)).astimezone(UTC).isoformat(timespec="seconds")


@asynccontextmanager
async def client_scope(client: httpx.AsyncClient | None, timeout_s: float) -> AsyncIterator[httpx.AsyncClient]:
    """Yield ``client`` (left open) or a new client closed on exit."""
    if client is not None:
        yield client
        return
    async with httpx.AsyncClient(timeout=timeout_s) as own:
        yield own


def _retry_after_s(response: httpx.Response) -> float | None:
    value = response.headers.get("Retry-After")
    if not value:
        return None
    value = value.strip()
    if value.isdigit():
        return float(value)
    try:
        when = email.utils.parsedate_to_datetime(value)
    except (TypeError, ValueError):
        return None
    if when.tzinfo is None:
        when = when.replace(tzinfo=UTC)
    return max(0.0, (when - datetime.now(UTC)).total_seconds())


async def send_with_retry(
    send: Callable[[int], Awaitable[httpx.Response]],
    *,
    attempts: int,
    backoff_base_s: float,
    sleep: Sleep = asyncio.sleep,
    rng: random.Random | None = None,
    retryable: Callable[[httpx.Response], bool] | None = None,
    what: str = "request",
) -> tuple[httpx.Response, int]:
    """Call ``send(attempt)`` (1-based) until it returns a non-retryable response; returns (response, attempts used).

    Network errors and :data:`RETRY_STATUSES` (or ``retryable(response)``) are retried with exponential
    backoff (:func:`wse.app.queue.backoff_delay`; a Retry-After header wins, capped at
    :data:`MAX_RETRY_WAIT_S`). Raises :class:`SourceUnavailable` once ``attempts`` are used up; it carries
    the attempts made in ``requests``, as does a :class:`SourceUnavailable` that ``send`` raises (not
    retried), so the run report never shows fewer requests than were sent. Cost is the caller's to add
    (Google Places prices its HTTP 200 answers; Overpass is free).
    """
    attempts = max(1, attempts)
    problem = "no attempt made"
    for attempt in range(1, attempts + 1):
        wait: float | None = None
        try:
            response = await send(attempt)
        except httpx.HTTPError as exc:
            problem = type(exc).__name__
        except SourceUnavailable as exc:  # send refused the answer (too large ...): this attempt was still made
            exc.requests = max(exc.requests, attempt)
            raise
        else:
            retry = response.status_code in RETRY_STATUSES or (retryable is not None and retryable(response))
            if not retry:
                return response, attempt
            problem = f"HTTP {response.status_code}"
            wait = _retry_after_s(response)
        if attempt < attempts:
            delay = backoff_delay(attempt, backoff_base_s, cap_s=MAX_RETRY_WAIT_S, rng=rng)
            await sleep(min(MAX_RETRY_WAIT_S, wait) if wait is not None else delay)
    raise SourceUnavailable(f"{what} failed after {attempts} attempt(s): {problem}", requests=attempts)


__all__ = [
    "AdapterResult", "Bbox", "DiscoveryAdapter", "DiscoveryError", "DiscoveryRequest", "FIRST_PARTY_HOSTS",
    "FUTURE_OPENING", "INACTIVE", "OPEN", "PERMANENTLY_CLOSED", "RETRY_STATUSES", "RawBusiness", "STATUSES",
    "SourceUnavailable", "TEMPORARILY_CLOSED", "TRANSIENT_SOURCES", "clean_text", "client_scope", "first_email",
    "is_first_party_url", "limit_bool", "limit_float", "limit_int", "normalize_phone", "send_with_retry",
    "split_values", "split_web", "utc_iso",
]
