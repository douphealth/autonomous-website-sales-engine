# Campaign app: architecture, decisions and limits

The campaign app turns "region + profession" into a worked sales funnel: discover the operating businesses, verify which have no live website, build a preview website for each, enrich contacts and pitch them, then take replies and payments. Commands and setup are in the [README](../README.md); hosting on Cloudflare in [CLOUDFLARE_PAGES.md](CLOUDFLARE_PAGES.md).

It is built next to the evidence engine (`wse/`, `python -m wse …`) and reuses its parts (Overture reader, SSRF-safe fetching rules, identity checks, preview QA, CAN-SPAM and Stripe helpers) without changing the engine's behavior. The engine's CLI, its tests and the root pilot scripts keep working.

## Layout

```
api/                        FastAPI control plane (uvicorn api.main:app)
  main.py                   create_app(settings=None) -> FastAPI; the lifespan opens the database, migrates a
                            local SQLite file, starts the in-process queue and the scheduler (no REDIS_URL)
  auth.py, middleware.py    bearer token / loopback rule, CSRF origin check, CORS + Private Network Access,
                            security headers, access-log redaction
  routes/                   system (health, config), campaigns, leads, messages, webhooks, public pages
  schemas.py, serialize.py  request validation and the JSON shapes the UI reads
  pages.py                  small server-rendered pages (claim, unsubscribe, not found)
  static/                   the single-page UI (plain ES modules and one stylesheet; no CDN, no build step)
wse/app/                    async application core
  settings.py               env-driven settings (.env.example documents every field)
  db.py, models.py          SQLAlchemy 2 async; PostgreSQL (asyncpg) or SQLite (aiosqlite)
  migrations/               Alembic (alembic upgrade head)
  states.py                 lead state machine: allowed moves, reason codes, compare-and-set transition()
  queue.py, worker.py       job registry; ARQ on Redis when REDIS_URL is set, in-process asyncio queue otherwise
  pipeline.py               campaign_run and preview_rebuild jobs wiring the phases together; funnel statistics
  scheduler.py              scheduler_tick: resume campaigns, follow-ups, due sends
  cli.py                    python -m wse.app.cli campaign | status | professions
  professions.py            the 13 professions: keys, aliases, template family, value tier
  taxonomy.py               profession -> Overture categories, OSM tags, Google place types
  geocoding.py              Nominatim (1 request/s, cached 30 days) -> bounding box
  discovery/                Overture (pyarrow over the S3 release), OSM Overpass, Google Places (optional);
                            merge + upsert
  liveness.py               closed / inactive / chain gate before any website check
  verify/                   listed-site check, aiodns + httpx domain candidates, Serper/Brave search, scores
  previews/                 Jinja2 templates per family, compiled Tailwind, copywriter, QA, screenshots, CF export
  enrich.py                 contact extraction (+ Hunter optional)
  outreach/                 templates, channels (dry run, SMTP, Resend, Twilio), guards, caps, pitch runs,
                            manual call tasks, reply intent, inbound webhooks, unsubscribe, Stripe payments
scripts/deploy_preview_cf.py + cf-worker/worker.js   preview export to a Cloudflare Worker + KV
Dockerfile, docker-compose.yml, .env.example, alembic.ini
```

## Lead state machine

Every lead moves through `wse.app.states.transition()`, a compare-and-set `UPDATE … WHERE id = :id AND state = :from AND state_changed_at = :seen`. `state_changed_at` strictly increases with every move, so it doubles as the row version: two workers holding the same snapshot can never both move a lead. Each move writes a `LeadTransition` row (from, to, reason code, detail, timestamp); the lead keeps its latest `reason_code`, `retry_count` and `next_attempt_at`.

```
DISCOVERED -> VERIFYING -> ACTIVE_NO_SITE -> PREVIEW_BUILT -> ENRICHED -> OUTREACH_QUEUED -> PITCHED -> REPLIED -> CLOSED
```

| From | Allowed moves (every non-terminal state may also move to `DISQUALIFIED`) |
|---|---|
| `DISCOVERED` | `VERIFYING` |
| `VERIFYING` | `VERIFYING` (transient failure: retried after `next_attempt_at` with backoff), `ACTIVE_NO_SITE` |
| `ACTIVE_NO_SITE` | `PREVIEW_BUILT` (only when the preview passes QA) |
| `PREVIEW_BUILT` | `PREVIEW_BUILT` (rebuild), `ENRICHED` |
| `ENRICHED` | `OUTREACH_QUEUED` |
| `OUTREACH_QUEUED` | `PITCHED` (first message sent, dry run included, or a call made) |
| `PITCHED` | `PITCHED` (follow-up), `REPLIED`, `CLOSED` |
| `REPLIED` | `PITCHED` (the conversation went quiet), `CLOSED` |
| `CLOSED`, `DISQUALIFIED` | none (terminal) |

