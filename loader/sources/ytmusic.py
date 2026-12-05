"""YouTube Music source: canonical song search via InnerTube.

Why not plain YouTube search: `ytsearch` ranks lyric videos, sped-up
reuploads and live clips above the real track, and the uploader is a
channel rather than the artist. YouTube Music's own search returns the
label's Art Track ("MUSIC_VIDEO_TYPE_ATV") first, with the canonical
title and artist, which is exactly what the matcher needs.

No API key or account: the web player's InnerTube endpoint answers
anonymous searches. Downloads reuse the shared yt-dlp logic.
"""
from __future__ import annotations

import json
import logging
import re
import threading
import time
from typing import Iterator, Optional

from ..match import candidate_ok
from .base import TrackInfo
from .ytdlp_based import YTDLPBasedSource, _score_match

log = logging.getLogger(__name__)

SEARCH_URL = "https://music.youtube.com/youtubei/v1/search?prettyPrint=false"
HOME_URL = "https://music.youtube.com/"
#: Songs-only filter used by the web player's search chips.
SONGS_PARAMS = "EgWKAQIIAWoKEAkQBRAKEAMQBA%3D%3D"
#: Fallback when the homepage config cannot be read.
DEFAULT_CLIENT_VERSION = "1.20240101.01.00"
UA = ("Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36")

_VERSION_LOCK = threading.Lock()
_version_cache = {"value": "", "ts": 0.0}
_VERSION_TTL = 24 * 3600


def _client_version(session) -> str:
    """Read INNERTUBE_CLIENT_VERSION from the music homepage (cached)."""
    with _VERSION_LOCK:
        if _version_cache["value"] and time.time() - _version_cache["ts"] < _VERSION_TTL:
            return _version_cache["value"]
    version = DEFAULT_CLIENT_VERSION
    try:
        r = session.get(HOME_URL, timeout=10,
                        headers={"User-Agent": UA, "Accept-Language": "en-US,en;q=0.9"})
        m = re.search(r'"INNERTUBE_CLIENT_VERSION":"([^"]+)"', r.text or "")
        if m:
            version = m.group(1)
    except Exception as e:
        log.debug("ytmusic: could not read client version: %s", e)
    with _VERSION_LOCK:
        _version_cache["value"] = version
        _version_cache["ts"] = time.time()
    return version


def _run_text(column: dict) -> str:
    """Join the runs of a flex column into one string."""
    renderer = (column or {}).get("musicResponsiveListItemFlexColumnRenderer") or {}
    runs = ((renderer.get("text") or {}).get("runs")) or []
    parts = [r.get("text", "") for r in runs]
    text = " ".join(p for p in parts if p)
    text = re.sub(r"\s*•\s*", " • ", text)
    # The second column is "Artist • Album • 4:45"; keep only the artist(s)
    # (everything before the first bullet).
    return text.split(" • ")[0].strip()


def _video_id(item: dict) -> str:
    try:
        return (item["overlay"]["musicItemThumbnailOverlayRenderer"]["content"]
                ["musicPlayButtonRenderer"]["playNavigationEndpoint"]
                ["watchEndpoint"]["videoId"])
    except (KeyError, TypeError):
        pass
    try:
        return item["playlistItemData"]["videoId"]
    except (KeyError, TypeError):
        return ""


def _is_art_track(item: dict) -> bool:
    """True for the label's official Art Track (best audio/metadata)."""
    try:
        cfg = (item["overlay"]["musicItemThumbnailOverlayRenderer"]["content"]
               ["musicPlayButtonRenderer"]["playNavigationEndpoint"]
               ["watchEndpoint"]["watchEndpointMusicSupportedConfigs"]
               ["watchEndpointMusicConfig"])
        return cfg.get("musicVideoType") == "MUSIC_VIDEO_TYPE_ATV"
    except (KeyError, TypeError):
        return False


def _walk_items(node, out: list) -> None:
    if isinstance(node, dict):
        item = node.get("musicResponsiveListItemRenderer")
        if item:
            out.append(item)
        for value in node.values():
            _walk_items(value, out)
    elif isinstance(node, list):
        for value in node:
            _walk_items(value, out)


