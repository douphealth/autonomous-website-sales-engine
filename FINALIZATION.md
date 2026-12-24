# Finalization — branch `finalization`

Base: `de7de20` (main, deployed on the VPS on 2026-12-11). Nothing on this branch is merged or deployed.

Evidence labels: **synthetic** = local tests/benchmarks on generated data; **VPS read** = read-only check of the live server; **live** = real provider or customer traffic (none yet).

## Confirmed defects and fixes

| Issue | Files | Fix | Validation | Measured change | Status |
|---|---|---|---|---|---|
| SSE test flaky on PostgreSQL CI | `tests/app/test_phase6_api.py` | Drive the generator: snapshot → wait for keepalive → finish campaign → read to end. No sleeps; same assertions. | 5/5 runs pass; fails when keepalives are removed | flaky → deterministic | Fixed (`6b77909`) |
| LLM reply classifier and Hunter called with no budget reservation | `outreach/intent.py`, `outreach/inbound.py`, `enrich.py`, `spend.py` | Reserve before each call; inbound handling runs in its own spend scope; on `BudgetExceeded` fall back to rules / skip Hunter | `tests/app/test_spend_budget.py` (18 pass) | $0 cap now blocks these calls | Fixed (`155b5ae`) |
| Stale `reserved` rows never reconciled | `spend.py`, `scheduler.py` | Scheduler sweep marks reservations older than 10 min `unknown` (amount kept, counted) | regression test | reports no longer show crashed calls as pending forever | Fixed (`155b5ae`) |
| Cancelled search left `reserved`; copywriter charged requests never sent | `verify/search.py`, `previews/copywriter.py` | Settle by outcome: not-sent → release, cancelled/unknown → `unknown` | regression tests | — | Fixed (`155b5ae`) |
| Each lead held a DB connection through all network work → pool exhaustion | `pipeline.py` | Release the session before network stages; reopen to write | regression test fails on old code; synthetic: 20 leads, 3 s site check, default pool | 5/20 leads crashed, 156 s → 0 crashed, 33 s | Fixed (`ac29085`) |
| Lead crashing in a task left no error record | `pipeline.py` | Record the error on the lead | regression test | — | Fixed (`ac29085`) |
| Dashboard counted practice (DRY_RUN) pitches as real | `insights.py`, `api/routes/insights.py`, `api/static/` | Real and practice counts separated; API carries both | API-level test | — | Fixed (`4892b9f`) |
| Attention endpoint re-read lifetime payments; inbox duplicate request; polling while tab hidden; overlapping refreshes | `insights.py`, `api/static/js/` | Narrower queries; single request; visibility-aware polling; in-flight guard | UI + insights tests | synthetic 10× data: 458 → 338 ms, 22,518 → 13,375 rows read | Fixed (`fb24139`) |
| Scheduler tick loaded full evidence JSON for every pitched lead | `pipeline.py` | Select only the two needed JSON keys in SQL | pipeline tests | synthetic 3,000 leads: idle tick 220 → 119 ms; 20-lead tick 844 → 569 ms | Fixed (`d92865e`) |
| Cloudflare deploy rewrote every key every run (free plan: 1,000 KV writes/day); no retry on 429/5xx | `previews/cloudflare.py` | sha256 in key metadata; skip unchanged keys unless expiry is within half the TTL; bounded backoff retry on 429/5xx | Cloudflare tests | unchanged previews: N writes → 0 | Fixed (`87ec64d`, `280b6dd`) |

## Not done (code-level, deliberately deferred)

- **Cross-campaign verdict cache** (same business re-verified in each campaign): done for settled businesses by the business registry (migration 0005, `wse/app/registry.py`, 90 days). Unsettled ones (`LOW_CONFIDENCE`, `UNRESOLVED`) are still checked again in each new campaign, unless the owner settled them by hand.
- **Overview/revenue money totals in SQL aggregation**: attention endpoint narrowed; overview and revenue still read rows in Python (fine at current volume: 0 payments).
- **Post-publish verification** (fetch the Cloudflare URL and compare hash before recording `published_url`): not implemented; Cloudflare isn't connected to test against.
- **Profit-based lead ranking / champion-challenger**: there are 0 real outcomes, so any conversion estimate would be invented. Revisit after a pilot produces outcomes.
- **Calibrated probabilities**: needs ≥30 human-labelled "no website" leads (`audit-export` / `audit-score` exist).

## Blocked on owner action (no code can substitute)

- No providers are connected on the VPS (checked 2026-12-12, setting names only): email, Stripe, Cloudflare and search are all unset. So SMTP/DKIM, inbound replies, bounce handling, Stripe sandbox checkout and webhook replay cannot be exercised for real.
- Encrypted backup export exists on the server but has not been downloaded off-host.
- Lead-accuracy labels and an agreed maximum false-"no website" rate.

