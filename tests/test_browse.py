"""Public playlist shortcuts in Music Assistant's Browse view."""

import asyncio
import json
from pathlib import Path
from unittest.mock import AsyncMock, Mock, patch

import yt_dlp
from music_assistant_models.enums import MediaType, ProviderFeature
from music_assistant_models.media_items import BrowseFolder, Playlist
from music_assistant_models.translations import TRANSLATION_RESOLVER

from test_playlists import IMAGE, KEY, SONG, URL, playlist
from test_youtube import ProviderTestCase, config, provider_module as provider, yt

FOLDER = "youtube://playlists"
OTHER = "PL9BE277911EDE7B26"


class BrowseTests(ProviderTestCase):
    async def test_root_empty_and_unknown_paths_are_local(self):
        p = self.player
        with patch.object(yt, "YouTubeVideoProvider") as factory:
            await yt.setup(AsyncMock(), Mock(domain="youtube"), p.config)
        features = factory.call_args.args[-1]
        self.assertIn(ProviderFeature.BROWSE, features)
        self.assertNotIn(ProviderFeature.LIBRARY_PLAYLISTS, features)
        folder, = await p.browse("youtube://")
        self.assertIsInstance(folder, BrowseFolder)
        self.assertFalse(folder.is_playable)
        self.assertEqual(folder.path, FOLDER)
        self.assertEqual(folder.name, "My playlists")
        for path in (folder.path, "youtube://unknown", "other://playlists", FOLDER + "/PLx"):
            self.assertEqual(await p.browse(path), [])
        self.extract.assert_not_called()

    async def test_cache_error_does_not_prevent_startup(self):
        p = self.player
        p.mass.cache.delete.side_effect = TimeoutError()
        with self.assertLogs("test.youtube", "WARNING") as logs:
            await p.handle_async_init()
        self.assertIn("TimeoutError", logs.output[0])
        self.assertEqual((await p.browse("youtube://"))[0].path, FOLDER)

    async def test_folder_names_localize_after_cache_roundtrip(self):
        folder, = await self.player.browse("youtube://")
        restored = BrowseFolder.from_dict(folder.to_dict())
        for lang, filename, name in (
            ("en", "strings.json", "My playlists"),
            ("es", "translations/es.json", "Mis listas de reproducción"),
        ):
            catalog = json.loads((Path(yt.__file__).parent / filename).read_text())

            def resolve(key, owner=None, params=None):
                self.assertEqual(owner, "youtube")
                self.assertEqual(key, "media.folder.my_playlists.name")
                return catalog["media"]["folder"]["my_playlists"]["name"]

            with self.subTest(lang=lang), TRANSLATION_RESOLVER.set(resolve):
                self.assertEqual(restored.to_dict()["name"], name)

    async def test_links_keep_case_deduplicate_and_strip_share_parameters(self):
        value = "\r\n".join((
            "  " + URL + "&si=secret  ", "", OTHER, KEY,
            f"https://music.youtube.com/playlist?list={KEY}",
            f"https://m.youtube.com/watch?v=abcdefghijk&list={OTHER}&index=1",
            f"https://youtu.be/abcdefghijk?list={KEY}",
        ))
        p = await self.provider(browse_playlists=value, youtube_playlists=False)
        self.assertEqual(p.config.to_raw()["values"][config.CONF_BROWSE_PLAYLISTS], value)
        entry = p.config.values[config.CONF_BROWSE_PLAYLISTS]
        self.assertEqual(entry.format, "multiline")
        self.assertTrue(entry.requires_reload)
        self.assertFalse(entry.required)
        p.mass.cache.delete.assert_awaited_once_with(
            None, category=provider.CACHE_CATEGORY_LISTINGS, provider=FOLDER
        )
        self.assertFalse((await p.search("Alcest", [MediaType.PLAYLIST])).playlists)
        await p.browse("youtube://")
        self.extract.assert_not_called()
        self.extract.side_effect = [playlist(SONG), {**playlist(), "id": OTHER}]
        items = await p.browse(FOLDER)
        self.assertEqual([x.item_id for x in items], [KEY, OTHER])
        self.assertEqual(items[0].image.path, IMAGE)
        self.assertEqual(items[0].owner, "Prophecy Productions")
        self.assertEqual(Playlist.from_dict(items[0].to_dict()).uri, "youtube://playlist/" + KEY)
        self.assertEqual([c.args[0] for c in self.extract.call_args_list], [
            URL, f"https://www.youtube.com/playlist?list={OTHER}",
        ])

    async def test_parse_supported_and_malformed_links(self):
        parse = provider.playlists.configured_id
        for link in (
            KEY, URL, f"https://music.youtube.com/playlist?list={KEY}&si=token",
            f"https://m.youtube.com/watch?v=abcdefghijk&list={KEY}",
            f"https://youtu.be/abcdefghijk?list={KEY}", f"https://youtube.com/playlist?list={KEY}",
        ):
            with self.subTest(link=link):
                self.assertEqual(parse(link), KEY)
        for link in (
            "https://[bad", "RDabcdefghijk", "WL", "LL", "PL&a", "PLx/abc", "abcdefghijk",
            "https://www.youtube.com/playlist?list=RDabc", URL + "&list=PLother",
            "https://youtube.com.evil.example/playlist?list=PLx",
            "https://example.org@youtube.com/playlist?list=PLx",
            "file:///playlist?list=PLabc", "https://youtube.com/channel/foo?list=PLx",
        ):
            with self.subTest(link=link):
                self.assertIsNone(parse(link))

    async def test_unavailable_item_isolated_and_invalid_urls_never_requested(self):
        value = "https://other.example/?list=PLsecret\nPLPrivate\nPLHidden\nPLBad\n" + KEY
        with self.assertLogs("test.youtube", "WARNING") as logs:
            p = await self.provider(browse_playlists=value)
            self.extract.side_effect = [
                {**playlist(), "id": "PLPrivate", "availability": "private"},
                {**playlist(), "id": "PLHidden", "availability": "unlisted"},
                yt_dlp.utils.DownloadError("secret query"), playlist(SONG),
            ]
            self.assertEqual([x.item_id for x in await p.browse(FOLDER)], [KEY])
        self.assertEqual(self.extract.call_count, 4)
        self.assertNotIn("secret", str(logs.output))
        self.assertNotIn("other.example", str(logs.output))

    async def test_preview_anonymous_limited_and_distinct_from_full_playlist(self):
        p = await self.provider(browse_playlists=KEY)
        p._extractor.netscape_cookie = provider.to_netscape("session=secret")
        seen = []

        def extract(ydl, url, download):
            self.assertFalse(download)
            self.assertEqual(url, URL)
            self.assertNotIn("cookiefile", ydl.params)
            self.assertEqual(ydl.params["extract_flat"], "in_playlist")
            self.assertTrue(ydl.params["skip_download"])
            limit = ydl.params.get("playlistend")
            seen.append(limit)
            return playlist(SONG) if limit else playlist(SONG, SONG)

        with patch.object(yt_dlp.YoutubeDL, "extract_info", extract):
            item, = await p.browse(FOLDER)
            self.assertFalse(p._playlists)
            self.assertEqual(len(await p.get_playlist_tracks(item.item_id)), 2)
            await p.browse(FOLDER)
            self.assertEqual(seen, [1, None])
            with provider.BYPASS_CACHE.set(True):
                await p.browse(FOLDER)
            self.assertEqual(seen, [1, None, 1])
        self.assertFalse(p._streams or p._mixes)
        p.mass.create_task.assert_not_called()

    async def test_preview_concurrency_and_order(self):
        keys = [f"PL{i}" for i in range(7)]
        p = await self.provider(browse_playlists="\n".join(keys))
        active = peak = 0
        release_first = asyncio.Event()

        async def lookup(fn, extractor, key):
            nonlocal active, peak
            active += 1
            peak = max(active, peak)
            if key == keys[0]:
                await release_first.wait()
            else:
                await asyncio.sleep(0)
                release_first.set()
            active -= 1
            return provider.playlists.PlaylistInfo(key, key, "Alcest", None)

        with patch.object(asyncio, "to_thread", lookup):
            items = await asyncio.wait_for(p.browse(FOLDER), timeout=2)
        self.assertEqual(peak, provider.BROWSE_CONCURRENCY)
        self.assertEqual([item.item_id for item in items], keys)
