"""Opportunity qualification and expected-value scoring.

p_purchase starts from explicit, configurable *priors* (assumptions, not
measurements) and is replaced per segment by a Beta posterior as soon as
>= 20 contacted leads in that segment have outcomes. Expected value =
p_purchase x expected deal revenue - cost to pursue. Ranking is by EV.
"""
from __future__ import annotations

import json
from collections import Counter

from . import config
from . import audit
from .learning import segment_rates
from .store import Store, loads, now_iso

MODEL_VERSION = "score_v2"
QUALIFYING = {"probable_no_website", "defunct_listed_website", "verified_website_poor"}
MAX_P_HAS_WEBSITE = 0.30
PRIOR_P_PURCHASE = {  # assumption: cold-outreach close rates for a free-preview website offer
    "probable_no_website": 0.030, "defunct_listed_website": 0.035, "verified_website_poor": 0.018}
TRADE_VALUE = {  # relative ticket size proxy (assumption): drives willingness to pay for leads
    "roofing": 1.0, "hvac": 1.0, "general_contractor": 0.95, "plumbing": 0.95, "electrical": 0.9,
    "garage_door": 0.85, "pool_service": 0.8, "landscaping": 0.8, "painting": 0.8, "pest_control": 0.75,
    "chimney": 0.75, "auto_service": 0.75, "locksmith": 0.7, "appliance_repair": 0.7, "cleaning": 0.65,
    "junk_removal": 0.65}
COST_TO_PURSUE_USD = 12.0  # build + QA compute, human approval minutes, postage/email


def deal_value_usd() -> float:
    offers = config.settings()["pricing"]["offers"]
    months = 18  # assumed average retention for recurring plans
    values = [o["setup_cents"] / 100 + o["monthly_cents"] / 100 * months for o in offers.values()]
    return sum(values) / len(values)


def competition(store: Store) -> dict[tuple[str, str], float]:
    """Share of same market+trade clusters with a verified or listed website."""
    out = {}
    for r in store.q("""SELECT b.market, b.trade, COUNT(*) n,
                               SUM(r.website_state IN ('verified_website_ok','verified_website_poor','probable_website')) web
                        FROM resolutions r JOIN businesses b ON b.id=r.business_id GROUP BY 1,2"""):
        out[(r["market"], r["trade"])] = (r["web"] or 0) / r["n"] if r["n"] else 0.0
    return out


def components(b: dict, res: dict, comp_share: float) -> dict:
    conf = b.get("confidence") or 0.0
    status = {"open": 1.0, "unknown": 0.6}.get(b.get("operating_status") or "unknown", 0.0)
    datasets = {s.get("dataset") for s in loads(b.get("provenance"), []) if isinstance(s, dict)}
    legit = (0.35 * min(1.0, conf / 0.95) + 0.2 * status + 0.15 * bool(b.get("street"))
             + 0.15 * bool(b.get("phone_key")) + 0.15 * min(1.0, len(datasets) / 2))
    state = res["website_state"]
    p_has = res["p_has_website"] or 0.0
    if state in ("probable_no_website",):
        gap = 1.0 - p_has
    elif state == "defunct_listed_website":
        gap = 0.92 * (1.0 - p_has)
    elif state == "verified_website_poor":
        issues = loads(res["quality_issues"], [])
        critical = any(i.get("severity") == "critical" for i in issues)
        gap = min(1.0, 0.35 + 0.5 * (1 - (res["quality_score"] or 0) / 100) + 0.1 * critical)
    elif state == "verified_website_ok":
        gap = 0.05
    else:
        gap = 0.0
    email = b.get("email") or ""
    contact = 1.0 if b.get("email_domain") else 0.8 if email else 0.5 if b.get("phone_key") else 0.0
    if b.get("street"):
        contact = min(1.0, contact + 0.1)
    return {"legitimacy": round(legit, 3), "digital_gap": round(gap, 3), "contactability": round(contact, 3),
            "competition": round(comp_share, 3), "trade_value": TRADE_VALUE.get(b["trade"], 0.7),
            "datasets": sorted(d for d in datasets if d)}


def is_franchise(name: str) -> bool:
    from .text import tokens
    norm = " " + " ".join(tokens(name)) + " "
    return any(f" {f} " in norm for f in config.FRANCHISE_NAMES)


def trade_fit(b: dict) -> bool:
    """Audit-derived: generic categories need a trade word in the name; names with
    non-trade words (school, salon, inspection, ...) are excluded everywhere."""
    from .text import tokens
    words = set(tokens(b["name"]))
    if words & config.NON_TRADE_WORDS:
        return False
    if b.get("category") in config.GENERIC_CATEGORIES:
        all_trade = set().union(*config.TRADE_WORDS.values())
        return bool(words & all_trade)
    return True


