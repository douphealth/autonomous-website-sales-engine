# Benchmarks and measured results

Generated 2026-11-29T14:27:50Z by `python -m wse report` from the private store. Aggregates only.

## Inventory

* Listings: 21,178 across 6 markets and 16 trade groups; entity clusters: 19,066
* Listings with a listed website: 16,181

## Website discovery benchmark (masked rediscovery)

Ground truth: businesses whose *listed* website was live-verified as first-party (phone + name). Strategies run without seeing the listed site. Only businesses screened by every evaluated strategy with all candidates verified are included. 95% Wilson intervals.

| Strategy / policy | Split | n | Verified recall | Screening recall | Domain precision |
|---|---|---|---|---|---|
| cc_builder_v1 | holdout | 484 | 0.0% (0.0%–0.8%) | 8.3% (6.1%–11.1%) | 0.0% |
| cc_builder_v1 | all | 1579 | 0.0% (0.0%–0.2%) | 8.5% (7.2%–10.0%) | 0.0% |
| cc_exact_v1 | holdout | 484 | 56.8% (52.4%–61.2%) | 77.3% (73.3%–80.8%) | 95.6% |
| cc_exact_v1 | all | 1579 | 54.0% (51.5%–56.4%) | 76.1% (74.0%–78.2%) | 96.3% |
| cc_exact_v2 | holdout | 484 | 57.2% (52.8%–61.6%) | 78.9% (75.1%–82.3%) | 95.6% |
| cc_exact_v2 | all | 1579 | 54.3% (51.9%–56.8%) | 77.3% (75.1%–79.3%) | 96.1% |
| cc_fuzzy_v1 | holdout | 484 | 60.7% (56.3%–65.0%) | 80.0% (76.2%–83.3%) | 88.8% |
| cc_fuzzy_v1 | all | 1579 | 57.8% (55.3%–60.2%) | 79.4% (77.3%–81.3%) | 89.5% |
| challenger_candidate | holdout | 484 | 68.4% (64.1%–72.4%) | 84.5% (81.0%–87.5%) | 92.5% |
| challenger_candidate | all | 1579 | 65.6% (63.2%–67.9%) | 84.0% (82.2%–85.8%) | 93.0% |
| challenger_v2 | holdout | 484 | 65.7% (61.4%–69.8%) | 83.7% (80.1%–86.7%) | 95.2% |
| challenger_v2 | all | 1579 | 62.8% (60.4%–65.2%) | 83.1% (81.2%–84.9%) | 95.2% |
| champion_candidate | holdout | 484 | 65.3% (60.9%–69.4%) | 82.2% (78.6%–85.4%) | 95.7% |
| champion_candidate | all | 1579 | 62.4% (60.0%–64.8%) | 81.6% (79.6%–83.4%) | 96.0% |
| email_domain_v1 | holdout | 484 | 19.8% (16.5%–23.6%) | 21.5% (18.1%–25.4%) | 96.0% |
| email_domain_v1 | all | 1579 | 18.4% (16.5%–20.3%) | 20.4% (18.5%–22.4%) | 95.1% |

*Verified recall*: the strategy finds and phone-verifies the true site. *Screening recall*: the strategy produces any evidence that blocks a false "no website" claim.

## Verifier negative control

Verified pages re-checked against a different business of the same trade: **0 false first-party matches in 394 pairs** (95% upper bound 1.0%).

## Absence model and independent audit

* Policy: `challenger_v2` (cc_builder_v1+cc_exact_v2+email_domain_v1); status: **ok**
* Pool screened: 4636; verified-site share 8.8%; blocked share 49.5%
* Model (stressed) P(site | screened clear): 15.1%
* Independent search audit of a seeded random sample: 6 of 30 screened-clear leads actually had a website (20.0% (9.5%–37.3%)); 1 of 30 were not home-service businesses
* Decision value (max of model and audit): 20.0%; leads qualify only if ≤ 30%
* Who audited: the random audits recorded so far (`manual_search_audit_v1`, `_v2`) were performed by the AI assistant searching Bing in a browser, not by a human operator. They are independent of the engine's evidence, but an operator audit would be a stronger check.

* Audit `cc_builder_v1+cc_exact_v2+email_domain_v1`: 6/30 had a website (20.0% (9.5%–37.3%))
* Audit `cc_exact_v1+email_domain_v1`: 9/28 had a website (32.1% (17.9%–50.7%))

## Independent lead verification

Top-ranked leads are looked up by web search outside the engine (name + city, phone number). Blinded *control* businesses whose websites are already phone-verified are mixed into each batch, so the auditor's own miss rate is measured rather than assumed. Lead audits are selected by rank, so they verify individual leads; only the seeded random audits above calibrate the absence model.