* Every disqualification has a reason code: `CLOSED_PERMANENTLY`, `CLOSED_TEMPORARILY`, `INACTIVE_SOURCE`, `CHAIN_OR_FRANCHISE`, `DUPLICATE`, `HAS_WEBSITE`, `UNRESOLVED` (still undecided after `MAX_RETRIES`), `LOW_CONFIDENCE`, `SUPPRESSED`, `OPTED_OUT`, `BOUNCED` and `MANUAL`.
* Discovery never moves a `REPLIED` lead (it may be mid-payment); its gate results are reported for review instead.

## Jobs and scheduler

Creating a campaign enqueues its pipeline at once. Jobs are registered with `@job(name)` and run on either queue:

* **In-process** (no `REDIS_URL`): an asyncio queue inside the API process (`WORKER_CONCURRENCY` workers), started and stopped by the FastAPI lifespan together with the scheduler loop. One `uvicorn` process is a complete app. Queued jobs live in memory, but all progress lives in the database, so after a restart the scheduler re-enqueues every `CREATED` or `RUNNING` campaign and it continues where it stopped. The CLI does the same inside its own process.
* **ARQ** (`REDIS_URL` set): the API only enqueues; `python -m wse.app.worker` runs the jobs, and the scheduler as an ARQ cron job.

| Job (id) | What it does |
|---|---|
| `campaign_run` (`campaign_run:<campaign_id>`) | `CREATED -> RUNNING`; discovery once (geocode, sources, merge, upsert, liveness gate); then every actionable lead with bounded concurrency: verify → (no site) build preview with the claim link `PUBLIC_BASE_URL/claim/<slug>` → enrich → queue outreach (email when a usable address exists, SMS only with recorded consent, otherwise a manual call task when there is a phone). Leads that discovery flagged for re-verification are re-checked first. A lead whose step fails is isolated and recorded; the campaign becomes `COMPLETED` when no lead is pending, `FAILED` (with a secret-free error) when discovery fails for good. |
| `preview_rebuild` (`preview_rebuild:<lead_id>`) | builds a new preview version and continues the lead's pipeline when it passes QA |
| `scheduler_tick` (fixed id) | every `SCHEDULER_INTERVAL_S` (default 60 s): re-enqueue `CREATED`/`RUNNING` campaigns (runs due verify retries and finishes campaigns), draft due follow-ups, send approved due messages per campaign (dry run or live as the settings and the campaign say) |

Deterministic job ids make a duplicate enqueue a no-op while the job is queued or running, on both queues. Failing jobs are retried `MAX_RETRIES` times with jittered exponential backoff (`BACKOFF_BASE_S`, capped at 300 s); `PermanentJobError` fails at once. A suppressed lead found at preview time is disqualified (`SUPPRESSED`) and never retried. Every step goes through the state machine, so running a job twice changes nothing the first run did not.

