"""Operational dashboard from live store data (no mock metrics).

``metrics()`` returns aggregates only. ``write()`` renders a self-contained HTML
file in the private data directory; ``aggregate_only=True`` omits the named
lead table so the page can be shared.
"""
from __future__ import annotations

import json
from html import escape
from pathlib import Path

from . import config
from .privacy import private_dir
from .store import Store, now_iso


def _percentile(values: list[int], q: float) -> int | None:
    if not values:
        return None
    values = sorted(values)
    return values[min(len(values) - 1, int(q * (len(values) - 1) + 0.5))]


def metrics(store: Store) -> dict:
    one = lambda sql, args=(): store.one(sql, args)[0]  # noqa: E731
    m: dict = {"generated_at": now_iso()}
    m["inventory"] = {"listings": one("SELECT COUNT(*) FROM businesses"),
                      "clusters": one("SELECT COUNT(DISTINCT cluster_id) FROM businesses"),
                      "markets": one("SELECT COUNT(DISTINCT market) FROM businesses"),
                      "trades": one("SELECT COUNT(DISTINCT trade) FROM businesses"),
                      "listings_with_listed_site": one("SELECT COUNT(*) FROM businesses WHERE listed_websites!='[]'")}
    m["website_states"] = {r[0]: r[1] for r in store.q("SELECT website_state, COUNT(*) FROM resolutions GROUP BY 1 ORDER BY 2 DESC")}
    m["opportunities"] = {
        "qualified": one("SELECT COUNT(*) FROM opportunities WHERE qualified=1"),
        "by_tier": {r[0]: r[1] for r in store.q("SELECT tier, COUNT(*) FROM opportunities WHERE qualified=1 GROUP BY 1")},
        "by_state": {r[0]: r[1] for r in store.q("""SELECT r.website_state, COUNT(*) FROM opportunities o JOIN resolutions r USING(business_id)
                                                    WHERE o.qualified=1 GROUP BY 1""")},
        "by_trade": {r[0]: r[1] for r in store.q("""SELECT b.trade, COUNT(*) FROM opportunities o JOIN businesses b ON b.id=o.business_id
                                                    WHERE o.qualified=1 GROUP BY 1 ORDER BY 2 DESC""")},
        "expected_value_usd": round(one("SELECT COALESCE(SUM(expected_value_usd),0) FROM opportunities WHERE qualified=1"), 2),
        "verified": one("SELECT COUNT(*) FROM opportunities WHERE qualified=1 AND verified=1"),
        "verified_absence": one("""SELECT COUNT(*) FROM opportunities o JOIN resolutions r USING(business_id)
                                   WHERE o.qualified=1 AND r.verification='independent_audit'""")}
    m["funnel"] = {
        "clusters": m["inventory"]["clusters"],
        "resolved": one("SELECT COUNT(*) FROM resolutions WHERE website_state!='pending'"),
        "qualified": m["opportunities"]["qualified"],
        "qualified_verified": m["opportunities"]["verified"],
        "sites_qa_passed": one("SELECT COUNT(DISTINCT business_id) FROM sites WHERE status='qa_passed'"),
        "drafted": one("SELECT COUNT(DISTINCT business_id) FROM outreach"),
        "approved": one("SELECT COUNT(DISTINCT business_id) FROM outreach WHERE approved_at IS NOT NULL"),
        "sent_live": one("SELECT COUNT(DISTINCT business_id) FROM outreach WHERE status='sent'"),
        "sent_sandbox": one("SELECT COUNT(DISTINCT business_id) FROM outreach WHERE status IN ('sent_sandbox','ready_for_manual')"),
        "replies": one("SELECT COUNT(DISTINCT business_id) FROM outcomes WHERE kind IN ('reply','positive_reply') AND source NOT IN ('sandbox','stripe_test')"),
        "paid_real": one("SELECT COUNT(*) FROM orders WHERE status IN ('paid','delivered') AND mode='live'"),
        "paid_test_or_sandbox": one("SELECT COUNT(*) FROM orders WHERE status IN ('paid','delivered') AND mode!='live'"),
        "delivered": one("SELECT COUNT(*) FROM orders WHERE status='delivered'")}
    bench = {}
    for r in store.q("""SELECT strategy, benchmark, n, recall, recall_lo, recall_hi, precision, precision_lo, detail
                        FROM strategy_metrics WHERE id IN (SELECT MAX(id) FROM strategy_metrics GROUP BY strategy, benchmark)"""):
        d = json.loads(r["detail"] or "{}")
        bench.setdefault(r["strategy"], {})[r["benchmark"].split(":")[-1]] = {
            "n": r["n"], "verified_recall": r["recall"], "verified_recall_ci": [r["recall_lo"], r["recall_hi"]],
            "screening_recall": d.get("screening_recall"), "screening_recall_ci": d.get("screening_recall_ci"),
            "domain_precision": r["precision"], "domain_precision_lo": r["precision_lo"]}
    m["benchmark"] = bench
    for key in ("absence_model", "verifier_control"):
        row = store.one("SELECT value FROM meta WHERE key=?", (key,))
        m[key] = json.loads(row[0]) if row else None
    m["learning"] = {"policies": {r["name"]: r["status"] for r in store.q("SELECT name, status FROM strategies")},
                     "last_review": None}
    last = store.one("SELECT ts, subject, payload FROM events WHERE kind='policy_review' ORDER BY id DESC")
    if last:
        p = json.loads(last["payload"])
        m["learning"]["last_review"] = {"ts": last["ts"], "challenger": last["subject"], "decision": p.get("decision"),
                                        "reasons": p.get("reasons")}
    sources = {}
    for prov in [r[0] for r in store.q("SELECT DISTINCT provider FROM source_calls")]:
        rows = store.q("SELECT outcome, latency_ms, bytes, cost_usd FROM source_calls WHERE provider=?", (prov,))
        lat = [r["latency_ms"] for r in rows if r["latency_ms"] is not None]
        ok = sum(r["outcome"] in ("ok", "200") for r in rows)
        sources[prov] = {"calls": len(rows), "success_share": round(ok / len(rows), 3) if rows else None,
                         "p50_ms": _percentile(lat, 0.5), "p95_ms": _percentile(lat, 0.95),
                         "mb": round(sum(r["bytes"] or 0 for r in rows) / 1e6, 1),
                         "cost_usd": round(sum(r["cost_usd"] or 0 for r in rows), 4)}
    m["sources"] = sources
    total_cost = sum(s["cost_usd"] for s in sources.values())
    q = m["opportunities"]["qualified"]
    m["cost"] = {"paid_api_usd": round(total_cost, 4), "cost_per_qualified_lead_usd": round(total_cost / q, 4) if q else None}
    issues: dict[str, int] = {}
    for r in store.q("SELECT detail FROM evidence WHERE kind='site_quality'"):
        for i in json.loads(r["detail"]).get("issues", []):
            issues[i["code"]] = issues.get(i["code"], 0) + 1
    m["quality_issue_counts"] = dict(sorted(issues.items(), key=lambda kv: -kv[1]))
    m["runs"] = [dict(r) for r in store.q("""SELECT command, status, started_at, finished_at FROM runs
                                             ORDER BY started_at DESC LIMIT 12""")]
    m["revenue"] = {"orders": {r[0]: r[1] for r in store.q("SELECT status || ':' || mode, COUNT(*) FROM orders GROUP BY 1")},
                    "live_paid_usd": round((one("SELECT COALESCE(SUM(amount_cents),0) FROM orders WHERE mode='live' AND status IN ('paid','delivered')") or 0) / 100, 2),
                    "live_mrr_usd": round((one("SELECT COALESCE(SUM(recurring_cents),0) FROM orders WHERE mode='live' AND status IN ('paid','delivered')") or 0) / 100, 2)}
    m["queue"] = store.queue_stats()
    m["paid_api_calls"] = one("SELECT COUNT(*) FROM source_calls WHERE cost_usd > 0")
    return m


