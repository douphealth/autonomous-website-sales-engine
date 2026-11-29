"""Business-name -> candidate-domain discovery against a local web-graph index.

The index is the Common Crawl domain-level host graph (~87M registered domains
under US-relevant TLDs) converted to a sorted Parquet file and queried with
DuckDB. It answers "does a crawled domain with this label exist?" locally,
without per-lead API calls. A hit is only a *candidate*: live identity
verification decides whether it belongs to the business. A miss is never proof
of website absence; its evidential weight comes from the measured recall.

Strategies (champion/challenger, evaluated in ``wse.benchmark``):
  cc_exact_v1  exact slug variants of the name (+city/state/legal suffixes)
  cc_fuzzy_v1  exact variants plus labels that contain the distinctive core
               and a trade word or city (bounded per business)
"""
from __future__ import annotations

import re
from dataclasses import dataclass
from pathlib import Path
from typing import Iterable

from .. import config
from ..text import distinctive, tokens

TLD_PRIORITY = {t: i for i, t in enumerate(config.DOMAIN_TLDS)}
MAX_PER_BUSINESS = {"cc_exact_v1": 6, "cc_fuzzy_v1": 10, "cc_exact_v2": 8, "cc_builder_v1": 4}
V2_VARIANTS = ("drop_initials", "initials_trade")


@dataclass(frozen=True)
class DomainCandidate:
    domain: str
    label: str
    variant: str
    hosts: int
    strategy: str


def index_path() -> Path:
    return config.data_dir() / "index" / f"cc-domains-{config.CC_GRAPH.removeprefix('cc-main-')}.parquet"


def _valid_label(label: str) -> bool:
    return 3 <= len(label) <= 63 and bool(re.fullmatch(r"[a-z0-9](?:[a-z0-9-]*[a-z0-9])?", label))


def slug_variants(name: str, city: str, trade: str, version: int = 1) -> list[tuple[str, str]]:
    """Ordered (label, variant) hypotheses. Deterministic, no network."""
    trade_words = config.TRADE_WORDS.get(trade, frozenset())
    toks = [t for t in tokens(name) if t not in config.LEGAL_WORDS]
    if toks and toks[0] == "the":
        toks = toks[1:]
    no_and = [t for t in toks if t != "and"]
    city_toks = tokens(city)
    core = distinctive(name, trade_words)
    out: list[tuple[str, str]] = []

    def add(parts: Iterable[str], variant: str, hyphen: bool = False) -> None:
        parts = [p for p in parts if p]
        if not parts:
            return
        label = "-".join(parts) if hyphen else "".join(parts)
        if _valid_label(label) and label not in {x[0] for x in out}:
            out.append((label, variant))

    add(toks, "full")
    add(no_and, "full_no_and")
    add(no_and, "hyphenated", hyphen=True)
    if len(no_and) > 2:
        add(no_and[:2], "first_two")
        add(no_and[:3], "first_three")
    if core and len("".join(core)) >= 4:
        for tw in sorted(trade_words & set(no_and)) or []:
            add(core + [tw], "core_trade")
    add(toks + ["llc"], "with_llc")
    add(no_and + ["inc"], "with_inc")
    if city_toks:
        add(no_and + city_toks, "with_city")
    add(no_and + ["oh"], "with_state")
    add(no_and + ["ohio"], "with_state_long")
    # Core alone only when long and distinctive (e.g. a surname brand).
    joined_core = "".join(core)
    if len(joined_core) >= 7 and len(core) <= 2:
        add(core, "core_only")
    if version >= 2:
        # Audit-derived: "H K Phillips Restoration" -> phillipsrestoration;
        # "Dutch Dannemiller Electric" -> ddelectric.
        no_initials = [t for t in no_and if len(t) > 1]
        if len(no_initials) >= 2 and len(no_initials) < len(no_and):
            add(no_initials, "drop_initials")
        present_trade = [t for t in no_and if t in trade_words]
        if len(core) >= 2 and present_trade:
            add(["".join(t[0] for t in core), present_trade[0]], "initials_trade")
    return out