def parse_search_response(data: dict) -> list[dict]:
    """Extract [{video_id, title, artist, art_track}] from an InnerTube reply."""
    raw: list = []
    _walk_items(data, raw)
    out = []
    for item in raw:
        vid = _video_id(item)
        cols = item.get("flexColumns") or []
        if not vid or len(cols) < 2:
            continue
        title = _run_text(cols[0])
        artist = _run_text(cols[1])
        if not title:
            continue
        out.append({
            "video_id": vid,
            "title": title,
            "artist": artist,
            "art_track": _is_art_track(item),
        })
    return out


class YouTubeMusicSource(YTDLPBasedSource):
    name = "ytmusic"
    extractor_args = {"youtube": {"player_client": ["android"]}}

    _search_lock = threading.Lock()
    _last_search_ts = 0.0
    _SEARCH_MIN_INTERVAL = 2.0

    def _search(self, query: str) -> list[dict]:
        import requests

        session = requests.Session()
        session.headers.update({
            "User-Agent": UA,
            "Origin": "https://music.youtube.com",
            "Referer": "https://music.youtube.com/",
            "Accept-Language": "en-US,en;q=0.9",
        })
        version = _client_version(session)
        body = {
            "context": {
                "client": {
                    "clientName": "WEB_REMIX",
                    "clientVersion": version,
                    "hl": "en",
                    "gl": "US",
                }
            },
            "query": query,
            "params": SONGS_PARAMS,
        }
        r = session.post(
            SEARCH_URL,
            data=json.dumps(body),
            headers={
                "Content-Type": "application/json",
                "X-YouTube-Client-Name": "67",
                "X-YouTube-Client-Version": version,
            },
            timeout=20,
        )
        r.raise_for_status()
        return parse_search_response(r.json())

    def search_iter(self, artist: str, title: str, album: str = "") -> Iterator[TrackInfo]:
        if not title:
            return
        query = re.sub(r"[\(\[][^\)\]]*[\)\]]", " ", f"{artist} {title}")
        query = re.sub(r"\s+", " ", query).strip()
        for attempt in range(2):
            with YouTubeMusicSource._search_lock:
                dt = time.monotonic() - YouTubeMusicSource._last_search_ts
                if dt < YouTubeMusicSource._SEARCH_MIN_INTERVAL:
                    time.sleep(YouTubeMusicSource._SEARCH_MIN_INTERVAL - dt)
                YouTubeMusicSource._last_search_ts = time.monotonic()
                try:
                    found = self._search(query)
                except Exception as e:
                    log.warning("[ytmusic] search failed: %s", e)
                    return
            if found:
                break
            time.sleep(1.0)
        else:
            return

        scored = []
        for cand in found:
            if _is_bad(cand["title"], cand["artist"], artist, title):
                continue
            score = _score_match(
                {"title": cand["title"], "artist": cand["artist"]}, artist, title, album
            )
            if cand.get("art_track"):
                score = min(1.0, score + 0.05)
            scored.append((score, cand))
        scored.sort(key=lambda x: x[0], reverse=True)

        for score, cand in scored[:5]:
            if score < 0.2:
                continue
            yield TrackInfo(
                source=self.name,
                url=f"https://www.youtube.com/watch?v={cand['video_id']}",
                artist=artist,
                title=title,
                album=album,
                duration=None,
                match_score=score,
                extra={
                    "id": cand["video_id"],
                    "raw_title": cand["title"],
                    # Art Track artist is the performing artist, unlike a
                    # channel upload — safe to pass to candidate_ok.
                    "raw_artist": cand["artist"],
                    "art_track": cand.get("art_track", False),
                },
            )


def _is_bad(cand_title: str, cand_artist: str, want_artist: str, want_title: str) -> bool:
    """Apply the shared title/version/artist gate before scoring."""
    return not candidate_ok(want_artist, want_title, cand_title, cand_artist)
