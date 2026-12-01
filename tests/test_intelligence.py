import json
import random
import unittest
from datetime import date

from tests.helpers import TempDataCase, business, insert
from wse import benchmark, learning, resolve, scoring
from wse.net import Response
from wse.stats import mcnemar_p, residual_probability, wilson
from wse.verify.identity import classify
from wse.verify.page import parse
from wse.verify.quality import audit

GOOD = """<!doctype html><html lang="en"><head><title>Example Plumbing 1 | Columbus Plumber</title>
<meta name="viewport" content="width=device-width,initial-scale=1"><meta name="description" content="Plumbing in Columbus">
<script type="application/ld+json">{"@type":"Plumber","name":"Example Plumbing 1","telephone":"+1-614-555-0101"}</script></head>
<body><h1>Example Plumbing 1</h1><p>Drain cleaning in Columbus, Ohio.</p><a href="tel:6145550101">Call</a>
<form><label>Name<input name="n"></label></form><p>&copy; 2026 Example Plumbing 1</p>""" + "<p>text</p>" * 80 + "</body></html>"
OLD = """<html><head><title>Example Plumbing 1</title></head><body><center><font>Example Plumbing 1</font>
<font>Columbus plumbing</font><font>614.555.0101</font></center><p>Copyright 2014</p></body></html>"""


class IdentityTests(unittest.TestCase):
    def setUp(self):
        self.b = business(1)

    def test_verified_by_phone_and_name(self):
        state, sig = classify(self.b, parse(GOOD), "exampleplumbing1.test")
        self.assertEqual(state, "verified_first_party")
        self.assertTrue(sig["phone_match"] and sig["name_in_head"])

    def test_wrong_business_same_trade_is_not_first_party(self):
        other = business(2, name="Different Drain Co", name_key="differentdrain")
        state, _ = classify(other, parse(GOOD), "exampleplumbing1.test")
        self.assertNotIn(state, ("verified_first_party", "probable_first_party"))

    def test_parked_and_brand(self):
        self.assertEqual(classify(self.b, parse("<title>x</title><p>This domain is for sale!</p>"), "x.test")[0],
                         "parked_or_placeholder")
        franchise = business(3, name="Rooterman of Columbus", brand="Rooterman")
        page = parse("<title>Rooterman Plumbing</title><h1>Rooterman</h1><p>Plumbing nationwide</p>")
        self.assertEqual(classify(franchise, page, "rooterman.test")[0], "franchise_or_brand")

    def test_ambiguous_without_phone(self):
        page = parse("<title>Example Plumbing</title><p>Example Plumbing 1 serves Ohio</p>")
        self.assertEqual(classify(self.b, page, "unrelated.test")[0], "ambiguous_name_match")


class QualityTests(unittest.TestCase):
    def test_good_page_scores_well(self):
        r = audit(parse(GOOD), Response(url="u", status=200, body=GOOD.encode(), elapsed_ms=300),
                  https_ok=True, http_redirects_to_https=True, today=date(2026, 11, 29))
        self.assertFalse(r.poor, r.issues)
        self.assertGreaterEqual(r.score, 85)

    def test_old_page_flags_concrete_issues(self):
        r = audit(parse(OLD), Response(url="u", status=200, body=OLD.encode(), elapsed_ms=4000),
                  https_ok=False, https_error="tls_invalid_certificate", today=date(2026, 11, 29))
        codes = {i["code"] for i in r.issues}
        self.assertTrue({"invalid_certificate", "no_viewport", "very_stale_copyright", "deprecated_markup",
                         "slow_response", "no_click_to_call"} <= codes, codes)
        self.assertTrue(r.poor)
        self.assertEqual(r.copyright_year, 2014)


