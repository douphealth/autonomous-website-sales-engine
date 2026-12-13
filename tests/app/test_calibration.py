"""Blinded lead-accuracy audits for the campaign app (wse.app.calibration)."""
from __future__ import annotations

import csv
import json
from pathlib import Path

from sqlalchemy import update
from sqlalchemy.ext.asyncio import AsyncSession

from wse.app import calibration
from wse.app.calibration import Candidate
from wse.app.cli import run_cli
from wse.app.models import BusinessLead, SystemState, VerificationEvidence, WebsiteStatus
from wse.app.settings import Settings

from .test_phase5_support import seed_lead


def _pool(**sizes: int) -> list[Candidate]:
    return [Candidate(f"{s}-{i:03d}", "c", f"Biz {len(s)}{i:03d}", "1 Main St", "555", "plumber", s, "NO_SITE", 55)
            for s, n in sizes.items() for i in range(n)]


def test_sample_is_stratified_keeps_controls_and_is_reproducible() -> None:
    pool = _pool(no_site_search=5, no_site_free=60, listing_problem=10, unresolved=30, known_site=40)
    first = calibration.draw(pool, 100, seed=7)
    assert len(first) == 100 and first == calibration.draw(pool, 100, seed=7)
    counts: dict[str, int] = {}
    for _, c in first:
        counts[c.stratum] = counts.get(c.stratum, 0) + 1
    assert counts["known_site"] >= 20  # blinded known-site controls
    assert counts["no_site_search"] == 5  # a small stratum is taken whole
    assert counts["no_site_free"] > 0 and counts["unresolved"] > 0 and counts["listing_problem"] > 0
    assert [key for key, _ in first][:3] == ["A001", "A002", "A003"]
    assert [c.stratum for _, c in first] != sorted(c.stratum for _, c in first)  # shuffled: order reveals nothing


def test_small_pools_are_taken_whole() -> None:
    sample = calibration.draw(_pool(no_site_free=3, known_site=2), 100, seed=1)
    assert len(sample) == 5


def test_worksheet_hides_the_verdict(tmp_path: Path) -> None:
    sample = calibration.draw(_pool(no_site_free=4, known_site=2), 6, seed=1)
    summary = calibration.write_audit(sample, tmp_path, seed=1, n=6)
    assert summary["items"] == 6
    text = (tmp_path / "worksheet.csv").read_text(encoding="utf-8")
    assert "NO_SITE" not in text and "no_site_free" not in text and "known_site" not in text
    mapping = json.loads((tmp_path / "mapping.private.json").read_text(encoding="utf-8"))
    assert {item["stratum"] for item in mapping["items"].values()} == {"no_site_free", "known_site"}


def _row(key: str, has: str, **extra: str) -> dict[str, str]:
    row = {"key": key, "has_website": has, "website_url": "https://example.com" if has == "yes" else "",
           "operating": "open", "identity_match": "yes", "labeler": "operator_audit_v1",
           "evidence": "searched name + city", "notes": ""}
    row.update(extra)
    return row


def test_score_reports_false_absence_with_intervals_and_threshold() -> None:
    items = {f"A{i:03d}": {"stratum": "no_site_free", "confidence": 55, "lead_id": str(i)} for i in range(40)}
    items |= {f"C{i:03d}": {"stratum": "known_site", "confidence": 90, "lead_id": f"c{i}"} for i in range(10)}
    rows = [_row(f"A{i:03d}", "yes" if i < 8 else "no") for i in range(40)]
    rows += [_row(f"C{i:03d}", "yes") for i in range(10)]
    report = calibration.score(rows, {"items": items}, max_false_absence=0.10)
    free = report["strata"]["no_site_free"]["false_absence"]
    assert (free["k"], free["n"], free["rate"]) == (8, 40, 0.2)
    assert free["ci95"][0] < 0.2 < free["ci95"][1]
    assert report["strata"]["known_site"]["control_recall"]["rate"] == 1.0
    assert report["absence_by_confidence"]["50-59"]["n"] == 40
    assert report["threshold"]["passes"] is False  # 20% wrong "no website" verdicts fail a 10% threshold


def test_score_needs_enough_labels_and_rejects_bad_rows() -> None:
    items = {"A001": {"stratum": "no_site_search", "confidence": 70, "lead_id": "1"}}
    ok = calibration.score([_row("A001", "no")], {"items": items})
    assert ok["threshold"]["passes"] is False and "at least 30" in ok["threshold"]["why"]
    bad = calibration.score([_row("A001", "yes", website_url="", labeler="me"), _row("Z9", "no")], {"items": items})
    assert bad["status"] == "rejected" and set(bad["errors"]) == {"A001", "Z9"}


