"""Online backups with integrity verification, rotation and guarded restore."""
from __future__ import annotations

import shutil
import sqlite3
import time
import uuid
from pathlib import Path

from .. import config
from ..privacy import private_dir, private_file
from ..store import Store

TABLES = ("businesses", "evidence", "events", "labels", "outreach", "orders", "suppression")


def backups_dir() -> Path:
    return private_dir(Path(config.data_dir()) / "backups")


def verify_file(path: Path) -> dict:
    con = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
    try:
        ok = con.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
        counts = {}
        for t in TABLES:
            try:
                counts[t] = con.execute(f"SELECT COUNT(*) FROM {t}").fetchone()[0]
            except sqlite3.Error:
                counts[t] = None
        version = con.execute("SELECT value FROM meta WHERE key='schema_version'").fetchone()
    finally:
        con.close()
    return {"integrity_ok": ok, "rows": counts, "schema_version": version[0] if version else None}


def backup(store: Store, keep: int = 14) -> dict:
    stamp = time.strftime("%Y%m%dT%H%M%S")
    dest = backups_dir() / f"wse-{stamp}-{uuid.uuid4().hex[:6]}.sqlite3"  # unique even within one second
    start = time.monotonic()
    store.backup(dest)
    check = verify_file(dest)
    if not check["integrity_ok"]:
        dest.unlink(missing_ok=True)
        store.log("ops", "backup_failed", str(dest.name), check)
        raise RuntimeError("Backup failed integrity check; removed")
    files = sorted(backups_dir().glob("wse-*.sqlite3"), key=lambda f: f.stat().st_mtime_ns)
    removed = [f.name for f in files[:-keep]] if keep > 0 else []
    for f in files[:-keep] if keep > 0 else []:
        f.unlink()
    out = {"backup": dest.name, "bytes": dest.stat().st_size, "seconds": round(time.monotonic() - start, 2),
           "removed": removed, **check}
    store.log("ops", "backup_ok", dest.name, {k: v for k, v in out.items() if k != "rows"})
    return out


def restore(source: Path, force: bool = False, target: Path | None = None) -> dict:
    """Restore a verified backup. The current database is preserved as .pre-restore."""
    source = Path(source)
    target = Path(target or config.db_path())
    check = verify_file(source)
    if not check["integrity_ok"]:
        raise RuntimeError("Refusing to restore: backup failed integrity check")
    if target.exists() and not force:
        raise RuntimeError("Target database exists; pass --force to replace it (a .pre-restore copy is kept)")
    if target.exists():
        keep = target.with_suffix(".pre-restore.sqlite3")
        shutil.copyfile(target, keep)
        for suffix in ("-wal", "-shm"):
            Path(str(target) + suffix).unlink(missing_ok=True)
    private_file(target)
    src = sqlite3.connect(f"file:{source}?mode=ro", uri=True)
    dst = sqlite3.connect(target)
    try:
        src.backup(dst)
    finally:
        src.close()
        dst.close()
    return {"restored_from": source.name, **verify_file(target)}
