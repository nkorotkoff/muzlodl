"""Tests for the Subsonic-compatible API."""
import hashlib
import sys
import tempfile
import unittest
import xml.etree.ElementTree as ET
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

import flask

from loader.web import routes_subsonic as sub


def _app():
    app = flask.Flask(__name__)
    app.register_blueprint(sub.bp)
    return app


def xml_root(data: bytes):
    """Parse a response and strip the Subsonic XML namespace for lookups."""
    root = ET.fromstring(data)
    for el in root.iter():
        if "}" in el.tag:
            el.tag = el.tag.split("}", 1)[1]
    return root


class SubsonicBase(unittest.TestCase):
    """App with credentials configured and a tiny fake library."""

    TRACKS = [
        {"id": 1, "artist": "Aphex Twin", "title": "Xtal", "album": "Selected",
         "file_path": "Aphex Twin/Selected/Xtal.opus", "file_size": 1234,
         "duration": 293.5, "created_at": "2026-01-02T03:04:05+00:00"},
        {"id": 2, "artist": "Aphex Twin", "title": "Tha", "album": "Selected",
         "file_path": "Aphex Twin/Selected/Tha.opus", "file_size": 999,
         "duration": 546.0, "created_at": "2026-01-02T03:04:05+00:00"},
        {"id": 3, "artist": "Boards of Canada", "title": "Roygbiv",
         "album": "Music Has the Right", "file_path": "BoC/MHTR/Roygbiv.mp3",
         "file_size": 555, "duration": 150.0,
         "created_at": "2026-01-03T00:00:00+00:00"},
    ]

    def setUp(self):
        self.app = _app()
        self.app.config["TESTING"] = True
        self.c = self.app.test_client()
        self.settings = {"subsonic_username": "listener",
                         "subsonic_password": "s3cret-pass"}

        def get_setting(key, default=""):
            return self.settings.get(key, default)

        self.patches = [
            patch.object(sub.db, "get_setting", side_effect=get_setting),
            patch.object(sub.db, "set_setting",
                         side_effect=lambda k, v: self.settings.__setitem__(k, v)),
            patch.object(sub, "_library_tracks", return_value=self.TRACKS),
            patch.object(sub.db, "get_track",
                         side_effect=lambda i: next(
                             (t for t in self.TRACKS if t["id"] == i), None)),
            patch.object(sub.db, "record_play"),
            patch.object(sub.db, "recent_plays", return_value=[]),
        ]
        for p in self.patches:
            p.start()
            self.addCleanup(p.stop)

    def get(self, method, **params):
        params.setdefault("u", "listener")
        params.setdefault("p", "s3cret-pass")
        return self.c.get(f"/rest/{method}", query_string=params)


class TestAuth(SubsonicBase):
    def test_ping_ok(self):
        r = self.get("ping")
        self.assertEqual(r.status_code, 200)
        root = xml_root(r.data)
        self.assertEqual(root.get("status"), "ok")
        self.assertEqual(root.tag, "subsonic-response")

    def test_wrong_password_rejected(self):
        r = self.c.get("/rest/ping", query_string={"u": "listener", "p": "nope"})
        root = xml_root(r.data)
        self.assertEqual(root.get("status"), "failed")
        code = root.find("error").get("code")
        self.assertEqual(code, "40")

    def test_wrong_user_rejected(self):
        r = self.c.get("/rest/ping", query_string={"u": "other", "p": "s3cret-pass"})
        self.assertEqual(xml_root(r.data).get("status"), "failed")

    def test_token_auth_accepted(self):
        salt = "abc123"
        token = hashlib.md5(("s3cret-pass" + salt).encode()).hexdigest()
        r = self.c.get("/rest/ping", query_string={
            "u": "listener", "t": token, "s": salt,
        })
        self.assertEqual(xml_root(r.data).get("status"), "ok")

    def test_token_auth_bad_token_rejected(self):
        r = self.c.get("/rest/ping", query_string={
            "u": "listener", "t": "0" * 32, "s": "abc",
        })
        self.assertEqual(xml_root(r.data).get("status"), "failed")

    def test_token_without_salt_rejected(self):
        r = self.c.get("/rest/ping", query_string={"u": "listener", "t": "0" * 32})
        self.assertEqual(xml_root(r.data).get("status"), "failed")

    def test_hex_encoded_password(self):
        hexed = "enc:" + "s3cret-pass".encode().hex()
        r = self.c.get("/rest/ping", query_string={"u": "listener", "p": hexed})
        self.assertEqual(xml_root(r.data).get("status"), "ok")

    def test_unconfigured_password_locks_out(self):
        self.settings.pop("subsonic_password")
        r = self.c.get("/rest/ping", query_string={"u": "listener", "p": "x"})
        self.assertEqual(xml_root(r.data).get("status"), "failed")

    def test_view_suffix_route(self):
        r = self.c.get("/rest/ping.view", query_string={
            "u": "listener", "p": "s3cret-pass"})
        self.assertEqual(xml_root(r.data).get("status"), "ok")


