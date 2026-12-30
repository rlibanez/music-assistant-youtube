"""Public channel search and details using offline yt-dlp responses and real MA models."""

import asyncio
import json
from unittest.mock import patch
from urllib.parse import parse_qs, urlsplit

import yt_dlp
from music_assistant_models.enums import ImageType, LinkType, MediaType
from music_assistant_models.media_items import Artist, SearchResults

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
AVATAR = "https://yt3.googleusercontent.com/icon"
BANNER = "https://yt3.googleusercontent.com/banner"
BACKGROUND = "https://yt3.googleusercontent.com/banner=s0"
PAGE = {
    "id": KEY, "channel_id": KEY, "channel": "Metallica", "title": "Metallica - Videos",
    "description": "  Channel description.\nSecond line.  ",
    "thumbnails": [
        {"url": BANNER, "width": 2560, "height": 424, "preference": -10},
        {"url": BANNER + "-small", "width": 1060, "height": 175},
        {"url": BACKGROUND, "id": "banner_uncropped"},
        {"url": AVATAR, "width": 900, "height": 900},
        {"url": AVATAR + "=s0", "id": "avatar_uncropped"},
        {"url": "https://invalid.example/icon", "width": 2048, "height": 2048},
    ],
    "entries": [{"id": VIDEO, "title": "Live", "channel": None, "channel_id": None}],
}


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
        self.extract.assert_not_called()
        p.mass.create_task.assert_not_called()
        self.assertFalse(p._meta or p._streams or p._mixes)
        self.assertTrue(p._extractor.netscape_cookie)
        self.extract.return_value = {"id": KEY, "channel": "Metallica", "entries": []}
        self.assertEqual((await p.get_artist(KEY)).image, artist.image)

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

    async def test_channel_details_from_search_track_and_saved_id(self):
        for route in ("search", "track", "saved"):
            with self.subTest(route=route):
                p = await self.provider(youtube_channels=route != "saved")
                if route == "search":
                    self.extract.return_value = {"entries": [CHANNEL]}
                    await p.search("Metallica", [MediaType.ARTIST])
                elif route == "track":
                    self.extract.reset_mock()
                    track = p._track_from_meta({**SONG, "channel": "Metallica", "channel_id": KEY})
                    self.assertEqual(track.artists[0].item_id, KEY)
                    self.extract.assert_not_called()
                p._extractor.netscape_cookie = "session=secret"

                def extract(ydl, src, download):
                    self.assertEqual(src, URL + "/videos")
                    self.assertFalse(download)
                    self.assertNotIn("cookiefile", ydl.params)
                    self.assertEqual(ydl.params["playlistend"], 25)
                    self.assertEqual(ydl.params["extract_flat"], "in_playlist")
                    return PAGE

                with patch.object(yt_dlp.YoutubeDL, "extract_info", extract):
                    artist = Artist.from_dict((await p.get_artist(KEY)).to_dict())
                self.assertEqual((artist.name, artist.item_id), ("Metallica", KEY))
                self.assertEqual(artist.metadata.description, "Channel description.\nSecond line.")
                self.assertEqual(artist.image.path, AVATAR)
                self.assertEqual({img.type: img.path for img in artist.metadata.images}, {
                    ImageType.THUMB: AVATAR, ImageType.BANNER: BANNER, ImageType.FANART: BACKGROUND,
                })
                self.assertEqual([(link.type, link.url) for link in artist.metadata.links],
                                 [(LinkType.YOUTUBE, URL)])
                self.assertFalse(p._streams or p._mixes)

    async def test_channel_snapshot_keeps_only_display_metadata(self):
        p = self.player
        self.assertEqual(p._channel_page.cache_options, {"expiration": 1800, "cache_none": False})
        self.extract.return_value = {**PAGE, "entries": [
            {**PAGE["entries"][0], "url": "secret", "http_headers": {"Cookie": "secret"}},
            None, {"id": "bad"}, {**SONG, "is_live": True}, {**SONG, "availability": "private"},
            {**SONG, "id": "abcdefghijk", "channel_id": TOPIC, "artist": "Guest"},
        ]}
        page = await p._channel_page(KEY)
        self.assertNotIn("secret", json.dumps(page))
        with patch.object(p, "_channel_page", return_value=json.loads(json.dumps(page))):
            first, second = await p.get_artist_toptracks(KEY)
        self.assertEqual((first.artists[0].item_id, first.artists[0].name), (KEY, "Metallica"))
        self.assertEqual(second.artists[0].item_id, "name:Guest")
        self.assertEqual(p._meta["abcdefghijk"]["channel_id"], TOPIC)
        self.assertFalse(p._streams or p._mixes)

    async def test_unavailable_or_mismatched_page_keeps_search_identity(self):
        p = self.player
        self.extract.return_value = {"entries": [CHANNEL]}
        result = await p.search("Metallica", [MediaType.ARTIST])
        self.extract.side_effect = [TimeoutError("secret"), {}, {**PAGE, "channel_id": TOPIC}, PAGE]
        with self.assertLogs(p.logger, "WARNING") as logs:
            fallback = await p.get_artist(KEY)
        self.assertNotIn("secret", str(logs.output))
        self.assertEqual(fallback.image, result.artists[0].image)
        self.assertIsNone(await p._channel_page(KEY))
        self.assertEqual(await p.get_artist_toptracks(KEY), [])
        self.assertEqual((await p.get_artist(KEY)).image.path, AVATAR)

    async def test_banner_is_never_an_avatar_and_bad_images_are_ignored(self):
        self.extract.return_value = {**PAGE, "description": None, "thumbnails": [
            None, {"url": "http://yt3.ggpht.com/icon", "id": "avatar_uncropped"},
            {"url": AVATAR, "width": "bad", "height": 1},
            {"url": BANNER, "width": 2560, "height": 424},
        ]}
        artist = await self.player.get_artist(KEY)
        self.assertIsNone(artist.image)
        self.assertIsNone(artist.metadata.description)
        self.assertEqual({img.path for img in artist.metadata.images}, {BANNER})

    async def test_name_only_and_invalid_ids_do_not_request_channel_pages(self):
        p = self.player
        artist = await p.get_artist("name:Alcest")
        self.assertEqual((artist.item_id, artist.name), ("name:Alcest", "Alcest"))
        self.assertFalse(artist.metadata.links)
        self.assertEqual(await p.get_artist_toptracks("UC-invalid"), [])
        self.extract.assert_not_called()
        self.extract.return_value = {"entries": [SONG]}
        await p.get_artist_toptracks(artist.item_id)
        self.extract.assert_called_once_with("ytsearch20:Alcest", download=False)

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
