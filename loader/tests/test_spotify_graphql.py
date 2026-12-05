"""GraphQL (pathfinder) response parsing + pagination tests."""
import tempfile
import unittest
from pathlib import Path
from unittest.mock import MagicMock

from loader.spotify.client import SpotifyClient, _gql_track


def _client(tmp: Path) -> SpotifyClient:
    c = SpotifyClient("dc", session=MagicMock(), cache_path=tmp / "secrets.json")
    return c


def _track_node(title="Song", artist="Artist", album="Album", uri="spotify:track:abc",
                typename="Track"):
    return {
        "__typename": typename,
        "name": title,
        "uri": uri,
        "artists": {"items": [{"profile": {"name": artist}}]},
        "albumOfTrack": {"name": album},
        "duration": {"totalMilliseconds": 200000},
    }


class TestGqlTrack(unittest.TestCase):
    def test_maps_track(self):
        t = _gql_track(_track_node())
        self.assertEqual((t.spotify_id, t.artist, t.title, t.album),
                         ("abc", "Artist", "Song", "Album"))

    def test_joins_multiple_artists(self):
        node = _track_node()
        node["artists"]["items"].append({"profile": {"name": "Second"}})
        self.assertEqual(_gql_track(node).artist, "Artist, Second")

    def test_skips_episodes_and_garbage(self):
        self.assertIsNone(_gql_track(_track_node(typename="Episode")))
        self.assertIsNone(_gql_track(None))
        self.assertIsNone(_gql_track({"name": "X"}))
        self.assertIsNone(_gql_track({"__typename": "Track", "name": "",
                                      "artists": {"items": []}}))


class TestLikedTracks(unittest.TestCase):
    def test_parses_page(self):
        with tempfile.TemporaryDirectory() as d:
            c = _client(Path(d))
            c._gql = lambda op, v: {
                "me": {"library": {"tracks": {
                    "totalCount": 1,
                    "pagingInfo": {"offset": 0, "limit": 50},
                    "items": [{"track": {"_uri": "spotify:track:abc",
                                         "data": _track_node()}}],
                }}},
            }
            tracks = c.liked_tracks()
        self.assertEqual(len(tracks), 1)
        self.assertEqual(tracks[0].title, "Song")

    def test_paginates_until_total(self):
        calls = []

        def fake(op, variables):
            calls.append(variables["offset"])
            if variables["offset"] == 0:
                items = [{"track": {"data": _track_node(title="A", uri="spotify:track:a")}}]
            else:
                items = [{"track": {"data": _track_node(title="B", uri="spotify:track:b")}}]
            return {"me": {"library": {"tracks": {"totalCount": 2, "items": items}}}}

        with tempfile.TemporaryDirectory() as d:
            c = _client(Path(d))
            c._gql = fake
            tracks = c.liked_tracks()
        self.assertEqual([t.title for t in tracks], ["A", "B"])
        self.assertEqual(calls, [0, 1])

    def test_dedupes_by_track_id(self):
        node = _track_node(uri="spotify:track:same")
        with tempfile.TemporaryDirectory() as d:
            c = _client(Path(d))
            c._gql = lambda op, v: {"me": {"library": {"tracks": {
                "totalCount": 2,
                "items": [{"track": {"data": node}}, {"track": {"data": node}}],
            }}}}
            self.assertEqual(len(c.liked_tracks()), 1)


class TestPlaylistTracks(unittest.TestCase):
    def test_parses_playlist_contents(self):
        with tempfile.TemporaryDirectory() as d:
            c = _client(Path(d))
            c._gql = lambda op, v: {"playlistV2": {"content": {
                "totalCount": 1,
                "items": [{"itemV2": {"__typename": "TrackResponseWrapper",
                                      "data": _track_node(title="Housewife")}}],
            }}}
            tracks = c.playlist_tracks("pl1")
        self.assertEqual([t.title for t in tracks], ["Housewife"])

    def test_skips_episode_items(self):
        with tempfile.TemporaryDirectory() as d:
            c = _client(Path(d))
            c._gql = lambda op, v: {"playlistV2": {"content": {
                "totalCount": 1,
                "items": [{"itemV2": {"__typename": "EpisodeResponseWrapper",
                                      "data": _track_node(typename="Episode")}}],
            }}}
            self.assertEqual(c.playlist_tracks("pl1"), [])


class TestPlaylists(unittest.TestCase):
    def test_filters_pseudo_playlists_and_maps(self):
        with tempfile.TemporaryDirectory() as d:
            c = _client(Path(d))
            c._gql = lambda op, v: {"me": {"libraryV3": {
                "totalCount": 2,
                "items": [
                    {"item": {"_uri": "spotify:collection:tracks",
                              "data": {"name": "Liked Songs"}}},
                    {"item": {"_uri": "spotify:playlist:pl1",
                              "data": {"name": "retro", "count": 12}}},
                ],
            }}}
            lists = c.playlists()
        self.assertEqual(lists, [{"id": "pl1", "name": "retro",
                                  "total": 12, "owner": ""}])


if __name__ == "__main__":
    unittest.main()
