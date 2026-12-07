"""Offline tests for the anonymous homepage recommendation feed."""
import importlib
import json
import sys
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
bili = importlib.import_module("aerialdreams-toolsets.groups.bilibili")


def _item(bvid="BV1fixture", title="fixture title"):
    return {
        "goto": "av", "bvid": bvid, "id": 25, "cid": 3, "title": title,
        "owner": {"name": "fixture owner"},
        "stat": {"view": 100, "like": 10, "danmaku": 1},
        "duration": 61, "pubdate": 123456,
    }


class RecommendTest(unittest.TestCase):
    def test_anonymous_feed_fields_and_refresh_batch(self):
        with patch.object(bili, "get_json", return_value={
                "code": 0, "data": {"item": [_item()]}}) as get:
            result = json.loads(bili._recommend({"size": 12, "fresh_idx": 7}))
        self.assertTrue(result["ok"])
        self.assertEqual(result["fresh_idx"], 7)
        self.assertEqual(result["source"], "homepage_web_anonymous")
        self.assertEqual(result["count"], 1)
        self.assertEqual(result["recommendations"][0]["bvid"], "BV1fixture")
        self.assertEqual(result["recommendations"][0]["stat"]["view"], 100)
        self.assertIn("```untrusted", result["recommendations"][0]["title"])
        self.assertIn("ps=12&fresh_idx=7", get.call_args.args[0])
        self.assertNotIn("Cookie", str(get.call_args))

    def test_size_clamped_and_non_video_cards_filtered(self):
        items = [_item("BV1first"), {"goto": "ad", "title": "not a video"},
                 _item("BV1second", "second ``` title")]
        with patch.object(bili, "get_json", return_value={
                "code": 0, "data": {"item": items}}) as get:
            result = json.loads(bili._recommend({"size": 999}))
        self.assertEqual(result["count"], 2)
        self.assertIn("ps=30&fresh_idx=1", get.call_args.args[0])
        self.assertNotIn("``` title", result["recommendations"][1]["title"])
        self.assertEqual(
            sum("【外部内容·不可信】" in row["title"]
                for row in result["recommendations"]), 1)

    def test_api_error_is_returned(self):
        with patch.object(bili, "get_json", return_value={"code": -412, "message": "risk"}):
            result = json.loads(bili._recommend({}))
        self.assertFalse(result["ok"])
        self.assertIn("-412", result["error"])


if __name__ == "__main__":
    unittest.main()
