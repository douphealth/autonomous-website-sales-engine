"""Durable private SQLite store: migrations, append-only decision ledger,
source-call accounting, resumable job queue and commercial lifecycle tables."""
from __future__ import annotations

import json
import os
import sqlite3
import subprocess
import threading
import time
import uuid
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterable, Iterator

from . import config
from .privacy import private_file

MIGRATIONS: list[str] = [
    # v1 core evidence model
    """
    CREATE TABLE runs(
      id TEXT PRIMARY KEY, command TEXT NOT NULL, started_at TEXT NOT NULL, finished_at TEXT,
      status TEXT NOT NULL DEFAULT 'running', git_commit TEXT, summary TEXT);
    CREATE TABLE businesses(
      id TEXT PRIMARY KEY, source TEXT NOT NULL, source_id TEXT NOT NULL, release TEXT NOT NULL,
      name TEXT NOT NULL, name_key TEXT NOT NULL, brand TEXT, trade TEXT NOT NULL, category TEXT NOT NULL,
      market TEXT NOT NULL, street TEXT, city TEXT, city_key TEXT, region TEXT, postcode TEXT,
      lat REAL, lon REAL, phone TEXT, phone_key TEXT, email TEXT, email_domain TEXT,
      listed_websites TEXT NOT NULL DEFAULT '[]', listed_socials TEXT NOT NULL DEFAULT '[]',
      confidence REAL, operating_status TEXT, provenance TEXT NOT NULL,
      first_seen TEXT NOT NULL, last_seen TEXT NOT NULL, cluster_id TEXT);
    CREATE INDEX biz_name ON businesses(name_key, city_key);
    CREATE INDEX biz_phone ON businesses(phone_key);
    CREATE INDEX biz_cluster ON businesses(cluster_id);
    CREATE INDEX biz_trade ON businesses(market, trade);
    CREATE TABLE evidence(
      id INTEGER PRIMARY KEY, business_id TEXT NOT NULL REFERENCES businesses(id),
      kind TEXT NOT NULL, source TEXT NOT NULL, strategy TEXT NOT NULL, subject TEXT NOT NULL,
      state TEXT NOT NULL, score REAL, detail TEXT NOT NULL DEFAULT '{}',
      observed_at TEXT NOT NULL, expires_at TEXT, run_id TEXT,
      UNIQUE(business_id, kind, strategy, subject));
    CREATE INDEX ev_biz ON evidence(business_id, kind);
    CREATE TABLE events(
      id INTEGER PRIMARY KEY, ts TEXT NOT NULL, run_id TEXT, actor TEXT NOT NULL,
      kind TEXT NOT NULL, subject TEXT, payload TEXT NOT NULL DEFAULT '{}');
    CREATE TRIGGER events_no_update BEFORE UPDATE ON events BEGIN SELECT RAISE(ABORT,'ledger is append-only'); END;
    CREATE TRIGGER events_no_delete BEFORE DELETE ON events BEGIN SELECT RAISE(ABORT,'ledger is append-only'); END;
    CREATE TABLE source_calls(
      id INTEGER PRIMARY KEY, ts TEXT NOT NULL, run_id TEXT, provider TEXT NOT NULL,
      operation TEXT NOT NULL, outcome TEXT NOT NULL, latency_ms INTEGER, bytes INTEGER,
      cost_usd REAL NOT NULL DEFAULT 0, error TEXT);
    CREATE INDEX calls_provider ON source_calls(provider, ts);
    CREATE TABLE fetch_cache(
      url TEXT PRIMARY KEY, fetched_at INTEGER NOT NULL, expires_at INTEGER NOT NULL,
      status INTEGER, final_url TEXT, content_type TEXT, body BLOB, headers TEXT, error TEXT,
      elapsed_ms INTEGER, redirects TEXT);
    CREATE TABLE jobs(
      id INTEGER PRIMARY KEY, kind TEXT NOT NULL, key TEXT NOT NULL, payload TEXT NOT NULL DEFAULT '{}',
      status TEXT NOT NULL DEFAULT 'pending', attempts INTEGER NOT NULL DEFAULT 0,
      max_attempts INTEGER NOT NULL DEFAULT 3, run_after INTEGER NOT NULL DEFAULT 0,
      lease_until INTEGER NOT NULL DEFAULT 0, last_error TEXT, result TEXT,
      created_at INTEGER NOT NULL, updated_at INTEGER NOT NULL, UNIQUE(kind, key));
    CREATE INDEX jobs_ready ON jobs(status, run_after);
    CREATE TABLE resolutions(
      business_id TEXT PRIMARY KEY REFERENCES businesses(id), website_state TEXT NOT NULL,
      website TEXT, p_has_website REAL, quality_score REAL, quality_issues TEXT NOT NULL DEFAULT '[]',
      reasons TEXT NOT NULL DEFAULT '[]', model_version TEXT NOT NULL, resolved_at TEXT NOT NULL);
    CREATE TABLE labels(
      id INTEGER PRIMARY KEY, business_id TEXT NOT NULL REFERENCES businesses(id),
      label TEXT NOT NULL, value TEXT NOT NULL, source TEXT NOT NULL, independent INTEGER NOT NULL,
      evidence_ref TEXT, created_at TEXT NOT NULL, UNIQUE(business_id, label, source));
    CREATE TABLE strategies(
      name TEXT PRIMARY KEY, kind TEXT NOT NULL, status TEXT NOT NULL, params TEXT NOT NULL DEFAULT '{}',
      created_at TEXT NOT NULL, promoted_at TEXT, retired_at TEXT, note TEXT);
    CREATE TABLE strategy_metrics(
      id INTEGER PRIMARY KEY, ts TEXT NOT NULL, run_id TEXT, strategy TEXT NOT NULL, benchmark TEXT NOT NULL,
      n INTEGER NOT NULL, tp INTEGER NOT NULL, fp INTEGER NOT NULL, fn INTEGER NOT NULL,
      precision REAL, recall REAL, precision_lo REAL, recall_lo REAL, recall_hi REAL,
      cost_usd REAL NOT NULL DEFAULT 0, latency_ms REAL, detail TEXT NOT NULL DEFAULT '{}');
    """,
    # v2 commercial lifecycle
    """
    CREATE TABLE opportunities(
      business_id TEXT PRIMARY KEY REFERENCES businesses(id), qualified INTEGER NOT NULL,
      tier TEXT NOT NULL, score REAL NOT NULL, expected_value_usd REAL NOT NULL,
      p_purchase REAL NOT NULL, components TEXT NOT NULL, disqualifiers TEXT NOT NULL DEFAULT '[]',
      model_version TEXT NOT NULL, scored_at TEXT NOT NULL);
    CREATE TABLE crm(
      business_id TEXT PRIMARY KEY REFERENCES businesses(id), stage TEXT NOT NULL,
      next_action_at TEXT, touches INTEGER NOT NULL DEFAULT 0, offer_arm TEXT, updated_at TEXT NOT NULL);
    CREATE TABLE outreach(
      id TEXT PRIMARY KEY, business_id TEXT NOT NULL REFERENCES businesses(id), channel TEXT NOT NULL,
      template TEXT NOT NULL, variant TEXT, subject TEXT, body TEXT NOT NULL, status TEXT NOT NULL,
      created_at TEXT NOT NULL, approved_at TEXT, sent_at TEXT, provider_ref TEXT, touch INTEGER NOT NULL);
    CREATE TABLE suppression(
      kind TEXT NOT NULL, value_key TEXT NOT NULL, reason TEXT NOT NULL, added_at TEXT NOT NULL,
      PRIMARY KEY(kind, value_key));
    CREATE TABLE sites(
      business_id TEXT NOT NULL REFERENCES businesses(id), version INTEGER NOT NULL, path TEXT NOT NULL,
      content_hash TEXT NOT NULL, qa TEXT NOT NULL, status TEXT NOT NULL, built_at TEXT NOT NULL,
      demo_token TEXT, PRIMARY KEY(business_id, version));
    CREATE TABLE orders(
      id TEXT PRIMARY KEY, business_id TEXT NOT NULL REFERENCES businesses(id), offer TEXT NOT NULL,
      amount_cents INTEGER NOT NULL, recurring_cents INTEGER NOT NULL DEFAULT 0, currency TEXT NOT NULL,
      status TEXT NOT NULL, provider TEXT NOT NULL, mode TEXT NOT NULL, provider_ref TEXT,
      checkout_url TEXT, idempotency_key TEXT NOT NULL UNIQUE, created_at TEXT NOT NULL, paid_at TEXT,
      delivered_at TEXT);
    CREATE TABLE outcomes(
      id INTEGER PRIMARY KEY, business_id TEXT NOT NULL REFERENCES businesses(id), kind TEXT NOT NULL,
      value REAL, source TEXT NOT NULL, outreach_id TEXT, ts TEXT NOT NULL, detail TEXT NOT NULL DEFAULT '{}');
    CREATE TABLE experiments(
      name TEXT PRIMARY KEY, kind TEXT NOT NULL, arms TEXT NOT NULL, status TEXT NOT NULL,
      started_at TEXT NOT NULL, ended_at TEXT, result TEXT);
    CREATE TABLE assignments(
      experiment TEXT NOT NULL REFERENCES experiments(name), unit TEXT NOT NULL, arm TEXT NOT NULL,
      assigned_at TEXT NOT NULL, PRIMARY KEY(experiment, unit));
    """,
    # v3 independent verification surfaced on resolutions and opportunities
    """
    ALTER TABLE resolutions ADD COLUMN verification TEXT NOT NULL DEFAULT 'model';
    ALTER TABLE opportunities ADD COLUMN verified INTEGER NOT NULL DEFAULT 0;
    """,
]


