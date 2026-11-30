# Implementation ledger

Status legend: **Validated** = implemented and exercised against real data or an executed end-to-end run; **Tested** = implemented with offline unit tests, not yet exercised with real external counterparts; **Partial** = validated, but short of the stated target; **Blocked** = cannot proceed without the external action listed; **Pending** = not done.

Baseline inherited: commit `9c94297` (plumbing/electrical pilots, 71 tests, 0 independently verified leads). Current: 165 tests passing (offline, synthetic fixtures); numbers below come from `docs/BENCHMARKS.md`, which `python -m wse report` regenerates from the store.

## A. Discovery and verification

| Item | Status | Evidence |
|---|---|---|
| Scalable name→website discovery without per-lead APIs | **Validated** | Local index of 87,137,392 domains (Common Crawl web graph, Sep–Nov 2026) in a 489 MB Parquet file, plus 7.8 M site-builder subdomains; 4,636 clusters screened in seconds |
| Independent benchmark of discovery | **Validated** | 1,579 businesses whose listed site was live-verified; masked rediscovery; holdout 484. Champion `challenger_v2`: verified recall 62.8 %, screening recall 83.1 % (81.2–84.9 %), domain precision 95.2 % |
| Expanded trades and markets | **Validated** | 16 trade groups, 6 Ohio metros, 21,178 listings / 19,066 clusters (Overture 2026-11-18.0) |
| Entity resolution and deduplication | **Validated** | Union-find on phone, name+city, corporate email domain; oversized shared keys (call centers) excluded |
| First-party identification | **Validated** | Phone + name corroboration; negative control 0 false matches in 394 shuffled pairs (upper bound 1.0 %) |
| Distinguish existing / poor / defunct / probable-none / unresolved | **Validated** | `wse.resolve` states plus a `verification` tag; absence needs completed screening plus a calibrated model |
| Absence calibration by independent random audit | **Validated** | Seeded random audit of screened-clear clusters: 6/30 had a website (20 %, CI 9.5–37.3 %); decision value = max(model 15.1 %, audit 20 %) ≤ 30 % gate |
| **Independently verified qualified leads (target 100)** | **Partial: 49** | 49 qualified absence leads confirmed by independent web-search audit (v1–v3), plus 316 qualified leads with a phone-verified poor website. Lead audit v3 included blinded controls (2/2 known sites found). Remaining worksheet exported (`data/audits/`). See blockers |
| Audit-derived blocking rule (`blocking_v2`) | **Validated** | Audit v3 found a name-derived domain redirecting to an acquirer; such redirects that still name the business now block absence claims. Screening recall 82.8 → 83.1 %; 3 audited leads moved to unresolved (conservative) |
| Operating status and legitimacy | **Validated** (partial coverage) | Overture status/confidence/datasets feed gates; audits add closed / franchise / wrong-trade disqualifiers. No registry check (see blockers) |
| Evidence provenance | **Validated** | Every evidence row: source, strategy, subject, state, detail, run id, expiry; append-only event ledger |
| Robots/SSRF-safe crawling at scale | **Validated** | RFC 9309 semantics, IP pinning per redirect hop, total deadline, separate page cache; 42,423 live fetches, $0 |
| Paid search/listing verification (DataForSEO) | **Blocked** | Adapter with $5 hard cap implemented and tested offline; the provider (direct API and connector) returns HTTP 402: no account balance |
| Automated web-search audits | **Blocked** | Assistant WebSearch backend fails (model configuration error); Bing returns unrelated results to scripted batches, so the audit stopped rather than circumvent it |
| OSM / Overpass / Geofabrik cross-check | Pending | Legacy pilot retained; not integrated as a strategy |

## B. Self-improving intelligence

