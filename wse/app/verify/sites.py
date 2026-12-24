"""Website probes: fetch a host's home page safely and decide whose site it is.

Identity uses the engine's first-party classifier (:func:`wse.verify.identity.classify`): a site is
first-party when the business's phone number, or its name corroborated by the domain, city and trade,
appears on it. Social, directory and parking detection reuse :mod:`wse.text` and the engine's host
lists in :mod:`wse.config`, plus the registrar/marketplace parking signatures below.

Two rules keep a live site from being reported as parked or absent:

* Parking phrases come in tiers (:func:`judge_identity`). An explicit sale/parking/expiry statement
  makes a page parked unless the page names the business in its title or H1 (with the domain name
  itself removed, since parked pages are titled with their domain). A placeholder phrase such as
  "coming soon!" makes it parked only when nothing on the page (title, H1, text; domain removed)
  names the business or its city; otherwise the page is judged as if the phrase were absent, and
  never better than ambiguous. Generic phrases ("related searches", "the domain owner") count only
  together with another parking phrase.
* A live page with too little to judge (a client-rendered shell: no phone and fewer than
  ``MIN_JUDGE_WORDS`` words) is unverifiable, never "unrelated".

Parsing a fetched page and judging it is CPU work (about 0.6 s for a 1.5 MB page), so :func:`probe_site`
does it in a small dedicated thread pool (:func:`run_cpu`, :data:`CPU_WORKERS` threads) and the event loop
keeps serving every other fetch meanwhile. The work is pure, so verdicts are the same as inline.
"""
from __future__ import annotations

import asyncio
import contextvars
import dataclasses
import functools
import os
import re
import time
from collections import deque
from collections.abc import Callable, Mapping, Sequence
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from enum import StrEnum
from types import MappingProxyType
from typing import TYPE_CHECKING, Any, ParamSpec, TypeVar
from urllib.parse import urlsplit, urlunsplit

from wse import config as legacy_config
from wse.app import professions
from wse.text import (
    email_domain,
    host_matches,
    host_of,
    is_directory,
    is_free_mail,
    is_social,
    phone_key,
    registrable,
    tokens,
)
from wse.verify import identity as legacy_identity
from wse.verify.page import Page, parse

from .net import NOT_RETRIED_ERRORS, TIMEOUT_ERRORS, FetchClass, FetchResult, SafeHttpClient, hostname

if TYPE_CHECKING:
    from wse.app.models import BusinessLead

#: Domain marketplaces and parking services a parked domain redirects to.
PARKING_HOSTS = (
    "sedo.com", "sedoparking.com", "dan.com", "afternic.com", "hugedomains.com", "bodis.com", "parkingcrew.net",
    "above.com", "undeveloped.com", "buydomains.com", "domainmarket.com", "efty.com", "atom.com", "squadhelp.com",
    "brandbucket.com", "uniregistry.com", "domainnamesales.com", "parklogic.com", "parkingpage.namecheap.com",
    "domainlore.com", "spaceship.com",
)
#: Explicit sale, parking or expiry statements: the engine's own sale/parking entries in
#: ``wse.verify.identity.PARKED`` plus registrar parking-page wording.
SALE_PHRASES = (
    "domain is for sale", "buy this domain", "domain name is for sale", "this domain may be for sale",
    "domain for sale", "parked free", "parkingcrew", "sedoparking", "hugedomains", "dan.com", "afternic",
    "this domain is parked", "domain is parked", "parked domain", "this web page is parked", "parkingpage.namecheap",
    "this domain has expired", "this domain name has expired", "renew this domain", "make an offer on this domain",
    "inquire about this domain", "domain may be for sale", "this domain is available", "this domain is registered",
    "this domain has been registered", "this domain name is registered",
)
#: Generic wording a live page can contain: parking evidence only together with another parking phrase.
WEAK_PARKING_PHRASES = (
    "parked by", "domain parking", "the domain owner", "sponsored listings", "related searches", "get this domain",
    "is available for purchase", "expired domain",
)
#: Placeholders and server default pages: the engine's remaining ``PARKED`` entries ("coming soon!",
#: "under construction", "it works!", "index of /", ...).
PLACEHOLDER_PHRASES = tuple(p for p in legacy_identity.PARKED if p not in SALE_PHRASES)
#: Every phrase this module adds to the engine's list.
PARKED_PHRASES = tuple(dict.fromkeys(p for p in (*SALE_PHRASES, *WEAK_PARKING_PHRASES)
                                     if p not in legacy_identity.PARKED))
