"""Discover candidate businesses from Overture Places v2 without exposing lead data."""
from __future__ import annotations

import argparse
import csv
import json
import math
import os
import re
import time
from collections import Counter
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any, Iterable, Iterator

RELEASE = "2026-11-18.0"
BBOX = (-83.25, 39.80, -82.75, 40.20)
REQUIRED = {"id", "names", "taxonomy", "basic_category", "websites",
            "confidence", "operating_status", "phones", "emails", "addresses", "sources"}
TRADE_TOKENS = {
    "plumbing": {"plumber", "plumbers", "plumbing"},
    "electrical": {"electrician", "electricians", "electrical"},
}

@dataclass(frozen=True, slots=True)
class Candidate:
    id: str
    name: str
    trade: str
    status: str
    confidence: float
    city: str
    region: str
    phone: str
    email: str
    category: str
    provenance: str
    release: str
    website_evidence: str = "not_listed_in_overture"
    review_status: str = "independent_verification_required"

def strings(value: Any) -> list[str]:
    if isinstance(value, str):
        value = [value]
    return [x.strip() for x in (value or []) if isinstance(x, str) and x.strip()]

def classify(row: dict) -> str | None:
    taxonomy = row.get("taxonomy") or {}
    labels = strings(taxonomy.get("primary")) + strings(taxonomy.get("hierarchy"))
    labels += strings(taxonomy.get("alternates")) + strings(row.get("basic_category"))
    # Token matching is deliberately a candidate heuristic; not a verified trade license.
    tokens = set(re.split(r"[^a-z]+", " ".join(labels).lower()))
    matches = [trade for trade, words in TRADE_TOKENS.items() if words & tokens]
    return "+".join(matches) if matches else None

def normalize_name(value: str) -> str:
    return "".join(c for c in value.casefold() if c.isalnum())

def contact_key(item: Candidate) -> tuple[str, str]:
    phone = re.sub(r"\D", "", item.phone)
    if len(phone) == 11 and phone.startswith("1"):
        phone = phone[1:]
    return normalize_name(item.name), phone or item.email.casefold()

def assess(row: dict, minimum: float, release: str, region: str) -> tuple[Candidate | None, str]:
    trade = classify(row)
    if not trade:
        return None, "other_trade"
    if "websites" not in row:
        raise ValueError("Missing websites column")
    if strings(row["websites"]):
        return None, "website_listed"
    status = row.get("operating_status") or "unknown"
    if status not in {"open", "unknown"}:
        return None, "closed_or_unrecognized_status"
    confidence = row.get("confidence")
    if not isinstance(confidence, (int, float)) or not math.isfinite(confidence) or not minimum <= confidence <= 1:
        return None, "low_or_missing_confidence"
    name = (row.get("names") or {}).get("primary")
    if not isinstance(name, str) or not normalize_name(name) or not row.get("id"):
        return None, "missing_identity"
    phones, emails = strings(row.get("phones")), strings(row.get("emails"))
    if not (phones or emails):
        return None, "missing_contact"
    address = next((a for a in row.get("addresses") or [] if a and a.get("country") == "US"
                    and a.get("region") in {region, "US-" + region}), None)
    if not address:
        return None, "unconfirmed_region"
    provenance = json.dumps(row.get("sources") or [], sort_keys=True, default=str, separators=(",", ":"))
    return Candidate(
        id=str(row["id"]), name=name, trade=trade, status=status, confidence=float(confidence),
        city=address.get("locality") or "", region=address.get("region") or "",
        phone=phones[0] if phones else "", email=emails[0] if emails else "",
        category=(row.get("taxonomy") or {}).get("primary") or row.get("basic_category") or "",
        provenance=provenance, release=release,
    ), "candidate"

def rank(item: Candidate) -> tuple:
    return item.status != "open", -item.confidence, item.id, item.name, item.phone, item.email

