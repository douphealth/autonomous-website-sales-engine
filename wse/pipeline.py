"""Stage orchestration: every stage is idempotent and resumable (evidence rows
are keyed by business/kind/strategy/subject and have TTLs), so an interrupted
run continues where it stopped."""
from __future__ import annotations

import hashlib
import json
import time
from collections import Counter
from concurrent.futures import ThreadPoolExecutor, as_completed
from typing import Iterable

from . import config
from .discovery import domains as dd
from .net import Fetcher
from .store import Store, loads
from .text import host_of, is_directory, registrable
from .verify import identity as idv
from .verify import quality as qv

IDENTITY_TTL = 30 * 86400
UNREACHABLE_TTL = 3 * 86400
STRATEGIES = ("email_domain_v1", "cc_exact_v1", "cc_fuzzy_v1", "cc_exact_v2", "cc_builder_v1")


def bucket(business_id: str, salt: str = "split-v1") -> int:
    return int(hashlib.sha256((salt + business_id).encode()).hexdigest()[:8], 16) % 100


def split_of(business_id: str) -> str:
    """Deterministic 70/30 dev/holdout split; holdout decides promotions."""
    return "holdout" if bucket(business_id) < 30 else "dev"


def business_rows(store: Store, ids: Iterable[str]) -> list[dict]:
    ids = list(ids)
    out = []
    for start in range(0, len(ids), 900):
        chunk = ids[start:start + 900]
        out += [dict(r) for r in store.q(f"SELECT * FROM businesses WHERE id IN ({','.join('?' * len(chunk))})", chunk)]
    return out


def listed_domains(business: dict) -> list[str]:
    hosts = [host_of(u) for u in loads(business["listed_websites"], [])]
    return list(dict.fromkeys(registrable(h) for h in hosts if h and not is_directory(h)))


# ---------------------------------------------------------------- selection
def representatives(store: Store) -> list[dict]:
    """One listing per entity cluster: prefer open, highest confidence, most contact data."""
    rows = store.q("""SELECT b.*, (SELECT MAX(listed_websites!='[]') FROM businesses c WHERE c.cluster_id=b.cluster_id) AS cluster_has_site
                      FROM businesses b ORDER BY cluster_id, operating_status!='open', confidence DESC,
                      (phone_key IS NULL)+(email IS NULL), id""")
    seen, reps = set(), []
    for r in rows:
        if r["cluster_id"] in seen:
            continue
        seen.add(r["cluster_id"])
        reps.append(dict(r))
    return reps


def benchmark_sample(store: Store, per_trade: int = 60) -> list[dict]:
    """Stratified, deterministic sample of clusters whose listing has a first-party-looking site."""
    by_trade: dict[str, list[dict]] = {}
    for r in representatives(store):
        if r["brand"] or not listed_domains(r) or not r["phone_key"]:
            continue
        by_trade.setdefault(r["trade"], []).append(r)
    sample = []
    for trade, rows in sorted(by_trade.items()):
        rows.sort(key=lambda r: hashlib.sha256(("bench-v1" + r["id"]).encode()).hexdigest())
        sample += rows[:per_trade]
    return sample


# redirect_offsite is excluded: it may be a rebrand or franchise parent, not a dead site.
DEFUNCT_LISTED = {"dns_unresolved", "parked_or_placeholder", "http_error"}


def defunct_listed(store: Store) -> list[dict]:
    """Clusters whose every listed website failed in a 'dead site' way."""
    out = []
    for r in representatives(store):
        domains = listed_domains(r)[:2]
        if not domains:
            continue
        states = []
        for d in domains:
            ev = _identity_evidence(store, r["id"], d)
            states.append(ev["state"] if ev else None)
        if all(s in DEFUNCT_LISTED for s in states):
            out.append(r)
    return out


def candidate_pool(store: Store) -> list[dict]:
    """Clusters with no listed website on any listing (the website-absence hypothesis pool)."""
    return [r for r in representatives(store) if not r["cluster_has_site"]]


