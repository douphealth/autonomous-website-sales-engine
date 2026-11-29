import unittest
from overpass_pilot import build_query, index_data

class OverpassTests(unittest.TestCase):
    def test_bbox_order_and_bounded_query(self):
        query = build_query({"test": (-83.25, 39.8, -82.75, 40.2)})
        self.assertIn("(39.8,-83.25,40.2,-82.75)", query)
        self.assertIn("[timeout:60]", query)
        self.assertEqual(query.count("nwr["), 1)

    def test_partial_response_rejected(self):
        with self.assertRaises(RuntimeError):
            index_data({"remark": "timeout", "elements": []}, set())

    def test_timestamp_required(self):
        with self.assertRaises(RuntimeError):
            index_data({"elements": []}, set())

    def test_filter_and_dedup(self):
        obj = {"type": "node", "id": 1, "tags": {
            "name": "Acme", "craft": "plumber", "website": "https://example.invalid"}}
        payload = {"osm3s": {"timestamp_osm_base": "2026-11-29T00:00:00Z"},
                   "elements": [obj, obj, {"type": "node", "id": 2, "tags": {"name": "Other"}}]}
        index, count, stamp = index_data(payload, {"acme"})
        self.assertEqual(count, 2)
        self.assertEqual(len(index["acme"]), 1)
        self.assertEqual(stamp, "2026-11-29T00:00:00Z")

if __name__ == "__main__":
    unittest.main()
