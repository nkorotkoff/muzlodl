"""Spotify sync API: status, manual run, source management."""
from __future__ import annotations

import logging

from flask import Blueprint, jsonify, request

from ..spotify import SpotifyError
from ..spotify.client import (
    SpotifyClient,
    clear_dc_cookie,
    load_dc_cookie,
    parse_source,
    save_dc_cookie,
)
from ..spotify import sync as sp_sync
from . import db

log = logging.getLogger(__name__)

bp = Blueprint("spotify", __name__)


def _client() -> SpotifyClient:
    cookie = load_dc_cookie()
    if not cookie:
        raise SpotifyError("SPOTIFY_DC is not configured")
    return SpotifyClient(cookie)


def _error(message: str, status: int = 400):
    return jsonify({"error": message}), status


@bp.route("/api/spotify/status")
def api_spotify_status():
    from . import spotify_watcher

    payload = sp_sync.status_snapshot()
    payload.update(spotify_watcher.status())
    return jsonify(payload)


@bp.route("/api/spotify/cookie", methods=["POST"])
def api_spotify_set_cookie():
    """Save the sp_dc cookie from the settings UI and verify it right away.

    The cookie is written to ~/.config/music-spotify/env (chmod 600), not
    to the settings table, so DB backups never contain the credential.
    """
    data = request.get_json(silent=True) or {}
    cookie = (data.get("cookie") or "").strip()
    if not cookie:
        return _error("cookie is required")
    if len(cookie) < 40:
        return _error("this does not look like an sp_dc cookie")

    path = save_dc_cookie(cookie)
    out = {"ok": True, "path": str(path), "verified": False, "error": ""}
    try:
        me = SpotifyClient(cookie).me()
        db.set_setting("spotify_account", f"{me['name']}|{me['product']}")
        out.update({
            "verified": True,
            "account": {"name": me["name"], "product": me["product"]},
        })
    except SpotifyError as e:
        out["error"] = str(e)
    except Exception as e:  # network hiccup: saved, just unverified
        out["error"] = f"check failed: {e}"
    return jsonify(out)


@bp.route("/api/spotify/cookie", methods=["DELETE"])
def api_spotify_delete_cookie():
    removed = clear_dc_cookie()
    db.set_setting("spotify_account", "")
    return jsonify({"ok": True, "removed": removed})


@bp.route("/api/spotify/check", methods=["POST"])
def api_spotify_check():
    """Validate the cookie and report what the token can actually read."""
    try:
        client = _client()
        me = client.me()
        counts = client.counts()
    except SpotifyError as e:
        return _error(str(e), 400)
    except Exception as e:  # network/format surprises -> readable message
        log.warning("spotify check failed: %s", e)
        return _error(f"check failed: {e}", 502)
    db.set_setting("spotify_account", f"{me['name']}|{me['product']}")
    return jsonify({"ok": True, "me": me, "counts": counts})


@bp.route("/api/spotify/sync", methods=["POST"])
def api_spotify_sync():
    from . import spotify_watcher

    data = request.get_json(silent=True) or {}
    limit = data.get("limit")
    try:
        limit = int(limit) if limit is not None else None
    except (TypeError, ValueError):
        return _error("limit must be a number")
    if not load_dc_cookie():
        return _error("SPOTIFY_DC is not configured")
    if not spotify_watcher.start_async("manual", limit=limit):
        return jsonify({"error": "sync already running"}), 409
    return jsonify({"started": True})


@bp.route("/api/spotify/playlists")
def api_spotify_playlists():
    try:
        items = _client().playlists()
    except SpotifyError as e:
        return _error(str(e))
    except Exception as e:
        return _error(f"could not list playlists: {e}", 502)
    return jsonify({"playlists": items})


@bp.route("/api/spotify/sources")
def api_spotify_sources():
    return jsonify({"sources": sp_sync.get_sources()})


@bp.route("/api/spotify/sources", methods=["POST"])
def api_spotify_add_source():
    data = request.get_json(silent=True) or {}
    raw = (data.get("url") or data.get("source") or "").strip()
    if not raw and data.get("kind") and data.get("ext_id"):
        kind, ext_id = str(data["kind"]), str(data["ext_id"])
    else:
        try:
            kind, ext_id = parse_source(raw)
        except SpotifyError as e:
            return _error(str(e))

    name = (data.get("name") or "").strip()
    if not name:
        if kind == "liked":
            name = "Liked Songs"
        else:
            try:
                name = _client().playlist_name(ext_id)
            except SpotifyError:
                name = ""  # added anyway; UI shows the id
    source = sp_sync.add_source(kind, ext_id, name or ext_id)
    return jsonify({"ok": True, "source": source})


@bp.route("/api/spotify/sources/<int:source_id>", methods=["PATCH"])
def api_spotify_update_source(source_id: int):
    data = request.get_json(silent=True) or {}
    if "enabled" not in data:
        return _error("enabled is required")
    if not sp_sync.set_enabled(source_id, bool(data["enabled"])):
        return _error("source not found", 404)
    return jsonify({"ok": True})


@bp.route("/api/spotify/sources/<int:source_id>", methods=["DELETE"])
def api_spotify_delete_source(source_id: int):
    if not sp_sync.remove_source(source_id):
        return _error("source not found", 404)
    return jsonify({"ok": True})