class TestJsonFormat(SubsonicBase):
    def test_json_wrapper(self):
        r = self.get("ping", f="json")
        self.assertEqual(r.mimetype, "application/json")
        data = r.get_json()["subsonic-response"]
        self.assertEqual(data["status"], "ok")
        self.assertEqual(data["version"], sub.API_VERSION)

    def test_json_error_shape(self):
        r = self.c.get("/rest/ping", query_string={"u": "x", "p": "y", "f": "json"})
        body = r.get_json()["subsonic-response"]
        self.assertEqual(body["status"], "failed")
        self.assertEqual(body["error"]["code"], 40)


class TestBrowsing(SubsonicBase):
    def test_get_indexes(self):
        root = xml_root(self.get("getIndexes").data)
        indexes = root.find("indexes")
        self.assertIsNotNone(indexes)
        names = [idx.get("name") for idx in indexes.findall("index")]
        self.assertEqual(names, ["A", "B"])

    def test_get_artists(self):
        root = xml_root(self.get("getArtists").data)
        artists = root.find("artists")
        entries = artists.findall("index/artist")
        self.assertEqual(len(entries), 2)
        self.assertTrue(any(a.get("name") == "Aphex Twin" for a in entries))

    def test_get_album_roundtrip(self):
        album_id = sub._album_id("Aphex Twin", "Selected")
        root = xml_root(self.get("getAlbum", id=album_id).data)
        album = root.find("album")
        self.assertEqual(album.get("name"), "Selected")
        self.assertEqual(album.get("songCount"), "2")
        self.assertEqual(album.get("duration"), "840")
        songs = album.findall("song")
        self.assertEqual(len(songs), 2)
        self.assertEqual(songs[0].get("contentType"), "audio/ogg")

    def test_get_artist_roundtrip(self):
        artist_id = sub._artist_id("Aphex Twin")
        root = xml_root(self.get("getArtist", id=artist_id).data)
        artist = root.find("artist")
        self.assertEqual(artist.get("name"), "Aphex Twin")
        self.assertEqual(artist.get("albumCount"), "1")

    def test_get_song(self):
        root = xml_root(self.get("getSong", id="3").data)
        song = root.find("song")
        self.assertEqual(song.get("title"), "Roygbiv")
        self.assertEqual(song.get("suffix"), "mp3")

    def test_get_song_missing_id_is_error(self):
        root = xml_root(self.get("getSong", id="999").data)
        self.assertEqual(root.get("status"), "failed")

    def test_search3_finds_track(self):
        root = xml_root(self.get("search3", query="xtal").data)
        result = root.find("searchResult3")
        songs = result.findall("song")
        self.assertEqual(len(songs), 1)
        self.assertEqual(songs[0].get("title"), "Xtal")

    def test_search3_empty_query_lists_everything(self):
        """Subtracks pages the whole library this way (500 songs per call)."""
        root = xml_root(self.get("search3", query="", songCount="100").data)
        self.assertEqual(len(root.findall("searchResult3/song")), 3)

    def test_search3_quoted_empty_query_lists_everything(self):
        root = xml_root(self.get("search3", query='""', songCount="1").data)
        self.assertEqual(len(root.findall("searchResult3/song")), 1)

    def test_search3_empty_query_pages_with_offset(self):
        first = xml_root(self.get("search3", query="", songCount="2").data)
        second = xml_root(self.get("search3", query="", songCount="2",
                                 songOffset="2").data)
        titles = [s.get("title") for s in first.findall("searchResult3/song")]
        titles += [s.get("title") for s in second.findall("searchResult3/song")]
        self.assertEqual(sorted(titles), ["Roygbiv", "Tha", "Xtal"])
        self.assertEqual(len(first.findall("searchResult3/song")), 2)
        self.assertEqual(len(second.findall("searchResult3/song")), 1)

    def test_search3_empty_query_has_no_albums(self):
        root = xml_root(self.get("search3", query="", songCount="100").data)
        self.assertEqual(root.findall("searchResult3/album"), [])
        self.assertEqual(root.findall("searchResult3/artist"), [])

    def test_album_list2_alphabetical(self):
        root = xml_root(self.get("getAlbumList2", type="alphabeticalByName").data)
        albums = root.findall("albumList2/album")
        self.assertEqual([a.get("name") for a in albums],
                         ["Music Has the Right", "Selected"])

    def test_random_songs_respects_size(self):
        root = xml_root(self.get("getRandomSongs", size="2").data)
        self.assertLessEqual(len(root.findall("randomSongs/song")), 2)

    def test_scan_status_count(self):
        root = xml_root(self.get("getScanStatus").data)
        self.assertEqual(root.find("scanStatus").get("count"), "3")

    def test_music_folders(self):
        root = xml_root(self.get("getMusicFolders").data)
        self.assertEqual(root.find("musicFolders/musicFolder").get("id"), "1")

    def test_unknown_method(self):
        root = xml_root(self.get("noSuchMethod").data)
        self.assertEqual(root.get("status"), "failed")
        self.assertEqual(root.find("error").get("code"), "70")


