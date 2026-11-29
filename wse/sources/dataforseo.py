"""Optional paid verification via DataForSEO (Google Maps business listings and
Google organic SERP). Disabled unless DATAFORSEO_LOGIN / DATAFORSEO_PASSWORD are
set. A hard USD cap (settings budgets.dataforseo_usd, default 5.00) is checked
*before* every request using the provider-reported cost of previous calls plus a
conservative per-call estimate; the run stops at the cap. Results become
challenger strategies (``dfs_listing_v1``, ``dfs_serp_v1``) whose proposed
domains go through the same live identity verifier and benchmark.
"""
from __future__ import annotations

import base64
import json
import os
import time
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen

from .. import config
from ..net import CircuitBreaker
from ..store import Store
from ..text import host_of, is_directory, registrable

API = "https://api.dataforseo.com/v3"
EST_COST = {"listings": 0.012, "serp": 0.0025}  # conservative per-request estimates (USD)


class BudgetExceeded(Exception):
    pass


class PaymentRequired(Exception):
    """Provider returned HTTP 402: the account has no available balance."""


class DataForSEO:
    def __init__(self, store: Store, cap_usd: float | None = None):
        login, password = os.environ.get("DATAFORSEO_LOGIN", ""), os.environ.get("DATAFORSEO_PASSWORD", "")
        if not login or not password:
            raise RuntimeError("DATAFORSEO_LOGIN/DATAFORSEO_PASSWORD not set; paid verification disabled")
        self.auth = "Basic " + base64.b64encode(f"{login}:{password}".encode()).decode()
        self.store = store
        self.cap = cap_usd if cap_usd is not None else float(config.settings()["budgets"]["dataforseo_usd"])
        self.breaker = CircuitBreaker(threshold=3, cooldown_s=900)

    def _post(self, path: str, payload: list[dict], kind: str) -> dict:
        spent = self.store.spend("dataforseo")
        if spent + EST_COST[kind] > self.cap:
            raise BudgetExceeded(f"spent {spent:.4f} + est {EST_COST[kind]} > cap {self.cap}")
        if not self.breaker.allow():
            raise RuntimeError("DataForSEO circuit open")
        req = Request(API + path, data=json.dumps(payload).encode(), method="POST",
                      headers={"Authorization": self.auth, "Content-Type": "application/json"})
        start = time.monotonic()
        try:
            with urlopen(req, timeout=60) as resp:
                data = json.loads(resp.read(5_000_000))
        except HTTPError as exc:
            self.breaker.failure()
            self.store.record_call("dataforseo", path, f"http_{exc.code}", latency_ms=int((time.monotonic() - start) * 1000))
            if exc.code == 402:
                raise PaymentRequired("DataForSEO account balance exhausted (HTTP 402)") from None
            raise RuntimeError(f"DataForSEO HTTP {exc.code}") from None
        except (URLError, TimeoutError) as exc:
            self.breaker.failure()
            self.store.record_call("dataforseo", path, "network_error", latency_ms=int((time.monotonic() - start) * 1000),
                                   error=type(exc).__name__)
            raise RuntimeError("DataForSEO unreachable") from None
        cost = float(data.get("cost") or EST_COST[kind])
        self.breaker.success()
        self.store.record_call("dataforseo", path, "ok" if data.get("status_code") == 20000 else str(data.get("status_code")),
                               latency_ms=int((time.monotonic() - start) * 1000), cost_usd=cost)
        return data

    def listing(self, business: dict) -> list[dict]:
        if business.get("lat") is None:
            return []
        payload = [{"title": business["name"][:200], "limit": 5, "is_claimed": False,
                    "location_coordinate": f"{business['lat']:.6f},{business['lon']:.6f},5"}]
        data = self._post("/business_data/business_listings/search/live", payload, "listings")
        items = []
        for task in data.get("tasks") or []:
            for result in task.get("result") or []:
                items += result.get("items") or []
        return items

    def serp(self, business: dict) -> list[dict]:
        keyword = f"{business['name']} {business.get('city') or ''} {business.get('region') or 'OH'}"[:200]
        data = self._post("/serp/google/organic/live/advanced",
                          [{"keyword": keyword, "language_code": "en", "location_name": "Ohio,United States", "depth": 10}], "serp")
        items = []
        for task in data.get("tasks") or []:
            for result in task.get("result") or []:
                items += result.get("items") or []
        return items


def listing_domains(items: list[dict], business: dict) -> list[str]:
    phone = business.get("phone_key") or ""
    out = []
    for item in items:
        digits = "".join(c for c in str(item.get("phone") or "") if c.isdigit())[-10:]
        if phone and digits and digits != phone:
            continue  # different business with a similar name
        host = host_of(str(item.get("url") or item.get("domain") or ""))
        if host and not is_directory(host):
            out.append(registrable(host))
    return list(dict.fromkeys(out))


def serp_domains(items: list[dict]) -> list[str]:
    out = []
    for item in items:
        host = host_of(str(item.get("url") or ""))
        if host and not is_directory(host):
            out.append(registrable(host))
    return list(dict.fromkeys(out))[:5]


def run(store: Store, businesses: list[dict], kinds=("listings",)) -> dict:
    """Propose domains from paid sources; verification happens in pipeline.verify_domains."""
    client = DataForSEO(store)
    counts = {"queried": 0, "with_domains": 0, "stopped": None}
    for b in businesses:
        try:
            domains: list[tuple[str, str]] = []
            if "listings" in kinds:
                domains += [(d, "dfs_listing_v1") for d in listing_domains(client.listing(b), b)]
            if "serp" in kinds:
                domains += [(d, "dfs_serp_v1") for d in serp_domains(client.serp(b))]
        except (BudgetExceeded, PaymentRequired) as exc:
            counts["stopped"] = str(exc)
            break
        counts["queried"] += 1
        counts["with_domains"] += bool(domains)
        for strategy in {s for _, s in domains} | {k for k in ("dfs_listing_v1",) if "listings" in kinds}:
            store.add_evidence(b["id"], "discovery_run", "dataforseo", strategy, strategy, "completed",
                               float(sum(1 for _, s in domains if s == strategy)))
        for rank, (domain, strategy) in enumerate(domains):
            store.add_evidence(b["id"], "domain_candidate", "dataforseo", strategy, domain, "candidate", float(rank))
    counts["spend_usd"] = round(store.spend("dataforseo"), 4)
    counts["cap_usd"] = client.cap
    return counts
