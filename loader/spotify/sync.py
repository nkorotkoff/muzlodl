"""Spotify source state, library diff and download enqueueing.

Sources live in `spotify_sources`, every track we have seen lives in
`spotify_items`. A track is only enqueued when it is neither in the
library nor already `enqueued`/`present` for that source, which makes
repeated syncs cheap and idempotent.
"""
from __future__ import annotations

import logging
from datetime import datetime, timedelta, timezone
from typing import Optional

from ..match import _norm
from .client import SpotifyClient, SpotifyError, Track, load_dc_cookie

log = logging.getLogger(__name__)


def _tx():
    """Lazy transaction handle (avoids a web<->spotify import cycle)."""
    from ..web.dbconn import tx

    return tx()

#: A track queued longer ago than this without appearing in the library
#: is considered failed and becomes eligible for a retry.
STALE_ENQUEUED = timedelta(hours=6)


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def track_key(artist: str, title: str) -> str:
    """Stable identity for diffing, using the matcher's normalizer."""
    return f"{_norm(artist)}|{_norm(title)}"


# ---------------------------------------------------------------------------
# Sources CRUD
# ---------------------------------------------------------------------------

def get_sources(only_enabled: bool = False) -> list[dict]:
    sql = "SELECT * FROM spotify_sources"
    if only_enabled:
        sql += " WHERE enabled=1"
    sql += " ORDER BY id"
    with _tx() as conn:
        return [dict(r) for r in conn.execute(sql).fetchall()]


def add_source(kind: str, ext_id: str, name: str = "") -> dict:
    with _tx() as conn:
        conn.execute(
            "INSERT INTO spotify_sources (kind, ext_id, name) VALUES (?, ?, ?)"
            " ON CONFLICT(kind, ext_id) DO UPDATE SET name=excluded.name",
            (kind, ext_id, name),
        )
        row = conn.execute(
            "SELECT * FROM spotify_sources WHERE kind=? AND ext_id=?", (kind, ext_id)
        ).fetchone()
    return dict(row)


def remove_source(source_id: int) -> bool:
    with _tx() as conn:
        cur = conn.execute("DELETE FROM spotify_sources WHERE id=?", (source_id,))
        conn.execute("DELETE FROM spotify_items WHERE source_id=?", (source_id,))
        return cur.rowcount > 0


def set_enabled(source_id: int, enabled: bool) -> bool:
    with _tx() as conn:
        cur = conn.execute(
            "UPDATE spotify_sources SET enabled=? WHERE id=?",
            (1 if enabled else 0, source_id),
        )
        return cur.rowcount > 0


def _mark_error(source_id: int, message: str) -> None:
    with _tx() as conn:
        conn.execute(
            "UPDATE spotify_sources SET last_error=?, last_sync=? WHERE id=?",
            (message[:500], _now(), source_id),
        )


def source_counts(source_id: int) -> dict:
    with _tx() as conn:
        rows = conn.execute(
            "SELECT status, COUNT(*) c FROM spotify_items WHERE source_id=? GROUP BY status",
            (source_id,),
        ).fetchall()
    counts = {r["status"]: r["c"] for r in rows}
    return {
        "total": sum(counts.values()),
        "new": counts.get("new", 0),
        "enqueued": counts.get("enqueued", 0),
        "present": counts.get("present", 0),
        "failed": counts.get("failed", 0),
    }


# ---------------------------------------------------------------------------
# Diff
# ---------------------------------------------------------------------------

def library_keys() -> set[str]:
    """Normalized keys of everything already on disk."""
    with _tx() as conn:
        rows = conn.execute(
            "SELECT artist, title FROM tracks "
            "WHERE status IN ('ok','cached') AND file_path != ''"
        ).fetchall()
    return {track_key(r["artist"], r["title"]) for r in rows}


def seen_status(source_id: int) -> dict[str, str]:
    with _tx() as conn:
        rows = conn.execute(
            "SELECT track_key, status FROM spotify_items WHERE source_id=?",
            (source_id,),
        ).fetchall()
    return {r["track_key"]: r["status"] for r in rows}


