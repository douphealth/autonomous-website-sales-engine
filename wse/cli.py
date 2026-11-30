"""Command line entry point: ``python -m wse <command>``. Outputs aggregates only."""
from __future__ import annotations

import argparse
import json
import os
import sys
import time
from pathlib import Path

from . import config


def _store():
    from .store import Store
    return Store()


def _print(obj) -> None:
    print(json.dumps(obj, indent=2, default=str))


def _sets(store, name: str):
    from . import pipeline as P
    if name == "bench":
        return P.benchmark_sample(store)
    if name == "pool":
        return P.candidate_pool(store)
    if name == "labeled":
        ids = [r[0] for r in store.q("SELECT business_id FROM labels WHERE label='has_website' AND independent=1")]
        return P.business_rows(store, ids)
    if name == "defunct":
        return P.defunct_listed(store)
    if name == "listed":
        return [r for r in P.representatives(store) if P.listed_domains(r)]
    raise SystemExit(f"unknown set {name}")


def cmd_snapshot(args):
    from .sources import overture
    store = _store()
    store.start_run("snapshot")
    summary = overture.build_snapshot(args.markets or None, store=store)
    store.finish_run("ok", summary)
    _print(summary)


def cmd_ingest(args):
    from .sources import overture
    store = _store()
    store.start_run("ingest")
    out = {"ingest": overture.ingest(store), "clusters": overture.assign_clusters(store),
           "by_trade": overture.market_stats(store)}
    store.finish_run("ok", out)
    _print(out)


def cmd_build_domain_index(args):
    from .discovery.domains import build_index, index_path
    _print(build_index(Path(args.source), index_path()))


def cmd_build_builder_index(args):
    from .discovery.domains import build_builder_index, builder_index_path
    _print(build_builder_index(args.source_glob, builder_index_path()))


def cmd_discover(args):
    from . import pipeline as P
    from .discovery.domains import DomainIndex
    store = _store()
    store.start_run(f"discover:{args.set}")
    rows = _sets(store, args.set)
    if args.set == "bench":
        labeled = {r[0] for r in store.q("SELECT business_id FROM labels WHERE label='has_website' AND independent=1")}
        rows = [r for r in rows if r["id"] in labeled]
    index = DomainIndex() if any(s.startswith("cc_") and s != "cc_builder_v1" for s in args.strategies) else None
    out = {s: dict(P.run_discovery(store, index, rows, s)) for s in args.strategies}
    store.finish_run("ok", out)
    _print({"businesses": len(rows), "strategies": out})


def cmd_verify(args):
    from . import pipeline as P
    from .net import Fetcher
    store = _store()
    store.start_run(f"verify:{args.set}")
    fetcher = Fetcher(store)
    rows = _sets(store, args.set)
    if args.limit:
        rows = rows[:args.limit]
    start = time.monotonic()
    if args.listed:
        counts = P.verify_listed(store, fetcher, rows, workers=args.workers)
    else:
        if args.set == "bench":
            labeled = {r[0] for r in store.q("SELECT business_id FROM labels WHERE label='has_website' AND independent=1")}
            rows = [r for r in rows if r["id"] in labeled]
        jobs = [j for s in args.strategies for j in P.candidate_jobs(store, rows, s)]
        # Benchmarks must evaluate every candidate; production stops at the first verified site.
        counts = P.verify_domains(store, fetcher, jobs, workers=args.workers,
                                  stop_on_first_party=args.set not in ("bench", "labeled"))
    out = {"businesses": len(rows), "outcomes": dict(counts), "fetch": fetcher.stats,
           "seconds": round(time.monotonic() - start, 1)}
    store.finish_run("ok", out)
    _print(out)


def cmd_resolve(args):
    from . import resolve
    store = _store()
    store.start_run("resolve")
    out = resolve.resolve_all(store)
    store.finish_run("ok", out)
    _print(out)


def cmd_audit(args):
    from . import audit
    store = _store()
    store.start_run("audit_" + args.action)
    if args.action == "export":
        out = audit.export_worksheet(store, n=args.n, name=args.name)
    else:
        if not (args.file and args.source):
            raise SystemExit("audit import needs --file and --source")
        out = audit.import_results(store, args.file, args.source)
    store.finish_run("ok" if out.get("status", "ok") == "ok" else "error", out)
    _print(out)
    if out.get("status") == "rejected":
        raise SystemExit(1)


def cmd_benchmark(args):
    from . import benchmark
    store = _store()
    store.start_run("benchmark")
    out = benchmark.run(store)
    store.finish_run("ok", out)
    _print(out)


