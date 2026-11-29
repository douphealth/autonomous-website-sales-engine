"""Autonomous zero-key evidence pipeline. No speculative domain scanning or raw CI output."""
from __future__ import annotations

import argparse
import ipaddress
import json
import re
import time
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from dataclasses import asdict
from pathlib import Path
from urllib.parse import urlencode
from urllib.request import Request, urlopen
from urllib.error import URLError

from market_pipeline import MARKETS, discover
from website_review import email_domain, DIRECTORY_HOSTS, host_matches

DNS_ENDPOINT = "https://cloudflare-dns.com/dns-query"
MAX_DNS_BYTES = 65536
MAX_DOMAINS = 250
MAX_WORKERS = 4

def eligible_domain(email):
    domain = email_domain(email)
    if not domain or len(domain) > 253 or any(host_matches(domain, d) for d in DIRECTORY_HOSTS):
        return ""
    labels = domain.split(".")
    if not all(re.fullmatch(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?", x) for x in labels):
        return ""
    if labels[-1] in {"local", "localhost", "test", "example", "invalid", "internal", "onion", "arpa"}:
        return ""
    if not re.fullmatch(r"[a-z]{2,63}", labels[-1]):
        return ""
    return domain

def dns_query(domain, record_type):
    req = Request(DNS_ENDPOINT + "?" + urlencode({"name":domain,"type":record_type}),
                  headers={"Accept":"application/dns-json","User-Agent":"WebsiteSalesEngine/0.4"})
    with urlopen(req, timeout=5) as response:
        data = response.read(MAX_DNS_BYTES + 1)
    if len(data) > MAX_DNS_BYTES:
        raise ValueError("DNS response too large")
    return json.loads(data)

def has_public_address(payload):
    if not isinstance(payload, dict) or payload.get("TC") or payload.get("Status") not in (0, 3):
        raise ValueError("DNS response is incomplete or unsuccessful")
    if payload["Status"] == 3:
        return False
    for answer in payload.get("Answer") or []:
        if answer.get("type") in (1, 28):
            try:
                if ipaddress.ip_address(answer["data"]).is_global:
                    return True
            except (ValueError, KeyError):
                raise ValueError("Malformed address answer") from None
    return False

def probe(domain, query=dns_query):
    # The fixed resolver only receives business email domain names, not personal contacts.
    try:
        for name in (domain, "www." + domain):
            for kind in ("A", "AAAA"):
                if has_public_address(query(name, kind)):
                    return "public_dns_address_hint"
        return "no_public_dns_address_found"
    except (URLError, TimeoutError, OSError, ValueError, TypeError):
        return "dns_unavailable"

def run_evidence(candidates, *, lookup=probe, budget=MAX_DOMAINS):
    if not 0 <= budget <= MAX_DOMAINS:
        raise ValueError("Invalid DNS domain budget")
    domains = [eligible_domain(c.email) for c in candidates]
    # Deduplicate queries across candidates; budget is per domain, max four DNS requests.
    selected = list(dict.fromkeys(d for d in domains if d))[:budget]
    with ThreadPoolExecutor(max_workers=MAX_WORKERS) as pool:
        results = dict(zip(selected, pool.map(lookup, selected)))
    statuses = [
        results.get(domain, "dns_budget_exhausted") if domain else "no_eligible_domain"
        for domain in domains
    ]
    return {
        "candidates": len(candidates),
        "unique_eligible_domains": len(set(d for d in domains if d)),
        "domains_checked": len(selected),
        "max_dns_requests": len(selected) * 4,
        "outcomes": dict(sorted(Counter(statuses).items())),
        "verified_no_website": 0,
        "verified_official_website": 0,
        "note": "DNS is a domain existence hint, not evidence of an active official website. Unresolved candidates stay unresolved.",
    }, statuses

def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--domain-budget", type=int, default=100)
    args = p.parse_args()
    if not 0 <= args.domain_budget <= MAX_DOMAINS:
        p.error("Domain budget must be 0-250")
    start = time.monotonic()
    candidates, discovery = discover(list(MARKETS), limit=250, target=100)
    evidence, _ = run_evidence(candidates, budget=args.domain_budget)
    print(json.dumps({"discovery": discovery, "domain_evidence": evidence,
                      "elapsed_seconds": round(time.monotonic()-start, 2),
                      "external_paid_api_calls": 0}, indent=2))

if __name__ == "__main__":
    main()