def plan_new(
    tracks: list[Track],
    library: set[str],
    seen: dict[str, str],
    limit: int,
) -> list[Track]:
    """Tracks that are not in the library and not already handled."""
    out: list[Track] = []
    keys: set[str] = set()
    for t in tracks:
        key = track_key(t.artist, t.title)
        if key == "|" or key in keys:
            continue
        keys.add(key)
        if key in library:
            continue
        if seen.get(key) in ("enqueued", "present"):
            continue
        out.append(t)
        if limit and len(out) >= limit:
            break
    return out


def _store_items(source_id: int, tracks: list[Track]) -> None:
    """Upsert metadata for every track we saw, keeping handled statuses."""
    now = _now()
    rows = [
        (source_id, track_key(t.artist, t.title), t.spotify_id,
         t.artist, t.title, t.album, now, now)
        for t in tracks
    ]
    with _tx() as conn:
        conn.executemany(
            "INSERT INTO spotify_items (source_id, track_key, spotify_id, artist,"
            " title, album, status, first_seen, last_seen)"
            " VALUES (?, ?, ?, ?, ?, ?, 'new', ?, ?)"
            " ON CONFLICT(source_id, track_key) DO UPDATE SET"
            "   spotify_id=excluded.spotify_id, artist=excluded.artist,"
            "   title=excluded.title, album=excluded.album,"
            "   last_seen=excluded.last_seen,"
            "   status=CASE WHEN spotify_items.status IN ('enqueued','present')"
            "               THEN spotify_items.status ELSE 'new' END",
            rows,
        )


def _mark_status(source_id: int, keys: list[str], status: str) -> None:
    if not keys:
        return
    now = _now()
    with _tx() as conn:
        for i in range(0, len(keys), 500):
            chunk = keys[i:i + 500]
            placeholders = ",".join("?" * len(chunk))
            conn.execute(
                f"UPDATE spotify_items SET status=?, last_seen=?"
                f" WHERE source_id=? AND track_key IN ({placeholders})",
                [status, now, source_id, *chunk],
            )


# ---------------------------------------------------------------------------
# Sync
# ---------------------------------------------------------------------------

def sync_source(
    source: dict,
    client: SpotifyClient,
    *,
    limit: int = 50,
    dry_run: bool = False,
    library: Optional[set[str]] = None,
) -> dict:
    """Fetch one source, plan new tracks and (unless dry-run) enqueue them."""
    sid = int(source["id"])
    name = source.get("name") or source.get("ext_id") or f"source {sid}"
    result = {"source_id": sid, "name": name, "found": 0, "new": 0,
              "enqueued": 0, "job_id": "", "error": ""}
    try:
        tracks = client.source_tracks(source["kind"], source["ext_id"])
    except SpotifyError as e:
        _mark_error(sid, str(e))
        result["error"] = str(e)
        return result

    result["found"] = len(tracks)
    lib = library if library is not None else library_keys()
    new = plan_new(tracks, lib, seen_status(sid), limit)
    result["new"] = len(new)
    if dry_run:
        return result

    _store_items(sid, tracks)
    if not new:
        with _tx() as conn:
            conn.execute(
                "UPDATE spotify_sources SET last_sync=?, last_error='' WHERE id=?",
                (_now(), sid),
            )
        return result

    payload = [{"artist": t.artist, "title": t.title, "album": t.album} for t in new]
    try:
        from ..web.routes_download import start_download_job

        job_id, _session_id, _total = start_download_job(
            payload,
            {"name": f"Spotify: {name}", "enrich": True},
            source_type="spotify",
            source_desc=f"Spotify: {name}",
        )
    except Exception as e:
        _mark_error(sid, f"enqueue failed: {e}")
        result["error"] = str(e)
        return result

    _mark_status(sid, [track_key(t.artist, t.title) for t in new], "enqueued")
    with _tx() as conn:
        conn.execute(
            "UPDATE spotify_sources SET last_sync=?, last_error='' WHERE id=?",
            (_now(), sid),
        )
    result["enqueued"] = len(new)
    result["job_id"] = job_id
    return result


