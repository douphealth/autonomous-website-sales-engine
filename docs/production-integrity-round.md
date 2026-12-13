# Production integrity upgrade

Base: 9f8521b (PR #19). This is a staged, backwards-compatible correctness and resource-usage upgrade. No database migration or new runtime dependency.

| Area | Changes |
|---|---|
| Stripe readiness | Only a recent signed webhook for a real, engine-created sandbox checkout on the same public endpoint can satisfy the gate; simulation and ordinary test-event rows cannot. Self-test checkout accepts test keys only, with no external payment-link or booking fallback. |
| Dispatch | Recheck evidence at the provider boundary for each acquisition message; retain held messages for review. Existing compliance, suppression, approval, dry-run, and transactional welcome logic remain. |
| Payment and billing | Reject missing/non-boolean payment modes. Persist immutable checkout terms; compare subsequent events to stored terms. New matching payments carry sold terms for MRR. |
| Subscription reporting | Exclude unknown/test modes and unknown currencies from active subscription projections; prefer immutable sold terms. Historical estimates remain until reconciled with the provider. |
| Pipeline | Bounded worker count; release a read-only database connection during reverification network waits. |
| Audit and spending | Exclude synthetic self-test businesses, reject duplicate lead identities and invalid thresholds, reject nonfinite/negative spend estimates and round positive costs up. |

Validation: offline regressions are added; see the PR checks for actual execution status. These tests are not evidence of live Stripe, email or Cloudflare connectivity.

Owner action: configure a Stripe sandbox with test keys and a real webhook at the public endpoint. Start a fresh Self-test business, reach the pitch stage, use its claim button to complete an actual sandbox checkout before simulating payment, then verify the signed event. Evidence expires after 30 days and is endpoint-bound. Do not send live acquisition messages or accept live money until the full release checklist and external provider journeys are validated.

Outstanding: Stripe account/config identity binding and financial reconciliation; duplicate-order and review-resolution lifecycle; sender authentication and inbound proof; encrypted off-host and PostgreSQL restore proof; generation-fenced publication and verified takedowns; canonical identity registry, evidence reuse, profit ranking and measured learning, dashboard consolidation, load benchmarks and end-to-end live-provider pilot. Do not confuse this incremental PR with full production release.

Rollback: discard the unmerged branch, or revert this commit if merged. No schema migration. Historical checkout and payment payloads remain readable.


## Identity registry and opportunity prioritization round

An additive, reversible migration (0005) indexes source/dedupe keys and creates a cross-campaign alias registry. Existing primary and merged source identifiers are backfilled. New discovery upserts aliases with existing campaign transactions. Matching requires corroborated name/location, never weak name/city keys or unreviewed transitive merges. Lead-only suppression now covers related records, including batched public-preview eligibility. Active sequences on an identified business prevent a second sequence even after contact changes.

A fresh positive site observation (14-day TTL, same verifier version) becomes a candidate URL for a new campaign. The current website is fetched and its identity independently reconfirmed before bypassing broad candidate search. No negative verdict or paid cost is copied; failed hints fall back to normal verification. Regression cases cover registry matching, contact changes, suppression, practice/live isolation and fresh re-verification.

First-touch pitch ordering uses existing qualification and commercial evidence rather than arbitrary lead IDs. These are heuristics, not calibrated sales probabilities or proof of profit. The migration can be reversed with Alembic downgrade 0004 after reverting the application commit; all original leads and their history remain. CI must validate both database dialects before release.
