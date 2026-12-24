# Campaign app: architecture, decisions and limits

The campaign app turns "region + profession" into a worked sales funnel: discover the operating businesses, verify which have no live website, build a preview website for each, enrich contacts and pitch them, then take replies and payments. Commands and setup are in the [README](../README.md); hosting on Cloudflare in [CLOUDFLARE_PAGES.md](CLOUDFLARE_PAGES.md).

It is built next to the evidence engine (`wse/`, `python -m wse …`) and reuses its parts (Overture reader, SSRF-safe fetching rules, identity checks, preview QA, CAN-SPAM and Stripe helpers) without changing the engine's behavior. The engine's CLI, its tests and the root pilot scripts keep working.

## Layout

```
api/                        FastAPI control plane (uvicorn api.main:app)
  main.py                   create_app(settings=None) -> FastAPI; the lifespan opens the database, migrates a
                            local SQLite file, starts the in-process queue and the scheduler (no REDIS_URL)
  auth.py, middleware.py    master key / device keys / loopback rule, CSRF origin check, CORS + Private Network
                            Access, security headers, access-log redaction
  routes/                   system (health, config), devices (pairing), campaigns, leads, messages, webhooks,
                            public pages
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
  cli.py                    python -m wse.app.cli campaign | status | professions | pair
  devices.py                pairing codes and device keys (hashed at rest), redeem, revoke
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
| `CLOSED`, `DISQUALIFIED` | none (terminal for all automatic work; a lead ruled out as `LOW_CONFIDENCE` or `UNRESOLVED` moves on when the owner answers its website question by hand, `states.settle_by_owner`) |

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
| `scheduler_tick` (fixed id) | every `SCHEDULER_INTERVAL_S` (default 60 s): re-enqueue `CREATED`/`RUNNING` campaigns (runs due verify retries and finishes campaigns), draft due follow-ups (approved at once for autopilot campaigns with auto-approve), settle interrupted sends, send approved due messages per campaign (dry run or live as the settings and the campaign say), run the autopilot, make the daily SQLite backup and prune old events once a day; it starts from the effective settings (dashboard values over the environment) |

Deterministic job ids make a duplicate enqueue a no-op while the job is queued or running, on both queues. Failing jobs are retried `MAX_RETRIES` times with jittered exponential backoff (`BACKOFF_BASE_S`, capped at 300 s); `PermanentJobError` fails at once. A suppressed lead found at preview time is disqualified (`SUPPRESSED`) and never retried. Every step goes through the state machine, so running a job twice changes nothing the first run did not.

Pitching is a separate, explicit operator action (`POST /api/campaigns/{id}/pitch` or the CLI's `--pitch dry_run`): it queues outreach for enriched leads that have none, re-renders pending messages before a live run, approves when asked, and sends what is due in the requested mode. DRY_RUN never builds a provider channel; messages are recorded as `SENT_DRY_RUN`. A campaign created with `dry_run: true` (the default) keeps its scheduled sends dry even after the global switch is turned off, until a live pitch (which requires an empty blocker list) switches that campaign to live.

## API surface

`api/main.py` (`create_app(settings=None)`); JSON timestamps are ISO-8601 UTC and ids are 32-character hex strings.

| Route | Purpose |
|---|---|
| `GET /api/health` (public) | `{ok, db, queue, dry_run, version, pairing}` (`pairing`: this engine accepts pairing codes) |
| `POST /api/pair` (public, origin-checked, rate limited) | `{code, name?}` -> `{token, device}`: redeems a pairing code for a new device key (400 invalid, 410 expired or used, 429 locked with `Retry-After`) |
| `POST /api/devices/pairing-code`, `GET /api/devices`, `DELETE /api/devices/{id}` | make a pairing code (15 minutes, single use); list connected devices (newest first, `current` marks the caller); revoke one |
| `GET /api/config` | dry-run and approval flags, professions, which providers are configured (booleans only), `live_ready` and `live_blockers`, `features` (what this engine serves beyond its first version) |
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
| `GET /api/leads/today` | whom to contact first, across campaigns: checked, previewed, not contacted yet, each with the reason in plain words, its newest letter or call script and the owner's marks (`limit` 1-100). Ordered by observed facts only, never by a chance of success |
| `GET /api/leads/to-check`, `POST /api/leads/{id}/site-check` | businesses the free checks could not settle, with a search link the owner opens by hand; `{result: no_website \| has_website, url?}` records the answer (409 when the business is not waiting, is on the do-not-contact list or is handled by another campaign) |
| `POST /api/leads/{id}/mark` | `{mark: seen \| called \| none \| not_interested}`: the owner's note; only `not_interested` changes the lead (ruled out for every campaign, waiting messages cancelled) |
| `GET /api/leads/{id}` | lead detail: transitions, evidence, preview versions, messages, conversions (with what the prospect wrote) |
| `POST /api/leads/{id}/rebuild-preview` | queue a rebuild (for example after changing `PREVIEW_BASE_URL`) |
| `POST /api/leads/{id}/reply-outcome` | `{outcome: handled \| won \| not_interested \| opted_out, note?}`: what came of a reply (closes its inbox item; 409 when it does not fit the lead's state) |
| `POST /api/leads/{id}/opt-out` | `{note?}`: an unsubscribe request received by hand (any state; suppresses the lead, its addresses and phone) |
| `POST /api/leads/{id}/delivered` | `{note?}`: a paying customer's website was delivered (closes "New customer: deliver their website") |
| `GET`/`PATCH /api/settings`, `GET /api/setup` | dashboard-managed settings (secrets write-only) and the setup checklist |
| `GET`/`PATCH /api/autopilot`, `POST /api/autopilot/run-now` | autopilot configuration, status, queue and history; start the next due campaigns now |
| `GET /api/system`, `POST /api/system/test-alert`, `POST /api/system/backup` | engine health, recent errors, a test alert, a backup now |
| `GET /api/overview`, `/api/activity`, `/api/attention`, `/api/leads`, `/api/messages`, `/api/revenue` | the dashboard's read-only insights across campaigns |
| `GET /config.json` (public) | `{"api_url": ""}`: the dashboard served by the engine talks to its own origin |
| `GET /api/campaigns/{id}/export?format=csv\|json` | every lead as a download (CSV formula-injection safe) |
| `POST /api/webhooks/reply`, `POST /api/webhooks/stripe` (public, signed) | inbound replies, bounces and complaints; Stripe payments |
| `GET /`, `/static/*`, `/preview/{slug}/…`, `/claim/{slug}`, `GET`/`POST /u/{token}` (public) | UI, previews, claim page, one-click unsubscribe |

## Phase 7: autopilot, dashboard settings and what still needs you

### Autopilot (`wse/app/autopilot.py`)

One configuration (`PATCH /api/autopilot`): areas, trades, `max_leads_per_campaign` (60), `max_running` (1-3), `daily_new_campaigns` (1-20), `refresh_days` (1-180, 30), `pitch_after_complete` (on), `auto_approve` (off) and `paid_budget_usd_per_day` (0). Every scheduler tick, in the API process or the ARQ worker, runs `autopilot_tick` under a lease (compare-and-set on `system_state`, 10 min), so two processes never tick at once and a tick killed half way leaves nothing half-written.

* **Starting.** While fewer than `max_running` autopilot campaigns run (one that has been through every business and only repeats the checks of at most a quarter of them does not count: `holding_ids`) and fewer than `daily_new_campaigns` started today (UTC), the next due area x trade pair starts: never searched first, in the configured order, then the oldest last search older than `refresh_days`. A pair whose last campaign **failed** (often a short network outage) is retried after 1 h, then 6 h, then 24 h, never later than `refresh_days`, and the status says so. Campaigns are created like `POST /api/campaigns` with `limits.max_leads`, a hidden `limits["_autopilot"]` marker and an `autopilot_runs` row in the same transaction, then enqueued (a lost enqueue is resumed by the next tick).
* **Refreshing.** Discovery of an autopilot campaign skips businesses an earlier campaign of the same trade already holds in that area (matched on the dedupe key and every source id), except leads that ended unconfirmed (`LOW_CONFIDENCE`, `UNRESOLVED`), so a refresh verifies, previews and pitches only new businesses and spends nothing on known ones.
* **Business registry (every campaign, `wse/app/registry.py`).** Each lead is linked to one `businesses` row through its identity keys (`business_keys`: the dedupe key and every `src:<source>:<id>` key; a key belongs to exactly one business, and a lead whose keys bridge two businesses joins them into the older one). Every effect only holds a business back, so a wrong match can lose a lead but never cause contact:
  * discovery does not add a business another campaign holds: being worked on, contacted, opted out (`OPTED_OUT`, `SUPPRESSED`, `BOUNCED`, `MANUAL` "not interested": for good) or ruled out within `REUSE_DAYS` (90; a website, closed, chain). Unconfirmed verdicts (`LOW_CONFIDENCE`, `UNRESOLVED`, `DUPLICATE`) and never-worked leads of cancelled or failed campaigns do not hold it. Counted as `registry_known` in the discovery summary;
  * a lead suppression on any lead of the business covers its leads in every campaign (outreach, preview build and publish); a paying customer's welcome email is exempt;
  * an active sequence on any lead of the business blocks a first touch from another campaign (`DUPLICATE`, `match: business`);
  * the lead page lists the same business in other campaigns.

  Leads stored before migration 0005 are linked by the scheduler's first tick, before it sends anything.
* **Pitching.** When an autopilot campaign completes and `pitch_after_complete` is on, it is pitched: **live only when DRY_RUN is off and every live blocker is clear**, otherwise as a practice run (`dry_run`). Its first touches are approved when `auto_approve` is on or REQUIRE_APPROVAL is off; otherwise they wait for the owner. Each run is claimed with a compare-and-set on `autopilot_runs.outcome` (`pitching`), so a campaign is pitched once; a pitch that crashed is retried after 30 min. Outcomes: `pitched` (live), `rehearsed` (practice mode), `blocked` (live wanted but blocked), `completed` (pitching off), `failed`, `cancelled`.
* **Going live after practising.** Once DRY_RUN is off and nothing blocks live sending, every `rehearsed` or `blocked` campaign is pitched again, live: the live pitch queues a live first touch for each business that was only rehearsed, so businesses found while practising are contacted (history: "You are live: pitching N campaigns rehearsed in practice mode for real now"). New campaigns are then created live, so the pipeline's duplicate check ignores practice history.
* **Resumed campaigns.** A failed or cancelled autopilot campaign the owner resumes is handled like a new one when it completes (history entry, pitch, approval).
* **Follow-ups and welcome emails.** With `auto_approve` on, the scheduler approves the follow-ups (touch 2 and later) and after-sale welcome emails of autopilot campaigns right after drafting them (`approve_drafts`), in the mode the campaign sends in; messages put back for a human and leads whose website claim is being re-checked still wait.
* **Paid budget.** Google Places, Brave, Serper and Hunter are used by autopilot campaigns only while today's paid cost of autopilot campaigns (verification evidence and discovery cost) is below `paid_budget_usd_per_day`. With 0 the campaign limits exclude the Google source and every run drops the paid keys and web search; with a budget each run re-checks it and drops them once it is spent (a run already working may finish its batch, so the budget can be exceeded by one run's lookups). Hunter reports no price per lookup, so it follows the same on/off switch without being counted in dollars. AI copywriting is outside the budget. Setup shows a warning when a search key is saved but the budget is 0.
* **History** (`app_events`, `source="autopilot"`): started, completed, failed, pitched, blocked, budget, paused, resumed; events written in one tick keep the order they were written in. Failures are kept as recent errors (`GET /api/system`) and never stop the loop.

### Settings in the dashboard (`wse/app/settings_store.py`)

Effective settings = environment and `.env`, with the dashboard's values (`app_settings`) on top. Not editable from the dashboard: `DATABASE_URL`, `REDIS_URL`, `API_TOKEN`, `CORS_ORIGINS`, `SECRET_KEY` (a wrong value could lock the owner out, and they need a restart anyway). Secrets are Fernet-encrypted with a key derived from `SECRET_KEY`, or read from `<data dir>/secret.key`, created on first use inside a private staging folder and owner-only before the key is written; a `secret.key` that another account owns or can read is refused, never adopted. Secrets are write-only and audit rows hold the changed keys only.

How a change reaches every process, with no restart: `PATCH /api/settings` refreshes the API process at once and other API processes re-read within 2 s; every `campaign_run`, `preview_rebuild` and `scheduler_tick` job (in-process queue or ARQ worker) layers the dashboard values on when it starts. A run job already working keeps the values it started with until it ends; the scheduler starts a new run for each running campaign every tick. A worker on another machine needs the same `SECRET_KEY` to read saved secrets.

Turning Practice mode (DRY_RUN) off is refused with 409 and the blockers until everything live sending needs is in place with the new values applied.

### Alerts, backups and system health

* **Alerts** (`ALERT_WEBHOOK_URL`, a secret): one JSON POST (`title`, `message`, `text`, `content`, `kind`, `url`, `allowed_mentions`) on a reply, a payment, a failed campaign, live sending blocked for the autopilot and a failed backup; an ntfy topic link gets ntfy's JSON publishing format. Business names are escaped for Slack and Discord (no mention pings, no masked links). The link must be https, or plain http on the owner's own network; loopback, link-local, metadata and reserved addresses are refused when it is saved and again (after resolving the name, with the connection pinned to the checked address) before every post. The link never reaches a log: the request logs of httpx and httpcore are redacted during the post, and the worker keeps them at WARNING. A failed alert is kept as a recent error ("Alerts are not reaching you") and turns the Setup alerts step into a warning until a test alert gets through.
* **Backups**: SQLite only, once a day (claimed once across processes) and on demand, into `<data dir>/backups/`, newest 14 kept. `secret.key` is not in the backup: keep a copy of it (or `SECRET_KEY`) with the backups. PostgreSQL is skipped with a clear status. Old error and backup events are pruned once a day on any database.
* **System** (`GET /api/system`): uptime, database kind and size, queue, last scheduler tick, autopilot state, backups and up to 20 recent secret-free errors.

### After a sale

A recorded Stripe payment closes the lead, cancels its unsent pitches, alerts the owner and queues one welcome email (`welcome:<lead id>`: the site is being prepared; reply with the domain you want and any changes; no promises of timing or results). It goes through every normal gate (dry run, approval, send window, daily cap, suppression, footer) and is sent even when the campaign was cancelled, because the customer paid. "New customer: deliver their website" stays in the Inbox until the owner presses *Mark delivered* (`POST /api/leads/{id}/delivered`, idempotent). A sale made outside Stripe is recorded with the reply outcome `won`, which opens the same item (no welcome email: the owner is already in touch).

### Pilot safety rails (December 2026)

* **Pitch mailbox (`wse/app/outreach/mailbox.py`).** Every 5 minutes the scheduler reads the SMTP mailbox over IMAP,
  read-only, and passes on only bounces and mail from addresses the engine emailed (`concerns_outreach`). Bounces
  suppress the address, spam complaints (ISP feedback reports) and opt-out replies suppress the contact, other
  replies stop the follow-ups. Going live with SMTP needs `IMAP_HOST`.
* **Bounce/complaint breaker (`wse/app/outreach/reputation.py`).** Live pitches pause while the last 7 days show 3+
  bounces above 2 % of pitch emails, or a spam complaint above 0.1 %. A paying customer's welcome email still goes.
  The owner is alerted once; the pause lifts as the window moves on.
* **Practice backlog.** A live first pitch made from a practice-mode draft is marked `PRACTICE_BACKLOG` and only the
  owner's own approval sends it, whatever REQUIRE_APPROVAL or autopilot auto-approve say.
* **Stale verdicts.** A live first pitch whose newest website-check evidence is over 21 days old is held and the
  lead is re-checked first.
* **Safety switches.** `DAILY_SEND_CAP` is at most 200 (one warmed-up mailbox). Turning off practice mode or
  approval, or raising the daily limit, alerts the owner.
* **Money.** Unset `PAID_SPEND_CAP_USD_PER_DAY` means $0: no paid call. In practice mode only a Stripe test-mode
  Payment Link (`buy.stripe.com/test_…`) is offered. DataForSEO was removed and a test bans it.
* **CI.** The legacy pilot workflows that call Overture, Overpass or the web run only when started by hand.

### What still needs you

The engine finds, verifies, builds, pitches, follows up and records payments on its own. These steps need a person, and each shows up in the Inbox (`GET /api/attention`) when it is due:

| Inbox item | What to do |
|---|---|
| `approval`: emails waiting for approval | Approve the batch (REQUIRE_APPROVAL is on by default; the autopilot's *Approve messages automatically* covers its own pitches, follow-ups and welcome emails). |
| `reply`: a prospect replied | Answer them from your own inbox, then record what came of it: *handled*, *won*, *not interested* or *unsubscribe*. |
| `call`: businesses to call | Phone-only businesses (no cold SMS): call, then record reached, interested, not interested, do not contact or no answer. |
| `new_customer`: deliver their website | Build and publish the paying customer's site on their domain, then press *Mark delivered*. |
| `delivery_unknown`: a send whose outcome is unknown | Check your email provider's log, then mark it delivered or not delivered (never retried automatically). |
| `campaign_failed` | Read the reason; resume the campaign (the autopilot retries a failed area and trade on its own after 1 h, 6 h, 24 h). |
| `setup`: going live is blocked | Finish the Setup steps it lists. |

Once, at the start: fill in Setup (business details, email sender with its webhook, payments, a public https address for the engine, for example a Cloudflare Tunnel), choose areas and trades for the autopilot, and switch Practice mode off when Setup says you are ready. An unsubscribe request that reaches you by hand (a reply in your own inbox, a call) is recorded on the business's page (`POST /api/leads/{id}/opt-out`); one that arrives through the unsubscribe link or the reply webhook is applied automatically.

## Security model

* **Authentication.** Every `/api/*` route except health, `POST /api/pair` and the webhooks accepts `Authorization: Bearer <API_TOKEN>` (the master key, compared in constant time) or a device key. Without `API_TOKEN`, requests without a valid key are served only when they come from the same machine: the TCP peer must be 127.0.0.1 or ::1, the `Host` header must name a loopback host (so a DNS-rebinding page cannot pass) and no proxy forwarding header may be present (so a local reverse proxy or tunnel is refused); others get 403 and a message to set `API_TOKEN`. Docker Compose requires the token, because container traffic never comes from loopback.
* **Pairing and device keys.** A pairing code is 8 symbols from a 31-symbol alphabet without look-alikes (`XXXX-XXXX`, about 40 bits), valid 15 minutes (CLI `pair --minutes` 1 to 60, the server installer prints a 30-minute one), single use (redeemed with one conditional `UPDATE`, so two devices cannot both win), at most 5 open at once, and stored only as a SHA-256 hash. Redeeming one (`POST /api/pair`, no key needed, origin-checked) returns a new device key `wsed_...` once; the engine keeps only its SHA-256 hash, the device's name (from the browser, e.g. "Chrome on Windows") and when it was added and last used. Device keys work whether or not `API_TOKEN` is set, are revoked one by one (`DELETE /api/devices/{id}`, refused at once). Failed redeems are limited per client address (5; an IPv6 client counts as its /64) and in total (1000) per rolling 15 minutes, callers already signed in are not limited (429 with `Retry-After`); behind a reverse proxy the client address is the rightmost `X-Forwarded-For` entry, trusted only when the peer is in `TRUSTED_PROXIES` (the VPS compose file lists the private networks; forwarding headers still disable the loopback rule). The event log records codes created, devices paired and revoked, never codes, keys or hashes. No page displays a key: the connect screen and **System > Devices** show codes (short-lived) and device names only.
* **Event stream.** The event stream uses the same header (the UI reads it with `fetch()` streaming, because `EventSource` cannot send headers), so the token never appears in a URL.
* **Cross-site requests.** A state-changing request (POST, PATCH, PUT, DELETE) that carries an `Origin` header must come from the API's own origin or one `CORS_ORIGINS` allows (next point), whatever the authentication mode. Request bodies are limited to 1 MiB.
* **CORS.** Off by default (same origin). `CORS_ORIGINS` lists exact origins; only those get CORS headers, plus, when `API_TOKEN` is set, the deployment and branch addresses (`https://<label>.<project>.pages.dev`) of a listed Cloudflare Pages project (methods GET, POST, PATCH, DELETE, OPTIONS; headers Authorization and Content-Type), and for them preflights also answer Private Network Access (`Access-Control-Allow-Private-Network: true`), so a UI on `https://<project>.pages.dev` can reach an API on localhost (Chrome 142 and later ask the user for local network access instead). Credentials are a bearer header, not cookies, so a foreign page cannot ride on a logged-in browser.
* **Previews.** Self-contained pages (inline CSS, no scripts) served with `X-Robots-Tag: noindex, nofollow`, `Referrer-Policy: no-referrer` and `Content-Security-Policy: default-src 'none'; style-src 'unsafe-inline'; img-src 'self' data:; …; form-action 'none'; frame-ancestors 'self' <the origins CORS allows>` (the UI may frame them, nothing else). The Worker export sends the same kind of headers with `frame-ancestors 'none'`. A disqualified or suppressed lead's preview answers 404. Slugs are `<name>-<city>-<8 hex>`, the hash derived from the campaign's random id: unlisted and hard to guess, but not a secret.
* **Claim page.** `GET /claim/{slug}` only shows the business, the price and a button, so link scanners change nothing; the button (`POST /claim/{slug}`) records one `CHECKOUT_STARTED` event per lead and day and redirects (303, no referrer) to a Stripe Checkout Session, the Payment Link or the booking page; card data never touches the app.
* **Billing after the sale** (`wse/app/outreach/billing.py`). Renewals (`invoice.paid` after the first invoice), failed renewals, ended subscriptions (`customer.subscription.deleted`), refunds (`charge.refunded`, cumulative per charge, so a redelivered event never subtracts twice) and chargebacks (`charge.dispute.created` / `.closed`) are recorded on the customer, matched by the `lead_id` metadata the checkout puts on its payment or subscription, else by the payment intent, subscription or customer id of an earlier payment. Revenue in the dashboard is net of refunds and lost chargebacks; monthly recurring revenue counts subscriptions Stripe has not ended. A full refund or lost chargeback cancels an unsent welcome email and clears the "deliver their website" item. Test-mode events never touch a real business.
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

* **Absence verification is weaker without a search key.** Then a lead becomes `ACTIVE_NO_SITE` only when a name-derived candidate page was read and judged; otherwise its confidence is capped at 45 and it is disqualified as `LOW_CONFIDENCE` (19 of 57 leads in the keyless Austin plumber smoke run, which ended with 2 previews). Two free ways settle more of them. The owner looks a business up by hand (`GET /api/leads/to-check`). Or the server holds a **domain book** (`wse/app/verify/domainbook.py`, built once with `sudo sales-engine domain-book`): every domain of the Common Crawl list whose name contains a trade word, searched for the business's name; a match is opened and judged like every candidate, and a business with none counts as checked. That is evidence, not proof: a site with another name, or newer than the list, is missed. In this project's own audit of a similar free check, 6 of 30 cleared businesses did have a website (`docs/BENCHMARKS.md`), so such leads stay `free_checks_only` and their messages never say "no website". A social-only verdict can still reach `ACTIVE_NO_SITE` without search. Sites that refuse bots (401, 403) stay unverifiable, never "absent". The verifier does not read robots.txt; it fetches a few home and contact pages per candidate.
* **Campaigns finish only after retries.** A campaign is `COMPLETED` once every lead is decided, and a site that fails transiently is retried after about 1, 5 and 30 minutes. Everybody else is finished before: the campaign then reports `settling` (how many still wait, how many are ready), its leads can be worked on, and it no longer holds up the autopilot's next campaign.
* **Coverage is the sources' coverage.** Overture and OSM miss some businesses, especially new or home-based ones; Google only confirms what they list.
* **Region size.** Areas above 2.5 square degrees need `allow_large_region`; Overpass may time out on dense metros (`osm_timeout_s`), in which case Overture alone carries the campaign and the source report says so.
* **PostgreSQL paths without a server.** The send-cap claim's `pg_advisory_xact_lock` and the ARQ queue against a real Redis are tested with fakes and compiled SQL only; migrations render for PostgreSQL offline in CI.
* **Docker** files were checked structurally, not built or run, where they were written.
* **Screenshots** need Playwright or a local Chrome/Edge; the Docker image has neither, so pitches there go out without a screenshot.
* **Legal.** Storing a closure reason derived from Google's `businessStatus` may count as derived content under Google's terms; it needs an operator or legal decision. Compliance code encodes engineering guardrails, not legal advice.

## Baseline

Before this work (2026-11-30, branch `campaign-app` from `wse-evidence-engine`): `pytest` reported 201 passed (plus 23 subtests). The engine's entry points (`python -m wse …`, the root pilot scripts) are unchanged.
