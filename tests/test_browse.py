"""Browse the Music Assistant library without a YouTube account or network calls."""

import json
from pathlib import Path
from unittest.mock import AsyncMock, Mock, patch

from music_assistant_models.enums import EventType, MediaType, ProviderFeature
from music_assistant_models.event import MassEvent
from music_assistant_models.media_items import BrowseFolder, Playlist, ProviderMapping
from music_assistant_models.translations import TRANSLATION_RESOLVER

from test_playlists import KEY, SONG, URL, playlist
from test_youtube import ProviderTestCase, provider_module as provider, yt

FOLDER = "youtube://playlists"


def saved_playlist(instance="youtube", library_id="27"):
    return Playlist(
        provider="library", item_id=library_id, name="Alcest - Kodama",
        provider_mappings={ProviderMapping(
            provider_domain="youtube" if instance.startswith("youtube") else instance,
            provider_instance=instance, item_id=KEY, in_library=True,
        )},
    )


class BrowseTests(ProviderTestCase):
    async def test_native_browse_without_account_sync_or_manual_setting(self):
        p = await self.provider(browse_playlists=URL)
        self.assertNotIn("browse_playlists", p.config.values)
        with patch.object(yt, "YouTubeVideoProvider") as factory:
            await yt.setup(AsyncMock(), Mock(domain="youtube"), p.config)
        features = factory.call_args.args[-1]
        self.assertIn(ProviderFeature.BROWSE, features)
        self.assertNotIn(ProviderFeature.LIBRARY_PLAYLISTS, features)
        self.assertNotIn(ProviderFeature.LIBRARY_PLAYLISTS_EDIT, features)
        library = p.mass.music.playlists.library_items = AsyncMock(return_value=[])
        folder, = await p.browse("youtube://")
        self.assertIsInstance(folder, BrowseFolder)
        self.assertFalse(folder.is_playable)
        self.assertEqual(folder.path, FOLDER)
        self.assertEqual(folder.name, "Playlists")
        for path in ("youtube://unknown", "other://playlists", FOLDER + "/PLx"):
            self.assertEqual(await p.browse(path), [])
        library.assert_not_awaited()
        self.assertEqual(await p.browse(folder.path), [])
        library.assert_awaited_once_with(provider=p.instance_id, summary=False, limit=0)
        self.extract.assert_not_called()

    async def test_folder_names_localize_after_cache_roundtrip(self):
        folder, = await self.player.browse("youtube://")
        restored = BrowseFolder.from_dict(folder.to_dict())
        for lang, filename, name in (
            ("en", "strings.json", "Playlists"),
            ("es", "translations/es.json", "Listas de reproducción"),
        ):
            catalog = json.loads((Path(yt.__file__).parent / filename).read_text())

            def resolve(key, owner=None, params=None):
                self.assertEqual(owner, "youtube")
                self.assertEqual(key, "media.folder.playlists.name")
                return catalog["media"]["folder"]["playlists"]["name"]

            with self.subTest(lang=lang), TRANSLATION_RESOLVER.set(resolve):
                self.assertEqual(restored.to_dict()["name"], name)

    async def test_library_add_remove_preserves_identity_with_search_disabled(self):
        p = await self.provider(youtube_playlists=False)
        self.assertFalse((await p.search("Alcest", [MediaType.PLAYLIST])).playlists)
        saved = saved_playlist()
        library = p.mass.music.playlists.library_items = AsyncMock(side_effect=[[], [saved], []])
        self.assertEqual(await p.browse(FOLDER), [])
        item, = await p.browse(FOLDER)
        self.assertIs(item, saved)
        self.assertEqual(item.uri, "library://playlist/27")
        self.assertEqual(await p.browse(FOLDER), [])
        self.assertEqual(library.await_count, 3)
        self.extract.assert_not_called()
        self.assertFalse(p._playlists or p._streams or p._mixes)

        # MA uses the provider mapping to request tracks when the saved list is opened.
        self.extract.return_value = playlist(SONG)
        mapping, = item.provider_mappings
        track, = await p.get_playlist_tracks(mapping.item_id)
        self.assertEqual(track.item_id, SONG["id"])
        self.assertEqual(self.extract.call_args.args[0], URL)

    async def test_instance_filter_and_no_default_500_item_limit(self):
        p = self.player
        p.instance_id = "youtube_2"
        rows = [saved_playlist(p.instance_id, str(i)) for i in range(501)]
        library = p.mass.music.playlists.library_items = AsyncMock(return_value=rows)
        folder, = await p.browse("youtube_2://")
        self.assertEqual(folder.provider, p.instance_id)
        self.assertEqual(folder.path, "youtube_2://playlists")
        self.assertEqual(await p.browse(FOLDER), [])
        result = await p.browse(folder.path)
        library.assert_awaited_once_with(provider="youtube_2", summary=False, limit=0)
        self.assertEqual(len(result), 501)
        self.assertIs(result[-1], rows[-1])
        self.extract.assert_not_called()

    async def test_library_events_refresh_only_our_folder_and_unsubscribe(self):
        p = self.player
        with patch.object(provider, "invalidate_listings", new_callable=AsyncMock) as invalidate:
            await p.loaded_in_mass()
            self.assertEqual(
                [c.args[1].uri for c in invalidate.await_args_list], ["youtube://", FOLDER]
            )
            await p.loaded_in_mass()
            p.mass.subscribe.assert_called_once()
            callback, events = p.mass.subscribe.call_args.args
            self.assertCountEqual(events, [
                EventType.MEDIA_ITEM_ADDED, EventType.MEDIA_ITEM_UPDATED, EventType.MEDIA_ITEM_DELETED,
            ])
            invalidate.reset_mock()
            for item in (None, Mock(), saved_playlist("ytmusic_free"), saved_playlist("youtube_2")):
                await callback(MassEvent(event=EventType.MEDIA_ITEM_ADDED, data=item))
            invalidate.assert_not_awaited()
            for event in events:
                saved = saved_playlist()
                await callback(MassEvent(event=event, object_id=saved.uri, data=saved))
                self.assertEqual(invalidate.await_args.args[1].uri, FOLDER)
                self.assertIs(invalidate.await_args.args[0], p.mass)
            self.assertEqual(invalidate.await_count, len(events))
            await p.unload()
            await p.unload()
            p.mass.subscribe.return_value.assert_called_once_with()
            self.extract.assert_not_called()

    async def test_cache_error_does_not_break_browsing(self):
        p = self.player
        with patch.object(provider, "invalidate_listings", side_effect=TimeoutError()):
            with self.assertLogs("test.youtube", "WARNING") as logs:
                await p.loaded_in_mass()
        self.assertIn("TimeoutError", logs.output[0])
        self.assertEqual((await p.browse("youtube://"))[0].path, FOLDER)
        await p.unload()