* `assistant_bing_v3` (AI assistant via Bing in the built-in browser, name+city and phone queries): 18 leads, 2 blinded controls
  * Leads: 1 had a website, 17 had none, 0 unclear; 0 closed, 0 wrong trade, 0 franchise
  * Share of audited leads that actually had a website: 5.6% (1.0%–25.8%)
  * Auditor recall on controls (found the known site): 2/2 (100.0% (34.2%–100.0%)); controls wrongly called "no website": 0
  * Residual risk for a lead the auditor cleared (Bayes, prior = engine-cleared rate, worst-case CI ends): 0.0% (upper 28.1%)

**Independently verified qualified absence leads: 49** (plus 316 qualified leads whose own site was phone-verified and measured as poor). Outreach may claim "no website" only for independently verified absence leads (`outreach.require_independent_absence_check`).

## Website states (one per entity cluster)

| State | Clusters |
|---|---|
| pending | 9,275 |
| unresolved | 4,320 |
| probable_no_website | 2,328 |
| verified_website_ok | 1,734 |
| probable_website | 643 |
| verified_website_poor | 393 |
| defunct_listed_website | 373 |

## Qualified opportunities

**1,761 qualified** (tiers {"A": 441, "B": 989, "C": 331}), expected value $6,872 under stated prior assumptions (no real conversion data yet).

| Evidence type | Qualified |
|---|---|
| defunct_listed_website | 257 |
| probable_no_website | 1,188 |
| verified_website_poor | 316 |

| Trade | Qualified |
|---|---|
| general_contractor | 528 |
| auto_service | 256 |
| landscaping | 206 |
| cleaning | 157 |
| roofing | 114 |
| hvac | 95 |
| plumbing | 90 |
| electrical | 72 |
| locksmith | 67 |
| painting | 65 |
| pest_control | 32 |
| appliance_repair | 29 |
| garage_door | 17 |
| pool_service | 14 |
| chimney | 10 |
| junk_removal | 9 |

Disqualification reasons (a cluster can have several): state:pending 9,275, state:unresolved 4,320, trade_unverified 3,696, low_existence_confidence 2,436, state:verified_website_ok 1,734, no_contact_channel 1,023, franchise_or_brand 778, state:probable_website 643, not_operating 388, audit:trade_unverified 9

## Website quality findings on phone-verified sites

| Issue | Sites |
|---|---|
| no_contact_form | 1,630 |
| no_local_schema | 1,268 |
| no_click_to_call | 830 |
| missing_description | 605 |
| missing_h1 | 519 |
| no_viewport | 429 |
| very_stale_copyright | 246 |
| images_missing_alt | 180 |
| heavy_html | 167 |
| no_https_redirect | 162 |
| deprecated_markup | 154 |
| no_lang | 149 |
| stale_copyright | 137 |
| slow_response | 128 |
| mixed_content | 101 |

## Sources, latency and cost

| Provider | Calls | Success | p50 ms | p95 ms | MB | Cost |
|---|---|---|---|---|---|---|
| local_index | 22 | 100.0% | 3311 | 39875 | 0.0 | $0.0000 |
| overture | 6 | 100.0% | 5660 | 8500 | 0.0 | $0.0000 |
| web | 47,882 | 45.7% | 1827 | 8031 | 4247.8 | $0.0000 |

Paid API calls: 0; paid cost: $0.00; cost per qualified lead: $0.0000. Local compute and bandwidth are not priced.

## Run timings (most recent successful run)

| Command | Duration |
|---|---|
| snapshot | n/a |
| ingest | n/a |
| discover:pool | 30 s |
| verify:pool | 8.6 min |
| verify:listed | 20.5 min |
| verify:labeled | 22.0 min |
| benchmark | 9 s |
| resolve | 4 s |
| score | 3 s |
| build-sites | 2.4 min |
| cycle | 18.5 min |

## Sandbox end-to-end drill (copy of the store)

Last run 2026-11-29T14:27:19Z: **ok**, safeguard checks 13/13, 1.4 s. Drafted 12, sandbox-sent 12, inbound {"opt_out": 1, "bounce": 1, "positive_reply": 1, "reply": 0, "unmatched": 0}, follow-ups 0 (none to the opted-out lead), forged webhook rejected, signed test webhook paid, delivered 2 packages; replays sent 0 and delivered 0 more. Production records are untouched (`python -m wse.ops.e2e`).

## Commercial funnel

| Stage | Count |
|---|---|
| clusters | 19,066 |
| resolved | 9,791 |
| qualified | 1,761 |
| qualified_verified | 365 |
| sites_qa_passed | 303 |
| drafted | 25 |
| approved | 0 |
| sent_live | 0 |
| sent_sandbox | 0 |
| replies | 0 |
| paid_real | 0 |
| paid_test_or_sandbox | 0 |
| delivered | 0 |

Real outreach, replies and revenue are zero: nothing has been sent outside the sandbox and no live payments exist. Conversion and pricing claims will become measurable only after the operator approves real batches.
