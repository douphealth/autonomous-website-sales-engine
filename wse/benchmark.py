"""Independent benchmarks for website discovery and verification.

Ground truth: clusters whose *listed* website was live-verified as first-party
(label ``has_website``, source ``overture_listed+live_identity``). Discovery
strategies never see listed websites, so their output on these businesses is a
masked rediscovery test.

Metrics per strategy and split (dev / holdout / all):
  verified_recall   P(strategy verifies the true site | business has a site)
  screening_recall  P(strategy produces *any* blocking evidence | has a site);
                    this is what protects against false "no website" claims
  domain_precision  first-party claims that equal the true domain (or its
                    redirect target) / all first-party claims
Negative control: verified pages are re-classified against a *different*
business of the same trade (shuffled pairs); any first-party verdict is a
verifier false positive. Results feed the absence model used by resolution.
"""
from __future__ import annotations

import hashlib
import json
from collections import Counter

from .net import Fetcher
from .pipeline import split_of, STRATEGIES
from .stats import wilson
from .store import Store, loads, now_iso
from .verify.identity import classify as classify_identity
from .verify.page import parse

FIRST_PARTY = {"verified_first_party", "probable_first_party"}
BLOCKING = FIRST_PARTY | {"ambiguous_name_match", "access_denied", "robots_disallowed", "http_error",
                          "tls_error", "non_html", "franchise_or_brand", "unreachable"}
BLOCKING_RULES_VERSION = "blocking_v2"


def blocks(state: str, detail: dict | None) -> bool:
    """Evidence that forbids an absence claim.

    blocking_v2 (from lead audit v3): a name-derived domain that redirects to a page
    still naming this business indicates an acquisition, rebrand, franchise page or
    the owner's real site under another domain, never a missing website."""
    if state in BLOCKING:
        return True
    if state == "redirect_offsite":
        signals = (detail or {}).get("signals", {})
        return bool(signals.get("name_on_page") or signals.get("name_in_head"))
    return False


LABEL_SOURCES = {"overture_listed+live_identity", "operator_confirmed", "customer_confirmed", "dataforseo_listing+live_identity"}
POLICIES = {
    "champion_candidate": ("email_domain_v1", "cc_exact_v1"),
    "challenger_candidate": ("email_domain_v1", "cc_exact_v1", "cc_fuzzy_v1"),
    "challenger_v2": ("email_domain_v1", "cc_exact_v2", "cc_builder_v1"),
}
MIN_AUDIT = 20


def policy_signature(strategies) -> str:
    return "+".join(sorted(strategies))


def current_audit(store: Store, strategies) -> dict | None:
    """Latest independent absence audit for exactly this discovery policy."""
    row = store.one("SELECT value FROM meta WHERE key=?", ("absence_audit:" + policy_signature(strategies),))
    return json.loads(row[0]) if row else None


def truth(store: Store) -> dict[str, set[str]]:
    rows = store.q("SELECT business_id, value, source FROM labels WHERE label='has_website' AND independent=1")
    return {r["business_id"]: set(json.loads(r["value"])) for r in rows if r["source"] in LABEL_SOURCES}


def business_outcome(store: Store, business_id: str, strategies: tuple[str, ...], true_domains: set[str]) -> dict:
    marks = ",".join("?" * len(strategies))
    rows = store.q(f"""SELECT subject, state, detail FROM evidence WHERE business_id=? AND kind='site_identity'
                       AND strategy IN ({marks})""", (business_id, *strategies))
    out = {"verified_truth": False, "blocks_absence": False, "first_party_claims": 0, "correct_claims": 0,
           "proposed_truth": False}
    proposed = {r["subject"] for r in store.q(f"""SELECT subject FROM evidence WHERE business_id=? AND kind='domain_candidate'
                                                 AND strategy IN ({marks})""", (business_id, *strategies))}
    out["proposed_truth"] = bool(proposed & true_domains)
    out["chance_block"] = False
    for r in rows:
        detail = loads(r["detail"], {})
        redirect = detail.get("signals", {}).get("redirected_to")
        matches_truth = r["subject"] in true_domains or (redirect in true_domains if redirect else False)
        if blocks(r["state"], detail):
            out["blocks_absence"] = True
            if not matches_truth:
                out["chance_block"] = True
        if r["state"] in FIRST_PARTY:
            out["first_party_claims"] += 1
            if matches_truth:
                out["correct_claims"] += 1
                out["verified_truth"] = True
    return out