# -------------------------------------------------------------- discovery
def run_discovery(store: Store, index: dd.DomainIndex, businesses: list[dict], strategy: str) -> Counter:
    counts: Counter = Counter()
    start = time.monotonic()
    if strategy == "email_domain_v1":
        found = {b["id"]: ([dd.DomainCandidate(b["email_domain"], b["email_domain"].split(".")[0], "email", 0, strategy)]
                           if b.get("email_domain") and not is_directory(b["email_domain"]) else [])
                 for b in businesses}
    elif strategy == "cc_builder_v1":
        found = dd.discover_builder(dd.BuilderIndex(), businesses)
    else:
        found = dd.discover(index, businesses, strategy)
    with store.tx() as db:
        for b in businesses:
            cands = found.get(b["id"], [])
            counts["with_candidates" if cands else "no_candidates"] += 1
            counts["candidate_domains"] += len(cands)
            db.execute("DELETE FROM evidence WHERE business_id=? AND kind IN ('domain_candidate','discovery_run') AND strategy=?",
                       (b["id"], strategy))
            db.execute("""INSERT INTO evidence(business_id,kind,source,strategy,subject,state,score,detail,observed_at,run_id)
                          VALUES(?,'discovery_run','local',?,?,'completed',?,'{}',strftime('%Y-%m-%dT%H:%M:%SZ','now'),?)""",
                       (b["id"], strategy, strategy, float(len(cands)), store.run_id))
            for rank, c in enumerate(cands):
                db.execute("""INSERT INTO evidence(business_id,kind,source,strategy,subject,state,score,detail,observed_at,run_id)
                              VALUES(?,?,?,?,?,?,?,?,strftime('%Y-%m-%dT%H:%M:%SZ','now'),?)""",
                           (b["id"], "domain_candidate", "overture_email" if strategy == "email_domain_v1" else "commoncrawl_graph",
                            strategy, c.domain, "candidate", float(rank),
                            json.dumps({"variant": c.variant, "hosts": c.hosts, "rank": rank}), store.run_id))
    store.record_call("local_index", strategy, "ok", latency_ms=int((time.monotonic() - start) * 1000))
    store.log("discovery", "domain_candidates", strategy, dict(counts))
    return counts


# ------------------------------------------------------------ verification
def _identity_evidence(store: Store, business_id: str, domain: str):
    rows = store.q("""SELECT * FROM evidence WHERE business_id=? AND kind='site_identity' AND subject=?
                      AND (expires_at IS NULL OR expires_at > strftime('%Y-%m-%dT%H:%M:%SZ','now'))""",
                   (business_id, domain))
    return rows[0] if rows else None


def _store_identity(store: Store, business: dict, result: idv.IdentityResult, strategy: str,
                    fetcher: Fetcher, audit: bool) -> dict:
    detail = {"signals": result.signals, "https": result.https, "final_url": result.final_url,
              "content_hash": result.content_hash}
    if audit and result.is_first_party and result.page is not None:
        report = qv.audit_site(fetcher, result)
        detail["quality"] = report.as_dict()
        store.add_evidence(business["id"], "site_quality", "live_fetch", "quality_v1", result.domain,
                           "poor" if report.poor else "acceptable", report.score, report.as_dict(), ttl_s=IDENTITY_TTL)
    ttl = UNREACHABLE_TTL if result.state in ("unreachable", "robots_disallowed", "http_error") else IDENTITY_TTL
    store.add_evidence(business["id"], "site_identity", "live_fetch", strategy, result.domain, result.state,
                       1.0 if result.state == "verified_first_party" else 0.7 if result.state == "probable_first_party" else 0.0,
                       detail, ttl_s=ttl)
    return detail


def verify_domains(store: Store, fetcher: Fetcher, jobs: list[tuple[dict, str, str]], *, workers: int = 16,
                   audit: bool = True, stop_on_first_party: bool = True) -> Counter:
    """jobs: (business, domain, strategy). Domains for one business run sequentially
    (stopping at the first verified site); businesses run in parallel."""
    per_business: dict[str, list[tuple[dict, str, str]]] = {}
    for b, d, s in jobs:
        per_business.setdefault(b["id"], []).append((b, d, s))
    counts: Counter = Counter()

    def work(items):
        local = Counter()
        for b, domain, strategy in items:
            cached = _identity_evidence(store, b["id"], domain)
            if cached is not None:
                local["reused_" + cached["state"]] += 1
                if cached["strategy"] != strategy:
                    store.add_evidence(b["id"], "site_identity", "live_fetch", strategy, domain, cached["state"],
                                       cached["score"], loads(cached["detail"], {}), ttl_s=IDENTITY_TTL)
                if stop_on_first_party and cached["state"] in ("verified_first_party", "probable_first_party"):
                    break
                continue
            result = idv.verify(fetcher, b, domain)
            _store_identity(store, b, result, strategy, fetcher, audit)
            local[result.state] += 1
            if stop_on_first_party and result.is_first_party:
                break
        return local

    with ThreadPoolExecutor(max_workers=workers) as pool:
        futures = [pool.submit(work, items) for items in per_business.values()]
        for done, future in enumerate(as_completed(futures), 1):
            try:
                counts.update(future.result())
            except Exception as exc:  # one bad site must not stop the run
                counts["worker_error"] += 1
                store.log("verify", "worker_error", None, {"error": type(exc).__name__, "msg": str(exc)[:200]})
    store.flush_calls()
    store.log("verify", "domains_verified", None, dict(counts))
    return counts


