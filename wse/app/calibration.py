"""Blinded lead-accuracy audits for the campaign app (the legacy pipeline has its own: ``wse.audit``).

The engine's "no website" verdicts and confidence scores are not calibrated probabilities. An audit measures them:

1. ``python -m wse.app.cli audit-export --n 100 --out DIR`` draws a seeded, stratified sample of verified leads:
   no-website verdicts confirmed by a web search, those resting on the free checks only, unresolved leads, and
   **known-site controls** (leads whose own website the engine confirmed). Rows are shuffled and keyed so the
   labeler cannot see the engine's verdict. It writes ``worksheet.csv`` (what the labeler sees) and
   ``mapping.private.json`` (key -> lead and verdict; keep it away from the labeler).
2. A person looks each business up (search engine, maps, social pages) and fills in the label columns.
3. ``python -m wse.app.cli audit-score --worksheet worksheet.csv --mapping mapping.private.json`` reports, per
   stratum, the false-absence rate (a "no website" verdict for a business that has one) with a Wilson 95% interval,
   control recall, closures, identity mismatches, unclear rate and observed absence by confidence band, and whether
   the upper bound of the false-absence rate meets the owner's threshold.

Worksheets contain business listing data: they are written only where ``--out`` says, never committed.
"""
from __future__ import annotations

import csv
import json
import math
import random
import re
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from .models import BusinessLead, VerificationEvidence, WebsiteStatus
from .outreach.guards import has_independent_absence_check

#: Strata, and the share of the sample each gets before rounding (controls keep at least CONTROL_SHARE).
STRATA = ("no_site_search", "no_site_free", "listing_problem", "unresolved", "known_site")
ABSENCE_STRATA = frozenset({"no_site_search", "no_site_free"})
CONTROL_SHARE = 0.2
LABEL_COLUMNS = ("has_website", "website_url", "operating", "identity_match", "labeler", "evidence", "notes")
VALUES = {"has_website": ("yes", "no", "unclear"), "operating": ("open", "closed", "unknown"),
          "identity_match": ("yes", "no", "unclear")}
LABELER_RE = re.compile(r"^[a-z0-9_]+_audit_v\d+$")
BANDS = ((0, 49), (50, 59), (60, 69), (70, 79), (80, 100))
#: A pass needs the labeler to have found the confirmed sites among the controls: otherwise a "no website" label
#: may only mean the labeler missed it, and the false-absence rate would look better than it is.
MIN_DECIDED_ABSENCE = 30
MIN_DECIDED_CONTROLS = 5
MIN_CONTROL_RECALL = 0.8


def stratum(status: WebsiteStatus, searched: bool) -> str | None:
    if status == WebsiteStatus.NO_SITE:
        return "no_site_search" if searched else "no_site_free"
    if status in (WebsiteStatus.BROKEN_SITE, WebsiteStatus.PARKED, WebsiteStatus.SOCIAL_ONLY):
        return "listing_problem"
    if status == WebsiteStatus.UNRESOLVED:
        return "unresolved"
    if status in (WebsiteStatus.VERIFIED_SITE, WebsiteStatus.POOR_SITE):
        return "known_site"
    return None  # UNKNOWN: not verified yet


@dataclass(frozen=True, slots=True)
class Candidate:
    lead_id: str
    campaign_id: str
    name: str
    address: str
    phone: str
    trade: str
    stratum: str
    verdict: str
    confidence: int | None