def screened(store: Store, ids: list[str], strategies: tuple[str, ...]) -> list[str]:
    """Only labeled businesses that every evaluated strategy has screened (masked run
    recorded) belong to the benchmark; unscreened labels are not misses."""
    marks = ",".join("?" * len(strategies))
    out = []
    for bid in ids:
        n = store.one(f"""SELECT COUNT(DISTINCT strategy) FROM evidence WHERE business_id=? AND kind='discovery_run'
                          AND strategy IN ({marks})""", (bid, *strategies))[0]
        if n != len(strategies):
            continue
        pending = store.one(f"""SELECT COUNT(*) FROM evidence c WHERE c.business_id=? AND c.kind='domain_candidate'
                                AND c.strategy IN ({marks}) AND NOT EXISTS (SELECT 1 FROM evidence v
                                WHERE v.business_id=c.business_id AND v.kind='site_identity' AND v.subject=c.subject)""",
                            (bid, *strategies))[0]
        if not pending:  # every proposed domain has a verification result
            out.append(bid)
    return out


def evaluate(store: Store, strategies: tuple[str, ...], ids: list[str], labels: dict[str, set[str]]) -> dict:
    ids = screened(store, ids, strategies)
    outcomes = [business_outcome(store, bid, strategies, labels[bid]) for bid in ids]
    n = len(outcomes)
    vr = sum(o["verified_truth"] for o in outcomes)
    sr = sum(o["blocks_absence"] for o in outcomes)
    pr = sum(o["proposed_truth"] for o in outcomes)
    cb = sum(o["chance_block"] for o in outcomes)
    claims = sum(o["first_party_claims"] for o in outcomes)
    correct = sum(o["correct_claims"] for o in outcomes)
    lo, hi = wilson(vr, n)
    slo, shi = wilson(sr, n)
    plo, _ = wilson(correct, claims)
    return {"n": n, "verified_recall": round(vr / n, 4) if n else None, "verified_recall_ci": [round(lo, 4), round(hi, 4)],
            "screening_recall": round(sr / n, 4) if n else None, "screening_recall_ci": [round(slo, 4), round(shi, 4)],
            "truth_proposed_rate": round(pr / n, 4) if n else None,
            "chance_block_rate": round(cb / n, 4) if n else None,
            "first_party_claims": claims, "domain_precision": round(correct / claims, 4) if claims else None,
            "domain_precision_lo": round(plo, 4), "_per_business": outcomes}


def negative_control(store: Store, labels: dict[str, set[str]], limit: int = 400) -> dict:
    """Shuffled-pair test of the identity verifier using cached home pages only."""
    fetcher = Fetcher(store)
    rows = store.q("""SELECT e.business_id, e.subject, e.detail, b.trade, b.city FROM evidence e JOIN businesses b ON b.id=e.business_id
                      WHERE e.kind='site_identity' AND e.strategy='listed_website' AND e.state='verified_first_party'""")
    rows = [r for r in rows if r["business_id"] in labels][:limit]
    by_trade: dict[str, list] = {}
    for r in rows:
        by_trade.setdefault(r["trade"], []).append(r)
    tested = fp = 0
    states: Counter = Counter()
    for trade, group in by_trade.items():
        if len(group) < 2:
            continue
        group.sort(key=lambda r: hashlib.sha256(r["business_id"].encode()).hexdigest())
        for i, row in enumerate(group):
            other = group[(i + 1) % len(group)]
            url = loads(row["detail"], {}).get("final_url") or f"https://{row['subject']}/"
            cached = fetcher._cache_get(url) or fetcher._cache_get(f"https://{row['subject']}/")
            if not cached or not cached.body:
                continue
            biz = dict(store.one("SELECT * FROM businesses WHERE id=?", (other["business_id"],)))
            state, _ = classify_identity(biz, parse(cached.text()), row["subject"])
            tested += 1
            states[state] += 1
            fp += state in FIRST_PARTY
    lo, hi = wilson(fp, tested)
    return {"pairs_tested": tested, "false_first_party": fp, "fp_rate": round(fp / tested, 4) if tested else None,
            "fp_rate_ci": [round(lo, 4), round(hi, 4)], "states": dict(states)}


