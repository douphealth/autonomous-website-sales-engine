# Region + Profession campaign app: architecture and gap plan

Baseline (2026-11-30, branch `campaign-app` from `wse-evidence-engine`): `pytest` reports 201 passed (plus 23 subtests). Existing entry points stay: the root pilot scripts (`market_pipeline.py`, `domain_discovery.py`, `evidence_fusion.py`, `evidence_index.py`, `autonomous_pipeline.py`) and `python -m wse …`.

## What exists and is reused

| Need | Existing code reused | Gap |
|---|---|---|
| Discovery | `wse/sources/overture.py` (`live_rows(bbox)`, category mapping, operating status), `osm_crosscheck.py`/`overpass_pilot.py` (Overpass) | Hard-wired to 6 Ohio metros and 2 trades. No geocoding, no taxonomy, no Google Places |
| Website verification | `wse/discovery/domains.py` (name-derived candidates, Common Crawl domain index), `wse/verify/{page,identity,quality}.py` (first-party identity by phone/name, quality), `wse/net.py` (SSRF-safe fetch) | Synchronous threads; no aiodns/httpx; no search adapter (DataForSEO account has no balance) |
| Scoring | `wse/scoring.py`, `wse/resolve.py` (calibrated absence probability) | No 0–100 confidence/commercial score per lead |
| Preview sites | `wse/sitegen/{content,render,qa}.py` (Lighthouse 100, a11y/contrast/banned-claim QA) | Only home-service trades; no Tailwind templates, no LLM copy, no claim bar, no `/preview/{slug}`, no Worker/KV hosting, no screenshots |
| Outreach and sales | `wse/sales/{compliance,outreach,payments}.py` (CAN-SPAM checks, suppression, STOP/bounce parsing, Stripe signature verification, Checkout) | No Resend/Twilio, no reply webhook, no intent classifier |
| Storage and jobs | `wse/store.py` (sync SQLite, append-only ledger) | No SQLAlchemy/Postgres, no migrations, no queue, no lead state machine |
| API/UI | `wse/dashboard.py` (static HTML report) | No API, no control plane |

## Target layout

```
wse/app/                 async application core (new)
  settings.py            env-driven settings (.env.example); DRY_RUN defaults to true
  db.py, models.py       SQLAlchemy 2.x async; PostgreSQL (DATABASE_URL) or SQLite
  states.py              lead state machine: transitions, timestamps, reason codes, retries
  queue.py               ARQ on Redis when REDIS_URL is set, in-process asyncio worker otherwise
  migrations/            Alembic
  geocoding.py           Nominatim + cache -> bbox
  taxonomy.py            profession -> Overture categories, OSM tags, Google Places types
  discovery/             Overture (DuckDB/pyarrow), OSM Overpass, Google Places (optional key)
  liveness.py            closed/inactive gate before verification
  verify/                async listed-site check, aiodns+httpx candidates, Serper/Brave (optional), scores
  previews/              Jinja2 + compiled Tailwind templates per profession, copywriter (LLM optional), claim bar, screenshots (optional)
  enrich.py              contact extraction (+ Hunter optional)
  outreach/              SMTP/Resend email, Twilio SMS (consented contacts only), caps, suppression, intent
  pipeline.py            campaign jobs wiring the phases
api/main.py              FastAPI: campaigns, leads, pitch, /preview/{slug}, webhooks, web UI
scripts/deploy_preview_cf.py + cf-worker/   preview export to a Cloudflare Worker + KV
docker-compose.yml, Dockerfile, alembic.ini, .env.example
```

## Decisions that differ from the brief, and why

* **Tailwind is compiled at build time and inlined**, not loaded from the Play CDN (Tailwind documents the CDN as development-only; it also costs the performance and no-external-request QA the current previews pass).
* **SMS goes only to contacts who replied or opted in.** Cold marketing texts to mobile numbers need prior written consent under the US TCPA. Cold outreach is email (CAN-SPAM).
* **LIVE mode keeps the existing gates**: operator identity, suppression, send window and caps; and a pitch only says "no website" when that was independently verified. Per-batch approval stays on by default (`REQUIRE_APPROVAL=true`).
* **Paid adapters** (Google Places, Serper/Brave, OpenAI/Anthropic, Hunter, Resend, Twilio, Stripe) activate only when their key is set. Nothing paid runs by default.

## Hosting

Cloudflare Pages serves static files only; it cannot run the FastAPI backend, database or workers. The control plane runs wherever `docker compose up` runs (your machine or any VPS). Previews can be published to a Cloudflare Worker + KV (`preview.<your-domain>/{slug}`) with your API token. The Git-connected Pages project can serve the control plane's static UI only once the API has a public address.
