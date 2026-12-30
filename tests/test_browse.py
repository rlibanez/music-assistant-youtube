"""Contract between native MA Browse and the local-only YouTube library."""

from unittest.mock import AsyncMock, Mock, patch

from music_assistant_models.enums import MediaType, ProviderFeature

from test_playlists import KEY, SONG, URL, playlist
from test_youtube import NothingToSync, ProviderTestCase, yt

LIBRARY_FEATURES = {
    ProviderFeature.LIBRARY_ARTISTS,
    ProviderFeature.LIBRARY_TRACKS,
    ProviderFeature.LIBRARY_PLAYLISTS,
}


class BrowseTests(ProviderTestCase):
    async def test_native_folders_are_independent_of_search_and_recommendations(self):
        # MA only pages library queries directly when browse is inherited.
        self.assertNotIn("browse", yt.YouTubeVideoProvider.__dict__)
        for enabled in (True, False):
            with self.subTest(enabled=enabled):
                p = await self.provider(
                    youtube_playlists=enabled, youtube_recommendations=enabled,
                    browse_playlists=URL,
                )
                self.assertNotIn("browse_playlists", p.config.values)
                with patch.object(yt, "YouTubeVideoProvider") as factory:
                    await yt.setup(AsyncMock(), Mock(domain="youtube"), p.config)
                features = factory.call_args.args[-1]
                self.assertIn(ProviderFeature.BROWSE, features)
                # No other library sources or write-back capabilities.
                self.assertEqual(
                    {f for f in features if f.name.startswith("LIBRARY_")}, LIBRARY_FEATURES
                )
        self.extract.assert_not_called()

    async def test_empty_folder_fallbacks_yield_nothing_without_network_access(self):
        for getter in (
            self.player.get_library_artists,
            self.player.get_library_tracks,
            self.player.get_library_playlists,
        ):
            self.assertEqual([item async for item in getter()], [])
        self.extract.assert_not_called()
        self.player.mass.http_session.get.assert_not_called()

    async def test_sync_is_skipped_before_reconciliation_even_with_a_cookie(self):
        for cookie in ("", "SID=test"):
            with patch("music_assistant_models.config_entries.DECRYPT_CALLBACK", lambda value: value):
                p = await self.provider(cookie=cookie)
            for media_type in (MediaType.ARTIST, MediaType.TRACK, MediaType.PLAYLIST):
                with self.subTest(media_type=media_type, cookie=bool(cookie)):
                    with self.assertRaises(NothingToSync):
                        await p.sync_library(media_type)
            self.assertEqual(p.mass.music.mock_calls, [])
            self.assertEqual(p.mass.cache.mock_calls, [])
            p.mass.http_session.get.assert_not_called()
        self.extract.assert_not_called()

    async def test_saved_playlist_still_opens_with_playlist_search_disabled(self):
        p = await self.provider(youtube_playlists=False)
        self.assertFalse((await p.search("Alcest", [MediaType.PLAYLIST])).playlists)
        self.extract.assert_not_called()
        self.extract.return_value = playlist(SONG)
        track, = await p.get_playlist_tracks(KEY)
        self.assertEqual(track.item_id, SONG["id"])
        self.assertEqual(self.extract.call_args.args[0], URL)
