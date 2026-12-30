"""YouTube - custom Music Assistant music provider.

Searches ALL of YouTube (not just the YouTube Music catalog), so video-only
uploads show up in the normal MA search. Audio is streamed directly from
YouTube via yt-dlp (no download). Stream URLs for the top search results are
resolved in the background, so clicking a result starts almost instantly.

Music Assistant handles Browse for locally saved YouTube artists, tracks and playlists.
Video links in search target individual videos when MA preserves the original ID.

Unofficial: not part of, or endorsed by, Music Assistant, YouTube or Google.
Modified in this fork for audio selection, caching, prefetch, diagnostics and localized settings.
https://github.com/raczcsaba/ma-youtube-provider (Apache-2.0)
"""

from __future__ import annotations

from pathlib import Path
from typing import TYPE_CHECKING

from music_assistant_models.enums import ProviderFeature

from .config import CONF_RECOMMENDATIONS
from .provider import YouTubeVideoProvider

if TYPE_CHECKING:
    from music_assistant_models.config_entries import ProviderConfig
    from music_assistant_models.provider import ProviderManifest

    from music_assistant.mass import MusicAssistant
    from music_assistant.models import ProviderInstanceType

SUPPORTED_FEATURES = {
    ProviderFeature.SEARCH,
    ProviderFeature.BROWSE,
    # Native Browse folders. Library changes stay in Music Assistant.
    ProviderFeature.LIBRARY_ARTISTS,
    ProviderFeature.LIBRARY_TRACKS,
    ProviderFeature.LIBRARY_PLAYLISTS,
    ProviderFeature.ARTIST_TOPTRACKS,
}


async def setup(
    mass: MusicAssistant, manifest: ProviderManifest, config: ProviderConfig
) -> ProviderInstanceType:
    """Register translations and create the provider instance."""
    # Bind-mounted providers miss the translation build step for bundled providers.
    await mass.translations.load_provider_strings(manifest.domain, str(Path(__file__).parent))
    features = SUPPORTED_FEATURES.copy()
    if config.get_value(CONF_RECOMMENDATIONS, True):
        features.add(ProviderFeature.SIMILAR_TRACKS)
    return YouTubeVideoProvider(mass, manifest, config, features)