def reconcile() -> dict:
    """Move enqueued items to present/failed based on the library."""
    lib = library_keys()
    now = datetime.now(timezone.utc)
    moved_present = moved_failed = 0
    with _tx() as conn:
        rows = conn.execute(
            "SELECT rowid, source_id, track_key, last_seen FROM spotify_items"
            " WHERE status='enqueued'"
        ).fetchall()
    present: list[tuple[int, str]] = []
    failed: list[tuple[int, str]] = []
    for r in rows:
        if r["track_key"] in lib:
            present.append((r["source_id"], r["track_key"]))
            continue
        try:
            ts = datetime.fromisoformat(r["last_seen"])
        except (TypeError, ValueError):
            ts = now
        if now - ts > STALE_ENQUEUED:
            failed.append((r["source_id"], r["track_key"]))
    for status, items in (("present", present), ("failed", failed)):
        if not items:
            continue
        with _tx() as conn:
            for i in range(0, len(items), 500):
                chunk = items[i:i + 500]
                for sid, key in chunk:
                    conn.execute(
                        "UPDATE spotify_items SET status=? WHERE source_id=? AND track_key=?",
                        (status, sid, key),
                    )
        if status == "present":
            moved_present = len(items)
        else:
            moved_failed = len(items)
    return {"present": moved_present, "failed": moved_failed}


def run_sync(
    trigger: str = "manual",
    *,
    dry_run: bool = False,
    limit: Optional[int] = None,
    client: Optional[SpotifyClient] = None,
) -> dict:
    """Sync every enabled source. Safe to call from a thread."""
    from ..web import db

    cookie = load_dc_cookie()
    if not cookie:
        return {"ok": False, "error": "SPOTIFY_DC is not configured", "sources": []}
    if client is None:
        client = SpotifyClient(cookie)

    try:
        cap = int(limit if limit is not None
                  else db.get_setting("spotify_max_new_per_run", "50") or 50)
    except ValueError:
        cap = 50
    cap = max(1, cap)

    sources = get_sources(only_enabled=True)
    results = []
    lib = library_keys()
    for src in sources:
        res = sync_source(src, client, limit=cap, dry_run=dry_run, library=lib)
        results.append(res)
        log.info(
            "spotify[%s]: %s — found=%d new=%d enqueued=%d%s",
            trigger, res["name"], res["found"], res["new"], res["enqueued"],
            f" error={res['error']}" if res["error"] else "",
        )

    if not dry_run:
        try:
            me = client.me()
            db.set_setting("spotify_account", f"{me['name']}|{me['product']}")
        except SpotifyError as e:
            log.warning("spotify: could not read account: %s", e)
        rec = reconcile()
    else:
        rec = {"present": 0, "failed": 0}

    return {"ok": True, "trigger": trigger, "dry_run": dry_run,
            "sources": results, "reconcile": rec}


def status_snapshot() -> dict:
    from ..web import db

    account = db.get_setting("spotify_account", "")
    name, _, product = account.partition("|")
    sources = []
    for src in get_sources():
        sources.append({
            **{k: src[k] for k in
               ("id", "kind", "ext_id", "name", "enabled", "last_sync", "last_error")},
            "counts": source_counts(int(src["id"])),
        })
    return {
        "configured": bool(load_dc_cookie()),
        "account": {"name": name, "product": product} if name else None,
        "autosync": db.get_setting("spotify_autosync", "on") != "off",
        "interval_hours": _int_setting("spotify_interval_hours", 6),
        "max_new_per_run": _int_setting("spotify_max_new_per_run", 50),
        "sources": sources,
    }


def _int_setting(key: str, default: int) -> int:
    from ..web import db

    try:
        return int(db.get_setting(key, str(default)) or default)
    except ValueError:
        return default
