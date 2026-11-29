"""First-party website identity verification.

States (strongest first):
  verified_first_party   exact business phone on the site AND (name in title/H1/
                         site-name/JSON-LD OR domain label derived from the name)
  probable_first_party   distinctive name in title/H1 + locality + trade words,
                         or phone match with partial name agreement
  ambiguous_name_match   name tokens appear but are not corroborated
  franchise_or_brand     national/brand site (not an independent owner's site)
  parked_or_placeholder  for-sale / parking / coming-soon pages
  unrelated_page         reachable but no identity signal
  access_denied          401/403/429 or unreachable robots: server exists, unverifiable
  robots_disallowed      site asks crawlers not to fetch; respected, unverifiable
  dns_unresolved         neither apex nor www resolves (listed site defunct, or wrong guess)
  http_error/tls_error/non_html/unreachable   other failures (never evidence of absence)
"""
from __future__ import annotations

import hashlib
from dataclasses import dataclass, field

from .. import config
from ..net import Fetcher, Response
from ..text import distinctive, host_of, registrable, tokens, words
from .page import Page, parse

PARKED = ("domain is for sale", "buy this domain", "domain name is for sale", "this domain may be for sale",
          "domain for sale", "parked free", "parkingcrew", "sedoparking", "hugedomains", "dan.com",
          "afternic", "this site is under construction", "website coming soon", "coming soon!",
          "future home of", "godaddy.com/websites", "account suspended", "default web site page",
          "welcome to nginx", "apache2 ubuntu default page", "it works!", "index of /")
CONTACT_HINTS = ("contact", "about", "location", "service-area", "reach")


@dataclass
class IdentityResult:
    state: str
    domain: str
    url: str = ""
    final_url: str = ""
    https: bool = False
    signals: dict = field(default_factory=dict)
    content_hash: str = ""
    page: Page | None = None
    response: Response | None = None

    @property
    def is_first_party(self) -> bool:
        return self.state in ("verified_first_party", "probable_first_party")


def classify(business: dict, page: Page, domain: str, extra_pages: list[Page] = ()) -> tuple[str, dict]:
    trade_words = config.TRADE_WORDS.get(business["trade"], frozenset())
    core = set(distinctive(business["name"], trade_words))
    name_all = {t for t in tokens(business["name"]) if t not in config.LEGAL_WORDS and t not in config.STOP_WORDS}
    pages = [page, *extra_pages]
    text = " ".join(p.text for p in pages)
    lower = text.lower()
    head = " ".join([page.title, *page.h1, page.meta.get("og:site_name", ""), page.meta.get("og:title", "")])
    ld_names = " ".join(str(o.get("name", "")) for p in pages for o in p.jsonld_objects() if isinstance(o.get("name", ""), str))
    head_words = words(head + " " + ld_names)
    all_words = words(text + " " + head)
    phones = set().union(*(p.phones for p in pages))
    phone = business.get("phone_key") or ""
    label = registrable(domain).split(".")[0].replace("-", "")
    name_slug = "".join(t for t in tokens(business["name"]) if t not in config.LEGAL_WORDS)
    core_slug = "".join(sorted(core, key=lambda t: business["name"].lower().find(t)))
    city = words(business.get("city") or "")
    signals = {
        "phone_match": bool(phone and phone in phones),
        "phones_on_page": len(phones),
        "name_in_head": bool(core and core <= head_words) or bool(not core and name_all and name_all <= head_words),
        "name_on_page": bool(core and core <= all_words) or bool(not core and name_all and name_all <= all_words),
        "name_partial": bool(core and len(core & all_words) >= max(1, len(core) - 1)),
        "domain_from_name": bool(label and (label == name_slug or (len(core_slug) >= 4 and core_slug in label))),
        "city_on_page": bool(city and city <= all_words),
        "trade_on_page": bool(trade_words & all_words),
        "ohio_on_page": bool({"oh", "ohio"} & all_words),
        "own_email_domain": bool(business.get("email_domain") and registrable(domain) == business.get("email_domain")),
    }
    if len(lower) < 40000 and any(p in lower for p in PARKED) and not signals["phone_match"]:
        return "parked_or_placeholder", signals
    brand = business.get("brand")
    if brand and words(brand) and words(brand) <= head_words and not signals["domain_from_name"]:
        return "franchise_or_brand", signals
    s = signals
    if s["phone_match"] and (s["name_in_head"] or s["domain_from_name"] or s["name_on_page"]):
        return "verified_first_party", signals
    if s["phone_match"] and s["name_partial"] and (s["city_on_page"] or s["trade_on_page"]):
        return "probable_first_party", signals
    if s["name_in_head"] and s["domain_from_name"] and (s["city_on_page"] or s["ohio_on_page"]) and s["trade_on_page"]:
        return "probable_first_party", signals
    if s["own_email_domain"] and (s["domain_from_name"] or s["name_partial"]):
        # The business sends email from this domain and the live site matches its name.
        return "probable_first_party", signals
    if s["domain_from_name"] and (s["name_partial"] or s["trade_on_page"]):
        return "ambiguous_name_match", signals
    if s["name_on_page"] or (s["domain_from_name"] and s["trade_on_page"]):
        return "ambiguous_name_match", signals
    return "unrelated_page", signals


