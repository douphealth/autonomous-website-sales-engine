"""Overture rows of an area kept on disk, so the next trade in the same area does not read them from S3 again.

A campaign is one trade in one area, and the areas repeat: the second trade in Austin read the same files as the first.
The first read of an area keeps the rows that any trade of the app can use (not only the campaign's) in one Parquet
file; the next trades read that file. A release never changes once published, so a kept area cannot be out of date: the
release is part of the key, and a new release is read afresh.

Only public place data that the engine reads anyway; the newest :data:`KEEP_AREAS` areas are kept. Whatever goes wrong
with the file (disk full, damaged), the rows come from the source as before.
"""
from __future__ import annotations

import hashlib
import importlib
import logging
import os
import uuid
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from ..taxonomy import SOURCES
from .base import Bbox

log = logging.getLogger("wse.app.discovery.area_cache")

KEEP_AREAS = 12
_FORMAT = "1"


@dataclass(frozen=True, slots=True)
class TradeFilter:
    """The Overture categories of every trade together (what ``_candidate_indices`` reads of a profession)."""

    overture_categories: frozenset[str]
    overture_roots: frozenset[str]
    overture_basic: frozenset[str]

    @classmethod
    def all_trades(cls) -> TradeFilter:
        sources = list(SOURCES.values())
        return cls(frozenset().union(*(s.overture_categories for s in sources)),
                   frozenset().union(*(s.overture_roots for s in sources)),
                   frozenset().union(*(s.overture_basic for s in sources)))


class AreaCache:
    """A ``reader_factory`` in front of another one. ``state`` says what the last call did: "hit", "stored" or
    "off" (read from the source, nothing kept)."""

    def __init__(self, folder: Path, source: Callable[[Bbox, str], Any], columns: tuple[str, ...],
                 indices: Callable[..., list[int]]) -> None:
        self._folder, self._source, self._columns, self._indices = folder, source, columns, indices
        self.state = "off"

    def path(self, bbox: Bbox, release: str) -> Path:
        trades = TradeFilter.all_trades()
        key = "|".join([_FORMAT, release, ",".join(repr(float(x)) for x in bbox), ",".join(self._columns),
                        *(",".join(sorted(part)) for part in
                          (trades.overture_categories, trades.overture_roots, trades.overture_basic))])
        return self._folder / f"{hashlib.sha256(key.encode()).hexdigest()[:32]}.parquet"

    def __call__(self, bbox: Bbox, release: str) -> Any:
        pa: Any = importlib.import_module("pyarrow")
        pq: Any = importlib.import_module("pyarrow.parquet")
        self.state = "off"
        path = self.path(bbox, release)
        if path.is_file():
            try:
                table = pq.read_table(path)
                os.utime(path)  # the areas used last are kept
                self.state = "hit"
                return table.to_reader()
            except (OSError, pa.ArrowException) as exc:
                log.warning("a kept Overture area cannot be read (%s); reading it again", type(exc).__name__)
        reader = self._source(bbox, release)
        names = set(reader.schema.names)
        if not names & {"taxonomy", "basic_category", "categories"} or not {"id", "geometry", "names"} <= names:
            return reader  # an unknown schema: the caller reports it
        table = self._usable_rows(pa, reader, names)
        try:
            self._store(pq, table, path)
            self.state = "stored"
        except (OSError, pa.ArrowException) as exc:
            log.warning("an Overture area was not kept (%s)", type(exc).__name__)
        return table.to_reader()

    def _usable_rows(self, pa: Any, reader: Any, names: set[str]) -> Any:
        pc: Any = importlib.import_module("pyarrow.compute")
        columns = [c for c in self._columns if c in names]
        trades = TradeFilter.all_trades()
        try:
            kept = [batch.select(columns).take(pa.array(self._indices(pa, pc, batch, names, trades), type=pa.int64()))
                    for batch in reader]
        finally:
            close = getattr(reader, "close", None)
            if callable(close):
                close()
        if kept:
            return pa.Table.from_batches(kept)
        return pa.schema([reader.schema.field(c) for c in columns]).empty_table()

    def _store(self, pq: Any, table: Any, path: Path) -> None:
        self._folder.mkdir(parents=True, exist_ok=True)
        part = path.with_name(f"{path.stem}.{uuid.uuid4().hex}.part")
        try:
            pq.write_table(table, part, compression="zstd")
            part.replace(path)
        finally:
            part.unlink(missing_ok=True)
        areas = sorted(self._folder.glob("*.parquet"), key=lambda p: p.stat().st_mtime, reverse=True)
        for old in areas[KEEP_AREAS:]:
            old.unlink(missing_ok=True)


__all__ = ["KEEP_AREAS", "AreaCache", "TradeFilter"]