class StatsTests(unittest.TestCase):
    def test_wilson(self):
        lo, hi = wilson(50, 100)
        self.assertAlmostEqual(lo, 0.4038, places=3)
        self.assertAlmostEqual(hi, 0.5962, places=3)
        self.assertEqual(wilson(0, 0), (0.0, 1.0))

    def test_mcnemar(self):
        self.assertEqual(mcnemar_p(0, 0), 1.0)
        self.assertLess(mcnemar_p(0, 12), 0.001)
        self.assertGreater(mcnemar_p(5, 6), 0.5)

    def test_absence_posterior_and_prior(self):
        from wse.benchmark import _pool_chance, _posterior, _prior
        self.assertAlmostEqual(_posterior(0.5, 0.8, 0.0), 0.1 / 0.6, places=6)
        self.assertGreater(_posterior(0.3, 0.8, 0.2), _posterior(0.3, 0.8, 0.0))  # chance blocks raise residual risk
        self.assertAlmostEqual(_prior(0.06, 0.6), 0.1, places=6)
        self.assertEqual(_prior(0.9, 0.5), 0.97)                                    # capped
        self.assertAlmostEqual(_pool_chance(0.45, 0.15, 0.8), (0.45 - 0.12) / 0.85, places=6)
        self.assertEqual(_pool_chance(0.05, 0.15, 0.8), 0.0)

    def test_residual(self):
        self.assertAlmostEqual(residual_probability(0.5, 0.9), 0.05 / 0.55, places=6)
        self.assertEqual(residual_probability(0.0, 0.9), 0.0)
        self.assertEqual(residual_probability(0.9, 0.0), 0.9)


def add_truth(store, bid, domain):
    store.add_label(bid, "has_website", json.dumps([domain]), "overture_listed+live_identity", independent=True)


def screen(store, bid, strategy, results):
    store.add_evidence(bid, "discovery_run", "local", strategy, strategy, "completed", float(len(results)))
    for i, (domain, state) in enumerate(results):
        store.add_evidence(bid, "domain_candidate", "cc", strategy, domain, "candidate", float(i))
        store.add_evidence(bid, "site_identity", "live", strategy, domain, state, ttl_s=86400)


class BenchmarkResolveTests(TempDataCase):
    def test_evaluate_and_insufficient_model(self):
        insert(self.store, *[business(i) for i in range(1, 12)])
        for i in range(1, 12):
            add_truth(self.store, f"fx:{i}", f"site{i}.test")
            if i <= 6:
                screen(self.store, f"fx:{i}", "cc_exact_v1", [(f"site{i}.test", "verified_first_party")])
            elif i <= 10:
                screen(self.store, f"fx:{i}", "cc_exact_v1", [])   # screened, nothing found: a miss
            # fx:11 is labeled but never screened: excluded, not a miss
        labels = benchmark.truth(self.store)
        m = benchmark.evaluate(self.store, ("cc_exact_v1",), sorted(labels), labels)
        self.assertEqual(m["n"], 10)
        self.assertEqual(m["verified_recall"], 0.6)
        self.assertEqual(m["domain_precision"], 1.0)
        self.assertEqual(benchmark.absence_model(self.store, {"champion_candidate": {"all": m}})["status"],
                         "insufficient_benchmark")

    def test_non_independent_labels_ignored(self):
        insert(self.store, business(1))
        self.store.add_label("fx:1", "has_website", json.dumps(["a.test"]), "engine_prediction", independent=False)
        self.store.add_label("fx:1", "has_website", json.dumps(["a.test"]), "random_source", independent=True)
        self.assertEqual(benchmark.truth(self.store), {})

    def _model(self, p=0.12):
        with self.store.tx() as db:
            db.execute("INSERT OR REPLACE INTO meta VALUES('absence_model', ?)",
                       (json.dumps({"status": "ok", "p_has_website_if_clear": p}),))

    def test_resolution_states(self):
        insert(self.store, business(1), business(2), business(3), business(4),
               business(5, listed_websites=json.dumps(["https://dead5.test"])))
        policy = benchmark.POLICIES["champion_candidate"]
        # 1: screened, nothing blocking -> probable absence (only once model calibrated)
        for s in policy:
            screen(self.store, "fx:1", s, [("unrelated1.test", "unrelated_page")] if s == "cc_exact_v1" else [])
        # 2: screened, a name-derived domain blocks bots -> unresolved
        for s in policy:
            screen(self.store, "fx:2", s, [("ex2.test", "access_denied")] if s == "cc_exact_v1" else [])
        # 3: not screened -> pending
        # 4: verified poor site
        screen(self.store, "fx:4", "cc_exact_v1", [("ex4.test", "verified_first_party")])
        self.store.add_evidence("fx:4", "site_quality", "live", "quality_v1", "ex4.test", "poor", 40,
                                {"issues": [{"code": "no_viewport", "severity": "critical", "description": "x"}]})
        # 5: listed site dead, screened clear -> defunct listed
        self.store.add_evidence("fx:5", "site_identity", "live", "listed_website", "dead5.test", "dns_unresolved", ttl_s=86400)
        for s in policy:
            screen(self.store, "fx:5", s, [])
        states = lambda: {r["business_id"]: r["website_state"] for r in self.store.q("SELECT * FROM resolutions")}  # noqa
        resolve.resolve_all(self.store)
        self.assertEqual(states()["fx:1"], "pending")  # no calibrated model -> never an absence claim
        self._model()
        resolve.resolve_all(self.store)
        got = states()
        self.assertEqual(got, {"fx:1": "probable_no_website", "fx:2": "unresolved", "fx:3": "pending",
                               "fx:4": "verified_website_poor", "fx:5": "defunct_listed_website"})
        # a probable (not phone-verified) match never becomes a poor-site claim
        with self.store.tx() as db:
            db.execute("UPDATE evidence SET state='probable_first_party' WHERE business_id='fx:4' AND kind='site_identity'")
        resolve.resolve_all(self.store)
        self.assertEqual(states()["fx:4"], "probable_website")

    def test_scoring_gates(self):
        insert(self.store, business(1), business(2, brand="BigBrand"), business(3, operating_status="closed"),
               business(4))
        self._model(0.12)
        policy = benchmark.POLICIES["champion_candidate"]
        for i in (1, 2, 3):
            for s in policy:
                screen(self.store, f"fx:{i}", s, [])
        self._model(0.12)
        resolve.resolve_all(self.store)
        from wse.sales.compliance import suppress
        suppress(self.store, "phone", "6145550104", "opt_out")
        out = scoring.score_all(self.store)
        rows = {r["business_id"]: (r["qualified"], json.loads(r["disqualifiers"])) for r in self.store.q("SELECT * FROM opportunities")}
        self.assertEqual(rows["fx:1"][0], 1)
        self.assertIn("franchise_or_brand", rows["fx:2"][1])
        self.assertIn("not_operating", rows["fx:3"][1])
        self.assertIn("suppressed", rows["fx:4"][1])
        self.assertEqual(out["qualified"], 1)
        self._model(0.5)
        resolve.resolve_all(self.store)
        scoring.score_all(self.store)
        self.assertEqual(self.store.one("SELECT qualified FROM opportunities WHERE business_id='fx:1'")[0], 0)