def cmd_learn(args):
    from . import learning
    store = _store()
    store.start_run("learn")
    out = learning.review(store, apply=not args.dry_run)
    store.finish_run("ok", out)
    _print(out)


def cmd_score(args):
    from . import scoring
    store = _store()
    store.start_run("score")
    out = scoring.score_all(store)
    store.finish_run("ok", out)
    _print(out)


def cmd_build_sites(args):
    from .sitegen import build
    store = _store()
    store.start_run("build-sites")
    out = build.build_top(store, limit=args.limit, lighthouse=args.lighthouse)
    store.finish_run("ok", out)
    _print(out)


def cmd_export_demos(args):
    from .sitegen import deploy
    store = _store()
    target = deploy.preview_target(args.project, deploy.demo_base_url()) if args.upload else None
    out = deploy.export_demos(store)
    if target:
        out["target"] = {k: target[k] for k in ("project", "production_branch", "hosts", "created")}
        base = deploy.demo_base_url()
        root = Path(out["root"])
        tokens = deploy.exported_tokens(root)
        out["verified"] = False
        try:
            out["upload"] = deploy.upload_cloudflare(root, args.project, target["production_branch"])
            if out["upload"]["returncode"] == 0:
                out["smoke"] = deploy.smoke_check(root, base)
            smoke = out.get("smoke") or {}
            # Live outreach only links to previews of the latest upload, and only if a real
            # preview answered with its own canonical URL and an unknown path gave a 404.
            out["verified"] = bool(out["upload"]["returncode"] == 0 and tokens
                                   and smoke.get("preview_ok") is True and smoke.get("unknown_path_404"))
        finally:
            # Logged even if the upload is interrupted, so an unchecked deployment never
            # leaves an older verification in force. Tokens stay in the private store only.
            upload = out.get("upload") or {}
            store.log("deploy", "demos_uploaded", None, {
                "project": args.project, "count": out["exported"], "returncode": upload.get("returncode"),
                "timed_out": upload.get("timed_out"), "smoke": out.get("smoke") or {}, "base_url": base,
                "verified": out["verified"], "tokens": tokens if out["verified"] else []})
    _print(out)


def cmd_outreach(args):
    from .sales import outreach
    store = _store()
    store.start_run(f"outreach:{args.action}")
    if args.action == "draft":
        out = outreach.draft_batch(store, limit=args.limit)
    elif args.action == "approve":
        out = outreach.approve(store, args.batch, approver=args.approver)
    elif args.action == "send":
        out = outreach.send_approved(store, live=args.live)
    elif args.action == "followups":
        out = outreach.schedule_followups(store)
    else:
        out = outreach.process_inbound(store, Path(args.inbound))
    store.finish_run("ok", out)
    _print(out)


def cmd_suppress(args):
    from .sales import compliance
    store = _store()
    _print(compliance.suppress(store, args.kind, args.value, args.reason))


def cmd_order(args):
    from .sales import payments
    store = _store()
    store.start_run(f"order:{args.action}")
    if args.action == "create":
        out = payments.create_order(store, args.business, args.offer)
    elif args.action == "mark-paid":
        out = payments.mark_paid_sandbox(store, args.order)
    else:
        out = payments.handle_webhook(store, Path(args.payload).read_bytes(), args.signature or "")
    store.finish_run("ok", out)
    _print(out)


def cmd_deliver(args):
    from .sales import delivery
    store = _store()
    store.start_run("deliver")
    out = delivery.deliver_paid(store)
    store.finish_run("ok", out)
    _print(out)


def cmd_run(args):
    from .ops import scheduler
    _print(scheduler.run_cycle(_store(), stages=args.stages, network=not args.offline))


def cmd_daemon(args):
    from .ops import scheduler
    scheduler.daemon(interval_s=args.interval, network=not args.offline)


def cmd_backup(args):
    from .ops import backup
    _print(backup.backup(_store(), keep=args.keep))


def cmd_restore(args):
    from .ops import backup
    _print(backup.restore(Path(args.file), force=args.force))


def cmd_health(args):
    from .ops import health
    report = health.check(_store())
    _print(report)
    sys.exit(0 if report["status"] != "critical" else 2)


def cmd_dashboard(args):
    from . import dashboard
    store = _store()
    path = dashboard.write(store, aggregate_only=args.aggregate_only)
    _print({"dashboard": str(path)})


def cmd_report(args):
    from . import report
    text = report.markdown(_store())
    out = Path(args.output)
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(text, encoding="utf-8")
    _print({"report": str(out), "lines": text.count(chr(10))})


def cmd_status(args):
    from . import dashboard
    _print(dashboard.metrics(_store()))


