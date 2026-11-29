import unittest
from dataclasses import replace
from lead_engine import select
from test_lead_engine import row
from osm_crosscheck import Evidence, classify, corroborates, summarize

class OsmTests(unittest.TestCase):
    def setUp(self):
        self.lead = select([row()])[0][0]
        self.match = Evidence(self.lead.name, self.lead.city, self.lead.phone,
                              "plumber", ("https://example.invalid",), "node/1")

    def test_matching_website_hint(self):
        self.assertEqual(classify(self.lead, [self.match]), "website_hint_found")

    def test_no_evidence_not_verified(self):
        self.assertEqual(classify(self.lead, []), "not_listed_in_osm")
        self.assertEqual(summarize([self.lead], {})["verified_no_website"], 0)

    def test_no_tag_is_not_proof(self):
        self.assertEqual(classify(self.lead, [replace(self.match, websites=())]), "identity_match_no_website_tag")

    def test_conflicting_phone_blocks_match(self):
        self.assertFalse(corroborates(self.lead, replace(self.match, phone="+1 111 111 1111")))

    def test_same_name_wrong_city(self):
        self.assertFalse(corroborates(self.lead, replace(self.match, phone="", city="Boston")))

    def test_same_name_city_trade_without_phone(self):
        self.assertTrue(corroborates(self.lead, replace(self.match, phone="")))

    def test_conflicting_domains(self):
        self.assertEqual(classify(self.lead, [self.match, replace(self.match, websites=("https://other.invalid",))]), "conflicting_website_hints")

    def test_directory_not_first_party(self):
        self.assertEqual(classify(self.lead, [replace(self.match, websites=("https://facebook.com/example",))]), "directory_or_social_hint")

if __name__ == "__main__":
    unittest.main()
