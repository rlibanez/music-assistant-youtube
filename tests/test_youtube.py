"""Offline provider tests with MA models and yt-dlp, without running a server."""

import asyncio
import json
import logging
import time
import unittest
from contextvars import ContextVar
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

import yt_dlp
from music_assistant_models.config_entries import ProviderConfig
from music_assistant_models.enums import ContentType, MediaType, ProviderStage


class NothingToSync(Exception):
    """Stand-in for the server's sync skip signal."""


def use_cache(expiration, **options):
    """Expose the cache contract while running the provider body on every call."""
    def decorate(method):
        method.cache_options = {"expiration": expiration, **options}
        return method

    return decorate


with patch.dict("sys.modules", {
    "music_assistant.controllers.cache": SimpleNamespace(
        BYPASS_CACHE=ContextVar("bypass", default=False), use_cache=use_cache,
    ),
    "music_assistant.helpers.util": SimpleNamespace(install_package=AsyncMock()),
    "music_assistant.models.music_provider": SimpleNamespace(
        MusicProvider=object, NothingToSync=NothingToSync,
    ),
}):
    import youtube as yt
    from youtube import config, parsers, provider as provider_module

VIDEO = "0tB5QLoSePo"


async def inline(fn, *args):
    return fn(*args)


def audio_format(num, ext, codec, bitrate, rate):
    return dict(format_id=num, ext=ext, acodec=codec, abr=bitrate, asr=rate,
                audio_channels=2, vcodec="none", protocol="https",
                url=f"https://example.org/{num}?expire={int(time.time()) + 7200}")


AAC = audio_format("140", "m4a", "mp4a.40.2", 129.472, 44100)
OPUS = audio_format("251", "webm", "opus", 125.826, 48000)


