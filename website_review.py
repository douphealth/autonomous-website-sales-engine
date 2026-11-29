"""Conservative, opt-in local website discovery triage using Brave Web Search.

Never concludes that a business has no website from missing search results.
No provider responses are retained; no automated outreach or public export.
"""
from __future__ import annotations

import argparse
import csv
import html
import json
import os
import re
import time
from collections import Counter
from dataclasses import dataclass
from pathlib import Path
from typing import Callable
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode, urlsplit
from urllib.request import Request, urlopen

SEARCH_ENDPOINT = "https://api.search.brave.com/res/v1/web/search"
DIRECTORY_HOSTS = frozenset({
    "facebook.com", "instagram.com", "linkedin.com", "yelp.com", "bbb.org",
    "yellowpages.com", "angi.com", "homeadvisor.com", "thumbtack.com",
    "google.com", "maps.google.com", "bing.com", "mapquest.com", "nextdoor.com",
    "chamberofcommerce.com", "manta.com", "superpages.com", "buildzoom.com",
})
FREE_MAIL = frozenset({
    "gmail.com", "yahoo.com", "outlook.com", "hotmail.com", "icloud.com",
    "aol.com", "proton.me", "protonmail.com", "live.com", "msn.com",
    "att.net", "sbcglobal.net", "spectrum.net", "comcast.net",
})
GENERIC_WORDS = frozenset({
    "the", "and", "llc", "inc", "corp", "co", "company", "service", "services",
    "plumber", "plumbing", "electrician", "electric", "electrical", "contractor",
})

@dataclass(frozen=True, slots=True)
class Review:
    status: str
    queries: int = 0
    possible_host: str = ""

def words(value: str) -> set[str]:
    return set(re.findall(r"[a-z0-9]+", html.unescape(value).lower()))

def host_of(url: str) -> str:
    try:
        parsed = urlsplit(url)
        if parsed.scheme not in {"http", "https"} or parsed.username or parsed.password:
            return ""
        return (parsed.hostname or "").lower().removeprefix("www.").rstrip(".")
    except ValueError:
        return ""

def host_matches(host: str, domain: str) -> bool:
    return bool(host and domain and (host == domain or host.endswith("." + domain)))

def email_domain(value: str) -> str:
    if "@" not in value:
        return ""
    domain = value.rsplit("@", 1)[1].strip().lower().rstrip(".")
    if not re.fullmatch(r"[a-z0-9-]+(?:\.[a-z0-9-]+)+", domain):
        return ""
    if any(host_matches(domain, known) for known in FREE_MAIL):
        return ""
    return domain

def phone_digits(value: str) -> str:
    digits = re.sub(r"\D", "", value)
    if len(digits) == 11 and digits.startswith("1"):
        digits = digits[1:]
    return digits if len(digits) == 10 else ""

def classify_results(lead: dict[str, str], results: list[dict]) -> Review:
    distinctive = words(lead.get("name", "")) - GENERIC_WORDS
    location = words(lead.get("city", ""))
    phone = phone_digits(lead.get("phone", ""))
    mail_host = email_domain(lead.get("email", ""))
    directory_match = False
    ambiguous = False
    for result in results:
        url = str(result.get("url") or "")
        host = host_of(url)
        if not host:
            continue
        title = str(result.get("title") or "")
        snippet = str(result.get("description") or "")
        text = title + " " + snippet
        title_words = words(title)
        all_words = words(text)
        name_match = bool(distinctive and distinctive <= title_words)
        city_match = bool(location and location <= all_words)
        phone_match = bool(phone and phone in re.sub(r"\D", "", text))
        domain_match = host_matches(host, mail_host)
        directory = any(host_matches(host, x) for x in DIRECTORY_HOSTS)
        # A domain match or search snippet is only a signal, not direct site/identity proof.
        corroborated = name_match and (city_match or phone_match or domain_match)
        if directory:
            directory_match |= corroborated
        elif corroborated:
            return Review("possible_first_party_site", possible_host=host)
        elif name_match or phone_match or domain_match:
            ambiguous = True
    if ambiguous:
        return Review("ambiguous_match")
    if directory_match:
        return Review("directory_presence_only")
    return Review("not_found_in_search")

