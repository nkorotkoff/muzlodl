"""Spotify diff/enqueue tests with an in-memory SQLite database."""
import sqlite3
import unittest
from datetime import datetime, timedelta, timezone
from unittest.mock import patch

from loader.spotify import sync as sp_sync
from loader.spotify.client import Track
from loader.web import dbconn

SCHEMA = """
CREATE TABLE spotify_sources (
  id INTEGER PRIMARY KEY AUTOINCREMENT, kind TEXT, ext_id TEXT, name TEXT,
  enabled INTEGER DEFAULT 1, last_sync TEXT DEFAULT '', last_error TEXT DEFAULT '',
  UNIQUE(kind, ext_id));
CREATE TABLE spotify_items (
  source_id INTEGER, track_key TEXT, spotify_id TEXT, artist TEXT, title TEXT,
  album TEXT, status TEXT DEFAULT 'new', first_seen TEXT, last_seen TEXT,
  PRIMARY KEY (source_id, track_key));
CREATE TABLE tracks (
  id INTEGER PRIMARY KEY AUTOINCREMENT, artist TEXT, title TEXT,
  status TEXT, file_path TEXT);
CREATE TABLE settings (key TEXT PRIMARY KEY, value TEXT);
"""


class FakeClient:
    def __init__(self, tracks):
        self.tracks = tracks

    def source_tracks(self, kind, ext_id):
        return list(self.tracks)


class SyncTestBase(unittest.TestCase):
    def setUp(self):
        self.conn = sqlite3.connect(":memory:")
        self.conn.row_factory = sqlite3.Row
        self.conn.executescript(SCHEMA)
        self._old = getattr(dbconn._local, "conn", None)
        dbconn._local.conn = self.conn

    def tearDown(self):
        self.conn.close()
        dbconn._local.conn = self._old

    def add_source(self, kind="playlist", ext_id="pl1", name="Test"):
        return sp_sync.add_source(kind, ext_id, name)


class TestKeys(unittest.TestCase):
    def test_norm_insensitive(self):
        self.assertEqual(sp_sync.track_key("Coldplay", "Magic"),
                         sp_sync.track_key("coldplay", "magic"))

    def test_feat_and_parens(self):
        self.assertEqual(sp_sync.track_key("A", "Song (feat. B)"),
                         sp_sync.track_key("A", "Song"))

    def test_different_tracks(self):
        self.assertNotEqual(sp_sync.track_key("A", "Song"),
                            sp_sync.track_key("A", "Song 2"))


class TestPlanNew(unittest.TestCase):
    def test_filters_library_and_seen(self):
        tracks = [
            Track("1", "A", "In Library"),
            Track("2", "A", "Enqueued"),
            Track("3", "A", "New One"),
            Track("4", "A", "New One"),  # duplicate title
            Track("5", "A", "Present"),
        ]
        library = {sp_sync.track_key("A", "In Library")}
        seen = {
            sp_sync.track_key("A", "Enqueued"): "enqueued",
            sp_sync.track_key("A", "Present"): "present",
        }
        out = sp_sync.plan_new(tracks, library, seen, limit=10)
        self.assertEqual([t.title for t in out], ["New One"])

    def test_limit(self):
        tracks = [Track(str(i), "A", f"S{i}") for i in range(10)]
        self.assertEqual(len(sp_sync.plan_new(tracks, set(), {}, limit=3)), 3)

    def test_failed_is_retried(self):
        tracks = [Track("1", "A", "S")]
        seen = {sp_sync.track_key("A", "S"): "failed"}
        self.assertEqual(len(sp_sync.plan_new(tracks, set(), seen, 10)), 1)


class TestSyncSource(SyncTestBase):
    def test_enqueues_only_missing(self):
        src = self.add_source()
        self.conn.execute(
            "INSERT INTO tracks (artist, title, status, file_path) VALUES (?,?,?,?)",
            ("A", "Have", "ok", "A/x.opus"),
        )
        self.conn.commit()
        client = FakeClient([Track("1", "A", "Have"), Track("2", "A", "Need")])
        with patch("loader.web.routes_download.start_download_job",
                   return_value=("job1", 1, 1)) as start:
            res = sp_sync.sync_source(src, client, limit=10)
        self.assertEqual(res["found"], 2)
        self.assertEqual(res["new"], 1)
        self.assertEqual(res["enqueued"], 1)
        payload = start.call_args.args[0]
        self.assertEqual(payload, [{"artist": "A", "title": "Need", "album": ""}])
        rows = {r["track_key"]: r["status"] for r in self.conn.execute(
            "SELECT track_key, status FROM spotify_items")}
        self.assertEqual(rows[sp_sync.track_key("A", "Need")], "enqueued")
        self.assertEqual(rows[sp_sync.track_key("A", "Have")], "new")

    def test_second_run_is_idempotent(self):
        src = self.add_source()
        client = FakeClient([Track("1", "A", "Need")])
        with patch("loader.web.routes_download.start_download_job",
                   return_value=("job1", 1, 1)) as start:
            sp_sync.sync_source(src, client, limit=10)
            res2 = sp_sync.sync_source(src, client, limit=10)
        self.assertEqual(res2["new"], 0)
        self.assertEqual(start.call_count, 1)

    def test_dry_run_writes_nothing(self):
        src = self.add_source()
        client = FakeClient([Track("1", "A", "Need")])
        with patch("loader.web.routes_download.start_download_job") as start:
            res = sp_sync.sync_source(src, client, limit=10, dry_run=True)
        self.assertEqual(res["new"], 1)
        start.assert_not_called()
        self.assertEqual(self.conn.execute(
            "SELECT COUNT(*) FROM spotify_items").fetchone()[0], 0)

    def test_limit_applies(self):
        src = self.add_source()
        client = FakeClient([Track(str(i), "A", f"S{i}") for i in range(5)])
        with patch("loader.web.routes_download.start_download_job",
                   return_value=("job", 1, 2)) as start:
            res = sp_sync.sync_source(src, client, limit=2)
        self.assertEqual(res["new"], 2)
        self.assertEqual(len(start.call_args.args[0]), 2)


