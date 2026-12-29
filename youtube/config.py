"""Provider settings, defaults and yt-dlp format preferences."""

from __future__ import annotations

from music_assistant_models.config_entries import ConfigEntry, ConfigValueOption
from music_assistant_models.enums import ConfigEntryType

CONF_USE_PO_TOKEN = "use_po_token_server"
CONF_PO_TOKEN_SERVER_URL = "po_token_server_url"
CONF_COOKIE = "cookie"
DEFAULT_PO_TOKEN_SERVER_URL = "http://127.0.0.1:4416"
PREFETCH_COUNT = 3  # resolve stream urls for this many top search results

CONF_METADATA_MODE = "metadata_mode"
DEFAULT_METADATA_MODE = "credits"
CONF_FORMAT = "audio_preference"
CONF_RECOMMENDATIONS = "youtube_recommendations"
CONF_PLAYLISTS = "youtube_playlists"
CONF_BROWSE_PLAYLISTS = "browse_playlists"
CONF_PREFETCH = "prefetch_count"
CONF_DIAGNOSTICS = "youtube_diagnostics"
CONF_TTL = "stream_cache_minutes"
SELECTORS = {
    "auto": "bestaudio",
    "opus": "bestaudio[acodec=opus]/bestaudio",
    "aac": "bestaudio[acodec^=mp4a.40.]/bestaudio[acodec=aac]/bestaudio",
}


def build_config_entries() -> tuple[ConfigEntry, ...]:
    """Build fresh entries for each instance. MA resolves labels per client."""
    return (
        ConfigEntry(
            key=CONF_FORMAT, type=ConfigEntryType.STRING, default_value="auto",
            options=[ConfigValueOption(value) for value in SELECTORS],
            requires_reload=True,
        ),
        ConfigEntry(
            key=CONF_METADATA_MODE, type=ConfigEntryType.STRING,
            default_value=DEFAULT_METADATA_MODE,
            options=[ConfigValueOption(mode) for mode in ("auto", "credits", "original")],
            requires_reload=True,
        ),
        ConfigEntry(
            key=CONF_RECOMMENDATIONS, type=ConfigEntryType.BOOLEAN,
            default_value=True, requires_reload=True,
        ),
        ConfigEntry(
            key=CONF_PLAYLISTS, type=ConfigEntryType.BOOLEAN,
            default_value=True, requires_reload=True,
        ),
        ConfigEntry(
            key=CONF_BROWSE_PLAYLISTS, type=ConfigEntryType.STRING, format="multiline",
            required=False, requires_reload=True,
        ),
        ConfigEntry(
            key=CONF_PREFETCH, type=ConfigEntryType.INTEGER, default_value=PREFETCH_COUNT,
            range=(0, 5), requires_reload=True,
        ),
        ConfigEntry(
            key=CONF_TTL, type=ConfigEntryType.INTEGER, default_value=0,
            range=(0, 360), advanced=True, requires_reload=True,
        ),
        ConfigEntry(
            key=CONF_DIAGNOSTICS, type=ConfigEntryType.BOOLEAN, default_value=False,
            advanced=True, requires_reload=True,
        ),
        ConfigEntry(
            key=CONF_USE_PO_TOKEN, type=ConfigEntryType.BOOLEAN, default_value=False,
            advanced=True, requires_reload=True,
        ),
        ConfigEntry(
            key=CONF_PO_TOKEN_SERVER_URL, type=ConfigEntryType.STRING,
            depends_on=CONF_USE_PO_TOKEN, depends_on_value=True,
            default_value=DEFAULT_PO_TOKEN_SERVER_URL,
            required=False, advanced=True, requires_reload=True,
        ),
        ConfigEntry(
            key=CONF_COOKIE, type=ConfigEntryType.SECURE_STRING,
            required=False, advanced=True, requires_reload=True,
        ),
    )