def reclassify_cached(store: Store, fetcher: Fetcher, states=("unrelated_page", "ambiguous_name_match")) -> Counter:
    """Apply a changed identity classifier to stored evidence using cached home pages
    (no network). Only states that a classifier change can move are revisited."""
    from .verify.page import parse
    counts: Counter = Counter()
    marks = ",".join("?" * len(states))
    rows = store.q(f"SELECT * FROM evidence WHERE kind='site_identity' AND state IN ({marks})", states)
    cache: dict[str, dict] = {}
    for r in rows:
        detail = loads(r["detail"], {})
        final = detail.get("final_url")
        cached = (fetcher._cache_get(final) if final else None) or fetcher._cache_get(f"https://{r['subject']}/")
        if not cached or not cached.body:
            counts["no_cached_page"] += 1
            continue
        if r["business_id"] not in cache:
            cache[r["business_id"]] = dict(store.one("SELECT * FROM businesses WHERE id=?", (r["business_id"],)))
        state, signals = idv.classify(cache[r["business_id"]], parse(cached.text()), r["subject"])
        if detail.get("signals", {}).get("redirected_to") and state not in ("verified_first_party", "probable_first_party",
                                                                             "parked_or_placeholder", "franchise_or_brand"):
            state = "redirect_offsite"
            signals["redirected_to"] = detail["signals"]["redirected_to"]
        # Upgrade only: the original decision may have used contact pages that are not
        # re-read here, so a weaker verdict from the home page alone must not replace it.
        strength = {"unrelated_page": 0, "redirect_offsite": 0, "ambiguous_name_match": 1, "probable_first_party": 2,
                    "verified_first_party": 3}
        if state != r["state"] and strength.get(state, -1) > strength.get(r["state"], -1):
            counts[f"{r['state']}->{state}"] += 1
            detail["signals"] = signals
            detail["reclassified"] = True
            store.add_evidence(r["business_id"], "site_identity", r["source"], r["strategy"], r["subject"], state,
                               1.0 if state == "verified_first_party" else 0.7 if state == "probable_first_party" else 0.0,
                               detail, ttl_s=IDENTITY_TTL)
        else:
            counts["unchanged"] += 1
    return counts


def reaudit_cached(store: Store, fetcher: Fetcher) -> Counter:
    """Recompute quality from cached pages (no network). HTTPS findings are carried
    over from the original live audit; speed is left unmeasured until the next fetch."""
    from .verify.page import parse
    counts: Counter = Counter()
    for q in store.q("SELECT * FROM evidence WHERE kind='site_quality'"):
        old = loads(q["detail"], {})
        ident = store.one("""SELECT detail FROM evidence WHERE business_id=? AND kind='site_identity' AND subject=?
                             AND state IN ('verified_first_party','probable_first_party') ORDER BY id DESC""",
                          (q["business_id"], q["subject"]))
        final = loads(ident["detail"], {}).get("final_url") if ident else None
        cached = (fetcher._cache_get(final) if final else None) or fetcher._cache_get(f"https://{q['subject']}/")
        if not cached or not cached.body:
            counts["no_cached_page"] += 1
            continue
        codes = {i["code"] for i in old.get("issues", [])}
        https_ok = bool(old.get("https"))
        https_error = ("tls_invalid_certificate" if "invalid_certificate" in codes
                       else "not served" if "unreachable_https" in codes else "")
        redirect = False if "no_https_redirect" in codes else (True if https_ok else None)
        report = qv.audit(parse(cached.text()), cached, https_ok=https_ok, https_error=https_error,
                          http_redirects_to_https=redirect)
        detail = {**report.as_dict(), "speed_measured": False}
        store.add_evidence(q["business_id"], "site_quality", "live_fetch+cache", "quality_v1", q["subject"],
                           "poor" if report.poor else "acceptable", report.score, detail, ttl_s=IDENTITY_TTL)
        counts["poor" if report.poor else "acceptable"] += 1
    return counts


def candidate_jobs(store: Store, businesses: list[dict], strategy: str) -> list[tuple[dict, str, str]]:
    jobs = []
    for b in businesses:
        for row in store.q("""SELECT subject FROM evidence WHERE business_id=? AND kind='domain_candidate'
                              AND strategy=? ORDER BY score""", (b["id"], strategy)):
            jobs.append((b, row["subject"], strategy))
    return jobs


def verify_listed(store: Store, fetcher: Fetcher, businesses: list[dict], workers: int = 16) -> Counter:
    """Verify listed websites; verified ones become independent ground-truth labels."""
    jobs = [(b, d, "listed_website") for b in businesses for d in listed_domains(b)[:2]]
    counts = verify_domains(store, fetcher, jobs, workers=workers)
    for b in businesses:
        for d in listed_domains(b)[:2]:
            ev = _identity_evidence(store, b["id"], d)
            if ev and ev["state"] in ("verified_first_party", "probable_first_party"):
                detail = loads(ev["detail"], {})
                truth = {d}
                if detail.get("signals", {}).get("redirected_to"):
                    truth.add(detail["signals"]["redirected_to"])
                store.add_label(b["id"], "has_website", json.dumps(sorted(truth)),
                                "overture_listed+live_identity", independent=True, evidence_ref=f"evidence:{ev['id']}")
                break
    return counts