class TestMedia(SubsonicBase):
    def test_stream_serves_mp3_content_sniffed(self):
        with tempfile.TemporaryDirectory() as d:
            lib = Path(d)
            f = lib / "BoC" / "MHTR" / "Roygbiv.mp3"
            f.parent.mkdir(parents=True)
            f.write_bytes(b"ID3" + b"\x00" * 100)
            with patch.object(sub, "LIBRARY", str(lib)):
                r = self.get("stream", id="3")
            self.assertEqual(r.status_code, 200)
            self.assertEqual(r.mimetype, "audio/mpeg")

    def test_stream_serves_opus_as_ogg(self):
        with tempfile.TemporaryDirectory() as d:
            lib = Path(d)
            f = lib / "Aphex Twin" / "Selected" / "Xtal.opus"
            f.parent.mkdir(parents=True)
            f.write_bytes(b"OggS" + b"\x00" * 100)
            with patch.object(sub, "LIBRARY", str(lib)):
                r = self.get("stream", id="1")
            self.assertEqual(r.mimetype, "audio/ogg")

    def test_stream_rejects_path_escape(self):
        with tempfile.TemporaryDirectory() as d:
            lib = Path(d)
            lib.mkdir(exist_ok=True)
            outside = Path(d).parent / "escape.opus"
            outside.write_bytes(b"OggS" + b"\x00" * 10)
            tracks = [{"id": 9, "artist": "X", "title": "Y", "album": "Z",
                       "file_path": "../escape.opus", "duration": 10}]
            with patch.object(sub, "_library_tracks", return_value=tracks), \
                 patch.object(sub.db, "get_track", return_value=tracks[0]), \
                 patch.object(sub, "LIBRARY", str(lib)):
                r = self.get("stream", id="9")
            root = xml_root(r.data)
            self.assertEqual(root.get("status"), "failed")

    def test_stream_missing_file(self):
        r = self.get("stream", id="1")
        self.assertEqual(xml_root(r.data).get("status"), "failed")


class TestCredentialsApi(unittest.TestCase):
    """The web-UI endpoint that sets Subsonic credentials."""

    def setUp(self):
        self.app = _app()
        self.app.config["TESTING"] = True
        self.c = self.app.test_client()
        self.settings = {}
        p1 = patch.object(sub.db, "get_setting",
                          side_effect=lambda k, d="": self.settings.get(k, d))
        p2 = patch.object(sub.db, "set_setting",
                          side_effect=lambda k, v: self.settings.__setitem__(k, v))
        p1.start(); p2.start()
        self.addCleanup(p1.stop); self.addCleanup(p2.stop)

    def test_get_reports_password_set(self):
        self.settings["subsonic_password"] = "x"
        self.settings["subsonic_username"] = "bob"
        body = self.c.get("/api/subsonic/config").get_json()
        self.assertTrue(body["password_set"])
        self.assertEqual(body["username"], "bob")

    def test_post_saves_credentials(self):
        r = self.c.post("/api/subsonic/config",
                        json={"username": "bob", "password": "longenough"})
        self.assertEqual(r.status_code, 200)
        self.assertEqual(self.settings["subsonic_username"], "bob")
        self.assertEqual(self.settings["subsonic_password"], "longenough")

    def test_post_rejects_short_password(self):
        r = self.c.post("/api/subsonic/config",
                        json={"username": "bob", "password": "short"})
        self.assertEqual(r.status_code, 400)

    def test_post_requires_username(self):
        r = self.c.post("/api/subsonic/config",
                        json={"username": " ", "password": "longenough"})
        self.assertEqual(r.status_code, 400)


