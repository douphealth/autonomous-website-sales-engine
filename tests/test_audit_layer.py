"""Independent audit labels: import validation, resolution overrides, gates, outreach rule."""
import json
import unittest
from pathlib import Path

from tests.helpers import TempDataCase, business, insert
from wse import audit, benchmark, scoring
from wse.sales import outreach
from wse.sitegen.build import build_one

CLEAR = {"state": "probable_no_website", "website": None, "p": 0.2, "quality_score": None, "issues": [],
         "reasons": ["screened"]}


class AuditImportTests(TempDataCase):
    def setUp(self):
        super().setUp()
        insert(self.store, business(1), business(2), business(3))

    def write(self, items):
        path = Path(self.data, "results.json")
        path.write_text(json.dumps({"items": items}), encoding="utf-8")
        return path

    def test_rejects_whole_file_on_any_invalid_item(self):
        path = self.write([
            {"ref": "fx:1", "has_website": "no", "operating": "open", "trade_fit": "yes", "franchise": "no",
             "evidence": ["query: example plumbing 1 columbus"]},
            {"ref": "fx:2", "has_website": "yes", "evidence": ["x"]},          # no website_url
            {"ref": "fx:9", "has_website": "no", "evidence": ["x"]},           # unknown ref
            {"ref": "fx:3", "has_website": "no"},                              # no evidence
        ])
        out = audit.import_results(self.store, path, "assistant_audit_v3")
        self.assertEqual(out["status"], "rejected")
        self.assertEqual(out["n_errors"], 3)
        self.assertEqual(self.store.one("SELECT COUNT(*) FROM labels")[0], 0)

    def test_source_name_enforced(self):
        with self.assertRaises(ValueError):
            audit.import_results(self.store, self.write([]), "engine_output")

    def test_import_writes_independent_labels(self):
        path = self.write([
            {"ref": "fx:1", "has_website": "no", "operating": "open", "trade_fit": "yes", "franchise": "no",
             "evidence": ["query: example plumbing 1 columbus"]},
            {"ref": "fx:2", "has_website": "yes", "website_url": "https://example2.test/", "evidence": ["result 1"]},
            {"ref": "fx:3", "has_website": "unclear", "operating": "closed"},
        ])
        out = audit.import_results(self.store, path, "assistant_audit_v3")
        self.assertEqual(out["status"], "ok")
        self.assertEqual(out["closed"], 1)
        labels = audit.audit_labels(self.store, "fx:1")
        self.assertEqual(labels["audit_has_website"]["value"], "no")
        self.assertEqual(self.store.one("SELECT MIN(independent) FROM labels")[0], 1)
        self.assertNotIn("audit_has_website", audit.audit_labels(self.store, "fx:3"))   # unclear is not a label
        self.assertEqual(audit.audit_labels(self.store, "fx:3")["audit_operating"]["value"], "closed")


class AuditResolutionTests(unittest.TestCase):
    def test_found_website_blocks_absence(self):
        labels = {"audit_has_website": {"value": "yes", "source": "a_audit_v1",
                                        "evidence_ref": json.dumps({"url": "https://found.test/"})}}
        r, tag = audit.apply_to_resolution(CLEAR, labels)
        self.assertEqual((r["state"], r["website"], tag), ("probable_website", "https://found.test/", "audit_found_website"))
        self.assertNotIn(r["state"], scoring.QUALIFYING)

    def test_found_website_never_downgrades_verified_site(self):
        labels = {"audit_has_website": {"value": "yes", "source": "a_audit_v1", "evidence_ref": None}}
        verified = {**CLEAR, "state": "verified_website_ok", "website": "own.test"}
        self.assertEqual(audit.apply_to_resolution(verified, labels), (verified, "audit_confirms_website"))

    def test_legacy_plain_evidence_ref(self):
        labels = {"audit_has_website": {"value": "yes", "source": "manual_search_audit_v1", "evidence_ref": "bing:note"}}
        r, _ = audit.apply_to_resolution(CLEAR, labels)
        self.assertEqual(r["state"], "probable_website")

    def test_no_website_confirms_only_absence_states(self):
        labels = {"audit_has_website": {"value": "no", "source": "a_audit_v1", "evidence_ref": None}}
        self.assertEqual(audit.apply_to_resolution(CLEAR, labels)[1], "independent_audit")
        pending = {**CLEAR, "state": "pending"}
        r, tag = audit.apply_to_resolution(pending, labels)
        self.assertEqual(r["state"], "pending")          # engine screening incomplete: not promoted
        self.assertNotEqual(tag, "independent_audit")
        self.assertEqual(audit.apply_to_resolution(CLEAR, {}), (CLEAR, "model"))

    def test_disqualifiers(self):
        labels = {"audit_operating": {"value": "closed"}, "audit_trade_fit": {"value": "no"},
                  "audit_franchise": {"value": "yes"}}
        self.assertEqual(audit.audit_disqualifiers(labels), ["not_operating", "trade_unverified", "franchise_or_brand"])
        b = business(1)
        res = {"website_state": "probable_no_website", "p_has_website": 0.1}
        self.assertIn("audit:not_operating", scoring.disqualifiers(b, res, set(), labels))
        self.assertEqual(scoring.disqualifiers(b, res, set(), {}), [])


