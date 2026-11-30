# Autonomous Website Sales Engine

Evidence-led pipeline that finds local home-service businesses without an effective website, verifies that claim with measured error rates, builds a personalized preview site, and runs a compliant, human-approved sales workflow through payment and delivery.

**Read first:** [docs/BENCHMARKS.md](docs/BENCHMARKS.md) (measured results and their limits) · [docs/LEDGER.md](docs/LEDGER.md) (what is done, validated, blocked) · [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md) · [docs/RUNBOOK.md](docs/RUNBOOK.md)

## What it does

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

## Quick start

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

The Git-connected Cloudflare Pages project builds with `npm run build` (output `dist`) and publishes only the noindex `site-shell/`; preview sites are never in the repository and are uploaded separately (docs/CLOUDFLARE_PAGES.md).

Every command prints aggregates only. Raw business data, pages, generated sites, outbox, backups and logs stay in `data/` (Git-ignored, owner-only permissions). Persistent stores refuse to open in CI.

## Where it stands

Measured, not projected (details in BENCHMARKS.md and LEDGER.md): 19,066 business clusters; 1,761 qualified opportunities; **49 qualified absence leads independently verified** plus 316 with a phone-verified poor website; 303 preview sites built and QA-passed; one full scheduled cycle in 18.5 min; sandbox sales drill 13/13; $0 spent. No real outreach or revenue yet: that needs your operator identity, sending domain, preview hosting and payment account (LEDGER "Blockers").

## Safeguards that are not optional

* No website-absence claim without a completed screening run and a calibrated absence model; missing data, failed requests or non-existent guessed domains never count as absence.
* Outreach may state "no website" only for leads an independent audit confirmed.
* No outreach without a named human approver per batch; sandbox unless three separate live switches are set; CAN-SPAM identification, address and opt-out are required; no automated calls or SMS.
* No live charges without `WSE_PAYMENTS_LIVE=1`; card data never touches this system (Stripe Checkout).
* No paid data calls beyond the configured hard cap (`budgets.dataforseo_usd`, default $5).
* Generated sites never contain reviews, ratings, credentials, tenure, guarantees or stock imagery.

## Legacy pilots (kept, still tested)

`lead_engine.py`, `market_pipeline.py`, `website_review.py`, `autonomous_pipeline.py`, `evidence_fusion.py`, `evidence_index.py`, `domain_discovery.py`, `osm_crosscheck.py`, `overpass_pilot.py` are the original plumbing/electrical pilots and their GitHub Actions workflows. They are superseded by `wse` but unchanged in behavior (the only change makes the private-file check portable to Windows).

## Sources, licenses and terms

* Overture Maps Places, release 2026-11-18.0 ([docs](https://docs.overturemaps.org/guides/places/), [attribution](https://docs.overturemaps.org/attribution/)). Source-level provenance is retained per record.
* Common Crawl web graph `cc-main-2026-sep-oct-nov` domain vertices ([web graphs](https://commoncrawl.org/web-graphs), [terms](https://commoncrawl.org/terms-of-use)). Used only as a list of existing domain names.
* Live site checks identify as `WSEBot/1.0` and honor [RFC 9309](https://www.rfc-editor.org/rfc/rfc9309) robots rules; sites that block bots are left unverified, never circumvented.
* Optional: DataForSEO (paid; [terms](https://dataforseo.com/terms-of-use)), Stripe ([terms](https://stripe.com/legal)), Lighthouse 12.8.2 (Apache-2.0).
* OSM data used by the legacy pilot: © OpenStreetMap contributors, ODbL 1.0.

Compliance notes describe engineering guardrails, not legal advice; review CAN-SPAM, TCPA, state law and provider terms for your use.
