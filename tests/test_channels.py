"""Public channel search using offline yt-dlp responses and real MA models."""

import asyncio
from unittest.mock import patch
from urllib.parse import parse_qs, urlsplit

import yt_dlp
from music_assistant_models.enums import MediaType
from music_assistant_models.media_items import SearchResults

from test_playlists import LIST, SONG
from test_youtube import OPUS, VIDEO, ProviderTestCase, config

KEY = "UCbulh9WdLtEXiooRcYK7SWw"
TOPIC = "UCGexNm_Kw4rdQjLxmpb2EKw"
URL = f"https://www.youtube.com/channel/{KEY}"
CHANNEL = {
    "_type": "url", "ie_key": "YoutubeTab", "id": KEY, "channel_id": KEY,
    "channel": "Metallica", "title": "Metallica", "url": URL,
    "thumbnails": [
        {"url": "//yt3.ggpht.com/small", "width": 88, "height": 88},
        {"url": "//yt3.googleusercontent.com/large", "width": 176, "height": 176},
        {"url": "//yt3.ggpht.com.example.org/bad", "width": 256, "height": 256},
    ],
}
ALL = [MediaType.ARTIST, MediaType.TRACK, MediaType.PLAYLIST]


class ChannelTests(ProviderTestCase):
    async def test_flat_public_channel_search_and_artist_details(self):
        p = self.player
        self.assertIs(p.config.get_value(config.CONF_CHANNELS), True)
        p._extractor.netscape_cookie = "session=secret"

        def extract(ydl, src, download):
            self.assertFalse(download)
            self.assertNotIn("cookiefile", ydl.params)
            self.assertEqual(ydl.params["extract_flat"], "in_playlist")
            self.assertEqual(ydl.params["playlistend"], 20)
            self.assertEqual(parse_qs(urlsplit(src).query),
                             {"search_query": ["Metallica & live"], "sp": ["EgIQAg=="]})
            return {"entries": [CHANNEL]}

        with patch.object(yt_dlp.YoutubeDL, "extract_info", extract):
            result = await p.search(" Metallica & live ", [MediaType.ARTIST], 50)
        self.assertFalse(result.tracks or result.playlists)
        artist, = SearchResults.from_dict(result.to_dict()).artists
        self.assertEqual(artist.uri, "youtube://artist/" + KEY)
        self.assertEqual(artist.name, "Metallica")
        self.assertEqual(artist.image.path, "https://yt3.googleusercontent.com/large")
        self.assertEqual(next(iter(artist.provider_mappings)).url, URL)
        self.assertEqual((await p.get_artist(KEY)).image, artist.image)
        self.extract.assert_not_called()
        p.mass.create_task.assert_not_called()
        self.assertFalse(p._meta or p._streams or p._mixes)
        self.assertTrue(p._extractor.netscape_cookie)

    async def test_only_channels_and_deduplicate_by_id(self):
        self.extract.return_value = {"entries": [
            None, {}, {**SONG, "channel_id": KEY}, LIST, {"id": "@metallica", "title": "No"},
            {"id": KEY, "channel": " "}, {**CHANNEL, "channel_id": TOPIC},
            {**CHANNEL, "ie_key": "Youtube"}, CHANNEL, CHANNEL,
            {"id": TOPIC, "title": "Metallica - Topic"},
            {"id": "UC-smeLB9AnOTeypr1YyjJ3A", "title": "Metallica"},
        ]}
        result = await self.player.search("metallica", [MediaType.ARTIST], 20)
        self.assertEqual([x.name for x in result.artists],
                         ["Metallica", "Metallica - Topic", "Metallica"])

    async def test_parallel_all_and_channel_uploads(self):
        started = asyncio.Barrier(3)

        async def search(fn, src, limit):
            await started.wait()
            if src.startswith("ytsearch"):
                return [SONG]
            if "sp=EgIQAw" in src:
                return [LIST]
            return [CHANNEL, {"id": TOPIC, "title": "Metallica - Topic"}]

        with patch.object(asyncio, "to_thread", search), patch.object(
            self.player, "_schedule_prefetch"
        ) as prefetch:
            result = await asyncio.wait_for(self.player.search("Metallica", ALL, 1), 2)
        self.assertEqual([a.item_id for a in result.artists], [KEY])
        self.assertEqual(result.tracks[0].item_id, VIDEO)
        self.assertEqual(result.playlists[0].item_id, LIST["id"])
        prefetch.assert_called_once_with([VIDEO], 1)
        self.extract.return_value = {"entries": [{**SONG, "channel": "Metallica", "channel_id": KEY}]}
        track, = await self.player.get_artist_toptracks(KEY)
        self.extract.assert_called_once_with(URL + "/videos", download=False)
        self.assertEqual(track.artists[0].item_id, KEY)
        self.assertEqual((await self.player.get_artist(KEY)).image, result.artists[0].image)

    async def test_disabled_channel_search_preserves_saved_channels_and_video_links(self):
        p = await self.provider(youtube_channels=False)
        self.assertFalse((await p.search("Metallica", [MediaType.ARTIST])).artists)
        await self.player.search("", ALL)
        await self.player.search("Metallica", ALL, 0)
        self.extract.assert_not_called()
        self.extract.return_value = {"channel": "Metallica"}
        self.assertEqual((await p.get_artist(KEY)).name, "Metallica")
        self.extract.reset_mock()
        self.extract.return_value = {**SONG, "formats": [OPUS]}
        result = await self.player.search("https://youtu.be/" + VIDEO, ALL)
        self.assertFalse(result.artists or result.playlists)
        self.assertEqual(result.tracks[0].item_id, VIDEO)
        self.extract.assert_called_once()

    async def test_channel_search_preserves_video_artist_modes(self):
        for mode, expected in (("credits", "Alcest"), ("original", "ARTE Concert")):
            with self.subTest(mode=mode):
                p = await self.provider(metadata_mode=mode, youtube_playlists=False, prefetch_count=0)
                channel = {**CHANNEL, "channel": "ARTE Concert"}
                video = {**SONG, "channel": "ARTE Concert", "channel_id": KEY, "artist": "Alcest"}
                self.extract.side_effect = [{"entries": [video]}, {"entries": [channel]}]
                result = await p.search("Alcest live", ALL)
                self.assertEqual(result.artists[0].name, "ARTE Concert")
                self.assertEqual(result.tracks[0].artists[0].name, expected)
                self.assertFalse(result.playlists)

    async def test_channel_timeout_keeps_tracks_and_playlists(self):
        p = await self.provider(prefetch_count=0)
        self.extract.side_effect = [{"entries": [SONG]}, {"entries": [LIST]}, TimeoutError("secret")]
        with self.assertLogs(p.logger, "WARNING") as logs:
            result = await p.search("secret", ALL)
        self.assertNotIn("secret", str(logs.output))
        self.assertFalse(result.artists)
        self.assertTrue(result.tracks and result.playlists)
