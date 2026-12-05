"""Source plugins for music discovery and downloading."""
from .base import Source, TrackInfo
from .ytdlp_based import YouTubeSource, BandcampSource, SoundCloudSource
from .ytmusic import YouTubeMusicSource
from .ytdlp_extras import DailymotionSource
from .archiveorg import ArchiveOrgSource
from .itunes import ITunesEnricher, ITunesPreviewSource
from .musicbrainz import MusicBrainzEnricher
from .registry import default_sources, default_enrichers

__all__ = [
    "Source",
    "TrackInfo",
    "YouTubeSource",
    "YouTubeMusicSource",
    "BandcampSource",
    "SoundCloudSource",
    "DailymotionSource",
    "ArchiveOrgSource",
    "ITunesEnricher",
    "ITunesPreviewSource",
    "MusicBrainzEnricher",
    "default_sources",
    "default_enrichers",
]