_ALL_PHRASES = tuple(dict.fromkeys((*legacy_identity.PARKED, *SALE_PHRASES, *WEAK_PARKING_PHRASES)))
#: Detection needs a word start before the phrase ("dan.com" must not match "jordan.com").
_PHRASE_RE = re.compile(r"(?<![\w-])(?:" + "|".join(re.escape(p) for p in sorted(_ALL_PHRASES, key=len, reverse=True))
                        + ")", re.IGNORECASE)
#: Removal is a plain substring match, exactly like the engine's check, so the engine no longer sees it.
_STRIP_RE = re.compile("|".join(re.escape(p) for p in sorted(_ALL_PHRASES, key=len, reverse=True)), re.IGNORECASE)
#: The engine skips its parking check on pages longer than this; so does this module.
PARKING_TEXT_LIMIT = 40_000
#: A live page with no phone number and fewer words than this cannot be judged either way.
MIN_JUDGE_WORDS = 25

#: Worker threads that parse fetched pages and run the identity classifier (:func:`run_cpu`). The pool is
#: dedicated: CPU work stays off the event loop, its concurrency has its own bound, and it never queues
#: behind (or crowds out) other work on the loop's default executor. Results do not depend on the pool.
CPU_WORKERS = max(1, min(4, os.cpu_count() or 1))
_CPU_POOL = ThreadPoolExecutor(max_workers=CPU_WORKERS, thread_name_prefix="wse-verify-cpu")
_P = ParamSpec("_P")
_T = TypeVar("_T")


async def run_cpu(func: Callable[_P, _T], /, *args: _P.args, **kwargs: _P.kwargs) -> _T:
    """Run blocking CPU work (page parsing, identity checks) in the bounded worker pool, in a copy of the
    caller's context, and wait for it without blocking the event loop."""
    call = functools.partial(contextvars.copy_context().run, func, *args, **kwargs)
    return await asyncio.get_running_loop().run_in_executor(_CPU_POOL, call)


FIRST_PARTY_STATES = frozenset({"verified_first_party", "probable_first_party"})
#: Probing stops after this many slow transient attempts on one host (bounded cost for dead-slow
#: hosts). A closed TLS handshake fails fast and does not count, so plain http is still tried.
MAX_TRANSIENT_ATTEMPTS = 2
MAX_CONTACT_PAGES = 2
#: Fetch errors after which a host name is not tried again with another scheme.
_DEAD_HOST_ERRORS = frozenset({"dns_nxdomain", "dns_nodata", "dns_badname", "blocked_address",
                               "blocked_mixed_address"})

#: Website builders whose customer sites are paths on one host shared by every customer, mapped to
#: the number of path segments that make up one site. ``sites.google.com`` sits under ``google.com``,
#: which the engine lists as a directory host (for Maps links): its pages are websites all the same.
SHARED_SITE_HOSTS: Mapping[str, int] = MappingProxyType({"sites.google.com": 2})
#: Builder platforms whose customer subdomain holds sites under a path (``user.wixsite.com/site``).
PATH_SITE_PLATFORMS: Mapping[str, int] = MappingProxyType({"wixsite.com": 1})
#: Sign-in walls: a redirect there means the page is private, not that it is a directory listing.
LOGIN_HOSTS = ("accounts.google.com",)


class Verdict(StrEnum):
    FIRST_PARTY = "first_party"      # identity confirmed (phone, or name corroborated by domain/city/trade)
    AMBIGUOUS = "ambiguous"          # name evidence, not corroborated
    UNRELATED = "unrelated"          # readable, but someone else's site (or redirected away to one)
    PARKED = "parked"                # parking, for-sale, expired or placeholder page
    SOCIAL = "social"                # forwards to a social profile
    DIRECTORY = "directory"          # forwards to a directory listing
    UNVERIFIABLE = "unverifiable"    # a server answers but nothing readable to judge: 401/403, non-HTML,
    #                                  TLS verification failure, policy refusal, near-empty page, sign-in wall
    BROKEN = "broken"                # only definitive failures (NXDOMAIN/NODATA, refused, 404/410, no public address)
    TRANSIENT = "transient"          # timeouts, 5xx, 429, SERVFAIL, closed TLS handshakes: retry later


#: Verdicts that say "no working first-party site here" with certainty.
DEFINITIVE_NEGATIVE = frozenset({Verdict.UNRELATED, Verdict.PARKED, Verdict.SOCIAL, Verdict.DIRECTORY, Verdict.BROKEN})


