"""Additional yt-dlp powered sources. Free, no API keys needed.

yt-dlp only implements *search prefixes* for YouTube (`ytsearch`) and
SoundCloud (`scsearch`); the old `dailymotionsearch5:` prefix here never
existed, so the source silently failed every search. Dailymotion's public
JSON API is used for search instead and yt-dlp downloads the video.
"""
from __future__ import annotations

import logging
import re
from typing import Iterator

from .base import TrackInfo
from .ytdlp_based import YTDLPBasedSource, _score_match

log = logging.getLogger(__name__)

DAILYMOTION_API = "https://api.dailymotion.com/videos"


class DailymotionSource(YTDLPBasedSource):
    name = "dailymotion"

    def search_iter(self, artist: str, title: str, album: str = "") -> Iterator[TrackInfo]:
        if not title:
            return
        query = re.sub(r"[\(\[][^\)\]]*[\)\]]", " ", f"{artist} {title}")
        query = re.sub(r"\s+", " ", query).strip()
        try:
            import requests

            r = requests.get(
                DAILYMOTION_API,
                params={
                    "search": query,
                    "fields": "id,title,duration,owner.screenname",
                    "limit": 10,
                },
                timeout=15,
            )
            r.raise_for_status()
            videos = (r.json() or {}).get("list") or []
        except Exception as e:
            log.warning("[dailymotion] search failed: %s", e)
            return

        scored = []
        for v in videos:
            vid = v.get("id")
            cand_title = v.get("title") or ""
            if not vid or not cand_title:
                continue
            score = _score_match(
                {"title": cand_title, "artist": v.get("owner.screenname", "")},
                artist, title, album,
            )
            scored.append((score, v))
        scored.sort(key=lambda x: x[0], reverse=True)

        for score, v in scored[:5]:
            if score < 0.2:
                continue
            yield TrackInfo(
                source=self.name,
                url=f"https://www.dailymotion.com/video/{v['id']}",
                artist=artist,
                title=title,
                album=album,
                duration=v.get("duration") or None,
                match_score=score,
                extra={
                    "id": v["id"],
                    "raw_title": v.get("title", ""),
                    # The uploader is a channel, not the performing artist.
                    "raw_artist": "",
                },
            )
