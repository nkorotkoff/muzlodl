"""Persisted-query hash resolution: cache, cooldown, bundled fallback."""
import json
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import MagicMock

from loader.spotify.client import KNOWN_HASHES, SpotifyClient


def _client(tmp: Path) -> SpotifyClient:
    return SpotifyClient("dc", session=MagicMock(), cache_path=tmp / "secrets.json")


def _fail(op):
    raise RuntimeError("open.spotify.com unreachable")


class TestHashResolution(unittest.TestCase):
    def test_fallback_hash_persisted_and_cooldown_blocks_retry(self):
        with tempfile.TemporaryDirectory() as d:
            tmp = Path(d)
            c = _client(tmp)
            calls = []

            def discover(op):
                calls.append(op)
                raise RuntimeError("offline")

            c._discover_hash = discover
            first = c._query_hash("fetchLibraryTracks")
            second = c._query_hash("fetchLibraryTracks")
            saved = json.loads((tmp / "hashes.json").read_text())
        self.assertEqual(first, KNOWN_HASHES["fetchLibraryTracks"])
        self.assertEqual(second, first)
        # The cooldown must stop a second slow discovery attempt.
        self.assertEqual(len(calls), 1)
        self.assertEqual(saved["fetchLibraryTracks"]["hash"], first)

    def test_fresh_cache_skips_discovery(self):
        with tempfile.TemporaryDirectory() as d:
            tmp = Path(d)
            (tmp / "hashes.json").write_text(json.dumps({
                "libraryV3": {"hash": "a" * 64, "ts": time.time()},
            }))
            c = _client(tmp)
            c._discover_hash = lambda op: (_ for _ in ()).throw(
                AssertionError("discovery must not run"))
            self.assertEqual(c._query_hash("libraryV3"), "a" * 64)

    def test_stale_cache_is_refreshed(self):
        with tempfile.TemporaryDirectory() as d:
            tmp = Path(d)
            (tmp / "hashes.json").write_text(json.dumps({
                "libraryV3": {"hash": "b" * 64, "ts": time.time() - 30 * 24 * 3600},
            }))
            c = _client(tmp)
            c._discover_hash = lambda op: "c" * 64
            self.assertEqual(c._query_hash("libraryV3"), "c" * 64)

    def test_unknown_operation_without_fallback_raises(self):
        from loader.spotify.client import SpotifyError

        with tempfile.TemporaryDirectory() as d:
            c = _client(Path(d))
            c._discover_hash = _fail
            with self.assertRaises(SpotifyError):
                c._query_hash("noSuchOperation")


if __name__ == "__main__":
    unittest.main()