def disqualifiers(b: dict, res: dict, suppressed: set[str], audit_labels: dict | None = None) -> list[str]:
    out = [f"audit:{d}" for d in audit.audit_disqualifiers(audit_labels or {})]
    if res["website_state"] not in QUALIFYING:
        out.append(f"state:{res['website_state']}")
    if res["website_state"] in ("probable_no_website", "defunct_listed_website") and (res["p_has_website"] or 1) > MAX_P_HAS_WEBSITE:
        out.append("absence_risk_too_high")
    if (b.get("operating_status") or "unknown") not in ("open", "unknown"):
        out.append("not_operating")
    if (b.get("confidence") or 0) < 0.5:
        out.append("low_existence_confidence")
    if b.get("brand") or is_franchise(b["name"]):
        out.append("franchise_or_brand")
    if not (b.get("phone_key") or b.get("email")):
        out.append("no_contact_channel")
    if not trade_fit(b):
        out.append("trade_unverified")
    if b["id"] in suppressed or (b.get("email") or "").lower() in suppressed or (b.get("phone_key") or "") in suppressed:
        out.append("suppressed")
    return out


def score_all(store: Store) -> dict:
    comp = competition(store)
    posteriors = segment_rates(store)
    suppressed = {r[0] for r in store.q("SELECT value_key FROM suppression")}
    deal = deal_value_usd()
    rows, counts, tiers = [], Counter(), Counter()
    scored = []
    for r in store.q("SELECT r.*, b.* FROM resolutions r JOIN businesses b ON b.id=r.business_id"):
        b, res = dict(r), dict(r)
        c = components(b, res, comp.get((b["market"], b["trade"]), 0.0))
        dq = disqualifiers(b, res, suppressed, audit.audit_labels(store, b["id"]))
        c["verification"] = res.get("verification") or "model"
        if c["verification"] == "independent_audit":  # absence confirmed outside the engine: no model discount
            c["digital_gap"] = 0.92 if res["website_state"] == "defunct_listed_website" else 1.0
        seg = posteriors.get(f"{b['trade']}|{res['website_state']}")
        if seg and seg["n"] >= 20:
            p = seg["mean"]
            c["p_source"] = "posterior"
        else:
            p = PRIOR_P_PURCHASE.get(res["website_state"], 0.0)
            c["p_source"] = "prior_assumption"
        p *= (0.5 + 0.5 * c["legitimacy"]) * (0.5 + 0.5 * c["contactability"]) * (0.7 + 0.3 * c["competition"])
        p *= c["digital_gap"]
        ev = p * deal * c["trade_value"] - COST_TO_PURSUE_USD * (0 if dq else 1)
        score = 100 * (0.3 * c["legitimacy"] + 0.35 * c["digital_gap"] + 0.2 * c["contactability"] + 0.15 * c["competition"])
        verified = not dq and (c["verification"] == "independent_audit" or res["website_state"] == "verified_website_poor")
        scored.append((b["id"], not dq, score, ev, p, c, dq, verified))
        counts["qualified" if not dq else "disqualified"] += 1
        for d in dq:
            counts["dq:" + d.split(":")[0] + (":" + d.split(":")[1] if d.startswith(("state:", "audit:")) else "")] += 1
    qualified_ev = sorted((s[3] for s in scored if s[1]), reverse=True)
    cut_a = qualified_ev[len(qualified_ev) // 4] if qualified_ev else 0
    for bid, ok, score, ev, p, c, dq, verified in scored:
        tier = "-" if not ok else ("A" if ev >= cut_a and c["legitimacy"] >= 0.7 else "B" if ev > 0 else "C")
        if ok:
            tiers[tier] += 1
        rows.append((bid, int(ok), tier, round(score, 2), round(ev, 2), round(p, 5), json.dumps(c), json.dumps(dq),
                     MODEL_VERSION, now_iso(), int(verified)))
    with store.tx() as db:
        db.execute("DELETE FROM opportunities")
        db.executemany("""INSERT INTO opportunities(business_id, qualified, tier, score, expected_value_usd, p_purchase,
                          components, disqualifiers, model_version, scored_at, verified) VALUES(?,?,?,?,?,?,?,?,?,?,?)""", rows)
    by_state = Counter()
    for r in store.q("""SELECT r.website_state s FROM opportunities o JOIN resolutions r USING(business_id) WHERE o.qualified=1"""):
        by_state[r["s"]] += 1
    total_ev = sum(s[3] for s in scored if s[1])
    verified_by_state = Counter(r["s"] for r in store.q("""SELECT r.website_state s FROM opportunities o
                                 JOIN resolutions r USING(business_id) WHERE o.verified=1"""))
    store.log("scoring", "scored", None, {"qualified": counts["qualified"], "tiers": dict(tiers)})
    return {"scored": len(rows), "qualified": counts["qualified"], "tiers": dict(tiers),
            "qualified_by_state": dict(by_state), "verified_qualified": sum(verified_by_state.values()),
            "verified_by_state": dict(verified_by_state), "disqualification_reasons": {k: v for k, v in counts.items() if k.startswith("dq:")},
            "expected_value_usd_total": round(total_ev, 2), "deal_value_usd_assumed": round(deal, 2),
            "p_purchase_source": "prior_assumption" if not posteriors else "mixed"}
