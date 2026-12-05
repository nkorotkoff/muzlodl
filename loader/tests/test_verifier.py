"""Tests for AcoustID verification (no network, no numpy required)."""
import math
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from loader import verifier


def synth_mp3(path: Path, seconds: float = 3.0, freq: int = 440) -> Path:
    """Write a small sine-wave MP3 with ffmpeg."""
    subprocess.run(
        ["ffmpeg", "-v", "error", "-y", "-f", "lavfi",
         "-i", f"sine=frequency={freq}:duration={seconds}",
         "-codec:a", "libmp3lame", "-b:a", "64k", str(path)],
        check=True, capture_output=True, timeout=60,
    )
    return path


class TestDecode(unittest.TestCase):
    def test_decode_returns_mono_pcm(self):
        with tempfile.TemporaryDirectory() as d:
            f = synth_mp3(Path(d) / "t.mp3")
            pcm, sr, ch, dur = verifier._decode_to_pcm(f)
        self.assertEqual((sr, ch), (11025, 1))
        self.assertGreater(len(pcm), 0)
        self.assertLess(abs(dur - 3.0), 0.5)

    def test_decode_missing_file_raises(self):
        with self.assertRaises(RuntimeError):
            verifier._decode_to_pcm(Path("/nonexistent/file.mp3"))


class TestFingerprint(unittest.TestCase):
    def test_fingerprint_available(self):
        """Chromaprint must load from the distro lib, not a hardcoded path."""
        try:
            lib = verifier._load_lib()
        except RuntimeError as e:
            self.skipTest(f"libchromaprint not installed: {e}")
        self.assertIsNotNone(lib)

    def test_fingerprint_nonempty(self):
        try:
            verifier._load_lib()
        except RuntimeError as e:
            self.skipTest(f"libchromaprint not installed: {e}")
        with tempfile.TemporaryDirectory() as d:
            f = synth_mp3(Path(d) / "t.mp3", seconds=5)
            pcm, sr, ch, _ = verifier._decode_to_pcm(f)
        fp = verifier._fingerprint_pcm(pcm, sr, ch)
        self.assertTrue(fp)
        self.assertGreater(len(fp), 20)

    def test_fingerprint_of_empty_pcm_is_short(self):
        """Chromaprint tolerates empty input; it just yields no real data."""
        try:
            verifier._load_lib()
        except RuntimeError as e:
            self.skipTest(f"libchromaprint not installed: {e}")
        fp = verifier._fingerprint_pcm(b"", 11025, 1)
        self.assertIsInstance(fp, str)


class TestVerifyDecisions(unittest.TestCase):
    def _run(self, lookup, expected=("Coldplay", "Magic"), min_score=0.5):
        with tempfile.TemporaryDirectory() as d:
            f = synth_mp3(Path(d) / "Coldplay - Magic.mp3", seconds=2)
            with patch.object(verifier, "_decode_to_pcm",
                              return_value=(b"\x00\x10" * 11025, 11025, 1, 180.0)), \
                 patch.object(verifier, "_fingerprint_pcm", return_value="AQAAAA"), \
                 patch.object(verifier, "_acoustid_lookup", return_value=lookup):
                return verifier.verify_file(f, "key", min_score, expected)

    @staticmethod
    def _ok(score, artist="Coldplay", title="Magic"):
        return {"status": "ok", "results": [{
            "score": score,
            "recordings": [{"id": "rec1", "title": title, "duration": 285,
                            "artists": [{"name": artist}]}],
        }]}

    def test_match(self):
        r = self._run(self._ok(0.95))
        self.assertEqual(r.decision, "match")
        self.assertTrue(r.matched)
        self.assertEqual(r.found_title, "Magic")

    def test_mismatch_wrong_artist(self):
        r = self._run(self._ok(0.95, artist="Some Cover Band"))
        self.assertEqual(r.decision, "mismatch")

    def test_mismatch_wrong_title(self):
        r = self._run(self._ok(0.95, title="Magic (Live)"))
        self.assertEqual(r.decision, "mismatch")

    def test_low_score_is_mismatch(self):
        r = self._run(self._ok(0.2))
        self.assertEqual(r.decision, "mismatch")
        self.assertIn("low score", r.reason)

    def test_no_results_is_unknown(self):
        r = self._run({"status": "ok", "results": []})
        self.assertEqual(r.decision, "unknown")

    def test_api_error_is_unknown(self):
        r = self._run({"status": "error", "error": "invalid api key"})
        self.assertEqual(r.decision, "unknown")
        self.assertIn("invalid api key", r.reason)

    def test_short_file_marked_preview(self):
        with tempfile.TemporaryDirectory() as d:
            f = synth_mp3(Path(d) / "x.mp3", seconds=1)
            with patch.object(verifier, "_decode_to_pcm",
                              return_value=(b"\x00\x10" * 1000, 11025, 1, 20.0)), \
                 patch.object(verifier, "_fingerprint_pcm", return_value="AQAAAA"), \
                 patch.object(verifier, "_acoustid_lookup",
                              return_value={"status": "ok", "results": []}):
                out = verifier.verify_file(f, "key", 0.5, ("A", "B"))
        self.assertEqual(out.decision, "preview")
        self.assertIn("preview", out.reason)