class ClaimScanTests(unittest.TestCase):
    def test_business_name_is_not_a_claim_but_body_text_is(self):
        from wse.sitegen import qa
        from wse.sitegen.content import facts_from_business
        from wse.sitegen.render import render_site
        f = facts_from_business(business(1, name="North Star Plumbing", name_key="northstarplumbing"))
        files = render_site(f, demo=True, base_url="https://preview.invalid/tok/")
        self.assertTrue(qa.static_checks(files, f, base_url="https://preview.invalid/tok/", demo=True)["passed"])
        files["index.html"] = files["index.html"].replace("</main>", "<p>Rated 5 stars by neighbors</p></main>")
        report = qa.static_checks(files, f, base_url="https://preview.invalid/tok/", demo=True)
        self.assertFalse(report["passed"])
        self.assertTrue(any("unverified claim" in e for e in report["errors"]))


class BlockingRuleTests(unittest.TestCase):
    def test_redirect_naming_business_blocks_absence(self):
        named = {"signals": {"name_on_page": True, "name_in_head": False}}
        unnamed = {"signals": {"name_on_page": False, "name_in_head": False}}
        self.assertTrue(benchmark.blocks("redirect_offsite", named))
        self.assertFalse(benchmark.blocks("redirect_offsite", unnamed))
        self.assertFalse(benchmark.blocks("redirect_offsite", None))
        self.assertTrue(benchmark.blocks("access_denied", None))
        self.assertFalse(benchmark.blocks("unrelated_page", named))


class AbsenceOutreachGateTests(TempDataCase):
    def setUp(self):
        super().setUp()
        insert(self.store, business(1, email="owner@example1.test", email_domain="example1.test"),
               business(2, email="owner@example2.test", email_domain="example2.test"))
        for bid, tag in (("fx:1", "model"), ("fx:2", "independent_audit")):
            with self.store.tx() as db:
                db.execute("INSERT INTO resolutions VALUES(?,?,?,?,?,?,?,?,?,?)",
                           (bid, "probable_no_website", None, 0.1, None, "[]", "[]", "t", "t", tag))
                db.execute("INSERT INTO opportunities VALUES(?,?,?,?,?,?,?,?,?,?,?)",
                           (bid, 1, "A", 80, 50, 0.03, "{}", "[]", "t", "t", int(tag != "model")))
            build_one(self.store, dict(self.store.one("SELECT * FROM businesses WHERE id=?", (bid,))))

    def test_unverified_absence_lead_is_not_drafted(self):
        out = outreach.draft_batch(self.store, limit=10)
        self.assertEqual(out["drafted"], 1)
        self.assertEqual(out["skipped_unverified_absence"], 1)
        self.assertEqual(self.store.one("SELECT business_id FROM outreach")[0], "fx:2")


if __name__ == "__main__":
    unittest.main()


class SandboxDrillTests(TempDataCase):
    def test_e2e_drill_on_store_copy(self):
        import os
        from wse.ops import e2e
        from wse.store import Store
        prod_path = Path(self.data, "prod.sqlite3")
        prod = Store(prod_path)
        rows = [business(i, email=f"owner@example{i}.test", email_domain=f"example{i}.test") for i in range(1, 5)]
        insert(prod, *rows)
        for b in rows:
            with prod.tx() as db:
                db.execute("INSERT INTO resolutions VALUES(?,?,?,?,?,?,?,?,?,?)",
                           (b["id"], "probable_no_website", None, 0.1, None, "[]", "[]", "t", "t", "independent_audit"))
                db.execute("INSERT INTO opportunities VALUES(?,?,?,?,?,?,?,?,?,?,?)",
                           (b["id"], 1, "A", 80, 50, 0.03, "{}", "[]", "t", "t", 1))
            build_one(prod, b)
        before = prod.one("SELECT COUNT(*) FROM outreach")[0]
        prod.close()
        out = e2e.run(Path(self.data, "sandbox"), prod_path)
        self.assertEqual(out["status"], "ok", out)
        self.assertEqual(out["send"]["mode"], "sandbox")
        self.assertEqual(out["deliver"]["delivered"], 2)
        self.assertEqual(out["deliver_replay"]["delivered"], 0)
        again = Store(prod_path)
        self.assertEqual(again.one("SELECT COUNT(*) FROM outreach")[0], before)   # production copy untouched
        self.assertEqual(again.one("SELECT COUNT(*) FROM orders")[0], 0)
        again.close()


class ReportTests(TempDataCase):
    def test_report_has_audit_sections_and_no_business_data(self):
        from wse import report
        insert(self.store, business(1, name="Fixture Plumbing Co", email="owner@example1.test"))
        with self.store.tx() as db:
            db.execute("INSERT INTO resolutions VALUES(?,?,?,?,?,?,?,?,?,?)",
                       ("fx:1", "probable_no_website", None, 0.1, None, "[]", "[]", "t", "t", "independent_audit"))
            db.execute("INSERT INTO opportunities VALUES(?,?,?,?,?,?,?,?,?,?,?)",
                       ("fx:1", 1, "A", 80, 50, 0.03, "{}", "[]", "t", "t", 1))
            db.execute("INSERT INTO meta VALUES(?,?)", ("lead_audit:test_v1", json.dumps(
                {"auditor": "test", "leads": 1, "lead_has_website": 0, "lead_no_website": 1, "lead_unclear": 0,
                 "closed": 0, "trade_mismatch": 0, "franchise": 0, "lead_p_has": 0.0, "lead_p_has_ci": [0.0, 0.79],
                 "controls": {"n": 1, "decided": 1, "found": 1, "missed": 0, "recall": 1.0, "recall_ci": [0.21, 1.0]},
                 "residual_p_has": 0.0, "residual_p_has_upper": 0.2})))
        md = report.markdown(self.store)
        self.assertIn("## Independent lead verification", md)
        self.assertIn("Independently verified qualified absence leads: 1", md)
        self.assertIn("Auditor recall on controls", md)
        for private in ("Fixture Plumbing", "example1.test", "555-0101", "fx:1"):
            self.assertNotIn(private, md)