class TestIdEncoding(unittest.TestCase):
    def test_artist_id_roundtrip_unicode(self):
        name = "Мёртвые Дельфины"
        self.assertEqual(sub._decode_id(sub._artist_id(name), "ar-"), name)

    def test_album_id_roundtrip_unicode(self):
        artist, album = "Кино", "Группа крови"
        self.assertEqual(sub._decode_album_id(sub._album_id(artist, album)),
                         (artist, album))

    def test_bad_ids_decode_to_none(self):
        self.assertIsNone(sub._decode_album_id("nonsense"))
        self.assertIsNone(sub._decode_id("al-!!!", "ar-"))


class TestCoverCache(unittest.TestCase):
    def test_cache_path_is_stable(self):
        a = sub._cover_cache_path("Aphex Twin", "Selected")
        b = sub._cover_cache_path("Aphex Twin", "Selected")
        self.assertEqual(a, b)
        self.assertNotEqual(a, sub._cover_cache_path("Aphex Twin", "Other"))

    def test_cached_cover_short_circuits_network(self):
        with tempfile.TemporaryDirectory() as d:
            with patch.object(sub, "LIBRARY", d):
                path = sub._cover_cache_path("A", "B")
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_bytes(b"\xff\xd8\xffcached")
                with patch.object(sub, "_fetch_itunes_cover") as fetch:
                    data = sub._cached_or_fetch_cover("A", "B")
            self.assertEqual(data, b"\xff\xd8\xffcached")
            fetch.assert_not_called()

    def test_fetched_cover_is_cached(self):
        with tempfile.TemporaryDirectory() as d:
            with patch.object(sub, "LIBRARY", d), \
                 patch.object(sub, "_fetch_itunes_cover", return_value=b"\xff\xd8\xffnew"):
                self.assertEqual(sub._cached_or_fetch_cover("A", "B"),
                                 b"\xff\xd8\xffnew")
                self.assertTrue(sub._cover_cache_path("A", "B").exists())
                with patch.object(sub, "_fetch_itunes_cover") as fetch:
                    self.assertEqual(sub._cached_or_fetch_cover("A", "B"),
                                     b"\xff\xd8\xffnew")
                    fetch.assert_not_called()

    def test_no_cover_returns_none(self):
        with tempfile.TemporaryDirectory() as d:
            with patch.object(sub, "LIBRARY", d), \
                 patch.object(sub, "_fetch_itunes_cover", return_value=None):
                self.assertIsNone(sub._cached_or_fetch_cover("A", "B"))

    def test_itunes_unreachable_returns_none(self):
        with patch("requests.get", side_effect=OSError("offline")):
            self.assertIsNone(sub._fetch_itunes_cover("A", "B"))


class TestPlaylists(SubsonicBase):
    """A synthetic "All tracks" playlist enables one-tap bulk download."""

    def test_get_playlists_lists_all_tracks(self):
        root = xml_root(self.get("getPlaylists").data)
        playlists = root.findall("playlists/playlist")
        self.assertEqual(len(playlists), 1)
        self.assertEqual(playlists[0].get("id"), sub.ALL_TRACKS_PLAYLIST_ID)
        self.assertEqual(playlists[0].get("songCount"), "3")

    def test_get_playlist_returns_entries(self):
        root = xml_root(self.get("getPlaylist", id=sub.ALL_TRACKS_PLAYLIST_ID).data)
        playlist = root.find("playlist")
        self.assertEqual(playlist.get("name"), "All tracks")
        entries = playlist.findall("entry")
        self.assertEqual(len(entries), 3)
        self.assertEqual([e.get("id") for e in entries], ["1", "2", "3"])

    def test_unknown_playlist_is_error(self):
        root = xml_root(self.get("getPlaylist", id="nope").data)
        self.assertEqual(root.get("status"), "failed")

    def test_playlist_json_shape(self):
        body = self.get("getPlaylists", f="json").get_json()["subsonic-response"]
        playlist = body["playlists"]["playlist"][0]
        self.assertEqual(playlist["songCount"], 3)
        self.assertEqual(playlist["duration"], 990)


