"""Subsonic-compatible API for the music library.

Lets any Subsonic client (Symfonium, Substreamer, DSub, Finamp, ...)
browse the library and bulk-download albums/playlists for offline use.
Serves the same files and DB the web UI uses — no separate index.

Auth follows the Subsonic spec: `u` + `p` (plain or `enc:`-prefixed hex),
or `u` + `t` (md5 of password+salt) + `s` (salt). The token form needs the
plaintext password, which the web UI deliberately does not keep (it stores
a werkzeug hash), so Subsonic uses its own credential stored in settings.
"""
from __future__ import annotations

import base64
import hashlib
import logging
import secrets
import xml.etree.ElementTree as ET
from datetime import datetime, timezone
from pathlib import Path

import flask
from flask import Blueprint, Response, jsonify, request

from . import auth, db
from .core import LIBRARY

log = logging.getLogger(__name__)

bp = Blueprint("subsonic", __name__)

API_VERSION = "1.16.1"
NS = "http://subsonic.org/restapi"

#: Subsonic error codes used by this module.
ERR_MISSING_PARAM = 10
ERR_CLIENT_VERSION = 30
ERR_AUTH = 40
ERR_NOT_FOUND = 70
ERR_UNEXPECTED = 0


# ---------------------------------------------------------------------------
# Credentials
# ---------------------------------------------------------------------------

def subsonic_username() -> str:
    return db.get_setting("subsonic_username", "") or auth.admin_username()


def set_subsonic_credentials(username: str, password: str) -> None:
    db.set_setting("subsonic_username", username.strip())
    db.set_setting("subsonic_password", password)


def has_subsonic_password() -> bool:
    return bool(db.get_setting("subsonic_password", ""))


def _check_credentials(username: str, password: str) -> bool:
    """Constant-time check against the Subsonic credential."""
    expected_user = subsonic_username()
    expected_pwd = db.get_setting("subsonic_password", "")
    if not expected_pwd:
        # Not configured: fall back to the admin credential, which means
        # only the plaintext-password form of the spec can work.
        expected_pwd = ""
    user_ok = secrets.compare_digest(username or "", expected_user)
    pwd_ok = bool(expected_pwd) and secrets.compare_digest(password or "", expected_pwd)
    return user_ok and pwd_ok


def _authenticate() -> bool:
    """Validate Subsonic auth params from the query string."""
    username = request.args.get("u", "")
    password = request.args.get("p", "")
    token = request.args.get("t", "")
    salt = request.args.get("s", "")

    if password.startswith("enc:"):
        try:
            password = bytes.fromhex(password[4:]).decode("utf-8")
        except (ValueError, UnicodeDecodeError):
            return False

    if token:
        if not salt:
            return False
        expected_pwd = db.get_setting("subsonic_password", "")
        if not expected_pwd:
            return False
        digest = hashlib.md5((expected_pwd + salt).encode("utf-8")).hexdigest()
        user_ok = secrets.compare_digest(username or "", subsonic_username())
        return user_ok and secrets.compare_digest(digest, token)

    return _check_credentials(username, password)


# ---------------------------------------------------------------------------
# Response rendering
# ---------------------------------------------------------------------------

def _scalar(v) -> str:
    if isinstance(v, bool):
        return "true" if v else "false"
    return str(v)


def _render_xml(el, tag: str, value) -> None:
    """Render a payload value: scalars become attributes, dicts elements,
    lists become repeated elements with the same tag."""
    if isinstance(value, list):
        for item in value:
            _render_xml(el, tag, item)
        return
    if isinstance(value, dict):
        child = ET.SubElement(el, tag)
        for k, v in value.items():
            if isinstance(v, (dict, list)):
                _render_xml(child, k, v)
            elif v is not None:
                child.set(k, _scalar(v))
        return
    if value is not None:
        el.set(tag, _scalar(value))


def _respond(payload: dict | None = None, error: tuple[int, str] | None = None):
    """Build a Subsonic response in XML (default) or JSON (f=json)."""
    body = {"status": "ok"}
    if error:
        code, msg = error
        body = {"status": "failed", "error": {"code": code, "message": msg}}
    elif payload:
        body.update(payload)

    if request.args.get("f") == "json":
        return jsonify({"subsonic-response": {"version": API_VERSION, **body}})

    root = ET.Element(
        "subsonic-response",
        attrib={"xmlns": NS, "status": body["status"], "version": API_VERSION},
    )
    for k, v in body.items():
        if k == "status":
            continue
        if isinstance(v, (dict, list)):
            _render_xml(root, k, v)
    xml = ET.tostring(root, encoding="utf-8", xml_declaration=True)
    return Response(xml, mimetype="application/xml")