class LearningTests(TempDataCase):
    def comparison(self, n, champ, chall, a_only, b_only):
        return {"n": n, "champion": "a", "challenger": "b",
                "screening": {"champion": champ, "challenger": chall, "discordant_champion_only": a_only,
                              "discordant_challenger_only": b_only, "mcnemar_p": mcnemar_p(a_only, b_only)},
                "verified": {"champion": 50, "challenger": 50},
                "domain_precision_lo": {"champion": 0.9, "challenger": 0.9},
                "screening_ci": {"champion": [0.5, 0.6], "challenger": [0.6, 0.7]}}

    def test_decide_rules(self):
        self.assertEqual(learning.decide(self.comparison(80, 50, 70, 0, 20), 0.0)[0], "hold")          # n too small
        self.assertEqual(learning.decide(self.comparison(200, 100, 104, 2, 6), 0.0)[0], "hold")        # not significant
        self.assertEqual(learning.decide(self.comparison(200, 100, 130, 0, 30), 0.05)[0], "hold")      # verifier FP too high
        self.assertEqual(learning.decide(self.comparison(200, 100, 130, 0, 30), 0.0)[0], "promote")
        c = self.comparison(200, 100, 130, 0, 30)
        c["domain_precision_lo"]["challenger"] = 0.5
        self.assertEqual(learning.decide(c, 0.0)[0], "hold")                                           # precision regressed

    def test_offer_assignment_sticky_and_test_outcomes_excluded(self):
        insert(self.store, *[business(i) for i in range(1, 7)])
        arms = ["starter", "growth", "care"]
        first = {f"fx:{i}": learning.assign_offer(self.store, f"fx:{i}", "exp", arms) for i in range(1, 7)}
        self.assertEqual(first, {k: learning.assign_offer(self.store, k, "exp", arms) for k in first})
        with self.store.tx() as db:
            db.execute("INSERT INTO outcomes(business_id,kind,value,source,ts) VALUES('fx:1','paid',1,'sandbox','t')")
        self.assertEqual(learning.segment_rates(self.store), {})


if __name__ == "__main__":
    unittest.main()
