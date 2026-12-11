# Pilot readiness: evidence matrix (11 December 2026)

Status words: **MERGED** (on `main`), **DEPLOYED** (running on the VPS), **PR ONLY** (on branch `pilot-readiness`,
PR #14, CI green, not merged), **VERIFIED** (checked against the live system, read-only), **BLOCKED** (needs an owner
action or an account that does not exist yet).

Evidence kinds are kept apart: *legacy benchmark* (docs/BENCHMARKS.md, 29 Nov, old evidence engine, not campaign
production), *synthetic* (tests with stand-in providers and signed fake Stripe events), *live read-only* (the VPS,
no writes), *live* (real messages or money: **none yet**).

## Live system (read-only checks, 11 Dec 2026 15:20 UTC)

| Check | Result |
|---|---|
| Deployed revision | `fa6114d` (= `main`; PR #14 is **not** deployed) |
| Health | `{"ok":true,"db":"sqlite","queue":"inprocess","dry_run":true}` over https, valid TLS |
| CORS | dashboard origin allowed (204); unknown origin refused (403) |
| Scheduler heartbeat | last tick 47 s before the check, 0 errors; engine up 33 h, 0 errors in 24 h of logs |
| Backups | daily, newest 18 h old, 11 kept; newest passes `integrity_check`, schema `0003`, row counts equal to live. **All on the same disk** |
| Data | 81 businesses, 1 campaign, 5 previews (served by the VPS only, none on Cloudflare), 5 dry-run messages, 0 payments |
| Stripe, email, Cloudflare publishing | not connected |

## Matrix

| # | Requirement | Status | Where | Evidence | Remaining / owner action |
|---|---|---|---|---|---|
| 1 | Refunds, renewals, cancellations, chargebacks | MERGED, DEPLOYED | #12 `a7786b3`, #13 `5e390d3` | 8 billing tests + API test; live revenue model returns all-zero fields | real Stripe sandbox run (BLOCKED: no account) |
| 2 | Refund before payment must not close the sale | PR ONLY | `35024e3` payments.py | `test_payment_safety` (fails on old code) | sandbox replay |
| 3 | Duplicate charge reconciled, not just flagged | PR ONLY | `b3f591a` payments.py, insights.`over_collected` | second payment changes nothing, stays on attention list until refunded; renewals never count | sandbox replay |
| 4 | Checkout session expiry | PR ONLY | `b3f591a` payments.`checkout_expiry` | expires 1-2 h after creation; same idempotency key within the hour | — |
| 5 | Failed / expired / pending payments recorded | PR ONLY | `35024e3` | tests | sandbox replay |
| 6 | Welcome email falls back to checkout email | PR ONLY | `35024e3` aftersale.py | test | — |
| 7 | No "no website" claim without a completed search | PR ONLY | `6902a18`, `ddca771` scoring/sites/net/search | pitch wording neutral unless `has_independent_absence_check`; tests | — |
| 8 | Free checks kept (no paid search), shown as review priority | PR ONLY | `ddca771`, `b3f591a` leads API `absence_check` + lead page pill | API test | owner reviews "free checks only" leads before approving |
| 9 | Lead accuracy measured on independent labels | BLOCKED | `762614e` `audit-export` / `audit-score` | tool tested; live data has 60 verified leads, only **2** no-website verdicts | run more campaigns (free), then a person labels >= 100 rows incl. controls; set the pilot threshold |
| 10 | US-only outreach gate | PR ONLY | `3d70408` guards.py | tests (Canada, unknown location, welcome exempt) | not a full compliance review: owner confirms CAN-SPAM/state rules and provider policy |
| 11 | Unofficial preview label, operator named, no implied endorsement | PR ONLY | `3d70408` base.html.j2, qa.py | QA fails the old label | — |
| 12 | Old-label previews never exposed | PR ONLY | `b3f591a` public.py, cloudflare.`publish_problem` | 404 / refused until rebuilt; fails on old code | after deploy, rebuild the 5 live previews |
| 13 | Takedown link, opt-out takedown, 60-day expiry | PR ONLY | `282f32d` | tests incl. Cloudflare sweep | live Cloudflare check (BLOCKED: no copies published) |
| 14 | Takedown / "who gave you permission" replies = opt-out; "not interested" suppresses the business | PR ONLY | `35024e3`, `8b80917` | tests | — |
| 15 | No resend after a Twilio 5xx | PR ONLY | `96f2869` channels.py | test fails on old code | — |
| 16 | Crash between send and commit | MERGED | scheduler stale-claim settlement | `test_stale_claims_are_settled_by_the_scheduler`: live claim -> "delivery unknown" for the operator, never resent | — |
| 17 | Backup restore | PR ONLY | `490acea` `sudo sales-engine restore` | restore + undo drill on a test database | restore drill on the VPS (needs approval); off-host encrypted copy (BLOCKED: no destination chosen) |
| 18 | Scheduler never starved; Redis worker death resumes at once | PR ONLY | `6d39809`, `ff2c81b` | tests; Redis tests on real Redis 7 in CI | — |
| 19 | PostgreSQL / Redis | PR ONLY | `7a878d8` CI job `postgres` | migrations up/down + app tests on PostgreSQL 17 and Redis 7 | VPS stays on SQLite + in-process queue (no new hosting cost); the in-process queue is not durable: campaigns resume from the database, sends are database-driven |
| 20 | Measured funnel (verified -> contacted -> replied -> paid -> delivered -> retained) | partial | Insights | revenue net of refunds, MRR, renewals; live/test money kept apart | cohort funnel with cost per verified lead not built; no live data to fill it |

## Recovery figures

- **RPO**: up to 24 h (daily backup); the backup copy is on the same disk, so a lost disk loses everything.
- **RTO**: the restore command stops the engine, copies a ~1 MB file and waits for health; measured only on a test
  database, not on the VPS.

## Verdict

**NO-GO for autonomous or live outreach.** GO for a supervised, human-approved pilot only after: PR #14 merged and
deployed, the 5 previews rebuilt, sender authentication (SPF, DKIM, DMARC), operator name and postal address set, a
Stripe sandbox journey replayed end to end, an off-host backup, and an audit of at least 30 decided absence labels
whose false-absence upper bound meets the owner's threshold. Profitability is unmeasured: there are no live sales.
