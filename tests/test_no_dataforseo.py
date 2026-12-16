"""DataForSEO is banned from this project (owner decision): no client, credentials, budget or config may come back.
Docs may still say that it is not used."""
from __future__ import annotations

import re
import subprocess
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
BANNED = re.compile(r"dataforseo|dfs_(listing|serp)", re.IGNORECASE)
CODE_SUFFIXES = {".py", ".js", ".mjs", ".ts", ".json", ".toml", ".yml", ".yaml", ".sh", ".cfg", ".ini", ".env",
                 ".example", ".txt", ".html", ".j2", ""}


def tracked_files() -> list[Path]:
    out = subprocess.run(["git", "ls-files"], cwd=ROOT, capture_output=True, text=True, check=True).stdout
    return [ROOT / line for line in out.splitlines() if line]


def test_no_dataforseo_in_code_or_config() -> None:
    this = Path(__file__).resolve()
    hits = []
    for path in tracked_files():
        if path.resolve() == this or path.suffix.lower() not in CODE_SUFFIXES or not path.is_file():
            continue
        try:
            text = path.read_text(encoding="utf-8")
        except (UnicodeDecodeError, OSError):
            continue
        hits += [f"{path.relative_to(ROOT)}:{n}" for n, line in enumerate(text.splitlines(), 1) if BANNED.search(line)]
    assert hits == [], "DataForSEO is banned from this project: " + ", ".join(hits[:20])
