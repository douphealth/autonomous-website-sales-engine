"""Health checks and alerting (local log; optional webhook via WSE_ALERT_WEBHOOK)."""
from __future__ import annotations

import json
import os
import shutil
from datetime import datetime, timezone
from urllib.request import Request, urlopen

from .. import config
from ..store import Store, now_iso


def _age_hours(ts: str | None) -> float | None:
    if not ts:
        return None
    then = datetime.strptime(ts, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)
    return round((datetime.now(timezone.utc) - then).total_seconds() / 3600, 2)


def check(store: Store) -> dict:
    issues: list[tuple[str, str]] = []
    integrity = store.one("PRAGMA quick_check")[0]
    if integrity != "ok":
        issues.append(("critical", f"database quick_check: {integrity}"))
    last_ok = store.one("SELECT MAX(finished_at) FROM runs WHERE command='cycle' AND status='ok'")[0]
    age = _age_hours(last_ok)
    if age is None:
        issues.append(("warn", "no completed scheduler cycle yet"))
    elif age > 30:
        issues.append(("critical", f"last successful cycle {age} h ago"))
    failed = store.one("SELECT COUNT(*) FROM runs WHERE status NOT IN ('ok','running') AND started_at > strftime('%Y-%m-%dT%H:%M:%SZ','now','-1 day')")[0]
    if failed:
        issues.append(("warn", f"{failed} failed runs in 24 h"))
    stuck = store.one("SELECT COUNT(*) FROM runs WHERE status='running' AND started_at < strftime('%Y-%m-%dT%H:%M:%SZ','now','-12 hours')")[0]
    if stuck:
        issues.append(("warn", f"{stuck} runs never finished (crash or kill)"))
    dead = store.one("SELECT COUNT(*) FROM jobs WHERE status='dead'")[0]
    if dead:
        issues.append(("warn", f"{dead} dead jobs"))
    web = store.one("""SELECT COUNT(*) n, SUM(outcome NOT IN ('200','301','302','304','404','403','robots_disallowed','dns_error')) bad
                       FROM source_calls WHERE provider='web' AND ts > strftime('%Y-%m-%dT%H:%M:%SZ','now','-1 day')""")
    if web["n"] and (web["bad"] or 0) / web["n"] > 0.5:
        issues.append(("warn", f"web error rate {(web['bad'] or 0) / web['n']:.0%} in 24 h"))
    budget = config.settings()["budgets"]["dataforseo_usd"]
    spend = store.spend("dataforseo")
    if spend > budget:
        issues.append(("critical", f"DataForSEO spend {spend:.2f} exceeds cap {budget:.2f}"))
    free_gb = shutil.disk_usage(config.data_dir()).free / 1e9
    if free_gb < 5:
        issues.append(("critical" if free_gb < 1 else "warn", f"low disk: {free_gb:.1f} GB free"))
    model = store.one("SELECT value FROM meta WHERE key='absence_model'")
    if not model or json.loads(model[0]).get("status") != "ok":
        issues.append(("warn", "absence model not calibrated; no absence claims will be made"))
    control = store.one("SELECT value FROM meta WHERE key='verifier_control'")
    if control:
        fp = json.loads(control[0]).get("fp_rate")
        if fp is not None and fp > 0.02:
            issues.append(("critical", f"verifier false-positive rate {fp:.1%} above 2 %"))
    last_backup = store.one("SELECT MAX(ts) FROM events WHERE kind='backup_ok'")[0]
    b_age = _age_hours(last_backup)
    if b_age is None or b_age > 36:
        issues.append(("warn", "no backup in 36 h"))
    status = "critical" if any(s == "critical" for s, _ in issues) else "warn" if issues else "ok"
    report = {"status": status, "checked_at": now_iso(), "issues": [{"severity": s, "message": m} for s, m in issues],
              "last_cycle_age_h": age, "last_backup_age_h": b_age, "disk_free_gb": round(free_gb, 1),
              "dataforseo_spend_usd": round(spend, 4)}
    if status != "ok":
        alert(store, report)
    return report


def alert(store: Store, report: dict) -> None:
    line = json.dumps({"ts": now_iso(), "status": report["status"], "issues": report["issues"]})
    path = config.data_dir() / "alerts.log"
    with open(path, "a", encoding="utf-8") as f:
        f.write(line + "\n")
    store.log("ops", "alert", report["status"], {"issues": report["issues"]})
    hook = os.environ.get("WSE_ALERT_WEBHOOK")
    if hook and report["status"] == "critical":
        try:
            req = Request(hook, data=json.dumps({"text": f"WSE {report['status']}: " +
                                                 "; ".join(i["message"] for i in report["issues"])}).encode(),
                          headers={"Content-Type": "application/json"}, method="POST")
            urlopen(req, timeout=10).close()
        except OSError:
            pass  # alert delivery failure must not crash the health check

