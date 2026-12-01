"""Build, QA and register preview sites for top qualified opportunities."""
from __future__ import annotations

import hashlib
import json
import secrets
import shutil
from pathlib import Path

from .. import config
from ..privacy import private_dir
from ..store import Store, now_iso
from . import qa
from .content import SiteFacts, facts_from_business
from .render import render_site

DEMO_BASE = "https://preview.invalid/"  # replaced by the deploy target's real URL at deploy time


def sites_dir() -> Path:
    return config.data_dir() / "sites"


def write_site(files: dict[str, str], out: Path) -> str:
    if out.exists():
        shutil.rmtree(out)
    out.mkdir(parents=True)
    digest = hashlib.sha256()
    for rel, content in sorted(files.items()):
        target = out / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(content, encoding="utf-8", newline="\n")
        digest.update(rel.encode() + b"\0" + content.encode())
    return digest.hexdigest()


def build_one(store: Store, business: dict, *, demo: bool = True, lighthouse: bool = False,
              base_url: str | None = None, out_root: Path | None = None) -> dict:
    facts: SiteFacts = facts_from_business(business)
    if len(facts.phone_digits) != 10:
        return {"status": "skipped", "reason": "no verified phone"}
    prev = store.one("SELECT MAX(version) v, MAX(demo_token) t FROM sites WHERE business_id=?", (business["id"],))
    version = (prev["v"] or 0) + 1
    token = (prev["t"] if prev and prev["t"] else secrets.token_urlsafe(18))
    base = base_url or (DEMO_BASE + token + "/")
    files = render_site(facts, demo=demo, base_url=base)
    checks = qa.static_checks(files, facts, base_url=base, demo=demo)
    root = private_dir(out_root or sites_dir()) / (token if demo else f"{token}-final")
    content_hash = write_site(files, root)
    result = {"static": checks}
    if lighthouse:
        shots = root.parent / f"{root.name}-shots"
        result["screenshots"] = qa.screenshots(root, shots)
        result["lighthouse"] = qa.lighthouse(root, screenshot_to=shots / "mobile.jpg")
    passed = checks["passed"] and all(result.get(k, {}).get("status") in (None, "passed", "ok", "skipped", "baseline_created")
                                      for k in ("lighthouse", "screenshots"))
    status = "qa_passed" if passed else "qa_failed"
    with store.tx() as db:
        db.execute("INSERT INTO sites VALUES(?,?,?,?,?,?,?,?)",
                   (business["id"], version, str(root), content_hash, json.dumps(result), status, now_iso(), token))
    store.log("sitegen", "site_built", business["id"], {"version": version, "status": status,
                                                        "errors": checks["error_count"]})
    return {"status": status, "version": version, "pages": checks["pages"], "errors": checks["errors"][:5],
            "lighthouse": result.get("lighthouse", {}).get("scores")}


def build_top(store: Store, limit: int = 10, lighthouse: bool = False) -> dict:
    rows = store.q("""SELECT b.* FROM opportunities o JOIN businesses b ON b.id=o.business_id
                      WHERE o.qualified=1 ORDER BY o.verified DESC, o.tier='A' DESC, o.expected_value_usd DESC LIMIT ?""", (limit,))
    out = {"built": 0, "qa_passed": 0, "qa_failed": 0, "skipped": 0, "lighthouse": []}
    for r in rows:
        res = build_one(store, dict(r), lighthouse=lighthouse)
        out["built"] += res["status"] != "skipped"
        out[res["status"] if res["status"] in out else "skipped"] += 1
        if res.get("lighthouse"):
            out["lighthouse"].append(res["lighthouse"])
        if res["status"] == "qa_failed":
            out.setdefault("sample_errors", res["errors"])
    with store.tx() as db:
        db.execute("""UPDATE crm SET stage='site_built', updated_at=? WHERE business_id IN
                      (SELECT business_id FROM sites WHERE status='qa_passed') AND stage IN ('qualified','new')""", (now_iso(),))
    return out
