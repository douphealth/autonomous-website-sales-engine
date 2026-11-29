"""Overture Places: local private snapshot + ingestion into the business store.

The snapshot keeps every home-service listing (with *and* without websites):
listed websites are the ground truth for discovery benchmarks and the input
for poor-quality-website opportunities. Overture data: CDLA Permissive 2.0 /
ODbL per source; see https://docs.overturemaps.org/attribution/.
"""
from __future__ import annotations

import gzip
import json
import struct
import time
from collections import Counter
from pathlib import Path
from typing import Iterable, Iterator

from .. import config
from ..privacy import private_dir
from ..store import Store, now_iso
from ..text import email_domain, fold, host_of, is_free_mail, is_social, name_key, phone_key

COLUMNS = ["id", "geometry", "names", "brand", "taxonomy", "basic_category", "websites", "socials",
           "emails", "phones", "addresses", "confidence", "operating_status", "sources"]


def trade_of(row: dict) -> tuple[str, str] | None:
    taxonomy = row.get("taxonomy") or {}
    primary = taxonomy.get("primary") or row.get("basic_category") or ""
    if primary in config.CATEGORY_TO_TRADE:
        return config.CATEGORY_TO_TRADE[primary], primary
    for alt in taxonomy.get("alternates") or []:
        if alt in config.CATEGORY_TO_TRADE:
            return config.CATEGORY_TO_TRADE[alt], alt
    return None


def point(wkb: bytes | None) -> tuple[float | None, float | None]:
    if not wkb or len(wkb) < 21:
        return None, None
    order = "<" if wkb[0] == 1 else ">"
    kind = struct.unpack(order + "I", wkb[1:5])[0]
    if kind % 1000 != 1:
        return None, None
    lon, lat = struct.unpack(order + "dd", wkb[5:21])
    return lat, lon


def snapshot_path(release: str = config.OVERTURE_RELEASE) -> Path:
    return config.data_dir() / "raw" / "overture" / release


def live_rows(bbox, release: str) -> Iterator[dict]:
    from overturemaps.core import record_batch_reader

    reader = record_batch_reader("place", bbox=bbox, release=release, stac=True,
                                 connect_timeout=15, request_timeout=90)
    if reader is None:
        raise RuntimeError("Overture did not return a reader")
    with reader:
        names = set(reader.schema.names)
        missing = set(COLUMNS) - names
        if missing:
            raise RuntimeError("Overture schema mismatch: " + ", ".join(sorted(missing)))
        for batch in reader:
            yield from batch.select(COLUMNS).to_pylist()


def build_snapshot(markets: Iterable[str] | None = None, release: str = config.OVERTURE_RELEASE,
                   reader=live_rows, store: Store | None = None) -> dict:
    """Stream each market once and keep only trade-classified rows, gzip JSONL per market."""
    out_dir = private_dir(snapshot_path(release))
    summary: dict = {"release": release, "markets": {}}
    for market in markets or config.MARKETS:
        start = time.monotonic()
        scanned = kept = 0
        tmp = out_dir / f"{market}.jsonl.gz.tmp"
        try:
            with gzip.open(tmp, "wt", encoding="utf-8") as stream:
                for row in reader(config.MARKETS[market], release):
                    scanned += 1
                    if trade_of(row) is None:
                        continue
                    lat, lon = point(row.pop("geometry", None))
                    row["_lat"], row["_lon"] = lat, lon
                    stream.write(json.dumps(row, default=str, separators=(",", ":")) + "\n")
                    kept += 1
            if not scanned:
                raise RuntimeError(f"Zero source rows for {market}; keeping previous snapshot")
            tmp.replace(out_dir / f"{market}.jsonl.gz")  # atomic swap; old snapshot survives failures
        finally:
            tmp.unlink(missing_ok=True)
        elapsed = round(time.monotonic() - start, 2)
        summary["markets"][market] = {"scanned": scanned, "kept": kept, "seconds": elapsed}
        if store is not None:
            store.record_call("overture", "scan_market", "ok", latency_ms=int(elapsed * 1000))
    (out_dir / "_manifest.json").write_text(json.dumps({**summary, "created_at": now_iso()}, indent=2),
                                            encoding="utf-8")
    return summary


def snapshot_rows(release: str = config.OVERTURE_RELEASE) -> Iterator[tuple[str, dict]]:
    base = snapshot_path(release)
    files = sorted(base.glob("*.jsonl.gz"))
    if not files:
        raise FileNotFoundError(f"No Overture snapshot at {base}; run `python -m wse snapshot` first")
    for path in files:
        market = path.name.split(".")[0]
        with gzip.open(path, "rt", encoding="utf-8") as stream:
            for line in stream:
                yield market, json.loads(line)


