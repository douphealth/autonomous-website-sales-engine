"""Delivery and onboarding for paid orders: final (indexable) site build, QA
gate, private package with hand-off and onboarding checklist."""
from __future__ import annotations

import zipfile
from pathlib import Path

from .. import config
from ..privacy import private_dir
from ..sitegen import build as sitebuild
from ..store import Store, now_iso

ONBOARDING = """# Website hand-off: {name}

Order: {order}  Offer: {offer}  Built: {built}

## Before publishing (owner must confirm)
- [ ] Business name, phone and service area are correct
- [ ] Service list: remove anything you do not offer, add what is missing
- [ ] Contact form destination email
- [ ] Optional: your own photos (we never use stock or invented imagery)
- [ ] Optional: hours, license numbers or reviews, *only* if you provide them

## Going live
1. Choose a domain (or use your existing one).
2. Host the `site/` folder on any static host (Cloudflare Pages, Netlify, GitHub Pages, S3).
3. Point DNS: CNAME `www` to the host; apex via ALIAS/ANAME or the host's A records.
4. Replace `{base}` in canonical/sitemap if your final domain differs (rerun delivery with --base-url).
5. Submit the sitemap in Google Search Console and create/claim your Google Business Profile.

## Recurring care plan (if purchased)
Monthly: uptime check, content updates on request, dependency-free static hosting checks.
"""


def deliveries_dir() -> Path:
    return private_dir(config.data_dir() / "deliveries")


def deliver_paid(store: Store, base_url: str | None = None) -> dict:
    out = {"delivered": 0, "qa_failed": 0}
    for order in store.q("SELECT * FROM orders WHERE status='paid' AND delivered_at IS NULL"):
        business = dict(store.one("SELECT * FROM businesses WHERE id=?", (order["business_id"],)))
        base = base_url or f"https://www.example-customer-domain.invalid/"
        res = sitebuild.build_one(store, business, demo=False, base_url=base)
        if res["status"] != "qa_passed":
            out["qa_failed"] += 1
            store.log("delivery", "qa_failed", order["id"], {"errors": res.get("errors")})
            continue
        site = store.one("SELECT path FROM sites WHERE business_id=? ORDER BY version DESC", (business["id"],))
        folder = deliveries_dir() / order["id"]
        folder.mkdir(parents=True, exist_ok=True)
        package = folder / "site.zip"
        root = Path(site["path"])
        with zipfile.ZipFile(package, "w", zipfile.ZIP_DEFLATED) as z:
            for f in sorted(root.rglob("*")):
                if f.is_file():
                    z.write(f, "site/" + f.relative_to(root).as_posix())
            z.writestr("HANDOFF.md", ONBOARDING.format(name=business["name"], order=order["id"], offer=order["offer"],
                                                       built=now_iso(), base=base))
        with store.tx() as db:
            db.execute("UPDATE orders SET status='delivered', delivered_at=? WHERE id=?", (now_iso(), order["id"]))
            db.execute("UPDATE crm SET stage='onboarding', updated_at=? WHERE business_id=?", (now_iso(), business["id"]))
        store.log("delivery", "delivered", order["id"], {"package_bytes": package.stat().st_size})
        out["delivered"] += 1
    return out