@dataclass(frozen=True, slots=True)
class BusinessFacts:
    """What verification knows about a lead, read once before any network work."""

    name: str
    city: str = ""
    region: str = ""
    country: str = "US"
    trade: str = ""
    profession: str | None = None
    value_tier: int = 2
    phone_key: str = ""
    email: str = ""
    email_domain: str = ""
    #: Chain/franchise brand a source recorded (lets the identity check tell a franchisor's site apart).
    brand: str | None = None

    @classmethod
    def from_lead(cls, lead: BusinessLead, campaign_profession: str | None = None) -> BusinessFacts:
        prof = resolve_profession(lead.profession, campaign_profession, lead.category)
        trade = (prof.engine_trade if prof and prof.engine_trade else
                 legacy_config.CATEGORY_TO_TRADE.get((lead.category or "").strip().lower(), ""))
        mail = (lead.email or "").strip()
        domain = email_domain(mail)
        return cls(
            name=lead.name, city=lead.city or "", region=lead.region or "", country=(lead.country or "US").upper(),
            trade=trade, profession=prof.key if prof else None, value_tier=prof.value_tier if prof else 2,
            phone_key=phone_key(lead.phone or ""), email=mail,
            email_domain="" if not domain or is_free_mail(domain) else domain,
            brand=provenance_brand(lead.provenance or {}),
        )

    def identity_record(self) -> dict[str, Any]:
        """The ``business`` dict :func:`wse.verify.identity.classify` expects."""
        return {"name": self.name, "trade": self.trade, "phone_key": self.phone_key, "city": self.city,
                "email_domain": self.email_domain, "brand": self.brand}

    @property
    def phone_display(self) -> str:
        p = self.phone_key
        return f"{p[:3]}-{p[3:6]}-{p[6:]}" if len(p) == 10 else ""


def provenance_brand(provenance: Mapping[str, Any]) -> str | None:
    """A ``brand`` name recorded at the top level or by any source member
    (``provenance["sources"][source][i]["brand"]``, as Phase 2 discovery stores it)."""
    top = provenance.get("brand")
    if isinstance(top, str) and top.strip():
        return top.strip()
    sources = provenance.get("sources")
    if isinstance(sources, Mapping):
        for members in sources.values():
            for member in members if isinstance(members, list) else ():
                brand = member.get("brand") if isinstance(member, Mapping) else None
                if isinstance(brand, str) and brand.strip():
                    return brand.strip()
    return None


def resolve_profession(*texts: str | None) -> professions.Profession | None:
    for text in texts:
        if not text:
            continue
        found = professions.PROFESSIONS.get(text) or professions.resolve(text)
        if found is not None:
            return found
    return None


def is_parking_host(host: str) -> bool:
    return any(host_matches(host, p) for p in PARKING_HOSTS)


def is_shared_site_host(host: str) -> bool:
    """A builder host shared by all its customers (each site is a path), e.g. ``sites.google.com``."""
    return host in SHARED_SITE_HOSTS


def is_login_host(host: str) -> bool:
    return any(host_matches(host, h) for h in LOGIN_HOSTS)


def _site_depth(host: str) -> int:
    """Path segments that make up one customer site on ``host`` (0: the whole host is one site)."""
    if host in SHARED_SITE_HOSTS:
        return SHARED_SITE_HOSTS[host]
    for platform, depth in PATH_SITE_PLATFORMS.items():
        if host.endswith("." + platform):
            return depth
    return 0


def _split(url: str) -> tuple[str, str, str]:
    """(scheme, netloc, path) of ``url`` (a bare host gets https); empty strings when unparseable."""
    try:
        parts = urlsplit(url if "://" in url else "https://" + url)
    except ValueError:
        return "", "", ""
    return parts.scheme, parts.netloc, parts.path


def site_root(url: str) -> str:
    """The URL of the website ``url`` belongs to: the host's home page, or on a path-based builder
    the customer's site path (``https://sites.google.com/view/acme``)."""
    scheme, netloc, path = _split(url)
    segments = [s for s in path.split("/") if s][:_site_depth(host_of(url))]
    return urlunsplit((scheme, netloc, "/" + "/".join(segments) if segments else "/", "", ""))


def site_key(url_or_host: str) -> str:
    """What one probe covers: the host without ``www.``, plus the site path on a path-based builder.
    Used to skip sites already checked (never the registrable domain: a dead ``shop.acme.com``
    says nothing about ``acme.com``)."""
    host = host_of(url_or_host)
    depth = _site_depth(host)
    if not depth:
        return host
    segments = [s for s in _split(url_or_host)[2].split("/") if s][:depth]
    return "/".join([host, *segments]).lower()