def to_business(row: dict, market: str, release: str, region: str = "OH") -> tuple[dict | None, str]:
    trade = trade_of(row)
    if not trade:
        return None, "other_trade"
    name = ((row.get("names") or {}).get("primary") or "").strip()
    if not name or not name_key(name) or not row.get("id"):
        return None, "missing_identity"
    address = next((a for a in row.get("addresses") or [] if a and a.get("country") == "US"
                    and a.get("region") in (region, "US-" + region)), None)
    if not address:
        return None, "outside_region"
    websites = [w.strip() for w in row.get("websites") or [] if isinstance(w, str) and w.strip()]
    socials = [s.strip() for s in row.get("socials") or [] if isinstance(s, str) and s.strip()]
    # Social links sometimes appear in the websites field; keep them apart.
    socials += [w for w in websites if is_social(host_of(w))]
    websites = [w for w in websites if not is_social(host_of(w))]
    phones = [p for p in row.get("phones") or [] if isinstance(p, str)]
    emails = [e.strip() for e in row.get("emails") or [] if isinstance(e, str) and "@" in e]
    phone = phones[0] if phones else ""
    email = emails[0] if emails else ""
    edomain = email_domain(email)
    brand = (((row.get("brand") or {}).get("names") or {}).get("primary") or "")
    city = (address.get("locality") or "").strip()
    ts = now_iso()
    return {
        "id": "ovt:" + str(row["id"]), "source": "overture", "source_id": str(row["id"]), "release": release,
        "name": name, "name_key": name_key(name), "brand": brand or None, "trade": trade[0], "category": trade[1],
        "market": market, "street": (address.get("freeform") or "").strip() or None, "city": city,
        "city_key": name_key(city), "region": region, "postcode": (address.get("postcode") or "")[:10] or None,
        "lat": row.get("_lat"), "lon": row.get("_lon"), "phone": phone or None, "phone_key": phone_key(phone) or None,
        "email": email or None, "email_domain": (edomain if edomain and not is_free_mail(edomain) else None),
        "listed_websites": json.dumps(sorted(set(websites))), "listed_socials": json.dumps(sorted(set(socials))),
        "confidence": row.get("confidence"), "operating_status": row.get("operating_status") or "unknown",
        "provenance": json.dumps(row.get("sources") or [], sort_keys=True, default=str),
        "first_seen": ts, "last_seen": ts,
    }, "ok"


FIELDS = ["id", "source", "source_id", "release", "name", "name_key", "brand", "trade", "category", "market",
          "street", "city", "city_key", "region", "postcode", "lat", "lon", "phone", "phone_key", "email",
          "email_domain", "listed_websites", "listed_socials", "confidence", "operating_status", "provenance",
          "first_seen", "last_seen"]


def ingest(store: Store, release: str = config.OVERTURE_RELEASE, rows=None) -> dict:
    counts: Counter = Counter()
    placeholders = ",".join("?" for _ in FIELDS)
    updates = ",".join(f"{f}=excluded.{f}" for f in FIELDS if f not in ("id", "first_seen"))
    with store.tx() as db:
        for market, row in rows if rows is not None else snapshot_rows(release):
            counts["rows"] += 1
            biz, reason = to_business(row, market, release)
            counts[reason] += 1
            if not biz:
                continue
            db.execute(f"INSERT INTO businesses({','.join(FIELDS)}) VALUES({placeholders}) "
                       f"ON CONFLICT(id) DO UPDATE SET {updates.replace('market=excluded.market,', '')}",
                       [biz[f] for f in FIELDS])
    counts["businesses"] = store.one("SELECT COUNT(*) FROM businesses")[0]
    store.log("ingest", "overture_ingested", release, dict(counts))
    return dict(counts)


def assign_clusters(store: Store) -> dict:
    """Entity resolution: union listings sharing a phone, or the same normalized
    name in the same city, or the same non-free email domain."""
    rows = store.q("SELECT id,name_key,city_key,phone_key,email_domain FROM businesses")
    parent = {r["id"]: r["id"] for r in rows}

    def find(x: str) -> str:
        while parent[x] != x:
            parent[x] = parent[parent[x]]
            x = parent[x]
        return x

    def union(a: str, b: str) -> None:
        ra, rb = find(a), find(b)
        if ra != rb:
            parent[max(ra, rb)] = min(ra, rb)

    groups: dict[tuple, list[str]] = {}
    for r in rows:
        if r["phone_key"]:
            groups.setdefault(("p", r["phone_key"]), []).append(r["id"])
        if r["name_key"] and r["city_key"]:
            groups.setdefault(("n", r["name_key"], r["city_key"]), []).append(r["id"])
        if r["email_domain"]:
            groups.setdefault(("e", r["email_domain"]), []).append(r["id"])
    oversized = 0
    for key, members in groups.items():
        if len(members) > 25:  # call centers / shared answering numbers: do not merge
            oversized += 1
            continue
        for other in members[1:]:
            union(members[0], other)
    with store.tx() as db:
        db.executemany("UPDATE businesses SET cluster_id=? WHERE id=?", [(find(i), i) for i in parent])
    sizes = Counter(Counter(find(i) for i in parent).values())
    return {"listings": len(parent), "clusters": sum(sizes.values()), "oversized_keys_skipped": oversized,
            "cluster_size_histogram": dict(sorted(sizes.items()))}


def market_stats(store: Store) -> dict:
    out = {}
    for r in store.q("""SELECT trade, COUNT(*) n, SUM(listed_websites!='[]') web FROM businesses GROUP BY trade ORDER BY n DESC"""):
        out[r["trade"]] = {"listings": r["n"], "with_listed_website": r["web"]}
    return out


__all__ = ["build_snapshot", "ingest", "assign_clusters", "snapshot_rows", "to_business", "trade_of", "fold"]
