"""Unattended operation: one `cycle` runs every stage with per-stage work caps;
interrupted work resumes next cycle because all evidence is persisted with TTLs.
A lock file prevents overlapping cycles; a stale lock (dead PID or > 6 h) is
taken over. Outreach is drafted automatically but never approved automatically.
"""
from __future__ import annotations

import json
import os
import time
import traceback
from pathlib import Path

from .. import config
from ..store import Store, now_iso

DEFAULT_STAGES = ["snapshot", "ingest", "discover_pool", "verify_pool", "verify_listed", "discover_defunct",
                  "verify_defunct", "benchmark", "learn", "resolve", "score", "build_sites", "outreach_draft",
                  "send_approved", "followups", "deliver", "backup", "dashboard", "health"]
NETWORK_STAGES = {"snapshot", "verify_pool", "verify_listed", "verify_defunct", "build_sites"}
CAPS = {"verify_pool": 2500, "verify_listed": 1500, "verify_defunct": 1500, "build_sites": 15, "outreach_draft": 25}
LOCK_STALE_S = 6 * 3600


def lock_path() -> Path:
    return config.data_dir() / ".cycle.lock"


def _pid_alive(pid: int) -> bool:
    if pid <= 0:
        return False
    try:
        if os.name == "nt":
            import ctypes
            handle = ctypes.windll.kernel32.OpenProcess(0x1000, False, pid)  # PROCESS_QUERY_LIMITED_INFORMATION
            if not handle:
                return False
            ctypes.windll.kernel32.CloseHandle(handle)
            return True
        os.kill(pid, 0)
        return True
    except OSError:
        return False


def acquire_lock() -> bool:
    path = lock_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    if path.exists():
        try:
            info = json.loads(path.read_text(encoding="utf-8"))
        except (ValueError, OSError):
            info = {}
        if _pid_alive(int(info.get("pid", 0))) and time.time() - info.get("ts", 0) < LOCK_STALE_S:
            return False
    path.write_text(json.dumps({"pid": os.getpid(), "ts": time.time()}), encoding="utf-8")
    return True


def release_lock() -> None:
    lock_path().unlink(missing_ok=True)


def _snapshot_age_days() -> float | None:
    from ..sources.overture import snapshot_path
    manifest = snapshot_path() / "_manifest.json"
    if not manifest.is_file():
        return None
    return (time.time() - manifest.stat().st_mtime) / 86400