def external_kind(url: str) -> Verdict | None:
    """SOCIAL / DIRECTORY / PARKED (or UNVERIFIABLE for a sign-in wall) when ``url`` is on such a
    host (checked before following a redirect). Builder sites under a directory domain are sites."""
    host = host_of(url)
    if not host or is_shared_site_host(host):
        return None
    if is_login_host(host):
        return Verdict.UNVERIFIABLE
    if is_social(host):
        return Verdict.SOCIAL
    if is_directory(host):
        return Verdict.DIRECTORY
    if is_parking_host(host):
        return Verdict.PARKED
    return None


@dataclass(frozen=True, slots=True)
class ParkingHits:
    """Parking phrases found on a page, by tier (matched at a word start)."""

    sale: frozenset[str] = frozenset()
    placeholder: frozenset[str] = frozenset()
    weak: frozenset[str] = frozenset()

    @property
    def sale_signature(self) -> bool:
        """A sale/parking lander: an explicit statement, or generic phrases backed by another phrase."""
        return bool(self.sale) or len(self.weak) >= 2 or bool(self.weak and self.placeholder)

    @property
    def any(self) -> bool:
        return self.sale_signature or bool(self.placeholder)


def parking_hits(pages: Sequence[Page]) -> ParkingHits:
    found: set[str] = set()
    for page in pages:
        text = f"{page.title} {page.text}"
        if len(text) < PARKING_TEXT_LIMIT:
            found.update(m.group(0).lower() for m in _PHRASE_RE.finditer(text))
    return ParkingHits(sale=frozenset(found & set(SALE_PHRASES)),
                       placeholder=frozenset(found & set(PLACEHOLDER_PHRASES)),
                       weak=frozenset(found & set(WEAK_PARKING_PHRASES)))


def parked_text(page: Page) -> bool:
    """True when the page carries a parking signature or a placeholder phrase."""
    return parking_hits([page]).any


def _without(page: Page, pattern: re.Pattern[str]) -> Page:
    """``page`` with every match of ``pattern`` blanked in the title, H1s, meta and text."""
    def sub(value: Any) -> Any:
        return pattern.sub(" ", value) if isinstance(value, str) else value

    return dataclasses.replace(page, title=sub(page.title), text=sub(page.text), h1=[sub(h) for h in page.h1],
                               meta={k: sub(v) for k, v in page.meta.items()})


def _domain_pattern(domain: str) -> re.Pattern[str]:
    names = sorted({domain, registrable(domain)} - {""}, key=len, reverse=True)
    return re.compile("|".join(re.escape(n) for n in names) or r"(?!)", re.IGNORECASE)


def judge_identity(record: dict[str, Any], page: Page, domain: str,
                   extra: Sequence[Page] = ()) -> tuple[str, dict[str, Any]]:
    """The engine's identity state for ``page`` (and ``extra`` pages), with the parking tiers in the
    module docstring applied on top. Extra states: ``placeholder_with_identity`` (a live page with a
    placeholder phrase that names the business but does not prove it is theirs: ambiguous)."""
    pages = [page, *extra]
    state, raw = legacy_identity.classify(record, page, domain, list(extra))
    signals: dict[str, Any] = dict(raw)
    if state in FIRST_PARTY_STATES or state == "franchise_or_brand" or signals.get("phone_match"):
        return state, signals
    hits = parking_hits(pages)
    if not hits.any and state != "parked_or_placeholder":
        return state, signals
    if hits.any:
        # What names the business once the parking wording and the domain name itself are removed
        # (parked pages are titled with their domain, which repeats the name's tokens).
        bare = [_without(_without(p, _STRIP_RE), _domain_pattern(domain)) for p in pages]
        _bare_state, evidence = legacy_identity.classify(record, bare[0], domain, bare[1:])
        named_in_head = bool(evidence.get("name_in_head"))
        named = named_in_head or bool(evidence.get("name_on_page") or evidence.get("city_on_page"))
        if hits.sale_signature and not named_in_head:
            signals["parking"] = "sale_or_parking"
            return "parked_or_placeholder", signals
        if not hits.sale_signature and not named:
            signals["parking"] = "placeholder"
            return "parked_or_placeholder", signals
    # A live page that mentions a placeholder (or a false substring hit of the engine's list): judge
    # it as if the phrase were absent, and never call it parked or unrelated while it names the business.
    cleaned = [_without(p, _STRIP_RE) for p in pages]
    state, raw = legacy_identity.classify(record, cleaned[0], domain, cleaned[1:])
    signals = dict(raw)
    if hits.any:
        signals["parking_phrase_ignored"] = True
        if state not in FIRST_PARTY_STATES and state not in ("ambiguous_name_match", "franchise_or_brand"):
            state = "placeholder_with_identity"
    return state, signals


