"""Public playlist search, metadata and paging with offline yt-dlp responses."""

import asyncio
from unittest.mock import patch
from urllib.parse import parse_qs, urlsplit

import yt_dlp
from music_assistant_models.enums import MediaType
from music_assistant_models.errors import MediaNotFoundError, ResourceTemporarilyUnavailable
from music_assistant_models.media_items import SearchResults
from music_assistant_models.queue_item import QueueItem

from test_youtube import OPUS, VIDEO, ProviderTestCase, config, inline, provider_module

KEY = "PLToXWne2Bk-dvJLnKrrkewRLEguZV1X60"
URL = f"https://www.youtube.com/playlist?list={KEY}"
IMAGE = "https://i.ytimg.com/vi/abcdefghijk/hqdefault.jpg"
LIST = {
    "id": KEY, "title": "Alcest - Kodama", "channel": "Prophecy Productions",
    "thumbnails": [{"url": IMAGE, "width": 480, "height": 270}],
}
SONG = {"id": VIDEO, "title": "Artist - Song", "channel": "Label", "duration": 250}
OTHER = {"id": "abcdefghijk", "title": "Another", "live_status": "was_live"}
BOTH = [MediaType.TRACK, MediaType.PLAYLIST]


def playlist(*entries):
    return {**LIST, "availability": "public", "entries": list(entries)}


