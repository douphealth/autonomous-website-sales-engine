"""Name/city-derived candidate domains: generate, resolve concurrently, probe the ones that resolve.

Labels come from the engine's :func:`wse.discovery.domains.slug_variants` (the same hypotheses the
benchmarked ``cc_exact_v2`` strategy uses), adapted to the lead's state instead of the engine's fixed
Ohio suffixes. When the local Common Crawl domain index (and the builder-subdomain index) built by
``python -m wse build-domain-index`` exist, their existing lookups add every crawled domain with one
of those labels. A candidate that does not resolve is never evidence of absence on its own: it only
means a guess was wrong. Resolving candidates are fetched and identity-checked.
"""
from __future__ import annotations

import asyncio
import threading
import time
from collections.abc import Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Protocol, cast

from wse.discovery import domains as legacy_domains
from wse.text import registrable, tokens

from .net import DnsAnswer, DnsStatus, Resolver, SafeHttpClient
from .sites import BusinessFacts, SiteProbe, probe_site, site_key

PRIMARY_TLDS = ("com",)
#: Extra TLDs tried for the strongest few labels only (bounded DNS cost per lead).
SECONDARY_TLDS = ("net", "us", "org", "biz")
SECONDARY_LABELS = 3
MAX_LABELS = 8
MAX_CANDIDATES = 24
#: Index hits kept per label (ordered by the engine's TLD priority).
INDEX_TLDS_PER_LABEL = 3
_ENGINE_STATE_VARIANTS = frozenset({"with_state", "with_state_long"})

US_STATES = {
    "alabama": "al", "alaska": "ak", "arizona": "az", "arkansas": "ar", "california": "ca", "colorado": "co",
    "connecticut": "ct", "delaware": "de", "district of columbia": "dc", "florida": "fl", "georgia": "ga",
    "hawaii": "hi", "idaho": "id", "illinois": "il", "indiana": "in", "iowa": "ia", "kansas": "ks",
    "kentucky": "ky", "louisiana": "la", "maine": "me", "maryland": "md", "massachusetts": "ma", "michigan": "mi",
    "minnesota": "mn", "mississippi": "ms", "missouri": "mo", "montana": "mt", "nebraska": "ne", "nevada": "nv",
    "new hampshire": "nh", "new jersey": "nj", "new mexico": "nm", "new york": "ny", "north carolina": "nc",
    "north dakota": "nd", "ohio": "oh", "oklahoma": "ok", "oregon": "or", "pennsylvania": "pa",
    "rhode island": "ri", "south carolina": "sc", "south dakota": "sd", "tennessee": "tn", "texas": "tx",
    "utah": "ut", "vermont": "vt", "virginia": "va", "washington": "wa", "west virginia": "wv",
    "wisconsin": "wi", "wyoming": "wy",
}
_STATE_CODES = frozenset(US_STATES.values())


def state_code(region: str) -> str:
    """Two-letter lower-case US state code for ``region`` ("OH", "Ohio", "US-OH"), else ""."""
    text = " ".join(tokens(region))
    if not text:
        return ""
    if text.startswith("us "):
        text = text[3:]
    if text in _STATE_CODES:
        return text
    return US_STATES.get(text, "")


@dataclass(frozen=True, slots=True)
class Candidate:
    domain: str
    label: str
    variant: str
    source: str  # "email" | "listed" | "name" | "cc_index" | "cc_builder"


def candidate_labels(facts: BusinessFacts) -> list[tuple[str, str]]:
    """Ordered (label, variant) hypotheses, strongest first."""
    state = state_code(facts.region)
    variants = legacy_domains.slug_variants(facts.name, facts.city, facts.trade, version=2)
    out: list[tuple[str, str]] = []
    for label, variant in variants:
        if variant in _ENGINE_STATE_VARIANTS and state != "oh":
            continue  # the engine's state suffixes are Ohio-specific
        out.append((label, variant))
    if state and state != "oh" and out:
        base = next((label for label, variant in out if variant in ("full_no_and", "full")), out[0][0])
        label = base + state
        if legacy_domains._valid_label(label) and label not in {x for x, _ in out}:
            out.insert(min(len(out), 4), (label, "with_state"))
    return out[:MAX_LABELS]