STRESS_RECALL_FACTOR = 0.75   # unlisted businesses' sites may be harder to find than listed ones
MAX_PENDING_SHARE = 0.05


def _posterior(prior: float, screen: float, chance: float) -> float:
    """P(site | screened clear) = p(1-sr) / (p(1-sr) + (1-p)(1-cb))."""
    num = prior * (1 - screen)
    den = num + (1 - prior) * (1 - chance)
    return num / den if den > 0 else 1.0


def _prior(first_party_share: float, verified_recall: float) -> float:
    """Pool prior from phone-verified matches only (verifier FP ~0 by negative control)."""
    return min(0.97, max(0.0, first_party_share / max(verified_recall, 1e-6)))


def _pool_chance(blocked_share: float, prior: float, screen: float) -> float:
    """Chance-block rate among no-site pool businesses implied by the observed blocked
    share: b = p*sr + (1-p)*cb  =>  cb = (b - p*sr) / (1 - p)."""
    if prior >= 1:
        return 0.0
    return min(0.99, max(0.0, (blocked_share - prior * screen) / (1 - prior)))


def absence_model(store: Store, metrics: dict, policy_name: str | None = None) -> dict:
    """Calibrate P(has website | screened clear) for the never-listed pool.

    Uses the champion policy's benchmark lower-bound screening and verified
    recall. The pool prior comes from phone-verified matches only (pool verified
    share / verified recall). The pool's chance-block rate (look-alike domains
    blocking a claim for a business with no site) is derived from the observed
    blocked share, because on the benchmark the name-derived domain is often the
    business's own, which understates chance blocks. A stressed variant assumes recall on
    unlisted businesses is 25 % lower; decisions use the stressed value.
    Refuses to calibrate until >= 95 % of the pool is fully verified.
    """
    from .learning import current_champion, policy_strategies
    from .pipeline import candidate_pool
    policy_name = policy_name or current_champion(store)
    policy = metrics.get(policy_name, {}).get("all", {})
    n = policy.get("n") or 0
    if n < 50:
        return {"status": "insufficient_benchmark", "n": n}
    screen_lo = policy["screening_recall_ci"][0]
    verified_lo = policy["verified_recall_ci"][0]
    chance = policy.get("chance_block_rate") or 0.0
    pool = candidate_pool(store)
    strategies = policy_strategies(store, policy_name)
    marks = ",".join("?" * len(strategies))
    screened = blocked = first_party = pending = 0
    for b in pool:
        runs = store.one(f"""SELECT COUNT(DISTINCT strategy) FROM evidence WHERE business_id=? AND kind='discovery_run'
                             AND strategy IN ({marks})""", (b["id"], *strategies))[0]
        rows = store.q(f"""SELECT subject, state, detail FROM evidence WHERE business_id=? AND kind='site_identity'
                           AND strategy IN ({marks})""", (b["id"], *strategies))
        cands = {r[0] for r in store.q(f"""SELECT subject FROM evidence WHERE business_id=? AND kind='domain_candidate'
                                           AND strategy IN ({marks})""", (b["id"], *strategies))}
        states = {r["state"] for r in rows}
        if runs < len(strategies) or (cands - {r["subject"] for r in rows} and not (states & FIRST_PARTY)):
            pending += 1
            continue
        screened += 1
        blocked += any(blocks(r["state"], loads(r["detail"], {})) for r in rows)
        first_party += bool(states & FIRST_PARTY)
    total = screened + pending
    if not total or pending / total > MAX_PENDING_SHARE:
        return {"status": "pool_verification_incomplete", "pool": total, "pending": pending}
    f, b = first_party / screened, blocked / screened
    prior = _prior(f, verified_lo)
    cb = _pool_chance(b, prior, screen_lo)
    s_screen, s_verified = screen_lo * STRESS_RECALL_FACTOR, verified_lo * STRESS_RECALL_FACTOR
    prior_s = _prior(f, s_verified)
    cb_s = _pool_chance(b, prior_s, s_screen)
    model_p = _posterior(prior_s, s_screen, cb_s)
    audit = current_audit(store, strategies)
    audit_ok = bool(audit and audit.get("has_website", 0) + audit.get("no_website", 0) >= MIN_AUDIT)
    decision = max(model_p, audit["p_has"]) if audit_ok else None
    return {"status": "ok" if audit_ok else "awaiting_audit", "policy": policy_name,
            "policy_signature": policy_signature(strategies), "benchmark_n": n, "pool_screened": screened,
            "audit": audit, "p_has_website_model_stressed": round(model_p, 4),
            "pool_pending": pending, "pool_blocked_share": round(b, 4), "pool_first_party_share": round(f, 4),
            "screening_recall_lo": screen_lo, "verified_recall_lo": verified_lo,
            "benchmark_chance_block_rate": chance, "pool_chance_block_rate": round(cb, 4),
            "prior_has_website": round(prior, 4), "p_has_website_if_clear_point": round(_posterior(prior, screen_lo, cb), 4),
            "prior_has_website_stressed": round(prior_s, 4),
            "p_has_website_if_clear": round(decision, 4) if decision is not None else None,
            "decision_value": "max(model_stressed, audit)", "computed_at": now_iso()}