class PlaylistTests(ProviderTestCase):
    async def test_playlist_search_default_filter_and_mapping(self):
        p = self.player
        self.assertIs(p.config.get_value(config.CONF_PLAYLISTS), True)
        self.extract.return_value = {"entries": [
            None, {}, SONG, {**LIST, "id": "RD" + VIDEO}, {**LIST, "id": "PL&bad"},
            {**LIST, "ie_key": "Youtube"}, {**LIST, "availability": "unlisted"},
            {**LIST, "ie_key": "YoutubeTab"}, LIST,
        ]}
        result = await p.search("Alcest & live", [MediaType.PLAYLIST], 30)
        self.extract.assert_called_once()
        uri = urlsplit(self.extract.call_args.args[0])
        self.assertEqual(uri.path, "/results")
        self.assertEqual(parse_qs(uri.query), {"search_query": ["Alcest & live"], "sp": ["EgIQAw=="]})
        self.assertFalse(result.tracks)
        item, = SearchResults.from_dict(result.to_dict()).playlists
        self.assertEqual(item.uri, "youtube://playlist/" + KEY)
        self.assertEqual(item.name, LIST["title"])
        self.assertEqual(item.owner, LIST["channel"])
        self.assertEqual(item.image.path, IMAGE)
        self.assertFalse(item.is_editable or item.is_dynamic)
        self.assertEqual(next(iter(item.provider_mappings)).url, URL)
        p.mass.create_task.assert_not_called()
        self.assertFalse(p._streams or p._playlists)

    async def test_disabled_search_and_direct_video_links(self):
        p = await self.provider(youtube_playlists=False, prefetch_count=0)
        self.assertFalse((await p.search("song", [MediaType.PLAYLIST])).playlists)
        await self.player.search("song", BOTH, 0)
        await self.player.search(" ", BOTH)
        self.extract.assert_not_called()
        self.extract.return_value = {"entries": [SONG]}
        result = await p.search("song", BOTH)
        self.assertEqual(result.tracks[0].item_id, VIDEO)
        self.assertFalse(result.playlists)
        self.extract.assert_called_once_with("ytsearch5:song", download=False)
        self.assertTrue(p.config.get_value(config.CONF_RECOMMENDATIONS))
        self.extract.reset_mock()
        self.extract.return_value = {**SONG, "formats": [OPUS]}
        result = await self.player.search(f"https://youtube.com/watch?v={VIDEO}&list={KEY}", BOTH)
        self.assertEqual(result.tracks[0].item_id, VIDEO)
        self.assertFalse(result.playlists)
        self.extract.assert_called_once_with(f"https://www.youtube.com/watch?v={VIDEO}", download=False)

    async def test_parallel_search_preloads_only_matching_videos(self):
        video_started, lists_started = asyncio.Event(), asyncio.Event()

        async def search(fn, src, limit):
            self.assertEqual(limit, 1)
            if src.startswith("ytsearch"):
                video_started.set()
                await lists_started.wait()
                return [SONG, OTHER]
            lists_started.set()
            await video_started.wait()
            return [LIST, {**LIST, "id": "PLanother"}]

        with patch.object(asyncio, "to_thread", search), patch.object(
            self.player, "_schedule_prefetch"
        ) as prefetch:
            result = await asyncio.wait_for(self.player.search("Alcest", BOTH, 1), 2)
        self.assertEqual([x.item_id for x in result.tracks], [VIDEO])
        self.assertEqual([x.item_id for x in result.playlists], [KEY])
        prefetch.assert_called_once_with([VIDEO], 1)

    async def test_playlist_failure_preserves_video_search(self):
        p = await self.provider(prefetch_count=0)
        for error in (yt_dlp.utils.DownloadError("secret query"), TimeoutError("secret query")):
            self.extract.side_effect = [{"entries": [SONG]}, error]
            with self.assertLogs(p.logger, "WARNING") as logs:
                result = await p.search("secret query", BOTH)
            self.assertNotIn("secret query", str(logs.output))
            self.assertEqual(result.tracks[0].item_id, VIDEO)
            self.assertEqual(result.playlists, [])

    async def test_public_lookups_are_flat_anonymous_and_share_details(self):
        p = await self.provider(youtube_recommendations=False)
        p._extractor.netscape_cookie = provider_module.to_netscape("session=secret")
        seen = []

        def extract(ydl, src, download):
            self.assertFalse(download)
            self.assertNotIn("cookiefile", ydl.params)
            self.assertEqual(ydl.params["extract_flat"], "in_playlist")
            self.assertTrue(ydl.params["skip_download"])
            seen.append(ydl.params.get("playlistend"))
            return playlist(SONG) if src == URL else {"entries": [LIST]}

        with patch.object(yt_dlp.YoutubeDL, "extract_info", extract):
            await p.search("kodama", [MediaType.PLAYLIST])
            item, tracks = await asyncio.gather(p.get_playlist(KEY), p.get_playlist_tracks(KEY))
        self.assertEqual(seen, [5, None])
        self.assertEqual(item.name, LIST["title"])
        self.assertEqual(tracks[0].name, SONG["title"])
        self.assertEqual(tracks[0].duration, 250)
        self.assertTrue(p._extractor.netscape_cookie)
        self.assertFalse(p._streams or p._mixes or p._meta)
        self.extract.return_value = {**SONG, "track": "Song", "artist": "Artist", "formats": [OPUS]}
        await p.get_track(VIDEO)
        self.assertEqual((await p.get_playlist_tracks(KEY))[0].name, "Song")
        stream = await p.get_stream_details(VIDEO, MediaType.TRACK)
        self.assertEqual(stream.path, OPUS["url"])
        self.extract.assert_called_once_with(f"https://www.youtube.com/watch?v={VIDEO}", download=False)

    async def test_filter_before_paging_and_preserve_duplicates(self):
        entries = [
            None, {}, {**SONG, "id": "invalid"}, {**SONG, "availability": "private"},
            {**SONG, "title": "[Private video]"}, {**SONG, "title": "[Deleted video]"},
            {**SONG, "live_status": "is_live"}, {**SONG, "live_status": "is_upcoming"},
            {**SONG, "is_live": True}, {**SONG, "ie_key": "YoutubeTab"},
        ]
        self.extract.return_value = playlist(*entries, SONG, OTHER, *entries, SONG)
        p = await self.provider(metadata_mode="auto")
        with patch.object(provider_module.playlists, "PAGE_SIZE", 2):
            first = await p.get_playlist_tracks(KEY)
            second = await p.get_playlist_tracks(KEY, 1)
            self.assertEqual(await p.get_playlist_tracks(KEY, 2), [])
        self.assertEqual([t.item_id for t in first + second], [VIDEO, OTHER["id"], VIDEO])
        self.assertEqual([t.position for t in first + second], [1, 2, 3])
        self.assertEqual((first[0].name, first[0].artists[0].name), ("Song", "Artist"))
        queue = [QueueItem.from_media_item("test", t) for t in first + second]
        self.assertNotEqual(queue[0].queue_item_id, queue[-1].queue_item_id)
        self.extract.assert_called_once_with(URL, download=False)

    async def test_playlist_cache_expiry_eviction_and_refresh(self):
        p = self.player
        other = "PL9BE277911EDE7B26"
        self.extract.side_effect = [
            playlist(SONG), playlist(OTHER), playlist(SONG),
            {**playlist(OTHER), "id": other},
        ]
        with patch.object(provider_module, "MAX_PLAYLISTS", 1):
            await p.get_playlist(KEY)
            self.assertEqual((await p.get_playlist_tracks(KEY))[0].item_id, VIDEO)
            with provider_module.BYPASS_CACHE.set(True):
                self.assertEqual((await p.get_playlist_tracks(KEY))[0].item_id, OTHER["id"])
                self.assertFalse(await p.get_playlist_tracks(KEY, 1))
            p._playlists[KEY] = (0, p._playlists[KEY][1])
            self.assertEqual((await p.get_playlist_tracks(KEY))[0].item_id, VIDEO)
            await p.get_playlist(other)
        self.assertNotIn(KEY, p._playlists)
        self.assertEqual(self.extract.call_count, 4)

    async def test_playlist_rejects_nonpublic_lists_and_retries_errors(self):
        p = self.player
        for key in ("RD" + VIDEO, "WL", "LL", "PLx&list=private", "PLx/abc"):
            with self.assertRaises(MediaNotFoundError):
                await p.get_playlist(key)
        self.extract.assert_not_called()
        self.extract.side_effect = [
            {**playlist(SONG), "availability": "private"},
            {**playlist(SONG), "availability": "unlisted"},
            {**playlist(SONG), "id": "PLwrong"},
            yt_dlp.utils.DownloadError("temporary"), playlist(),
        ]
        for _ in range(3):
            with self.assertRaises(MediaNotFoundError):
                await p.get_playlist_tracks(KEY)
        with self.assertLogs(p.logger, "WARNING"), self.assertRaises(ResourceTemporarilyUnavailable):
            await p.get_playlist_tracks(KEY)
        self.assertFalse(p._playlists or p._playlist_requests)
        self.assertEqual(await p.get_playlist_tracks(KEY), [])
        self.assertEqual(self.extract.call_count, 5)

    async def test_cancelled_detail_does_not_cancel_listing(self):
        p = self.player
        gate = asyncio.Event()
        self.extract.return_value = playlist(SONG)

        async def wait_for_gate(fn, *args):
            await gate.wait()
            return await inline(fn, *args)

        with patch.object(asyncio, "to_thread", wait_for_gate):
            detail = asyncio.create_task(p.get_playlist(KEY))
            listing = asyncio.create_task(p.get_playlist_tracks(KEY))
            await asyncio.sleep(0)
            detail.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await detail
            gate.set()
            self.assertEqual((await listing)[0].item_id, VIDEO)
        self.extract.assert_called_once()