def main(argv=None) -> None:
    os.umask(0o077)
    p = argparse.ArgumentParser(prog="wse", description=__doc__)
    sub = p.add_subparsers(dest="cmd", required=True)
    s = sub.add_parser("snapshot"); s.add_argument("--markets", nargs="*", choices=list(config.MARKETS)); s.set_defaults(fn=cmd_snapshot)
    s = sub.add_parser("ingest"); s.set_defaults(fn=cmd_ingest)
    s = sub.add_parser("build-builder-index"); s.add_argument("--source-glob", required=True)
    s.set_defaults(fn=cmd_build_builder_index)
    s = sub.add_parser("build-domain-index"); s.add_argument("--source", required=True); s.set_defaults(fn=cmd_build_domain_index)
    for name, fn in (("discover", cmd_discover), ("verify", cmd_verify)):
        s = sub.add_parser(name)
        s.add_argument("--set", choices=["bench", "labeled", "pool", "listed", "defunct"], required=True)
        s.add_argument("--strategies", nargs="+", default=["email_domain_v1", "cc_exact_v1", "cc_fuzzy_v1"])
        s.add_argument("--workers", type=int, default=config.settings()["fetch"]["workers"])
        s.add_argument("--limit", type=int, default=0)
        s.add_argument("--listed", action="store_true", help="verify listed websites (ground truth / quality)")
        s.set_defaults(fn=fn)
    sub.add_parser("resolve").set_defaults(fn=cmd_resolve)
    sub.add_parser("benchmark").set_defaults(fn=cmd_benchmark)
    s = sub.add_parser("audit"); s.add_argument("action", choices=["export", "import"])
    s.add_argument("--n", type=int, default=50); s.add_argument("--name"); s.add_argument("--file"); s.add_argument("--source")
    s.set_defaults(fn=cmd_audit)
    s = sub.add_parser("learn"); s.add_argument("--dry-run", action="store_true"); s.set_defaults(fn=cmd_learn)
    sub.add_parser("score").set_defaults(fn=cmd_score)
    s = sub.add_parser("build-sites"); s.add_argument("--limit", type=int, default=10)
    s.add_argument("--lighthouse", action="store_true"); s.set_defaults(fn=cmd_build_sites)
    s = sub.add_parser("export-demos"); s.add_argument("--upload", action="store_true")
    s.add_argument("--project", default="wse-previews"); s.set_defaults(fn=cmd_export_demos)
    s = sub.add_parser("outreach"); s.add_argument("action", choices=["draft", "approve", "send", "followups", "inbound"])
    s.add_argument("--limit", type=int, default=25); s.add_argument("--batch"); s.add_argument("--approver", default="")
    s.add_argument("--live", action="store_true"); s.add_argument("--inbound"); s.set_defaults(fn=cmd_outreach)
    s = sub.add_parser("suppress"); s.add_argument("kind", choices=["email", "phone", "domain", "business"])
    s.add_argument("value"); s.add_argument("--reason", default="opt_out"); s.set_defaults(fn=cmd_suppress)
    s = sub.add_parser("order"); s.add_argument("action", choices=["create", "mark-paid", "webhook"])
    s.add_argument("--business"); s.add_argument("--offer"); s.add_argument("--order")
    s.add_argument("--payload"); s.add_argument("--signature"); s.set_defaults(fn=cmd_order)
    sub.add_parser("deliver").set_defaults(fn=cmd_deliver)
    s = sub.add_parser("run"); s.add_argument("--stages", nargs="*"); s.add_argument("--offline", action="store_true")
    s.set_defaults(fn=cmd_run)
    s = sub.add_parser("daemon"); s.add_argument("--interval", type=int, default=3600)
    s.add_argument("--offline", action="store_true"); s.set_defaults(fn=cmd_daemon)
    s = sub.add_parser("backup"); s.add_argument("--keep", type=int, default=14); s.set_defaults(fn=cmd_backup)
    s = sub.add_parser("restore"); s.add_argument("file"); s.add_argument("--force", action="store_true"); s.set_defaults(fn=cmd_restore)
    sub.add_parser("health").set_defaults(fn=cmd_health)
    s = sub.add_parser("dashboard"); s.add_argument("--aggregate-only", action="store_true"); s.set_defaults(fn=cmd_dashboard)
    sub.add_parser("status").set_defaults(fn=cmd_status)
    s = sub.add_parser("report"); s.add_argument("--output", default=str(config.ROOT / "docs" / "BENCHMARKS.md"))
    s.set_defaults(fn=cmd_report)
    args = p.parse_args(argv)
    args.fn(args)


if __name__ == "__main__":
    main()
