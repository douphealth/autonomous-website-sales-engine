import gzip
import json
import os
import socket
import sqlite3
import struct
import unittest
from pathlib import Path
from unittest.mock import patch

from tests.helpers import TempDataCase, business, insert
from wse import text
from wse.net import Fetcher, FetchError, resolve_public, CircuitBreaker
from wse.privacy import is_private, private_file, redact
from wse.sources import overture
from wse.store import Store
from wse.discovery.domains import slug_variants


class TextTests(unittest.TestCase):
    def test_tokens_and_keys(self):
        self.assertEqual(text.tokens("Joe's Plumbing & Drain, LLC"), ["joes", "plumbing", "and", "drain", "llc"])
        self.assertEqual(text.name_key("Joe's Plumbing LLC"), "joesplumbing")
        self.assertEqual(text.phone_key("+1 (614) 555-0101"), "6145550101")
        self.assertEqual(text.phone_key("011-555-0101"), "")
        self.assertEqual(text.host_of("https://WWW.Example.test/path"), "example.test")
        self.assertEqual(text.registrable("shop.example.co.uk"), "example.co.uk")
        self.assertTrue(text.is_directory("m.facebook.com"))
        self.assertTrue(text.is_free_mail("gmail.com"))

    def test_slug_variants_are_deterministic_and_valid(self):
        v = slug_variants("The Joe's Plumbing & Drain LLC", "Columbus", "plumbing")
        labels = [x[0] for x in v]
        self.assertEqual(labels[0], "joesplumbinganddrain")
        self.assertIn("joesplumbingdrain", labels)
        self.assertIn("joes-plumbing-drain", labels)
        self.assertIn("joesplumbingdraincolumbus", labels)
        self.assertEqual(v, slug_variants("The Joe's Plumbing & Drain LLC", "Columbus", "plumbing"))
        self.assertTrue(all(3 <= len(x) <= 63 for x in labels))

    def test_redact(self):
        self.assertEqual(redact("call 614-555-0101 or a@b.test"), "call [phone] or [email]")


class StoreTests(TempDataCase):
    def test_ledger_is_append_only(self):
        self.store.log("t", "x", "s", {"a": 1})
        with self.assertRaises(sqlite3.DatabaseError):
            with self.store.tx() as db:
                db.execute("UPDATE events SET kind='y'")
        with self.assertRaises(sqlite3.DatabaseError):
            with self.store.tx() as db:
                db.execute("DELETE FROM events")

    def test_migrations_idempotent(self):
        self.assertEqual(self.store.migrate(), 3)
        self.assertEqual(self.store.migrate(), 3)

    def test_queue_idempotent_lease_retry_dead(self):
        self.assertTrue(self.store.enqueue("k", "a", {"x": 1}, max_attempts=2))
        self.assertFalse(self.store.enqueue("k", "a", {"x": 2}))
        jobs = self.store.lease("k", 10)
        self.assertEqual(len(jobs), 1)
        self.assertEqual(self.store.lease("k", 10), [])  # leased, not re-issued
        self.store.fail(jobs[0]["id"], "boom", retry_in_s=0)
        jobs = self.store.lease("k", 10)
        self.assertEqual(len(jobs), 1)
        self.store.fail(jobs[0]["id"], "boom again", retry_in_s=0)
        self.assertEqual(self.store.queue_stats()["k"], {"dead": 1})

    def test_evidence_upsert_and_expiry(self):
        insert(self.store, business(1))
        self.store.add_evidence("fx:1", "site_identity", "s", "st", "a.test", "unreachable", ttl_s=-10)
        self.assertEqual(self.store.evidence_for("fx:1"), [])
        self.store.add_evidence("fx:1", "site_identity", "s", "st", "a.test", "verified_first_party", ttl_s=100)
        rows = self.store.evidence_for("fx:1")
        self.assertEqual([r["state"] for r in rows], ["verified_first_party"])

    def test_file_store_private_and_ci_guard(self):
        path = Path(self.data) / "db" / "x.sqlite3"
        s = Store(path)
        s.close()
        self.assertTrue(is_private(path))
        with patch.dict(os.environ, {"GITHUB_ACTIONS": "true"}):
            with self.assertRaises(RuntimeError):
                Store(path)

    def test_private_file(self):
        p = private_file(Path(self.data) / "secret" / "f.txt")
        self.assertTrue(is_private(p))


