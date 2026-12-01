"""Self-improvement with guardrails.

Discovery policy (champion / challenger)
  * Policies are parameter sets over registered strategies; no code is generated
    or modified at runtime.
  * Promotion is decided on the **holdout** split only, paired per business:
    exact McNemar test on screening recall (p < 0.05), challenger verified recall
    not lower, domain precision lower bound not below champion's minus 2 pts,
    verifier negative-control FP rate <= 2 %, and n >= 100.
  * Rollback: if the current champion's latest holdout screening recall falls
    below the lower Wilson bound recorded at promotion, the previous champion
    is restored.
  * Only independent labels (whitelisted sources) are used; resolution output is
    never written back as a label, preventing self-confirming feedback loops.

Commercial learning
  * Beta-Binomial posteriors per segment for reply / positive / purchase rates
    from recorded outcomes; offer arms allocated with Thompson sampling once an
    arm has >= 1 outcome, uniformly before that (no premature exploitation).
"""
from __future__ import annotations

import hashlib
import json
import random

from . import benchmark
from .pipeline import split_of
from .stats import beta_mean_interval, mcnemar_p, wilson
from .store import Store, now_iso

MIN_N = 100
ALPHA = 0.05
MAX_VERIFIER_FP = 0.02


def ensure_registry(store: Store) -> None:
    with store.tx() as db:
        for name, strategies in benchmark.POLICIES.items():
            status = "champion" if name == "champion_candidate" else "challenger"
            db.execute("""INSERT OR IGNORE INTO strategies(name,kind,status,params,created_at)
                          VALUES(?,?,?,?,?)""", (name, "discovery_policy", status,
                                                json.dumps({"strategies": list(strategies)}), now_iso()))


def current_champion(store: Store) -> str:
    ensure_registry(store)
    row = store.one("SELECT name FROM strategies WHERE kind='discovery_policy' AND status='champion' ORDER BY promoted_at DESC")
    return row["name"] if row else "champion_candidate"


def policy_strategies(store: Store, name: str) -> tuple[str, ...]:
    row = store.one("SELECT params FROM strategies WHERE name=?", (name,))
    return tuple(json.loads(row["params"])["strategies"]) if row else benchmark.POLICIES[name]


def compare(store: Store, champion: str, challenger: str) -> dict:
    labels = benchmark.truth(store)
    a_strats, b_strats = policy_strategies(store, champion), policy_strategies(store, challenger)
    holdout = benchmark.screened(store, sorted(i for i in labels if split_of(i) == "holdout"),
                                 tuple(sorted(set(a_strats) | set(b_strats))))
    b_only = a_only = 0
    a_s = b_s = a_v = b_v = 0
    for bid in holdout:
        oa = benchmark.business_outcome(store, bid, a_strats, labels[bid])
        ob = benchmark.business_outcome(store, bid, b_strats, labels[bid])
        a_s += oa["blocks_absence"]; b_s += ob["blocks_absence"]
        a_v += oa["verified_truth"]; b_v += ob["verified_truth"]
        if oa["blocks_absence"] and not ob["blocks_absence"]:
            a_only += 1
        elif ob["blocks_absence"] and not oa["blocks_absence"]:
            b_only += 1
    n = len(holdout)
    ma = benchmark.evaluate(store, a_strats, holdout, labels)
    mb = benchmark.evaluate(store, b_strats, holdout, labels)
    return {"n": n, "champion": champion, "challenger": challenger,
            "screening": {"champion": a_s, "challenger": b_s, "discordant_champion_only": a_only,
                          "discordant_challenger_only": b_only, "mcnemar_p": round(mcnemar_p(a_only, b_only), 5)},
            "verified": {"champion": a_v, "challenger": b_v},
            "domain_precision_lo": {"champion": ma["domain_precision_lo"], "challenger": mb["domain_precision_lo"]},
            "screening_ci": {"champion": ma["screening_recall_ci"], "challenger": mb["screening_recall_ci"]}}


