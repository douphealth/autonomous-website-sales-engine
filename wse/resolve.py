"""Evidence fusion -> one website state per entity cluster.

States
  verified_website_ok        first-party site verified, no critical quality issue
  verified_website_poor      first-party site verified with concrete defects
  probable_website           likely the business's site but not phone-verified
                             (blocks absence claims; never cited in outreach)
  defunct_listed_website     listed site is dead (no DNS / parked / redirects away /
                             HTTP error) and discovery found no working site
  probable_no_website        nothing listed and discovery produced no blocking
                             evidence; carries calibrated p_has_website
  unresolved                 some live server or name match could not be verified
  pending                    discovery or verification has not completed
Missing data alone never yields an absence state: absence requires a completed
screening run, and its residual risk comes from the measured benchmark recall.
"""
from __future__ import annotations

import json
from collections import Counter

from . import audit
from .benchmark import FIRST_PARTY, POLICIES, blocks
from .pipeline import DEFUNCT_LISTED, listed_domains, representatives
from .store import Store, loads, now_iso

MODEL_VERSION = "resolve_v2"
RANK = {"verified_first_party": 0, "probable_first_party": 1}


def _absence_model(store: Store) -> dict:
    row = store.one("SELECT value FROM meta WHERE key='absence_model'")
    return json.loads(row[0]) if row else {"status": "missing"}


def resolve_business(store: Store, b: dict, model: dict, policy=POLICIES["champion_candidate"]) -> dict:
    """``policy`` is the current champion's strategy tuple (see resolve_all)."""
    evidence = [dict(r) for r in store.q("""SELECT * FROM evidence WHERE business_id=? AND kind='site_identity'
                                            AND (expires_at IS NULL OR expires_at > ?)""", (b["id"], now_iso()))]
    first_party = sorted((e for e in evidence if e["state"] in FIRST_PARTY),
                         key=lambda e: (RANK[e["state"]], e["strategy"] != "listed_website"))
    reasons: list[str] = []
    if first_party:
        best = first_party[0]
        quality = store.one("""SELECT state, score, detail FROM evidence WHERE business_id=? AND kind='site_quality'
                               AND subject=? ORDER BY id DESC""", (b["id"], best["subject"]))
        reasons.append(f"{best['state']} via {best['strategy']}")
        if best["state"] == "probable_first_party":
            # Blocks absence claims, but defects are only cited for phone-verified sites.
            return {"state": "probable_website", "website": best["subject"], "p": 0.9,
                    "quality_score": quality["score"] if quality else None, "issues": [],
                    "reasons": reasons + ["identity not phone-verified; not used for outreach claims"]}
        if quality is None:
            return {"state": "verified_website_ok", "website": best["subject"], "p": 1.0, "quality_score": None,
                    "issues": [], "reasons": reasons + ["quality audit pending"]}
        detail = loads(quality["detail"], {})
        return {"state": "verified_website_poor" if quality["state"] == "poor" else "verified_website_ok",
                "website": best["subject"], "p": 1.0, "quality_score": quality["score"],
                "issues": detail.get("issues", []), "reasons": reasons}

    listed = listed_domains(b)
    listed_ev = {e["subject"]: e for e in evidence if e["strategy"] == "listed_website"}
    discovery = [e for e in evidence if e["strategy"] in policy]
    marks = ",".join("?" * len(policy))
    runs = store.one(f"""SELECT COUNT(DISTINCT strategy) FROM evidence WHERE business_id=? AND kind='discovery_run'
                         AND strategy IN ({marks})""", (b["id"], *policy))[0]
    candidates = {r[0] for r in store.q(f"""SELECT subject FROM evidence WHERE business_id=? AND kind='domain_candidate'
                                            AND strategy IN ({marks})""", (b["id"], *policy))}
    verified_subjects = {e["subject"] for e in discovery}
    if listed:
        missing = [d for d in listed if d not in listed_ev]
        if missing:
            return {"state": "pending", "website": None, "p": None, "quality_score": None, "issues": [],
                    "reasons": ["listed website not yet verified"]}
        states = {listed_ev[d]["state"] for d in listed}
        if not states <= DEFUNCT_LISTED:
            return {"state": "unresolved", "website": listed[0], "p": None, "quality_score": None, "issues": [],
                    "reasons": [f"listed site {s}" for s in sorted(states)]}
        reasons += [f"listed site {listed_ev[d]['state']}" for d in listed]
    if runs < len(policy) or candidates - verified_subjects:
        return {"state": "pending", "website": None, "p": None, "quality_score": None, "issues": [],
                "reasons": reasons + ["discovery screening incomplete"]}
    blockers = [e for e in discovery if blocks(e["state"], loads(e["detail"], {}))]
    if blockers:
        return {"state": "unresolved", "website": blockers[0]["subject"], "p": None, "quality_score": None,
                "issues": [], "reasons": reasons + [f"{e['subject'].split('.')[-1]}-domain candidate {e['state']}" for e in blockers[:3]]}
    if model.get("status") != "ok":
        return {"state": "pending", "website": None, "p": None, "quality_score": None, "issues": [],
                "reasons": reasons + [f"absence model {model.get('status', 'missing')}: no absence claims"]}
    p = model["p_has_website_if_clear"]
    reasons.append(f"{len(candidates)} name-derived domains checked, none belong to this business")
    if loads(b.get("listed_socials"), []):
        reasons.append("social profile listed")
    state = "defunct_listed_website" if listed else "probable_no_website"
    return {"state": state, "website": listed[0] if listed else None, "p": p, "quality_score": None,
            "issues": [], "reasons": reasons}


def resolve_all(store: Store) -> dict:
    from .learning import current_champion, policy_strategies
    model = _absence_model(store)
    policy = policy_strategies(store, current_champion(store))
    counts: Counter = Counter()
    by_trade: dict[str, Counter] = {}
    rows = []
    verification: Counter = Counter()
    for b in representatives(store):
        r, tag = audit.apply_to_resolution(resolve_business(store, b, model, policy), audit.audit_labels(store, b["id"]))
        counts[r["state"]] += 1
        verification[tag] += 1
        by_trade.setdefault(b["trade"], Counter())[r["state"]] += 1
        rows.append((b["id"], r["state"], r["website"], r["p"], r["quality_score"], json.dumps(r["issues"]),
                     json.dumps(r["reasons"]), MODEL_VERSION, now_iso(), tag))
    with store.tx() as db:
        db.execute("DELETE FROM resolutions")
        db.executemany("""INSERT INTO resolutions(business_id, website_state, website, p_has_website, quality_score,
                          quality_issues, reasons, model_version, resolved_at, verification) VALUES(?,?,?,?,?,?,?,?,?,?)""", rows)
    store.log("resolve", "resolved", None, {**counts, "verification": dict(verification)})
    return {"clusters": len(rows), "states": dict(counts), "verification": dict(verification), "absence_model": model,
            "by_trade": {t: dict(c) for t, c in sorted(by_trade.items())}}