| Item | Status | Evidence |
|---|---|---|
| Record decisions, sources, failures, cost, latency | **Validated** | `events`, `source_calls` (buffered), `runs`, dashboard |
| Precision / recall / CIs / holdout | **Validated** | Wilson CIs; 70/30 deterministic dev/holdout split |
| Champion/challenger with significance and guardrails | **Validated** | Exact McNemar on holdout; precision and verifier-FP guards; `challenger_v2` promoted; fuzzy challenger held (p = 0.21, precision lower bound regressed) |
| Automatic rollback | **Validated** | Floor recorded at promotion; review reports healthy (screening 83.7 % vs floor 79.7 %) |
| Learning from independent audits | **Validated** | Audit labels override, confirm or disqualify leads; the audit-found redirect pattern became `blocking_v2` |
| Feedback-loop prevention | **Tested** | Whitelisted independent label sources; engine output never becomes a label; sandbox/test outcomes excluded; lead audits never used as calibration |
| Learning from customer responses and sales | **Tested** | Beta posteriors per segment, Thompson-sampled offers; **no real outcomes exist yet** |

## C. Opportunity intelligence

| Item | Status | Evidence |
|---|---|---|
| Qualification gates and EV ranking | **Validated** | 1,761 qualified (A 441 / B 989 / C 331) after the first scheduled cycle; verified leads rank first everywhere |
| Absence claims gated on independent verification | **Validated** | `outreach.require_independent_absence_check` (default on); e2e drill and unit test |
| Calibrated purchase probability | Pending (data) | Priors are explicit assumptions until ≥ 20 contacted leads per segment have outcomes |

## D. Website factory

| Item | Status | Evidence |
|---|---|---|
| Personalized, accessible, local-SEO sites | **Validated** | 303 previews (all verified leads first), 303 QA-passed; static, no external requests, JSON-LD, sitemap, sticky call bar |
| Automated QA (structure, SEO, a11y, contrast, links, banned claims, NAP) | **Validated** | Runs on every build; claim scan now ignores the verified business name ("North Star …") but still blocks body claims |
| Lighthouse | **Validated** | 8 real-lead previews: performance, accessibility, best practices 100; SEO 100 excluding the intentional preview `noindex` |
| Visual regression | **Tested** | Desktop screenshot + Lighthouse mobile screenshot; Pillow diff against baseline |
| Private demo deployment | **Tested** (mocked API/Wrangler, real processes and local HTTP) / Blocked for hosting | `export-demos` writes unlisted token paths under the shared `site-shell/` root (noindex, real 404, no-referrer headers). `--upload` checks the project through the Cloudflare API first (refuses Git-connected projects and hosts the project does not serve), deploys to its production branch explicitly, smoke-checks the live site, and live outreach links only to the latest verified upload. Not yet run against Cloudflare: needs your API token for a separate Direct Upload project ([CLOUDFLARE_PAGES.md](CLOUDFLARE_PAGES.md)) |
| Git-connected Cloudflare Pages build | **Validated** | Failed with ENOENT (no `package.json`). Now `npm run build` publishes only the noindex `site-shell/`. Merged to `main` in PR #2 (`7c25621`); the production build succeeded and the live production site was checked: noindex/no-referrer headers on every response, real 404s, repository files not served |

## E. Sales and revenue

| Item | Status | Evidence |
|---|---|---|
| End-to-end sandbox workflow | **Validated** | `python -m wse.ops.e2e` on a copy of the store: 13/13 safeguard checks (draft → named approval, wildcard batch refused → sandbox send → opt-out, DSN bounce without In-Reply-To, interested reply quoting the template → follow-ups in their own batch → order → forged webhook rejected, signed test webhook accepted → delivery → idempotent replays); all 25 placeholder drafts from the production cycle refused for live send |
| Compliant outreach (CAN-SPAM identification, address, opt-out; no automated calls/SMS) | **Tested** | Drafts validated; live send needs operator identity + three switches |
| CRM lifecycle, follow-ups, suppression, inbound opt-out/bounce | **Validated** (sandbox) | Drill and unit tests |
| Offer experiments | **Tested** | Sticky Thompson sampling |
| Payments | **Validated** (sandbox) / Tested (Stripe) | Sandbox provider and Stripe-format signed webhooks exercised; live Stripe refused without `WSE_PAYMENTS_LIVE=1` |
| Delivery and onboarding | **Validated** (sandbox) | Final indexable build + QA gate + package with HANDOFF.md |
| Real outreach / real revenue | **Blocked** | Requires your operator identity, sending domain/SMTP, preview hosting and your approval per batch |

