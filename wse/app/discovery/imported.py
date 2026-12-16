"""Businesses from a file: the legacy evidence engine's verified leads, brought into the campaign app.

The file carries only listing facts (name, address, phone, email, the website the listing gives, socials) and the
business's original Overture/OSM id, so the registry links it to the same business found by any later campaign. The
legacy verdict travels in ``provenance`` for reference only: every imported business is verified again by the
campaign pipeline, and the pitch wording follows that fresh check, never the old one.

* :func:`export_legacy` (on the PC that holds the legacy store, ``data/wse.sqlite3``): writes the JSON file.
* :class:`ImportFileAdapter` (discovery source ``import``): reads it from ``<data dir>/imports/`` when a campaign's
  limits name it (``{"sources": ["import"], "import_file": "ohio.json"}``) and returns the records of the campaign's
  profession inside its region. Nothing is fetched from the network.
"""

from __future__ import annotations

import json
import sqlite3
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from ... import config as engine_config
from ..settings import Settings
from .base import AdapterResult, DiscoveryRequest, RawBusiness, SourceUnavailable

NAME = "import"
FORMAT_VERSION = 1
IMPORT_DIR = "imports"
#: Legacy trade -> campaign-app profession key (trades with no profession here are left out).
TRADE_TO_PROFESSION = {
    "plumbing": "plumber", "electrical": "electrician", "hvac": "hvac", "roofing": "roofer",
    "auto_service": "auto_repair", "general_contractor": "general_contractor", "landscaping": "landscaper",
    "painting": "painter", "cleaning": "cleaner", "pest_control": "pest_control", "locksmith": "locksmith",
}

_LEGACY_QUERY = """
select b.source, b.source_id, b.name, b.category, b.trade, b.street, b.city, b.region, b.postcode, b.lat, b.lon,
       b.phone, b.email, b.listed_websites, b.listed_socials, b.operating_status, b.market,
       r.website_state, r.website, r.resolved_at
from opportunities o join businesses b on b.id = o.business_id join resolutions r on r.business_id = b.id
where o.qualified = 1 and o.verified = 1
order by b.source, b.source_id
"""


def _json_list(raw: Any) -> list[str]:
    try:
        value = json.loads(raw) if isinstance(raw, str) else raw
    except ValueError:
        return []
    return [str(v) for v in value if isinstance(v, str) and v.strip()] if isinstance(value, list) else []


def export_legacy(store: Path, out: Path, *, now: datetime | None = None) -> dict[str, Any]:
    """Write the legacy store's verified, qualified businesses to ``out``. Opens the store read-only."""
    if not store.is_file():
        raise FileNotFoundError(f"legacy store not found: {store}")
    con = sqlite3.connect(f"file:{store.as_posix()}?mode=ro", uri=True)
    try:
        rows = con.execute(_LEGACY_QUERY).fetchall()
    finally:
        con.close()
    records: list[dict[str, Any]] = []
    skipped: dict[str, int] = {}
    for (source, source_id, name, category, trade, street, city, region, postcode, lat, lon, phone, email,
         websites, socials, status, market, state, website, resolved_at) in rows:
        profession = TRADE_TO_PROFESSION.get(str(trade or ""))
        if profession is None:
            skipped[str(trade)] = skipped.get(str(trade), 0) + 1
            continue
        listed = _json_list(websites)
        records.append({
            "source": source, "source_id": source_id, "name": name, "category": category, "profession": profession,
            "street": street, "city": city, "region": region, "postcode": postcode, "country": "US",
            "lat": lat, "lon": lon, "phone": phone, "email": email or None,
            "website": listed[0] if listed else None, "socials": _json_list(socials), "operating_status": status,
            "legacy": {"market": market, "website_state": state, "website": website, "resolved_at": resolved_at},
        })
    payload = {"format": FORMAT_VERSION, "exported_at": (now or datetime.now(UTC)).isoformat(), "records": records}
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(payload, ensure_ascii=False, indent=1), encoding="utf-8")
    by_profession: dict[str, int] = {}
    for record in records:
        by_profession[record["profession"]] = by_profession.get(record["profession"], 0) + 1
    return {"records": len(records), "with_email": sum(1 for r in records if r["email"]),
            "by_profession": dict(sorted(by_profession.items())), "skipped_trades": skipped, "out": str(out)}


def import_path(name: str, data_dir: Path | None = None) -> Path:
    """``<data dir>/imports/<name>``: a plain ``.json`` file name only, so a campaign limit can never point the
    engine at another file."""
    if not name or name != Path(name).name or not name.endswith(".json") or name.startswith("."):
        raise ValueError("import_file must be a .json file name inside the data folder's imports/ directory")
    return Path(data_dir or engine_config.data_dir()) / IMPORT_DIR / name


def _float(value: Any) -> float | None:
    return float(value) if isinstance(value, (int, float)) and not isinstance(value, bool) else None


def _text(value: Any, size: int) -> str | None:
    return value.strip()[:size] or None if isinstance(value, str) else None


class ImportFileAdapter:
    """Discovery source ``import`` (see the module docstring). Free and offline."""

    name = NAME

    def __init__(self, data_dir: Path | None = None) -> None:
        self._data_dir = data_dir

    def enabled(self, settings: Settings) -> bool:
        return True

    async def discover(self, request: DiscoveryRequest) -> AdapterResult:
        raw_name = request.limits.get("import_file")
        if not isinstance(raw_name, str):
            raise SourceUnavailable("campaign limit import_file is not set")
        path = import_path(raw_name, self._data_dir)
        try:
            payload = json.loads(path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            raise SourceUnavailable(f"import file {raw_name} not found in {IMPORT_DIR}/") from None
        except ValueError:
            raise SourceUnavailable(f"import file {raw_name} is not valid JSON") from None
        if not isinstance(payload, dict) or payload.get("format") != FORMAT_VERSION:
            raise SourceUnavailable(f"import file {raw_name} has an unknown format")
        min_lon, min_lat, max_lon, max_lat = request.bbox
        result = AdapterResult(source=NAME)
        for record in payload.get("records") or []:
            if not isinstance(record, dict) or record.get("profession") != request.profession.profession:
                continue
            lat, lon = _float(record.get("lat")), _float(record.get("lon"))
            if lat is None or lon is None or not (min_lat <= lat <= max_lat and min_lon <= lon <= max_lon):
                result.skipped["outside_region"] += 1
                continue
            name, source, source_id = (_text(record.get(k), 300) for k in ("name", "source", "source_id"))
            if not name or not source or not source_id:
                result.skipped["incomplete"] += 1
                continue
            socials = record.get("socials")
            result.businesses.append(RawBusiness(
                source=source[:32], source_id=source_id[:255], name=name, category=_text(record.get("category"), 200),
                street=_text(record.get("street"), 300), city=_text(record.get("city"), 200),
                region=_text(record.get("region"), 200), postcode=_text(record.get("postcode"), 32),
                country=_text(record.get("country"), 8), lat=lat, lon=lon, phone=_text(record.get("phone"), 64),
                email=_text(record.get("email"), 320), website=_text(record.get("website"), 2048),
                socials=tuple(s for s in socials if isinstance(s, str))[:20] if isinstance(socials, list) else (),
                operating_status=_text(record.get("operating_status"), 32),
                provenance={"import_file": raw_name, "legacy": record.get("legacy") or {}}))
        result.notes["file"] = raw_name
        return result


__all__ = ["FORMAT_VERSION", "IMPORT_DIR", "NAME", "TRADE_TO_PROFESSION", "ImportFileAdapter", "export_legacy",
           "import_path"]
