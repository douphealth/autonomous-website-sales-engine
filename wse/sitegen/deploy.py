"""Export preview sites for private (unlisted) hosting.

Previews are rebuilt with the real base URL so canonical links and JSON-LD are
correct, then written to ``data/deploy/<root>/<token>/``. Each preview is
noindex + robots-disallowed and reachable only through its unguessable token.
"Unlisted" is not access control: put the host behind an access policy (e.g.
Cloudflare Access) if previews must be strictly private.

Upload is a separate, explicit step (``--upload``) that shells out to
``npx wrangler pages deploy`` with credentials from the environment
(CLOUDFLARE_API_TOKEN, CLOUDFLARE_ACCOUNT_ID) and a configured project name.
"""
from __future__ import annotations

import os
import shutil
import subprocess
from pathlib import Path

from .. import config
from ..privacy import private_dir
from ..store import Store, now_iso
from . import qa
from .build import write_site
from .content import facts_from_business
from .render import render_site


def demo_base_url() -> str:
    url = os.environ.get("WSE_DEMO_BASE_URL") or config.settings().get("deploy", {}).get("demo_base_url", "")
    if not url.startswith("https://") or url.startswith("https://preview.invalid"):
        raise RuntimeError("Set deploy.demo_base_url (https://...) in data/settings.json or WSE_DEMO_BASE_URL")
    return url.rstrip("/") + "/"


def export_demos(store: Store, out_root: Path | None = None) -> dict:
    base = demo_base_url()
    root = private_dir(out_root or config.data_dir() / "deploy" / "previews")
    rows = store.q("""SELECT s.business_id, s.demo_token FROM sites s WHERE s.status='qa_passed'
                      AND s.version=(SELECT MAX(version) FROM sites x WHERE x.business_id=s.business_id)""")
    out = {"exported": 0, "qa_failed": 0, "root": str(root)}
    keep = set()
    for r in rows:
        b = dict(store.one("SELECT * FROM businesses WHERE id=?", (r["business_id"],)))
        facts = facts_from_business(b)
        url = base + r["demo_token"] + "/"
        files = render_site(facts, demo=True, base_url=url)
        if not qa.static_checks(files, facts, base_url=url, demo=True)["passed"]:
            out["qa_failed"] += 1
            continue
        write_site(files, root / r["demo_token"])
        keep.add(r["demo_token"])
        out["exported"] += 1
    for stale in root.iterdir():
        if stale.is_dir() and stale.name not in keep:
            shutil.rmtree(stale)   # withdrawn / suppressed previews are removed from the export
    (root / "robots.txt").write_text("User-agent: *\nDisallow: /\n", encoding="utf-8")
    (root / "index.html").write_text('<!doctype html><meta name="robots" content="noindex"><title>Not found</title>',
                                     encoding="utf-8")
    store.log("deploy", "demos_exported", None, {"count": out["exported"], "at": now_iso()})
    return out


def upload_cloudflare(root: Path, project: str) -> dict:
    if not (os.environ.get("CLOUDFLARE_API_TOKEN") and os.environ.get("CLOUDFLARE_ACCOUNT_ID")):
        raise RuntimeError("CLOUDFLARE_API_TOKEN and CLOUDFLARE_ACCOUNT_ID are required for upload")
    npx = shutil.which("npx") or shutil.which("npx.cmd")
    if not npx:
        raise RuntimeError("npx not found")
    result = subprocess.run([npx, "--yes", "wrangler@4", "pages", "deploy", str(root), "--project-name", project],
                            capture_output=True, text=True, timeout=600)
    return {"returncode": result.returncode, "tail": result.stdout[-400:] + result.stderr[-400:]}
