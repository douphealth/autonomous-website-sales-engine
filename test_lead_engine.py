import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from lead_engine import assess, classify, export_private, parse_bbox, safe_cell, select

def row(**changes):
    data = {
        "id": "synthetic-1", "names": {"primary": "Example Plumbing"},
        "taxonomy": {"primary": "plumber", "hierarchy": ["plumber"], "alternates": []},
        "basic_category": "home_services", "websites": None, "confidence": 0.9,
        "operating_status": "open", "phones": ["+1 000 000 0000"], "emails": [],
        "addresses": [{"country": "US", "region": "US-OH", "locality": "Columbus"}],
        "sources": [{"dataset": "synthetic", "license": "test-only"}],
    }
    data.update(changes)
    return data

class CandidateTests(unittest.TestCase):
    def test_candidate_not_verified(self):
        records, counts = select([row()])
        self.assertEqual(counts["selected"], 1)
        self.assertEqual(counts["independently_verified"], 0)
        self.assertIn("test-only", records[0].provenance)

    def test_website_excluded(self):
        self.assertEqual(select([row(websites=["https://example.invalid"])])[1]["website_listed"], 1)

    def test_closed(self):
        for status in ("permanently_closed", "temporarily_closed"):
            self.assertEqual(select([row(operating_status=status)])[0], [])

    def test_confidence(self):
        for confidence in (None, 0.2, float("nan"), 1.1):
            self.assertEqual(select([row(confidence=confidence)])[0], [])

    def test_missing_contact(self):
        self.assertEqual(select([row(phones=[], emails=[])])[0], [])

    def test_duplicate_contact_normalization(self):
        records, counts = select([row(), row(id="synthetic-2", phones=["0000000000"])])
        self.assertEqual(len(records), 1)
        self.assertEqual(counts["duplicate_contact"], 1)

    def test_rank_and_duplicate_id(self):
        records, counts = select([row(confidence=0.8), row(confidence=0.99)])
        self.assertEqual(records[0].confidence, 0.99)
        self.assertEqual(counts["duplicate_id"], 1)

    def test_electrical_alternate(self):
        self.assertEqual(classify(row(taxonomy={"alternates":["electrical_contractor"]})), "electrical")

    def test_region(self):
        self.assertEqual(select([row(addresses=[{"country":"US","region":"US-IN"}])])[0], [])

    def test_missing_schema(self):
        record = row()
        del record["websites"]
        with self.assertRaises(ValueError):
            assess(record, .75, "test", "OH")

    def test_csv_safety(self):
        self.assertEqual(safe_cell("=1+1"), "'=1+1")

    def test_export_protected(self):
        records, _ = select([row()])
        with tempfile.TemporaryDirectory() as tmp, patch.dict(os.environ, {"GITHUB_ACTIONS": "false"}):
            path = Path(tmp) / "test.csv"
            export_private(path, records)
            self.assertTrue(path.exists())
            with self.assertRaises(FileExistsError):
                export_private(path, records)
            with patch.dict(os.environ, {"GITHUB_ACTIONS": "true"}):
                with self.assertRaises(RuntimeError):
                    export_private(Path(tmp) / "blocked.csv", records)

    def test_bbox(self):
        self.assertEqual(parse_bbox("-83.25,39.8,-82.75,40.2"), (-83.25,39.8,-82.75,40.2))
        with self.assertRaises(Exception):
            parse_bbox("-180,-90,180,90")

    def test_limit(self):
        records, counts = select([row(), row(id="synthetic-2", names={"primary":"Other Plumbing"})], limit=1)
        self.assertEqual(len(records), 1)
        self.assertEqual(counts["unique_candidates"], 2)

if __name__ == "__main__":
    unittest.main()
