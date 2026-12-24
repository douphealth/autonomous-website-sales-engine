"""The domain book: a small local index of registered domains that carry a trade word, for a free independent check.

A "no website" claim needs a check that could have found a site the listings missed (:mod:`.scoring`). Without a paid
search provider the only one that works for every business is the Common Crawl domain list. The engine's full index of
it (:mod:`wse.discovery.domains`) needs DuckDB and about 0.5 GB; a small server can hold this book instead: one SQLite
file with only the domains whose name contains a word of a trade the app serves (``smithplumbingaustin.com``), or that
sit under a trade's own ending (``smith.plumbing``).

For one business it returns every domain that contains the business's distinctive name together with a word of its
trade or its place, in either order. Each is then resolved and its page compared with the business, like every other
candidate: a match is found, a doubtful page blocks the claim. The answer says whether the business was *covered*:

* its trade is in the book,
* its name has a distinctive part of at least :data:`MIN_CORE` characters, and
* there were not more matches than can be looked at (a common name such as "Smith Plumbing" has dozens; it stays open).

Only a covered business counts as checked. The exact-name index the engine already had answers a narrower question
(does a domain with exactly this name exist); its rule is unchanged.

Built once from the public Common Crawl web graph (``id <tab> reversed domain <tab> hosts``, gzip), read as a stream so
the 1 GB download is never stored (on the server: ``sudo sales-engine domain-book``)::

    curl -fL "$(python -m wse.app.cli domain-book --url)" | python -m wse.app.cli domain-book --source -

A newer graph replaces the book; without one the engine works as before.
"""
from __future__ import annotations

import asyncio
import gzip
import re
import sqlite3
import threading
import time
import zlib
from collections.abc import Iterator, Mapping, Sequence
from pathlib import Path
from typing import BinaryIO

from wse import config
from wse.text import distinctive, tokens

from .candidates import Candidate, state_code
from .sites import BusinessFacts

FORMAT = "1"
#: Shortest distinctive name looked up on its own; shorter ones ("A1") would match far too much.
MIN_CORE = 4
#: More matches than this cannot all be looked at: the business is not covered.
MAX_HITS = 12
#: Endings also resolved for guessed names the book cannot hold (no trade word in them), and for how many names.
MORE_TLDS = ("net", "co", "info")
MORE_LABELS = 2
#: Word parts that mark a trade's domains, by engine trade (or profession key). Parts that hide in everyday words
#: ("tree" in "street", "lock" in "block", "air" in "repair") are written longer.
STEMS: Mapping[str, tuple[str, ...]] = {
    "plumbing": ("plumb", "drain", "sewer", "septic", "rooter"),
    "electrical": ("electric", "wiring"),
    "hvac": ("hvac", "heating", "cooling", "furnace", "mechanical", "aircond", "airandheat", "heatandair", "heatair"),
    "roofing": ("roof", "gutter", "siding", "exteriors"),
    "landscaping": ("landscap", "lawn", "treeserv", "treecare", "treetrim", "treeremov", "mowing", "gardens"),
    "cleaning": ("cleaning", "cleaner", "maid", "janitor", "carpet", "washing"),
    "painting": ("paint",),
    "general_contractor": ("construct", "contract", "builder", "building", "remodel", "renovat", "handyman",
                           "carpentry", "concrete", "masonry", "flooring", "paving", "excavat", "drywall", "fenc",
                           "homeimprovement", "restoration"),
    "pest_control": ("pest", "exterminat", "termite"),
    "locksmith": ("locksmith", "lockandkey", "lockkey"),
    "auto_service": ("auto", "collision", "towing", "bodyshop", "garage", "motors", "transmission", "brake", "tire"),
    "dentist": ("dental", "dentist", "dentistry", "smiles", "orthodont"),
}
#: Endings that name a trade themselves: every domain under them is kept, whatever its name.
TRADE_TLDS: Mapping[str, tuple[str, ...]] = {
    "plumbing": ("plumbing",), "general_contractor": ("contractors", "construction", "builders"),
    "auto_service": ("repair",), "dentist": ("dental",),
}
_ALL_TRADE_TLDS = tuple(sorted({tld for tlds in TRADE_TLDS.values() for tld in tlds}))
_PLAIN_TLDS = tuple(tld for tld in config.DOMAIN_TLDS if tld not in _ALL_TRADE_TLDS)
_READ = 1 << 22
_BATCH = 50_000


