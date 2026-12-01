"""Synthetic fixtures only: fictional businesses, 555-01xx numbers, .invalid/.test domains."""
from __future__ import annotations

import json
import os
import tempfile
import unittest
from unittest.mock import patch

from wse.store import Store

BASE = {"source": "fixture", "release": "test", "brand": None, "category": "plumbing", "market": "columbus",
        "street": "100 Example St", "region": "OH", "postcode": "43215", "lat": 39.96, "lon": -82.99,
        "email": None, "email_domain": None, "listed_websites": "[]", "listed_socials": "[]", "confidence": 0.9,
        "operating_status": "open", "provenance": json.dumps([{"dataset": "meta"}, {"dataset": "microsoft"}]),
        "first_seen": "2026-01-01T00:00:00Z", "last_seen": "2026-01-01T00:00:00Z"}


def business(i: int = 1, **over) -> dict:
    b = {**BASE, "id": f"fx:{i}", "source_id": str(i), "name": f"Example Plumbing {i}", "name_key": f"exampleplumbing{i}",
         "trade": "plumbing", "city": "Columbus", "city_key": "columbus", "phone": f"(614) 555-01{i:02d}",
         "phone_key": f"61455501{i:02d}", "cluster_id": f"fx:{i}"}
    b.update(over)
    return b


def insert(store: Store, *rows: dict) -> None:
    for b in rows:
        cols = [k for k in b if k in BASE or k in ("id", "source_id", "name", "name_key", "trade", "city", "city_key",
                                                    "phone", "phone_key", "cluster_id")]
        with store.tx() as db:
            db.execute(f"INSERT INTO businesses({','.join(cols)}) VALUES({','.join('?' * len(cols))})", [b[c] for c in cols])


class TempDataCase(unittest.TestCase):
    """Isolates WSE_DATA_DIR and disables CI guards for file-backed tests."""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.data = self._tmp.name
        self._env = patch.dict(os.environ, {"WSE_DATA_DIR": self.data, "GITHUB_ACTIONS": "false", "CI": "false",
                                            "WSE_DB": os.path.join(self.data, "wse.sqlite3"),
                                            "WSE_SETTINGS": os.path.join(self.data, "none.json")})
        self._env.start()
        from wse import config
        config.settings.cache_clear()
        self.store = Store(":memory:")

    def tearDown(self):
        self.store.close()
        self._env.stop()
        from wse import config
        config.settings.cache_clear()
        self._tmp.cleanup()
