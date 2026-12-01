"""Regression tests for fixes driven by the independent search audit."""
import gzip
import importlib.util
import json
import unittest
from pathlib import Path

from tests.helpers import TempDataCase, business, insert
from wse import benchmark, config
from wse.discovery import domains as dd
from wse.scoring import trade_fit
from wse.text import registrable


class VariantTests(unittest.TestCase):
    def test_v2_variants_cover_audit_misses(self):
        v1 = {x[0] for x in dd.slug_variants("H K Phillips Restoration", "Columbus", "general_contractor")}
        v2 = {x[0] for x in dd.slug_variants("H K Phillips Restoration", "Columbus", "general_contractor", version=2)}
        self.assertNotIn("phillipsrestoration", v1)
        self.assertIn("phillipsrestoration", v2)
        v2 = {x[0] for x in dd.slug_variants("Dutch Dannemiller Electric Co", "Doylestown", "electrical", version=2)}
        self.assertIn("ddelectric", v2)
        v2 = {x[0] for x in dd.slug_variants("K&V Landscaping", "Cleveland", "landscaping", version=2)}
        self.assertIn("k-v-landscaping", v2)

    def test_builder_hosts_kept_whole(self):
        self.assertEqual(registrable("k-v-landscaping.ueniweb.com"), "k-v-landscaping.ueniweb.com")
        self.assertEqual(registrable("www.example.com"), "example.com")
        self.assertEqual(registrable("a.b.ueniweb.com"), "ueniweb.com")   # only first-level customer hosts


class TradeFitTests(unittest.TestCase):
    def test_audit_mismatches_rejected(self):
        for name, cat in (("Guardian Angels Learning Center", "contractor"), ("Precious Stones", "home_service"),
                          ("Old Reliable Inspection Services", "home_cleaning"), ("Mars Dust Chaser Vacuums", "home_cleaning"),
                          ("Evolserv Technologies", "contractor")):
            self.assertFalse(trade_fit({"name": name, "category": cat}), name)

    def test_real_trades_kept(self):
        for name, cat in (("Atkins Services", "plumbing"), ("Viper Construction Services", "contractor"),
                          ("Tuck Point Roofing", "roofing"), ("Generations Auto Sports", "auto_body_shop")):
            self.assertTrue(trade_fit({"name": name, "category": cat}), name)


class BuilderIndexTests(TempDataCase):
    # The push-triggered pilot workflows run the suite before installing requirements.
    @unittest.skipUnless(importlib.util.find_spec("duckdb"), "duckdb is not installed")
    def test_build_and_discover(self):
        raw = Path(self.data, "host")
        raw.mkdir()
        with gzip.open(raw / "part-0.txt.gz", "wt") as f:
            f.write("1\tcom.ueniweb.k-v-landscaping\n2\tcom.ueniweb.www\n3\tcom.example.www\n4\tcom.wixsite.a.b\n")
        out = dd.build_builder_index(str(raw / "*.txt.gz"), Path(self.data, "builder.parquet"))
        self.assertEqual(out["rows"], 1)
        idx = dd.BuilderIndex(Path(self.data, "builder.parquet"))
        found = dd.discover_builder(idx, [business(1, name="K&V Landscaping", trade="landscaping")])
        self.assertEqual([c.domain for c in found["fx:1"]], ["k-v-landscaping.ueniweb.com"])


class AuditGateTests(TempDataCase):
    def test_absence_claims_need_current_audit(self):
        insert(self.store, *[business(i, listed_websites=json.dumps([f"https://s{i}.test"])) for i in range(1, 61)])
        policy = benchmark.POLICIES["champion_candidate"]
        for i in range(1, 61):
            self.store.add_label(f"fx:{i}", "has_website", json.dumps([f"s{i}.test"]), "overture_listed+live_identity",
                                 independent=True)
        metrics = {"champion_candidate": {"all": {"n": 60, "screening_recall_ci": [0.8, 0.9],
                                                  "verified_recall_ci": [0.6, 0.7], "chance_block_rate": 0.1}}}
        # empty pool -> pool verification incomplete
        self.assertEqual(benchmark.absence_model(self.store, metrics, "champion_candidate")["status"],
                         "pool_verification_incomplete")
        pool = business(99, cluster_id="fx:99")
        insert(self.store, pool)
        for s in policy:
            self.store.add_evidence("fx:99", "discovery_run", "local", s, s, "completed", 0.0)
        model = benchmark.absence_model(self.store, metrics, "champion_candidate")
        self.assertEqual(model["status"], "awaiting_audit")
        self.assertIsNone(model["p_has_website_if_clear"])
        with self.store.tx() as db:
            db.execute("INSERT INTO meta VALUES(?,?)", ("absence_audit:" + benchmark.policy_signature(policy),
                                                        json.dumps({"has_website": 9, "no_website": 19, "p_has": 0.3214})))
        model = benchmark.absence_model(self.store, metrics, "champion_candidate")
        self.assertEqual(model["status"], "ok")
        self.assertGreaterEqual(model["p_has_website_if_clear"], 0.3214)   # audit dominates an optimistic model


if __name__ == "__main__":
    unittest.main()


class VerifierAuditTests(unittest.TestCase):
    def test_own_email_domain_with_name_is_probable(self):
        from wse.verify.identity import classify
        from wse.verify.page import parse
        b = business(1, name="GreenHope Lawncare", trade="landscaping", email_domain="greenhopelawncare.test")
        page = parse("<title>Lawn care</title><p>GreenHope lawn services across Ohio. Call 513-555-0199.</p>")
        self.assertEqual(classify(b, page, "greenhopelawncare.test")[0], "probable_first_party")
        other = business(2, name="GreenHope Lawncare", trade="landscaping")          # same page, not its email domain
        self.assertEqual(classify(other, page, "greenhopelawncare.test")[0], "ambiguous_name_match")

    def test_franchise_names(self):
        from wse.scoring import is_franchise
        self.assertTrue(is_franchise("Molly Maid Of Central Lake And Nw Geauga Counties"))
        self.assertTrue(is_franchise("Mr. Rooter Plumbing of Toledo"))
        self.assertFalse(is_franchise("Joe Schmitt & Sons Plumbing & Heating"))