class TestStarsAndQueue(SubsonicBase):
    """Stars and play-queue persist in SQLite (Subtracks relies on both)."""

    def setUp(self):
        super().setUp()
        import sqlite3
        from contextlib import contextmanager

        self.conn = sqlite3.connect(":memory:")
        self.conn.row_factory = sqlite3.Row
        self.conn.executescript("""
            CREATE TABLE subsonic_stars (
                user TEXT NOT NULL DEFAULT '', item_id TEXT NOT NULL,
                created_at TEXT NOT NULL, PRIMARY KEY (user, item_id));
            CREATE TABLE subsonic_play_queue (
                user TEXT PRIMARY KEY, track_ids TEXT NOT NULL DEFAULT '',
                current_id TEXT NOT NULL DEFAULT '',
                position INTEGER NOT NULL DEFAULT 0,
                updated_at TEXT NOT NULL DEFAULT '');
        """)

        @contextmanager
        def fake_tx():
            yield self.conn
            self.conn.commit()

        p = patch.object(sub.db, "tx", fake_tx)
        p.start()
        self.addCleanup(p.stop)
        self.addCleanup(self.conn.close)

    def test_star_song_then_starred2(self):
        self.assertEqual(xml_root(self.get("star", id="1").data).get("status"), "ok")
        root = xml_root(self.get("getStarred2").data)
        songs = root.findall("starred2/song")
        self.assertEqual([s.get("title") for s in songs], ["Xtal"])

    def test_unstar_removes(self):
        self.get("star", id="1")
        self.get("unstar", id="1")
        root = xml_root(self.get("getStarred2").data)
        self.assertEqual(root.findall("starred2/song"), [])

    def test_star_album_and_artist(self):
        album = sub._album_id("Aphex Twin", "Selected")
        artist = sub._artist_id("Aphex Twin")
        self.get("star", albumId=album, artistId=artist)
        root = xml_root(self.get("getStarred2").data)
        self.assertEqual(len(root.findall("starred2/album")), 1)
        self.assertEqual(len(root.findall("starred2/artist")), 1)

    def test_star_requires_id(self):
        root = xml_root(self.get("star").data)
        self.assertEqual(root.get("status"), "failed")

    def test_stars_are_per_user(self):
        self.get("star", id="1")
        root = xml_root(self.c.get("/rest/getStarred2", query_string={
            "u": "listener", "p": "s3cret-pass", "f": "xml"}).data)
        self.assertEqual(len(root.findall("starred2/song")), 1)
        with patch.object(sub, "_user", return_value="someone-else"):
            other = xml_root(self.get("getStarred2").data)
        self.assertEqual(other.findall("starred2/song"), [])

    def test_save_and_get_play_queue(self):
        self.get("savePlayQueue", id="1", current="1", position="12")
        root = xml_root(self.get("getPlayQueue").data)
        queue = root.find("playQueue")
        self.assertEqual(queue.get("current"), "1")
        self.assertEqual(queue.get("position"), "12")
        songs = queue.findall("song")
        self.assertEqual([s.get("title") for s in songs], ["Xtal"])

    def test_empty_play_queue(self):
        root = xml_root(self.get("getPlayQueue").data)
        self.assertIsNone(root.find("playQueue"))


class TestExtraEndpoints(SubsonicBase):
    def test_album_list_v1_shape(self):
        root = xml_root(self.get("getAlbumList", type="alphabeticalByName").data)
        albums = root.findall("albumList/album")
        self.assertEqual(len(albums), 2)
        self.assertEqual(albums[0].get("isDir"), "true")

    def test_music_directory_root(self):
        root = xml_root(self.get("getMusicDirectory", id="1").data)
        children = root.findall("directory/child")
        self.assertEqual(len(children), 2)
        self.assertTrue(all(c.get("isDir") == "true" for c in children))

    def test_music_directory_album(self):
        album = sub._album_id("Aphex Twin", "Selected")
        root = xml_root(self.get("getMusicDirectory", id=album).data)
        self.assertEqual(len(root.findall("directory/child")), 2)

    def test_artist_info2(self):
        root = xml_root(self.get("getArtistInfo2",
                                 id=sub._artist_id("Aphex Twin")).data)
        self.assertIsNotNone(root.find("artistInfo2"))

    def test_album_info2(self):
        root = xml_root(self.get("getAlbumInfo2",
                                 id=sub._album_id("Aphex Twin", "Selected")).data)
        self.assertIsNotNone(root.find("albumInfo"))

    def test_lyrics_stub(self):
        root = xml_root(self.get("getLyrics", artist="Aphex Twin", title="Xtal").data)
        self.assertIsNotNone(root.find("lyrics"))

    def test_top_songs(self):
        root = xml_root(self.get("getTopSongs", artist="Aphex Twin").data)
        self.assertEqual(len(root.findall("topSongs/song")), 2)

    def test_similar_songs(self):
        root = xml_root(self.get("getSimilarSongs2", id="1").data)
        titles = [s.get("title") for s in root.findall("similarSongs2/song")]
        self.assertEqual(titles, ["Tha"])

    def test_now_playing_stub(self):
        root = xml_root(self.get("getNowPlaying").data)
        self.assertIsNotNone(root.find("nowPlaying"))


if __name__ == "__main__":
    unittest.main()