def book_path() -> Path:
    return config.data_dir() / "index" / f"domain-book-{config.CC_GRAPH.removeprefix('cc-main-')}.sqlite3"


def source_url() -> str:
    """The public file the book is made from (Common Crawl's web graph, the release in ``wse.config``)."""
    graph = config.CC_GRAPH
    return f"https://data.commoncrawl.org/projects/hyperlinkgraph/{graph}/domain/{graph}-domain-vertices.txt.gz"


# ------------------------------------------------------------------------------------------------ building
def _pattern() -> re.Pattern[bytes]:
    stems = "|".join(sorted({stem for words in STEMS.values() for stem in words}))
    plain = "|".join(_PLAIN_TLDS)
    trade = "|".join(_ALL_TRADE_TLDS)
    # One line: id, reversed domain with exactly one dot, hosts. The lookahead tests the words without backtracking
    # into the rest of the line.
    return re.compile(rf"\t(?:({plain})\.(?=[a-z0-9-]*(?:{stems}))|({trade})\.)([a-z0-9-]{{3,63}})(?=[\t\r\n])"
                      .encode())


def _blocks(source: BinaryIO) -> Iterator[bytes]:
    """Whole lines, a few MB at a time. Raises ``EOFError`` when a gzip stream ends early (a broken download)."""
    rest = b""
    while chunk := source.read(_READ):
        cut = chunk.rfind(b"\n") + 1
        if cut:
            yield rest + chunk[:cut]
            rest = chunk[cut:]
        else:
            rest += chunk
    if rest:
        yield rest + b"\n"


def build(source: BinaryIO, out: Path) -> dict[str, object]:
    """Write the book from a gzip stream of the graph's domain list. The previous book stays in use until the new one
    is complete; a stream that breaks off, or holds nothing usable, raises ``ValueError`` and changes nothing."""
    started = time.monotonic()
    out.parent.mkdir(parents=True, exist_ok=True)
    tmp = out.with_name(out.name + ".tmp")
    tmp.unlink(missing_ok=True)
    pattern = _pattern()
    con = sqlite3.connect(tmp)
    lines = 0
    try:
        con.executescript("PRAGMA journal_mode=OFF; PRAGMA synchronous=OFF; PRAGMA cache_size=-65536;"
                          "CREATE TABLE names(name TEXT, tld TEXT, label TEXT, PRIMARY KEY(name, tld, label))"
                          " WITHOUT ROWID;"
                          "CREATE TABLE ends(name TEXT, tld TEXT, label TEXT, PRIMARY KEY(name, tld, label))"
                          " WITHOUT ROWID;"
                          "CREATE TABLE meta(key TEXT PRIMARY KEY, value TEXT);")
        con.create_function("backwards", 1, lambda text: text[::-1], deterministic=True)
        rows: list[tuple[str, str, str]] = []
        try:
            with gzip.GzipFile(fileobj=source, mode="rb") as stream:
                for block in _blocks(stream):  # type: ignore[arg-type]
                    lines += block.count(b"\n")
                    for plain, trade, raw in pattern.findall(block):
                        label = raw.decode("ascii")
                        name = label.replace("-", "")
                        rows.append((name, (plain or trade).decode("ascii"), label if label != name else ""))
                    if len(rows) >= _BATCH:
                        con.executemany("INSERT OR IGNORE INTO names VALUES (?,?,?)", rows)
                        rows.clear()
        except (EOFError, OSError, zlib.error) as exc:
            raise ValueError(f"the domain list is incomplete or not a gzip file ({type(exc).__name__}): download it "
                             "again; the present book was kept") from None
        con.executemany("INSERT OR IGNORE INTO names VALUES (?,?,?)", rows)
        count = int(con.execute("SELECT count(*) FROM names").fetchone()[0])
        if not count:
            raise ValueError("the domain list holds no usable domain; the present book was kept")
        con.execute("INSERT INTO ends SELECT backwards(name) AS n, tld, label FROM names ORDER BY 1, 2, 3")
        con.executemany("INSERT INTO meta VALUES (?,?)", [
            ("format", FORMAT), ("graph", config.CC_GRAPH), ("rows", str(count)), ("trades", " ".join(sorted(STEMS)))])
        con.commit()
    except BaseException:
        con.close()
        tmp.unlink(missing_ok=True)
        raise
    con.close()
    tmp.replace(out)
    return {"domains": count, "lines_read": lines, "seconds": round(time.monotonic() - started, 1),
            "size_mb": round(out.stat().st_size / 1e6, 1), "path": str(out)}


