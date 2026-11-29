"""One bounded Overpass query for six Ohio markets; no API key or raw lead logs.

Public Overpass is for small pilots, not production-scale dependency.
OpenStreetMap contributors, ODbL 1.0.
"""
from __future__ import annotations

import json
import time
from collections import defaultdict
from urllib.parse import urlencode
from urllib.request import Request, urlopen
from urllib.error import HTTPError, URLError

from lead_engine import normalize_name
from market_pipeline import MARKETS, discover
from osm_crosscheck import Evidence, WEBSITE_KEYS, split_values, summarize

ENDPOINT = "https://overpass.private.coffee/api/interpreter"
MAX_BYTES = 8 * 1024 * 1024

def build_query(markets=MARKETS):
    clauses = []
    for west, south, east, north in markets.values():
        bbox = f"{south},{west},{north},{east}"
        clauses.append(f'nwr["craft"~"^(plumber|electrician|plumbing|electrical)$"]["name"]({bbox});')
    return "[out:json][timeout:60][maxsize:67108864];(" + "".join(clauses) + ");out tags;"

def fetch():
    payload = urlencode({"data": build_query()}).encode()
    request = Request(ENDPOINT, data=payload, headers={
        "User-Agent": "AutonomousWebsiteSalesEngine/0.3 (one bounded Ohio pilot)",
        "Accept": "application/json",
        "Content-Type": "application/x-www-form-urlencoded",
    })
    try:
        with urlopen(request, timeout=80) as response:
            raw = response.read(MAX_BYTES + 1)
    except HTTPError as exc:
        raise RuntimeError(f"Overpass HTTP {exc.code}; stopped without retries") from None
    except (URLError, TimeoutError) as exc:
        raise RuntimeError(f"Overpass unavailable: {type(exc).__name__}; stopped") from None
    if len(raw) > MAX_BYTES:
        raise RuntimeError("Overpass response exceeds pilot limit")
    return json.loads(raw)

def index_data(data, wanted):
    if not isinstance(data, dict) or data.get("remark"):
        raise RuntimeError("Overpass returned incomplete/error response")
    elements = data.get("elements")
    timestamp = (data.get("osm3s") or {}).get("timestamp_osm_base")
    if not isinstance(elements, list) or not timestamp:
        raise RuntimeError("Overpass response lacks dataset timestamp or elements")
    index = defaultdict(list)
    seen = set()
    for item in elements:
        key = (item.get("type"), item.get("id"))
        if key in seen:
            continue
        seen.add(key)
        tags = item.get("tags") or {}
        name = tags.get("name", "")
        normalized = normalize_name(name)
        if normalized not in wanted or tags.get("disused") == "yes" or tags.get("abandoned") == "yes":
            continue
        sites = tuple(v for k in WEBSITE_KEYS for v in split_values(tags.get(k, "")))
        index[normalized].append(Evidence(
            name=name, city=tags.get("addr:city", ""),
            phone=tags.get("contact:phone", "") or tags.get("phone", ""),
            trade=tags.get("craft", ""), websites=sites,
            object_id=f"{key[0]}/{key[1]}",
        ))
    return index, len(seen), timestamp

def main():
    start = time.monotonic()
    candidates, discovery = discover(list(MARKETS), limit=250, target=100)
    data = fetch()
    index, count, timestamp = index_data(data, {normalize_name(c.name) for c in candidates})
    print(json.dumps({
        "discovery": discovery,
        "osm_query_requests": 1,
        "osm_data_timestamp": timestamp,
        "osm_trade_objects": count,
        "osm_crosscheck": summarize(candidates, index),
        "elapsed_seconds": round(time.monotonic() - start, 2),
        "attribution": "OpenStreetMap contributors (ODbL 1.0); Overpass private.coffee",
        "scope": "small pilot only; sparse craft tags are not proof of absence",
    }, indent=2))

if __name__ == "__main__":
    main()
