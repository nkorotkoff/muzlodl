"""YouTube Music (InnerTube) parser and candidate tests (no network)."""
import unittest
from unittest.mock import patch

from loader.sources.ytmusic import (
    YouTubeMusicSource,
    _run_text,
    parse_search_response,
)


def _item(title, artist, vid, atv=True, extra_cols=()):
    cols = [
        {"musicResponsiveListItemFlexColumnRenderer": {
            "text": {"runs": [{"text": title}]}}},
        {"musicResponsiveListItemFlexColumnRenderer": {
            "text": {"runs": [{"text": artist}, {"text": " • "},
                              {"text": "Ghost Stories"}, {"text": " • "},
                              {"text": "4:45"}]}}},
    ]
    for col in extra_cols:
        cols.append(col)
    return {
        "musicResponsiveListItemRenderer": {
            "flexColumns": cols,
            "overlay": {"musicItemThumbnailOverlayRenderer": {
                "content": {"musicPlayButtonRenderer": {
                    "playNavigationEndpoint": {"watchEndpoint": {
                        "videoId": vid,
                        "watchEndpointMusicSupportedConfigs": {
                            "watchEndpointMusicConfig": {
                                "musicVideoType": ("MUSIC_VIDEO_TYPE_ATV" if atv
                                                   else "MUSIC_VIDEO_TYPE_OMV")
                            }
                        },
                    }},
                }},
            }},
        }
    }


class TestParse(unittest.TestCase):
    def test_artist_column_stops_at_bullet(self):
        col = _item("Magic", "Coldplay", "abc")["musicResponsiveListItemRenderer"]["flexColumns"][1]
        self.assertEqual(_run_text(col), "Coldplay")

    def test_parse_extracts_fields(self):
        data = {"contents": [_item("Magic", "Coldplay", "vid1", atv=True),
                             _item("Magic (Live)", "Coldplay", "vid2", atv=False)]}
        out = parse_search_response(data)
        self.assertEqual(len(out), 2)
        self.assertEqual(out[0], {"video_id": "vid1", "title": "Magic",
                                  "artist": "Coldplay", "art_track": True})
        self.assertFalse(out[1]["art_track"])

    def test_missing_video_id_skipped(self):
        data = {"contents": [_item("Magic", "Coldplay", "")]}
        self.assertEqual(parse_search_response(data), [])

    def test_garbage_does_not_raise(self):
        self.assertEqual(parse_search_response({}), [])
        self.assertEqual(parse_search_response({"contents": [None, 1, "x"]}), [])


class TestCandidates(unittest.TestCase):
    def setUp(self):
        YouTubeMusicSource._SEARCH_MIN_INTERVAL = 0

    def _source_with(self, results):
        src = YouTubeMusicSource()
        src._search = lambda query: results
        return src

    def test_prefers_art_track_and_filters_live(self):
        results = [
            {"video_id": "live", "title": "Magic (Live)", "artist": "Coldplay",
             "art_track": False},
            {"video_id": "cover", "title": "Magic", "artist": "Some Cover Band",
             "art_track": False},
            {"video_id": "atv", "title": "Magic", "artist": "Coldplay",
             "art_track": True},
        ]
        src = self._source_with(results)
        cands = list(src.search_iter("Coldplay", "Magic"))
        self.assertEqual(cands[0].extra["id"], "atv")
        self.assertTrue(cands[0].extra["art_track"])
        self.assertEqual(cands[0].url, "https://www.youtube.com/watch?v=atv")
        self.assertNotIn("live", [c.extra["id"] for c in cands])

    def test_empty_search_yields_nothing(self):
        src = self._source_with([])
        self.assertEqual(list(src.search_iter("A", "B")), [])

    def test_search_error_yields_nothing(self):
        src = YouTubeMusicSource()
        src._search = lambda q: (_ for _ in ()).throw(RuntimeError("boom"))
        self.assertEqual(list(src.search_iter("A", "B")), [])

    def test_raw_artist_is_performing_artist(self):
        results = [{"video_id": "v", "title": "Magic", "artist": "Coldplay",
                    "art_track": True}]
        src = self._source_with(results)
        cand = list(src.search_iter("Coldplay", "Magic"))[0]
        self.assertEqual(cand.extra["raw_artist"], "Coldplay")


if __name__ == "__main__":
    unittest.main()