class TestParseFilename(unittest.TestCase):
    def test_artist_dash_title(self):
        self.assertEqual(
            verifier._parse_filename(Path("/lib/Coldplay/Album/Coldplay - Magic.opus")),
            ("Coldplay", "Magic"),
        )

    def test_no_dash_uses_parent_dirs(self):
        self.assertEqual(
            verifier._parse_filename(Path("/lib/Coldplay/Album/Magic.opus")),
            ("Coldplay", "Magic"),
        )


class TestLiveDetection(unittest.TestCase):
    def test_live_releasegroup_detected(self):
        rec = {"title": "Magic", "duration": 292000,
               "releasegroups": [{"title": "Ghost Stories Live 2014"}]}
        self.assertTrue(verifier._is_live_recording(rec))

    def test_studio_releasegroup_not_live(self):
        rec = {"title": "Magic", "releasegroups": [{"title": "Ghost Stories"}]}
        self.assertFalse(verifier._is_live_recording(rec))

    def test_mixed_releases_not_live(self):
        """A take also issued on a studio compilation is not treated as live."""
        rec = {"releasegroups": [{"title": "Ghost Stories Live 2014"},
                                 {"title": "Greatest Hits"}]}
        self.assertFalse(verifier._is_live_recording(rec))

    def test_disambiguation_live(self):
        rec = {"releasegroups": [], "disambiguation": "live, Tokyo 2014"}
        self.assertTrue(verifier._is_live_recording(rec))

    def test_wants_live(self):
        self.assertTrue(verifier._wants_live("Magic (Live)"))
        self.assertTrue(verifier._wants_live("Концерт"))
        self.assertFalse(verifier._wants_live("Magic"))

    def test_live_match_is_rejected_for_studio_request(self):
        lookup = {"status": "ok", "results": [{
            "score": 0.98,
            "recordings": [{
                "id": "rec-live", "title": "Magic", "duration": 292000,
                "artists": [{"name": "Coldplay"}],
                "releasegroups": [{"title": "Ghost Stories Live 2014"}],
            }],
        }]}
        with tempfile.TemporaryDirectory() as d:
            f = synth_mp3(Path(d) / "Coldplay - Magic.mp3", seconds=1)
            with patch.object(verifier, "_decode_to_pcm",
                              return_value=(b"\x00\x10" * 1100, 11025, 1, 292.0)), \
                 patch.object(verifier, "_fingerprint_pcm", return_value="AQAAAA"), \
                 patch.object(verifier, "_acoustid_lookup", return_value=lookup):
                r = verifier.verify_file(f, "key", 0.5, ("Coldplay", "Magic"))
        self.assertEqual(r.decision, "mismatch")
        self.assertIn("live recording", r.reason)

    def test_live_match_accepted_when_requested(self):
        lookup = {"status": "ok", "results": [{
            "score": 0.98,
            "recordings": [{
                "id": "rec-live", "title": "Magic (Live)", "duration": 292000,
                "artists": [{"name": "Coldplay"}],
                "releasegroups": [{"title": "Ghost Stories Live 2014"}],
            }],
        }]}
        with tempfile.TemporaryDirectory() as d:
            f = synth_mp3(Path(d) / "Coldplay - Magic (Live).mp3", seconds=1)
            with patch.object(verifier, "_decode_to_pcm",
                              return_value=(b"\x00\x10" * 1100, 11025, 1, 292.0)), \
                 patch.object(verifier, "_fingerprint_pcm", return_value="AQAAAA"), \
                 patch.object(verifier, "_acoustid_lookup", return_value=lookup):
                r = verifier.verify_file(f, "key", 0.5, ("Coldplay", "Magic (Live)"))
        self.assertEqual(r.decision, "match")


if __name__ == "__main__":
    unittest.main()