class BudgetExhausted(Exception):
    pass

class SearchUnavailable(Exception):
    pass

class BraveSearch:
    def __init__(self, key: str, budget: int, *, timeout: float = 15):
        if not key or not 1 <= budget <= 1000:
            raise ValueError("Provide a key and explicit request budget (1-1000)")
        self.key = key
        self.budget = budget
        self.used = 0
        self.timeout = timeout

    def __call__(self, query: str) -> list[dict]:
        if self.used >= self.budget:
            raise BudgetExhausted
        self.used += 1  # Count failures too; no automatic paid retries.
        query = query[:300]
        url = SEARCH_ENDPOINT + "?" + urlencode({
            "q": query, "count": 10, "country": "US", "search_lang": "en",
            "spellcheck": "false",
        })
        req = Request(url, headers={
            "Accept": "application/json", "X-Subscription-Token": self.key,
            "User-Agent": "AutonomousWebsiteSalesEngine/0.2",
        })
        try:
            with urlopen(req, timeout=self.timeout) as response:
                data = json.loads(response.read(2_000_001))
            if not isinstance(data, dict) or data.get("error"):
                raise SearchUnavailable("provider_error")
            return list((data.get("web") or {}).get("results") or [])
        except HTTPError as exc:
            # Never include request URL, headers, query or provider response in errors.
            raise SearchUnavailable(f"http_{exc.code}") from None
        except (URLError, TimeoutError, ValueError, TypeError) as exc:
            raise SearchUnavailable(type(exc).__name__) from None

def review_lead(lead: dict[str, str], search: Callable[[str], list[dict]]) -> Review:
    name = lead.get("name", "").strip()
    city = lead.get("city", "").strip()
    region = lead.get("region", "").removeprefix("US-").strip()
    if not name or not city or not region:
        return Review("insufficient_identity")
    query = " ".join((name, city, region))
    used = 0
    try:
        used += 1
        first = classify_results(lead, search(query))
        if first.status == "possible_first_party_site":
            return Review(first.status, used, first.possible_host)
        used += 1
        second = classify_results(lead, search(query + " " + lead.get("trade", "") + " official website"))
        if second.status == "possible_first_party_site":
            return Review(second.status, used, second.possible_host)
        if "ambiguous_match" in (first.status, second.status):
            return Review("ambiguous_match", used)
        if "directory_presence_only" in (first.status, second.status):
            return Review("directory_presence_only", used)
        return Review("not_found_in_search", used)
    except BudgetExhausted:
        return Review("budget_exhausted", max(used - 1, 0))
    except SearchUnavailable:
        return Review("search_unavailable", used)

def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--input", required=True, type=Path)
    p.add_argument("--search-budget", type=int, default=0)
    p.add_argument("--show", action="store_true",
                   help="Display provisional matches transiently in your local terminal")
    args = p.parse_args()
    if os.environ.get("GITHUB_ACTIONS") == "true":
        p.error("Website review runs locally, not in public CI")
    counts = Counter()
    search = None
    if args.search_budget:
        key = os.environ.get("BRAVE_API_KEY", "")
        if not key or not 1 <= args.search_budget <= 1000:
            p.error("Set BRAVE_API_KEY and an explicit budget from 1 to 1000")
        search = BraveSearch(key, args.search_budget)
    with args.input.open(encoding="utf-8", newline="") as stream:
        for lead in csv.DictReader(stream):
            counts["input"] += 1
            if not search:
                status = "corporate_email_domain_hint" if email_domain(lead.get("email", "")) else "awaiting_search"
                result = Review(status)
            elif search.used >= search.budget:
                result = Review("budget_exhausted")
            else:
                result = review_lead(lead, search)
                time.sleep(0.1)
            counts[result.status] += 1
            if args.show:
                print(lead.get("name", ""), result.status, result.possible_host)
            if result.status == "search_unavailable":
                counts["stopped_on_provider_error"] += 1
                break
    print(json.dumps({
        "counts": dict(counts), "requests_used": search.used if search else 0,
        "verified_no_website": 0,
        "note": "All search classifications are provisional. Confirm first-party ownership and operation independently.",
    }, indent=2))

if __name__ == "__main__":
    main()