def _thin(pages: Sequence[Page]) -> bool:
    """No phone number and fewer than ``MIN_JUDGE_WORDS`` words: nothing to judge identity by."""
    if any(p.phones for p in pages):
        return False
    count = sum(len(tokens(" ".join([p.title, *[h for h in p.h1 if isinstance(h, str)], p.text]))) for p in pages)
    return count < MIN_JUDGE_WORDS


@dataclass(slots=True)
class SiteProbe:
    target: str
    verdict: Verdict
    via: str = ""
    identity: str | None = None
    signals: dict[str, Any] = field(default_factory=dict)
    final_url: str = ""
    status: int = 0
    error: str = ""
    attempts: list[dict[str, Any]] = field(default_factory=list)
    latency_ms: int = 0
    #: The site's quality audit (:meth:`wse.app.verify.quality.SiteQuality.as_dict`), first-party sites only.
    quality: dict[str, Any] | None = None
    #: Email addresses the business lists on its site (:func:`wse.app.verify.quality.site_emails`).
    emails: list[str] = field(default_factory=list)

    @property
    def first_party(self) -> bool:
        return self.verdict is Verdict.FIRST_PARTY

    @property
    def transient(self) -> bool:
        return self.verdict is Verdict.TRANSIENT

    @property
    def page_judged(self) -> bool:
        """A readable page was compared with the business (its phone and name), whatever the result."""
        return self.identity is not None and self.verdict in _JUDGED

    def detail(self) -> dict[str, Any]:
        out: dict[str, Any] = {"verdict": self.verdict.value, "attempts": self.attempts}
        if self.identity:
            out["identity"] = self.identity
        if self.signals:
            out["signals"] = {k: v for k, v in self.signals.items() if isinstance(v, (bool, int, float, str))}
        if self.final_url:
            out["final_url"] = self.final_url
        if self.status:
            out["status"] = self.status
        if self.error:
            out["error"] = self.error
        if self.quality is not None:
            out["quality"] = {"score": self.quality.get("score"), "poor": self.quality.get("poor"),
                              "issues": [i.get("code") for i in self.quality.get("issues") or []]}
        if self.emails:
            out["emails_found"] = len(self.emails)
        return out


def _home_urls(domain: str) -> list[str]:
    hosts = [domain]
    if registrable(domain) == domain and not domain.startswith("www."):
        hosts.append("www." + domain)
    return [f"{scheme}://{h}/" for scheme in ("https", "http") for h in hosts]


def _scheme_twin(url: str) -> str:
    if url.startswith("https://"):
        return "http://" + url[len("https://"):]
    if url.startswith("http://"):
        return "https://" + url[len("http://"):]
    return url


_STATE_VERDICTS = {
    "parked_or_placeholder": Verdict.PARKED, "ambiguous_name_match": Verdict.AMBIGUOUS,
    "placeholder_with_identity": Verdict.AMBIGUOUS, "thin_page": Verdict.UNVERIFIABLE,
}
#: Verdicts reached by reading and judging a page.
_JUDGED = frozenset({Verdict.FIRST_PARTY, Verdict.AMBIGUOUS, Verdict.UNRELATED, Verdict.PARKED})


def _verdict_for_state(state: str) -> Verdict:
    if state in FIRST_PARTY_STATES:
        return Verdict.FIRST_PARTY
    return _STATE_VERDICTS.get(state, Verdict.UNRELATED)


def _aggregate_failures(results: list[FetchResult]) -> tuple[Verdict, FetchResult | None]:
    """BROKEN only when every attempt failed definitively; any unverifiable or transient attempt wins."""
    classes = [r.fetch_class for r in results]
    if FetchClass.UNVERIFIABLE in classes:
        return Verdict.UNVERIFIABLE, results[classes.index(FetchClass.UNVERIFIABLE)]
    if FetchClass.TRANSIENT in classes:
        return Verdict.TRANSIENT, results[classes.index(FetchClass.TRANSIENT)]
    return Verdict.BROKEN, (results[-1] if results else None)


