# Autonomous Website Sales Engine

Two tools share this repository:

* **Campaign app** (`api/`, `wse/app/`): pick a region and a profession in a web UI. The app discovers the operating businesses there, checks which ones have no live website, builds a preview website for each qualified business, and pitches them with a self-serve claim and checkout flow. It runs in `DRY_RUN` mode (nothing leaves your machine) until you deliberately switch to `LIVE`. **Start here.**
* **Evidence engine** (`python -m wse …`, [below](#evidence-engine)): the original measured pipeline for home-service trades in six Ohio metros, with calibrated absence estimates and independent audits. It is still maintained and tested.

**New here?** Go to [Quick start: three ways to run it](#quick-start-three-ways-to-run-it): on your own server, on this Windows PC with a double-click, or through the hosted dashboard.

Architecture and decisions: [docs/CAMPAIGN_APP.md](docs/CAMPAIGN_APP.md). Hosting on Cloudflare: [docs/CLOUDFLARE_PAGES.md](docs/CLOUDFLARE_PAGES.md).

## Campaign app

### What it does, and where it stops

| Goal | What the app does | Limits |
|---|---|---|
| 1. Any region and profession | Region text (city, county, ZIP or postcode) is geocoded with OpenStreetMap Nominatim and cached; a literal bounding box `min_lon,min_lat,max_lon,max_lat` is accepted as is. 13 professions (plumber, electrician, HVAC, roofer, general contractor, auto repair, dentist, pest control, locksmith, landscaper, painter, cleaner, restaurant), each mapped to Overture categories, OSM tags and Google place types. | Regions larger than 2.5 square degrees are refused unless the campaign limit `allow_large_region` is set. A ZIP becomes a 4 km box (`postcode_radius_km`). |
| 2. Discover operating businesses | Overture Maps Places (read straight from the public release on S3, only the files and row groups that intersect the region) and OpenStreetMap (Overpass), merged and de-duplicated, plus Google Places when `GOOGLE_PLACES_API_KEY` is set. A liveness gate drops permanently or temporarily closed, inactive and chain or franchise listings before any checking. | "All" means all that these sources list: a business missing from every source cannot be found. A business only Google knows is not stored (Google's content storage policy), so Google adds closure and website verdicts, not new leads. |
| 3. Verify there is no live website | The listed website is checked (missing, broken, parked, social-only or a directory page); domains derived from the name and city are resolved with aiodns and fetched with httpx, and a site counts as the business's own only when its phone or name appears on it; an optional web search (Serper or Brave) catches sites missing from the directories. Every lead keeps its evidence, a `confidence_score` and a `commercial_score` (0-100). | Without a search key the check is weaker: a lead becomes "active, no site" only when a candidate page was actually read and judged, and pitches never tell a business it has no website. Sites that block bots stay unverified rather than counted as absent. |
| 4. Build a preview website | Templates per profession family (home services with click-to-call, restaurant, dental, auto, generic), mobile-first, compiled Tailwind inlined, a sticky claim bar, automated QA (fact check, accessibility, contrast, no external requests). Optional LLM copy (`ANTHROPIC_API_KEY` or `OPENAI_API_KEY`) must pass the same fact check or the template copy is used. Served at `/preview/{slug}/`; exportable to a Cloudflare Worker + KV. | Pages use listing facts only: no reviews, ratings, prices or invented claims. Screenshots need Playwright or a local Chrome/Edge (not in the Docker image). |
| 5. Pitch and convert | Contact enrichment (listing email and phone, optional Hunter), email through your own mailbox (SMTP; Resend only for the welcome email, since its policy forbids cold outreach), a manual call list for leads with only a phone, one follow-up, suppression and signed one-click unsubscribe, a reply webhook with intent classification, a claim page, Stripe (Payment Link or Checkout) and a payment webhook that closes the lead. CSV/JSON export. | `LIVE` needs your sender identity, a verified sending domain, public https URLs and an approval per batch. Cold SMS is never sent and nothing is auto-dialed. |

### Quick start: three ways to run it

Pick one. All three show the same dashboard, and the engine always starts in **practice mode**: it finds
businesses and builds previews, but nothing is sent to anyone until you switch practice mode off yourself.

**1. On your own server (recommended: runs 24/7, use it from your phone).** You need a small Linux server (VPS)
with Docker. Log in to it and run, as root (replace `203-0-113-7` with the server's IP address, written with dashes):

```bash
git clone https://github.com/douphealth/autonomous-website-sales-engine.git /opt/sales-engine
SITE_ADDRESS=203-0-113-7.sslip.io bash /opt/sales-engine/deploy/vps/install.sh
```

The installer ends with your dashboard address and a one-time **pairing code** such as `K7QM-4XPA`. Open the
address on your computer or phone, type the code, press **Connect**: done. Step by step, with the everyday
`sales-engine` commands: [docs/DEPLOY_VPS.md](docs/DEPLOY_VPS.md).

**2. On this Windows PC (quick to try; runs while the PC is on).**

1. Download the engine: [main.zip](https://github.com/douphealth/autonomous-website-sales-engine/archive/refs/heads/main.zip).
2. Right-click the zip, choose **Extract All**, and open the extracted folder.
3. Double-click **`Start Sales Engine.cmd`**.

The dashboard opens at http://localhost:8000 by itself; this PC needs no code or key. The first start installs
what the engine needs and takes a few minutes. It needs Python 3.12 or newer: if it is missing, the window says so
and opens the Python download page (tick *Add python.exe to PATH* in the installer). Keep the window open while you
use the engine; closing it stops the engine. Next time, double-click the same file again. If Windows asks whether
to run the file, choose **Run** (or **More info > Run anyway**): it asks because the file came from a download.

**3. The hosted dashboard (Cloudflare Pages).** If your dashboard is published at `https://<project>.pages.dev`,
open it and connect it to an engine from 1 or 2 with a pairing code. With the Pages variable `WSE_API_URL` set to
your engine's address, it finds the engine by itself and asks only for the code. For an engine on this PC, start it
with `.\"Start Sales Engine.cmd" -AllowDashboard https://<project>.pages.dev` (in a Command Prompt or PowerShell
window opened in the engine folder: in File Explorer, right-click the folder and choose **Open in Terminal**) so the
hosted dashboard may use it, then enter `http://localhost:8000` as the engine address on that PC (no code needed
there). Details: [docs/CLOUDFLARE_PAGES.md](docs/CLOUDFLARE_PAGES.md).

### Connecting more devices

* On the server: `sudo sales-engine pair` prints a new code (valid 15 minutes, works once; the installer's own code lasts 30).
* In a dashboard that is already connected: **System > Connect another device** shows a code and a link for your
  phone.
* Every device gets its own key, kept only in that browser and never shown on screen. **System > Devices** lists
  them; **Revoke** disconnects one (a lost phone, say) without touching the others.

### Backups

* The engine backs its database up every day on the server's own disk (the newest 14 are kept).
  `sudo sales-engine restore` lists them; `sudo sales-engine restore <name>` puts one back (the replaced database
  is kept, so a restore can be undone the same way).
* A lost server loses those too, so keep a copy elsewhere: `sudo sales-engine export-backup` writes an encrypted
  copy and prints the `scp` command that downloads it to your computer. `sudo sales-engine backup-passphrase`
  shows the passphrase: save it in your password manager, since nothing else can open the copy. To open one:
  `python -m wse.app.backup_crypto decrypt latest.wsebk restored.sqlite3` with the passphrase in
  `BACKUP_PASSPHRASE`.

### Manual setup (developers; Linux, macOS, Git Bash)

Python 3.12. From the repository root:

```bash
python3.12 -m venv .venv
. .venv/bin/activate              # Git Bash on Windows: . .venv/Scripts/activate (the form tested here)
python -m pip install -r requirements.txt -r requirements-app.txt
cp .env.example .env
alembic upgrade head
uvicorn api.main:app --host 127.0.0.1 --port 8000
```

Open http://127.0.0.1:8000, enter a region and a profession, and watch the funnel fill in. With the default `.env` no key is set: discovery uses the free sources, nothing is paid for and nothing is sent.

Without `REDIS_URL`, the API process runs the job queue and the scheduler itself, so this single `uvicorn` process is the whole app (SQLite at `data/app.sqlite3`). `alembic upgrade head` creates the schema; the API also brings a local SQLite file to the latest migration when it starts, but a PostgreSQL database is migrated only by that command. With `API_TOKEN` unset the API serves requests from this machine only; set it before anything else can reach the port.

### Worker and Redis mode

For larger campaigns, or to keep jobs running while the API restarts, put the jobs in Redis:

```bash
# .env: REDIS_URL=redis://127.0.0.1:6379/0 and a PostgreSQL DATABASE_URL (SQLite works, but one writer at a time)
alembic upgrade head
uvicorn api.main:app --host 127.0.0.1 --port 8000    # enqueues only
python -m wse.app.worker                              # runs the pipeline jobs and the scheduler (ARQ)
```

Several workers may share one Redis: job ids are deterministic (`campaign_run:<id>`), so a campaign's pipeline is never queued twice. Without `REDIS_URL`, do not start a separate worker next to the API: each would run its own in-process queue and both would pick up the same campaigns. (Redis mode was not run where this was written, for lack of a Redis server; the ARQ path is covered by unit tests with a fake Redis pool.)

### Docker Compose (PostgreSQL + Redis + API + worker)

```bash
cp .env.example .env      # set API_TOKEN and POSTGRES_PASSWORD in it
docker compose up -d --build
```

Compose starts PostgreSQL 17 and Redis 7 (internal network only), runs `alembic upgrade head` once, then the API on http://127.0.0.1:8000 and one worker. Requests reach a container from the Docker bridge, not from loopback, so compose refuses to start without `API_TOKEN`. Connect a browser with a pairing code from `docker compose exec api python -m wse.app.cli pair` (the token also works, as an advanced fallback). The image runs as an unprivileged user and contains no `data/`, `.env`, tests or Node modules. **Docker was not available where this was written: the Dockerfile and compose file are checked structurally (YAML parsed, every referenced path present, every pip wheel resolved for linux x86_64 and aarch64) but have not been built or run.**

### CLI smoke test

```bash
python -m wse.app.cli professions
python -m wse.app.cli campaign --region "Austin, TX" --profession plumber --max-leads 40 --wait --pitch dry_run
```

The second command creates a campaign, runs discovery, verification, previews, enrichment and a dry-run pitch, prints aggregate progress and a final funnel (counts only, never business names) and exits 0 when the campaign completed (1 when it failed, was cancelled or `--timeout` ran out; 2 for bad input). Without `REDIS_URL` the pipeline runs inside the CLI process; with it, the job goes to the worker and `--wait` follows it. `python -m wse.app.cli status <campaign_id>` prints a campaign's funnel later. It needs network access (Nominatim, Overture on S3, Overpass and the candidate websites).

Measured on 2026-11-30 with no API keys (exit code 0, $0 spent): 57 businesses kept from Overture and OSM, 55 disqualified (18 have a website, 15 chains or franchises, 19 too uncertain without a search key, 2 closed, 1 unreachable after its retries), 2 previews built and served with HTTP 200, one dry-run email and one call task. It took 32 minutes, almost all of it waiting for one unreachable site's verification retries (the backoff starts at 5 minutes); `--timeout` bounds the wait, and an unfinished campaign continues the next time the API (or a worker) runs its scheduler on the same database. On Windows with Python 3.12.1 the run also printed two `WinError 10022` tracebacks from the asyncio event loop when remote sites dropped connections; they did not affect the result.

### DRY_RUN vs LIVE

`DRY_RUN=true` (the default) renders and logs every pitch (status `SENT_DRY_RUN`) and contacts nobody; dry-run pitches never call a provider. The Cloudflare export also only prints its plan.

`LIVE` sends real messages. The dashboard calls `DRY_RUN` **Practice mode (dry run)**. Going live is done in the dashboard, with no restart: open **Setup**, finish the steps it lists, then switch Practice mode off (the go-live step, or Setup → All settings → Safety switches). The switch is refused (HTTP 409 from `PATCH /api/settings`, with the list of blockers) until all of these hold, and `POST /api/campaigns/{id}/pitch {"mode": "live"}` refuses the same way:

* sender identity for CAN-SPAM: business name, postal address and reply-to email (Setup: Tell us about your business);
* an email sender for pitches: your own business mailbox's SMTP server (+ username and password). Resend's Acceptable Use Policy forbids cold outreach, so a Resend key alone does not clear go-live: the engine uses Resend only for the welcome email to paying customers;
* a reply webhook secret (signs unsubscribe links and authenticates the reply webhook). **With Resend, paste the signing secret of your Resend webhook (`whsec_...`)**, not a generated one: Resend's bounce, complaint and reply calls are only accepted with it. Point that webhook (Resend → Webhooks) at `<public address>/api/webhooks/reply` for `email.bounced`, `email.complained` and `email.received`;
* the engine on a public https address (claim and unsubscribe links), and previews publicly reachable: a public https preview address, or previews published with `scripts/deploy_preview_cf.py`.

The same values can still come from `.env` (`DRY_RUN=false`, `OPERATOR_BUSINESS_NAME`, `RESEND_API_KEY`, `REPLY_WEBHOOK_SECRET`, `PUBLIC_BASE_URL`, ...); a value saved in the dashboard wins over `.env`.

A campaign created as a dry run (the default) keeps its scheduled sends dry even after going live, until a live pitch runs on it, which switches that campaign to live (the autopilot does this on its own, see below).

Even then: with `REQUIRE_APPROVAL=true` (default) each batch must be approved in the dashboard (or by the autopilot's *Approve messages automatically*); sends happen only on weekdays 09:00-17:00 America/New_York and stop at `DAILY_SEND_CAP` per day; suppressed addresses, phones, domains and leads are skipped; a pitch says "no website" only when an independent search confirmed it. A send whose outcome is unknown (timeout after the provider may have accepted it) is marked failed and never retried automatically; resolve it in the dashboard. Point Stripe's webhook at `POST /api/webhooks/stripe` and send it checkout.session.completed, checkout.session.async_payment_succeeded, invoice.paid, invoice.payment_failed, customer.subscription.deleted, charge.refunded, charge.dispute.created and charge.dispute.closed.

### Running on its own: autopilot, dashboard settings, alerts and backups

* **Autopilot** (dashboard: Autopilot). Give it areas and trades; every scheduler tick it starts the next due area x trade campaign (never searched first, then the oldest; again every `refresh_days`, default 30; a search that failed is retried after 1 h, 6 h, then 24 h), within *at most N running* and *N new per day*. When a campaign completes it pitches it: for real only when Practice mode is off and nothing blocks live sending, otherwise as a practice run; businesses found while practising are emailed for real once you go live. Refresh runs skip businesses an earlier campaign already handled. *Approve messages automatically* approves its first touches, follow-ups and customer welcome emails (otherwise they wait in the Inbox for you); the daily cap, send window, suppression and unsubscribes always apply. *Daily budget for paid lookups* (default $0) is the only way autopilot campaigns use Google Places, web search (Brave, Serper) or Hunter; with $0 they use the free sources only, which confirms far fewer businesses, so set a small budget once you add a search key. AI copywriting is outside that budget.
* **Settings in the dashboard** (Setup → All settings). Everything except `DATABASE_URL`, `REDIS_URL`, `API_TOKEN`, `CORS_ORIGINS` and `SECRET_KEY` can be set there and applies without a restart (the API within 2 s, campaign runs and scheduler ticks, ARQ worker included, when they start). Secrets are encrypted at rest with `SECRET_KEY`, or with `data/secret.key`, which is created on first use readable by your account only; they are write-only (never shown again).
* **Alerts** (Setup: Get alerts on your phone). Paste an ntfy topic link (`https://ntfy.sh/<private topic>`, with the free ntfy app), or a Slack or Discord webhook link, and press *Send test alert*. You hear about replies, payments, failed campaigns, live sending being blocked and failed backups; alerts that stop arriving show on the System page and in Setup.
* **Backups** (dashboard: System). SQLite is copied once a day to `data/backups/` (the newest 14 are kept), or on demand with *Back up now*; PostgreSQL needs its own backups (`pg_dump`). A backup does not contain the encryption key: keep a copy of `data/secret.key` (or your `SECRET_KEY`) with it, or re-enter the saved secrets after a restore.
* **What still needs you** (the Inbox lists each): approving batches while approvals are on, answering replies and recording what came of them, calling phone-only businesses, settling a "delivery unknown" send, building and delivering a paying customer's website and pressing *Mark delivered*, resuming a failed campaign, and switching Practice mode off once. See [docs/CAMPAIGN_APP.md](docs/CAMPAIGN_APP.md#phase-7-autopilot-dashboard-settings-and-what-still-needs-you).

### Manual call list (why there is no cold SMS)

Businesses without a website rarely publish an email address, and US law (TCPA) requires prior express written consent for marketing texts to mobile numbers. So an enriched lead with a phone but no usable email gets a **call task** instead: a short script with the business name, city and preview link. It is never dialed or sent automatically. Work the list in the UI and record the outcome: *reached* or *not interested* marks the lead pitched, *interested* also marks it replied, *do not contact* suppresses the number and disqualifies the lead, *no answer* keeps the task for another try. Check numbers against the National Do Not Call Registry before calling. SMS through Twilio is used only for contacts who replied or opted in.

### Hosting

* **Control plane** (API, database, jobs): your machine or any VPS, with `uvicorn` or Docker Compose. Cloudflare Pages serves static files only and cannot run it.
* **Public address for the API**: prospects and providers must reach the claim links (`/claim/{slug}`), unsubscribe links (`/u/{token}`) and webhooks, so LIVE needs the API on a public https address: the server install above gives it one, or use a [Cloudflare Tunnel](https://developers.cloudflare.com/tunnel/get-started/) with `PUBLIC_BASE_URL` set to it. Everything under `/api` then needs a paired device's key (or `API_TOKEN`).
* **Preview sites**: served by the API at `/preview/{slug}/` (public, noindex), or exported to a Cloudflare Worker + KV with `scripts/deploy_preview_cf.py` so they are served from the edge and stay online while your machine is off. Set `PREVIEW_BASE_URL=https://preview.<your-domain>/` and a public `PUBLIC_BASE_URL` before the previews are built (or rebuild them); the export refuses pages that still link to localhost. Preview the export plan with `python scripts/deploy_preview_cf.py --dry-run`; publishing needs `DRY_RUN=false`, `CLOUDFLARE_API_TOKEN`, `CLOUDFLARE_ACCOUNT_ID` and `--hostname preview.<your-domain> --zone-name <your-domain>` (not run here: it needs a Cloudflare account).
* **Control-plane UI on Cloudflare Pages**: the Git-connected Pages project publishes the same static dashboard; it needs your engine running somewhere it can reach. Add the Pages address to `CORS_ORIGINS` in the engine's `.env`, set the Pages build variable `WSE_API_URL` to the engine's public https address and redeploy: the dashboard then asks only for a pairing code. Without `WSE_API_URL` the connect screen asks for the engine's address too. See [docs/CLOUDFLARE_PAGES.md](docs/CLOUDFLARE_PAGES.md).

### Tests and lint

```bash
python -m pip install -r requirements-dev.txt
python -m unittest
python -m pytest -q -p no:cacheprovider
python -m ruff check wse/app api scripts tests/app
python -m mypy wse/app tests/app api
```

All offline: network calls go through injectable clients, local test servers and `httpx.MockTransport`; no Redis, PostgreSQL or API key is needed. GitHub Actions runs the same on Ubuntu and Windows (`.github/workflows/tests.yml`).

## Evidence engine

Evidence-led pipeline that finds local home-service businesses without an effective website, verifies that claim with measured error rates, builds a personalized preview site, and runs a compliant, human-approved sales workflow through payment and delivery.

**Read first:** [docs/BENCHMARKS.md](docs/BENCHMARKS.md) (measured results and their limits) · [docs/LEDGER.md](docs/LEDGER.md) (what is done, validated, blocked) · [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md) · [docs/RUNBOOK.md](docs/RUNBOOK.md)

### What it does

1. **Discover**: Overture Places snapshot of 16 home-service trade groups in six Ohio metros; entity clustering across duplicate listings.
2. **Find websites by name, locally**: business names become slug hypotheses, checked against a local index of 87 million registered domains (Common Crawl web graph, queried with DuckDB). No per-lead API calls.
3. **Verify live**: a polite, SSRF-safe fetcher (robots.txt honored) checks each candidate; a site counts as the business's own only with phone + name corroboration. Listed websites are verified too, surfacing dead and poor-quality sites.
4. **Measure**: verified listed websites form an independent ground truth; strategies rediscover them with the website hidden. Recall, precision, Wilson intervals, a holdout split and a shuffled-pair negative control calibrate the residual probability behind every "probable no website" claim.
5. **Learn safely**: champion/challenger discovery policies are promoted only on significant holdout gains without precision loss, rolled back on regression, and trained only on independent labels.
6. **Verify independently**: top leads are exported as an audit worksheet (`wse audit export`), looked up by web search outside the engine with blinded control businesses mixed in, and imported as independent labels. A found website blocks the lead; a confirmed absence marks it `independent_audit`, which outreach requires before it may say "no website".
7. **Score**: qualification gates (operating, not a franchise, contactable, not suppressed, absence risk ≤ 30%), then ranked verified-first by expected value.
8. **Build**: static, accessible, fast preview sites using only verified listing facts. Automated QA blocks invented claims; Lighthouse and visual checks run when Chrome is available.
9. **Sell**: evidence-cited drafts → named human approval → sandbox (default) or live email; suppression, opt-out and bounce handling, follow-ups, offer experiments, Stripe Checkout or sandbox payments, delivery package with onboarding.
10. **Operate**: scheduled cycles with locks and work caps, backups with verified restore, health alerts and a live-data dashboard.

### Quick start

```bash
python -m venv .venv && . .venv/bin/activate     # Windows: .venv\Scripts\activate
python -m pip install -r requirements.txt
python -m unittest                                # offline, synthetic data only
python -m wse snapshot && python -m wse ingest    # Overture → private store
python -m wse build-domain-index --source <cc-domain-vertices.txt.gz>   # see RUNBOOK §1
python -m wse run                                 # one full cycle; schedule hourly (RUNBOOK §2)
python -m wse dashboard                           # data/reports/dashboard.html
python -m wse.ops.e2e                             # full sales drill on a copy of the store (sandbox)
python -m wse report                              # regenerate docs/BENCHMARKS.md (aggregates only)
python -m wse export-demos --upload --project wse-previews   # publish previews (docs/CLOUDFLARE_PAGES.md)
```

Every command prints aggregates only. Raw business data, pages, generated sites, outbox, backups and logs stay in `data/` (Git-ignored, owner-only permissions). Persistent stores refuse to open in CI.

### Where it stands

Measured, not projected (details in BENCHMARKS.md and LEDGER.md): 19,066 business clusters; 1,761 qualified opportunities; **49 qualified absence leads independently verified** plus 316 with a phone-verified poor website; 303 preview sites built and QA-passed; one full scheduled cycle in 18.5 min; sandbox sales drill 13/13; $0 spent. No real outreach or revenue yet: that needs your operator identity, sending domain, preview hosting and payment account (LEDGER "Blockers").

### Safeguards that are not optional

* No website-absence claim without a completed screening run and a calibrated absence model; missing data, failed requests or non-existent guessed domains never count as absence.
* Outreach may state "no website" only for leads an independent audit confirmed.
* No outreach without a named human approver per batch; sandbox unless three separate live switches are set; CAN-SPAM identification, address and opt-out are required; no automated calls or SMS.
* No live charges without `WSE_PAYMENTS_LIVE=1`; card data never touches this system (Stripe Checkout).
* No paid data calls beyond the configured hard cap (`budgets.dataforseo_usd`, default $5).
* Generated sites never contain reviews, ratings, credentials, tenure, guarantees or stock imagery.

### Legacy pilots (kept, still tested)

`lead_engine.py`, `market_pipeline.py`, `website_review.py`, `autonomous_pipeline.py`, `evidence_fusion.py`, `evidence_index.py`, `domain_discovery.py`, `osm_crosscheck.py`, `overpass_pilot.py` are the original plumbing/electrical pilots and their GitHub Actions workflows. They are superseded by `wse` but unchanged in behavior (the only change makes the private-file check portable to Windows).

## Sources, licenses and terms

* Overture Maps Places, release 2026-11-18.0 ([docs](https://docs.overturemaps.org/guides/places/), [attribution](https://docs.overturemaps.org/attribution/)). Source-level provenance is retained per record.
* OpenStreetMap data via Nominatim (geocoding, [usage policy](https://operations.osmfoundation.org/policies/nominatim/)) and Overpass (discovery): © OpenStreetMap contributors, ODbL 1.0.
* Common Crawl web graph `cc-main-2026-sep-oct-nov` domain vertices ([web graphs](https://commoncrawl.org/web-graphs), [terms](https://commoncrawl.org/terms-of-use)). Used only as a list of existing domain names.
* The engine's live site checks identify as `WSEBot/1.0` and honor [RFC 9309](https://www.rfc-editor.org/rfc/rfc9309) robots rules. The campaign app's verifier identifies as `wse-campaign-app/1.0`, reads only a few home and contact pages per candidate site and does not consult robots.txt. In both, a site that refuses the request (401, 403, bot walls) is left unverified, never circumvented and never counted as absent.
* Optional, each only when its key is set: Google Places API ([policies](https://developers.google.com/maps/documentation/places/web-service/policies)), Serper, Brave Search API, Anthropic or OpenAI, Hunter, Resend, Twilio, Stripe ([terms](https://stripe.com/legal)), Cloudflare; DataForSEO (engine only, paid; [terms](https://dataforseo.com/terms-of-use)); Lighthouse 12.8.2 (Apache-2.0).

Compliance notes describe engineering guardrails, not legal advice; review CAN-SPAM, TCPA, state law and provider terms for your use.
