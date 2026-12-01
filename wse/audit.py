"""Independent verification of leads by web search, outside the engine's own evidence.

The engine's absence claims rest on its own screening plus a calibrated model.
An independent audit is a separate check: someone (an operator, or an assistant
using a general web search engine) looks the business up and records what a
customer would find. Audits are imported as *independent labels*; they

* override resolution: an audit that finds a website blocks the lead;
* confirm resolution: an audit that finds none marks an absence lead
  ``independent_audit`` (required before outreach may claim "no website");
* disqualify closed, franchised or wrong-trade businesses.

Worksheets and results contain business data and live under ``data/audits``
(Git-ignored). Two kinds of audit exist and must not be mixed:

* ``random``: a seeded random sample of screened-clear clusters; calibrates the
  absence model (``absence_audit:<policy>`` in ``meta``).
* ``lead``: top-ranked leads; verifies individual leads only. Being selected by
  rank, its error rate is reported per tier but never used as the calibration.
"""
from __future__ import annotations

import json
import re
from pathlib import Path

from . import config
from .store import Store, loads, now_iso

LABELS = ("audit_has_website", "audit_operating", "audit_trade_fit", "audit_franchise")
VALUES = {"has_website": {"yes", "no", "unclear"}, "operating": {"open", "closed", "unknown"},
          "trade_fit": {"yes", "no", "unknown"}, "franchise": {"yes", "no", "unknown"}}
SOURCE_RE = re.compile(r"^[a-z0-9_]+_audit_v\d+$")
ABSENCE_STATES = ("probable_no_website", "defunct_listed_website")


def audit_dir() -> Path:
    path = config.data_dir() / "audits"
    path.mkdir(parents=True, exist_ok=True)
    return path


def audit_labels(store: Store, business_id: str) -> dict[str, dict]:
    """Latest independent audit label per kind for one business."""
    out: dict[str, dict] = {}
    for r in store.q("""SELECT label, value, source, evidence_ref, created_at FROM labels
                        WHERE business_id=? AND independent=1 AND label LIKE 'audit_%'
                        ORDER BY created_at, id""", (business_id,)):
        out[r["label"]] = {"value": r["value"], "source": r["source"], "evidence_ref": r["evidence_ref"]}
    return out


def export_worksheet(store: Store, n: int = 50, name: str | None = None) -> dict:
    """Top-EV qualified absence leads with no independent audit yet."""
    rows = store.q(f"""SELECT b.id, b.name, b.trade, b.category, b.street, b.city, b.region, b.postcode, b.phone,
                              b.email, b.listed_websites, b.listed_socials, r.website_state, o.tier, o.expected_value_usd
                       FROM opportunities o JOIN businesses b ON b.id=o.business_id
                       JOIN resolutions r ON r.business_id=b.id
                       WHERE o.qualified=1 AND r.website_state IN ({','.join('?' * len(ABSENCE_STATES))})
                         AND NOT EXISTS (SELECT 1 FROM labels l WHERE l.business_id=b.id AND l.independent=1
                                         AND l.label='audit_has_website')
                       ORDER BY o.tier='A' DESC, o.expected_value_usd DESC LIMIT ?""", (*ABSENCE_STATES, n))
    items = [{"ref": r["id"], "name": r["name"], "trade": r["trade"], "category": r["category"],
              "address": ", ".join(x for x in (r["street"], r["city"], r["region"], r["postcode"]) if x),
              "phone": r["phone"], "email": r["email"], "listed_websites": loads(r["listed_websites"], []),
              "listed_socials": loads(r["listed_socials"], []), "engine_state": r["website_state"],
              "tier": r["tier"]} for r in rows]
    name = name or f"lead-{now_iso()[:10]}"
    path = audit_dir() / f"{name}.worksheet.json"
    path.write_text(json.dumps({"kind": "lead", "created_at": now_iso(), "items": items,
                                "result_schema": {"ref": "worksheet ref", "has_website": sorted(VALUES["has_website"]),
                                                  "website_url": "first-party URL if found",
                                                  "operating": sorted(VALUES["operating"]),
                                                  "trade_fit": sorted(VALUES["trade_fit"]),
                                                  "franchise": sorted(VALUES["franchise"]),
                                                  "evidence": "URLs or query strings consulted",
                                                  "notes": "short"}}, indent=1), encoding="utf-8")
    store.log("audit", "worksheet_exported", None, {"items": len(items), "file": path.name})
    return {"items": len(items), "worksheet": str(path)}


