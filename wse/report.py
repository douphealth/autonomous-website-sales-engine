"""Generate docs/BENCHMARKS.md from the live store: aggregates only, no business
names, contacts or domains, so the file is safe to commit."""
from __future__ import annotations

import json
from datetime import datetime

from . import config
from .dashboard import metrics
from .store import Store


def _pct(x) -> str:
    return "n/a" if x is None else f"{100 * x:.1f}%"


def _ci(ci) -> str:
    return "" if not ci or ci[0] is None else f" ({_pct(ci[0])}–{_pct(ci[1])})"


def _run_seconds(store: Store, command: str) -> str:
    row = store.one("""SELECT started_at, finished_at, summary FROM runs WHERE command=? AND status='ok'
                       ORDER BY finished_at DESC""", (command,))
    if not row or not row["finished_at"]:
        return "n/a"
    fmt = "%Y-%m-%dT%H:%M:%SZ"
    secs = (datetime.strptime(row["finished_at"], fmt) - datetime.strptime(row["started_at"], fmt)).total_seconds()
    return f"{secs / 60:.1f} min" if secs >= 120 else f"{secs:.0f} s"


def markdown(store: Store) -> str:
    m = metrics(store)
    am = m.get("absence_model") or {}
    vc = m.get("verifier_control") or {}
    lines = ["# Benchmarks and measured results", "",
             f"Generated {m['generated_at']} by `python -m wse report` from the private store. Aggregates only.", "",
             "## Inventory", "",
             f"* Listings: {m['inventory']['listings']:,} across {m['inventory']['markets']} markets and "
             f"{m['inventory']['trades']} trade groups; entity clusters: {m['inventory']['clusters']:,}",
             f"* Listings with a listed website: {m['inventory']['listings_with_listed_site']:,}", "",
             "## Website discovery benchmark (masked rediscovery)", "",
             "Ground truth: businesses whose *listed* website was live-verified as first-party (phone + name). "
             "Strategies run without seeing the listed site. Only businesses screened by every evaluated strategy "
             "with all candidates verified are included. 95% Wilson intervals.", "",
             "| Strategy / policy | Split | n | Verified recall | Screening recall | Domain precision |",
             "|---|---|---|---|---|---|"]
    for name, splits in sorted(m["benchmark"].items()):
        for split in ("holdout", "all"):
            h = splits.get(split)
            if not h:
                continue
            lines.append(f"| {name} | {split} | {h['n']} | {_pct(h['verified_recall'])}{_ci(h['verified_recall_ci'])} | "
                         f"{_pct(h['screening_recall'])}{_ci(h['screening_recall_ci'])} | {_pct(h['domain_precision'])} |")
    lines += ["", "*Verified recall*: the strategy finds and phone-verifies the true site. *Screening recall*: the "
              "strategy produces any evidence that blocks a false \"no website\" claim.", "",
              "## Verifier negative control", "",
              f"Verified pages re-checked against a different business of the same trade: "
              f"**{vc.get('false_first_party')} false first-party matches in {vc.get('pairs_tested')} pairs** "
              f"(95% upper bound {_pct((vc.get('fp_rate_ci') or [None, None])[1])}).", "",
              "## Absence model and independent audit", ""]
    audit = am.get("audit") or {}
    lines += [f"* Policy: `{am.get('policy')}` ({am.get('policy_signature')}); status: **{am.get('status')}**",
              f"* Pool screened: {am.get('pool_screened')}; verified-site share {_pct(am.get('pool_first_party_share'))}; "
              f"blocked share {_pct(am.get('pool_blocked_share'))}",
              f"* Model (stressed) P(site | screened clear): {_pct(am.get('p_has_website_model_stressed'))}",
              f"* Independent search audit of a seeded random sample: {audit.get('has_website', 'n/a')} of "
              f"{(audit.get('has_website') or 0) + (audit.get('no_website') or 0)} screened-clear leads actually had a website "
              f"({_pct(audit.get('p_has'))}{_ci(audit.get('ci'))}); {audit.get('trade_mismatch', 'n/a')} of {audit.get('sample', 'n/a')} "
              "were not home-service businesses" if audit else "* Independent audit: none for this policy (absence claims disabled)",
              f"* Decision value (max of model and audit): {_pct(am.get('p_has_website_if_clear'))}; "
              "leads qualify only if ≤ 30%",
              "* Who audited: the random audits recorded so far (`manual_search_audit_v1`, `_v2`) were performed by the AI "
              "assistant searching Bing in a browser, not by a human operator. They are independent of the engine's "
              "evidence, but an operator audit would be a stronger check.", ""]
    for key in sorted(k for k in [r[0] for r in store.q("SELECT key FROM meta WHERE key LIKE 'absence_audit:%'")]):
        a = json.loads(store.one("SELECT value FROM meta WHERE key=?", (key,))[0])
        lines.append(f"* Audit `{key.split(':', 1)[1]}`: {a.get('has_website')}/{(a.get('has_website') or 0) + (a.get('no_website') or 0)} "
                     f"had a website ({_pct(a.get('p_has'))}{_ci(a.get('ci'))})")
    lines += ["", "## Independent lead verification", "",
              "Top-ranked leads are looked up by web search outside the engine (name + city, phone number). "
              "Blinded *control* businesses whose websites are already phone-verified are mixed into each batch, so the "
              "auditor's own miss rate is measured rather than assumed. Lead audits are selected by rank, so they verify "
              "individual leads; only the seeded random audits above calibrate the absence model.", ""]
    for key in sorted(r[0] for r in store.q("SELECT key FROM meta WHERE key LIKE 'lead_audit:%'")):
        a = json.loads(store.one("SELECT value FROM meta WHERE key=?", (key,))[0])
        c = a.get("controls", {})
        lines += [f"* `{key.split(':', 1)[1]}` ({a.get('auditor')}): {a.get('leads')} leads, {c.get('n')} blinded controls",
                  f"  * Leads: {a.get('lead_has_website')} had a website, {a.get('lead_no_website')} had none, "
                  f"{a.get('lead_unclear')} unclear; {a.get('closed')} closed, {a.get('trade_mismatch')} wrong trade, "
                  f"{a.get('franchise')} franchise",
                  f"  * Share of audited leads that actually had a website: {_pct(a.get('lead_p_has'))}{_ci(a.get('lead_p_has_ci'))}",
                  f"  * Auditor recall on controls (found the known site): {c.get('found')}/{c.get('decided')} "
                  f"({_pct(c.get('recall'))}{_ci(c.get('recall_ci'))}); controls wrongly called \"no website\": {c.get('missed')}",
                  f"  * Residual risk for a lead the auditor cleared (Bayes, prior = engine-cleared rate, worst-case CI ends): "
                  f"{_pct(a.get('residual_p_has'))} (upper {_pct(a.get('residual_p_has_upper'))})"]
    verified = {r[0]: r[1] for r in store.q("""SELECT r.website_state, COUNT(*) FROM opportunities o
                                                JOIN resolutions r USING(business_id) WHERE o.verified=1 GROUP BY 1""")}
    absence_verified = sum(v for k, v in verified.items() if k in ("probable_no_website", "defunct_listed_website"))
    lines += ["", f"**Independently verified qualified absence leads: {absence_verified}** "
              f"(plus {verified.get('verified_website_poor', 0)} qualified leads whose own site was phone-verified and "
              "measured as poor). Outreach may claim \"no website\" only for independently verified absence leads "
              "(`outreach.require_independent_absence_check`).", ""]
    lines += ["## Website states (one per entity cluster)", "", "| State | Clusters |", "|---|---|"]
    lines += [f"| {k} | {v:,} |" for k, v in m["website_states"].items()]
    o = m["opportunities"]
    lines += ["", "## Qualified opportunities", "",
              f"**{o['qualified']:,} qualified** (tiers {json.dumps(o['by_tier'])}), expected value "
              f"${o['expected_value_usd']:,.0f} under stated prior assumptions (no real conversion data yet).", "",
              "| Evidence type | Qualified |", "|---|---|"] + [f"| {k} | {v:,} |" for k, v in o["by_state"].items()]
    lines += ["", "| Trade | Qualified |", "|---|---|"] + [f"| {k} | {v:,} |" for k, v in o["by_trade"].items()]
    dq = {}
    for r in store.q("SELECT disqualifiers FROM opportunities WHERE qualified=0"):
        for d in json.loads(r[0]):
            dq[d] = dq.get(d, 0) + 1
    lines += ["", "Disqualification reasons (a cluster can have several): " +
              ", ".join(f"{k} {v:,}" for k, v in sorted(dq.items(), key=lambda kv: -kv[1])[:10]), "",
              "## Website quality findings on phone-verified sites", "", "| Issue | Sites |", "|---|---|"]
    lines += [f"| {k} | {v:,} |" for k, v in list(m["quality_issue_counts"].items())[:15]]
    lines += ["", "## Sources, latency and cost", "", "| Provider | Calls | Success | p50 ms | p95 ms | MB | Cost |",
              "|---|---|---|---|---|---|---|"]
    lines += [f"| {k} | {v['calls']:,} | {_pct(v['success_share'])} | {v['p50_ms']} | {v['p95_ms']} | {v['mb']} | ${v['cost_usd']:.4f} |"
              for k, v in m["sources"].items()]
    lines += ["", f"Paid API calls: {m['paid_api_calls']}; paid cost: ${m['cost']['paid_api_usd']:.2f}; cost per qualified lead: "
              f"${(m['cost']['cost_per_qualified_lead_usd'] or 0):.4f}. Local compute and bandwidth are not priced.", "",
              "## Run timings (most recent successful run)", "", "| Command | Duration |", "|---|---|"]
    for cmd in ("snapshot", "ingest", "discover:pool", "verify:pool", "verify:listed", "verify:labeled", "benchmark", "resolve",
                "score", "build-sites", "cycle"):
        lines.append(f"| {cmd} | {_run_seconds(store, cmd)} |")
    drill_path = config.data_dir() / "reports" / "e2e-last.json"
    if drill_path.is_file():
        d = json.loads(drill_path.read_text(encoding="utf-8"))
        lines += ["", "## Sandbox end-to-end drill (copy of the store)", "",
                  f"Last run {d.get('ran_at')}: **{d.get('status')}**, safeguard checks {d.get('checks_passed')}, "
                  f"{d.get('seconds')} s. Drafted {d.get('draft', {}).get('drafted')}, sandbox-sent {d.get('send', {}).get('sent')}, "
                  f"inbound {json.dumps(d.get('inbound'))}, follow-ups {d.get('followups', {}).get('followups_drafted')} "
                  f"(none to the opted-out lead), forged webhook {d.get('forged_webhook')}, signed test webhook "
                  f"{d.get('signed_webhook')}, delivered {d.get('deliver', {}).get('delivered')} packages; "
                  f"replays sent {d.get('send_replay')} and delivered {d.get('deliver_replay', {}).get('delivered')} more. "
                  "Production records are untouched (`python -m wse.ops.e2e`)."]
    f = m["funnel"]
    lines += ["", "## Commercial funnel", "", "| Stage | Count |", "|---|---|"] + [f"| {k} | {v:,} |" for k, v in f.items()]
    lines += ["", "Real outreach, replies and revenue are zero: nothing has been sent outside the sandbox and no live "
              "payments exist. Conversion and pricing claims will become measurable only after the operator approves real batches.", ""]
    return "\n".join(lines)
