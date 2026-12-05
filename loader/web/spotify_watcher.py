"""Background Spotify sync: scheduled runs + a manual trigger.

Mirrors `sync_queue.cloud_watcher`: a daemon thread inside the web process
plus a lock so a manual "Sync now" and the timer never overlap.
"""
from __future__ import annotations

import logging
import threading
import time

from ..spotify.sync import get_sources, run_sync
from . import db

log = logging.getLogger(__name__)

_lock = threading.Lock()
_started_at = 0.0
_state = {"running": False, "last": None, "last_error": ""}
_WAKE = 60  # seconds; how often the loop re-reads settings


def is_running() -> bool:
    with _lock:
        return _state["running"]


def last_result() -> dict | None:
    with _lock:
        return _state["last"]


def run_once(trigger: str = "manual", *, dry_run: bool = False,
             limit: int | None = None) -> dict:
    """Run one sync pass. Returns the summary (never raises)."""
    global _started_at
    with _lock:
        if _state["running"]:
            return {"ok": False, "error": "sync already running", "sources": []}
        _state["running"] = True
        _started_at = time.time()
    try:
        result = run_sync(trigger, dry_run=dry_run, limit=limit)
        with _lock:
            _state["last"] = result
            _state["last_error"] = "" if result.get("ok") else result.get("error", "")
        return result
    except Exception as e:  # a bad cookie/API change must not kill the thread
        log.exception("spotify sync failed")
        with _lock:
            _state["last_error"] = str(e)
        return {"ok": False, "error": str(e), "sources": []}
    finally:
        with _lock:
            _state["running"] = False


def start_async(trigger: str = "manual", *, limit: int | None = None) -> bool:
    """Kick off a sync in a daemon thread. False when one is already running."""
    if is_running():
        return False
    threading.Thread(
        target=run_once, kwargs={"trigger": trigger, "limit": limit}, daemon=True
    ).start()
    return True


def status() -> dict:
    with _lock:
        return {
            "running": _state["running"],
            "last": _state["last"],
            "last_error": _state["last_error"],
            "started_at": (_started_at if _state["running"] else 0),
        }


def _interval_seconds() -> int:
    try:
        hours = float(db.get_setting("spotify_interval_hours", "6") or 6)
    except ValueError:
        hours = 6
    return max(0, int(hours * 3600))


def spotify_watcher() -> None:
    """Auto-sync loop. Disabled when the cookie or sources are absent."""
    from ..spotify.client import load_dc_cookie

    time.sleep(60)  # let the app finish starting
    last_run = 0.0
    while True:
        try:
            interval = _interval_seconds()
            due = interval > 0 and (time.time() - last_run) >= interval
            autosync_on = db.get_setting("spotify_autosync", "on") != "off"
            if (due and autosync_on and load_dc_cookie()
                    and get_sources(only_enabled=True) and not is_running()):
                log.info("spotify: scheduled sync (interval %.1fh)", interval / 3600)
                run_once("auto")
                last_run = time.time()
        except Exception as e:
            log.warning("spotify watcher: %s", e)
        time.sleep(_WAKE)