async def probe_site(http: SafeHttpClient, facts: BusinessFacts, domain: str, *, start_url: str | None = None,
                     follow_contact: bool = True, via: str = "", home_fallback: bool = True) -> SiteProbe:
    """Fetch ``domain`` (``start_url`` first when given, then https/http x apex/www home pages) and
    classify it. Redirects to social, directory, parking or sign-in hosts are not followed.

    On a shared builder host (``sites.google.com``), or with ``home_fallback=False``, only
    ``start_url`` (in both schemes) is fetched: the host's home page is not the business's. When a
    deep ``start_url`` forwards to a profile, the home pages still decide; the profile verdict stands
    only when every home page failed definitively.
    """
    started = time.monotonic()
    domain = domain.strip().lower().rstrip(".").removeprefix("www.")
    site = registrable(domain)
    if start_url and (not home_fallback or is_shared_site_host(domain)):
        urls = list(dict.fromkeys([start_url, _scheme_twin(start_url)]))
    else:
        urls = list(dict.fromkeys([u for u in (start_url, *_home_urls(domain)) if u]))
    results: list[FetchResult] = []
    page_result: FetchResult | None = None
    deep_redirect: FetchResult | None = None
    dead_hosts: set[str] = set()
    nx_hosts: set[str] = set()
    transient = 0

    def done(verdict: Verdict, **kw: Any) -> SiteProbe:
        probe = SiteProbe(target=domain, verdict=verdict, via=via, attempts=[r.summary() for r in results],
                          latency_ms=int((time.monotonic() - started) * 1000), **kw)
        return probe

    pending = deque(urls)
    while pending:
        url = pending.popleft()
        host = hostname(url)
        if host in dead_hosts or (host.startswith("www.") and host[4:] in nx_hosts):
            continue  # no address (RFC 8020: nothing exists below an NXDOMAIN name)
        result = await http.fetch(url, stop_redirect=lambda target: external_kind(target) is not None,
                                  retry_timeouts=False)
        results.append(result)
        cls = result.fetch_class
        if cls is FetchClass.REDIRECT_STOPPED:
            if url == start_url and pending and deep_redirect is None:
                deep_redirect = result  # a deep link to a profile: the business's home page decides first
                continue
            kind = external_kind(result.location) or Verdict.UNRELATED
            return done(kind, final_url=result.location, status=result.status)
        if cls is FetchClass.LIVE:
            page_result = result
            break
        if result.error in _DEAD_HOST_ERRORS:
            dead_hosts.add(host)
            if result.error == "dns_nxdomain":
                nx_hosts.add(host)
        if cls is FetchClass.TRANSIENT and result.error not in NOT_RETRIED_ERRORS:
            transient += 1
            if transient >= MAX_TRANSIENT_ATTEMPTS:
                break
            # Regression: a firewall that drops port 443 instead of refusing it used up both slow attempts on https
            # (apex, then www), so a site that works on plain http was never read and its business stayed unresolved.
            twin = _scheme_twin(url)
            if result.error in TIMEOUT_ERRORS and twin in pending:
                pending.remove(twin)
                pending.appendleft(twin)

    if page_result is None:
        verdict, sample = _aggregate_failures([r for r in results if r is not deep_redirect])
        if deep_redirect is not None and verdict is Verdict.BROKEN:
            kind = external_kind(deep_redirect.location) or Verdict.UNRELATED
            return done(kind, final_url=deep_redirect.location, status=deep_redirect.status)
        return done(verdict, status=sample.status if sample else 0, error=sample.error if sample else "",
                    final_url=sample.final_url if sample else "")

    record = facts.identity_record()
    final_host = host_of(page_result.final_url)
    offsite = bool(final_host and registrable(final_host) != registrable(domain))
    # Parsing and judging a page (up to 1.5 MB) is CPU work: it runs in the bounded worker pool, never on
    # the event loop, so other fetches and their deadlines keep running meanwhile.
    reading = await run_cpu(_read_home, record, page_result, domain, follow_contact and not offsite)
    home_attempts = list(results)

    def same_site_only(target: str) -> bool:
        return registrable(host_of(target)) != site or external_kind(target) is not None

    subs: list[FetchResult] = []
    if reading.contact_urls:
        subs = list(await asyncio.gather(*(http.fetch(u, stop_redirect=same_site_only) for u in reading.contact_urls)))
        results.extend(subs)
    state, signals = await run_cpu(_settle, record, reading, subs, domain,
                                   registrable(final_host) if offsite else None)
    if deep_redirect is not None:
        signals["deep_link_redirect"] = (external_kind(deep_redirect.location) or Verdict.UNRELATED).value
    verdict = _verdict_for_state(state)
    if verdict is not Verdict.FIRST_PARTY:
        return done(verdict, identity=state, signals=dict(signals), final_url=page_result.final_url,
                    status=page_result.status)
    # The business's own site: audit it, and collect the emails it lists (a poor site with none on the pages
    # read so far gets one contact page read for them).
    quality, emails = await run_cpu(_assess, reading, page_result, home_attempts, facts.name)
    if quality["poor"] and not emails and follow_contact and not offsite:
        fetched = {r.url for r in results}
        extra = [u for u in _contact_links(reading.page, page_result.final_url) if u not in fetched][:1]
        if extra:
            more = list(await asyncio.gather(*(http.fetch(u, stop_redirect=same_site_only) for u in extra)))
            results.extend(more)
            emails = await run_cpu(_emails_from, more, page_result.final_url, facts.name)
    return done(verdict, identity=state, signals=dict(signals), final_url=page_result.final_url,
                status=page_result.status, quality=quality, emails=emails)