def candidate_domains(facts: BusinessFacts, labels: Sequence[tuple[str, str]],
                      index_hits: Sequence[Candidate] = (), *, exclude: Sequence[str] = (),
                      seeds: Sequence[str] = ()) -> list[Candidate]:
    """Email domain first (a business mailing from its own domain), then ``seeds`` (the parent of a
    listed subdomain), then index hits, then guesses.

    ``exclude`` holds what was already probed, compared by :func:`~wse.app.verify.sites.site_key`
    (the exact host): a dead listed ``shop.acme.com`` never hides ``acme.com``.
    """
    out: list[Candidate] = []
    seen = {site_key(d) for d in exclude if d}

    def add(candidate: Candidate) -> None:
        key = candidate.domain.lower()
        if key and key not in seen:
            seen.add(key)
            out.append(candidate)

    if facts.email_domain:
        add(Candidate(registrable(facts.email_domain), facts.email_domain.split(".")[0], "email_domain", "email"))
    for seed in seeds:
        add(Candidate(seed.lower(), seed.split(".")[0].lower(), "listed_parent", "listed"))
    for hit in index_hits:
        add(hit)
    for i, (label, variant) in enumerate(labels):
        tlds = PRIMARY_TLDS + (SECONDARY_TLDS if i < SECONDARY_LABELS else ())
        for tld in tlds:
            add(Candidate(f"{label}.{tld}", label, variant, "name"))
    return out[:MAX_CANDIDATES]


class DomainIndexLookup(Protocol):
    """Local index of known (crawled) domains; returns candidates for the given labels."""

    async def lookup(self, labels: Sequence[tuple[str, str]]) -> list[Candidate]: ...


class LocalDomainIndex:
    """Async wrapper over the engine's DuckDB lookups (:class:`wse.discovery.domains.DomainIndex` and
    :class:`~wse.discovery.domains.BuilderIndex`). Queries run in a worker thread under a lock (one
    DuckDB connection is not safe for concurrent use)."""

    def __init__(self, domain_path: Path | None = None, builder_path: Path | None = None) -> None:
        self._domain: Any = None
        self._builder: Any = None
        if domain_path is not None and domain_path.is_file():
            self._domain = legacy_domains.DomainIndex(domain_path)
        if builder_path is not None and builder_path.is_file():
            self._builder = legacy_domains.BuilderIndex(builder_path)
        self._lock = threading.Lock()

    @property
    def available(self) -> bool:
        return self._domain is not None or self._builder is not None

    def _lookup_sync(self, labels: Sequence[tuple[str, str]]) -> list[Candidate]:
        variant_of = {label: variant for label, variant in labels}
        out: list[Candidate] = []
        with self._lock:
            if self._domain is not None:
                hits = cast(dict[str, list[tuple[str, int]]], self._domain.exact(list(variant_of)))
                for label, tlds in hits.items():
                    for tld, _hosts in tlds[:INDEX_TLDS_PER_LABEL]:
                        out.append(Candidate(f"{label}.{tld}", label, variant_of.get(label, ""), "cc_index"))
            if self._builder is not None:
                built = cast(dict[str, list[tuple[str, int]]], self._builder.exact(list(variant_of)))
                for label, platforms in built.items():
                    for platform, _hosts in platforms[:2]:
                        out.append(Candidate(f"{label}.{platform}", label, variant_of.get(label, ""), "cc_builder"))
        order = {label: i for i, (label, _v) in enumerate(labels)}
        out.sort(key=lambda c: order.get(c.label, len(order)))
        return out

    async def lookup(self, labels: Sequence[tuple[str, str]]) -> list[Candidate]:
        if not self.available or not labels:
            return []
        return await asyncio.to_thread(self._lookup_sync, list(labels))


