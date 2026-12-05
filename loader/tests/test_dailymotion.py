"""Dailymotion source search tests (no network)."""
import unittest
from unittest.mock import MagicMock, patch

from loader.sources.ytdlp_extras import DailymotionSource


class TestSearch(unittest.TestCase):
    def test_returns_scored_candidates(self):
        payload = {"list": [
            {"id": "x1", "title": "Coldplay - Magic", "duration": 296,
             "owner.screenname": "Berlin Music Video Awards"},
            {"id": "x2", "title": "Random unrelated clip", "duration": 100,
             "owner.screenname": "someone"},
        ]}
        resp = MagicMock()
        resp.json.return_value = payload
        resp.raise_for_status.return_value = None
        with patch("requests.get", return_value=resp):
            cands = list(DailymotionSource().search_iter("Coldplay", "Magic"))
        self.assertTrue(cands)
        self.assertEqual(cands[0].url, "https://www.dailymotion.com/video/x1")
        self.assertEqual(cands[0].duration, 296)
        self.assertEqual(cands[0].extra["raw_title"], "Coldplay - Magic")
        # Channel name is not the artist and must not reach candidate_ok.
        self.assertEqual(cands[0].extra["raw_artist"], "")

    def test_network_error_returns_empty(self):
        with patch("requests.get", side_effect=RuntimeError("boom")):
            self.assertEqual(list(DailymotionSource().search_iter("A", "B")), [])

    def test_empty_query(self):
        self.assertEqual(list(DailymotionSource().search_iter("A", "")), [])


if __name__ == "__main__":
    unittest.main()