def decide(comparison: dict, verifier_fp: float | None) -> tuple[str, list[str]]:
    reasons = []
    c = comparison
    if c["n"] < MIN_N:
        return "hold", [f"holdout n={c['n']} < {MIN_N}"]
    if verifier_fp is None or verifier_fp > MAX_VERIFIER_FP:
        return "hold", [f"verifier negative-control FP rate {verifier_fp} exceeds {MAX_VERIFIER_FP}"]
    s = c["screening"]
    better = s["challenger"] > s["champion"] and s["mcnemar_p"] < ALPHA
    if not better:
        reasons.append(f"screening gain not significant (p={s['mcnemar_p']})")
    if c["verified"]["challenger"] < c["verified"]["champion"]:
        reasons.append("challenger verifies fewer true sites")
    if c["domain_precision_lo"]["challenger"] < c["domain_precision_lo"]["champion"] - 0.02:
        reasons.append("challenger domain precision lower bound regressed")
    return ("promote" if better and len(reasons) == 0 else "hold"), reasons or ["all promotion criteria met"]


def review(store: Store, apply: bool = True) -> dict:
    ensure_registry(store)
    control = store.one("SELECT value FROM meta WHERE key='verifier_control'")
    fp = json.loads(control[0]).get("fp_rate") if control else None
    champion = current_champion(store)
    out = {"champion": champion, "verifier_fp_rate": fp, "decisions": []}
    for row in store.q("SELECT name FROM strategies WHERE kind='discovery_policy' AND status='challenger'"):
        comparison = compare(store, champion, row["name"])
        decision, reasons = decide(comparison, fp)
        out["decisions"].append({"challenger": row["name"], "decision": decision, "reasons": reasons,
                                 "comparison": comparison})
        store.log("learning", "policy_review", row["name"], {"decision": decision, "reasons": reasons, **comparison})
        if decision == "promote" and apply:
            promote(store, row["name"], champion, comparison)
            champion = row["name"]
    out["rollback"] = check_regression(store, apply=apply)
    out["champion_after"] = current_champion(store)
    return out


def promote(store: Store, new: str, old: str, comparison: dict) -> None:
    lo = comparison["screening_ci"]["challenger"][0]
    with store.tx() as db:
        db.execute("UPDATE strategies SET status='retired', retired_at=?, note=? WHERE name=?",
                   (now_iso(), f"superseded by {new}", old))
        db.execute("UPDATE strategies SET status='champion', promoted_at=?, note=? WHERE name=?",
                   (now_iso(), json.dumps({"promoted_from": old, "screening_lo_at_promotion": lo}), new))
    store.log("learning", "policy_promoted", new, {"previous": old, "screening_lo_at_promotion": lo})


def check_regression(store: Store, apply: bool = True) -> dict:
    row = store.one("SELECT name, note FROM strategies WHERE kind='discovery_policy' AND status='champion'")
    if not row or not row["note"] or not row["note"].startswith("{"):
        return {"status": "baseline_champion"}
    note = json.loads(row["note"])
    labels = benchmark.truth(store)
    holdout = sorted(i for i in labels if split_of(i) == "holdout")
    m = benchmark.evaluate(store, policy_strategies(store, row["name"]), holdout, labels)
    floor = note.get("screening_lo_at_promotion", 0)
    if m["screening_recall"] is not None and m["screening_recall"] < floor:
        if apply:
            with store.tx() as db:
                db.execute("UPDATE strategies SET status='retired', retired_at=?, note='rolled back: regression' WHERE name=?",
                           (now_iso(), row["name"]))
                db.execute("UPDATE strategies SET status='champion', promoted_at=? WHERE name=?",
                           (now_iso(), note["promoted_from"]))
            store.log("learning", "policy_rolled_back", row["name"], {"restored": note["promoted_from"],
                                                                    "screening": m["screening_recall"], "floor": floor})
        return {"status": "rolled_back" if apply else "would_roll_back", "screening": m["screening_recall"], "floor": floor}
    return {"status": "healthy", "screening": m["screening_recall"], "floor": floor}


