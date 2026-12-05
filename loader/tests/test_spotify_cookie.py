"""sp_dc cookie storage (env file) + API routes."""
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from flask import Flask

from loader.spotify.client import clear_dc_cookie, load_dc_cookie, save_dc_cookie
from loader.spotify.client import SpotifyError
from loader.web import routes_spotify


class TestCookieFile(unittest.TestCase):
    def test_save_load_clear(self):
        with tempfile.TemporaryDirectory() as d, \
             patch.dict(os.environ, {"SPOTIFY_DC": ""}):
            p = Path(d) / "env"
            save_dc_cookie("AQAcookievalue", p)
            self.assertEqual(load_dc_cookie(p), "AQAcookievalue")
            self.assertEqual(p.stat().st_mode & 0o777, 0o600)
            self.assertTrue(clear_dc_cookie(p))
            self.assertEqual(load_dc_cookie(p), "")
            self.assertFalse(clear_dc_cookie(p))

    def test_file_wins_over_environment(self):
        with tempfile.TemporaryDirectory() as d, \
             patch.dict(os.environ, {"SPOTIFY_DC": "from-env"}):
            p = Path(d) / "env"
            self.assertEqual(load_dc_cookie(p), "from-env")
            save_dc_cookie("from-file", p)
            self.assertEqual(load_dc_cookie(p), "from-file")

    def test_save_preserves_other_keys(self):
        with tempfile.TemporaryDirectory() as d:
            p = Path(d) / "env"
            p.write_text("FOO=bar\nSPOTIFY_DC=old\nBAZ=qux\n", encoding="utf-8")
            save_dc_cookie("new", p)
            text = p.read_text(encoding="utf-8")
            self.assertIn("FOO=bar", text)
            self.assertIn("BAZ=qux", text)
            self.assertIn("SPOTIFY_DC=new", text)
            self.assertNotIn("SPOTIFY_DC=old", text)

    def test_clear_keeps_other_keys(self):
        with tempfile.TemporaryDirectory() as d:
            p = Path(d) / "env"
            p.write_text("FOO=bar\nSPOTIFY_DC=x\n", encoding="utf-8")
            self.assertTrue(clear_dc_cookie(p))
            self.assertEqual(p.read_text(encoding="utf-8").strip(), "FOO=bar")


class TestCookieRoutes(unittest.TestCase):
    def setUp(self):
        app = Flask(__name__)
        app.register_blueprint(routes_spotify.bp)
        self.client = app.test_client()

    def test_short_cookie_rejected(self):
        r = self.client.post("/api/spotify/cookie", json={"cookie": "short"})
        self.assertEqual(r.status_code, 400)

    def test_empty_cookie_rejected(self):
        r = self.client.post("/api/spotify/cookie", json={})
        self.assertEqual(r.status_code, 400)

    def test_save_and_verify(self):
        class FakeClient:
            def me(self):
                return {"id": "1", "name": "Me", "product": "free"}

        long_cookie = "A" * 60
        with patch.object(routes_spotify, "save_dc_cookie",
                          return_value=Path("/tmp/env")) as save, \
             patch.object(routes_spotify, "SpotifyClient", return_value=FakeClient()), \
             patch.object(routes_spotify.db, "set_setting") as set_setting:
            r = self.client.post("/api/spotify/cookie", json={"cookie": long_cookie})
        self.assertEqual(r.status_code, 200)
        data = r.get_json()
        self.assertTrue(data["verified"])
        self.assertEqual(data["account"]["name"], "Me")
        save.assert_called_once_with(long_cookie)
        set_setting.assert_called_once_with("spotify_account", "Me|free")

    def test_save_unverified_still_persists(self):
        long_cookie = "A" * 60
        with patch.object(routes_spotify, "save_dc_cookie",
                          return_value=Path("/tmp/env")), \
             patch.object(routes_spotify, "SpotifyClient",
                          side_effect=SpotifyError("cookie rejected")), \
             patch.object(routes_spotify.db, "set_setting"):
            r = self.client.post("/api/spotify/cookie", json={"cookie": long_cookie})
        self.assertEqual(r.status_code, 200)
        data = r.get_json()
        self.assertTrue(data["ok"])
        self.assertFalse(data["verified"])
        self.assertIn("cookie rejected", data["error"])

    def test_delete_cookie(self):
        with patch.object(routes_spotify, "clear_dc_cookie", return_value=True), \
             patch.object(routes_spotify.db, "set_setting") as set_setting:
            r = self.client.delete("/api/spotify/cookie")
        self.assertEqual(r.status_code, 200)
        self.assertTrue(r.get_json()["removed"])
        set_setting.assert_called_once_with("spotify_account", "")


if __name__ == "__main__":
    unittest.main()