# ---------------------------------------------------------------------------
# Library views
# ---------------------------------------------------------------------------

def _library_tracks() -> list[dict]:
    """Every playable track (file on disk), deduped by artist+title."""
    rows, _ = db.search_tracks(limit=100000, only_downloaded=True, dedup=True)
    return [r for r in rows if r.get("file_path")]


def _artist_id(name: str) -> str:
    return "ar-" + base64.urlsafe_b64encode(name.encode("utf-8")).decode().rstrip("=")


def _album_id(artist: str, album: str) -> str:
    raw = f"{artist}\x00{album}".encode("utf-8")
    return "al-" + base64.urlsafe_b64encode(raw).decode().rstrip("=")


def _decode_id(value: str, prefix: str) -> str | None:
    if not value.startswith(prefix):
        return None
    raw = value[len(prefix):]
    try:
        return base64.urlsafe_b64decode(raw + "=" * (-len(raw) % 4)).decode("utf-8")
    except (ValueError, UnicodeDecodeError):
        return None


def _decode_album_id(value: str) -> tuple[str, str] | None:
    raw = _decode_id(value, "al-")
    if raw is None or "\x00" not in raw:
        return None
    artist, album = raw.split("\x00", 1)
    return artist, album


def _group_albums(tracks: list[dict]) -> dict[tuple[str, str], list[dict]]:
    albums: dict[tuple[str, str], list[dict]] = {}
    for t in tracks:
        key = (t.get("artist") or "Unknown Artist", t.get("album") or "Singles")
        albums.setdefault(key, []).append(t)
    return albums


def _song_payload(t: dict) -> dict:
    rel = t.get("file_path") or ""
    suffix = Path(rel).suffix.lower().lstrip(".") or "opus"
    artist = t.get("artist") or "Unknown Artist"
    album = t.get("album") or "Singles"
    duration = int(round(t.get("duration") or 0))
    return {
        "id": str(t["id"]),
        "parent": _album_id(artist, album),
        "isDir": False,
        "title": t.get("title") or "",
        "album": album,
        "artist": artist,
        "isVideo": False,
        "type": "music",
        "coverArt": _album_id(artist, album),
        "size": int(t.get("file_size") or 0),
        "suffix": suffix,
        "contentType": _mime_for(rel),
        "duration": duration,
        "path": rel,
        "albumId": _album_id(artist, album),
        "artistId": _artist_id(artist),
        "created": _iso(t.get("created_at")),
    }


def _album_payload(artist: str, album: str, tracks: list[dict],
                   with_songs: bool = False) -> dict:
    total = sum(int(round(t.get("duration") or 0)) for t in tracks)
    created = min((t.get("created_at") or "") for t in tracks) if tracks else ""
    payload = {
        "id": _album_id(artist, album),
        "name": album,
        "artist": artist,
        "artistId": _artist_id(artist),
        "coverArt": _album_id(artist, album),
        "songCount": len(tracks),
        "duration": total,
        "created": _iso(created),
        "playCount": 0,
    }
    if with_songs:
        payload["song"] = [_song_payload(t) for t in tracks]
    return payload


def _artist_payload(name: str, albums: dict) -> dict:
    return {
        "id": _artist_id(name),
        "name": name,
        "albumCount": len(albums),
        "coverArt": _album_id(name, next(iter(albums))) if albums else "",
    }