def validate_result(item: dict, known: set[str]) -> list[str]:
    errors = []
    if item.get("ref") not in known:
        errors.append("unknown ref")
    for key, allowed in VALUES.items():
        if item.get(key, "unknown" if key != "has_website" else None) not in allowed:
            errors.append(f"{key} not in {sorted(allowed)}")
    if item.get("has_website") == "yes" and not item.get("website_url"):
        errors.append("has_website=yes needs website_url")
    if item.get("has_website") in ("yes", "no") and not item.get("evidence"):
        errors.append("a yes/no verdict needs evidence")
    return errors


def import_results(store: Store, path: str | Path, source: str) -> dict:
    """Record audit results as independent labels. Rejects the whole file on any error."""
    if not SOURCE_RE.match(source):
        raise ValueError("source must look like '<who>_audit_v<N>', e.g. operator_audit_v1")
    data = json.loads(Path(path).read_text(encoding="utf-8"))
    items = data["items"] if isinstance(data, dict) else data
    refs = [i.get("ref") for i in items]
    known = {r[0] for r in store.q(f"SELECT id FROM businesses WHERE id IN ({','.join('?' * len(refs))})", refs)} if refs else set()
    errors = {str(i.get("ref"))[:12]: e for i in items if (e := validate_result(i, known))}
    if errors:
        return {"status": "rejected", "errors": dict(list(errors.items())[:10]), "n_errors": len(errors)}
    counts = {"items": len(items), "has_website": {}, "closed": 0, "trade_mismatch": 0, "franchise": 0}
    for i in items:
        ref = "; ".join(i.get("evidence") or [])[:900]
        note = (i.get("notes") or "")[:200]
        if i["has_website"] in ("yes", "no"):
            store.add_label(i["ref"], "audit_has_website", i["has_website"], source, independent=True,
                            evidence_ref=json.dumps({"url": i.get("website_url"), "evidence": ref, "notes": note}))
        counts["has_website"][i["has_website"]] = counts["has_website"].get(i["has_website"], 0) + 1
        for key, label in (("operating", "audit_operating"), ("trade_fit", "audit_trade_fit"), ("franchise", "audit_franchise")):
            value = i.get(key, "unknown")
            if value != "unknown":
                store.add_label(i["ref"], label, value, source, independent=True, evidence_ref=note or None)
        counts["closed"] += i.get("operating") == "closed"
        counts["trade_mismatch"] += i.get("trade_fit") == "no"
        counts["franchise"] += i.get("franchise") == "yes"
    store.log("audit", "results_imported", None, {"source": source, **counts})
    return {"status": "ok", "source": source, **counts}


def apply_to_resolution(r: dict, labels: dict[str, dict]) -> tuple[dict, str]:
    """Return the (possibly overridden) resolution and its verification tag."""
    has = labels.get("audit_has_website")
    if not has:
        return r, "model"
    if has["value"] == "yes":
        if r["state"] in ("verified_website_ok", "verified_website_poor", "probable_website"):
            return r, "audit_confirms_website"   # never downgrade the engine's own site evidence
        url = (loads(has["evidence_ref"], {}) or {}).get("url") if (has["evidence_ref"] or "").startswith("{") else None
        return ({"state": "probable_website", "website": url or r.get("website"), "p": 1.0, "quality_score": None,
                 "issues": [], "reasons": r["reasons"] + [f"independent audit ({has['source']}) found a website"]},
                "audit_found_website")
    if r["state"] in ABSENCE_STATES:
        return ({**r, "reasons": r["reasons"] + [f"independent audit ({has['source']}) found no website"]},
                "independent_audit")
    return r, "audit_no_website_engine_" + r["state"]


def audit_disqualifiers(labels: dict[str, dict]) -> list[str]:
    out = []
    if labels.get("audit_operating", {}).get("value") == "closed":
        out.append("not_operating")
    if labels.get("audit_trade_fit", {}).get("value") == "no":
        out.append("trade_unverified")
    if labels.get("audit_franchise", {}).get("value") == "yes":
        out.append("franchise_or_brand")
    return out