def select(rows: Iterable[dict], *, minimum: float = 0.75, limit: int = 100,
           release: str = RELEASE, region: str = "OH") -> tuple[list[Candidate], dict]:
    if not 0 <= minimum <= 1 or not 1 <= limit <= 1000:
        raise ValueError("Invalid threshold or limit")
    counts: Counter = Counter()
    best_by_id: dict[str, Candidate] = {}
    website_ids: set[str] = set()
    website_contacts: set[tuple[str, str]] = set()
    for row in rows:
        counts["scanned"] += 1
        item, reason = assess(row, minimum, release, region)
        counts[reason] += 1
        if reason == "website_listed":
            if row.get("id"):
                website_ids.add(str(row["id"]))
            positive, _ = assess({**row, "websites": []}, minimum, release, region)
            if positive:
                website_contacts.add(contact_key(positive))
        if item:
            existing = best_by_id.get(item.id)
            if existing is not None:
                counts["duplicate_id"] += 1
            if existing is None or rank(item) < rank(existing):
                best_by_id[item.id] = item
    seen_contacts = set()
    selected = []
    for item in sorted(best_by_id.values(), key=rank):
        key = contact_key(item)
        if item.id in website_ids or key in website_contacts:
            counts["conflicting_website_record"] += 1
            continue
        if key in seen_contacts:
            counts["duplicate_contact"] += 1
            continue
        seen_contacts.add(key)
        if len(selected) < limit:
            selected.append(item)
    counts["unique_candidates"] = len(seen_contacts)
    counts["selected"] = len(selected)
    counts["independently_verified"] = 0
    for item in selected:
        counts["selected_" + item.trade] += 1
    return selected, dict(sorted(counts.items()))

def live_rows(bbox: tuple[float, ...], release: str) -> Iterator[dict]:
    from overturemaps.core import record_batch_reader

    # STAC prunes files by spatial intersection; Arrow streams batches.
    reader = record_batch_reader("place", bbox=bbox, release=release, stac=True,
                                 connect_timeout=15, request_timeout=60)
    if reader is None:
        raise RuntimeError("Overture did not return a reader")
    with reader:
        missing = REQUIRED - set(reader.schema.names)
        if missing:
            raise RuntimeError("Schema mismatch: " + ", ".join(sorted(missing)))
        columns = sorted(REQUIRED)
        for batch in reader:
            yield from batch.select(columns).to_pylist()

def safe_cell(value: Any) -> Any:
    if isinstance(value, str) and value.lstrip().startswith(("=", "+", "-", "@", "\t", "\r")):
        return "'" + value
    return value

def export_private(path: Path, records: list[Candidate]) -> None:
    if os.environ.get("GITHUB_ACTIONS") == "true":
        raise RuntimeError("Raw lead export disabled in GitHub Actions")
    path.parent.mkdir(parents=True, exist_ok=True)
    # Exclusive creation prevents overwriting a prior run.
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8", newline="") as stream:
        writer = csv.DictWriter(stream, fieldnames=list(Candidate.__dataclass_fields__))
        writer.writeheader()
        for record in records:
            writer.writerow({k: safe_cell(v) for k, v in asdict(record).items()})

def parse_bbox(value: str) -> tuple[float, ...]:
    try:
        w, s, e, n = map(float, value.split(","))
    except ValueError as exc:
        raise argparse.ArgumentTypeError("Use west,south,east,north") from exc
    if not (-180 <= w < e <= 180 and -90 <= s < n <= 90) or (e-w)*(n-s) > 1:
        raise argparse.ArgumentTypeError("Invalid or oversized pilot bounding box")
    return w, s, e, n

def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--release", default=RELEASE)
    parser.add_argument("--bbox", type=parse_bbox, default=BBOX)
    parser.add_argument("--region", default="OH")
    parser.add_argument("--min-confidence", type=float, default=0.75)
    parser.add_argument("--limit", type=int, default=100)
    parser.add_argument("--output", type=Path, help="Local private CSV, never in CI")
    args = parser.parse_args()
    if not re.fullmatch(r"\d{4}-\d{2}-\d{2}\.\d+", args.release):
        parser.error("Use a dated Overture release")
    if not re.fullmatch(r"[A-Z]{2}", args.region):
        parser.error("Use a two-letter US region")
    if not 0 <= args.min_confidence <= 1 or not 1 <= args.limit <= 1000:
        parser.error("Invalid threshold or limit")
    if args.output and os.environ.get("GITHUB_ACTIONS") == "true":
        parser.error("Raw export is disabled in CI")
    start = time.monotonic()
    records, counts = select(live_rows(args.bbox, args.release), minimum=args.min_confidence,
                             limit=args.limit, release=args.release, region=args.region)
    if not counts.get("scanned"):
        raise RuntimeError("Zero source records; no valid live test")
    if args.output:
        export_private(args.output, records)
    print(json.dumps({"release": args.release, "bbox": args.bbox, "region": args.region,
                      "threshold": args.min_confidence, "target": args.limit, "counts": counts,
                      "target_met": len(records) >= args.limit,
                      "elapsed_seconds": round(time.monotonic()-start, 2)}, indent=2))

if __name__ == "__main__":
    main()
