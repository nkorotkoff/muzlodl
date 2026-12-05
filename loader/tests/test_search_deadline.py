"""Search endpoint: hard deadline across sources + repeat-query cache."""
import json
import threading
import time
import unittest
from unittest.mock import patch

from flask import Flask

from loader.sources.base import TrackInfo
from loader.web import routes_search


class FakeSource:
    def __init__(self, name, tracks, delay=0.0, gate=None):
        self.name = name
        self.tracks = tracks
        self.delay = delay
        self.gate = gate
        self.calls = 0

    def search_iter(self, artist, title, album=""):
        self.calls += 1
        if self.gate is not None:
            self.gate.wait(5)
        if self.delay:
            time.sleep(self.delay)
        yield from self.tracks


def _track(title="Династия", artist="Династия"):
    return TrackInfo(source="fast", url="https://example.test/1", artist=artist,
                     title=title, match_score=0.9)


class SearchEndpointTest(unittest.TestCase):
    def setUp(self):
        self.app = Flask(__name__)
        self.app.register_blueprint(routes_search.bp)
        self.client = self.app.test_client()
        routes_search._search_cache.clear()
        self.gate = threading.Event()

    def tearDown(self):
        self.gate.set()
        routes_search._search_cache.clear()

    def _get(self, sources, q="Династия", deadline=0.3):
        with patch("loader.sources.registry.default_sources", return_value=sources), \
             patch.object(routes_search.db, "get_all_settings", return_value={}), \
             patch.object(routes_search, "SEARCH_DEADLINE", deadline):
            return self.client.get(f"/api/search?q={q}")

    def test_slow_source_does_not_block_response(self):
        fast = FakeSource("fast", [_track()])
        slow = FakeSource("slow", [_track()], gate=self.gate)
        t0 = time.time()
        r = self._get([fast, slow], deadline=0.3)
        elapsed = time.time() - t0
        self.assertEqual(r.status_code, 200)
        data = r.get_json()
        self.assertLess(elapsed, 1.5)
        self.assertEqual([x["source"] for x in data["results"]], ["fast"])
        self.assertEqual(data["sources_searched"], 1)

    def test_repeat_query_is_cached(self):
        fast = FakeSource("fast", [_track()])
        self._get([fast], deadline=2.0)
        self._get([fast], deadline=2.0)
        self.assertEqual(fast.calls, 1)

    def test_parallel_sources_all_returned(self):
        a = FakeSource("a", [_track(title="A")])
        b = FakeSource("b", [_track(title="B")])
        r = self._get([a, b], deadline=2.0, q="Coldplay")
        data = r.get_json()
        self.assertEqual(len(data["results"]), 2)
        self.assertEqual(data["sources_searched"], 2)

    def test_empty_query_400(self):
        r = self.client.get("/api/search?q=")
        self.assertEqual(r.status_code, 400)


if __name__ == "__main__":
    unittest.main()
