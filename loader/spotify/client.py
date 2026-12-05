"""Spotify web-player client: sp_dc cookie -> bearer token -> REST reads.

Why not the official Web API: creating a developer application now
requires a Premium account. The web player instead trades the `sp_dc`
cookie (valid ~1 year) plus a TOTP code for an access token that lives
~55 minutes; that token is accepted by `api.spotify.com/v1` for read
operations on the signed-in account.

The moving parts (token URL, TOTP secret source) are isolated here so a
Spotify change only needs this file updated.
"""
from __future__ import annotations

import hashlib
import hmac
import json
import logging
import os
import re
import struct
import time
from dataclasses import dataclass
from email.utils import parsedate_to_datetime
from pathlib import Path
from typing import Iterator, Optional

import requests

log = logging.getLogger(__name__)

TOKEN_URL = "https://open.spotify.com/api/token"
#: The public Web API (/v1) is closed for web-player tokens (HTTP 429),
#: so account data is read through the player's own GraphQL endpoint.
PATHFINDER_URL = "https://api-partner.spotify.com/pathfinder/v2/query"
PROFILE_URL = "https://spclient.wg.spotify.com/user-profile-view/v3/profile/me"
#: Persisted-query hashes discovered in the web-player bundle (2026-10).
#: Used when the bundle cannot be downloaded; refreshed automatically when
#: a query fails, and cached in hashes.json for a week.
KNOWN_HASHES = {
    "fetchPlaylistMetadata": "21ea11a6ac75a5f3e01fd365d29c18e0a4a8b7dc09f89bbb5d73910190c6acaf",
    "fetchPlaylistContents": "21ea11a6ac75a5f3e01fd365d29c18e0a4a8b7dc09f89bbb5d73910190c6acaf",
    "fetchLibraryTracks": "087278b20b743578a6262c2b0b4bcd20d879c503cc359a2285baf083ef944240",
    "libraryV3": "390c78e5b951029bad359785e69b07b536a509c581cbcd0aded5e5067f187455",
}
HASHES_TTL = 7 * 24 * 3600
#: After a failed bundle download, stop retrying discovery for this long:
#: every GraphQL page would otherwise pay the same timeout again.
HASH_DISCOVERY_COOLDOWN = 30 * 60
#: Pathfinder accepts large pages; 500 items in one request keeps a
#: 1500-track Liked Songs list to a handful of round trips.
PAGE_SIZE = 500
API_BASE = "https://api.spotify.com/v1"
#: TOTP secrets by version. Mirrors are tried in order: raw.githubusercontent
#: is often slow/blocked from a homelab, jsDelivr is usually reachable.
SECRETS_URLS = (
    "https://cdn.jsdelivr.net/gh/xyloflake/spot-secrets-go@main/secrets/secrets.json",
    "https://raw.githubusercontent.com/xyloflake/spot-secrets-go/main/secrets/secrets.json",
)
#: Last-resort snapshot (version 61, 2025-10). Used only when every mirror
#: and the on-disk cache are unavailable; a rotated secret makes Spotify
#: answer 400, which surfaces as a clear "update the secrets source" error.
SECRETS_FALLBACK = [{"version": 61, "secret": ',7/*F("rLJ2oxaKL^f+E1xvP@N'}]
SECRETS_TTL = 24 * 3600
TOKEN_SAFETY_SECONDS = 300  # refresh a bit before the token expires
MAX_PAGES = 200  # runaway guard for paginated lists

USER_AGENT = (
    "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36"
)

#: Playlist URLs, URIs and bare ids all resolve to the same thing.
_RE_PLAYLIST = re.compile(
    r"(?:open\.spotify\.com/playlist/|spotify:playlist:)([A-Za-z0-9]+)"
)


class SpotifyError(Exception):
    """Any failure talking to Spotify (cookie, token, API)."""


def dc_cookie_path() -> Path:
    """Where the sp_dc cookie is stored (never in the DB or the UI)."""
    base = os.environ.get("XDG_CONFIG_HOME") or str(Path.home() / ".config")
    return Path(base) / "music-spotify" / "env"


def load_dc_cookie(path: Optional[Path] = None) -> str:
    """Read SPOTIFY_DC from the env file, falling back to the environment."""
    p = path or dc_cookie_path()
    try:
        if p.exists():
            for line in p.read_text(encoding="utf-8").splitlines():
                line = line.strip()
                if not line or line.startswith("#") or "=" not in line:
                    continue
                key, value = line.split("=", 1)
                if key.strip() == "SPOTIFY_DC":
                    return value.strip().strip('"').strip("'")
    except OSError as e:
        log.warning("could not read %s: %s", p, e)
    return os.environ.get("SPOTIFY_DC", "").strip()