_DEFAULT_INDEX: dict[tuple[str, str], LocalDomainIndex | None] = {}
_DEFAULT_INDEX_LOCK = threading.Lock()


def default_domain_index() -> LocalDomainIndex | None:
    """The engine's local Common Crawl indexes when their files exist (paths from ``WSE_DATA_DIR``)."""
    domain_path, builder_path = legacy_domains.index_path(), legacy_domains.builder_index_path()
    key = (str(domain_path), str(builder_path))
    with _DEFAULT_INDEX_LOCK:
        if key not in _DEFAULT_INDEX:
            index = LocalDomainIndex(domain_path, builder_path)
            _DEFAULT_INDEX[key] = index if index.available else None
        return _DEFAULT_INDEX[key]


@dataclass(slots=True)
class CandidateScan:
    candidates: list[Candidate] = field(default_factory=list)
    #: domain -> DNS outcome ("ok", "nxdomain", ..., or "www_ok" when only the www name resolves).
    dns: dict[str, str] = field(default_factory=dict)
    probes: list[SiteProbe] = field(default_factory=list)
    index_used: bool = False
    latency_ms: int = 0

    @property
    def transient_dns(self) -> int:
        return sum(1 for v in self.dns.values() if v in ("servfail", "timeout", "error"))

    @property
    def definitive_dns(self) -> int:
        return len(self.dns) - self.transient_dns

    @property
    def transient_probes(self) -> int:
        return sum(1 for p in self.probes if p.transient)

    @property
    def completeness(self) -> float:
        """Share of candidates whose check reached a definitive outcome (0.0 when there were none)."""
        if not self.candidates:
            return 0.0
        return max(0.0, (self.definitive_dns - self.transient_probes) / len(self.candidates))

    def detail(self) -> dict[str, Any]:
        return {
            "candidates": [{"domain": c.domain, "variant": c.variant, "source": c.source,
                            "dns": self.dns.get(c.domain, "skipped")} for c in self.candidates],
            "index_used": self.index_used, "probed": len(self.probes), "transient_dns": self.transient_dns,
            "transient_probes": self.transient_probes, "completeness": round(self.completeness, 3),
        }


async def _resolve_candidate(resolver: Resolver, domain: str) -> tuple[str, str | None]:
    """(dns outcome, host to probe or None)."""
    answer: DnsAnswer = await resolver.resolve(domain)
    if answer.status is DnsStatus.OK:
        return "ok", domain
    if answer.status is DnsStatus.NODATA:
        www = await resolver.resolve("www." + domain)
        if www.status is DnsStatus.OK:
            return "www_ok", domain
        if www.transient:
            return www.status.value, None
    return answer.status.value, None


async def scan_candidates(http: SafeHttpClient, resolver: Resolver, facts: BusinessFacts, *,
                          index: DomainIndexLookup | None = None, exclude: Sequence[str] = (),
                          seeds: Sequence[str] = ()) -> CandidateScan:
    started = time.monotonic()
    labels = candidate_labels(facts)
    hits: list[Candidate] = []
    if index is not None and labels:
        hits = await index.lookup(labels)
    scan = CandidateScan(candidates=candidate_domains(facts, labels, hits, exclude=exclude, seeds=seeds),
                         index_used=index is not None)
    resolved = await asyncio.gather(*(_resolve_candidate(resolver, c.domain) for c in scan.candidates))
    to_probe: list[str] = []
    for candidate, (outcome, host) in zip(scan.candidates, resolved, strict=True):
        scan.dns[candidate.domain] = outcome
        if host is not None:
            to_probe.append(host)
    if to_probe:
        scan.probes = list(await asyncio.gather(*(probe_site(http, facts, host, via="candidate")
                                                  for host in to_probe)))
    scan.latency_ms = int((time.monotonic() - started) * 1000)
    return scan


__all__ = [
    "MAX_CANDIDATES", "Candidate", "CandidateScan", "DomainIndexLookup", "LocalDomainIndex", "candidate_domains",
    "candidate_labels", "default_domain_index", "scan_candidates", "state_code",
]
