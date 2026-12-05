"""Spotify access without a developer app.

The web player authenticates with the long-lived `sp_dc` cookie and
exchanges it for a short-lived bearer token (TOTP-protected). That token
is accepted by the regular REST API, so no Spotify Premium / developer
application is needed.

Everything that talks to Spotify lives in `client.py`; the library diff
logic lives in `sync.py`.
"""
from .client import (  # noqa: F401
    SpotifyClient,
    SpotifyError,
    Track,
    clear_dc_cookie,
    dc_cookie_path,
    load_dc_cookie,
    parse_source,
    save_dc_cookie,
    totp,
)