def save_dc_cookie(cookie: str, path: Optional[Path] = None) -> Path:
    """Persist the sp_dc cookie to the env file (chmod 600).

    The cookie is deliberately kept out of the SQLite settings table: it
    is a long-lived account credential and DB backups should not carry it.
    """
    p = path or dc_cookie_path()
    p.parent.mkdir(parents=True, exist_ok=True)
    kept = []
    if p.exists():
        kept = [line for line in p.read_text(encoding="utf-8").splitlines()
                if line.strip() and not line.strip().startswith("SPOTIFY_DC=")]
    kept.append(f"SPOTIFY_DC={cookie.strip()}")
    p.write_text("\n".join(kept) + "\n", encoding="utf-8")
    try:
        os.chmod(p, 0o600)
    except OSError as e:
        log.warning("could not chmod %s: %s", p, e)
    return p


def clear_dc_cookie(path: Optional[Path] = None) -> bool:
    """Remove SPOTIFY_DC from the env file. True when something was removed."""
    p = path or dc_cookie_path()
    if not p.exists():
        return False
    try:
        lines = p.read_text(encoding="utf-8").splitlines()
    except OSError:
        return False
    kept = [line for line in lines if not line.strip().startswith("SPOTIFY_DC=")]
    if len(kept) == len(lines):
        return False
    if kept:
        p.write_text("\n".join(kept) + "\n", encoding="utf-8")
        try:
            os.chmod(p, 0o600)
        except OSError:
            pass
    else:
        try:
            p.unlink()
        except OSError:
            pass
    return True


def totp_key(secret: str) -> bytes:
    """Derive the real HMAC key from the web-player secret string.

    The web player does not use the secret verbatim: it XORs each byte
    with (index % 33) + 9, concatenates the resulting decimal numbers as
    text and signs with those ASCII bytes. Reference implementations feed
    the same value to pyotp through base32; using the raw secret produces
    a syntactically valid but wrong code, which Spotify answers with
    HTTP 400 "Unauthorized request".
    """
    cipher = [ord(ch) for ch in secret]
    transformed = [value ^ ((index % 33) + 9) for index, value in enumerate(cipher)]
    return "".join(str(num) for num in transformed).encode("ascii")


