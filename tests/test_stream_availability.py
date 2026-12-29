"""Playback timing with a simulated clock and real yt-dlp format selection."""

import asyncio
import time
from types import SimpleNamespace
from unittest.mock import patch

import yt_dlp
from music_assistant_models.enums import MediaType

from test_youtube import AAC, OPUS, VIDEO, ProviderTestCase, provider_module


class StreamAvailabilityTests(ProviderTestCase):
    async def asyncSetUp(self):
        await super().asyncSetUp()
        self.now = int(time.time())
        clock = SimpleNamespace(time=lambda: self.now, perf_counter=lambda: self.now)
        self.enterContext(patch.object(provider_module, "time", clock))
        self.sleep = self.enterContext(patch.object(asyncio, "sleep", side_effect=self.advance))

    def advance(self, seconds):
        self.now += seconds

    async def test_only_selected_audio_format_controls_wait(self):
        for preference, fmt, delay in [("auto", OPUS, 2.5), ("opus", OPUS, 2.5), ("aac", AAC, 5)]:
            with self.subTest(preference=preference):
                p = await self.provider(audio_preference=preference)
                self.extract.return_value = {
                    "available_at": self.now + 12,
                    "formats": [
                        dict(AAC, available_at=self.now + 5),
                        dict(OPUS, available_at=self.now + 2.5),
                    ],
                }
                self.sleep.reset_mock()
                stream = await p.get_stream_details(VIDEO, MediaType.TRACK)
                self.assertEqual(stream.path, fmt["url"])
                self.sleep.assert_awaited_once_with(delay)

    async def test_metadata_overlaps_wait_and_replay_reuses_url(self):
        with patch.dict("os.environ", {"MA_YOUTUBE_DIAGNOSTICS": "1"}):
            p = await self.provider(
                youtube_diagnostics=True, youtube_recommendations=False, stream_cache_minutes=1
            )
        self.extract.return_value = {"formats": [dict(OPUS, available_at=self.now + 5)]}
        with self.assertLogs(p.logger, "INFO") as logs:
            await p.get_track(VIDEO)
            self.sleep.assert_not_awaited()
            self.advance(3.25)
            first = await p.get_stream_details(VIDEO, MediaType.TRACK)
            again = await p.get_stream_details(VIDEO, MediaType.TRACK)
        self.sleep.assert_awaited_once_with(1.75)
        self.extract.assert_called_once()
        self.assertEqual(first.expiration, 55)
        self.assertEqual(first.path, again.path)
        text = "\n".join(logs.output)
        self.assertRegex(text, r"op=resolve .*available_in_ms=5000")
        self.assertRegex(text, r"op=stream .*cache=hit .*wait_ms=1750")
        self.assertRegex(text, r"op=stream .*available_in_ms=1750")
        self.assertRegex(text, r"op=stream .*wait_ms=0")
        self.assertNotIn("example.org", text)

    async def test_prefetch_can_cover_entire_wait(self):
        self.extract.return_value = {"formats": [dict(OPUS, available_at=self.now + 4)]}
        await self.player._resolve(VIDEO, origin="prefetch")
        self.advance(6)
        await self.player.get_stream_details(VIDEO, MediaType.TRACK)
        self.sleep.assert_not_awaited()
        self.extract.assert_called_once()

    async def test_stale_url_uses_new_availability(self):
        self.player._streams[VIDEO] = dict(AAC, available_at=self.now + 15), self.now - 1
        self.extract.return_value = {"formats": [dict(OPUS, available_at=self.now + 45)]}
        stream = await self.player.get_stream_details(VIDEO, MediaType.TRACK)
        self.sleep.assert_awaited_once_with(45)
        self.assertEqual(stream.path, OPUS["url"])

    async def test_missing_invalid_elapsed_and_excessive_times_skip_wait(self):
        for value in (
            None, "bad", [], float("nan"), float("inf"), 10**400,
            0, self.now - 1, self.now, self.now + 45.01,
        ):
            with self.subTest(value=value):
                fmt = OPUS if value is None else dict(OPUS, available_at=value)
                self.player._streams[VIDEO] = fmt, self.now + 3600
                stream = await self.player.get_stream_details(VIDEO, MediaType.TRACK)
                self.assertEqual(stream.path, OPUS["url"])
        self.sleep.assert_not_awaited()
        self.extract.assert_not_called()

    async def test_version_guard_avoids_legacy_fixed_delay(self):
        for version, supported in [
            ("2025.12.07", False), ("unknown", False),
            ("2025.12.08", True), ("2026.1.2.123456", True),
        ]:
            with self.subTest(version=version), patch.object(yt_dlp.version, "__version__", version):
                p = await self.provider()
                p._streams[VIDEO] = dict(OPUS, available_at=self.now + 6), self.now + 3600
                self.sleep.reset_mock()
                await p.get_stream_details(VIDEO, MediaType.TRACK)
                if supported:
                    self.sleep.assert_awaited_once_with(6)
                else:
                    self.sleep.assert_not_awaited()

    async def test_cancelled_wait_leaves_cached_deadline_intact(self):
        started = asyncio.Event()

        async def hold(seconds):
            started.set()
            await asyncio.Event().wait()

        self.extract.return_value = {"formats": [dict(OPUS, available_at=self.now + 5)]}
        self.sleep.side_effect = hold
        task = asyncio.create_task(self.player.get_stream_details(VIDEO, MediaType.TRACK))
        await asyncio.wait_for(started.wait(), timeout=2)
        self.advance(2)
        task.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await task
        self.sleep.side_effect = self.advance
        await self.player.get_stream_details(VIDEO, MediaType.TRACK)
        self.sleep.assert_awaited_with(3)
        self.extract.assert_called_once()
