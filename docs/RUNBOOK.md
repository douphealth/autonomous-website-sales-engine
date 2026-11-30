# Operational runbook

## 1. Deploy (single host, no paid infrastructure)

Requirements: Python 3.11+, ~3 GB free disk (index ~0.5 GB, snapshot ~30 MB, store grows ~1 GB per 20k sites cached), outbound HTTPS. Optional: Chrome/Edge + Node.js for Lighthouse.

```bash
python -m venv .venv && . .venv/bin/activate          # Windows: .venv\Scripts\activate
python -m pip install -r requirements.txt
# One-time: domain index from the Common Crawl web graph (~1 GB download, ~1 min build)
curl -L -o data/raw/ccgraph/vertices.txt.gz \
  https://data.commoncrawl.org/projects/hyperlinkgraph/cc-main-2026-sep-oct-nov/domain/cc-main-2026-sep-oct-nov-domain-vertices.txt.gz
python -m wse build-domain-index --source data/raw/ccgraph/vertices.txt.gz
# Optional Lighthouse (local, pinned):
npm install --prefix data/tools/lighthouse lighthouse@12.8.2
# First full cycle (snapshot → … → dashboard)
python -m wse run
```

Set operator identity before any outreach leaves sandbox, in `data/settings.json` (never committed):

```json
{"operator": {"business_name": "…", "postal_address": "…", "reply_email": "…", "sender_name": "…"},
 "deploy": {"demo_base_url": "https://previews.your-domain.example/"}}
```

## 2. Schedule

* **Linux (cron):** `17 * * * * cd /srv/wse && .venv/bin/python -m wse run >> data/logs/cycle.log 2>&1`
* **Windows (Task Scheduler):**
  `schtasks /Create /SC HOURLY /TN WSE-cycle /TR "cmd /c cd /d D:\path\to\repo && .venv\Scripts\python -m wse run >> data\logs\cycle.log 2>&1"`
* **Long-running alternative:** `python -m wse daemon --interval 3600` under systemd / NSSM.

Overlapping cycles are prevented by `data/.cycle.lock` (taken over if its PID is dead or it is older than 6 h). Each stage has a work cap (`wse/ops/scheduler.py: CAPS`), so a cycle is bounded and the remainder resumes next hour.

## 3. Human checkpoints (by design)

| Action | Command | Why |
|---|---|---|
| Approve an outreach batch | `python -m wse outreach approve --batch <id> --approver "<name>"` | Every external message needs a named approver |
| Send live email | set `outreach.mode="live"` in settings **and** `WSE_OUTREACH_MODE=live` + SMTP env, then `python -m wse outreach send --live` | Triple opt-in; sandbox otherwise |
| Phone outreach | Use generated call scripts; scrub numbers against the National DNC Registry; human-dialed only | TCPA |
| Live payments | `STRIPE_SECRET_KEY=sk_live_…` **and** `WSE_PAYMENTS_LIVE=1` | Test keys default; live refused otherwise |
| Paid data (DataForSEO) | `DATAFORSEO_LOGIN/PASSWORD`; cap `budgets.dataforseo_usd` (default 5.00) | Spend authorization |
| Public demo hosting | Set `deploy.demo_base_url`, then `python -m wse export-demos --upload --project <name>` with `CLOUDFLARE_API_TOKEN`/`CLOUDFLARE_ACCOUNT_ID` (Direct Upload to a separate, neutrally named project; see [CLOUDFLARE_PAGES.md](CLOUDFLARE_PAGES.md)) | External publication |
| Independent lead audit | `python -m wse audit export --n 50`, look each business up (name + city, then the phone number), fill the result file, `python -m wse audit import --file … --source operator_audit_v1` | Required before outreach may claim "no website" |

## 4. Daily operations

* `python -m wse health`: exits 2 when critical. Alerts append to `data/alerts.log`; set `WSE_ALERT_WEBHOOK` (Slack-compatible JSON) for pushes.
* `python -m wse status`: JSON metrics. `python -m wse dashboard [--aggregate-only]` writes `data/reports/dashboard*.html`.
* Opt-outs: `python -m wse suppress email|phone|domain|business <value>`. Inbound replies: save `.eml` files into a folder and run `python -m wse outreach inbound --inbound <folder>`. Unsubscribe/stop replies and bounces suppress automatically and cancel queued drafts.
* Payments: `python -m wse order create --business <id> --offer growth`. Stripe webhook payloads: `python -m wse order webhook --payload body.json --signature "<Stripe-Signature header>"` (requires `STRIPE_WEBHOOK_SECRET`). Sandbox: `order mark-paid --order <id>`.
* Delivery: `python -m wse deliver` builds the indexable final site, gates on QA and writes `data/deliveries/<order>/site.zip` with `HANDOFF.md`.