class ProviderTestCase(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.enterContext(patch.object(asyncio, "to_thread", inline))
        self.extract = self.enterContext(patch.object(
            yt_dlp.YoutubeDL, "extract_info", return_value={"formats": [AAC, OPUS]}
        ))
        self.player = await self.provider()

    async def provider(self, **options):
        p = yt.YouTubeVideoProvider()
        p.instance_id = p.domain = "youtube"
        p.logger = logging.getLogger("test.youtube")
        p.mass = Mock()
        p.mass.http_session.get.return_value = unittest.mock.MagicMock()
        p.mass.http_session.get.return_value.__aenter__.return_value.status = 200
        entries = await p.get_config_entries()
        p.config = ProviderConfig.parse(entries, dict(
            type="music", domain=p.domain, instance_id=p.instance_id, values=options
        ))
        await p.handle_async_init()
        return p


class ProviderTests(ProviderTestCase):
    async def test_mix_capability_is_per_instance_and_defaults_on(self):
        off = await self.provider(youtube_recommendations=False)
        feature = yt.ProviderFeature.SIMILAR_TRACKS
        with patch.object(yt, "YouTubeVideoProvider") as factory:
            for player, enabled in ((self.player, True), (off, False), (self.player, True)):
                await yt.setup(AsyncMock(), Mock(domain="youtube"), player.config)
                features = factory.call_args.args[-1]
                self.assertEqual(feature in features, enabled)
                self.assertTrue(yt.SUPPORTED_FEATURES <= features)
        self.assertNotIn(feature, yt.SUPPORTED_FEATURES)
        self.assertEqual(await off.get_similar_tracks(VIDEO), [])
        self.extract.assert_not_called()

    async def test_mix_filters_and_preserves_order(self):
        first = {"id": "abcdefghijk", "title": "Artist - Song", "channel": "Label"}
        second = {"id": "9876543210a", "title": "Another", "live_status": "was_live"}
        self.extract.return_value = {"entries": [
            None, {}, {"id": VIDEO, "title": "Seed"}, {"id": "invalid", "title": "Short"},
            {"id": "12345678901", "title": "Live", "live_status": "is_live"},
            {"id": "12345678902", "title": "Premiere", "live_status": "is_upcoming"},
            {"id": "12345678903", "title": "Playlist", "ie_key": "YoutubeTab"},
            {"id": "12345678904", "title": "[Deleted video]"},
            {"id": "12345678905", "title": "Private", "availability": "private"},
            first, {**first, "title": "Duplicate"}, second,
        ]}
        p = await self.provider(metadata_mode="auto")
        self.assertEqual(await p.get_similar_tracks("invalid"), [])
        self.assertEqual(await p.get_similar_tracks(VIDEO, 0), [])
        self.extract.assert_not_called()
        tracks = await p.get_similar_tracks(VIDEO, limit=1)
        self.assertEqual([(t.name, t.artists[0].name) for t in tracks], [("Song", "Artist")])
        tracks = await p.get_similar_tracks(VIDEO)
        self.assertEqual([t.item_id for t in tracks], [first["id"], second["id"]])
        self.extract.assert_called_once_with(
            f"https://www.youtube.com/watch?v={VIDEO}&list=RD{VIDEO}", download=False
        )
        self.assertFalse(p._streams)
        p.mass.create_task.assert_not_called()

    async def test_mix_cache_reuses_updated_metadata_and_expires(self):
        p = self.player
        entry = {"id": "abcdefghijk", "title": "Video title", "channel": "Label"}
        self.extract.return_value = {"entries": [entry]}
        first = (await p.get_similar_tracks(VIDEO))[0]
        self.assertEqual(first.name, "Video title")
        p._cache_metadata(entry["id"], {"track": "Song", "artist": "Artist"}, full=True)
        updated = (await p.get_similar_tracks(VIDEO))[0]
        self.assertEqual((updated.name, updated.artists[0].name), ("Song", "Artist"))
        self.extract.assert_called_once()
        p._meta.clear()
        await p.get_similar_tracks(VIDEO)
        self.assertEqual(self.extract.call_count, 2)
        p._mixes[VIDEO] = (0, [entry["id"]])
        await p.get_similar_tracks(VIDEO)
        self.assertEqual(self.extract.call_count, 3)

    async def test_mix_failure_allows_fallback_and_retry(self):
        self.extract.side_effect = [
            yt_dlp.utils.DownloadError("temporary failure"), {"entries": []},
            {"entries": [{"id": "abcdefghijk", "title": "Song"}]},
        ]
        with self.assertLogs(self.player.logger, "WARNING"):
            self.assertEqual(await self.player.get_similar_tracks(VIDEO), [])
        self.assertEqual(await self.player.get_similar_tracks(VIDEO), [])
        self.assertEqual(len(await self.player.get_similar_tracks(VIDEO)), 1)
        self.assertFalse(self.player._mix_requests)

    async def test_mix_shares_concurrent_requests_and_bounds_cache(self):
        p = self.player
        self.extract.return_value = {"entries": [
            {"id": f"{n:011d}", "title": f"Song {n}"} for n in range(40)
        ]}
        short, full = await asyncio.gather(
            p.get_similar_tracks(VIDEO, 2), p.get_similar_tracks(VIDEO, 100)
        )
        self.assertEqual((len(short), len(full)), (2, 25))
        self.extract.assert_called_once()
        with patch.object(provider_module, "MAX_MIXES", 1):
            await p.get_similar_tracks("abcdefghijk")
        self.assertNotIn(VIDEO, p._mixes)

    async def test_mix_diagnostics(self):
        p = await self.provider(youtube_diagnostics=True)
        self.extract.return_value = {"entries": [{"id": "abcdefghijk", "title": "Secret"}]}
        with self.assertLogs(p.logger, "INFO") as logs:
            await p.get_similar_tracks(VIDEO)
            await p.get_similar_tracks(VIDEO)
        output = " ".join(logs.output)
        for value in ("op=similar", "origin=mix", "cache=hit", "count=1"):
            self.assertIn(value, output)
        self.assertNotIn("Secret", output)
        self.assertNotIn("https://", output)

    async def test_details_overlap_mix_and_playback_does_not_wait(self):
        p = await self.provider(youtube_diagnostics=True)
        started = asyncio.Event()
        release = asyncio.Event()
        mixes = []

        async def extract(fn, *args):
            if fn == p._extractor.flat_extract:
                mixes.append(args[0])
                started.set()
                await release.wait()
                return [{"id": "abcdefghijk", "title": "Secret"}]
            # Neither worker can finish unless both have started.
            await started.wait()
            return fn(*args)

        async with asyncio.timeout(2):
            with patch.object(asyncio, "to_thread", extract), self.assertLogs(p.logger, "INFO") as logs:
                track = await p.get_track(VIDEO)
                stream = await p.get_stream_details(VIDEO, MediaType.TRACK)
                self.assertEqual(track.item_id, VIDEO)
                self.assertEqual(stream.path, OPUS["url"])
                self.assertFalse(p._mix_requests[VIDEO].done())
                waiter = asyncio.create_task(p.get_similar_tracks(VIDEO))
                await asyncio.sleep(0)
                waiter.cancel()
                with self.assertRaises(asyncio.CancelledError):
                    await waiter
                release.set()
                tracks = await p.get_similar_tracks(VIDEO)
                self.assertEqual([t.item_id for t in tracks], ["abcdefghijk"])
                await p.get_similar_tracks(VIDEO)
        self.assertEqual(mixes, [f"https://www.youtube.com/watch?v={VIDEO}&list=RD{VIDEO}"])
        self.assertFalse(p._mix_requests)
        self.extract.assert_called_once()
        output = " ".join(logs.output)
        self.assertIn(f"op=mix video={VIDEO} start origin=prefetch", output)
        self.assertIn("cache=join", output)
        self.assertIn("cache=hit", output)
        self.assertNotIn("Secret", output)
        self.assertNotIn("https://", output)

    async def test_mix_prefetch_skips_busy_provider_without_blocking_demand(self):
        p = self.player
        other = "abcdefghijk"
        release = asyncio.Event()
        mixes = []

        async def extract(fn, *args):
            if fn == p._extractor.flat_extract:
                mixes.append(args[0])
                if VIDEO in args[0]:
                    await release.wait()
                return [{"id": "12345678901", "title": "Song"}]
            return fn(*args)

        async with asyncio.timeout(2):
            with patch.object(asyncio, "to_thread", extract):
                await asyncio.gather(p.get_track(VIDEO), p.get_track(VIDEO), p.get_track(other))
                self.assertEqual(len(mixes), 1)
                self.assertEqual(len(await p.get_similar_tracks(other)), 1)
                release.set()
                await p.get_similar_tracks(VIDEO)
                self.assertEqual(len(mixes), 2)
                self.assertFalse(p._mix_requests)
        self.assertEqual(self.extract.call_count, 2)

    async def test_mix_prefetch_skips_cached_mix_and_disabled_recommendations(self):
        p = self.player
        self.extract.return_value = {"entries": [{"id": "abcdefghijk", "title": "Song"}]}
        await p.get_similar_tracks(VIDEO)
        self.extract.return_value = {"formats": [OPUS]}
        off = await self.provider(youtube_recommendations=False)
        await p.get_track(VIDEO)
        await off.get_track(VIDEO)
        self.assertEqual(self.extract.call_count, 3)
        self.assertFalse(off._mix_requests)

    async def test_search_prefetch_and_cached_details_skip_mix(self):
        p = await self.provider(prefetch_count=1)
        self.extract.side_effect = [{"entries": [{"id": VIDEO}]}, {"formats": [OPUS]}]
        tasks = []
        p.mass.create_task.side_effect = lambda coro: tasks.append(asyncio.create_task(coro))
        with patch.object(provider_module, "PREFETCH_DELAY", 0):
            await p.search("song", [MediaType.TRACK])
            await asyncio.gather(*tasks)
        await p.get_track(VIDEO)
        self.assertEqual(self.extract.call_count, 2)
        self.assertFalse(p._mix_requests)

    async def test_details_join_search_prefetch_and_start_one_mix(self):
        p = self.player
        resolving = asyncio.Event()
        mixed = asyncio.Event()

        async def extract(fn, *args):
            if fn == p._extractor.flat_extract:
                mixed.set()
                return [{"id": "abcdefghijk", "title": "Song"}]
            resolving.set()
            await mixed.wait()
            return fn(*args)

        async with asyncio.timeout(2):
            with patch.object(asyncio, "to_thread", extract):
                preload = asyncio.create_task(p._resolve(VIDEO, origin="prefetch"))
                await resolving.wait()
                self.assertFalse(mixed.is_set())
                await p.get_track(VIDEO)
                await preload
                self.assertEqual(len(await p.get_similar_tracks(VIDEO)), 1)
        self.extract.assert_called_once()

    async def test_failed_background_mix_allows_retry(self):
        p = self.player
        self.extract.side_effect = [
            {"formats": [OPUS]}, RuntimeError("sensitive detail"),
            {"entries": [{"id": "abcdefghijk", "title": "Song"}]},
        ]
        with self.assertLogs(p.logger, "DEBUG") as logs:
            await p.get_track(VIDEO)
            await asyncio.sleep(0)
        self.assertIn("RuntimeError", str(logs.output))
        self.assertNotIn("sensitive detail", str(logs.output))
        self.assertFalse(p._mix_requests)
        self.assertEqual((await p.get_stream_details(VIDEO, MediaType.TRACK)).path, OPUS["url"])
        self.assertEqual(len(await p.get_similar_tracks(VIDEO)), 1)
        self.assertEqual(self.extract.call_count, 3)

    async def test_search_thumbnail_upgrades_without_extra_extraction(self):
        player = await self.provider(prefetch_count=0)
        base = f"https://i.ytimg.com/vi/{VIDEO}/"
        small, large = base + "hqdefault.jpg", base + "maxresdefault.jpg?key=abc&v=1"
        entry = {"id": VIDEO, "thumbnails": [{"url": small, "width": 480, "height": 360}]}
        self.extract.return_value = {"entries": [entry]}
        results = await player.search("song", [MediaType.TRACK])
        self.assertEqual(results.tracks[0].metadata.images[0].path, small)
        self.extract.assert_called_once()

        self.extract.return_value = {
            "formats": [OPUS],
            "thumbnails": [{"url": large, "width": 1280, "height": 720}],
        }
        await player.get_stream_details(VIDEO, MediaType.TRACK)
        track = await player.get_track(VIDEO)
        self.assertEqual(track.metadata.images[0].path, large)
        self.assertEqual(player._tracks_from_entries([entry])[0].metadata.images[0].path, large)
        self.assertEqual(self.extract.call_count, 2)
        player.mass.http_session.get.assert_not_called()

    async def test_direct_link_thumbnail_fallback(self):
        base = f"https://i.ytimg.com/vi/{VIDEO}/"
        self.extract.return_value = {"formats": [OPUS], "thumbnails": [
            {"url": base + "maxresdefault.jpg", "preference": 0}
        ]}
        result = await self.player.search("https://youtu.be/" + VIDEO, [MediaType.TRACK])
        self.assertEqual(result.tracks[0].metadata.images[0].path, base + "hqdefault.jpg")
        self.extract.assert_called_once()

    async def test_default_and_explicit_metadata_modes_in_search(self):
        self.assertEqual(self.player.config.get_value(config.CONF_METADATA_MODE), "credits")
        entry = {
            "id": VIDEO, "title": "ALCEST - Améthyste (OFFICIAL LIVE VIDEO)",
            "channel": "Nuclear Blast Official", "channel_id": "UC-label",
        }
        self.extract.return_value = {"entries": [entry]}
        for mode, title, artist in [
            ({}, entry["title"], entry["channel"]),
            ({"metadata_mode": "auto"}, "Améthyste (Live)", "ALCEST"),
            ({"metadata_mode": "original"}, entry["title"], entry["channel"]),
        ]:
            with self.subTest(mode=mode):
                player = await self.provider(prefetch_count=0, **mode)
                result = await player.search("Alcest live", [MediaType.TRACK], 3)
                track = result.tracks[0]
                self.assertEqual((track.name, track.artists[0].name), (title, artist))
                self.assertEqual(track.item_id, VIDEO)
                self.extract.assert_called_once_with("ytsearch3:Alcest live", download=False)
                self.extract.reset_mock()

    async def test_compact_hyphen_only_in_inference_mode(self):
        title = "Metallica-Master Of Puppets (Lyrics)"
        entry = {"id": VIDEO, "title": title, "channel": "MotherRussiaMr"}
        for mode in ("auto", "credits", "original"):
            with self.subTest(mode=mode):
                player = await self.provider(metadata_mode=mode, prefetch_count=0)
                self.extract.return_value = {"entries": [entry]}
                result = await player.search("Metallica", [MediaType.TRACK])
                self.extract.return_value = {**entry, "formats": [OPUS]}
                expected = ("Master Of Puppets", "Metallica") if mode == "auto" else (
                    title, entry["channel"]
                )
                for track in (result.tracks[0], await player.get_track(VIDEO)):
                    self.assertEqual((track.name, track.artists[0].name), expected)

    async def test_default_preserves_channel_until_artist_credits_arrive(self):
        player = await self.provider(prefetch_count=0)
        title = "Die Spitz - Full Performance (Live on KEXP)"
        entry = {"id": VIDEO, "title": title, "channel": "KEXP and Die Spitz"}
        self.extract.return_value = {"entries": [entry]}
        result = await player.search("Die Spitz", [MediaType.TRACK])
        track = result.tracks[0]
        self.assertEqual(track.name, title)
        self.assertEqual([a.name for a in track.artists], [entry["channel"]])
        self.extract.return_value = {**entry, "formats": [OPUS], "artists": ["Die Spitz"]}
        await player.get_stream_details(VIDEO, MediaType.TRACK)
        track = await player.get_track(VIDEO)
        self.assertEqual(track.name, title)
        self.assertEqual([a.name for a in track.artists], ["Die Spitz"])

    async def test_credits_mode_keeps_date_and_channel_in_search(self):
        player = await self.provider(metadata_mode="credits", prefetch_count=0)
        title = "30 Sep 26 - Le Trianon / Paris - Josephine Olivia / Amenra"
        entry = {"id": "UsrPn70FWgQ", "title": title, "channel": "Nagache"}
        self.extract.return_value = {"entries": [entry]}
        result = await player.search("Amenra Paris", [MediaType.TRACK])
        track = result.tracks[0]
        self.assertEqual((track.name, track.artists[0].name), (title, "Nagache"))
        self.extract.assert_called_once_with("ytsearch5:Amenra Paris", download=False)

    async def test_credits_mode_enriches_cached_search_results(self):
        player = await self.provider(metadata_mode="credits", prefetch_count=0)
        entry = {"id": "DbCvuSGfR3Y", "title": "Back Around", "channel": "half•alive"}
        self.extract.return_value = {"entries": [entry]}
        results = await player.search("back around", [MediaType.TRACK])
        self.assertEqual(results.tracks[0].artists[0].name, "half•alive")
        self.extract.return_value = {
            **entry, "formats": [OPUS], "artists": ["half·alive"], "track": "Back Around",
            "album": "Conditions Of A Punk",
        }
        await player.get_stream_details(entry["id"], MediaType.TRACK)
        for track in (await player.get_track(entry["id"]), player._tracks_from_entries([entry])[0]):
            self.assertEqual((track.name, track.artists[0].name), ("Back Around", "half·alive"))
            self.assertEqual(track.album.name, "Conditions Of A Punk")
        self.assertEqual(self.extract.call_count, 2)

    async def test_credits_mode_falls_back_per_field_without_parsing(self):
        title = "[4K] Artist - Song (Official Video)"
        entry = {"id": VIDEO, "title": title, "channel": "Label - Topic", "formats": [OPUS]}
        for fields, expected_title, expected_artists in [
            ({"track": "Song"}, "Song", ["Label - Topic"]),
            ({"artist": "Artist"}, title, ["Artist"]),
            ({"track": "Song", "artists": ["Artist", "Guest"]}, "Song", ["Artist", "Guest"]),
            ({"track": " ", "artists": []}, title, ["Label - Topic"]),
        ]:
            with self.subTest(fields=fields):
                player = await self.provider(metadata_mode="credits")
                self.extract.return_value = {**entry, **fields}
                track = await player.get_track(VIDEO)
                self.assertEqual(track.name, expected_title)
                self.assertEqual([a.name for a in track.artists], expected_artists)

    async def test_original_title_survives_full_extraction_and_cache(self):
        player = await self.provider(metadata_mode="original", prefetch_count=0)
        entry = {"id": VIDEO, "title": "[4K] Artist - Song | Interview", "channel": "LabelVEVO"}
        self.extract.return_value = {"entries": [entry]}
        await player.search("Artist", [MediaType.TRACK])
        self.extract.return_value = {
            **entry, "formats": [OPUS], "track": "Song", "artists": ["Artist"],
            "description": "Original description", "album": "Record", "channel_id": "UC-label",
        }
        await player.get_stream_details(VIDEO, MediaType.TRACK)
        result = await player.search("https://youtu.be/" + VIDEO, [MediaType.TRACK])
        for track in (result.tracks[0], player._tracks_from_entries([entry])[0]):
            self.assertEqual(track.name, entry["title"])
            self.assertEqual(track.artists[0].name, entry["channel"])
            self.assertEqual(track.artists[0].item_id, "UC-label")
            self.assertEqual(track.metadata.description, "Original description")
            self.assertEqual(track.album.name, "Record")
        self.assertEqual(self.extract.call_count, 2)

    async def test_partial_metadata_does_not_hide_other_results(self):
        for mode in ("auto", "credits", "original"):
            player = await self.provider(metadata_mode=mode, prefetch_count=0)
            self.extract.return_value = {"entries": [
                {"id": VIDEO, "title": "  ", "channel": None, "duration": "unknown"},
                {"id": "abcdefghijk", "title": "(I Can't Get No) Satisfaction | Part 2",
                 "uploader": "Radio"},
            ]}
            result = await player.search("Satisfaction", [MediaType.TRACK])
            self.assertEqual([t.name for t in result.tracks],
                             [VIDEO, "(I Can't Get No) Satisfaction | Part 2"])
            self.assertEqual([t.artists[0].name for t in result.tracks], ["YouTube", "Radio"])

    async def test_open_details_before_playback(self):
        player = await self.provider(prefetch_count=0)
        entry = {"id": VIDEO, "title": "Band - Concert", "channel": "Festival"}
        self.extract.return_value = {"entries": [entry]}
        await player.search("concert", [MediaType.TRACK])
        self.extract.assert_called_once()
        self.extract.return_value = {
            **entry, "formats": [OPUS], "channel_id": "UCfestival", "artists": ["Band"],
            "track": "Concert", "album": "Live", "duration": 120, "language": "en",
            "track_number": "2", "disc_number": 3, "upload_date": "20260306",
            "chapters": [{"title": "Intro", "start_time": 0, "end_time": 20},
                         {"title": "Song", "start_time": 20, "end_time": 120}],
        }
        track = await player.get_track(VIDEO)
        self.assertEqual((track.name, track.artists[0].name, track.album.name),
                         ("Concert", "Band", "Live"))
        self.assertEqual((track.track_number, track.disc_number), (2, 3))
        self.assertEqual({link.url for link in track.metadata.links}, {
            "https://www.youtube.com/watch?v=" + VIDEO, "https://www.youtube.com/channel/UCfestival",
        })
        self.assertEqual(track.to_dict()["metadata"]["chapters"][1]["start"], 20)
        self.assertEqual(list(track.metadata.languages), ["en"])
        self.assertIsNone(track.metadata.release_date)
        mapping = next(iter(track.provider_mappings))
        self.assertEqual(json.loads(mapping.details)["upload_date"], "2026-03-06")
        player._tracks_from_entries([entry])
        self.assertEqual((await player.get_track(VIDEO)).name, "Concert")
        await player.get_stream_details(VIDEO, MediaType.TRACK)
        self.assertEqual(self.extract.call_count, 3)
        self.extract.assert_any_call(
            f"https://www.youtube.com/watch?v={VIDEO}&list=RD{VIDEO}", download=False
        )

    async def test_partial_details_retry_and_sparse_full_result(self):
        player = await self.provider(youtube_recommendations=False)
        player._tracks_from_entries([{"id": VIDEO, "title": "Original"}])
        self.extract.side_effect = yt_dlp.utils.DownloadError("temporary failure")
        self.assertEqual((await player.get_track(VIDEO)).name, "Original")
        self.extract.side_effect = None
        self.extract.return_value = {"formats": [OPUS], "upload_date": "20260230",
                                     "track_number": -1, "disc_number": "bad", "language": []}
        for _ in range(2):
            track = await player.get_track(VIDEO)
            self.assertEqual(track.name, "Original")
            self.assertEqual((track.track_number, track.disc_number), (0, 1))
            self.assertIsNone(next(iter(track.provider_mappings)).details)
            self.assertIsNone(track.metadata.languages)
        self.assertEqual(self.extract.call_count, 2)

    def test_invalid_chapters(self):
        self.assertIsNone(parsers.parse_chapters("invalid", 60))
        chapters = parsers.parse_chapters([
            None, {"start_time": 1}, {"title": "Bad", "start_time": float("nan")},
            {"title": "Intro", "start_time": 0, "end_time": 10},
            {"title": "Overlap", "start_time": 5},
            {"title": "Song", "start_time": 10, "end_time": 70},
            {"title": "Outside", "start_time": 60},
        ], 60)
        self.assertEqual([(c.position, c.name, c.end) for c in chapters],
                         [(1, "Intro", 10), (2, "Song", None)])

    async def test_resolve_track_album_without_extra_requests(self):
        self.extract.return_value = {
            "formats": [OPUS], "title": "Track", "artist": "Guest",
            "album_artist": "AC/DC", "album": "Live: Été / 100%", "release_year": 2025,
        }
        track = await self.player.get_track(VIDEO)
        self.assertEqual(self.extract.call_count, 2)  # Track and background mix
        album_id = track.album.item_id
        album = await self.player.get_album(album_id)
        self.assertEqual(album.name, track.album.name)
        self.assertEqual(album.artists[0].name, "AC/DC")
        self.assertEqual(album.year, 2025)
        self.assertFalse(album.is_playable)
        self.assertFalse(album.available)
        self.assertTrue(track.available)
        self.assertEqual(await self.player.get_album_tracks(album_id), [])
        track.album = album
        self.assertEqual(track.to_dict()["album"]["year"], 2025)
        fresh = await self.provider()
        restored = await fresh.get_album(album_id)
        self.assertEqual(restored.name, album.name)
        self.assertIsNone(restored.year)
        with self.assertRaises(provider_module.MediaNotFoundError):
            await fresh.get_album("invalid")
        self.assertEqual(self.extract.call_count, 2)

    async def test_music_metadata_after_flat_search(self):
        player = await self.provider(prefetch_count=0)
        entry = {"id": "DbCvuSGfR3Y", "title": "Back Around", "channel": "half•alive"}
        self.extract.return_value = {"entries": [entry]}
        result = await player.search("back around", [MediaType.TRACK])
        self.assertIsNone(result.tracks[0].album)
        self.extract.assert_called_once()
        self.extract.return_value = {
            **entry, "formats": [OPUS], "artists": ["half·alive"], "track": "Back Around",
            "album": "Conditions Of A Punk", "release_year": 2021, "release_date": "20221202",
            "upload_date": "20221201", "description": "Provided to YouTube by the label",
        }
        await player.get_stream_details(entry["id"], MediaType.TRACK)
        for track in (await player.get_track(entry["id"]), player._tracks_from_entries([entry])[0]):
            self.assertEqual(track.artists[0].name, "half·alive")
            self.assertEqual(track.album.name, "Conditions Of A Punk")
            self.assertFalse(track.album.is_playable)
            self.assertTrue(track.available)
            self.assertEqual(track.album.year, 2022)
            self.assertEqual(track.metadata.release_date.isoformat(), "2022-12-02T00:00:00")
            self.assertEqual(track.metadata.description, self.extract.return_value["description"])
            self.assertEqual(track.to_dict()["album"]["year"], 2022)
        self.assertEqual(self.extract.call_count, 2)

    async def test_structured_music_fields_override_title(self):
        self.extract.return_value = {
            "formats": [OPUS], "title": "Label - Video title", "channel": "Label",
            "artists": ["AC/DC", "Guest", "Guest"], "artist": "Wrong",
            "track": "A song", "album": "A record", "release_year": 1995,
            "genres": ["Rock"], "categories": ["Music"],
        }
        track = await self.player.get_track(VIDEO)
        self.assertEqual(track.name, "A song")
        self.assertEqual([a.name for a in track.artists], ["AC/DC", "Guest"])
        self.assertEqual(track.metadata.genres, {"Rock"})
        self.assertEqual(track.album.year, 1995)
        self.assertIsNone(track.metadata.release_date)

    async def test_upload_and_channel_are_not_release_and_artist(self):
        self.extract.return_value = {
            "formats": [OPUS], "channel": "TYRANT FEST", "channel_id": "festival",
            "title": "ALCEST - Live at Tyrant Fest 2025", "upload_date": "20260306",
            "categories": ["People & Blogs"], "artists": None,
        }
        player = await self.provider(metadata_mode="auto")
        track = await player.get_track(VIDEO)
        self.assertEqual(track.name, "Live at Tyrant Fest 2025")
        self.assertEqual(track.artists[0].name, "ALCEST")
        self.assertNotEqual(track.artists[0].item_id, "festival")
        self.assertIsNone(track.metadata.release_date)
        self.assertIsNone(track.metadata.genres)
        self.assertIsNone(track.album)

    async def test_defaults_and_format_fallbacks(self):
        self.assertEqual(self.player._prefetch_count, 3)
        self.assertFalse(self.player._extractor.diagnostics)
        for preference, formats, codec in [
            ("auto", [AAC, OPUS], ContentType.OPUS),
            ("aac", [AAC, OPUS], ContentType.AAC),
            ("opus", [OPUS, AAC], ContentType.OPUS),
            ("opus", [AAC], ContentType.AAC),
            ("aac", [OPUS], ContentType.OPUS),
        ]:
            p = await self.provider(audio_preference=preference)
            self.extract.return_value = {"formats": formats}
            result = await p.search("https://youtu.be/" + VIDEO, [MediaType.TRACK])
            mapping = next(iter(result.tracks[0].provider_mappings))
            stream = await p.get_stream_details(VIDEO, MediaType.TRACK)
            self.assertEqual(mapping.audio_format.codec_type, codec)
            self.assertEqual(stream.audio_format.codec_type, codec)
            self.assertEqual(stream.audio_format.sample_rate, 48000 if codec == ContentType.OPUS else 44100)

    async def test_url_expiration_safety_margin(self):
        with patch.dict("os.environ", {"MA_YOUTUBE_DIAGNOSTICS": "1"}):
            p = await self.provider(youtube_diagnostics=True)
        with self.assertLogs(p.logger, "INFO") as logs:
            for _ in range(2):
                stream = await p.get_stream_details(VIDEO, MediaType.TRACK)
            self.assertEqual(stream.audio_format.codec_type, ContentType.OPUS)
            self.assertEqual(stream.audio_format.bit_rate, 126)
            self.assertLessEqual(stream.expiration, 7200 - provider_module.STREAM_MIN_REMAINING)
            self.assertGreater(stream.expiration, 6500)
            self.assertEqual(self.extract.call_count, 1)
            p._streams[VIDEO] = OPUS, time.time() - 1
            await p.get_stream_details(VIDEO, MediaType.TRACK)
            self.assertEqual(self.extract.call_count, 2)
        text = str(logs.output)
        self.assertIn("cache=hit", text)
        self.assertIn("cache=stale", text)
        self.assertNotIn("example.org", text)

    async def test_ttl_and_diagnostics(self):
        with patch.dict("os.environ", {"MA_YOUTUBE_DIAGNOSTICS": "1"}):
            p = await self.provider(stream_cache_minutes=1, youtube_diagnostics=True)
        with self.assertLogs(p.logger, "INFO") as logs:
            for _ in range(2):
                stream = await p.get_stream_details(VIDEO, MediaType.TRACK)
            self.assertLessEqual(stream.expiration, 60)
            self.assertEqual(self.extract.call_count, 1)
            p._streams[VIDEO] = OPUS, time.time() - 1
            await p.get_stream_details(VIDEO, MediaType.TRACK)
            self.assertEqual(self.extract.call_count, 2)
        text = str(logs.output)
        self.assertIn("cache=hit", text)
        self.assertIn("cache=stale", text)
        self.assertNotIn("example.org", text)

    async def test_limit_no_prefetch_and_errors(self):
        p = await self.provider(prefetch_count=0)
        self.extract.return_value = {"entries": [{"id": VIDEO}, {"id": "abcdefghijk"}]}
        result = await p.search("test", [MediaType.TRACK], 1)
        self.assertEqual(len(result.tracks), 1)
        p.mass.create_task.assert_not_called()
        self.extract.side_effect = yt_dlp.utils.DownloadError("private query")
        with self.assertLogs(p.logger, "WARNING") as logs:
            self.assertFalse((await p.search("test", [MediaType.TRACK])).tracks)
        self.assertNotIn("private query", str(logs.output))

    async def test_failed_extraction_can_be_retried(self):
        self.extract.side_effect = yt_dlp.utils.DownloadError("temporary failure")
        with self.assertRaises(provider_module.UnplayableMediaError):
            await self.player.get_stream_details(VIDEO, MediaType.TRACK)
        self.assertFalse(self.player._inflight)
        self.assertNotIn(VIDEO, self.player._streams)
        self.extract.side_effect = None
        stream = await self.player.get_stream_details(VIDEO, MediaType.TRACK)
        self.assertEqual(stream.path, OPUS["url"])
        self.assertEqual(self.extract.call_count, 2)

    async def test_eviction(self):
        with patch.object(provider_module, "MAX_STREAMS", 1), patch.object(provider_module, "MAX_METADATA", 1):
            await self.player.get_track(VIDEO)
            await self.player.get_track("abcdefghijk")
            self.assertNotIn(VIDEO, self.player._streams)
            self.assertNotIn(VIDEO, self.player._meta)

    async def test_cancelled_search_does_not_cancel_playback(self):
        p = self.player
        gate = asyncio.Event()
        async def delayed(fn, *args):
            await gate.wait()
            return fn(*args)
        with patch.object(asyncio, "to_thread", delayed):
            search = asyncio.create_task(p.search("https://youtu.be/" + VIDEO, [MediaType.TRACK]))
            await asyncio.sleep(0)
            play = asyncio.create_task(p.get_stream_details(VIDEO, MediaType.TRACK))
            await asyncio.sleep(0)
            search.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await search
            gate.set()
            await play
            self.assertEqual(self.extract.call_count, 1)
            self.assertFalse(p._inflight)

    async def test_old_search_cannot_override_new_prefetch(self):
        p = self.player
        gate = asyncio.Event()
        async def search_results(fn, src, limit):
            if src.endswith(":old"):
                await gate.wait()
            return [{"id": VIDEO}]
        with patch.object(asyncio, "to_thread", search_results), patch.object(
            p, "_schedule_prefetch"
        ) as schedule:
            older = asyncio.create_task(p.search("old", [MediaType.TRACK]))
            await asyncio.sleep(0)
            await p.search("new", [MediaType.TRACK])
            gate.set()
            await older
            schedule.assert_called_once_with([VIDEO], 2)

    async def test_prefetch_respects_count_and_cached_url(self):
        p = await self.provider(prefetch_count=1)
        p._streams[VIDEO] = OPUS, time.time() + 1800
        self.extract.return_value = {"entries": [{"id": VIDEO}, {"id": "abcdefghijk"}]}
        tasks = []
        p.mass.create_task.side_effect = lambda coro: tasks.append(asyncio.create_task(coro))
        with patch.object(provider_module, "PREFETCH_DELAY", 0):
            await p.search("test", [MediaType.TRACK])
            await asyncio.gather(*tasks)
        self.assertEqual(len(tasks), 1)
        self.assertEqual(self.extract.call_count, 1)

    async def test_po_token_default_and_saved_url(self):
        entries = {entry.key: entry for entry in await self.player.get_config_entries()}
        self.assertIs(entries[config.CONF_USE_PO_TOKEN].default_value, False)
        url_option = entries[config.CONF_PO_TOKEN_SERVER_URL]
        self.assertEqual(url_option.depends_on, config.CONF_USE_PO_TOKEN)
        self.assertIs(url_option.depends_on_value, True)
        with patch.object(provider_module, "install_package", new_callable=AsyncMock) as install:
            saved = await self.provider(po_token_server_url="http://unused.invalid:4416")
            install.assert_awaited_once_with("yt-dlp[default]")
        for provider in (self.player, saved):
            provider.mass.http_session.get.assert_not_called()
            args = provider._extractor._base_opts()["extractor_args"]
            self.assertNotIn("youtubepot-bgutilhttp", args)
            self.assertEqual(args["youtube"]["fetch_pot"], ["never"])

    async def test_po_token_enabled(self):
        for config, base in [
            ({}, "http://127.0.0.1:4416"),
            ({"po_token_server_url": "http://example.org:8080/"}, "http://example.org:8080"),
        ]:
            with patch.object(provider_module, "install_package", new_callable=AsyncMock) as install:
                p = await self.provider(use_po_token_server=True, **config)
                install.assert_awaited_with("bgutil-ytdlp-pot-provider")
            p.mass.http_session.get.assert_called_once_with(base + "/ping", timeout=5)
            args = p._extractor._base_opts()["extractor_args"]
            self.assertEqual(args["youtubepot-bgutilhttp"]["base_url"], [base])
            self.assertNotIn("fetch_pot", args["youtube"])

    async def test_diagnostics_environment_override(self):
        with patch.dict("os.environ", {"MA_YOUTUBE_DIAGNOSTICS": "0"}):
            provider = await self.provider(youtube_diagnostics=True)
        self.assertFalse(provider._extractor.diagnostics)

    async def test_localized_manifest(self):
        import json
        from pathlib import Path
        from music_assistant_models.provider import ProviderManifest
        from music_assistant_models.translations import TRANSLATION_RESOLVER

        root = Path(yt.__file__).parent
        manifest = ProviderManifest.from_json((root / "manifest.json").read_text())
        self.assertEqual(manifest.name, "YouTube")
        self.assertEqual(manifest.stage, ProviderStage.BETA)
        self.assertEqual(manifest.domain, "youtube")
        mass = AsyncMock()
        with patch.object(yt, "YouTubeVideoProvider"):
            await yt.setup(mass, manifest, self.player.config)
        mass.translations.load_provider_strings.assert_awaited_once_with("youtube", str(root))
        english = json.loads((root / "strings.json").read_text())["manifest"]["description"]
        spanish = json.loads((root / "translations/es.json").read_text())["manifest"]["description"]
        self.assertEqual(manifest.to_dict()["description"], english)
        texts = {"provider.youtube.manifest.description": spanish}
        with TRANSLATION_RESOLVER.set(lambda key, **kwargs: texts.get(key)):
            self.assertEqual(manifest.to_dict()["description"], spanish)
        self.assertEqual(manifest.to_dict()["description"], english)

    async def test_config_translation_coverage_and_fallback(self):
        import json
        from pathlib import Path
        from music_assistant_models.translations import TRANSLATION_RESOLVER

        root = Path(yt.__file__).parent
        english = json.loads((root / "strings.json").read_text())["config_entries"]
        spanish = json.loads((root / "translations/es.json").read_text())["config_entries"]
        entries = self.player.config.values
        for catalog in (english, spanish):
            self.assertEqual(set(catalog), set(entries))
            for key, entry in entries.items():
                self.assertTrue(catalog[key]["label"].strip())
                self.assertTrue(catalog[key]["description"].strip())
                self.assertEqual(set(catalog[key].get("options", {})),
                                 {option.value for option in entry.options})

        def flatten(catalog):
            texts = {}
            for key, strings in catalog.items():
                prefix = f"config_entries.{key}."
                for field in ("label", "description"):
                    texts[prefix + field] = strings[field]
                for value, title in strings.get("options", {}).items():
                    texts[prefix + "options." + value] = title
            return texts

        source = flatten(english)
        saved = self.player.config.to_raw()
        for language, catalog in (("en", english), ("es", spanish), ("fr", english)):
            localized = flatten(spanish) if language == "es" else {}

            def resolve(key, owner=None, params=None):
                if owner != "provider.youtube":
                    return None
                return localized.get(key, source.get(key))

            with self.subTest(language=language), TRANSLATION_RESOLVER.set(resolve):
                for key, entry in entries.items():
                    data = entry.to_dict()
                    expected = catalog[key]
                    self.assertEqual(data["label"], expected["label"])
                    self.assertEqual(data["description"], expected["description"])
                    self.assertEqual(
                        {opt["value"]: opt["title"] for opt in data.get("options", [])},
                        expected.get("options", {}),
                    )
            self.assertEqual(self.player.config.to_raw(), saved)


class ParserTests(unittest.TestCase):
    def test_links_and_plain_queries(self):
        for prefix in ("https://youtu.be/", "https://youtube.com/shorts/", "youtube.com watch?v="):
            with self.subTest(prefix=prefix):
                self.assertEqual(parsers.extract_video_id(prefix + VIDEO), VIDEO)
        self.assertIsNone(parsers.extract_video_id("artist - song"))

    def test_artist_and_title(self):
        self.assertEqual(parsers.clean_channel("Artist - Topic"), "Artist")
        self.assertEqual(
            parsers.split_artist_title("Artist - Song (Official Video)", "Channel"),
            ("Artist", "Song"),
        )

    def test_compact_artist_separator(self):
        for title, channel, expected in [
            ("Artist-Song", "Label", (None, "Artist-Song")),
            ("Metallica-One (Lyrics)", "Label", ("Metallica", "One")),
            ("Metallica-One [Official Audio]", "Label", ("Metallica", "One")),
            ("Metallica-One (HD)", "Label", (None, "Metallica-One (HD)")),
            ("Metallica-Master Of Puppets", "Label", ("Metallica", "Master Of Puppets")),
            ("AC/DC-Thunderstruck", "ac/dc", ("AC/DC", "Thunderstruck")),
            ("AC/DC-Thunderstruck", "Label", (None, "AC/DC-Thunderstruck")),
            ("Alcest–Améthyste (Official Video)", "Label", ("Alcest", "Améthyste")),
            ("artist-song (Lyrics)", "Label", ("artist", "song")),
            ("blink-182", "Label", (None, "blink-182")),
            ("blink-182-All The Small Things", "blink-182", ("blink-182", "All The Small Things")),
            ("Jay-Z - Song", "Label", ("Jay-Z", "Song")),
            ("Jay-Z", "Jay-Z", (None, "Jay-Z")),
            ("Artist - Half-Life", "Label", ("Artist", "Half-Life")),
            ("Post-rock", "Label", (None, "Post-rock")),
            ("2026-09-30 Concert", "Label", (None, "2026-09-30 Concert")),
        ]:
            with self.subTest(title=title):
                self.assertEqual(parsers.split_artist_title(title, channel), expected)

    def test_compound_names_on_unrelated_channels(self):
        for title in ("Jay-Z", "blink-182", "Wu-Tang Clan", "Post-Rock", "2026-09-30"):
            with self.subTest(title=title):
                self.assertEqual(parsers.split_artist_title(title, "Label"), (None, title))

    def test_dates_are_not_artists(self):
        for date in ("30 Sep 26", "2026-09-30", "30/09/2026", "September 30, 2026",
                     "30 sept. 2026", "30 de septiembre de 2026"):
            for suffix in (" - Le Trianon / Paris - Josephine Olivia / Amenra", " Live at Paris"):
                title = date + suffix
                with self.subTest(title=title):
                    self.assertEqual(parsers.split_artist_title(title, "Nagache"), (None, title))
        self.assertEqual(parsers.split_artist_title("1975 - Song", "Label"), ("1975", "Song"))

    def test_select_largest_measured_thumbnail(self):
        base = f"https://i.ytimg.com/vi/{VIDEO}/"
        info = {
            "thumbnail": base + "mqdefault.jpg",
            "thumbnails": [
                {"url": base + "hq720.jpg", "width": "1280", "height": 720},
                {"url": base + "mqdefault.jpg", "width": 320, "height": 180},
                {"url": base + "maxresdefault.jpg", "preference": 0},
            ],
        }
        selected = parsers.select_thumbnail(info)
        self.assertEqual(selected.url, base + "hq720.jpg")
        self.assertEqual(parsers.select_thumbnail({}, selected), selected)

    def test_thumbnail_invalid_entries_and_primary(self):
        primary = f"https://i.ytimg.com/vi/{VIDEO}/sddefault.jpg"
        info = {"thumbnail": primary, "thumbnails": [
            None, {}, {"url": primary, "width": None, "height": 720},
            {"url": "https://[bad", "width": 2000, "height": 2000},
            {"url": "https://i.ytimg.com.example.org/x", "width": 2000, "height": 2000},
            {"url": "file:///tmp/x", "width": 2000, "height": 2000},
        ]}
        self.assertEqual(parsers.select_thumbnail(info).url, primary)
        del info["thumbnail"]
        self.assertIsNone(parsers.select_thumbnail(info))

    def test_live_titles_and_official_uploads(self):
        for title, channel, artist, song in [
            ("I Live in a City", "Artist", None, "I Live in a City"),
            ("AC/DC - Thunderstruck (Official Video)", "AC/DC", "AC/DC", "Thunderstruck"),
            ("ALCEST - Améthyste (OFFICIAL LIVE VIDEO)", "Nuclear Blast Records",
             "ALCEST", "Améthyste (Live)"),
            ("ALCEST - Améthyste (OFFICIAL ART TRACK)", "Nuclear Blast Records",
             "ALCEST", "Améthyste"),
            ("Amenra, live at Hellfest Open Air 2026 – ARTE Concert", "ARTE Concert",
             "Amenra", "Live at Hellfest Open Air 2026"),
            ("Amenra Full Live at Paribu Art Istanbul June15,2026", "Kimia",
             "Amenra", "Full Live at Paribu Art Istanbul June15,2026"),
            ("AMENRA Live at Rock Werchter 2023", "CHURCHOFRA C-O-R",
             "AMENRA", "Live at Rock Werchter 2023"),
            ("Amenra Live at AB - Ancienne Belgique (Explicit)", "AB - Ancienne Belgique",
             "Amenra", "Live at AB - Ancienne Belgique (Explicit)"),
            ("AC/DC - Thunderstruck (Live At River Plate, December 2009)", "AC/DC",
             "AC/DC", "Thunderstruck (Live At River Plate, December 2009)"),
        ]:
            with self.subTest(title=title):
                self.assertEqual(parsers.split_artist_title(title, channel), (artist, song))

    def test_invalid_date_and_empty_lists(self):
        self.assertEqual(parsers.release_info({"release_date": "20250230"}), (None, None))
        self.assertEqual(parsers.text_values([None, " "], "Earth, Wind & Fire"),
                         ["Earth, Wind & Fire"])