def _failure_state(responses: list[Response]) -> tuple[str, dict]:
    codes = [r.error or str(r.status) for r in responses]
    statuses = {r.status for r in responses if r.status}
    info = {"attempts": codes}
    if any(r.error == "robots_disallowed" for r in responses):
        return "robots_disallowed", info
    if statuses & {401, 403, 429} or any(r.error == "robots_unreachable" for r in responses):
        return "access_denied", info          # a live server exists; identity unverifiable
    if responses and all(r.error in ("dns_error", "non_public_address") for r in responses):
        return "dns_unresolved", info
    if any(s >= 400 for s in statuses):
        return "http_error", info
    if statuses:
        return "non_html", info
    if any(r.error.startswith("tls") for r in responses):
        return "tls_error", info
    return "unreachable", info


def verify(fetcher: Fetcher, business: dict, domain: str, *, follow_contact: bool = True) -> IdentityResult:
    """Try https/http x apex/www home pages; if the phone is not on the home page,
    read up to two same-site contact/about pages before deciding."""
    response = None
    failures: list[Response] = []
    apex_dns_failed = False
    for url in (f"https://{domain}/", f"https://www.{domain}/", f"http://{domain}/", f"http://www.{domain}/"):
        if apex_dns_failed and "://www." not in url:
            continue  # apex has no address; only the www host can still answer
        r = fetcher.get(url)
        if r.ok and r.is_html:
            response = r
            break
        failures.append(r)
        if r.error == "robots_disallowed":
            break
        if r.error in ("dns_error", "non_public_address") and "://www." not in url:
            apex_dns_failed = True
        if r.error in ("timeout", "connection_error") and url.startswith("https://") and "://www." not in url:
            # Host resolves but does not answer TLS: one plain-http attempt, then stop.
            plain = fetcher.get(f"http://{domain}/")
            if plain.ok and plain.is_html:
                response = plain
            else:
                failures.append(plain)
            break
    if response is None:
        state, info = _failure_state(failures)
        last = failures[-1] if failures else None
        return IdentityResult(state, domain, url=last.url if last else "", response=last, signals=info)
    final_host = host_of(response.final_url)
    page = parse(response.text())
    extra: list[Page] = []
    state, signals = classify(business, page, domain)
    offsite = bool(final_host and registrable(final_host) != registrable(domain))
    if (follow_contact and not offsite and not signals["phone_match"]
            and (signals["name_partial"] or signals["domain_from_name"])
            and state not in ("parked_or_placeholder", "franchise_or_brand")):
        candidates = [u for u, t in page.internal_links(response.final_url)
                      if any(h in (u + " " + t).lower() for h in CONTACT_HINTS)]
        for url in list(dict.fromkeys(candidates))[:2]:
            sub = fetcher.get(url)
            if sub.ok and sub.is_html:
                extra.append(parse(sub.text()))
        if extra:
            state, signals = classify(business, page, domain, extra)
    if offsite:
        signals["redirected_to"] = registrable(final_host)
        if state in ("verified_first_party", "probable_first_party"):
            signals["offsite_redirect"] = True  # identity holds; the site lives on another domain
        elif state not in ("parked_or_placeholder", "franchise_or_brand"):
            state = "redirect_offsite"  # e.g. builder shutdown notice, platform or unrelated site
    return IdentityResult(state, domain, url=response.url, final_url=response.final_url,
                          https=response.final_url.startswith("https://"), signals=signals,
                          content_hash=hashlib.sha256(response.body).hexdigest(), page=page, response=response)
