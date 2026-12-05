"""Doctor retry behavior + default source chain tests."""
import unittest
from unittest.mock import MagicMock, patch

import requests

from loader import doctor
from loader.config import Config


class TestTimedRetry(unittest.TestCase):
    def _ok(self):
        r = MagicMock()
        r.status_code = 200
        return r

    @patch("loader.doctor.requests")
    def test_retries_after_timeout(self, req):
        req.get.side_effect = [requests.Timeout("stall"), self._ok()]
        code, ms, err = doctor._timed("https://example.test", timeout=1, attempts=2)
        self.assertEqual(code, 200)
        self.assertEqual(err, "")
        self.assertEqual(req.get.call_count, 2)

    @patch("loader.doctor.requests")
    def test_all_attempts_fail(self, req):
        req.get.side_effect = requests.Timeout("stall")
        code, ms, err = doctor._timed("https://example.test", timeout=1, attempts=2)
        self.assertEqual(code, 0)
        self.assertIn("stall", err)
        self.assertEqual(req.get.call_count, 2)

    @patch("loader.doctor.requests")
    def test_single_attempt(self, req):
        req.get.side_effect = requests.Timeout("stall")
        code, _, _ = doctor._timed("https://example.test", attempts=1)
        self.assertEqual(code, 0)
        self.assertEqual(req.get.call_count, 1)

    @patch("loader.doctor.requests")
    def test_http_error_code_returned(self, req):
        r = MagicMock()
        r.status_code = 403
        req.get.return_value = r
        code, _, err = doctor._timed("https://example.test")
        self.assertEqual(code, 403)
        self.assertEqual(err, "")


class TestDefaultChain(unittest.TestCase):
    def test_dead_hosts_are_not_defaults(self):
        chain = Config().enabled_sources
        for dead in ("lightaudio", "mp3party", "sleymp3", "zaycev"):
            self.assertNotIn(dead, chain)
        for alive in ("youtube", "soundcloud"):
            self.assertIn(alive, chain)


if __name__ == "__main__":
    unittest.main()