def totp(secret: str, ts: Optional[float] = None, step: int = 30, digits: int = 6) -> str:
    """RFC 6238 TOTP over the derived key (SHA-1, 6 digits)."""
    counter = int((ts if ts is not None else time.time()) // step)
    msg = struct.pack(">Q", counter)
    digest = hmac.new(totp_key(secret), msg, hashlib.sha1).digest()
    offset = digest[-1] & 0x0F
    code = struct.unpack(">I", digest[offset:offset + 4])[0] & 0x7FFFFFFF
    return str(code % (10 ** digits)).zfill(digits)


def parse_source(value: str) -> tuple[str, str]:
    """Normalize a source reference to (kind, ext_id).

    Accepts a playlist URL (with `?si=...`), a `spotify:playlist:` URI, a
    bare playlist id, or `liked` / a Liked Songs URL.
    """
    v = (value or "").strip()
    if not v:
        raise SpotifyError("empty source")
    if v.lower() in ("liked", "liked-songs", "liked_songs"):
        return "liked", "liked"
    if "collection/tracks" in v:
        return "liked", "liked"
    m = _RE_PLAYLIST.search(v)
    if m:
        return "playlist", m.group(1)
    if re.fullmatch(r"[A-Za-z0-9]{16,}", v):
        return "playlist", v
    raise SpotifyError(f"not a Spotify playlist URL or id: {value}")


@dataclass
class Track:
    spotify_id: str
    artist: str
    title: str
    album: str = ""

    def as_dict(self) -> dict:
        return {
            "spotify_id": self.spotify_id,
            "artist": self.artist,
            "title": self.title,
            "album": self.album,
        }


def _track_from_payload(payload: Optional[dict]) -> Optional[Track]:
    """Map a Spotify Web API track object to Track."""
    if not payload:
        return None
    if payload.get("type") and payload.get("type") != "track":
        return None
    title = payload.get("name") or ""
    if not title or payload.get("is_local"):
        return None
    artists = ", ".join(
        a.get("name", "") for a in (payload.get("artists") or []) if a.get("name")
    )
    if not artists:
        return None
    album = (payload.get("album") or {}).get("name", "")
    return Track(payload.get("id") or "", artists, title, album)


def _gql_track(node: Optional[dict]) -> Optional[Track]:
    """Map a GraphQL Track node (pathfinder) to Track."""
    if not node:
        return None
    typename = node.get("__typename")
    if typename and typename != "Track":
        return None  # episodes/locals carry no playable track here
    title = node.get("name") or ""
    artist_items = ((node.get("artists") or {}).get("items")) or []
    artists = ", ".join(
        (a.get("profile") or {}).get("name", "")
        for a in artist_items
        if (a.get("profile") or {}).get("name")
    )
    if not title or not artists:
        return None
    uri = node.get("uri") or node.get("_uri") or ""
    track_id = uri.rsplit(":", 1)[-1] if uri else ""
    album = ((node.get("albumOfTrack") or {}).get("name")) or ""
    return Track(track_id, artists, title, album)



class SpotifyClient:
    def __init__(
        self,
        dc_cookie: str,
        *,
        session: Optional[requests.Session] = None,
        secrets_url: Optional[str] = None,
        cache_path: Optional[Path] = None,
    ) -> None:
        if not dc_cookie:
            raise SpotifyError("SPOTIFY_DC cookie is not configured")
        self.dc_cookie = dc_cookie
        self._session = session or requests.Session()
        self._session.headers.update({
            "User-Agent": USER_AGENT,
            "Accept": "application/json",
            "Accept-Language": "en-US,en;q=0.9",
            "Origin": "https://open.spotify.com",
            "Referer": "https://open.spotify.com/",
        })
        self.secrets_url = secrets_url
        self.cache_path = cache_path or (dc_cookie_path().parent / "secrets.json")
        self._token_value = ""
        self._token_expires = 0.0
        self._secrets_value: list[dict] = []
        self._time_offset = {"offset": 0.0, "ts": 0.0}
        self._hash_memo: dict[str, str] = {}
        self._hash_discovery_blocked_until = 0.0

    # ---- secrets / token -------------------------------------------------

    def _secrets(self) -> list[dict]:
        """TOTP secrets by version, cached on disk for a day."""
        if self._secrets_value:
            return self._secrets_value
        if self.cache_path.exists():
            try:
                age = time.time() - self.cache_path.stat().st_mtime
                if age < SECRETS_TTL:
                    data = json.loads(self.cache_path.read_text(encoding="utf-8"))
                    if data:
                        self._secrets_value = data
                        return data
            except (OSError, ValueError):
                pass

        urls = [self.secrets_url] if self.secrets_url else list(SECRETS_URLS)
        last_error: Exception | None = None
        for url in urls:
            try:
                r = self._session.get(url, timeout=10)
                r.raise_for_status()
                data = r.json()
                if not isinstance(data, list) or not data:
                    raise ValueError("unexpected secrets payload")
                self.cache_path.parent.mkdir(parents=True, exist_ok=True)
                self.cache_path.write_text(json.dumps(data), encoding="utf-8")
                try:
                    os.chmod(self.cache_path, 0o600)
                except OSError:
                    pass
                self._secrets_value = data
                return data
            except Exception as e:  # try the next mirror
                last_error = e
                log.debug("secrets mirror failed (%s): %s", url, e)

        # Stale cache beats no cache: a rotated secret is only fatal once
        # Spotify rejects it.
        if self.cache_path.exists():
            try:
                data = json.loads(self.cache_path.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                data = None
            if data:
                log.warning("secrets refresh failed (%s), using stale cache", last_error)
                self._secrets_value = data
                return data

        log.warning("all secrets mirrors failed (%s), using bundled snapshot",
                    last_error)
        self._secrets_value = SECRETS_FALLBACK
        return SECRETS_FALLBACK

    def _latest_secret(self) -> tuple[int, str]:
        data = self._secrets()
        best = max(data, key=lambda s: int(s.get("version", 0)))
        version = int(best.get("version", 0))
        secret = best.get("secret") or ""
        if not secret:
            raise SpotifyError("empty TOTP secret")
        return version, secret

    def server_time(self) -> float:
        """Spotify edge-server Unix time (TOTP must not use a skewed clock).

        The Date header is cached for a few minutes. If the endpoint is
        unreachable the local clock is used — a wrong clock yields the
        same 400 the server would give, so this is only a best effort.
        """
        now = time.time()
        if self._time_offset["ts"] and now - self._time_offset["ts"] < 300:
            return now + self._time_offset["offset"]
        offset = 0.0
        for method in ("head", "get"):
            try:
                if method == "head":
                    r = self._session.head("https://open.spotify.com/", timeout=10)
                else:
                    r = self._session.get("https://open.spotify.com/", timeout=10, stream=True)
                    r.close()
                date_hdr = r.headers.get("Date")
                if date_hdr:
                    offset = parsedate_to_datetime(date_hdr).timestamp() - time.time()
                    break
            except Exception as e:
                log.debug("server time via %s failed: %s", method, e)
        self._time_offset = {"offset": offset, "ts": now}
        return time.time() + offset

    def token(self, force: bool = False) -> str:
        """Return a valid bearer token, refreshing when close to expiry."""
        if not force and self._token_value and time.time() < self._token_expires:
            return self._token_value
        version, secret = self._latest_secret()

        # The web player asks for a "transport" token and falls back to
        # "init"; both must carry the TOTP derived from the SECRET BYTES,
        # signed with Spotify's clock, plus App-Platform: WebPlayer.
        response = None
        last_error: Exception | None = None
        for reason in ("transport", "init"):
            for attempt in range(3):
                code = totp(secret, ts=self.server_time())
                params = {
                    "reason": reason,
                    "productType": "web-player",
                    "totp": code,
                    "totpServer": code,
                    "totpVer": version,
                }
                headers = {
                    "Cookie": f"sp_dc={self.dc_cookie}",
                    "App-Platform": "WebPlayer",
                    "Accept": "application/json",
                    "Referer": "https://open.spotify.com/",
                }
                try:
                    response = self._session.get(
                        TOKEN_URL, params=params, headers=headers, timeout=20
                    )
                    break
                except requests.RequestException as e:
                    last_error = e
                    log.warning("token request attempt %d failed: %s", attempt + 1, e)
                    time.sleep(1.5 * (attempt + 1))
            if response is not None and response.status_code != 400:
                break
        if response is None:
            raise SpotifyError(f"token request failed: {last_error}") from last_error

        r = response
        if r.status_code == 401:
            raise SpotifyError(
                "cookie rejected (401): sp_dc is invalid or the session was logged out"
            )
        if r.status_code != 200:
            detail = ""
            try:
                detail = (r.json().get("error") or {}).get("message") or r.text[:120]
            except ValueError:
                detail = r.text[:120]
            raise SpotifyError(
                f"token request failed: HTTP {r.status_code} {detail}"
                " — if this says totpVerExpired, update the secrets source"
            )
        try:
            data = r.json()
        except ValueError as e:
            raise SpotifyError(f"token response is not JSON: {e}") from e

        access = data.get("accessToken") or ""
        if not access:
            raise SpotifyError(f"token response has no accessToken: {list(data)[:5]}")
        if data.get("isAnonymous"):
            raise SpotifyError("Spotify returned an anonymous token — cookie not applied")
        expires = float(data.get("expiresIn") or 3300)
        self._token_value = access
        self._token_expires = time.time() + max(60.0, expires - TOKEN_SAFETY_SECONDS)
        return access

    # ---- GraphQL (pathfinder) --------------------------------------------

    def _hashes_path(self) -> Path:
        return self.cache_path.with_name("hashes.json")

    def _load_hashes(self) -> dict:
        try:
            return json.loads(self._hashes_path().read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return {}

    def _save_hashes(self, data: dict) -> None:
        try:
            self._hashes_path().parent.mkdir(parents=True, exist_ok=True)
            self._hashes_path().write_text(json.dumps(data), encoding="utf-8")
            os.chmod(self._hashes_path(), 0o600)
        except OSError as e:
            log.debug("could not cache query hashes: %s", e)

    def _fetch_text(self, url: str, timeout: int = 20) -> str:
        last: Exception | None = None
        for attempt in range(3):
            try:
                r = self._session.get(url, timeout=timeout)
                r.raise_for_status()
                return r.text
            except requests.RequestException as e:
                last = e
                time.sleep(1.0 * (attempt + 1))
        raise SpotifyError(f"fetch failed: {last}")

    def _discover_hash(self, operation: str) -> str:
        """Read the persisted-query hash from the web-player JS bundle.

        Spotify ships {operation, type, sha256} triples in the bundle; the
        hashes change when the player is rebuilt. Discovery needs two
        downloads, so a hash is cached on disk and KNOWN_HASHES is the
        fallback when the CDN is unreachable (common on a homelab link).
        """
        html = self._fetch_text("https://open.spotify.com/")
        scripts = re.findall(r'<script[^>]+src=["\']([^"\']+)["\']', html, re.I)
        bundle = next(
            (u for u in scripts if re.search(r"/web-player/web-player\.[^/?]+\.js", u)),
            "",
        )
        if not bundle:
            raise SpotifyError("web-player bundle not found in the page")
        if not bundle.startswith("http"):
            bundle = "https://open.spotify.com" + bundle
        body = self._fetch_text(bundle, timeout=60)
        m = re.search(
            rf'"{re.escape(operation)}"\s*,\s*"(?:query|mutation)"\s*,\s*"([0-9a-f]{{64}})"',
            body,
        )
        return m.group(1) if m else ""

    def _query_hash(self, operation: str, force: bool = False) -> str:
        if not force and self._hash_memo.get(operation):
            return self._hash_memo[operation]
        cache = self._load_hashes()
        entry = cache.get(operation) or {}
        fresh = entry.get("hash") and (time.time() - float(entry.get("ts", 0))) < HASHES_TTL
        if fresh and not force:
            self._hash_memo[operation] = entry["hash"]
            return entry["hash"]

        found = ""
        blocked = time.time() < self._hash_discovery_blocked_until
        if not blocked:
            try:
                found = self._discover_hash(operation)
            except Exception as e:
                log.warning("query hash discovery failed for %s: %s", operation, e)
                # Do not repeat the same slow failure on every page.
                self._hash_discovery_blocked_until = time.time() + HASH_DISCOVERY_COOLDOWN
        if found:
            cache[operation] = {"hash": found, "ts": time.time()}
            self._save_hashes(cache)
            self._hash_memo[operation] = found
            return found
        if entry.get("hash"):
            self._hash_memo[operation] = entry["hash"]
            return entry["hash"]
        if KNOWN_HASHES.get(operation):
            log.info("using bundled hash for %s", operation)
            # Persist the fallback so later runs skip discovery entirely.
            cache[operation] = {"hash": KNOWN_HASHES[operation], "ts": time.time()}
            self._save_hashes(cache)
            self._hash_memo[operation] = KNOWN_HASHES[operation]
            return KNOWN_HASHES[operation]
        raise SpotifyError(f"no persisted-query hash for {operation}")

    def _gql(self, operation: str, variables: dict) -> dict:
        """POST a persisted query to api-partner.spotify.com."""
        last_error = ""
        for attempt in (0, 1):
            token = self.token(force=attempt > 0)
            payload = {
                "operationName": operation,
                "variables": variables,
                "extensions": {
                    "persistedQuery": {
                        "version": 1,
                        "sha256Hash": self._query_hash(operation, force=attempt > 0),
                    }
                },
            }
            try:
                r = self._session.post(
                    PATHFINDER_URL,
                    headers={
                        "Authorization": f"Bearer {token}",
                        "Content-Type": "application/json",
                        "App-Platform": "WebPlayer",
                        "Origin": "https://open.spotify.com",
                        "Referer": "https://open.spotify.com/",
                    },
                    data=json.dumps(payload),
                    timeout=30,
                )
            except requests.RequestException as e:
                last_error = str(e)
                continue
            try:
                data = r.json()
            except ValueError:
                data = {}
            errors = data.get("errors") or []
            if r.status_code == 200 and not errors:
                return data.get("data") or {}
            message = (errors[0].get("message") if errors else "") or r.text[:160]
            last_error = f"HTTP {r.status_code} {message}"
            if attempt == 0 and (r.status_code in (400, 401, 403)
                                 or "persisted" in str(message).lower()):
                continue  # refresh token/hash once
            break
        raise SpotifyError(f"{operation}: {last_error}")

    def me(self) -> dict:
        token = self.token()
        try:
            r = self._session.get(
                PROFILE_URL,
                headers={"Authorization": f"Bearer {token}",
                         "Accept": "application/json",
                         "App-Platform": "WebPlayer"},
                timeout=20,
            )
        except requests.RequestException as e:
            raise SpotifyError(f"profile request failed: {e}") from e
        if r.status_code == 401:
            token = self.token(force=True)
            r = self._session.get(
                PROFILE_URL,
                headers={"Authorization": f"Bearer {token}",
                         "Accept": "application/json",
                         "App-Platform": "WebPlayer"},
                timeout=20,
            )
        if r.status_code != 200:
            raise SpotifyError(f"profile: HTTP {r.status_code} {r.text[:120]}")
        data = r.json()
        uri = data.get("uri") or ""
        return {
            "id": uri.rsplit(":", 1)[-1] if uri else "",
            "name": data.get("name") or data.get("display_name") or "",
            "product": data.get("product") or "",
            "country": "",
        }

    def counts(self) -> dict:
        liked = self._gql("fetchLibraryTracks", {"offset": 0, "limit": 1})
        library = self._gql("libraryV3", {
            "filters": ["Playlists"], "features": ["LIKED_SONGS"],
            "offset": 0, "limit": 1,
        })
        liked_total = ((liked.get("me") or {}).get("library") or {}).get("tracks", {}).get("totalCount", 0)
        playlists_total = ((library.get("me") or {}).get("libraryV3") or {}).get("totalCount", 0)
        return {"liked": int(liked_total or 0), "playlists": int(playlists_total or 0)}

    def playlists(self) -> list[dict]:
        out = []
        offset = 0
        for _ in range(MAX_PAGES):
            data = self._gql("libraryV3", {
                "filters": ["Playlists"], "features": ["LIKED_SONGS"],
                "offset": offset, "limit": 50,
            })
            page = ((data.get("me") or {}).get("libraryV3") or {})
            items = page.get("items") or []
            for item in items:
                node = item.get("item") or {}
                uri = node.get("_uri") or ""
                if not uri.startswith("spotify:playlist:"):
                    continue
                meta = node.get("data") or {}
                out.append({
                    "id": uri.rsplit(":", 1)[-1],
                    "name": meta.get("name") or "",
                    "total": int(meta.get("count") or 0),
                    "owner": "",
                })
            total = int(page.get("totalCount") or 0)
            offset += len(items)
            if not items or offset >= total:
                break
        return out

    def playlist_name(self, playlist_id: str) -> str:
        data = self._gql("fetchPlaylistMetadata", {
            "uri": f"spotify:playlist:{playlist_id}",
            "enableWatchFeedEntrypoint": False,
        })
        for node in (
            (data.get("playlistV2") or {}),
            (data.get("playlistV2") or {}).get("attributes") or {},
        ):
            if node.get("name"):
                return node["name"]
        return ""

    def playlist_tracks(self, playlist_id: str) -> list[Track]:
        tracks: list[Track] = []
        seen: set[str] = set()
        offset = 0
        uri = f"spotify:playlist:{playlist_id}"
        for _ in range(MAX_PAGES):
            data = self._gql("fetchPlaylistContents", {
                "uri": uri, "offset": offset, "limit": PAGE_SIZE,
            })
            page = (((data.get("playlistV2") or {}).get("content")) or {})
            items = page.get("items") or []
            for item in items:
                node = item.get("itemV2") or {}
                if node.get("__typename") not in (None, "TrackResponseWrapper"):
                    continue
                track = _gql_track(node.get("data"))
                if not track:
                    continue
                key = track.spotify_id or f"{track.artist}|{track.title}".lower()
                if key in seen:
                    continue
                seen.add(key)
                tracks.append(track)
            total = int(page.get("totalCount") or 0)
            offset += len(items)
            if not items or offset >= total:
                break
        return tracks

    def liked_tracks(self) -> list[Track]:
        tracks: list[Track] = []
        seen: set[str] = set()
        offset = 0
        for _ in range(MAX_PAGES):
            data = self._gql("fetchLibraryTracks", {"offset": offset, "limit": PAGE_SIZE})
            page = (((data.get("me") or {}).get("library") or {}).get("tracks")) or {}
            items = page.get("items") or []
            for item in items:
                track = _gql_track((item.get("track") or {}).get("data"))
                if not track:
                    continue
                key = track.spotify_id or f"{track.artist}|{track.title}".lower()
                if key in seen:
                    continue
                seen.add(key)
                tracks.append(track)
            total = int(page.get("totalCount") or 0)
            offset += len(items)
            if not items or offset >= total:
                break
        return tracks

    def source_tracks(self, kind: str, ext_id: str) -> list[Track]:
        if kind == "liked":
            return self.liked_tracks()
        return self.playlist_tracks(ext_id)
