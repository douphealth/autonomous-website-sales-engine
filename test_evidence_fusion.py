import json
import unittest
from urllib.error import URLError
from lead_engine import select
from test_lead_engine import row
from evidence_fusion import lookup,batch,tier,index_id

class TrustTests(unittest.TestCase):
    def test_conflict_same_id(self):
        rows=[row(),row(websites=["https://example.invalid"])]
        for order in (rows,list(reversed(rows))):
            leads,counts=select(order)
            self.assertEqual(leads,[])
            self.assertEqual(counts["conflicting_website_record"],1)

    def test_conflict_same_contact(self):
        leads,counts=select([row(),row(id="other",websites=["https://example.invalid"])])
        self.assertEqual(leads,[])
        self.assertEqual(counts["conflicting_website_record"],1)

    def test_low_confidence_same_id_is_quarantined(self):
        leads,counts=select([row(),row(confidence=.1,websites=["https://example.invalid"])])
        self.assertEqual(leads,[])
        self.assertEqual(counts["conflicting_website_record"],1)

    def test_distinct_identity(self):
        leads,_=select([row(),row(id="other",names={"primary":"Other Plumbing"},
                                     websites=["https://example.invalid"])])
        self.assertEqual(len(leads),1)

    def test_archive_scope(self):
        rec={"url":"https://www.acme.com/","status":"200","timestamp":"20261119000000"}
        self.assertEqual(lookup("acme.com","CC-MAIN-2026-47",lambda _:json.dumps(rec).encode()),"historical_capture")
        rec["url"]="https://notacme.com/"
        with self.assertRaises(ValueError):
            lookup("acme.com","CC-MAIN-2026-47",lambda _:json.dumps(rec).encode())

    def test_no_absence_from_negative_signals(self):
        self.assertEqual(tier("no_public_dns_address_found","no_capture"),"unresolved")
        self.assertEqual(tier("dns_unavailable","unavailable"),"unresolved")

    def test_breaker_and_dedup(self):
        calls=[]
        def fail(domain,index):
            calls.append(domain)
            raise URLError("offline")
        results,health=batch(["a.com","a.com","b.com"],catalog=lambda:"CC-MAIN-2026-47",
                            probe=fail,sleep=lambda _:None)
        self.assertEqual(calls,["a.com"])
        self.assertEqual(results["b.com"],"deferred_provider")
        self.assertEqual(health["attempts"],1)

    def test_catalog(self):
        self.assertEqual(index_id(lambda _:b'[{"id":"CC-MAIN-2026-43"},{"id":"CC-MAIN-2026-47"}]'),
                         "CC-MAIN-2026-47")

if __name__=="__main__":
    unittest.main()