class DomainIndex:
    def __init__(self, path: Path | None = None):
        import duckdb

        self.path = Path(path or index_path())
        if not self.path.is_file():
            raise FileNotFoundError(f"Domain index missing at {self.path}; run `python -m wse build-domain-index`")
        self.con = duckdb.connect()
        self.con.execute("SET threads=8")
        self.src = str(self.path).replace("\\", "/").replace("'", "''")

    def exact(self, labels: Iterable[str]) -> dict[str, list[tuple[str, int]]]:
        labels = sorted({x for x in labels if _valid_label(x)})
        if not labels:
            return {}
        self.con.execute("CREATE OR REPLACE TEMP TABLE want(label VARCHAR)")
        self.con.executemany("INSERT INTO want VALUES (?)", [(x,) for x in labels])
        rows = self.con.execute(f"SELECT d.label, d.tld, d.hosts FROM read_parquet('{self.src}') d "
                                f"JOIN want w USING(label)").fetchall()
        out: dict[str, list[tuple[str, int]]] = {}
        for label, tld, hosts in rows:
            out.setdefault(label, []).append((tld, int(hosts)))
        for label in out:
            out[label].sort(key=lambda x: TLD_PRIORITY.get(x[0], 99))
        return out

    def containing(self, cores: Iterable[str], max_len_extra: int = 18) -> dict[str, list[tuple[str, str, int]]]:
        """All labels containing each core string (one scan, RE2 alternation)."""
        cores = sorted({c for c in cores if len(c) >= 5 and re.fullmatch(r"[a-z0-9]+", c)})
        if not cores:
            return {}
        out: dict[str, list[tuple[str, str, int]]] = {c: [] for c in cores}
        for start in range(0, len(cores), 400):
            chunk = cores[start:start + 400]
            pattern = "(" + "|".join(chunk) + ")"
            longest = max(len(c) for c in chunk) + max_len_extra
            rows = self.con.execute(
                f"SELECT label, tld, hosts FROM read_parquet('{self.src}') "
                f"WHERE length(label) <= ? AND regexp_matches(label, ?)", [longest, pattern]).fetchall()
            for label, tld, hosts in rows:
                for core in chunk:
                    if core in label and len(label) <= len(core) + max_len_extra:
                        out[core].append((label, tld, int(hosts)))
        return out


def builder_index_path() -> Path:
    return config.data_dir() / "index" / f"cc-builder-hosts-{config.CC_GRAPH.removeprefix('cc-main-')}.parquet"


class BuilderIndex:
    """Existing customer subdomains on website-builder platforms (from the host graph)."""

    def __init__(self, path: Path | None = None):
        import duckdb

        self.path = Path(path or builder_index_path())
        if not self.path.is_file():
            raise FileNotFoundError(f"Builder index missing at {self.path}; run `python -m wse build-builder-index`")
        self.con = duckdb.connect()
        self.src = str(self.path).replace("\\", "/").replace("'", "''")

    def exact(self, labels):
        labels = sorted({x for x in labels if _valid_label(x)})
        if not labels:
            return {}
        self.con.execute("CREATE OR REPLACE TEMP TABLE want(label VARCHAR)")
        self.con.executemany("INSERT INTO want VALUES (?)", [(x,) for x in labels])
        out: dict[str, list[tuple[str, int]]] = {}
        for label, platform, hosts in self.con.execute(
                f"SELECT d.label, d.platform, d.hosts FROM read_parquet('{self.src}') d JOIN want w USING(label)").fetchall():
            out.setdefault(label, []).append((platform, int(hosts)))
        return out


def discover_builder(index: BuilderIndex, businesses: list[dict]) -> dict[str, list[DomainCandidate]]:
    variants = {b["id"]: slug_variants(b["name"], b.get("city") or "", b["trade"], version=2) for b in businesses}
    hits = index.exact(label for vs in variants.values() for label, _ in vs)
    result = {}
    for b in businesses:
        found = []
        for label, variant in variants[b["id"]]:
            for platform, hosts in hits.get(label, []):
                found.append(DomainCandidate(f"{label}.{platform}", label, variant, hosts, "cc_builder_v1"))
        result[b["id"]] = found[:MAX_PER_BUSINESS["cc_builder_v1"]]
    return result


def build_builder_index(host_glob: str, out: Path) -> dict:
    """Extract builder-platform customer subdomains from the Common Crawl host graph."""
    import duckdb
    import time

    start = time.monotonic()
    out.parent.mkdir(parents=True, exist_ok=True)
    tmp = out.with_suffix(".tmp.parquet")
    con = duckdb.connect()
    con.execute("SET threads=8; SET preserve_insertion_order=false;")
    rev = {".".join(reversed(p.split("."))) + ".": p for p in config.BUILDER_PLATFORMS}
    cond = " OR ".join(f"starts_with(rev, '{r}')" for r in rev)
    cases = " ".join(f"WHEN starts_with(rev, '{r}') THEN '{p}'" for r, p in rev.items())
    lens = " ".join(f"WHEN starts_with(rev, '{r}') THEN {len(r)}" for r in rev)
    src = host_glob.replace("\\", "/").replace("'", "''")
    dst = str(tmp).replace("\\", "/").replace("'", "''")
    con.execute(f"""
      COPY (SELECT label, platform, 1 AS hosts FROM (
              SELECT CASE {cases} END AS platform, substr(rev, (CASE {lens} END) + 1) AS label
              FROM read_csv('{src}', delim='\t', header=false, quote='', escape='',
                            columns={{'id':'BIGINT','rev':'VARCHAR'}}, ignore_errors=true)
              WHERE {cond})
            WHERE label <> '' AND position('.' IN label) = 0 AND label NOT IN ('www', 'm', 'api', 'blog', 'app')
            ORDER BY label)
      TO '{dst}' (FORMAT PARQUET, COMPRESSION ZSTD)""")
    rows = con.execute(f"SELECT COUNT(*) FROM read_parquet('{dst}')").fetchone()[0]
    tmp.replace(out)
    return {"rows": rows, "seconds": round(time.monotonic() - start, 1), "path": str(out)}


