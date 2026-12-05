"""Tests for the source layer: scoring + MusicBrainz enrichment."""
import sys
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from loader.sources.base import score_match
from loader.sources.musicbrainz import MusicBrainzEnricher


class TestMusicBrainzEnricher(unittest.TestCase):
    def test_enrich_fills_metadata(self):
        enricher = MusicBrainzEnricher()
        enricher._throttle = lambda: None

        mb_response = MagicMock(status_code=200)
        mb_response.json.return_value = {
            "recordings": [{
                "title": "Canonical Title",
                "artist-credit": [{"name": "Canonical Artist"}],
                "releases": [{
                    "id": "rel-123",
                    "title": "Canonical Album",
                    "date": "1995-03-15",
                }],
            }]
        }
        with patch.object(enricher.session, "get", return_value=mb_response):
            result = enricher.enrich("Some Artist", "Some Title")
        self.assertIsNotNone(result)
        self.assertEqual(result["artist"], "Canonical Artist")
        self.assertEqual(result["title"], "Canonical Title")
        self.assertEqual(result["album"], "Canonical Album")
        self.assertEqual(result["year"], "1995")

    def test_enrich_handles_no_results(self):
        enricher = MusicBrainzEnricher()
        enricher._throttle = lambda: None
        mb_response = MagicMock(status_code=200)
        mb_response.json.return_value = {"recordings": []}
        with patch.object(enricher.session, "get", return_value=mb_response):
            self.assertIsNone(enricher.enrich("Nobody", "Nothing"))


class TestScoreMatch(unittest.TestCase):
    def test_exact_match(self):
        self.assertEqual(score_match("Artist", "Title", "Artist", "Title"), 1.0)

    def test_wrong_title_low_score(self):
        # Same artist, different song -> should not pass a strict threshold
        s = score_match("Artist", "Yesterday", "Artist", "Let It Be")
        self.assertLess(s, 0.5)

    def test_substring_title_penalized(self):
        s = score_match("Artist", "Time", "Artist", "Time After Time")
        self.assertLess(s, 0.7)


if __name__ == "__main__":
    unittest.main()