# ------------------------------------------------------------------------------------------------ lookups
def cores(facts: BusinessFacts) -> list[str]:
    """The distinctive part of the business's name as it would stand in a domain: joined, with and without "and"."""
    trade_words = config.TRADE_WORDS.get(facts.trade, frozenset())
    parts = distinctive(facts.name, trade_words)
    if not parts:
        return []
    words = [w for w in tokens(facts.name) if w not in config.LEGAL_WORDS]
    first, last = words.index(parts[0]), len(words) - 1 - words[::-1].index(parts[-1])
    joined = "".join(w for w in words[first:last + 1] if w in parts or w == "and")
    return [core for core in dict.fromkeys(("".join(parts), joined)) if len(core) >= MIN_CORE]


class DomainBook:
    """Lookups in a book made by :func:`build` (one shared read-only connection, used from worker threads)."""

    def __init__(self, path: Path) -> None:
        self.path = path
        self._con = sqlite3.connect(f"{path.resolve().as_uri()}?mode=ro&immutable=1", uri=True, check_same_thread=False)
        self._lock = threading.Lock()
        meta = dict(self._con.execute("SELECT key, value FROM meta").fetchall())
        if meta.get("format") != FORMAT:
            self._con.close()
            raise ValueError("this domain book was made by another version: build it again")
        self.trades = frozenset(str(meta.get("trades") or "").split())

    def close(self) -> None:
        self._con.close()

    def _starting(self, table: str, start: str) -> list[tuple[str, str, str]]:
        return self._con.execute(f"SELECT name, tld, label FROM {table} WHERE name >= ? AND name < ?",  # noqa: S608
                                 (start, start + "{")).fetchall()

    def matches(self, facts: BusinessFacts) -> tuple[list[Candidate], bool]:
        """(domains that may be this business's, covered)."""
        trade = facts.trade if facts.trade in STEMS else (facts.profession or "")
        names = cores(facts)
        if trade not in self.trades or trade not in STEMS or not names:
            return [], False
        stems, own_tlds = STEMS[trade], TRADE_TLDS.get(trade, ())
        city, state = "".join(tokens(facts.city)), state_code(facts.region)
        found: dict[str, Candidate] = {}
        with self._lock:
            for core in names:
                rows = self._starting("names", core)
                rows += [(name[::-1], tld, label) for name, tld, label in self._starting("ends", core[::-1])]
                for before in ("the", city) if city else ("the",):  # austinsmithplumbing
                    rows += self._starting("names", before + core)
                for name, tld, label in rows:
                    rest = name.replace(core, " ", 1)
                    if (tld in own_tlds or not rest.strip() or any(stem in rest for stem in stems)
                            or (city and city in rest) or (state and rest.strip() == state)):
                        domain = f"{label or name}.{tld}"
                        found.setdefault(domain, Candidate(domain, label or name, "contains_name", "cc_index"))
        ranked = sorted(found.values(), key=lambda c: (len(c.label), c.domain))
        return ranked[:MAX_HITS], len(ranked) <= MAX_HITS

    async def search(self, facts: BusinessFacts, labels: Sequence[tuple[str, str]]) -> tuple[list[Candidate], bool]:
        """:meth:`matches` in a worker thread. ``labels`` are the guessed names, strongest first, which the caller
        resolves itself. The book cannot know the ones without a trade word (``smithandsons``), so for the two
        strongest of those a few more endings are resolved as well."""
        found, covered = await asyncio.to_thread(self.matches, facts)
        if covered:
            stems = STEMS[facts.trade if facts.trade in STEMS else (facts.profession or "")]
            unknown = [(label, variant) for label, variant in labels
                       if not any(stem in label.replace("-", "") for stem in stems)]
            found += [Candidate(f"{label}.{tld}", label, variant, "name")
                      for label, variant in unknown[:MORE_LABELS] for tld in MORE_TLDS]
        return found, covered

    async def lookup(self, labels: Sequence[tuple[str, str]]) -> list[Candidate]:
        """The exact-name question of :class:`~.candidates.DomainIndexLookup`; not used while :meth:`search` exists."""
        return []


__all__ = ["DomainBook", "MAX_HITS", "MIN_CORE", "STEMS", "TRADE_TLDS", "book_path", "build", "cores",
           "source_url"]
