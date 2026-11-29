"""Multi-market discovery with a global deduplication pass and aggregate-only CI."""
from __future__ import annotations

import argparse
import json
import time
from pathlib import Path
from typing import Callable, Iterable

from lead_engine import RELEASE, export_private, live_rows, select

# Approximate metro bounding boxes, not municipal boundaries.
MARKETS = {
    "columbus": (-83.25, 39.80, -82.75, 40.20),
    "cleveland": (-82.10, 41.25, -81.30, 41.67),
    "cincinnati": (-84.85, 39.00, -84.20, 39.40),
    "dayton": (-84.45, 39.55, -83.95, 39.95),
    "toledo": (-84.00, 41.45, -83.30, 41.85),
    "akron_canton": (-81.85, 40.65, -81.10, 41.25),
}

def discover(
    markets: list[str], *, reader: Callable[..., Iterable[dict]] = live_rows,
    limit: int = 250, target: int = 100, minimum: float = 0.75,
):
    if not markets or len(set(markets)) != len(markets):
        raise ValueError("Markets must be nonempty and unique")
    if not 1 <= target <= limit <= 1000:
        raise ValueError("Require 1 <= target <= limit <= 1000")
    per_market: dict[str, int] = {}

    def rows():
        for name in markets:
            count = 0
            for row in reader(MARKETS[name], RELEASE):
                count += 1
                yield row
            if not count:
                raise RuntimeError(f"No source records for {name}; aborting incomplete scan")
            per_market[name] = count

    start = time.monotonic()
    candidates, counts = select(rows(), minimum=minimum, limit=limit)
    return candidates, {
        "release": RELEASE,
        "market_source_rows": per_market,
        "minimum_source_confidence": minimum,
        "candidate_pool_limit": limit,
        "candidate_target": target,
        "candidate_target_met": len(candidates) >= target,
        "counts": counts,
        "verified_no_website": 0,
        "verification_status": "independent review required",
        "elapsed_seconds": round(time.monotonic() - start, 2),
    }

def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--markets", nargs="+", choices=MARKETS, default=list(MARKETS))
    p.add_argument("--limit", type=int, default=250)
    p.add_argument("--target", type=int, default=100)
    p.add_argument("--minimum", type=float, default=0.75)
    p.add_argument("--output", type=Path)
    args = p.parse_args()
    candidates, summary = discover(args.markets, limit=args.limit,
                                   target=args.target, minimum=args.minimum)
    if args.output:
        export_private(args.output, candidates)
    print(json.dumps(summary, indent=2))

if __name__ == "__main__":
    main()