## Rollback

Code: this branch isn't merged; nothing to roll back. If merged and deployed later:

```
sudo sales-engine restore before-<release>.sqlite3   # database
docker tag sales-engine:before-<release> sales-engine:latest && sudo sales-engine restart   # image
```

No migration on this branch (schema unchanged from 0004).

## Release-gates round — branch `release-gates` (base `3f4b6cc` + PR #17)

| file:function | defect | evidence | fix | regression test | status |
|---|---|---|---|---|---|
| PR #17 (merged into this branch) | malformed search replies, unresolved candidates, unverified Cloudflare publication | PR #17's own tests; CI green on `568344f` | integrated unchanged | PR #17's tests | Integrated |
| `verify/search.py:SerperSearch._parse`, `BraveSearch._parse` | PR #17 treated a well-formed zero-result reply (section omitted) as malformed, discarding the strongest absence evidence | new cases fail on PR #17's code | envelope present + section absent = completed empty search | `test_explicit_empty_results_are_distinct_from_invalid_payload` | Fixed `9b1af49` |
| `spend.py:reserve` | paid call outside a spend scope returned None: uncapped and unrecorded | test fails on old code | refuse (`BudgetExceeded`); every caller already falls back to its free path | `test_paid_call_outside_a_spend_scope_fails_closed` | Fixed `b90059b` |
| `insights.py:payments`, `money_moves`, `in_currency`, `net_in` | missing `livemode` counted as live revenue; missing currency totalled in the main currency | test fails on old code | explicit mode: live / test / manual / unknown; unknown and currency-less payments reported as `unverified_payments`, totalled nowhere | `test_payment_mode_and_currency_are_never_assumed` | Fixed `f285276` |
| `calibration.py:score` | duplicate key silently replaced earlier label; a pass needed no known-site controls | tests fail on old code | reject duplicate/conflicting rows; pass needs ≥5 decided controls with ≥80% recall plus ≥30 decided absence labels and 95% upper bound ≤ threshold | `test_duplicate_and_conflicting_labels_are_rejected`, `test_a_pass_needs_known_site_controls_the_labeler_found` | Fixed `379b5f7` |
| `outreach/pitch.py:current_live_blockers`, `settings_store.go_live_blockers` | live readiness was configuration-only | — | new `release_gates.py`: passing, <90-day human-labelled audit (persisted by `audit-score`), backup <36 h (SQLite), signed Stripe test payment when Stripe is configured, SPF + DMARC on the sending domain | `tests/app/test_release_gates.py` | Fixed `4489a35` |

Not done this round (large designs, no outcome data or no live accounts to validate against): canonical cross-campaign business registry, expected-contribution ranking and champion/challenger (0 real sales), five-workspace dashboard consolidation, SQL money aggregation, 10×/100× load benchmarks, live provider sandbox journeys.

## Efficiency round (December 2026, not merged, not deployed)

Faults found by reading, each with a test in `tests/app/test_efficiency.py`. **Tests, lint, type check and benchmark have not run**: the computer it was written on has no Python. Run them before merging.

| file:function | defect | fix | status |
|---|---|---|---|
| `pipeline.py:validate_limits` | the documented campaign over an imported file, and `poor_sites`, were refused as unknown limits | both accepted and checked | Written, tests not run |
| `api/routes/insights.py:AttentionKind` | `GET /api/attention` answered 500 once a business opened its preview in two different hours | `preview_viewed` added; a test compares every kind made with the list | Written, tests not run |
| `verify/scoring.py`, `verify/service.py` | an outdated site with the phone number beat the business's newer good site | a good site wins; an outdated listed site still gets the domain check | Written, tests not run |
| `verify/sites.py:probe_site`, `verify/net.py` | https timeouts used up both attempts, so a working plain-http site was never read; a silent host was asked again at once until a fetch's 24 s were used up (48 s a check) | http is next after a timeout; a timeout is not repeated at once | Written, tests not run |
| `pipeline.py:resume_campaign` | one query per failed lead inside the write transaction | read in blocks | Written, tests not run |
| `pipeline.py`, `autopilot.py` | one silent website kept a campaign running, and the next one waiting, until its last retry | retries after about 1, 5 and 30 minutes; `settling` in the API; a campaign with few stragglers no longer holds the autopilot | Written, tests not run |
| `verify/candidates.py`, `verify/domainbook.py`, `worklist.py` | without a paid search key a business with no guessed domain always ended as `LOW_CONFIDENCE` | optional domain book; the owner's own look-up (`GET /api/leads/to-check`) | Written, tests not run |

No migration (schema unchanged from 0005). To go back: put the previous image or branch back as described under Rollback; the database needs no change.

Still not done: SQL money aggregation (a handful of rows at 0 sales, no measurable loss), leads per source before all sources have finished.
