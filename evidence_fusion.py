"""Bounded independent archive evidence; no raw lead data in CI."""
from __future__ import annotations
import json
import re
import time
from collections import Counter
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode, urlsplit
from urllib.request import Request, urlopen

from autonomous_pipeline import eligible_domain, run_evidence
from market_pipeline import MARKETS, discover

ROOT = "https://index.commoncrawl.org"
MAX_BYTES = 262144
BUDGET = 12

def read(url):
    req = Request(url, headers={"User-Agent":"AutonomousWebsiteSalesEngine/0.5 (bounded pilot)",
                                "Accept":"application/json"})
    with urlopen(req, timeout=8) as response:
        data = response.read(MAX_BYTES + 1)
    if len(data) > MAX_BYTES:
        raise ValueError("oversized response")
    return data

def index_id(reader=read):
    rows = json.loads(reader(ROOT+"/collinfo.json"))
    if not isinstance(rows, list):
        raise ValueError("invalid catalog")
    ids = [x["id"] for x in rows if isinstance(x,dict) and
           re.fullmatch(r"CC-MAIN-\d{4}-\d{2}",str(x.get("id","")))]
    if not ids:
        raise ValueError("no valid index")
    return max(ids)

def lookup(domain, index, reader=read):
    if eligible_domain("x@"+domain) != domain or not re.fullmatch(r"CC-MAIN-\d{4}-\d{2}",index):
        raise ValueError("invalid domain or index")
    url = ROOT+"/"+index+"-index?"+urlencode(
        {"url":domain,"matchType":"exact","output":"json","limit":1})
    try:
        raw = reader(url)
    except HTTPError as exc:
        if exc.code == 404:
            msg = json.loads(exc.read(4096))
            if isinstance(msg,dict) and "no captures found" in str(msg.get("message","")).lower():
                return "no_capture"
        raise
    for line in raw.splitlines():
        if not line.strip():
            continue
        rec = json.loads(line)
        u = urlsplit(rec.get("url",""))
        host = (u.hostname or "").lower().rstrip(".")
        if (u.scheme in {"http","https"} and host in {domain,"www."+domain}
            and re.fullmatch(r"\d{14}",str(rec.get("timestamp","")))):
            return "historical_capture" if str(rec.get("status"))=="200" else "historical_non200"
    raise ValueError("unexpected archive response")

def batch(domains, *, budget=BUDGET, catalog=index_id, probe=lookup, sleep=time.sleep):
    if not 0 <= budget <= BUDGET:
        raise ValueError("invalid budget")
    unique = list(dict.fromkeys(d for d in domains if d))
    results = {}
    error = None
    index = None
    attempts = 0
    if unique[:budget]:
        try:
            index = catalog()
        except (URLError, OSError, ValueError, TypeError, AttributeError):
            error = "catalog_unavailable"
    if index:
        for domain in unique[:budget]:
            sleep(5)
            attempts += 1
            try:
                results[domain] = probe(domain,index)
            except (URLError, OSError, ValueError, TypeError, AttributeError) as exc:
                error = "http_"+str(exc.code) if isinstance(exc,HTTPError) else type(exc).__name__
                results[domain] = "unavailable"
                break
    for d in unique[:budget]:
        results.setdefault(d,"deferred_provider")
    for d in unique[budget:]:
        results[d] = "deferred_budget"
    return results, {"index":index,"attempts":attempts,"provider_error":error,
                     "domain_outcomes":dict(Counter(results.values()))}

def tier(dns, archive):
    if archive=="historical_capture":
        return "corroborated_domain_hint" if dns=="public_dns_address_hint" else "historical_domain_hint"
    return "dns_only_hint" if dns=="public_dns_address_hint" else "unresolved"

def main():
    start = time.monotonic()
    candidates, discovery = discover(list(MARKETS),limit=250,target=100)
    dns, statuses = run_evidence(candidates,budget=100)
    domains = [eligible_domain(c.email) for c in candidates]
    archive, health = batch(domains)
    tiers = Counter(tier(d,a) for d,a in zip(statuses,[archive.get(x,"no_domain") for x in domains]))
    observed = sum(archive.get(d) in {"historical_capture","historical_non200","no_capture"} for d in domains)
    print(json.dumps({"discovery":discovery,"dns":dns,"archive_health":health,
                      "archive_observed_candidates":observed,"evidence_tiers":dict(tiers),
                      "verified_no_website":0,"eligible_for_automated_outreach":0,
                      "elapsed_seconds":round(time.monotonic()-start,2),"paid_api_calls":0},indent=2))

if __name__=="__main__":
    main()