## F. Production infrastructure

| Item | Status | Evidence |
|---|---|---|
| Durable private storage, migrations, WAL | **Validated** | Schema v3 migration applied in place; owner-only ACL on Windows / 0600 on POSIX |
| Scheduled execution, locks, resumability, caps | **Validated** | Full `wse run` cycle on the production store: 19 stages ok in 18.5 min (≈2,400 live verifications, pending clusters 10,731 → 9,275, 15 sites, 25 drafts awaiting approval, backup, dashboard, health) |
| Retries, circuit breakers, rate limits, caching | **Validated** | Per-host interval, crawl-delay, one retry on resets, TTL cache |
| Backups and disaster recovery | **Validated** | Integrity-checked online backups each cycle; real drill: a 101 MB production backup restored into a separate directory in 4 s, `integrity_check` ok, row counts equal to the backup point, append-only trigger intact. RPO = one cycle |
| Monitoring and alerts | **Validated** | `wse health` (exit 2 on critical), alerts log, optional webhook |
| Dashboard from real data | **Validated** | `wse dashboard` |
| Secrets/raw data out of Git and CI | **Validated** | `.gitignore`, CI guard step, stores refuse to open in CI; tracked files scanned before commit |
| Always-on host | Pending (yours) | Runs on any machine with cron/Task Scheduler; not provisioned |

## Security review (independent, 2026-11-29)

An independent review of the fetcher, payments, outreach, compliance and privacy modules reported 14 issues; each was confirmed in the code, fixed and covered by `tests/test_hardening.py`:

| Area | Fix |
|---|---|
| SMTP | STARTTLS now uses a verifying `ssl.create_default_context()` (was unverified) |
| CAN-SPAM | Live send re-validates every stored message: operator placeholders or a missing configured postal address block it; follow-ups are validated when drafted |
| Opt-outs/bounces | List-Unsubscribe carries the outreach id; unmatched "unsubscribe" mail suppresses the sender; DSN bounces are matched via Final-Recipient; quoted original text no longer triggers false opt-outs |
| Lifecycle | Sandbox sends never count as real touches once live; batch approval is exact (no `%`); follow-ups get their own batch, outbox files and approval; control characters in names cannot break headers |
| Payments | Setup + monthly offers create a subscription with a one-time setup item (monthly was not billed); deterministic order ids under the idempotency key; keys scoped to mode; expired checkouts are not replayed |
| Fetcher | A watchdog shuts slow-trickle sockets at the deadline (with a whole-fetch budget across hops/retries); RFC 9309 robots matcher (longest match, `*`, `$`) replaces the stdlib parser; invalid IDNA hosts are `bad_url`; truncated cache entries are not served for larger limits |
| Privacy | Windows check is an allowlist (current user, SYSTEM), honors the `icacls` exit code, and removes any other explicit ACEs |

## Blockers that need you

1. **Independent verification beyond 49 leads**: either add balance to the DataForSEO account (the $5 cap stays enforced), fix the assistant WebSearch backend, or complete the exported worksheet yourself (`python -m wse audit import --file … --source operator_audit_v1`).
2. **Operator identity and sending**: business name, postal address, reply address, SMTP/sending domain in `data/settings.json` and environment.
3. **Preview hosting**: a Cloudflare API token (Account → Cloudflare Pages → Edit) and account ID for a separate, neutrally named Direct Upload project or a custom domain ([CLOUDFLARE_PAGES.md](CLOUDFLARE_PAGES.md)). The Git-connected project only serves the repository's noindex shell.
4. **Payments**: Stripe account; test keys first, then `WSE_PAYMENTS_LIVE=1` when you decide to go live.
5. **Always-on host**: Task Scheduler/cron entry from RUNBOOK §2 on a machine that stays on.