Pitching is a separate, explicit operator action (`POST /api/campaigns/{id}/pitch` or the CLI's `--pitch dry_run`): it queues outreach for enriched leads that have none, re-renders pending messages before a live run, approves when asked, and sends what is due in the requested mode. DRY_RUN never builds a provider channel; messages are recorded as `SENT_DRY_RUN`. A campaign created with `dry_run: true` (the default) keeps its scheduled sends dry even after the global switch is turned off, until a live pitch (which requires an empty blocker list) switches that campaign to live.

## API surface

`api/main.py` (`create_app(settings=None)`); JSON timestamps are ISO-8601 UTC and ids are 32-character hex strings.

| Route | Purpose |
|---|---|
| `GET /api/health` (public) | `{ok, db, queue, dry_run, version}` |
| `GET /api/config` | dry-run and approval flags, professions, which providers are configured (booleans only), `live_ready` and `live_blockers` |
| `POST /api/campaigns`, `GET /api/campaigns` | create and launch (`{region, profession, name?, dry_run?, limits?}`; 422 for an unknown profession or an unusable region), list |
| `GET /api/campaigns/{id}` | funnel (leads per state), cumulative stages, disqualification reasons, source reports, message counts, cost, plus a page of leads (`state`, `q`, `limit`, `offset`, `sort`) |
| `GET /api/campaigns/{id}/leads` | the same lead page alone |
| `GET /api/campaigns/{id}/events` | Server-Sent Events: a `snapshot` whenever the campaign changes, keep-alives every 15 s, closes after a final snapshot |
| `POST /api/campaigns/{id}/cancel`, `/resume` | stop or restart the pipeline |
| `POST /api/campaigns/{id}/pitch` | `{mode: "dry_run" \| "live", approve?, lead_ids?}`; live answers 409 with the blockers until everything is in place |
| `GET /api/campaigns/{id}/messages` | outreach log (email, SMS and call tasks) with filters |
| `POST /api/messages/approve` | approve queued messages (never call tasks) |
| `POST /api/messages/{id}/resolve` | settle a "delivery unknown" failure as delivered or not delivered |
| `POST /api/messages/{id}/call-outcome` | record a manual call: reached, no answer, interested, not interested, do not contact |
| `GET /api/leads/{id}` | lead detail: transitions, evidence, preview versions, messages, conversions |
| `POST /api/leads/{id}/rebuild-preview` | queue a rebuild (for example after changing `PREVIEW_BASE_URL`) |
| `GET /api/campaigns/{id}/export?format=csv\|json` | every lead as a download (CSV formula-injection safe) |
| `POST /api/webhooks/reply`, `POST /api/webhooks/stripe` (public, signed) | inbound replies, bounces and complaints; Stripe payments |
| `GET /`, `/static/*`, `/preview/{slug}/…`, `/claim/{slug}`, `GET`/`POST /u/{token}` (public) | UI, previews, claim page, one-click unsubscribe |

## Security model

* **Authentication.** With `API_TOKEN` set, every `/api/*` route except health and the webhooks needs `Authorization: Bearer <API_TOKEN>`, compared in constant time (401 otherwise). Without it the API serves only requests from the same machine: the TCP peer must be 127.0.0.1 or ::1, the `Host` header must name a loopback host (so a DNS-rebinding page cannot pass) and no proxy forwarding header may be present (so a local reverse proxy or tunnel is refused); others get 403 and a message to set `API_TOKEN`. Docker Compose requires the token, because container traffic never comes from loopback. The event stream uses the same header (the UI reads it with `fetch()` streaming, because `EventSource` cannot send headers), so the token never appears in a URL.
* **Cross-site requests.** A state-changing request (POST, PATCH, PUT, DELETE) that carries an `Origin` header must come from the API's own origin or one listed in `CORS_ORIGINS`, whatever the authentication mode. Request bodies are limited to 1 MiB.
* **CORS.** Off by default (same origin). `CORS_ORIGINS` lists exact origins; only those get CORS headers (methods GET, POST, PATCH, OPTIONS; headers Authorization and Content-Type), and for them preflights also answer Private Network Access (`Access-Control-Allow-Private-Network: true`), so a UI on `https://<project>.pages.dev` can reach an API on localhost (Chrome 142 and later ask the user for local network access instead). Credentials are a bearer header, not cookies, so a foreign page cannot ride on a logged-in browser.
* **Previews.** Self-contained pages (inline CSS, no scripts) served with `X-Robots-Tag: noindex, nofollow`, `Referrer-Policy: no-referrer` and `Content-Security-Policy: default-src 'none'; style-src 'unsafe-inline'; img-src 'self' data:; …; form-action 'none'; frame-ancestors 'self' <CORS_ORIGINS>` (the UI may frame them, nothing else). The Worker export sends the same kind of headers with `frame-ancestors 'none'`. A disqualified or suppressed lead's preview answers 404. Slugs are `<name>-<city>-<8 hex>`, the hash derived from the campaign's random id: unlisted and hard to guess, but not a secret.
* **Claim page.** `GET /claim/{slug}` records one `CHECKOUT_STARTED` event per lead and day and redirects (303, no referrer) to a Stripe Checkout Session, the Payment Link or the booking page; card data never touches the app.
* **Webhooks.** `POST /api/webhooks/reply` accepts either an `X-WSE-Signature: t=<unix>,v1=<HMAC-SHA256>` header or Resend's Svix signature, both keyed with `REPLY_WEBHOOK_SECRET`, with a 300 s replay window; `POST /api/webhooks/stripe` verifies `Stripe-Signature` with `STRIPE_WEBHOOK_SECRET`. Unsigned or stale deliveries are refused (401 for the reply hook, 400 for Stripe, as Stripe documents), both hooks answer 503 while their secret is unset, and redeliveries are idempotent on the provider's event id.
* **Unsubscribe.** Every email carries a signed `/u/{token}` link (HMAC with `REPLY_WEBHOOK_SECRET`) and RFC 8058 one-click headers (`List-Unsubscribe`, `List-Unsubscribe-Post`). `GET /u/{token}` only shows a confirmation page (link scanners fetch every link); the `POST` from that page or from the mail client unsubscribes.
* **Secrets.** Read from the environment or `.env` only; hidden from `repr()`, shown as `"<set>"` by `Settings.redacted()` and by `GET /api/config` as booleans. Provider errors keep the HTTP status and error code, never the response text, keys or addresses.
* **Outbound fetching.** Website checks use the SSRF-safe client: public addresses only (a DNS answer mixing public and private addresses is refused), bounded redirects, no cookies kept across sites, size and time limits, and log redaction for hosts.
* **Data.** Nothing under `data/` or `.env` is committed or copied into the Docker image; logs and CLI output carry aggregates, never business names.

## Decisions that differ from the brief, and why

* **Tailwind is compiled at build time and inlined**, not loaded from the Play CDN. Tailwind documents the CDN as development-only, and it would cost the performance and the no-external-request QA the previews pass. The compiled stylesheet is committed (`wse/app/previews/static/preview.css`, source in `wse/app/previews/tailwind/`), so running the app needs no Node.js. The control-plane UI uses its own plain stylesheet and loads nothing from other origins either.
* **Overture is read with pyarrow, not DuckDB.** The `overturemaps` package reads the release's GeoParquet on S3 restricted by its STAC index, so only intersecting files and row groups are fetched. DuckDB would need its httpfs extension, a native binary downloaded at run time; DuckDB stays in use for the engine's local domain index.
* **No cold SMS.** Marketing texts to mobile numbers need prior express written consent under the US TCPA. SMS goes only to contacts who replied or opted in; phone-only leads become manual call tasks that are never auto-dialed.
* **LIVE keeps the gates**: operator identity (CAN-SPAM), suppression, the weekday 09:00-17:00 America/New_York send window, the daily cap and per-batch approval (`REQUIRE_APPROVAL=true` by default). A pitch says "no website" only when an independent search confirmed it.
* **Paid adapters activate only when their key is set** (Google Places, Serper/Brave, Anthropic/OpenAI, Hunter, Resend, Twilio, Stripe, Cloudflare). A default install spends nothing.
* **Google content is not stored.** Only place ids are kept (Google's Places policies exempt them from the caching ban); a business only Google lists is counted, not stored. With a key, Google contributes closure verdicts, merge bridging and website listings, not new leads, and the commercial score gets no Google review signal.
* **Unknown deliveries are never retried automatically.** A send that may have been accepted (timeout after the request was written) is marked failed with "delivery unknown"; the operator settles it, because neither Twilio nor Resend (24 h idempotency) can make a late retry safe.
* **Apollo is not wired**: its documented endpoints do not return an email for a business without a website.
* **Domain-level holds.** A suppressed or already-contacted business email domain holds a lead for review instead of disqualifying it, because a shared domain does not prove it is the same business.

## Known limits

* **Absence verification is weaker without a search key.** Then a lead becomes `ACTIVE_NO_SITE` only when a name-derived candidate page was read and judged; otherwise its confidence is capped at 45 and it is disqualified as `LOW_CONFIDENCE` (19 of 57 leads in the keyless Austin plumber smoke run, which ended with 2 previews). A social-only verdict can still reach `ACTIVE_NO_SITE` without search. Sites that refuse bots (401, 403) stay unverifiable, never "absent". The verifier does not read robots.txt; it fetches a few home and contact pages per candidate.
* **Campaigns finish only after retries.** A campaign is `COMPLETED` once every lead is decided, and a site that fails transiently is retried with a backoff that starts at 5 minutes, so a small campaign can spend most of half an hour waiting for one unreachable site (32 minutes in the smoke run).
* **Coverage is the sources' coverage.** Overture and OSM miss some businesses, especially new or home-based ones; Google only confirms what they list.
* **Region size.** Areas above 2.5 square degrees need `allow_large_region`; Overpass may time out on dense metros (`osm_timeout_s`), in which case Overture alone carries the campaign and the source report says so.
* **PostgreSQL paths without a server.** The send-cap claim's `pg_advisory_xact_lock` and the ARQ queue against a real Redis are tested with fakes and compiled SQL only; migrations render for PostgreSQL offline in CI.
* **Docker** files were checked structurally, not built or run, where they were written.
* **Screenshots** need Playwright or a local Chrome/Edge; the Docker image has neither, so pitches there go out without a screenshot.
* **Legal.** Storing a closure reason derived from Google's `businessStatus` may count as derived content under Google's terms; it needs an operator or legal decision. Compliance code encodes engineering guardrails, not legal advice.

## Baseline

Before this work (2026-11-30, branch `campaign-app` from `wse-evidence-engine`): `pytest` reported 201 passed (plus 23 subtests). The engine's entry points (`python -m wse …`, the root pilot scripts) are unchanged.