class TestReconcile(SyncTestBase):
    def _item(self, src_id, artist, title, status, age_hours=0):
        ts = (datetime.now(timezone.utc) - timedelta(hours=age_hours)).isoformat()
        self.conn.execute(
            "INSERT INTO spotify_items (source_id, track_key, artist, title, status,"
            " first_seen, last_seen) VALUES (?,?,?,?,?,?,?)",
            (src_id, sp_sync.track_key(artist, title), artist, title, status, ts, ts),
        )
        self.conn.commit()

    def test_present_and_stale_failed(self):
        src = self.add_source()
        self._item(src["id"], "A", "Done", "enqueued")
        self._item(src["id"], "A", "Stuck", "enqueued", age_hours=7)
        self._item(src["id"], "A", "Fresh", "enqueued", age_hours=1)
        self.conn.execute(
            "INSERT INTO tracks (artist, title, status, file_path) VALUES (?,?,?,?)",
            ("A", "Done", "ok", "A/done.opus"),
        )
        self.conn.commit()
        rec = sp_sync.reconcile()
        self.assertEqual(rec, {"present": 1, "failed": 1})
        rows = {r["title"]: r["status"] for r in self.conn.execute(
            "SELECT title, status FROM spotify_items")}
        self.assertEqual(rows, {"Done": "present", "Stuck": "failed",
                                "Fresh": "enqueued"})


class TestSourceCrud(SyncTestBase):
    def test_add_is_idempotent(self):
        a = self.add_source()
        b = self.add_source(name="Renamed")
        self.assertEqual(a["id"], b["id"])
        self.assertEqual(b["name"], "Renamed")

    def test_remove_deletes_items(self):
        src = self.add_source()
        self.conn.execute(
            "INSERT INTO spotify_items (source_id, track_key) VALUES (?,?)",
            (src["id"], "a|b"),
        )
        self.conn.commit()
        self.assertTrue(sp_sync.remove_source(int(src["id"])))
        self.assertEqual(self.conn.execute(
            "SELECT COUNT(*) FROM spotify_items").fetchone()[0], 0)

    def test_toggle(self):
        src = self.add_source()
        self.assertTrue(sp_sync.set_enabled(int(src["id"]), False))
        self.assertFalse(sp_sync.get_sources(only_enabled=True))


class TestStatusSnapshot(SyncTestBase):
    def test_autosync_toggle(self):
        with patch("loader.spotify.sync.load_dc_cookie", return_value=""):
            snap = sp_sync.status_snapshot()
        self.assertTrue(snap["autosync"])
        self.assertEqual(snap["interval_hours"], 6)
        self.assertEqual(snap["max_new_per_run"], 50)

        self.conn.execute(
            "INSERT OR REPLACE INTO settings (key, value) VALUES ('spotify_autosync', 'off')"
        )
        self.conn.commit()
        with patch("loader.spotify.sync.load_dc_cookie", return_value=""):
            snap = sp_sync.status_snapshot()
        self.assertFalse(snap["autosync"])

    def test_sources_and_counts_in_snapshot(self):
        src = self.add_source()
        self.conn.execute(
            "INSERT INTO spotify_items (source_id, track_key, status) VALUES (?,?,?)",
            (src["id"], "a|b", "enqueued"),
        )
        self.conn.commit()
        with patch("loader.spotify.sync.load_dc_cookie", return_value="dc"):
            snap = sp_sync.status_snapshot()
        self.assertTrue(snap["configured"])
        self.assertEqual(len(snap["sources"]), 1)
        self.assertEqual(snap["sources"][0]["counts"]["enqueued"], 1)


if __name__ == "__main__":
    unittest.main()
