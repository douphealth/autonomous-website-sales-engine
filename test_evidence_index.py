import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from lead_engine import select
from test_lead_engine import row
from evidence_index import open_index,ingest_overture,find_hints,add_document,summarize,pipeline
from market_pipeline import MARKETS

class IndexTests(unittest.TestCase):
    def setUp(self):
        self.db=open_index()
        self.addCleanup(self.db.close)
        self.lead=select([row()])[0][0]

    def test_alias_contact_hint(self):
        ingest_overture(self.db,row(id="other",names={"primary":"Example Plumbing LLC"},
                      websites=["https://example.invalid"]),"test")
        state,sources=find_hints(self.db,self.lead)
        self.assertEqual(state,"corroborated_identity_website_hint")
        self.assertEqual(sources,{"overture"})

    def test_contact_collision_not_confirmed(self):
        ingest_overture(self.db,row(id="other",names={"primary":"Other Plumbing"},
                      websites=["https://other.invalid"]),"test")
        self.assertEqual(find_hints(self.db,self.lead)[0],"ambiguous_website_hint")

    def test_same_city_name_different_contact_ambiguous(self):
        ingest_overture(self.db,row(id="other",phones=["6145550100"],
                      websites=["https://example.invalid"]),"test")
        self.assertEqual(find_hints(self.db,self.lead)[0],"ambiguous_website_hint")

    def test_no_match_not_verified(self):
        report=summarize(self.db,[self.lead],{})
        self.assertEqual(report["candidate_index_states"],{"not_found_in_local_index":1})
        self.assertEqual(report["verified_no_website"],0)
        self.assertEqual(report["eligible_for_automated_outreach"],0)

    def test_duplicate_hosts_and_directory_exclusion(self):
        r=row(websites=["https://example.invalid","https://www.example.invalid/path","https://facebook.com/example"])
        ingest_overture(self.db,r,"test")
        ingest_overture(self.db,r,"test")
        self.assertEqual(self.db.execute("SELECT COUNT(*) FROM documents").fetchone()[0],1)

    def test_multiple_hosts_conflict(self):
        ingest_overture(self.db,row(websites=["https://example.invalid","https://other.invalid"]),"test")
        self.assertEqual(find_hints(self.db,self.lead)[0],"conflicting_website_hints")

    def test_snapshot_transaction_and_one_scan(self):
        calls=[]
        def reader(bbox,release):
            calls.append(bbox)
            yield row()
            yield row(id="site",names={"primary":"Example Plumbing LLC"},
                      websites=["https://example.invalid"])
        report=pipeline(self.db,reader=reader)
        self.assertEqual(len(calls),len(MARKETS))
        self.assertEqual(report["index_documents_by_source"],{"overture":1})
        self.assertEqual(report["candidate_index_states"],{"corroborated_identity_website_hint":1})
        self.assertEqual(self.db.execute("SELECT COUNT(*) FROM runs").fetchone()[0],1)

    def test_failed_scan_preserves_old_index(self):
        ingest_overture(self.db,row(websites=["https://example.invalid"]),"old")
        self.db.commit()
        def empty(*args):
            return iter([])
        with self.assertRaises(RuntimeError):
            pipeline(self.db,reader=empty)
        self.assertEqual(self.db.execute("SELECT snapshot FROM documents").fetchone()[0],"old")

    def test_external_source_retained(self):
        add_document(self.db,source="test_independent",source_key="x",snapshot="test",name=self.lead.name,
                     city=self.lead.city,trade=self.lead.trade,sites=["https://example.invalid"],
                     phones=[self.lead.phone],provenance="synthetic")
        report=pipeline(self.db,reader=lambda *args:iter([row()]))
        self.assertEqual(report["candidate_matches_by_source"],{"test_independent":1})

    def test_private_database_and_ci_guard(self):
        with tempfile.TemporaryDirectory() as tmp:
            path=Path(tmp)/"evidence.sqlite3"
            with patch.dict(os.environ,{"GITHUB_ACTIONS":"false"}):
                db=open_index(path)
                db.close()
                from wse.privacy import is_private
                self.assertTrue(is_private(path))
                if os.name!="nt":
                    self.assertEqual(path.stat().st_mode&0o777,0o600)
            with patch.dict(os.environ,{"GITHUB_ACTIONS":"true"}):
                with self.assertRaises(RuntimeError):
                    open_index(path)

if __name__=="__main__":
    unittest.main()