def allocate(available: Mapping[str, int], n: int, *, control_share: float = CONTROL_SHARE) -> dict[str, int]:
    """How many to draw per stratum: controls get ``control_share`` of ``n``; the rest is split as evenly as the
    strata allow (a small stratum is taken whole and its unused share goes to the others)."""
    want = {s: 0 for s in STRATA}
    controls = min(available.get("known_site", 0), math.ceil(n * control_share))
    want["known_site"] = controls
    left = n - controls
    open_strata = [s for s in STRATA if s != "known_site" and available.get(s, 0) > 0]
    while left > 0 and open_strata:
        share = max(1, left // len(open_strata))
        for s in list(open_strata):
            take = min(share, available[s] - want[s], left)
            want[s] += take
            left -= take
            if want[s] >= available[s]:
                open_strata.remove(s)
            if left == 0:
                break
    if left > 0:  # only controls are left to draw from
        want["known_site"] += min(left, available.get("known_site", 0) - controls)
    return want


def draw(candidates: Sequence[Candidate], n: int, seed: int) -> list[tuple[str, Candidate]]:
    """A seeded stratified sample, shuffled and keyed A001.. so the order reveals nothing."""
    rng = random.Random(seed)  # noqa: S311 - a reproducible sample, not a secret
    by: dict[str, list[Candidate]] = {s: [] for s in STRATA}
    for c in sorted(candidates, key=lambda c: c.lead_id):
        by[c.stratum].append(c)
    want = allocate({s: len(v) for s, v in by.items()}, n)
    chosen = [c for s in STRATA for c in rng.sample(by[s], want[s])]
    rng.shuffle(chosen)
    return [(f"A{i:03d}", c) for i, c in enumerate(chosen, 1)]


async def candidates(session: AsyncSession, campaign_ids: Iterable[str] | None = None) -> list[Candidate]:
    query = select(BusinessLead).where(BusinessLead.website_status != WebsiteStatus.UNKNOWN,
                                       BusinessLead.source != "self_test")
    ids = list(campaign_ids or [])
    if ids:
        query = query.where(BusinessLead.campaign_id.in_(ids))
    out: list[Candidate] = []
    for lead in await session.scalars(query):
        evidence = list(await session.scalars(select(VerificationEvidence)
                                              .where(VerificationEvidence.lead_id == lead.id)))
        kind = stratum(lead.website_status, has_independent_absence_check(lead, evidence))
        if kind is None:
            continue
        address = ", ".join(x for x in (lead.street, lead.city, lead.region, lead.postcode) if x)
        out.append(Candidate(lead.id, lead.campaign_id, lead.name, address, lead.phone or "",
                             lead.profession or lead.category or "", kind, str(lead.website_status),
                             lead.confidence_score))
    return out


def write_audit(sample: Sequence[tuple[str, Candidate]], out_dir: Path, *, seed: int, n: int) -> dict[str, Any]:
    out_dir.mkdir(parents=True, exist_ok=True)
    sheet, mapping = out_dir / "worksheet.csv", out_dir / "mapping.private.json"
    with sheet.open("w", newline="", encoding="utf-8") as fh:
        writer = csv.writer(fh)
        writer.writerow(["key", "business", "address", "phone", "trade", *LABEL_COLUMNS])
        for key, c in sorted(sample):
            writer.writerow([key, c.name, c.address, c.phone, c.trade, *([""] * len(LABEL_COLUMNS))])
    mapping.write_text(json.dumps({
        "seed": seed, "requested": n,
        "items": {key: {"lead_id": c.lead_id, "campaign_id": c.campaign_id, "stratum": c.stratum,
                        "verdict": c.verdict, "confidence": c.confidence} for key, c in sample}}, indent=1),
        encoding="utf-8")
    counts: dict[str, int] = {}
    for _, c in sample:
        counts[c.stratum] = counts.get(c.stratum, 0) + 1
    return {"items": len(sample), "strata": counts, "worksheet": str(sheet), "mapping": str(mapping)}


# --------------------------------------------------------------------------------------------------------- scoring
def wilson(k: int, n: int, z: float = 1.96) -> tuple[float, float]:
    """Wilson score interval for k successes in n trials (0..1); (0, 1) when n is 0."""
    if n == 0:
        return 0.0, 1.0
    p = k / n
    centre = (p + z * z / (2 * n)) / (1 + z * z / n)
    half = z * math.sqrt(p * (1 - p) / n + z * z / (4 * n * n)) / (1 + z * z / n)
    return max(0.0, centre - half), min(1.0, centre + half)


def validate(row: Mapping[str, str]) -> list[str]:
    errors = [f"{key} must be one of {', '.join(allowed)}" for key, allowed in VALUES.items()
              if (row.get(key) or "").strip().lower() not in allowed]
    if (row.get("has_website") or "").strip().lower() == "yes" and not (row.get("website_url") or "").strip():
        errors.append("has_website=yes needs website_url")
    if (row.get("has_website") or "").strip().lower() in ("yes", "no") and not (row.get("evidence") or "").strip():
        errors.append("a yes/no verdict needs evidence (queries or URLs consulted)")
    if not LABELER_RE.match((row.get("labeler") or "").strip()):
        errors.append("labeler must look like '<who>_audit_v<N>', e.g. operator_audit_v1")
    return errors


def _rate(k: int, n: int) -> dict[str, Any]:
    low, high = wilson(k, n)
    return {"k": k, "n": n, "rate": round(k / n, 3) if n else None, "ci95": [round(low, 3), round(high, 3)]}


def score(rows: Sequence[Mapping[str, str]], mapping: Mapping[str, Any], *,
          max_false_absence: float = 0.10) -> dict[str, Any]:
    """Audit results per stratum. Rejects the file on any invalid row, an unknown key or a missing labeler."""
    if not math.isfinite(max_false_absence) or not 0 <= max_false_absence <= 1:
        return {"status": "rejected", "n_errors": 1, "errors": {
            "threshold": ["maximum false-absence rate must be finite and between 0 and 1"]}}
    items: Mapping[str, Any] = mapping["items"]
    errors: dict[str, list[str]] = {}
    seen: dict[str, tuple[str, ...]] = {}
    lead_keys: dict[str, str] = {}
    for key, item in items.items():
        lead_id = item.get("lead_id")
        if not isinstance(lead_id, str) or not lead_id:
            errors.setdefault(key, []).append("missing lead identity in mapping")
        elif lead_id in lead_keys:
            errors.setdefault(key, []).append("duplicate lead identity in mapping")
        else:
            lead_keys[lead_id] = key
    for row in rows:
        key = (row.get("key") or "").strip()
        problems = (["unknown key"] if key not in items else []) + validate(row)
        verdict = tuple((row.get(k) or "").strip().lower() for k in VALUES)
        if key in seen:  # regression: a second row for the same key silently replaced the first
            problems.append("conflicting labels for this key" if seen[key] != verdict else "labeled twice")
        seen.setdefault(key, verdict)
        if problems:
            errors.setdefault(key or "?", []).extend(problems)
    if errors:
        return {"status": "rejected", "n_errors": len(errors), "errors": dict(list(errors.items())[:10])}
    labels = {(r.get("key") or "").strip(): {k: (r.get(k) or "").strip().lower() for k in VALUES} for r in rows}
    labelers = sorted({(r.get("labeler") or "").strip() for r in rows})
    per: dict[str, dict[str, Any]] = {}
    bands: dict[str, list[int]] = {f"{lo}-{hi}": [0, 0] for lo, hi in BANDS}
    for key, item in items.items():
        label = labels.get(key)
        s = per.setdefault(item["stratum"], {"labeled": 0, "unlabeled": 0, "has_site": 0, "no_site": 0,
                                             "unclear": 0, "closed": 0, "identity_mismatch": 0})
        if label is None:
            s["unlabeled"] += 1
            continue
        s["labeled"] += 1
        s[{"yes": "has_site", "no": "no_site", "unclear": "unclear"}[label["has_website"]]] += 1
        s["closed"] += label["operating"] == "closed"
        s["identity_mismatch"] += label["identity_match"] == "no"
        confidence = item.get("confidence")
        if item["stratum"] in ABSENCE_STRATA and label["has_website"] in ("yes", "no") and confidence is not None:
            for lo, hi in BANDS:
                if lo <= confidence <= hi:
                    bands[f"{lo}-{hi}"][0] += label["has_website"] == "no"
                    bands[f"{lo}-{hi}"][1] += 1
    report: dict[str, Any] = {"status": "ok", "labelers": labelers, "strata": {}}
    for name, s in per.items():
        decided = s["has_site"] + s["no_site"]
        entry = {**s, "unclear_rate": _rate(s["unclear"], s["labeled"])}
        if name in ABSENCE_STRATA:
            entry["false_absence"] = _rate(s["has_site"], decided)  # verdict "no website", business has one
        elif name == "known_site":
            entry["control_recall"] = _rate(s["has_site"], decided)  # the labeler found the confirmed site
        else:
            entry["has_site"] = _rate(s["has_site"], decided)
        entry["closed"] = _rate(s["closed"], s["labeled"])
        entry["identity_mismatch"] = _rate(s["identity_mismatch"], s["labeled"])
        report["strata"][name] = entry
    report["absence_by_confidence"] = {band: _rate(k, n) for band, (k, n) in bands.items() if n}
    absent = [per[s] for s in ABSENCE_STRATA if s in per]
    k = sum(s["has_site"] for s in absent)
    n = sum(s["has_site"] + s["no_site"] for s in absent)
    overall = _rate(k, n)
    controls = report["strata"].get("known_site", {}).get("control_recall", {})
    report["false_absence_overall"] = overall
    control_n, control_rate = int(controls.get("n") or 0), controls.get("rate") or 0.0
    if n < MIN_DECIDED_ABSENCE:
        passes, why = False, f"needs at least {MIN_DECIDED_ABSENCE} decided absence labels"
    elif control_n < MIN_DECIDED_CONTROLS:
        passes, why = False, f"needs at least {MIN_DECIDED_CONTROLS} decided known-site controls"
    elif control_rate < MIN_CONTROL_RECALL:
        passes, why = False, (f"the labeler found fewer than {MIN_CONTROL_RECALL:.0%} of the known-site controls: "
                              "labels may miss websites")
    elif overall["ci95"][1] > max_false_absence:
        passes, why = False, "upper 95% bound of the false-absence rate exceeds the threshold"
    else:
        passes, why = True, "upper 95% bound of the false-absence rate is within the threshold"
    report["threshold"] = {"max_false_absence": max_false_absence, "passes": passes, "why": why,
                           "min_decided_absence": MIN_DECIDED_ABSENCE, "min_decided_controls": MIN_DECIDED_CONTROLS,
                           "min_control_recall": MIN_CONTROL_RECALL}
    if control_n and control_rate < MIN_CONTROL_RECALL:
        report["warning"] = "the labeler found fewer than 80% of the known-site controls: labels may miss websites"
    return report


def read_worksheet(path: Path) -> list[dict[str, str]]:
    with path.open(newline="", encoding="utf-8") as fh:
        return [row for row in csv.DictReader(fh) if any((row.get(k) or "").strip() for k in LABEL_COLUMNS)]


__all__ = ["ABSENCE_STRATA", "STRATA", "Candidate", "allocate", "candidates", "draw", "read_worksheet", "score",
           "stratum", "validate", "wilson", "write_audit"]
