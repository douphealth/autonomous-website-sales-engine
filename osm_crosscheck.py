"""Free Ohio OSM cross-check; no contact details or URLs emitted in CI.

OSM is an independent dataset from Overture Places, but a missing OSM match
never proves website absence. OSM data: copyright OpenStreetMap contributors,
ODbL 1.0, https://www.openstreetmap.org/copyright.
"""
from __future__ import annotations

import argparse
import json
import time
from collections import Counter, defaultdict
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import urlsplit

from lead_engine import Candidate, normalize_name
from market_pipeline import MARKETS, discover
from website_review import phone_digits, host_matches, DIRECTORY_HOSTS

WEBSITE_KEYS = ("website", "contact:website")
TRADE_TAGS = {"plumbing": {"plumber", "plumbing"}, "electrical": {"electrician", "electrical"}}

@dataclass(frozen=True)
class Evidence:
    name: str
    city: str
    phone: str
    trade: str
    websites: tuple[str, ...]
    object_id: str

def split_values(raw: str) -> tuple[str, ...]:
    return tuple(part.strip() for part in raw.split(";") if part.strip())

def web_hosts(websites: tuple[str, ...]) -> set[str]:
    hosts = set()
    for value in websites:
        try:
            u = urlsplit(value if "://" in value else "https://" + value)
            host = (u.hostname or "").lower().removeprefix("www.").rstrip(".")
            if (u.scheme in {"http", "https"} and not u.username and not u.password
                    and "." in host and not any(c.isspace() for c in host)):
                hosts.add(host)
        except ValueError:
            continue
    return hosts

def corroborates(lead: Candidate, evidence: Evidence) -> bool:
    if normalize_name(lead.name) != normalize_name(evidence.name):
        return False
    candidate_phone, evidence_phone = phone_digits(lead.phone), phone_digits(evidence.phone)
    if candidate_phone and evidence_phone:
        return candidate_phone == evidence_phone
    return bool(lead.city and evidence.city and
                normalize_name(lead.city) == normalize_name(evidence.city) and
                any(evidence.trade in TRADE_TAGS.get(t, set()) for t in lead.trade.split("+")))

def classify(lead: Candidate, evidence: list[Evidence]) -> str:
    matched = [e for e in evidence if corroborates(lead, e)]
    if not matched:
        return "unresolved_identity" if evidence else "not_listed_in_osm"
    hosts = set().union(*(web_hosts(e.websites) for e in matched))
    external = {host for host in hosts if not any(host_matches(host, d) for d in DIRECTORY_HOSTS)}
    if len(external) > 1:
        return "conflicting_website_hints"
    if external:
        return "website_hint_found"
    if hosts:
        return "directory_or_social_hint"
    return "identity_match_no_website_tag"

def scan_osm(path: Path, wanted_names: set[str]) -> dict[str, list[Evidence]]:
    import osmium
    index: dict[str, list[Evidence]] = defaultdict(list)

    class Handler(osmium.SimpleHandler):
        def record(self, obj, kind):
            tags = obj.tags
            name = tags.get("name", "")
            key = normalize_name(name)
            if key not in wanted_names:
                return
            if tags.get("disused") == "yes" or tags.get("abandoned") == "yes":
                return
            websites = tuple(v for k in WEBSITE_KEYS for v in split_values(tags.get(k, "")))
            index[key].append(Evidence(
                name=name, city=tags.get("addr:city", ""),
                phone=tags.get("contact:phone", "") or tags.get("phone", ""),
                trade=tags.get("craft", ""), websites=websites,
                object_id=f"{kind}/{obj.id}",
            ))

        def node(self, obj):
            self.record(obj, "node")

        def way(self, obj):
            self.record(obj, "way")

        def relation(self, obj):
            self.record(obj, "relation")

    Handler().apply_file(path, locations=False)
    return index

def summarize(candidates: list[Candidate], index: dict[str, list[Evidence]]) -> dict:
    counts = Counter(classify(lead, index.get(normalize_name(lead.name), [])) for lead in candidates)
    return {"input": len(candidates), "outcomes": dict(sorted(counts.items())),
            "verified_no_website": 0,
            "note": "Website hints require independent first-party confirmation; no tag is not proof of absence."}

def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--osm", required=True, type=Path)
    p.add_argument("--markets", nargs="+", choices=MARKETS, default=list(MARKETS))
    args = p.parse_args()
    if not args.osm.is_file() or not args.osm.stat().st_size:
        p.error("Nonempty local OSM PBF required")
    start = time.monotonic()
    candidates, discovery = discover(args.markets, limit=250, target=100)
    index = scan_osm(args.osm, {normalize_name(c.name) for c in candidates})
    report = summarize(candidates, index)
    print(json.dumps({"discovery": discovery, "osm_crosscheck": report,
                      "osm_file_bytes": args.osm.stat().st_size,
                      "elapsed_seconds": round(time.monotonic()-start, 2),
                      "attribution": "OpenStreetMap contributors (ODbL 1.0), via Geofabrik"}, indent=2))

if __name__ == "__main__":
    main()
