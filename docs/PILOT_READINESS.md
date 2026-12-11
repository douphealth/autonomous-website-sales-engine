# Pilot readiness: evidence matrix (12 December 2026)

Status words: **MERGED** (on `main`), **DEPLOYED** (running on the VPS), **PR ONLY** (on branch
`lifecycle-hardening`, not merged), **VERIFIED** (checked against the live system, read-only), **BLOCKED** (needs an owner
action or an account that does not exist yet).

Evidence kinds are kept apart: *legacy benchmark* (docs/BENCHMARKS.md, 29 Nov, old evidence engine, not campaign
production), *synthetic* (tests with stand-in providers and signed fake Stripe events), *live read-only* (the VPS,
no writes), *live* (real messages or money: **none yet**).

## Live system (after deploying PR #14, 11 Dec 2026 ~16:45 UTC)

| Check | Result |
|---|---|
| Deployed revision | `97b8e6a` (PR #14 merged and deployed with `sudo sales-engine update`) |
| Health | healthy, 0 restarts, 0 log errors, practice mode (DRY_RUN), SQLite + in-process queue |
| Data | integrity ok, migration `0003`, 81 businesses, 2 devices, 1 finished campaign, 5 queued dry-run pitches |
| Previews | all 5 rebuilt with the unofficial label (QA passed): noindex header, "Remove this preview" link, no old footer |
| Security | revenue/leads APIs 401 without or with a wrong key; `.env` and `.git` 404; `.env` 600 and not in the image |
| Rollback | `before-pr14.sqlite3` (600) and image `sales-engine:before-pr14` |

### Before PR #14 (read-only checks, 11 Dec 2026 15:20 UTC)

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
| 2 | Refund before payment must not close the sale | DEPLOYED | `35024e3` payments.py | `test_payment_safety` (fails on old code) | sandbox replay |
| 3 | Duplicate charge reconciled, not just flagged | DEPLOYED | `b3f591a` payments.py, insights.`over_collected` | second payment changes nothing, stays on attention list until refunded; renewals never count | sandbox replay |
| 4 | Checkout session expiry | DEPLOYED | `b3f591a` payments.`checkout_expiry` | expires 1-2 h after creation; same idempotency key within the hour | — |
| 5 | Failed / expired / pending payments recorded | DEPLOYED | `35024e3` | tests | sandbox replay |
| 6 | Welcome email falls back to checkout email | DEPLOYED | `35024e3` aftersale.py | test | — |
| 7 | No "no website" claim without a completed search | DEPLOYED | `6902a18`, `ddca771` scoring/sites/net/search | pitch wording neutral unless `has_independent_absence_check`; tests | — |
| 8 | Free checks kept (no paid search), shown as review priority | DEPLOYED | `ddca771`, `b3f591a` leads API `absence_check` + lead page pill | API test | owner reviews "free checks only" leads before approving |
| 9 | Lead accuracy measured on independent labels | BLOCKED | `762614e` (deployed) `audit-export` / `audit-score` | tool tested; live data has 60 verified leads, only **2** no-website verdicts | run more campaigns (free), then a person labels >= 100 rows incl. controls; set the pilot threshold |
| 10 | US-only outreach gate | DEPLOYED | `3d70408` guards.py | tests (Canada, unknown location, welcome exempt) | not a full compliance review: owner confirms CAN-SPAM/state rules and provider policy |
| 11 | Unofficial preview label, operator named, no implied endorsement | DEPLOYED | `3d70408` base.html.j2, qa.py | QA fails the old label | — |
| 12 | Old-label previews never exposed | DEPLOYED | `b3f591a` public.py, cloudflare.`publish_problem` | 404 / refused until rebuilt; fails on old code | done: the 5 live previews were rebuilt and checked from outside |
| 13 | Takedown link, opt-out takedown, 60-day expiry | DEPLOYED | `282f32d` | tests incl. Cloudflare sweep | live Cloudflare check (BLOCKED: no copies published) |
| 14 | Takedown / "who gave you permission" replies = opt-out; "not interested" suppresses the business | DEPLOYED | `35024e3`, `8b80917` | tests | — |
| 15 | No resend after a Twilio 5xx | DEPLOYED | `96f2869` channels.py | test fails on old code | — |
| 16 | Crash between send and commit | MERGED | scheduler stale-claim settlement | `test_stale_claims_are_settled_by_the_scheduler`: live claim -> "delivery unknown" for the operator, never resent | — |
| 17 | Backup restore | DEPLOYED | `490acea` `sudo sales-engine restore` | restore + undo drill on a test database | restore drill on the VPS (needs approval) |
| 18 | Scheduler never starved; Redis worker death resumes at once | DEPLOYED | `6d39809`, `ff2c81b` | tests; Redis tests on real Redis 7 in CI | — |
| 19 | PostgreSQL / Redis | MERGED | `7a878d8` CI job `postgres` | migrations up/down + app tests on PostgreSQL 17 and Redis 7 | VPS stays on SQLite + in-process queue (no new hosting cost); the in-process queue is not durable: campaigns resume from the database, sends are database-driven |
| 21 | Budget reserved before every paid call (search, Google Places, AI copy) | PR ONLY | `d7ba1e2` `wse/app/spend.py` | reservation and cap check in one transaction (SQLite write lock, Postgres advisory lock); 25 concurrent reservations against a $1.00 cap: exactly 10 succeed; timeouts stay counted, unbilled 4xx released; $0 cap makes no request | the autopilot budget stays $0 (no paid search); `PAID_SPEND_CAP_USD_PER_DAY` optional |
| 22 | Possibly-delivered message counts as contact (dedup) | PR ONLY | `ff7a539` guards.`active_sequence_conflict` | test fails on old code; concurrent sends already hold both (each sees the other active) | — |
| 23 | Order lifecycle: ownership, approved details, final site, verified live delivery, acceptance | PR ONLY | `dc0cdf2` `outreach/fulfilment.py`, `api/routes/orders.py`, lead page | 7 tests + API journey; "delivered" click refused until the engine finds the order's build marker on the customer's HTTPS site (bad certificate refused); full refund cancels; walked through in a browser on demo data | first real customer; domain/DNS set-up stays the owner's (nothing buys domains) |
| 24 | Encrypted off-host backup | PR ONLY | `27a2688` `backup_crypto.py`, `sales-engine export-backup` | AES-256-GCM + scrypt; wrong passphrase and any changed byte refused; script test (passphrase never on a command line) | after deploy: run `export-backup`, `scp` it to your PC, save the passphrase; an automatic schedule is not set up |
| 20 | Measured funnel (verified -> contacted -> replied -> paid -> delivered -> retained) | partial | Insights | revenue net of refunds, MRR, renewals; live/test money kept apart | cohort funnel with cost per verified lead not built; no live data to fill it |

## Recovery figures

- **RPO**: up to 24 h (daily backup) on the server's disk. Off the server: as old as the last `export-backup` you
  downloaded (manual until a schedule is set up).
- **RTO**: the restore command stops the engine, copies a ~1 MB file and waits for health; measured only on a test
  database, not on the VPS.

## Verdict

**NO-GO for autonomous or live outreach.** GO for a supervised, human-approved pilot only after: this PR merged and
deployed, sender authentication (SPF, DKIM, DMARC), operator name and postal address set, a Stripe sandbox journey
replayed end to end, one downloaded encrypted export, and an audit of at least 30 decided absence labels whose
false-absence upper bound meets the owner's threshold. Profitability is unmeasured: there are no live sales.