## 4a. Independent audits

* **Lead audit** (verifies individual leads): `audit export` writes `data/audits/<name>.worksheet.json` with the top unaudited qualified absence leads. For each, record `has_website` (yes / no / unclear), `website_url`, `operating`, `trade_fit`, `franchise`, `evidence` (queries and URLs consulted) and `notes`. Directories, social profiles and marketplaces are not websites; a domain that no longer resolves or returns 404 is not a working website. Import rejects the whole file if any row is invalid; `unclear` writes no label. Then `resolve` and `score`.
* **Blinded controls:** mix a few businesses with phone-verified sites into each worksheet (shuffled, same fields) so the auditor's own miss rate is measured; see `docs/BENCHMARKS.md` for the last audit's control recall.
* **Random calibration audit** (sets the absence model's decision value): a seeded random sample of screened-clear clusters, recorded under `meta.absence_audit:<policy signature>`; at least 20 decided items. Never use rank-selected lead audits for calibration.
* Automated search engines throttle scripted queries; if results turn irrelevant or a challenge appears, stop. Do not work around bot defenses. Paid SERP/listing APIs (DataForSEO, capped by `budgets.dataforseo_usd`) are the sanctioned automated route once the account has balance.

## 4b. End-to-end sandbox drill

`python -m wse.ops.e2e` copies the store into a temporary directory and runs draft → approval → sandbox send → inbound opt-out/bounce/reply → follow-ups → sandbox order → signed test webhook (plus a forged one that must be rejected) → delivery package → idempotent replays. It exits non-zero if any safeguard check fails. Run it after code changes and before enabling any live switch. The production store is only read.

## 5. Backups and disaster recovery

* `python -m wse backup --keep 14`: online, consistent SQLite backup; integrity-checked before rotation. The scheduler runs it every cycle.
* Off-host copies: sync `data/backups/` to encrypted storage you control (e.g. `restic`, `rclone crypt`). Never to the repository.
* Restore drill (tested in CI by `tests/test_commercial.py::OpsTests`):
  1. Stop the scheduler (disable the task / stop the daemon).
  2. `python -m wse restore data/backups/wse-<stamp>.sqlite3 --force` (the current DB is kept as `*.pre-restore.sqlite3`).
  3. `python -m wse health`, then re-enable the scheduler. Evidence TTLs make the next cycle re-verify anything stale.
* Rebuildable artifacts: the domain index (§1), the Overture snapshot (`python -m wse snapshot`) and generated sites (`python -m wse build-sites`). Only the store (labels, CRM, outreach, orders, suppression) is irreplaceable.

## 6. Rollback

* **Code:** `git revert <commit>` or check out the previous tag; migrations are additive (schema v1→v2), so older code ignores newer tables.
* **Discovery policy:** automatic. `python -m wse learn` rolls back a champion whose holdout screening recall falls below its promotion floor; `--dry-run` previews. Manual: `UPDATE strategies SET status=…` is logged in `events`.
* **Bad outreach batch:** `python -m wse suppress business <id>` cancels queued drafts; approved-but-unsent messages are re-checked against suppression at send time.

## 7. Incidents

| Symptom | Check | Action |
|---|---|---|
| `health` critical: verifier FP > 2 % | `meta.verifier_control` | Stop outreach (don't approve batches); inspect `identity.classify` changes; re-run `benchmark` |
| Web error rate > 50 % | `source_calls` by outcome | Network/DNS outage; cycles back off naturally; nothing is concluded from failures |
| Overture snapshot fails | `runs` / stage error | Previous snapshot is kept (atomic swap); retry next cycle |
| DataForSEO 402 | `source_calls` outcome `http_402` | Account has no balance; paid strategies stop at the first 402 |
| Disk low | `health` | Prune `fetch_cache` (`DELETE FROM fetch_cache WHERE expires_at < strftime('%s','now')`; `VACUUM`) |