def _bars(data: dict, color: str = "var(--accent)") -> str:
    if not data:
        return '<p class="muted">No data yet.</p>'
    peak = max(data.values()) or 1
    rows = "".join(f'<div class="bar"><span class="lbl">{escape(str(k))}</span><span class="track"><span class="fill" '
                   f'style="width:{100 * v / peak:.1f}%;background:{color}"></span></span><span class="val">{v:,}</span></div>'
                   for k, v in data.items())
    return f'<div class="bars">{rows}</div>'


def _kv(data: dict) -> str:
    return "<table>" + "".join(f"<tr><th>{escape(str(k))}</th><td>{escape(json.dumps(v) if isinstance(v, (dict, list)) else str(v))}</td></tr>"
                               for k, v in data.items()) + "</table>"


def render(m: dict, leads: list[dict] | None) -> str:
    def pct(x):
        return "—" if x is None else f"{100 * x:.1f}%"
    tiles = [("Clusters", f"{m['inventory']['clusters']:,}"), ("Qualified", f"{m['opportunities']['qualified']:,}"),
             ("Sites passing QA", f"{m['funnel']['sites_qa_passed']:,}"), ("Paid API cost", f"${m['cost']['paid_api_usd']:.2f}"),
             ("Real revenue", f"${m['revenue']['live_paid_usd']:,.0f}")]
    bench_rows = ""
    for name, splits in sorted(m["benchmark"].items()):
        h = splits.get("holdout") or splits.get("all") or {}
        if not h:
            continue
        ci = h.get("verified_recall_ci") or [None, None]
        sci = h.get("screening_recall_ci") or [None, None]
        bench_rows += (f"<tr><td>{escape(name)}</td><td>{h.get('n')}</td><td>{pct(h.get('verified_recall'))} "
                       f"<span class='muted'>({pct(ci[0])}–{pct(ci[1])})</span></td><td>{pct(h.get('screening_recall'))} "
                       f"<span class='muted'>({pct(sci[0])}–{pct(sci[1])})</span></td><td>{pct(h.get('domain_precision'))}</td></tr>")
    src_rows = "".join(f"<tr><td>{escape(k)}</td><td>{v['calls']:,}</td><td>{pct(v['success_share'])}</td><td>{v['p50_ms']}</td>"
                       f"<td>{v['p95_ms']}</td><td>{v['mb']}</td><td>${v['cost_usd']:.4f}</td></tr>" for k, v in m["sources"].items())
    run_rows = "".join(f"<tr><td>{escape(r['command'])}</td><td>{escape(r['status'])}</td><td>{escape(r['started_at'] or '')}</td>"
                       f"<td>{escape(r['finished_at'] or '')}</td></tr>" for r in m["runs"])
    lead_html = ""
    if leads is not None:
        lead_rows = "".join(f"<tr><td>{escape(l['name'])}</td><td>{escape(l['trade'])}</td><td>{escape(l['city'] or '')}</td>"
                            f"<td>{escape(l['website_state'])}</td><td>{escape(l['tier'])}</td><td>${l['expected_value_usd']:.0f}</td></tr>"
                            for l in leads)
        lead_html = (f"<section><h2>Top qualified opportunities (private)</h2><table><tr><th>Business</th><th>Trade</th><th>City</th>"
                     f"<th>State</th><th>Tier</th><th>EV</th></tr>{lead_rows}</table></section>")
    am = m.get("absence_model") or {}
    vc = m.get("verifier_control") or {}
    return f"""<!doctype html><html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>Sales Engine Operations</title><style>
:root{{--bg:#f6f7f9;--card:#fff;--ink:#16181d;--muted:#5b6270;--line:#e2e5ea;--accent:#2563eb}}
@media (prefers-color-scheme:dark){{:root{{--bg:#0f1115;--card:#181b21;--ink:#e8eaee;--muted:#9aa3b2;--line:#2a2f38;--accent:#60a5fa}}}}
body{{margin:0;background:var(--bg);color:var(--ink);font:15px/1.5 system-ui,Segoe UI,Roboto,sans-serif}}
main{{max-width:1100px;margin:0 auto;padding:24px 16px}}h1{{font-size:1.5rem;margin:0 0 4px}}h2{{font-size:1.05rem;margin:0 0 12px}}
.muted{{color:var(--muted)}}.tiles{{display:grid;grid-template-columns:repeat(auto-fit,minmax(160px,1fr));gap:12px;margin:16px 0}}
.tile,section{{background:var(--card);border:1px solid var(--line);border-radius:12px;padding:16px}}section{{margin:12px 0;overflow-x:auto}}
.tile b{{display:block;font-size:1.6rem}}.grid{{display:grid;grid-template-columns:repeat(auto-fit,minmax(320px,1fr));gap:12px}}
table{{border-collapse:collapse;width:100%;font-size:.9rem}}th,td{{text-align:left;padding:6px 8px;border-bottom:1px solid var(--line);vertical-align:top}}
.bars{{display:grid;gap:6px}}.bar{{display:grid;grid-template-columns:minmax(120px,38%) 1fr 64px;gap:8px;align-items:center;font-size:.9rem}}
.track{{background:var(--line);border-radius:4px;height:12px;overflow:hidden}}.fill{{display:block;height:100%}}.val{{text-align:right;font-variant-numeric:tabular-nums}}
</style></head><body><main>
<h1>Website Sales Engine: operations</h1><p class="muted">Generated {escape(m['generated_at'])} from the live private store. All figures are real counts; nothing is simulated.</p>
<div class="tiles">{''.join(f'<div class="tile"><span class="muted">{escape(a)}</span><b>{escape(b)}</b></div>' for a, b in tiles)}</div>
<div class="grid"><section><h2>Funnel</h2>{_bars(m['funnel'])}</section>
<section><h2>Website state per business cluster</h2>{_bars(m['website_states'])}</section></div>
<div class="grid"><section><h2>Qualified by trade</h2>{_bars(m['opportunities']['by_trade'])}</section>
<section><h2>Qualified by evidence type</h2>{_bars(m['opportunities']['by_state'])}<p class="muted">Tiers: {escape(json.dumps(m['opportunities']['by_tier']))}</p></section></div>
<section><h2>Discovery benchmark (holdout split, 95% Wilson CI)</h2><table><tr><th>Strategy / policy</th><th>n</th><th>Verified recall</th><th>Screening recall</th><th>Domain precision</th></tr>{bench_rows}</table>
<p class="muted">Absence model: prior P(site)={escape(str(am.get('prior_has_website')))}; residual P(site | screened clear)={escape(str(am.get('p_has_website_if_clear')))}.
Verifier negative control: {escape(str(vc.get('false_first_party')))} false matches in {escape(str(vc.get('pairs_tested')))} shuffled pairs.</p></section>
<div class="grid"><section><h2>Quality issues on verified sites</h2>{_bars(dict(list(m['quality_issue_counts'].items())[:12]), '#d97706')}</section>
<section><h2>Learning</h2>{_kv(m['learning'])}</section></div>
<section><h2>Sources: reliability, latency, cost</h2><table><tr><th>Provider</th><th>Calls</th><th>Success</th><th>p50 ms</th><th>p95 ms</th><th>MB</th><th>Cost</th></tr>{src_rows}</table>
<p class="muted">Cost per qualified lead: {escape(str(m['cost']['cost_per_qualified_lead_usd']))} USD</p></section>
<div class="grid"><section><h2>Revenue</h2>{_kv(m['revenue'])}</section><section><h2>Recent runs</h2><table><tr><th>Command</th><th>Status</th><th>Started</th><th>Finished</th></tr>{run_rows}</table></section></div>
{lead_html}
</main></body></html>"""


def write(store: Store, aggregate_only: bool = False, path: Path | None = None) -> Path:
    m = metrics(store)
    leads = None
    if not aggregate_only:
        leads = [dict(r) for r in store.q("""SELECT b.name, b.trade, b.city, r.website_state, o.tier, o.expected_value_usd
                                             FROM opportunities o JOIN businesses b ON b.id=o.business_id JOIN resolutions r USING(business_id)
                                             WHERE o.qualified=1 ORDER BY o.tier='A' DESC, o.expected_value_usd DESC LIMIT 25""")]
    out = path or private_dir(config.data_dir() / "reports") / ("dashboard-aggregate.html" if aggregate_only else "dashboard.html")
    out.write_text(render(m, leads), encoding="utf-8")
    return out
