#!/usr/bin/env python
"""Export QA-passed preview sites from the app database to a Cloudflare Worker + Workers KV.

Serves ``https://preview.<your-domain>/<slug>/`` (noindex, strict security headers, 404 otherwise)
from the Worker in ``cf-worker/worker.js``. Credentials: CLOUDFLARE_API_TOKEN and
CLOUDFLARE_ACCOUNT_ID (environment or .env). See ``wse/app/previews/cloudflare.py`` for the API
calls made, in order, and for what is publishable.

Nothing is sent while DRY_RUN is true (the default): the run only prints the plan. Publishing needs
DRY_RUN=false, and previews built with public URLs (PUBLIC_BASE_URL or STRIPE_PAYMENT_LINK /
CAL_BOOKING_URL for the claim link, PREVIEW_BASE_URL=https://<hostname>/ for the canonical URL).

    python scripts/deploy_preview_cf.py --dry-run
    DRY_RUN=false python scripts/deploy_preview_cf.py --hostname preview.example.com --zone-name example.com
"""
from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from wse.app.previews.cloudflare import main  # noqa: E402 - needs the repository root on sys.path

if __name__ == "__main__":
    sys.exit(main())