# ------------------------------------------------------------- commercial
def segment_rates(store: Store, outcome: str = "paid") -> dict:
    """Beta posterior per (trade, website_state) for an outcome among contacted leads."""
    rows = store.q("""SELECT b.trade, r.website_state AS state, o.business_id,
                             MAX(o.kind=?) AS hit FROM outreach o2
                      JOIN businesses b ON b.id=o2.business_id
                      JOIN resolutions r ON r.business_id=b.id
                      LEFT JOIN outcomes o ON o.business_id=b.id AND o.source NOT IN ('sandbox','stripe_test')
                      WHERE o2.status='sent' GROUP BY b.id""", (outcome,))
    seg: dict[str, list[int]] = {}
    for r in rows:
        key = f"{r['trade']}|{r['state']}"
        seg.setdefault(key, [0, 0])
        seg[key][0 if r["hit"] else 1] += 1
    return {k: dict(zip(("mean", "lo", "hi"), [round(x, 4) for x in beta_mean_interval(s, f, 1, 30)])) | {"n": s + f}
            for k, (s, f) in seg.items()}


def assign_offer(store: Store, business_id: str, experiment: str, arms: list[str], rng: random.Random | None = None) -> str:
    """Sticky assignment; Thompson sampling on paid conversions once data exists."""
    row = store.one("SELECT arm FROM assignments WHERE experiment=? AND unit=?", (experiment, business_id))
    if row:
        return row["arm"]
    with store.tx() as db:
        db.execute("INSERT OR IGNORE INTO experiments(name,kind,arms,status,started_at) VALUES(?,?,?,?,?)",
                   (experiment, "offer", json.dumps(arms), "running", now_iso()))
    stats = {arm: [0, 0] for arm in arms}
    for r in store.q("""SELECT a.arm, MAX(o.kind='paid') AS paid FROM assignments a
                        LEFT JOIN outcomes o ON o.business_id=a.unit AND o.source NOT IN ('sandbox','stripe_test')
                        JOIN outreach x ON x.business_id=a.unit AND x.status='sent'
                        WHERE a.experiment=? GROUP BY a.unit""", (experiment,)):
        if r["arm"] in stats:
            stats[r["arm"]][0 if r["paid"] else 1] += 1
    seed = int(hashlib.sha256((experiment + business_id).encode()).hexdigest()[:8], 16)
    rng = rng or random.Random(seed)
    if any(s + f == 0 for s, f in stats.values()):
        arm = arms[seed % len(arms)]           # uniform until every arm has observations
    else:
        arm = max(arms, key=lambda a: rng.betavariate(1 + stats[a][0], 30 + stats[a][1]))
    with store.tx() as db:
        db.execute("INSERT OR IGNORE INTO assignments VALUES(?,?,?,?)", (experiment, business_id, arm, now_iso()))
    return arm


def experiment_report(store: Store, experiment: str) -> dict:
    rows = store.q("""SELECT a.arm, COUNT(DISTINCT a.unit) AS assigned,
                             COUNT(DISTINCT CASE WHEN x.status='sent' THEN a.unit END) AS contacted,
                             COUNT(DISTINCT CASE WHEN o.kind='paid' THEN a.unit END) AS paid
                      FROM assignments a LEFT JOIN outreach x ON x.business_id=a.unit
                      LEFT JOIN outcomes o ON o.business_id=a.unit AND o.source NOT IN ('sandbox','stripe_test')
                      WHERE a.experiment=? GROUP BY a.arm""", (experiment,))
    out = {}
    for r in rows:
        lo, hi = wilson(r["paid"], r["contacted"]) if r["contacted"] else (0.0, 1.0)
        out[r["arm"]] = {"assigned": r["assigned"], "contacted": r["contacted"], "paid": r["paid"],
                         "conversion_ci": [round(lo, 4), round(hi, 4)]}
    return out
