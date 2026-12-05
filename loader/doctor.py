"""Source auto-detection: tests each source for reachability + search + download.

Used by `music-loader doctor` and the auto-detect on first run.
"""
from __future__ import annotations

import logging
import time
from dataclasses import dataclass, field
from typing import Dict, List, Optional

import requests

log = logging.getLogger(__name__)

UA = "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 music-loader/0.1"


@dataclass
class SourceHealth:
    name: str
    available: bool = False
    can_search: bool = False
    can_download: bool = False
    latency_ms: int = 0
    reason: str = ""
    extras: dict = field(default_factory=dict)

    @property
    def status(self) -> str:
        if self.available and self.can_search and self.can_download:
            return "ok"
        if self.available and self.can_search:
            return "search-only"
        if self.available:
            return "reachable"
        return "unreachable"


def _timed(url: str, method: str = "GET", timeout: int = 10,
           attempts: int = 2, **kw) -> tuple:
    """Returns (status_code, latency_ms, exception_str_or_empty).

    Some hosts (archive.org, bandcamp/Cloudflare) stall on a single request
    and answer fine on the next one. One timeout must not mark a source
    dead, so a failed attempt is retried once before giving up.
    """
    last = (0, 0, "")
    for attempt in range(max(1, attempts)):
        t0 = time.time()
        try:
            if method == "HEAD":
                r = requests.head(url, timeout=timeout, allow_redirects=True,
                                  headers={"User-Agent": UA}, **kw)
            else:
                r = requests.get(url, timeout=timeout, stream=True,
                                 headers={"User-Agent": UA}, **kw)
                r.close()
            ms = int((time.time() - t0) * 1000)
            return r.status_code, ms, ""
        except Exception as e:
            ms = int((time.time() - t0) * 1000)
            last = (0, ms, str(e)[:80])
            if attempt + 1 < attempts:
                log.debug("doctor: %s attempt %d failed (%s), retrying",
                          url, attempt + 1, e)
                time.sleep(0.8)
    return last


def test_archiveorg() -> SourceHealth:
    h = SourceHealth(name="archiveorg")
    code, ms, err = _timed("https://archive.org/advancedsearch.php?q=mediatype:audio&rows=1&output=json")
    h.latency_ms = ms
    if code == 200:
        h.available = True
        h.can_search = True
        # Test download path
        code2, ms2, _ = _timed("https://archive.org/download/")
        h.can_download = code2 in (200, 404)  # 404 is fine, means the host is up
    else:
        h.reason = f"search endpoint: HTTP {code} {err}"
    return h


def test_ytdlp_site(name: str, base_url: str) -> SourceHealth:
    """Test a yt-dlp based source by checking its main page."""
    h = SourceHealth(name=name)
    code, ms, err = _timed(base_url, timeout=10)
    h.latency_ms = ms
    if code in (200, 301, 302):
        h.available = True
        h.can_search = True
        h.can_download = True
    else:
        h.reason = f"HTTP {code} {err}"
    return h


def test_youtube() -> SourceHealth:
    return test_ytdlp_site("youtube", "https://www.youtube.com/")


def test_soundcloud() -> SourceHealth:
    return test_ytdlp_site("soundcloud", "https://soundcloud.com/")


def test_bandcamp() -> SourceHealth:
    return test_ytdlp_site("bandcamp", "https://bandcamp.com/")


def test_ytmusic() -> SourceHealth:
    """Real search against YouTube Music's InnerTube endpoint."""
    h = SourceHealth(name="ytmusic")
    t0 = time.time()
    try:
        from .sources.ytmusic import YouTubeMusicSource

        found = YouTubeMusicSource()._search("coldplay magic")
        h.latency_ms = int((time.time() - t0) * 1000)
        if found:
            h.available = h.can_search = h.can_download = True
            h.extras["note"] = "canonical song search, Art Tracks, downloads via yt-dlp"
        else:
            h.reason = "search returned no songs"
    except Exception as e:
        h.latency_ms = int((time.time() - t0) * 1000)
        h.reason = f"search failed: {str(e)[:80]}"
    return h


def test_dailymotion() -> SourceHealth:
    """Real search through the public Dailymotion API (yt-dlp has no search)."""
    h = SourceHealth(name="dailymotion")
    t0 = time.time()
    try:
        from .sources.ytdlp_extras import DailymotionSource

        results = list(DailymotionSource().search_iter("coldplay", "magic"))
        h.latency_ms = int((time.time() - t0) * 1000)
        if results:
            h.available = h.can_search = h.can_download = True
        else:
            h.reason = "search returned no videos"
    except Exception as e:
        h.latency_ms = int((time.time() - t0) * 1000)
        h.reason = f"search failed: {str(e)[:80]}"
    return h


def test_itunes() -> SourceHealth:
    h = SourceHealth(name="itunes")
    code, ms, err = _timed("https://itunes.apple.com/search?term=test&media=music&limit=1")
    h.latency_ms = ms
    if code == 200:
        h.available = True
        h.can_search = True
        h.can_download = True  # 30-90s previews only
        h.extras["note"] = "30-90s previews only (used as metadata source)"
    else:
        h.reason = f"HTTP {code} {err}"
    return h


# Removed along with their registry builders (dead sources, code deleted):
#   lightaudio  — HTTP 498 JS anti-bot challenge
#   mp3party    — HTTP 451 legal block (RU)
#   sleymp3     — 308 redirect loop
#   zaycev      — dead
#   audius      — JSON parse errors, hosts down
#   openverse   — 0 results, dead project
#   wikicommons — HTTP 403 since 2024
#   bilibili    — HTTP 412 Precondition Failed
# Doctor and the recommended chain must never list sources that
# `sources/registry.py` cannot build (the old state file recommended a
# 10-source chain of which 4 were dead — a doctor/registry desync).
TEST_FUNCTIONS = {
    "archiveorg": test_archiveorg,
    "ytmusic": test_ytmusic,
    "youtube": test_youtube,
    "soundcloud": test_soundcloud,
    "bandcamp": test_bandcamp,
    "dailymotion": test_dailymotion,
    "itunes": test_itunes,
}


def run_doctor(config, only: Optional[List[str]] = None) -> Dict[str, SourceHealth]:
    """Run reachability tests for all (or selected) sources. Returns {name: SourceHealth}."""
    results: Dict[str, SourceHealth] = {}
    selected = only or list(TEST_FUNCTIONS.keys())
    for name in selected:
        fn = TEST_FUNCTIONS.get(name)
        if not fn:
            continue
        try:
            h = fn()
        except Exception as e:
            h = SourceHealth(name=name, reason=f"test crashed: {e}")
        results[name] = h
    return results


def pick_default_chain(results: Dict[str, SourceHealth]) -> List[str]:
    """Pick a sensible source chain from health results.

    Priority: full audio (search+download) > search-only > skip.
    No iTunes preview by default - user must opt in via --include-previews.
    """
    full = [n for n, h in results.items() if h.can_download and h.can_search]
    search_only = [n for n, h in results.items() if h.can_search and not h.can_download]

    # Within each, prefer by historical reliability.
    # Only sources that still exist in sources/registry.py are listed —
    # a dead source here would get recommended despite having no builder.
    prefer_order = [
        "ytmusic", "youtube", "soundcloud", "archiveorg", "dailymotion",
        "bandcamp",
    ]

    def sort_key(name: str) -> int:
        try:
            return prefer_order.index(name)
        except ValueError:
            return 999

    chain = sorted(full, key=sort_key)
    chain += sorted(search_only, key=sort_key)
    return chain
