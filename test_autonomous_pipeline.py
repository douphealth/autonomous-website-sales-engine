import unittest
from dataclasses import replace
from test_lead_engine import row
from lead_engine import select
from autonomous_pipeline import eligible_domain, has_public_address, probe, run_evidence

class EvidenceTests(unittest.TestCase):
    def test_domain_filters(self):
        for email in ("x@gmail.com", "x@foo.local", "x@127.0.0.1", "x@-bad.com", "x@foo.invalid"):
            self.assertEqual(eligible_domain(email), "")
        self.assertEqual(eligible_domain("office@acme-plumbing.com"), "acme-plumbing.com")

    def test_private_addresses_are_not_positive(self):
        self.assertFalse(has_public_address({"Status":0,"Answer":[{"type":1,"data":"192.168.1.1"}]}))

    def test_public_address_hint(self):
        self.assertTrue(has_public_address({"Status":0,"Answer":[{"type":1,"data":"8.8.8.8"}]}))

    def test_nxdomain_not_website_proof(self):
        self.assertEqual(probe("test.com", lambda *a: {"Status":3}), "no_public_dns_address_found")

    def test_provider_error_is_not_negative_evidence(self):
        self.assertEqual(probe("test.com", lambda *a: {"Status":2}), "dns_unavailable")

    def test_deduplicated_budget(self):
        lead = select([row()])[0][0]
        candidates = [replace(lead,email="one@acme-plumbing.com"),
                      replace(lead,email="two@acme-plumbing.com"),
                      replace(lead,email="one@other-plumbing.com")]
        calls = []
        def lookup(domain):
            calls.append(domain)
            return "public_dns_address_hint"
        report, statuses = run_evidence(candidates,lookup=lookup,budget=1)
        self.assertEqual(calls, ["acme-plumbing.com"])
        self.assertEqual(report["outcomes"]["public_dns_address_hint"], 2)
        self.assertEqual(report["outcomes"]["dns_budget_exhausted"], 1)
        self.assertEqual(report["verified_no_website"], 0)

if __name__ == "__main__":
    unittest.main()