def _contact_links(page: Page, base_url: str) -> list[str]:
    links = [u for u, t in page.internal_links(base_url)
             if any(h in f"{u} {t}".lower() for h in legacy_identity.CONTACT_HINTS)]
    return list(dict.fromkeys(links))


def _assess(reading: _Reading, page_result: FetchResult, home_attempts: list[FetchResult],
            name: str) -> tuple[dict[str, Any], list[str]]:
    """The home page's quality audit and the emails on the pages read (home and contact pages, as already
    parsed). Blocking CPU work (:func:`run_cpu`)."""
    from .quality import assess, site_emails

    quality = assess(reading.page, page_result, home_attempts)
    return quality.as_dict(), site_emails([reading.page, *reading.extra], host_of(page_result.final_url), name)


def _emails_from(subs: list[FetchResult], site_url: str, name: str) -> list[str]:
    from .quality import site_emails

    pages = [parse(s.text()) for s in subs if s.fetch_class is FetchClass.LIVE]
    return site_emails(pages, host_of(site_url), name)


@dataclass(slots=True)
class _Reading:
    """The home page as read and judged, and the contact pages worth fetching for more evidence."""

    page: Page
    state: str
    signals: dict[str, Any]
    contact_urls: list[str]
    #: The live contact pages, parsed (set by :func:`_settle`).
    extra: list[Page] = field(default_factory=list)


def _read_home(record: dict[str, Any], result: FetchResult, domain: str, want_contacts: bool) -> _Reading:
    """Parse and judge the home page; pick contact pages when only the name (not the phone) matched.
    Blocking CPU work: called through :func:`run_cpu`."""
    page = parse(result.text())
    state, signals = judge_identity(record, page, domain)
    urls: list[str] = []
    if (want_contacts and not signals.get("phone_match")
            and (signals.get("name_partial") or signals.get("domain_from_name"))
            and state not in ("parked_or_placeholder", "franchise_or_brand")):
        urls = _contact_links(page, result.final_url)[:MAX_CONTACT_PAGES]
    return _Reading(page=page, state=state, signals=dict(signals), contact_urls=urls)


def _settle(record: dict[str, Any], reading: _Reading, subs: Sequence[FetchResult], domain: str,
            offsite_to: str | None) -> tuple[str, dict[str, Any]]:
    """The final identity state and signals: re-judged with the live contact pages, then adjusted for an
    off-site redirect (``offsite_to``: the registrable domain the home page ended on, None when it stayed)
    and for thin pages. Blocking CPU work: called through :func:`run_cpu`."""
    page, state, signals = reading.page, reading.state, dict(reading.signals)
    extra = [parse(s.text()) for s in subs if s.fetch_class is FetchClass.LIVE]
    reading.extra = extra
    if extra:
        state, raw = judge_identity(record, page, domain, extra)
        signals = dict(raw)
    if offsite_to is not None:
        signals["redirected_to"] = offsite_to
        if state in FIRST_PARTY_STATES:
            signals["offsite_redirect"] = True  # identity holds; the site lives on another domain
        elif state == "unrelated_page":
            state = "redirect_offsite"
        # Regression: any other off-site redirect (a page naming the business without its phone, such as its
        # renamed site) became redirect_offsite, read as UNRELATED: a definitive negative that allowed the explicit
        # "we couldn't find a website" email. It keeps its own state (ambiguous_name_match: never definitive).
    if state in ("unrelated_page", "redirect_offsite") and _thin([page, *extra]):
        # A client-rendered shell or splash page: live, but nothing to judge. Never definitive.
        signals["thin_page"] = True
        state = "thin_page"
    return state, signals


