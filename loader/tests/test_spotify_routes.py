"""Spotify HTTP API tests (blueprint in isolation, no DB/network)."""
import unittest
from unittest.mock import patch

from flask import Flask

from loader.web import routes_spotify


class RoutesTestBase(unittest.TestCase):
    def setUp(self):
        app = Flask(__name__)
        app.register_blueprint(routes_spotify.bp)
        self.client = app.test_client()


class TestStatus(RoutesTestBase):
    def test_status_payload(self):
        snapshot = {"configured": True, "account": {"name": "me", "product": "free"},
                    "interval_hours": 6, "max_new_per_run": 50, "sources": []}
        status = {"running": False, "last": None, "last_error": ""}
        with patch.object(routes_spotify.sp_sync, "status_snapshot",
                          return_value=snapshot), \
             patch.dict("sys.modules", {}), \
             patch("loader.web.spotify_watcher.status", return_value=status):
            r = self.client.get("/api/spotify/status")
        self.assertEqual(r.status_code, 200)
        data = r.get_json()
        self.assertTrue(data["configured"])
        self.assertFalse(data["running"])


class TestSync(RoutesTestBase):
    def test_sync_without_cookie(self):
        with patch.object(routes_spotify, "load_dc_cookie", return_value=""):
            r = self.client.post("/api/spotify/sync", json={})
        self.assertEqual(r.status_code, 400)
        self.assertIn("SPOTIFY_DC", r.get_json()["error"])

    def test_sync_already_running(self):
        with patch.object(routes_spotify, "load_dc_cookie", return_value="dc"), \
             patch("loader.web.spotify_watcher.start_async", return_value=False):
            r = self.client.post("/api/spotify/sync", json={})
        self.assertEqual(r.status_code, 409)

    def test_sync_starts(self):
        with patch.object(routes_spotify, "load_dc_cookie", return_value="dc"), \
             patch("loader.web.spotify_watcher.start_async", return_value=True):
            r = self.client.post("/api/spotify/sync", json={"limit": 5})
        self.assertEqual(r.status_code, 200)
        self.assertTrue(r.get_json()["started"])


class TestSources(RoutesTestBase):
    def test_add_bad_url(self):
        r = self.client.post("/api/spotify/sources", json={"url": "nope"})
        self.assertEqual(r.status_code, 400)

    def test_add_playlist_fetches_name(self):
        class FakeClient:
            def playlist_name(self, pid):
                return "My List"

        with patch.object(routes_spotify, "_client", return_value=FakeClient()), \
             patch.object(routes_spotify.sp_sync, "add_source",
                          return_value={"id": 1, "kind": "playlist",
                                        "ext_id": "abc", "name": "My List"}) as add:
            r = self.client.post("/api/spotify/sources",
                                 json={"url": "https://open.spotify.com/playlist/abc?si=x"})
        self.assertEqual(r.status_code, 200)
        add.assert_called_once_with("playlist", "abc", "My List")

    def test_add_liked(self):
        with patch.object(routes_spotify.sp_sync, "add_source",
                          return_value={"id": 2, "kind": "liked",
                                        "ext_id": "liked", "name": "Liked Songs"}) as add:
            r = self.client.post("/api/spotify/sources", json={"url": "liked"})
        self.assertEqual(r.status_code, 200)
        add.assert_called_once_with("liked", "liked", "Liked Songs")

    def test_update_missing(self):
        with patch.object(routes_spotify.sp_sync, "set_enabled", return_value=False):
            r = self.client.patch("/api/spotify/sources/99", json={"enabled": False})
        self.assertEqual(r.status_code, 404)

    def test_delete_missing(self):
        with patch.object(routes_spotify.sp_sync, "remove_source", return_value=False):
            r = self.client.delete("/api/spotify/sources/99")
        self.assertEqual(r.status_code, 404)


class TestCheck(RoutesTestBase):
    def test_check_without_cookie(self):
        with patch.object(routes_spotify, "load_dc_cookie", return_value=""):
            r = self.client.post("/api/spotify/check")
        self.assertEqual(r.status_code, 400)

    def test_check_success(self):
        class FakeClient:
            def me(self):
                return {"id": "1", "name": "Me", "product": "free"}

            def counts(self):
                return {"liked": 10, "playlists": 2}

        with patch.object(routes_spotify, "load_dc_cookie", return_value="dc"), \
             patch.object(routes_spotify, "_client", return_value=FakeClient()), \
             patch.object(routes_spotify.db, "set_setting") as set_setting:
            r = self.client.post("/api/spotify/check")
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.get_json()["counts"], {"liked": 10, "playlists": 2})
        set_setting.assert_called_once_with("spotify_account", "Me|free")


if __name__ == "__main__":
    unittest.main()
