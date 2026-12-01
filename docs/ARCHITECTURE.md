# Architecture

The engine is a single Python package (`wse/`) backed by one private SQLite database. Every stage is idempotent and resumable: evidence rows are keyed by `(business, kind, strategy, subject)` and carry expiry times, so an interrupted run continues where it stopped. The original pilot scripts at the repository root (`lead_engine.py`, `evidence_index.py`, `domain_discovery.py`, …) are preserved unchanged in behavior and still tested.

```
Overture Places ──► snapshot (gz JSONL, private) ──► businesses ──► entity clusters
                                                          │
           Common Crawl domain graph (87M domains, Parquet, DuckDB)
                                                          ▼
   strategies: email_domain_v1 · cc_exact_v1/v2 · cc_builder_v1 · cc_fuzzy_v1 · dfs_listing_v1* · dfs_serp_v1*
                                                          │ candidate domains
                                                          ▼
   safe fetcher (robots, SSRF pinning, redirects, cache) ─► identity verifier ─► quality audit
                                                          │ evidence (append/upsert, TTL)
                                                          ▼
   benchmark (masked rediscovery, holdout, negative control) ─► absence model ─► learning (champion/challenger)
                                                          ▼
   independent audits (wse audit export/import; random = calibration, lead = per-lead verification, blinded controls)
                                                          ▼
   resolution (website state + verification tag) ─► scoring (gates + EV) ─► site factory (render + QA + Lighthouse)
                                                          ▼
   outreach (draft ─► human approval ─► sandbox/live send) ─► outcomes ─► payments ─► delivery/onboarding
                                                          ▼
   scheduler (cycles, lock, caps) · backups · health/alerts · dashboard
```
`*` paid, optional, budget-capped; currently blocked (provider account returns HTTP 402).

## Modules

| Module | Responsibility |
|---|---|
| `wse/config.py` | Markets, trade taxonomy (16 home-service groups, exact Overture categories), directory/social/free-mail lists, defaults; private override file `data/settings.json` |
| `wse/store.py` | SQLite (WAL) schema migrations (atomic per version), append-only `events` ledger enforced by triggers, `source_calls` accounting (latency, bytes, cost), evidence/labels, resumable job queue with leases, online backup |
| `wse/privacy.py` | Owner-only files (POSIX 0600 / Windows ACL via `icacls`), redaction |
| `wse/net.py` | Polite, safe HTTP: public-IP pinning per hop, RFC 9309 robots (4xx allow, 5xx/unreachable disallow, crawl-delay), bounded redirects/body/gzip, per-host interval, response cache with status-based TTLs, circuit breaker |
| `wse/sources/overture.py` | Market snapshot (atomic swap; failed refresh keeps the previous snapshot), ingestion, socials separated from websites, entity clustering (phone / name+city / corporate email domain; oversized shared keys ignored) |
| `wse/discovery/domains.py` | Local web-graph index build + exact slug variants + contained-core search |
| `wse/verify/` | HTML feature extraction; identity states (verified / probable / ambiguous / franchise / parked / redirect / access-denied / robots / dns / errors); objective quality checklist |
| `wse/benchmark.py` | Ground truth from independently verified listed sites; masked rediscovery metrics with Wilson CIs; shuffled-pair verifier control; calibrated absence model |
| `wse/learning.py` | Champion/challenger discovery policies (holdout McNemar, precision guard, verifier-FP guard, n ≥ 100), regression rollback, Beta-posterior segment conversion, Thompson-sampled offer experiments (sticky; uniform until data) |
| `wse/audit.py` | Independent web-search audits: worksheet export, validated import (whole file rejected on any error), audit labels that override (website found), confirm (`independent_audit`) or disqualify (closed / franchise / wrong trade) |
| `wse/resolve.py` | Website state per cluster (verified ok / poor, defunct listed, probable none, unresolved, pending) plus a `verification` tag (`model`, `independent_audit`, `audit_found_website`, …) |
| `wse/scoring.py` | Qualification gates and expected value ranking |
| `wse/sitegen/` | Content model (verified facts only), renderer (static, no external requests), static QA, Lighthouse, screenshots/visual diff, build registry |
| `wse/sales/` | Compliance (CAN-SPAM/TCPA guardrails, suppression), outreach lifecycle, payments (Stripe Checkout or sandbox), delivery/onboarding |
| `wse/ops/` | Scheduler cycles with lock and work caps, backups/restore, health/alerts, `e2e` sandbox drill on a copy of the store |
| `wse/report.py` | Generates `docs/BENCHMARKS.md` from the store (aggregates only) |
| `wse/dashboard.py` | Metrics and HTML dashboard from live data |

## Evidence rules (non-negotiable)

1. Absence is never inferred from missing data, failed requests or non-existent guesses. A cluster can only be `probable_no_website` after (a) every champion strategy has screened it, (b) every proposed domain has been verified with no blocking state, and (c) the absence model is calibrated from at least 50 independent ground-truth labels. It then carries `p_has_website`, the measured residual risk.
2. Blocking states include anything that *might* be the business's site: verified/probable/ambiguous matches, bot-blocked servers (401/403/429), robots-disallowed hosts, TLS or HTTP errors and timeouts on candidate domains, and (rule `blocking_v2`, learned from lead audit v3) a name-derived domain that redirects to a page still naming the business (acquisition, rebrand, franchise or the owner's site elsewhere). `benchmark.blocks()` is the single definition used by the benchmark, the absence model and resolution.
2a. Independent audits are the only route by which an absence claim becomes *verified*. Outreach may say "no website" only for `independent_audit` leads (`outreach.require_independent_absence_check`, default on). An audit that finds a working site blocks the lead but never downgrades a site the engine already verified. Lead audits mix in blinded controls with known, phone-verified sites so the auditor's miss rate is measured.
3. Only labels from whitelisted independent sources train or promote anything. Engine predictions are never written back as labels. Sandbox and Stripe test-mode outcomes are excluded from all learning.
4. Generated sites state only verified listing facts. QA blocks reviews, ratings, licenses, insurance, tenure, guarantees, "24/7", "free estimates" and similar claims, and checks every `tel:` link against the verified phone.

## Data boundaries

Raw business data, fetched pages, generated sites, outbox, backups, logs and the domain index live under `WSE_DATA_DIR` (default `./data`, Git-ignored, owner-only permissions). Persistent stores refuse to open in CI. Commands print aggregates only. Secrets come only from environment variables.