def test_duplicate_and_conflicting_labels_are_rejected() -> None:
    """Regression: a second row for the same key silently replaced the first, even when the two disagreed."""
    items = {"A001": {"stratum": "no_site_search", "confidence": 70, "lead_id": "1"},
             "A002": {"stratum": "no_site_search", "confidence": 70, "lead_id": "2"}}
    report = calibration.score([_row("A001", "no"), _row("A001", "yes"), _row("A002", "no"), _row("A002", "no")],
                               {"items": items})
    assert report["status"] == "rejected"
    assert report["errors"] == {"A001": ["conflicting labels for this key"], "A002": ["labeled twice"]}


def _clean_absence(n: int) -> dict[str, dict[str, object]]:
    return {f"A{i:03d}": {"stratum": "no_site_search", "confidence": 75, "lead_id": str(i)} for i in range(n)}


def test_a_pass_needs_known_site_controls_the_labeler_found() -> None:
    """Regression: the threshold could pass with no controls at all, or with a labeler who missed most known sites
    (then "no website" labels may only mean the labeler did not look hard enough)."""
    items = _clean_absence(100)
    rows = [_row(k, "no") for k in items]
    no_controls = calibration.score(rows, {"items": items})
    assert no_controls["threshold"]["passes"] is False and "known-site controls" in no_controls["threshold"]["why"]

    controls = {f"C{i:03d}": {"stratum": "known_site", "confidence": 90, "lead_id": f"c{i}"} for i in range(10)}
    missed = calibration.score(rows + [_row(k, "yes" if i < 5 else "no") for i, k in enumerate(controls)],
                               {"items": items | controls})
    assert missed["threshold"]["passes"] is False and "fewer than 80%" in missed["threshold"]["why"]

    found = calibration.score(rows + [_row(k, "yes") for k in controls], {"items": items | controls})
    assert found["threshold"]["passes"] is True
    assert found["false_absence_overall"]["ci95"][1] <= 0.10


def test_wilson_interval() -> None:
    assert calibration.wilson(0, 0) == (0.0, 1.0)
    low, high = calibration.wilson(0, 30)
    assert low == 0.0 and 0.1 < high < 0.12  # zero errors in 30 still allows ~11%


async def test_cli_exports_from_the_database_and_scores(session: AsyncSession, settings: Settings,
                                                        tmp_path: Path) -> None:
    searched = await seed_lead(session)
    free = await seed_lead(session)
    control = await seed_lead(session)
    for lead, status in ((searched, WebsiteStatus.NO_SITE), (free, WebsiteStatus.NO_SITE),
                         (control, WebsiteStatus.VERIFIED_SITE)):
        await session.execute(update(BusinessLead).where(BusinessLead.id == lead.id).values(website_status=status))
    session.add(VerificationEvidence(lead_id=searched.id, kind="search_query", source="serper", outcome="ok"))
    await session.commit()
    lines: list[str] = []
    assert await run_cli(["audit-export", "--out", str(tmp_path), "--n", "10"], out=lines.append,
                         settings=settings) == 0
    mapping = json.loads((tmp_path / "mapping.private.json").read_text(encoding="utf-8"))
    by_lead = {item["lead_id"]: item["stratum"] for item in mapping["items"].values()}
    assert by_lead == {searched.id: "no_site_search", free.id: "no_site_free", control.id: "known_site"}
    with (tmp_path / "worksheet.csv").open(newline="", encoding="utf-8") as fh:
        rows = list(csv.DictReader(fh))
    for row in rows:
        row.update(_row(row["key"], "no"))
    with (tmp_path / "worksheet.csv").open("w", newline="", encoding="utf-8") as fh:
        writer = csv.DictWriter(fh, fieldnames=list(rows[0]))
        writer.writeheader()
        writer.writerows(rows)
    scored: list[str] = []
    assert await run_cli(["audit-score", "--worksheet", str(tmp_path / "worksheet.csv"),
                          "--mapping", str(tmp_path / "mapping.private.json")], out=scored.append) == 0
    report = json.loads(scored[0])
    assert report["labelers"] == ["operator_audit_v1"]
    stored = await session.get(SystemState, "calibration", populate_existing=True)  # read by the release gate
    assert stored is not None and stored.value["passes"] is False and len(stored.value["worksheet_sha256"]) == 64
    assert report["warning"].startswith("the labeler found fewer than 80%")  # the control was labelled "no"


def test_calibration_rejects_nonfinite_threshold_and_duplicate_lead_identity() -> None:
    items = _clean_absence(100)
    rows = [_row(key, "no") for key in items]
    assert calibration.score(rows, {"items": items}, max_false_absence=float("nan"))["status"] == "rejected"
    repeated = {**items, "duplicate": dict(next(iter(items.values())))}
    report = calibration.score(rows + [_row("duplicate", "no")], {"items": repeated})
    assert report["status"] == "rejected" and "duplicate lead identity" in str(report["errors"])