def _stage(store: Store, name: str):
    from .. import benchmark, dashboard, learning, pipeline as P, resolve, scoring
    from ..discovery.domains import DomainIndex
    from ..net import Fetcher
    from ..sales import delivery, outreach
    from ..sitegen import build as sitebuild
    from ..sources import overture
    from . import backup, health

    def unscreened(rows, strategies):
        out = []
        for r in rows:
            n = store.one(f"""SELECT COUNT(DISTINCT strategy) FROM evidence WHERE business_id=? AND kind='discovery_run'
                              AND strategy IN ({','.join('?' * len(strategies))})""", (r["id"], *strategies))[0]
            if n < len(strategies):
                out.append(r)
        return out

    def pending_jobs(rows, strategies, cap):
        jobs = []
        for r in rows:
            for s in strategies:
                for j in P.candidate_jobs(store, [r], s):
                    if not P._identity_evidence(store, r["id"], j[1]):
                        jobs.append(j)
            if len({j[0]["id"] for j in jobs}) >= cap:
                break
        return jobs

    policy = learning.policy_strategies(store, learning.current_champion(store))
    if name == "snapshot":
        age = _snapshot_age_days()
        if age is not None and age < 7:
            return {"skipped": f"snapshot {age:.1f} days old"}
        return overture.build_snapshot(store=store)
    if name == "ingest":
        from ..sources.overture import snapshot_path
        manifest = snapshot_path() / "_manifest.json"
        stamp = json.loads(manifest.read_text(encoding="utf-8")).get("created_at") if manifest.is_file() else None
        seen = store.one("SELECT value FROM meta WHERE key='ingested_snapshot'")
        if stamp and seen and seen[0] == stamp and store.one("SELECT COUNT(*) FROM businesses")[0]:
            return {"skipped": "snapshot already ingested"}
        out = {"ingest": overture.ingest(store), "clusters": overture.assign_clusters(store)}
        if stamp:
            with store.tx() as db:
                db.execute("INSERT OR REPLACE INTO meta VALUES('ingested_snapshot', ?)", (stamp,))
        return out
    if name in ("discover_pool", "discover_defunct"):
        rows = P.candidate_pool(store) if name == "discover_pool" else P.defunct_listed(store)
        todo = unscreened(rows, policy)
        if not todo:
            return {"skipped": "all screened"}
        index = DomainIndex()
        return {"businesses": len(todo), **{s: dict(P.run_discovery(store, index, todo, s)) for s in policy}}
    if name in ("verify_pool", "verify_defunct"):
        rows = P.candidate_pool(store) if name == "verify_pool" else P.defunct_listed(store)
        jobs = pending_jobs(rows, policy, CAPS[name])
        if not jobs:
            return {"skipped": "nothing pending"}
        return dict(P.verify_domains(store, Fetcher(store), jobs, workers=config.settings()["fetch"]["workers"]))
    if name == "verify_listed":
        rows = [r for r in P.representatives(store) if P.listed_domains(r)
                and any(not P._identity_evidence(store, r["id"], d) for d in P.listed_domains(r)[:2])][:CAPS[name]]
        if not rows:
            return {"skipped": "all listed sites verified"}
        return dict(P.verify_listed(store, Fetcher(store), rows, workers=config.settings()["fetch"]["workers"]))
    if name == "benchmark":
        return {k: v for k, v in benchmark.run(store).items() if k in ("ground_truth_labels", "absence_model", "verifier_negative_control")}
    if name == "learn":
        return learning.review(store)
    if name == "resolve":
        return resolve.resolve_all(store)["states"]
    if name == "score":
        return scoring.score_all(store)
    if name == "build_sites":
        missing = store.one("""SELECT COUNT(*) FROM opportunities o WHERE o.qualified=1 AND NOT EXISTS
                               (SELECT 1 FROM sites s WHERE s.business_id=o.business_id)""")[0]
        if not missing:
            return {"skipped": "all qualified leads have sites"}
        rows = store.q("""SELECT b.* FROM opportunities o JOIN businesses b ON b.id=o.business_id WHERE o.qualified=1
                          AND NOT EXISTS (SELECT 1 FROM sites s WHERE s.business_id=o.business_id)
                          ORDER BY o.verified DESC, o.tier='A' DESC, o.expected_value_usd DESC LIMIT ?""", (CAPS[name],))
        results = [sitebuild.build_one(store, dict(r)) for r in rows]
        return {"built": len(results), "qa_passed": sum(r["status"] == "qa_passed" for r in results)}
    if name == "outreach_draft":
        return outreach.draft_batch(store, limit=CAPS[name])
    if name == "send_approved":
        return outreach.send_approved(store, live=os.environ.get("WSE_OUTREACH_MODE") == "live")
    if name == "followups":
        return outreach.schedule_followups(store)
    if name == "deliver":
        return delivery.deliver_paid(store)
    if name == "backup":
        return {k: v for k, v in backup.backup(store).items() if k != "rows"}
    if name == "dashboard":
        return {"path": str(dashboard.write(store))}
    if name == "health":
        return health.check(store)
    raise ValueError(f"unknown stage {name}")


def run_cycle(store: Store, stages: list[str] | None = None, network: bool = True) -> dict:
    if not acquire_lock():
        return {"status": "skipped", "reason": "another cycle is running"}
    store.start_run("cycle")
    summary: dict = {"stages": {}, "started_at": now_iso()}
    status = "ok"
    try:
        for name in stages or DEFAULT_STAGES:
            if not network and name in NETWORK_STAGES:
                summary["stages"][name] = {"skipped": "offline"}
                continue
            start = time.monotonic()
            try:
                result = _stage(store, name)
                summary["stages"][name] = {"ok": True, "seconds": round(time.monotonic() - start, 1), "result": result}
            except Exception as exc:  # isolate stage failures; later stages still run
                status = "degraded"
                summary["stages"][name] = {"ok": False, "seconds": round(time.monotonic() - start, 1),
                                           "error": f"{type(exc).__name__}: {str(exc)[:300]}"}
                store.log("scheduler", "stage_failed", name, {"error": traceback.format_exc()[-1500:]})
    finally:
        store.finish_run(status, summary)
        release_lock()
    summary["status"] = status
    return summary


def daemon(interval_s: int = 3600, network: bool = True) -> None:
    while True:
        start = time.monotonic()
        store = Store()
        try:
            result = run_cycle(store, network=network)
            print(json.dumps({"cycle": result.get("status"), "at": now_iso()}), flush=True)
        finally:
            store.close()
        time.sleep(max(60, interval_s - (time.monotonic() - start)))