def _iso(value: str) -> str:
    """Convert our stored timestamps to Subsonic's ISO-8601 form."""
    if not value:
        return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    try:
        dt = datetime.fromisoformat(value.replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    except ValueError:
        return value


def _mime_for(rel: str) -> str:
    suffix = Path(rel).suffix.lower()
    return {
        ".mp3": "audio/mpeg",
        ".opus": "audio/ogg",
        ".ogg": "audio/ogg",
        ".m4a": "audio/mp4",
        ".flac": "audio/flac",
        ".webm": "audio/webm",
    }.get(suffix, "audio/mpeg")


def _resolve_file(track: dict) -> Path | None:
    lib = Path(LIBRARY).resolve()
    if not track.get("file_path"):
        return None
    fp = (lib / track["file_path"]).resolve()
    if not fp.is_relative_to(lib) or not fp.exists():
        return None
    return fp


# ---------------------------------------------------------------------------
# Endpoints
# ---------------------------------------------------------------------------

@bp.route("/rest/<method>", methods=["GET", "POST"])
@bp.route("/rest/<method>.view", methods=["GET", "POST"])
def subsonic_endpoint(method: str):
    if method not in HANDLERS:
        if not _authenticate():
            return _respond(error=(ERR_AUTH, "Wrong username or password"))
        return _respond(error=(ERR_NOT_FOUND, f"Unknown method: {method}"))
    if not _authenticate():
        return _respond(error=(ERR_AUTH, "Wrong username or password"))
    try:
        return HANDLERS[method]()
    except Exception as e:  # never leak a traceback to a media client
        log.exception("subsonic %s failed", method)
        return _respond(error=(ERR_UNEXPECTED, str(e)[:200]))


def _ping():
    return _respond({"ping": {}})


def _get_license():
    return _respond({"license": {"valid": True}})


def _get_music_folders():
    return _respond({
        "musicFolders": {"musicFolder": [{"id": 1, "name": "Library"}]}
    })


def _get_indexes():
    tracks = _library_tracks()
    artists = sorted({t.get("artist") or "Unknown Artist" for t in tracks},
                     key=str.casefold)
    groups: dict[str, list[dict]] = {}
    for name in artists:
        key = name[0].upper() if name and name[0].isalpha() else "#"
        groups.setdefault(key, []).append({"id": _artist_id(name), "name": name})
    return _respond({
        "indexes": {
            "ignoredArticles": "The El La Los Las Le Les",
            "lastModified": int(datetime.now(timezone.utc).timestamp() * 1000),
            "index": [{"name": k, "artist": v} for k, v in sorted(groups.items())],
        }
    })


def _get_artists():
    tracks = _library_tracks()
    albums = _group_albums(tracks)
    by_artist: dict[str, dict] = {}
    for (artist, album), items in albums.items():
        by_artist.setdefault(artist, {})[album] = items

    groups: dict[str, list[dict]] = {}
    for name in sorted(by_artist, key=str.casefold):
        payload = _artist_payload(name, by_artist[name])
        key = name[0].upper() if name and name[0].isalpha() else "#"
        groups.setdefault(key, []).append(payload)

    return _respond({
        "artists": {
            "ignoredArticles": "The El La Los Las Le Les",
            "index": [{"name": k, "artist": v} for k, v in sorted(groups.items())],
        }
    })


def _get_artist():
    artist_id = request.args.get("id", "")
    name = _decode_id(artist_id, "ar-")
    if name is None:
        return _respond(error=(ERR_MISSING_PARAM, "Required parameter is missing: id"))
    albums = {k[1]: v for k, v in _group_albums(_library_tracks()).items() if k[0] == name}
    if not albums:
        return _respond(error=(ERR_NOT_FOUND, "Artist not found"))
    payload = _artist_payload(name, albums)
    payload["album"] = [_album_payload(name, album, items)
                        for album, items in sorted(albums.items(),
                                                   key=lambda kv: str.casefold(kv[0]))]
    return _respond({"artist": payload})


def _get_album():
    raw = _decode_album_id(request.args.get("id", ""))
    if raw is None:
        return _respond(error=(ERR_MISSING_PARAM, "Required parameter is missing: id"))
    artist, album = raw
    items = [t for t in _library_tracks()
             if (t.get("artist") or "Unknown Artist") == artist
             and (t.get("album") or "Singles") == album]
    if not items:
        return _respond(error=(ERR_NOT_FOUND, "Album not found"))
    return _respond({"album": _album_payload(artist, album, items, with_songs=True)})


def _get_song():
    try:
        track_id = int(request.args.get("id", ""))
    except ValueError:
        return _respond(error=(ERR_MISSING_PARAM, "Required parameter is missing: id"))
    track = db.get_track(track_id)
    if not track or not track.get("file_path"):
        return _respond(error=(ERR_NOT_FOUND, "Song not found"))
    return _respond({"song": _song_payload(track)})


def _get_album_list():
    """Legacy getAlbumList: same data, but children carry v1 child fields."""
    children = []
    for album in _get_album_list2_data():
        children.append({
            "id": album["id"],
            "parent": album["artistId"],
            "isDir": True,
            "title": album["name"],
            "album": album["name"],
            "artist": album["artist"],
            "coverArt": album["coverArt"],
            "songCount": album["songCount"],
            "duration": album["duration"],
            "created": album["created"],
        })
    return _respond({"albumList": {"album": children}})


def _get_album_list2_data() -> list[dict]:
    """Shared album-list selection used by both v1 and v2 endpoints."""
    list_type = request.args.get("type", "alphabeticalByName")
    size = min(int(request.args.get("size", 50) or 50), 500)
    offset = int(request.args.get("offset", 0) or 0)
    albums = _group_albums(_library_tracks())
    entries = [(k[0], k[1], v) for k, v in albums.items()]

    if list_type == "newest":
        entries.sort(key=lambda e: min(t.get("created_at") or "" for t in e[2]),
                     reverse=True)
    elif list_type == "recent":
        entries.sort(key=lambda e: max(t.get("created_at") or "" for t in e[2]),
                     reverse=True)
    elif list_type in ("frequent", "recentlyPlayed"):
        plays = {t["id"]: 0 for _, _, items in entries for t in items}
        for t in _recent_plays(limit=2000):
            plays[t["track_id"]] = plays.get(t["track_id"], 0) + 1
        entries.sort(key=lambda e: sum(plays.get(t["id"], 0) for t in e[2]),
                     reverse=True)
    elif list_type == "random":
        import random
        random.shuffle(entries)
    else:
        entries.sort(key=lambda e: (str.casefold(e[1]), str.casefold(e[0])))

    page = entries[offset:offset + size]
    return [_album_payload(a, al, items) for a, al, items in page]


def _get_album_list2():
    return _respond({"albumList2": {"album": _get_album_list2_data()}})


def _get_genres():
    return _respond({"genres": {"genre": []}})


def _get_songs_by_genre():
    return _respond({"songsByGenre": {"song": []}})


def _search3():
    """Subsonic search3.

    An empty query is a full-library listing, paged with songOffset /
    songCount. Subtracks probes exactly that (`query=""`, songCount=1) to
    decide whether it can sync songs 500 per request instead of one
    getAlbum call per album — so this must return songs, not nothing.
    """
    raw_query = request.args.get("query", "") or ""
    # Clients signal "everything" as an empty string or a pair of quotes.
    query = raw_query.strip().strip('"').strip("'").strip().casefold()

    song_count = min(int(request.args.get("songCount", 50) or 50), 500)
    album_count = min(int(request.args.get("albumCount", 20) or 20), 500)
    artist_count = min(int(request.args.get("artistCount", 20) or 20), 500)
    song_offset = max(int(request.args.get("songOffset", 0) or 0), 0)
    album_offset = max(int(request.args.get("albumOffset", 0) or 0), 0)
    artist_offset = max(int(request.args.get("artistOffset", 0) or 0), 0)

    tracks = _library_tracks()

    if not query:
        page = tracks[song_offset:song_offset + song_count]
        return _respond({"searchResult3": {
            "song": [_song_payload(t) for t in page],
        }})

    songs = []
    albums = []
    artists = []
    seen_albums = set()
    seen_artists = set()
    all_albums = _group_albums(tracks)

    for t in tracks:
        hay = f"{t.get('artist','')} {t.get('title','')} {t.get('album','')}".casefold()
        if query not in hay:
            continue
        songs.append(_song_payload(t))
        artist = t.get("artist") or "Unknown Artist"
        album = t.get("album") or "Singles"
        if artist not in seen_artists:
            seen_artists.add(artist)
            albums_of_artist = {k[1]: v for k, v in all_albums.items() if k[0] == artist}
            artists.append(_artist_payload(artist, albums_of_artist))
        key = (artist, album)
        if key not in seen_albums:
            seen_albums.add(key)
            albums.append(_album_payload(artist, album, all_albums.get(key, [])))

    return _respond({"searchResult3": {
        "artist": artists[artist_offset:artist_offset + artist_count],
        "album": albums[album_offset:album_offset + album_count],
        "song": songs[song_offset:song_offset + song_count],
    }})


def _get_random_songs():
    size = min(int(request.args.get("size", 10) or 10), 500)
    import random
    tracks = _library_tracks()
    sample = random.sample(tracks, min(size, len(tracks))) if tracks else []
    return _respond({"randomSongs": {"song": [_song_payload(t) for t in sample]}})


def _stream():
    try:
        track_id = int(request.args.get("id", ""))
    except ValueError:
        return _respond(error=(ERR_MISSING_PARAM, "Required parameter is missing: id"))
    track = db.get_track(track_id)
    fp = _resolve_file(track) if track else None
    if not fp:
        return _respond(error=(ERR_NOT_FOUND, "Song not found"))
    # Content sniffing: files carry a .opus suffix but are often MP3.
    with open(fp, "rb") as f:
        head = f.read(3)
    if head == b"ID3" or (head[:1] and head[0] == 0xFF):
        mime = "audio/mpeg"
    else:
        mime = "audio/ogg"
    return flask.send_file(str(fp), mimetype=mime, conditional=True)


def _download():
    return _stream()


def _get_cover_art():
    raw = _decode_album_id(request.args.get("id", ""))
    if raw is None:
        return _respond(error=(ERR_MISSING_PARAM, "Required parameter is missing: id"))
    artist, album = raw
    tracks = [t for t in _library_tracks()
              if (t.get("artist") or "Unknown Artist") == artist
              and (t.get("album") or "Singles") == album]
    if not tracks:
        return _respond(error=(ERR_NOT_FOUND, "Cover art not found"))
    for t in tracks:
        fp = _resolve_file(t)
        if not fp:
            continue
        data = _read_embedded_cover(fp)
        if data:
            return _image_response(data)
    # The pipeline doesn't embed art for most tracks — fetch and cache it.
    data = _cached_or_fetch_cover(artist, album)
    if data:
        return _image_response(data)
    return _respond(error=(ERR_NOT_FOUND, "Cover art not found"))


def _image_response(data: bytes):
    mime = "image/png" if data[:8] == b"\x89PNG\r\n\x1a\n" else "image/jpeg"
    resp = Response(data, mimetype=mime)
    resp.headers["Cache-Control"] = "public, max-age=604800"
    return resp


def _cover_cache_path(artist: str, album: str) -> Path:
    key = hashlib.sha1(f"{artist}\x00{album}".encode("utf-8")).hexdigest()
    return Path(LIBRARY) / ".cover_cache" / f"{key}.jpg"


def _cached_or_fetch_cover(artist: str, album: str) -> bytes | None:
    """Return cached art, else look it up on iTunes and cache it.

    Covers are cosmetic: any failure (offline, no match) simply yields
    no art instead of an error the client would surface.
    """
    path = _cover_cache_path(artist, album)
    try:
        if path.exists() and path.stat().st_size > 0:
            return path.read_bytes()
    except OSError:
        pass

    data = _fetch_itunes_cover(artist, album)
    if not data:
        return None
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(".tmp")
        tmp.write_bytes(data)
        tmp.replace(path)
    except OSError as e:
        log.debug("cover cache write failed: %s", e)
    return data


def _fetch_itunes_cover(artist: str, album: str) -> bytes | None:
    """Look up album art on iTunes, tolerating flaky TLS/network.

    Tries the full album name first, then a parenthetical-stripped
    variant, then the artist alone; any failure just moves on.
    """
    import re
    import requests

    bare_album = re.sub(r"[\(\[][^\)\]]*[\)\]]", " ", album).strip()
    terms = [
        (f"{artist} {album}", "album"),
        (f"{artist} {bare_album}", "album"),
        (f"{artist} {bare_album}", "song"),
        (artist, "album"),
    ]
    seen = set()
    for term, entity in terms:
        if term in seen:
            continue
        seen.add(term)
        try:
            r = requests.get(
                "https://itunes.apple.com/search",
                params={"term": term, "entity": entity, "limit": 3},
                timeout=10,
            )
            r.raise_for_status()
            results = r.json().get("results") or []
        except Exception as e:
            log.debug("itunes cover lookup failed for %r: %s", term, e)
            continue
        for item in results:
            url = item.get("artworkUrl100") or item.get("artworkUrl60")
            if not url:
                continue
            url = url.replace("100x100bb", "600x600bb").replace("60x60bb", "600x600bb")
            try:
                img = requests.get(url, timeout=12)
                img.raise_for_status()
            except Exception as e:
                log.debug("itunes cover download failed: %s", e)
                continue
            if img.content[:3] == b"\xff\xd8\xff" or img.content[:8] == b"\x89PNG\r\n\x1a\n":
                return img.content
    return None


def _read_embedded_cover(fp: Path) -> bytes | None:
    """Extract embedded art (ID3 APIC or Vorbis METADATA_BLOCK_PICTURE)."""
    try:
        import mutagen
        f = mutagen.File(str(fp))
    except Exception:
        return None
    if f is None:
        return None
    tags = getattr(f, "tags", None)
    if not tags:
        return None
    # ID3 APIC
    try:
        for key in tags.keys():
            if str(key).startswith("APIC"):
                return bytes(tags[key].data)
    except Exception:
        pass
    # Vorbis comment picture
    try:
        from mutagen.flac import Picture
        pics = getattr(f, "pictures", None)
        if pics:
            return bytes(pics[0].data)
        raw = tags.get("metadata_block_picture")
        if raw:
            val = raw[0] if isinstance(raw, list) else raw
            return bytes(Picture(base64.b64decode(val)).data)
    except Exception:
        pass
    return None


def _scrobble():
    try:
        track_id = int(request.args.get("id", ""))
    except ValueError:
        return _respond(error=(ERR_MISSING_PARAM, "Required parameter is missing: id"))
    if request.args.get("submission", "true") != "false":
        db.record_play(track_id)
    return _respond({})


# ---- stars ----

def _user() -> str:
    return request.args.get("u", "")


def _star_ids_from_request() -> list[str]:
    return [v for v in (request.args.get("id"),
                        request.args.get("albumId"),
                        request.args.get("artistId")) if v]


def _star():
    ids = _star_ids_from_request()
    if not ids:
        return _respond(error=(ERR_MISSING_PARAM, "Required parameter is missing: id"))
    now = datetime.now(timezone.utc).isoformat()
    with db.tx() as conn:
        for item in ids:
            conn.execute(
                "INSERT OR REPLACE INTO subsonic_stars (user, item_id, created_at)"
                " VALUES (?, ?, ?)",
                (_user(), item, now),
            )
    return _respond({})


def _unstar():
    ids = _star_ids_from_request()
    if not ids:
        return _respond(error=(ERR_MISSING_PARAM, "Required parameter is missing: id"))
    with db.tx() as conn:
        for item in ids:
            conn.execute(
                "DELETE FROM subsonic_stars WHERE user=? AND item_id=?",
                (_user(), item),
            )
    return _respond({})


def _starred_ids() -> list[tuple[str, str]]:
    with db.tx() as conn:
        rows = conn.execute(
            "SELECT item_id, created_at FROM subsonic_stars WHERE user=?"
            " ORDER BY created_at DESC",
            (_user(),),
        ).fetchall()
    return [(r["item_id"], r["created_at"]) for r in rows]


def _get_starred2():
    tracks = {str(t["id"]): t for t in _library_tracks()}
    albums = _group_albums(_library_tracks())
    songs, album_entries, artists = [], [], []
    seen_albums, seen_artists = set(), set()
    for item_id, created in _starred_ids():
        if item_id in tracks:
            payload = _song_payload(tracks[item_id])
            payload["starred"] = _iso(created)
            songs.append(payload)
        elif item_id.startswith("al-"):
            raw = _decode_album_id(item_id)
            if not raw or raw not in albums or item_id in seen_albums:
                continue
            seen_albums.add(item_id)
            payload = _album_payload(raw[0], raw[1], albums[raw])
            payload["starred"] = _iso(created)
            album_entries.append(payload)
        elif item_id.startswith("ar-"):
            name = _decode_id(item_id, "ar-")
            if not name or item_id in seen_artists:
                continue
            artist_albums = {k[1]: v for k, v in albums.items() if k[0] == name}
            if not artist_albums:
                continue
            seen_artists.add(item_id)
            payload = _artist_payload(name, artist_albums)
            payload["starred"] = _iso(created)
            artists.append(payload)
    return _respond({"starred2": {
        "artist": artists, "album": album_entries, "song": songs,
    }})


# ---- play queue ----

def _save_play_queue():
    ids = request.args.getlist("id")
    if not ids:
        raw = request.args.get("id", "")
        ids = [i for i in raw.split(",") if i]
    current = request.args.get("current", "")
    try:
        position = int(request.args.get("position", 0) or 0)
    except ValueError:
        position = 0
    now = datetime.now(timezone.utc).isoformat()
    with db.tx() as conn:
        conn.execute(
            "INSERT OR REPLACE INTO subsonic_play_queue"
            " (user, track_ids, current_id, position, updated_at)"
            " VALUES (?, ?, ?, ?, ?)",
            (_user(), ",".join(ids), current, position, now),
        )
    return _respond({})


def _get_play_queue():
    with db.tx() as conn:
        row = conn.execute(
            "SELECT track_ids, current_id, position, updated_at"
            " FROM subsonic_play_queue WHERE user=?",
            (_user(),),
        ).fetchone()
    if not row:
        return _respond({})
    wanted = [i for i in (row["track_ids"] or "").split(",") if i]
    by_id = {str(t["id"]): t for t in _library_tracks()}
    songs = [_song_payload(by_id[i]) for i in wanted if i in by_id]
    return _respond({"playQueue": {
        "current": row["current_id"],
        "position": row["position"],
        "username": _user(),
        "changed": _iso(row["updated_at"]),
        "changedBy": "server",
        "song": songs,
    }})


# ---- info / discovery ----

def _get_artist_info2():
    name = _decode_id(request.args.get("id", ""), "ar-")
    if name is None:
        return _respond(error=(ERR_MISSING_PARAM, "Required parameter is missing: id"))
    albums = {k[1]: v for k, v in _group_albums(_library_tracks()).items() if k[0] == name}
    similar = []
    if albums:
        for (other, _album_name), other_albums in _group_albums(_library_tracks()).items():
            if other == name:
                continue
            similar.append(_artist_payload(other, other_albums))
            if len(similar) >= 5:
                break
    return _respond({"artistInfo2": {
        "biography": "",
        "musicBrainzId": "",
        "lastFmUrl": "",
        # Empty, not the coverArt id: this field expects a URL and clients
        # would render a broken image otherwise. They fetch getCoverArt.
        "smallImageUrl": "",
        "mediumImageUrl": "",
        "largeImageUrl": "",
        "similarArtist": similar,
    }})


def _get_album_info2():
    raw = _decode_album_id(request.args.get("id", ""))
    if raw is None:
        return _respond(error=(ERR_MISSING_PARAM, "Required parameter is missing: id"))
    return _respond({"albumInfo": {"notes": "", "musicBrainzId": "",
                                   "lastFmUrl": "", "smallImageUrl": "",
                                   "mediumImageUrl": "", "largeImageUrl": ""}})


def _get_lyrics():
    return _respond({"lyrics": {"artist": "", "title": "", "value": ""}})


def _get_top_songs():
    artist = request.args.get("artist", "")
    limit = min(int(request.args.get("count", 50) or 50), 500)
    counts: dict[int, int] = {}
    for play in _recent_plays(limit=5000):
        counts[play["track_id"]] = counts.get(play["track_id"], 0) + 1
    tracks = _library_tracks()
    if artist:
        tracks = [t for t in tracks if (t.get("artist") or "") == artist]
    tracks.sort(key=lambda t: counts.get(t["id"], 0), reverse=True)
    return _respond({"topSongs": {"song": [_song_payload(t) for t in tracks[:limit]]}})


def _get_similar_songs2():
    try:
        track_id = int(request.args.get("id", ""))
    except ValueError:
        return _respond(error=(ERR_MISSING_PARAM, "Required parameter is missing: id"))
    track = db.get_track(track_id)
    if not track:
        return _respond(error=(ERR_NOT_FOUND, "Song not found"))
    artist = track.get("artist") or ""
    count = min(int(request.args.get("count", 50) or 50), 500)
    same = [t for t in _library_tracks()
            if (t.get("artist") or "") == artist and t["id"] != track_id][:count]
    return _respond({"similarSongs2": {"song": [_song_payload(t) for t in same]}})


def _get_music_directory():
    raw = request.args.get("id", "")
    if raw in ("", "1"):
        artists = sorted({t.get("artist") or "Unknown Artist"
                          for t in _library_tracks()}, key=str.casefold)
        return _respond({"directory": {
            "id": "1", "name": "Library",
            "child": [{"id": _artist_id(a), "parent": "1", "isDir": True,
                       "title": a, "album": "", "artist": a, "name": a}
                      for a in artists],
        }})
    if raw.startswith("ar-"):
        name = _decode_id(raw, "ar-")
        if name is None:
            return _respond(error=(ERR_NOT_FOUND, "Directory not found"))
        albums = {k[1]: v for k, v in _group_albums(_library_tracks()).items() if k[0] == name}
        return _respond({"directory": {
            "id": raw, "parent": "1", "name": name,
            "child": [{"id": _album_id(name, album), "parent": raw,
                       "isDir": True, "title": album, "album": album,
                       "artist": name, "name": album}
                      for album in sorted(albums, key=str.casefold)],
        }})
    raw_album = _decode_album_id(raw)
    if raw_album:
        artist, album = raw_album
        items = [t for t in _library_tracks()
                 if (t.get("artist") or "Unknown Artist") == artist
                 and (t.get("album") or "Singles") == album]
        return _respond({"directory": {
            "id": raw, "parent": _artist_id(artist), "name": album,
            "child": [_song_payload(t) for t in items],
        }})
    return _respond(error=(ERR_NOT_FOUND, "Directory not found"))


ALL_TRACKS_PLAYLIST_ID = "all-tracks"


def _all_tracks_playlist_payload() -> dict:
    tracks = _library_tracks()
    duration = sum(int(round(t.get("duration") or 0)) for t in tracks)
    created = min((t.get("created_at") or "") for t in tracks) if tracks else ""
    return {
        "id": ALL_TRACKS_PLAYLIST_ID,
        "name": "All tracks",
        "comment": "Every song in the library",
        "songCount": len(tracks),
        "duration": duration,
        "created": _iso(created),
        "changed": _iso(created),
        "owner": subsonic_username(),
        "public": True,
    }


def _get_playlists():
    # One synthetic playlist covering the whole library: clients can bulk
    # download it in a single action, and it doubles as a flat song list.
    return _respond({"playlists": {"playlist": [_all_tracks_playlist_payload()]}})


def _get_playlist():
    playlist_id = request.args.get("id", "")
    if playlist_id != ALL_TRACKS_PLAYLIST_ID:
        return _respond(error=(ERR_NOT_FOUND, "Playlist not found"))
    payload = _all_tracks_playlist_payload()
    payload["entry"] = [_song_payload(t) for t in _library_tracks()]
    return _respond({"playlist": payload})


def _get_now_playing():
    return _respond({"nowPlaying": {}})


def _get_scan_status():
    return _respond({"scanStatus": {
        "scanning": False,
        "count": len(_library_tracks()),
    }})


def _start_scan():
    return _respond({"scanStatus": {"scanning": False, "count": len(_library_tracks())}})


def _recent_plays(limit: int = 50) -> list[dict]:
    try:
        return db.recent_plays(limit)
    except Exception:
        return []


HANDLERS = {
    "ping": _ping,
    "getLicense": _get_license,
    "getMusicFolders": _get_music_folders,
    "getIndexes": _get_indexes,
    "getArtists": _get_artists,
    "getArtist": _get_artist,
    "getAlbum": _get_album,
    "getSong": _get_song,
    "getAlbumList2": _get_album_list2,
    "getAlbumList": _get_album_list,
    "getGenres": _get_genres,
    "getSongsByGenre": _get_songs_by_genre,
    "search3": _search3,
    "search2": _search3,
    "getRandomSongs": _get_random_songs,
    "stream": _stream,
    "download": _download,
    "getCoverArt": _get_cover_art,
    "scrobble": _scrobble,
    "star": _star,
    "unstar": _unstar,
    "getStarred2": _get_starred2,
    "getStarred": _get_starred2,
    "getPlaylists": _get_playlists,
    "getPlaylist": _get_playlist,
    "getArtistInfo2": _get_artist_info2,
    "getArtistInfo": _get_artist_info2,
    "getAlbumInfo2": _get_album_info2,
    "getAlbumInfo": _get_album_info2,
    "getLyrics": _get_lyrics,
    "getTopSongs": _get_top_songs,
    "getSimilarSongs2": _get_similar_songs2,
    "getSimilarSongs": _get_similar_songs2,
    "getMusicDirectory": _get_music_directory,
    "getNowPlaying": _get_now_playing,
    "savePlayQueue": _save_play_queue,
    "getPlayQueue": _get_play_queue,
    "getScanStatus": _get_scan_status,
    "startScan": _start_scan,
}


# ---------------------------------------------------------------------------
# Credential management (web UI — session auth, not Subsonic auth)
# ---------------------------------------------------------------------------

@bp.route("/api/subsonic/config", methods=["GET", "POST"])
def api_subsonic_config():
    if request.method == "GET":
        return jsonify({
            "username": subsonic_username(),
            "password_set": has_subsonic_password(),
            "enabled": has_subsonic_password(),
        })

    data = request.get_json() or {}
    username = (data.get("username") or "").strip()
    password = data.get("password") or ""
    if not username:
        return jsonify({"error": "username is required"}), 400
    if len(password) < auth.MIN_PASSWORD_LEN:
        return jsonify({"error": f"password must be at least {auth.MIN_PASSWORD_LEN} chars"}), 400
    set_subsonic_credentials(username, password)
    return jsonify({"ok": True, "username": username})
