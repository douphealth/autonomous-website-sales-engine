import unittest
from dataclasses import replace
from evidence_index import open_index
from lead_engine import select
from test_lead_engine import row
from domain_discovery import (Result,hypotheses,public_ipv4,robots_allows,classify_page,probe,scan)

class DomainTests(unittest.TestCase):
    def setUp(self):
        self.lead=replace(select([row()])[0][0],name="Acme Plumbing LLC",phone="6145550123")
        self.db=open_index()
        self.addCleanup(self.db.close)
        self.body=b"<html><title>Acme Plumbing</title><h1>Acme Plumbing</h1><p>Columbus plumbing services 614-555-0123</p></html>"

    def test_hypothesis(self):
        self.assertEqual(hypotheses(self.lead),[("acmeplumbing.com","exact_name_com")])
        self.assertEqual(hypotheses(replace(self.lead,email="x@acmeplumbing.com")),
                         [("acmeplumbing.com","email_domain")])

    def test_public_ip(self):
        self.assertEqual(public_ipv4({"Status":0,"Answer":[{"type":1,"data":"8.8.8.8"}]}),"8.8.8.8")
        with self.assertRaises(ValueError):
            public_ipv4({"Status":0,"Answer":[{"type":1,"data":"127.0.0.1"}]})

    def test_robots_fail_closed(self):
        self.assertTrue(robots_allows(404,"",b""))
        self.assertFalse(robots_allows(503,"",b""))
        self.assertFalse(robots_allows(301,"",b""))
        self.assertFalse(robots_allows(200,"text/plain",b"User-agent: *\nDisallow: /"))
        self.assertTrue(robots_allows(200,"text/plain",b"User-agent: *\nDisallow:"))

    def test_positive_identity(self):
        self.assertEqual(classify_page(self.lead,self.body),"strong_live_identity_match")
        self.assertEqual(classify_page(self.lead,self.body.replace(b"614-555-0123",b"614-555-9999")),
                         "ambiguous_live_match")
        self.assertEqual(classify_page(self.lead,b"<title>Acme Plumbing</title> Buy this domain"),
                         "parked_or_placeholder")

    def test_robots_blocks_home_request(self):
        calls=[]
        def fetch(host,ip,path,limit):
            calls.append(path)
            return 403,"",b""
        result=probe(self.lead,"acmeplumbing.com",
                     dns=lambda *a:{"Status":0,"Answer":[{"type":1,"data":"8.8.8.8"}]},fetch=fetch)
        self.assertEqual(result.state,"robots_or_access_deferred")
        self.assertEqual(calls,["/robots.txt"])

    def test_probe_positive(self):
        def fetch(host,ip,path,limit):
            return (404,"",b"") if path=="/robots.txt" else (200,"text/html",self.body)
        result=probe(self.lead,"acmeplumbing.com",
                     dns=lambda *a:{"Status":0,"Answer":[{"type":1,"data":"8.8.8.8"}]},fetch=fetch)
        self.assertEqual(result.state,"strong_live_identity_match")
        self.assertEqual(len(result.content_hash),64)

    def test_cache_and_no_absence_claim(self):
        calls=[]
        def lookup(*a):
            calls.append(a)
            return Result("no_public_ipv4")
        first=scan(self.db,[self.lead],1,lookup=lookup,now=100)
        second=scan(self.db,[self.lead],1,lookup=lookup,now=101)
        self.assertEqual(len(calls),1)
        self.assertEqual(second["attempt_outcomes"]["cache_hits"],1)
        self.assertEqual(first["verified_no_website"],0)
        self.assertEqual(first["eligible_for_automated_outreach"],0)

    def test_budget(self):
        self.assertEqual(scan(self.db,[self.lead],0,lookup=lambda *a: self.fail("request"))["request_upper_bound"],0)

if __name__=="__main__":
    unittest.main()
