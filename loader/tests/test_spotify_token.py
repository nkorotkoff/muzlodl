"""Spotify token flow tests (no network)."""
import base64
import hashlib
import hmac
import struct
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import MagicMock

from loader.spotify.client import (
    SpotifyClient,
    SpotifyError,
    parse_source,
    totp,
    totp_key,
)

WEB_PLAYER_SECRET = ',7/*F("rLJ2oxaKL^f+E1xvP@N'


def reference_totp(secret: str, ts: float) -> str:
    """Independent implementation of the web player's TOTP (pyotp path)."""
    cipher = [ord(ch) for ch in secret]
    transformed = [value ^ ((index % 33) + 9) for index, value in enumerate(cipher)]
    joined = "".join(str(num) for num in transformed)
    b32 = base64.b32encode(joined.encode()).decode().rstrip("=")
    padded = b32 + "=" * ((8 - len(b32) % 8) % 8)
    key = base64.b32decode(padded)  # what pyotp.TOTP would decode to
    msg = struct.pack(">Q", int(ts) // 30)
    digest = hmac.new(key, msg, hashlib.sha1).digest()
    offset = digest[-1] & 0x0F
    return str((struct.unpack(">I", digest[offset:offset + 4])[0] & 0x7FFFFFFF)
               % 1000000).zfill(6)


class TestTOTP(unittest.TestCase):
    def test_key_derivation_matches_web_player(self):
        # Byte-XOR + decimal join is what the web player signs with; the
        # raw secret string produces a valid-looking but wrong code
        # (Spotify answers HTTP 400 "Unauthorized request").
        self.assertEqual(
            totp_key(WEB_PLAYER_SECRET).decode(),
            "376136387538459893883312310911992847112448894410210511297108",
        )

    def test_matches_reference_implementation(self):
        for ts in (1700000000, 1760000000, 1792792000):
            self.assertEqual(totp(WEB_PLAYER_SECRET, ts=ts),
                             reference_totp(WEB_PLAYER_SECRET, ts))

    def test_totp_is_six_digits(self):
        code = totp("any-secret", ts=time.time())
        self.assertEqual(len(code), 6)
        self.assertTrue(code.isdigit())

    def test_totp_changes_per_step(self):
        self.assertNotEqual(totp("s", ts=100), totp("s", ts=140))


class TestParseSource(unittest.TestCase):
    def test_playlist_url_with_query(self):
        self.assertEqual(
            parse_source("https://open.spotify.com/playlist/37i9dQZF1DXcBWIGoYBM5M?si=abc"),
            ("playlist", "37i9dQZF1DXcBWIGoYBM5M"),
        )

    def test_playlist_uri(self):
        self.assertEqual(
            parse_source("spotify:playlist:37i9dQZF1DXcBWIGoYBM5M"),
            ("playlist", "37i9dQZF1DXcBWIGoYBM5M"),
        )

    def test_bare_id(self):
        self.assertEqual(parse_source("37i9dQZF1DXcBWIGoYBM5M"),
                         ("playlist", "37i9dQZF1DXcBWIGoYBM5M"))

    def test_liked(self):
        self.assertEqual(parse_source("liked"), ("liked", "liked"))
        self.assertEqual(parse_source("https://open.spotify.com/collection/tracks"),
                         ("liked", "liked"))

    def test_garbage(self):
        with self.assertRaises(SpotifyError):
            parse_source("not a playlist")
        with self.assertRaises(SpotifyError):
            parse_source("")


def _response(status=200, json_data=None, headers=None):
    r = MagicMock()
    r.status_code = status
    r.headers = headers or {}
    r.json.return_value = json_data or {}
    r.text = ""
    return r


class TestToken(unittest.TestCase):
    def _client(self, session, tmp: Path):
        c = SpotifyClient("dc-cookie", session=session,
                          cache_path=tmp / "secrets.json")
        c._secrets_value = [{"version": 61, "secret": WEB_PLAYER_SECRET}]
        # Skip the server-time probe: tests must not touch the network.
        c._time_offset = {"offset": 0.0, "ts": time.time()}
        return c

    def test_token_request_params_and_cache(self):
        session = MagicMock()
        session.get.return_value = _response(json_data={
            "accessToken": "tok", "expiresIn": 3600, "isAnonymous": False,
        })
        with tempfile.TemporaryDirectory() as d:
            c = self._client(session, Path(d))
            self.assertEqual(c.token(), "tok")
            kwargs = session.get.call_args.kwargs
            self.assertEqual(kwargs["params"]["productType"], "web-player")
            self.assertEqual(kwargs["params"]["reason"], "transport")
            self.assertEqual(kwargs["params"]["totpVer"], 61)
            self.assertEqual(len(kwargs["params"]["totp"]), 6)
            self.assertEqual(kwargs["headers"]["Cookie"], "sp_dc=dc-cookie")
            self.assertEqual(kwargs["headers"]["App-Platform"], "WebPlayer")
            # Second call must reuse the cached token.
            self.assertEqual(c.token(), "tok")
            self.assertEqual(session.get.call_count, 1)

    def test_transport_400_falls_back_to_init(self):
        session = MagicMock()
        session.get.side_effect = [
            _response(status=400, json_data={"error": {"message": "Unauthorized request"}}),
            _response(json_data={"accessToken": "tok", "isAnonymous": False}),
        ]
        with tempfile.TemporaryDirectory() as d:
            c = self._client(session, Path(d))
            self.assertEqual(c.token(), "tok")
        reasons = [call.kwargs["params"]["reason"] for call in session.get.call_args_list]
        self.assertEqual(reasons, ["transport", "init"])

    def test_anonymous_token_is_an_error(self):
        session = MagicMock()
        session.get.return_value = _response(json_data={
            "accessToken": "tok", "isAnonymous": True,
        })
        with tempfile.TemporaryDirectory() as d:
            c = self._client(session, Path(d))
            with self.assertRaises(SpotifyError) as ctx:
                c.token()
            self.assertIn("anonymous", str(ctx.exception))

    def test_401_means_bad_cookie(self):
        session = MagicMock()
        session.get.return_value = _response(status=401)
        with tempfile.TemporaryDirectory() as d:
            c = self._client(session, Path(d))
            with self.assertRaises(SpotifyError) as ctx:
                c.token()
            self.assertIn("sp_dc", str(ctx.exception))

    def test_missing_cookie(self):
        with self.assertRaises(SpotifyError):
            SpotifyClient("")


class TestTrackMapping(unittest.TestCase):
    def test_playlist_item(self):
        from loader.spotify.client import _track_from_payload

        t = _track_from_payload({
            "type": "track", "id": "x", "name": "Song",
            "artists": [{"name": "A"}, {"name": "B"}],
            "album": {"name": "Album"},
        })
        self.assertEqual((t.artist, t.title, t.album), ("A, B", "Song", "Album"))

    def test_podcast_and_local_skipped(self):
        from loader.spotify.client import _track_from_payload

        self.assertIsNone(_track_from_payload({"type": "episode", "name": "Ep"}))
        self.assertIsNone(_track_from_payload({"type": "track", "name": "X",
                                               "is_local": True}))
        self.assertIsNone(_track_from_payload(None))


if __name__ == "__main__":
    unittest.main()