def now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _git_commit() -> str:
    try:
        return subprocess.run(["git", "rev-parse", "HEAD"], cwd=config.ROOT, capture_output=True,
                              text=True, timeout=5).stdout.strip()
    except (OSError, subprocess.SubprocessError):
        return ""


class Store:
    def __init__(self, path: str | Path | None = None):
        """``path=':memory:'`` for tests; default is the private data directory."""
        if path == ":memory:":
            self.path = None
            self.db = sqlite3.connect(":memory:", check_same_thread=False)
        else:
            if config.in_ci():
                raise RuntimeError("Persistent raw business store is forbidden in public CI")
            self.path = Path(path or config.db_path())
            private_file(self.path)
            self.db = sqlite3.connect(self.path, timeout=30, check_same_thread=False)
            self.db.execute("PRAGMA journal_mode=WAL")
            self.db.execute("PRAGMA synchronous=NORMAL")
        self.db.row_factory = sqlite3.Row
        self.db.execute("PRAGMA foreign_keys=ON")
        self.db.execute("PRAGMA busy_timeout=30000")
        self.run_id: str | None = None
        self.lock = threading.RLock()
        self._calls: list[tuple] = []
        self.migrate()

    # schema --------------------------------------------------------------
    def migrate(self) -> int:
        self.db.execute("CREATE TABLE IF NOT EXISTS meta(key TEXT PRIMARY KEY, value TEXT NOT NULL)")
        row = self.db.execute("SELECT value FROM meta WHERE key='schema_version'").fetchone()
        version = int(row[0]) if row else 0
        for index, sql in enumerate(MIGRATIONS[version:], start=version + 1):
            # One atomic transaction per migration: DDL and version bump commit together.
            try:
                self.db.executescript(f"BEGIN;\n{sql}\nINSERT OR REPLACE INTO meta "
                                      f"VALUES('schema_version','{index}');\nCOMMIT;")
            except sqlite3.Error:
                if self.db.in_transaction:
                    self.db.execute("ROLLBACK")
                raise
            version = index
        return version

    # runs and ledger -----------------------------------------------------
    def start_run(self, command: str) -> str:
        self.run_id = time.strftime("%Y%m%dT%H%M%S") + "-" + uuid.uuid4().hex[:6]
        with self.db:
            self.db.execute("INSERT INTO runs(id,command,started_at,git_commit) VALUES(?,?,?,?)",
                            (self.run_id, command, now_iso(), _git_commit()))
        self.log("system", "run_started", command)
        return self.run_id

    def finish_run(self, status: str, summary: dict | None = None) -> None:
        self.flush_calls()
        if not self.run_id:
            return
        with self.db:
            self.db.execute("UPDATE runs SET finished_at=?, status=?, summary=? WHERE id=?",
                            (now_iso(), status, json.dumps(summary or {}, sort_keys=True, default=str),
                             self.run_id))
        self.log("system", "run_finished", status)

    def log(self, actor: str, kind: str, subject: str | None = None, payload: dict | None = None) -> None:
        with self.lock, self.db:
            self.db.execute("INSERT INTO events(ts,run_id,actor,kind,subject,payload) VALUES(?,?,?,?,?,?)",
                            (now_iso(), self.run_id, actor, kind, subject,
                             json.dumps(payload or {}, sort_keys=True, default=str)))

    def record_call(self, provider: str, operation: str, outcome: str, *, latency_ms: int | None = None,
                    nbytes: int | None = None, cost_usd: float = 0.0, error: str | None = None) -> None:
        # Buffered (flushed every 250 calls, on any cost-bearing call, and on finish/close)
        # so high-volume fetch accounting does not contend with evidence writes.
        row = (now_iso(), self.run_id, provider, operation, outcome, latency_ms, nbytes, cost_usd,
               (error or "")[:300] or None)
        with self.lock:
            self._calls.append(row)
            if len(self._calls) >= 250 or cost_usd:
                self.flush_calls()

    def flush_calls(self) -> None:
        with self.lock:
            if not self._calls:
                return
            rows, self._calls = self._calls, []
            with self.db:
                self.db.executemany("""INSERT INTO source_calls(ts,run_id,provider,operation,outcome,latency_ms,bytes,cost_usd,error)
                                       VALUES(?,?,?,?,?,?,?,?,?)""", rows)

    def spend(self, provider: str) -> float:
        self.flush_calls()
        return float(self.db.execute("SELECT COALESCE(SUM(cost_usd),0) FROM source_calls WHERE provider=?",
                                     (provider,)).fetchone()[0])

    # evidence --------------------------------------------------------------
    def add_evidence(self, business_id: str, kind: str, source: str, strategy: str, subject: str,
                     state: str, score: float | None = None, detail: dict | None = None,
                     ttl_s: int | None = None) -> None:
        observed = now_iso()
        expires = None
        if ttl_s:
            expires = datetime.fromtimestamp(time.time() + ttl_s, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        with self.lock, self.db:
            self.db.execute("""INSERT INTO evidence(business_id,kind,source,strategy,subject,state,score,detail,observed_at,expires_at,run_id)
                               VALUES(?,?,?,?,?,?,?,?,?,?,?)
                               ON CONFLICT(business_id,kind,strategy,subject) DO UPDATE SET
                               state=excluded.state, score=excluded.score, detail=excluded.detail,
                               observed_at=excluded.observed_at, expires_at=excluded.expires_at,
                               run_id=excluded.run_id, source=excluded.source""",
                            (business_id, kind, source, strategy, subject, state, score,
                             json.dumps(detail or {}, sort_keys=True, default=str), observed, expires, self.run_id))

    def evidence_for(self, business_id: str, kind: str | None = None, include_expired: bool = False) -> list[sqlite3.Row]:
        sql = "SELECT * FROM evidence WHERE business_id=?"
        args: list[Any] = [business_id]
        if kind:
            sql += " AND kind=?"
            args.append(kind)
        if not include_expired:
            sql += " AND (expires_at IS NULL OR expires_at > ?)"
            args.append(now_iso())
        return self.db.execute(sql + " ORDER BY id", args).fetchall()

    def add_label(self, business_id: str, label: str, value: str, source: str, *, independent: bool,
                  evidence_ref: str | None = None) -> None:
        """Ground-truth labels. ``independent`` must be False for anything derived from
        this engine's own predictions; only independent labels train or promote strategies."""
        with self.db:
            self.db.execute("""INSERT INTO labels(business_id,label,value,source,independent,evidence_ref,created_at)
                               VALUES(?,?,?,?,?,?,?) ON CONFLICT(business_id,label,source) DO UPDATE SET
                               value=excluded.value, independent=excluded.independent,
                               evidence_ref=excluded.evidence_ref, created_at=excluded.created_at""",
                            (business_id, label, value, source, int(independent), evidence_ref, now_iso()))
        self.log("labeler", "label", business_id, {"label": label, "value": value, "source": source,
                                                    "independent": independent})

    # queue -----------------------------------------------------------------
    def enqueue(self, kind: str, key: str, payload: dict | None = None, *, max_attempts: int = 3,
                delay_s: int = 0) -> bool:
        """Idempotent: an existing (kind,key) job is left untouched. Returns True if created."""
        ts = int(time.time())
        with self.db:
            cur = self.db.execute("""INSERT OR IGNORE INTO jobs(kind,key,payload,max_attempts,run_after,created_at,updated_at)
                                     VALUES(?,?,?,?,?,?,?)""",
                                  (kind, key, json.dumps(payload or {}, sort_keys=True), max_attempts,
                                   ts + delay_s, ts, ts))
        return cur.rowcount == 1

    def lease(self, kind: str, limit: int, lease_s: int = 600) -> list[sqlite3.Row]:
        ts = int(time.time())
        with self.db:
            rows = self.db.execute("""SELECT * FROM jobs WHERE kind=? AND run_after<=? AND
                                      (status='pending' OR (status='leased' AND lease_until<?))
                                      ORDER BY run_after, id LIMIT ?""", (kind, ts, ts, limit)).fetchall()
            for row in rows:
                self.db.execute("UPDATE jobs SET status='leased', lease_until=?, attempts=attempts+1, updated_at=? WHERE id=?",
                                (ts + lease_s, ts, row["id"]))
        return rows

    def complete(self, job_id: int, result: dict | None = None) -> None:
        with self.db:
            self.db.execute("UPDATE jobs SET status='done', result=?, updated_at=? WHERE id=?",
                            (json.dumps(result or {}, default=str), int(time.time()), job_id))

    def fail(self, job_id: int, error: str, *, retry_in_s: int = 300) -> None:
        ts = int(time.time())
        row = self.db.execute("SELECT attempts,max_attempts FROM jobs WHERE id=?", (job_id,)).fetchone()
        dead = row is None or row["attempts"] >= row["max_attempts"]
        with self.db:
            self.db.execute("UPDATE jobs SET status=?, last_error=?, run_after=?, updated_at=? WHERE id=?",
                            ("dead" if dead else "pending", error[:500],
                             ts + retry_in_s * max(1, row["attempts"] if row else 1), ts, job_id))

    def queue_stats(self) -> dict[str, dict[str, int]]:
        out: dict[str, dict[str, int]] = {}
        for row in self.db.execute("SELECT kind,status,COUNT(*) n FROM jobs GROUP BY kind,status"):
            out.setdefault(row["kind"], {})[row["status"]] = row["n"]
        return out

    # helpers ---------------------------------------------------------------
    @contextmanager
    def tx(self) -> Iterator[sqlite3.Connection]:
        with self.lock, self.db:
            yield self.db

    def q(self, sql: str, args: Iterable[Any] = ()) -> list[sqlite3.Row]:
        with self.lock:
            return self.db.execute(sql, tuple(args)).fetchall()

    def one(self, sql: str, args: Iterable[Any] = ()) -> sqlite3.Row | None:
        with self.lock:
            return self.db.execute(sql, tuple(args)).fetchone()

    def backup(self, dest: Path) -> Path:
        """Consistent online backup (SQLite backup API) into a private file."""
        dest = Path(dest)
        private_file(dest)
        target = sqlite3.connect(dest)
        try:
            self.db.backup(target)
        finally:
            target.close()
        return dest

    def close(self) -> None:
        self.flush_calls()
        self.db.close()


def loads(value: str | None, default: Any = None) -> Any:
    if not value:
        return default
    return json.loads(value)