def fake_transport(routes):
    calls = []

    def transport(parts, url, limit):
        calls.append(url)
        if url not in routes:
            raise FetchError("dns_error")
        r = routes[url]
        if isinstance(r, str) and r.startswith("!"):
            raise FetchError(r[1:])
        status, headers, body = r
        return status, headers, body[:limit], len(body) > limit
    return transport, calls


class FetcherTests(TempDataCase):
    def make(self, routes):
        transport, calls = fake_transport(routes)
        return Fetcher(self.store, transport=transport, per_host_interval=0), calls

    def test_redirect_and_robots_404(self):
        f, calls = self.make({
            "https://a.test/robots.txt": (404, {}, b""),
            "https://a.test/": (301, {"location": "https://www.a.test/"}, b""),
            "https://www.a.test/robots.txt": (404, {}, b""),
            "https://www.a.test/": (200, {"content-type": "text/html"}, b"<html>ok</html>")})
        r = f.get("https://a.test/")
        self.assertTrue(r.ok)
        self.assertEqual(r.final_url, "https://www.a.test/")
        self.assertEqual(r.redirects, ["https://a.test/"])

    def test_robots_disallow_and_unreachable(self):
        f, _ = self.make({"https://b.test/robots.txt": (200, {"content-type": "text/plain"}, b"User-agent: *\nDisallow: /\n"),
                          "https://c.test/robots.txt": (503, {}, b""),
                          "https://d.test/robots.txt": "!timeout"})
        self.assertEqual(f.get("https://b.test/").error, "robots_disallowed")
        self.assertEqual(f.get("https://c.test/").error, "robots_unreachable")
        self.assertEqual(f.get("https://d.test/").error, "robots_unreachable")

    def test_robots_specific_agent_rules_allow_us(self):
        f, _ = self.make({"https://e.test/robots.txt": (200, {}, b"User-agent: BadBot\nDisallow: /\n\nUser-agent: *\nDisallow: /admin\n"),
                          "https://e.test/": (200, {"content-type": "text/html"}, b"<html></html>")})
        self.assertTrue(f.get("https://e.test/").ok)
        self.assertEqual(f.get("https://e.test/admin/x").error, "robots_disallowed")

    def test_bad_urls_and_redirect_loop(self):
        f, _ = self.make({"https://loop.test/robots.txt": (404, {}, b""),
                          "https://loop.test/": (302, {"location": "https://loop.test/"}, b"")})
        self.assertEqual(f.get("ftp://x.test/").error, "bad_url")
        self.assertEqual(f.get("https://user:pw@x.test/").error, "bad_url")
        self.assertEqual(f.get("https://x.test:8443/").error, "nonstandard_port")
        self.assertEqual(f.get("https://loop.test/", use_cache=False).error, "too_many_redirects")

    def test_cache_hit(self):
        f, calls = self.make({"https://g.test/robots.txt": (404, {}, b""),
                              "https://g.test/": (200, {"content-type": "text/html"}, b"<html>x</html>")})
        f.get("https://g.test/")
        n = len(calls)
        r = f.get("https://g.test/")
        self.assertTrue(r.from_cache)
        self.assertEqual(len(calls), n)

    def test_resolve_public_refuses_private_answers(self):
        fake = [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", 443)),
                (socket.AF_INET, socket.SOCK_STREAM, 6, "", ("10.0.0.5", 443))]
        with patch("socket.getaddrinfo", return_value=fake):
            with self.assertRaises(FetchError) as ctx:
                resolve_public("mixed.test", 443)
        self.assertEqual(ctx.exception.code, "non_public_address")
        with patch("socket.getaddrinfo", return_value=fake[:1]):
            self.assertEqual(resolve_public("ok.test", 443), "93.184.216.34")

    def test_circuit_breaker(self):
        cb = CircuitBreaker(threshold=2, cooldown_s=999)
        cb.failure(); self.assertTrue(cb.allow())
        cb.failure(); self.assertFalse(cb.allow())
        cb.success(); self.assertTrue(cb.allow())