def discover(index: DomainIndex, businesses: list[dict], strategy: str = "cc_exact_v1") -> dict[str, list[DomainCandidate]]:
    """Return candidate domains per business id for the given strategy."""
    if strategy not in MAX_PER_BUSINESS or strategy == "cc_builder_v1":
        raise ValueError(f"unknown strategy {strategy}")
    version = 2 if strategy == "cc_exact_v2" else 1
    variants = {b["id"]: slug_variants(b["name"], b.get("city") or "", b["trade"], version=version) for b in businesses}
    hits = index.exact(label for vs in variants.values() for label, _ in vs)
    result: dict[str, list[DomainCandidate]] = {}
    for b in businesses:
        found: list[DomainCandidate] = []
        for label, variant in variants[b["id"]]:
            for tld, hosts in hits.get(label, [])[:3]:
                found.append(DomainCandidate(f"{label}.{tld}", label, variant, hosts, strategy))
        result[b["id"]] = found
    if strategy == "cc_fuzzy_v1":
        cores = {}
        for b in businesses:
            core = "".join(distinctive(b["name"], config.TRADE_WORDS.get(b["trade"], frozenset())))
            if len(core) >= 5:
                cores[b["id"]] = core
        contained = index.containing(cores.values())
        for b in businesses:
            core = cores.get(b["id"])
            if not core:
                continue
            trade_words = config.TRADE_WORDS.get(b["trade"], frozenset())
            city = "".join(tokens(b.get("city") or ""))
            seen = {c.domain for c in result[b["id"]]}
            extra = []
            for label, tld, hosts in contained.get(core, []):
                domain = f"{label}.{tld}"
                rest = label.replace(core, " ", 1)
                if domain in seen or TLD_PRIORITY.get(tld, 99) > 8:
                    continue
                if any(w in rest for w in trade_words if len(w) >= 4) or (city and city in rest):
                    extra.append(DomainCandidate(domain, label, "contains_core", hosts, strategy))
            extra.sort(key=lambda c: (len(c.label), TLD_PRIORITY.get(c.domain.rsplit(".", 1)[1], 99), -c.hosts))
            result[b["id"]].extend(extra)
    for bid in result:
        result[bid] = result[bid][:MAX_PER_BUSINESS[strategy]]
    return result


def build_index(source_gz: Path, out: Path) -> dict:
    """Convert the Common Crawl domain-vertices file into the sorted Parquet index."""
    import duckdb
    import time

    start = time.monotonic()
    out.parent.mkdir(parents=True, exist_ok=True)
    tmp = out.with_suffix(".tmp.parquet")
    con = duckdb.connect()
    con.execute("SET threads=8; SET preserve_insertion_order=false;")
    src = str(source_gz).replace("\\", "/").replace("'", "''")
    dst = str(tmp).replace("\\", "/").replace("'", "''")
    tlds = ",".join("'" + t + "'" for t in config.DOMAIN_TLDS)
    con.execute(f"""
      COPY (SELECT split_part(rev,'.',2) AS label, split_part(rev,'.',1) AS tld, hosts::INTEGER AS hosts
            FROM read_csv('{src}', delim='\t', header=false, quote='', escape='',
                          columns={{'id':'BIGINT','rev':'VARCHAR','hosts':'BIGINT'}})
            WHERE len(rev) - len(replace(rev,'.','')) = 1 AND split_part(rev,'.',1) IN ({tlds})
            ORDER BY label)
      TO '{dst}' (FORMAT PARQUET, COMPRESSION ZSTD, ROW_GROUP_SIZE 1000000)""")
    rows = con.execute(f"SELECT COUNT(*) FROM read_parquet('{dst}')").fetchone()[0]
    tmp.replace(out)
    return {"rows": rows, "seconds": round(time.monotonic() - start, 1), "path": str(out)}