# ------------------------------------------------------------------------------------- listed site


class ListedKind(StrEnum):
    EMPTY = "empty"
    INVALID = "invalid"
    SOCIAL = "social"
    DIRECTORY = "directory"
    SITE = "site"


_SPLIT = re.compile(r"[\s,;|]+")


def classify_listed_url(raw: str | None) -> tuple[ListedKind, str, list[str]]:
    """(kind, url to probe or the profile url, every URL found). A listing may hold several URLs:
    the first first-party-looking one is probed; profiles alone make it SOCIAL/DIRECTORY."""
    parts = [p for p in _SPLIT.split((raw or "").strip()) if p]
    if not parts:
        return ListedKind.EMPTY, "", []
    kinds: list[tuple[ListedKind, str]] = []
    for part in parts:
        host = host_of(part)
        if not host:
            kinds.append((ListedKind.INVALID, part))
        elif is_shared_site_host(host):
            kinds.append((ListedKind.SITE, part if "://" in part else "https://" + part))
        elif is_social(host):
            kinds.append((ListedKind.SOCIAL, part))
        elif is_directory(host):
            kinds.append((ListedKind.DIRECTORY, part))
        else:
            url = part if "://" in part else "https://" + part
            kinds.append((ListedKind.SITE, url))
    for wanted in (ListedKind.SITE, ListedKind.SOCIAL, ListedKind.DIRECTORY):
        for kind, url in kinds:
            if kind is wanted:
                return kind, url, parts
    return ListedKind.INVALID, parts[0], parts


@dataclass(slots=True)
class ListedCheck:
    kind: ListedKind
    url: str = ""
    urls: list[str] = field(default_factory=list)
    probe: SiteProbe | None = None

    @property
    def domain(self) -> str:
        return host_of(self.url) if self.kind is ListedKind.SITE else ""

    @property
    def key(self) -> str:
        """The :func:`site_key` of what the listed probe covered ("" when nothing was probed)."""
        return site_key(self.url) if self.kind is ListedKind.SITE else ""

    @property
    def outcome(self) -> str:
        if self.probe is not None:
            return self.probe.verdict.value
        return self.kind.value


async def check_listed(http: SafeHttpClient, facts: BusinessFacts, listed: str | None) -> ListedCheck:
    kind, url, urls = classify_listed_url(listed)
    check = ListedCheck(kind=kind, url=url, urls=urls)
    if kind is ListedKind.SITE:
        domain = host_of(url)
        try:
            parts = urlsplit(url)
            deep = parts.path not in ("", "/") or bool(parts.query)
        except ValueError:
            deep = False
        start = url if deep or is_shared_site_host(domain) else None
        check.probe = await probe_site(http, facts, domain, start_url=start, via="listed")
    return check


def parent_site(check: ListedCheck) -> str | None:
    """The registrable parent of a listed subdomain (``shop.acme.com`` -> ``acme.com``): only the
    listed host itself was probed, so the parent deserves a check of its own. None for builder and
    directory hosts, whose parent is not the business's."""
    host = check.domain
    if not host or host.replace(".", "").isdigit() or ":" in host:
        return None  # nothing listed, or an IP literal: no parent domain
    parent = registrable(host)
    if parent == host or _site_depth(host) or external_kind(f"https://{parent}/") is not None:
        return None
    return parent


def profile_urls(urls: list[str]) -> list[str]:
    """The social or directory profile URLs among ``urls`` (builder sites are not profiles)."""
    out = []
    for url in urls:
        host = host_of(url)
        if host and not is_shared_site_host(host) and (is_social(host) or is_directory(host)):
            out.append(url)
    return out


__all__ = [
    "CPU_WORKERS", "DEFINITIVE_NEGATIVE", "FIRST_PARTY_STATES", "LOGIN_HOSTS", "MIN_JUDGE_WORDS", "PARKED_PHRASES",
    "PARKING_HOSTS",
    "PATH_SITE_PLATFORMS", "PLACEHOLDER_PHRASES", "SALE_PHRASES", "SHARED_SITE_HOSTS", "WEAK_PARKING_PHRASES",
    "BusinessFacts", "ListedCheck", "ListedKind", "ParkingHits", "SiteProbe", "Verdict", "check_listed",
    "classify_listed_url", "external_kind", "is_login_host", "is_parking_host", "is_shared_site_host",
    "judge_identity", "parent_site", "parked_text", "parking_hits", "probe_site", "profile_urls", "resolve_profession",
    "run_cpu", "site_key", "site_root",
]