def run(store: Store) -> dict:
    labels = truth(store)
    every = tuple(sorted({s for group in POLICIES.values() for s in group}))
    ids = screened(store, sorted(labels), every)
    splits = {"dev": [i for i in ids if split_of(i) == "dev"], "holdout": [i for i in ids if split_of(i) == "holdout"], "all": ids}
    metrics: dict = {}
    singles = {s: (s,) for s in STRATEGIES}
    for name, strategies in {**singles, **POLICIES}.items():
        metrics[name] = {}
        for split, members in splits.items():
            m = evaluate(store, strategies, members, labels)
            m.pop("_per_business")
            metrics[name][split] = m
            with store.tx() as db:
                db.execute("""INSERT INTO strategy_metrics(ts,run_id,strategy,benchmark,n,tp,fp,fn,precision,recall,precision_lo,recall_lo,recall_hi,detail)
                              VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                           (now_iso(), store.run_id, name, f"rediscovery:{split}", m["n"],
                            round((m["verified_recall"] or 0) * m["n"]), m["first_party_claims"] - round((m["domain_precision"] or 0) * m["first_party_claims"]),
                            m["n"] - round((m["verified_recall"] or 0) * m["n"]), m["domain_precision"], m["verified_recall"],
                            m["domain_precision_lo"], m["verified_recall_ci"][0], m["verified_recall_ci"][1],
                            json.dumps({k: v for k, v in m.items()}, default=str)))
    control = negative_control(store, labels)
    model = absence_model(store, metrics)
    with store.tx() as db:
        db.execute("INSERT OR REPLACE INTO meta VALUES('absence_model', ?)", (json.dumps(model),))
        db.execute("INSERT OR REPLACE INTO meta VALUES('verifier_control', ?)", (json.dumps(control),))
    store.log("benchmark", "benchmark_completed", None, {"labels": len(ids), "absence_model": model, "control": control})
    return {"ground_truth_labels": len(labels), "benchmark_population": len(ids), "split_sizes": {k: len(v) for k, v in splits.items()},
            "metrics": metrics, "verifier_negative_control": control, "absence_model": model}
