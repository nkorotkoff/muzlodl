"""Settings and doctor routes."""
from __future__ import annotations

import json
import logging

from flask import Blueprint, jsonify, request

from . import auth, db

log = logging.getLogger(__name__)

bp = Blueprint("settings", __name__)


@bp.route("/api/settings")
def api_get_settings():
    settings = db.get_all_settings()
    # Never expose secrets: the admin password hash and the Subsonic
    # password (stored plaintext so token auth can be verified).
    settings.pop("password", None)
    settings.pop("subsonic_password", None)
    settings["admin_username"] = auth.admin_username()
    return jsonify(settings)


@bp.route("/api/settings", methods=["PUT"])
def api_set_settings():
    data = request.get_json()
    if not data:
        return jsonify({"error": "no JSON body"}), 400
    # Password is managed separately: non-empty means "change it", and it is
    # stored hashed. Username is a distinct setting.
    pwd = data.pop("password", "")
    # Subsonic credentials are likewise managed by their own endpoint —
    # never let a bulk settings write clobber them.
    data.pop("subsonic_password", None)
    data.pop("subsonic_username", None)
    if pwd:
        if len(pwd) < auth.MIN_PASSWORD_LEN:
            return jsonify({"error": f"password must be at least {auth.MIN_PASSWORD_LEN} chars"}), 400
        db.set_setting("password", auth.hash_password(pwd))
    if data.get("admin_username"):
        username = str(data["admin_username"]).strip()
        if not username:
            return jsonify({"error": "username cannot be empty"}), 400
        db.set_setting("admin_username", username)
        data.pop("admin_username")
    db.set_all_settings(data)
    return jsonify({"ok": True})


def _resolve_sources_for_chain(settings: dict) -> list:
    """Return the effective source chain: auto (default) or manual list."""
    from ..config import Config as _Cfg
    cfg = _Cfg.from_env()
    if settings.get("sources_auto", "true") == "true":
        return list(cfg.enabled_sources)
    if settings.get("sources"):
        try:
            lst = json.loads(settings["sources"])
            if lst:
                return lst
        except (json.JSONDecodeError, TypeError):
            pass
    return list(cfg.enabled_sources)


@bp.route("/api/doctor")
def api_doctor():
    """Run source health check (doctor). Only tests sources in the
    current chain (plus itunes, used as metadata enricher).
    """
    from ..config import Config
    from ..doctor import run_doctor

    cfg = Config.from_env()
    settings = db.get_all_settings()
    enabled = _resolve_sources_for_chain(settings)
    # Always include itunes — it's the metadata enricher, not an audio source
    test_names = list(dict.fromkeys([*enabled, "itunes"]))

    results = run_doctor(cfg, only=test_names)
    data = []
    for name, h in sorted(results.items()):
        data.append({
            "name": name,
            "available": h.available,
            "can_download": h.can_download,
            "latency_ms": h.latency_ms,
            "status": h.status,
            "reason": h.reason or "",
        })
    return jsonify({"sources": data})
