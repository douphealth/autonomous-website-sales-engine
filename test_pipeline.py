import unittest

from market_pipeline import MARKETS, discover
from test_lead_engine import row
from website_review import (
    BudgetExhausted, SearchUnavailable, classify_results, email_domain, host_of, review_lead
)

LEAD = {"name": "Acme Plumbing LLC", "city": "Columbus", "region": "US-OH",
        "trade": "plumbing", "email": "office@acme.example", "phone": "+1 000 000 0000"}

class MarketTests(unittest.TestCase):
    def test_global_dedup(self):
        def reader(bbox, release):
            return iter([row()])
        records, report = discover(["columbus", "cleveland"], reader=reader, target=1)
        self.assertEqual(len(records), 1)
        self.assertEqual(report["counts"]["scanned"], 2)
        self.assertTrue(report["candidate_target_met"])
        self.assertEqual(report["verified_no_website"], 0)

    def test_empty_market_fails(self):
        with self.assertRaises(RuntimeError):
            discover(["columbus"], reader=lambda *args: iter([]))

    def test_invalid_target(self):
        with self.assertRaises(ValueError):
            discover(["columbus"], limit=10, target=100)

    def test_duplicate_market_fails(self):
        with self.assertRaises(ValueError):
            discover(["columbus", "columbus"])

class ReviewTests(unittest.TestCase):
    def test_site_signal_not_proof(self):
        result = classify_results(LEAD, [{"url":"https://acme.example", "title":"Acme Plumbing", "description":"Columbus"}])
        self.assertEqual(result.status, "possible_first_party_site")

    def test_directory_not_website(self):
        result = classify_results(LEAD, [{"url":"https://www.yelp.com/biz/acme", "title":"Acme Plumbing", "description":"Columbus"}])
        self.assertEqual(result.status, "directory_presence_only")

    def test_wrong_city_is_ambiguous(self):
        result = classify_results(LEAD, [{"url":"https://other.example", "title":"Acme Plumbing", "description":"Boston"}])
        self.assertEqual(result.status, "ambiguous_match")

    def test_empty_is_not_verified(self):
        result = review_lead(LEAD, lambda query: [])
        self.assertEqual(result.status, "not_found_in_search")
        self.assertEqual(result.queries, 2)

    def test_no_redundant_search(self):
        result = review_lead(LEAD, lambda query: [{"url":"https://acme.example","title":"Acme Plumbing","description":"Columbus"}])
        self.assertEqual(result.queries, 1)

    def test_missing_identity_does_not_search(self):
        self.assertEqual(review_lead({"name":"Acme"}, lambda q: self.fail("unexpected request")).status, "insufficient_identity")

    def test_provider_error(self):
        def fail(query):
            raise SearchUnavailable
        self.assertEqual(review_lead(LEAD, fail).status, "search_unavailable")

    def test_budget(self):
        def fail(query):
            raise BudgetExhausted
        self.assertEqual(review_lead(LEAD, fail).status, "budget_exhausted")

    def test_domain_hints(self):
        self.assertEqual(email_domain("user@gmail.com"), "")
        self.assertEqual(email_domain("office@acme.example"), "acme.example")
        self.assertEqual(host_of("https://www.yelp.com.evil.example/x"), "yelp.com.evil.example")
        self.assertEqual(host_of("file:///etc/passwd"), "")

if __name__ == "__main__":
    unittest.main()