class OvertureTests(TempDataCase):
    def row(self, **over):
        wkb = struct.pack("<BIdd", 1, 1, -82.99, 39.96)
        r = {"id": "abc", "geometry": wkb, "names": {"primary": "Example Roofing LLC"}, "brand": None,
             "taxonomy": {"primary": "roofing", "alternates": []}, "basic_category": "roofing",
             "websites": ["https://facebook.com/x", "https://exampleroofing.test"], "socials": [],
             "emails": ["info@exampleroofing.test"], "phones": ["+16145550111"],
             "addresses": [{"country": "US", "region": "OH", "locality": "Columbus", "postcode": "43215", "freeform": "1 Main"}],
             "confidence": 0.9, "operating_status": "open", "sources": [{"dataset": "meta"}]}
        r.update(over)
        return r

    def test_trade_and_point(self):
        self.assertEqual(overture.trade_of(self.row()), ("roofing", "roofing"))
        self.assertIsNone(overture.trade_of(self.row(taxonomy={"primary": "restaurant"}, basic_category="restaurant")))
        lat, lon = overture.point(self.row()["geometry"])
        self.assertAlmostEqual(lat, 39.96)
        self.assertAlmostEqual(lon, -82.99)

    def test_to_business_separates_socials(self):
        b, reason = overture.to_business(self.row(), "columbus", "rel")
        self.assertEqual(reason, "ok")
        self.assertEqual(json.loads(b["listed_websites"]), ["https://exampleroofing.test"])
        self.assertEqual(json.loads(b["listed_socials"]), ["https://facebook.com/x"])
        self.assertEqual(b["email_domain"], "exampleroofing.test")
        _, reason = overture.to_business(self.row(addresses=[{"country": "US", "region": "MI"}]), "columbus", "rel")
        self.assertEqual(reason, "outside_region")

    def test_ingest_and_clusters(self):
        rows = [("columbus", self.row(id="a")), ("columbus", self.row(id="b", websites=[])),
                ("columbus", self.row(id="c", phones=["+16145550199"], names={"primary": "Other Co"}, emails=["x@other.test"]))]
        counts = overture.ingest(self.store, rows=rows)
        self.assertEqual(counts["businesses"], 3)
        info = overture.assign_clusters(self.store)
        self.assertEqual(info["clusters"], 2)  # a and b share phone + name

    def test_snapshot_atomic_and_reject_empty(self):
        def reader(bbox, release):
            yield self.row(id="z")
            yield {**self.row(id="q"), "taxonomy": {"primary": "bakery"}, "basic_category": "bakery"}
        out = overture.build_snapshot(["columbus"], release="t", reader=reader)
        self.assertEqual(out["markets"]["columbus"], {"scanned": 2, "kept": 1, "seconds": out["markets"]["columbus"]["seconds"]})
        path = overture.snapshot_path("t") / "columbus.jsonl.gz"
        with gzip.open(path, "rt") as f:
            self.assertEqual(len(f.readlines()), 1)
        with self.assertRaises(RuntimeError):
            overture.build_snapshot(["columbus"], release="t", reader=lambda b, r: iter([]))
        self.assertTrue(path.exists())  # previous snapshot survives a failed refresh


if __name__ == "__main__":
    unittest.main()
