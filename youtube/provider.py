"""Music Assistant search, metadata, stream caching and playback."""

from __future__ import annotations

import asyncio
import importlib
import json
import logging
import math
import os
import re
import time
from collections.abc import AsyncGenerator
from typing import Any, Never
from urllib.parse import parse_qs, quote, unquote, urlencode, urlparse

from music_assistant_models.config_entries import ConfigEntry
from music_assistant_models.enums import ImageType, LinkType, MediaType, StreamType
from music_assistant_models.errors import (
    MediaNotFoundError,
    SetupFailedError,
    UnplayableMediaError,
)
from music_assistant_models.media_items import (
    Album,
    Artist,
    AudioFormat,
    ItemMapping,
    MediaItemImage,
    MediaItemLink,
    Playlist,
    ProviderMapping,
    SearchResults,
    Track,
    UniqueList,
)
from music_assistant_models.streamdetails import StreamDetails

from music_assistant.controllers.cache import BYPASS_CACHE, use_cache
from music_assistant.helpers.util import install_package
from music_assistant.models.music_provider import MusicProvider, NothingToSync

from . import config, playlists
from .extractor import CHANNEL_FILTER, YouTubeExtractor, to_netscape
from .parsers import (
    audio_format_from_stream,
    channel_artwork,
    parse_chapters,
    parse_date,
    clean_channel,
    extract_video_id,
    release_info,
    select_thumbnail,
    split_artist_title,
    text_values,
)

PO_TOKEN_PLUGIN = "bgutil-ytdlp-pot-provider"
MAX_STREAMS = 128
MAX_METADATA = 1024
CHANNEL_TTL = 30 * 60
CHANNEL_UPLOADS = 25
MAX_PLAYLISTS = 8
PLAYLIST_TTL = 10 * 60
MAX_MIXES = 32
MIX_TTL = 15 * 60
MIX_SIZE = 25  # MA 2.11 requests up to 25 similar tracks per seed.
MIX_FETCH_SIZE = MIX_SIZE + 6  # Allow for the seed, duplicates and unavailable items.
_CHANNEL_ID = re.compile(r"UC[A-Za-z0-9_-]{22}")
_VIDEO_ID = re.compile(r"[A-Za-z0-9_-]{11}")
PREFETCH_CONCURRENCY = 2
PREFETCH_DELAY = 1.0
STREAM_MIN_REMAINING = 600  # re-resolve if a cached url expires within 10 min
DEFAULT_STREAM_URL_EXPIRATION = 3600
MAX_STREAM_WAIT = 45.0  # seconds
MIN_AVAILABILITY_VERSION = (2025, 12, 8)


def _remember(cache: dict, key: str, value: Any, limit: int) -> None:
    """Bound each instance's cache, evicting the oldest write first."""
    cache.pop(key, None)
    if len(cache) >= limit:
        del cache[next(iter(cache))]
    cache[key] = value


class YouTubeVideoProvider(MusicProvider):
    """Music provider that searches and streams any YouTube video."""

    async def get_config_entries(self) -> tuple[ConfigEntry, ...]:
        """MA 2.11 reads these options before initializing the instance."""
        return config.build_config_entries()

    async def handle_async_init(self) -> None:
        """Set up the provider."""
        logging.getLogger("yt_dlp").setLevel(self.logger.level + 10)
        await install_package("yt-dlp[default]")
        pot_url = None
        if self.config.get_value(config.CONF_USE_PO_TOKEN, False):
            await install_package(PO_TOKEN_PLUGIN)
            url = str(self.config.get_value(config.CONF_PO_TOKEN_SERVER_URL) or "").strip()
            pot_url = (url or config.DEFAULT_PO_TOKEN_SERVER_URL).rstrip("/")
        try:
            yt_dlp = await asyncio.to_thread(importlib.import_module, "yt_dlp")
        except ImportError as err:
            raise SetupFailedError("Package yt_dlp failed to install") from err
        # Early yt-dlp releases set a fixed delay even for videos without pre-roll.
        version = getattr(getattr(yt_dlp, "version", None), "__version__", "")
        date = re.match(r"(\d{4})\.(\d{1,2})\.(\d{1,2})(?:\.|$)", str(version))
        self._use_available_at = (
            date is not None and tuple(map(int, date.groups())) >= MIN_AVAILABILITY_VERSION
        )
        self._metadata_mode = self.config.get_value(
            config.CONF_METADATA_MODE, config.DEFAULT_METADATA_MODE
        )
        self._prefetch_count = int(self.config.get_value(config.CONF_PREFETCH, config.PREFETCH_COUNT))
        self._max_age = int(self.config.get_value(config.CONF_TTL, 0)) * 60
        cookie = self.config.get_value(config.CONF_COOKIE)
        self._extractor = YouTubeExtractor(
            _yt_dlp=yt_dlp,
            logger=self.logger,
            selector=config.SELECTORS.get(self.config.get_value(config.CONF_FORMAT), "bestaudio"),
            pot_url=pot_url,
            netscape_cookie=to_netscape(str(cookie)) if cookie else None,
            diagnostics=(
                bool(self.config.get_value(config.CONF_DIAGNOSTICS, False))
                and os.getenv("MA_YOUTUBE_DIAGNOSTICS") != "0"
            ),
        )
        # Store only display metadata, never the full yt-dlp response.
        self._meta: dict[str, dict[str, Any]] = {}
        # video_id -> (format dict, expires_at)
        self._streams: dict[str, tuple[dict[str, Any], float]] = {}
        self._inflight: dict[str, asyncio.Task[tuple[dict, float, dict]]] = {}
        self._playlists: dict[str, tuple[float, playlists.PlaylistSnapshot]] = {}
        self._playlist_requests: dict[str, asyncio.Task[playlists.PlaylistSnapshot]] = {}
        self._mixes: dict[str, tuple[float, list[str]]] = {}
        self._mix_requests: dict[str, asyncio.Task[list[str]]] = {}
        self._album_years: dict[str, int] = {}
        self._artist_info: dict[str, tuple[str, str | None]] = {}  # name and avatar URL
        self._prefetch_sem = asyncio.Semaphore(PREFETCH_CONCURRENCY)
        self._search_gen = 0
        if pot_url is None:
            return
        try:
            async with self.mass.http_session.get(f"{pot_url}/ping", timeout=5) as resp:
                if resp.status != 200:
                    self.logger.warning("PO token server returned %s", resp.status)
        except Exception as err:
            self.logger.warning(
                "PO token server not reachable (%s); playback may fail", type(err).__name__
            )

    # ------------------------------------------------------------------ search

    async def search(
        self, search_query: str, media_types: list[MediaType], limit: int = 5
    ) -> SearchResults:
        """Search the requested YouTube categories in parallel."""
        result = SearchResults()
        query = search_query.strip()
        videos = MediaType.TRACK in media_types
        lists = MediaType.PLAYLIST in media_types and self.config.get_value(
            config.CONF_PLAYLISTS, True
        )
        channels = MediaType.ARTIST in media_types and self.config.get_value(
            config.CONF_CHANNELS, True
        )
        if not query or limit <= 0 or not (videos or lists or channels):
            return result
        if videos:
            self._search_gen += 1
        if video_id := extract_video_id(query):
            if videos:
                try:
                    result.tracks = [await self._get_track(video_id, origin="search")]
                except (MediaNotFoundError, UnplayableMediaError) as err:
                    self.logger.warning("Could not load %s: %s", video_id, type(err).__name__)
            return result
        size = min(limit, 20)
        jobs = {}
        if videos:
            jobs["tracks"] = self._search_videos(query, size, self._search_gen)
        if lists:
            jobs["playlists"] = self._search_playlists(query, size)
        if channels:
            jobs["artists"] = self._search_channels(query, size)
        for field, items in zip(jobs, await asyncio.gather(*jobs.values()), strict=True):
            setattr(result, field, items)
        return result

    async def _search_channels(self, query: str, size: int) -> list[Artist]:
        """Use YouTube's Channels filter, never the uploaders of video results."""
        url = "https://www.youtube.com/results?" + urlencode(
            {"search_query": query, "sp": CHANNEL_FILTER}
        )
        results: dict[str, Artist] = {}
        try:
            async with asyncio.timeout(5):
                entries = await asyncio.to_thread(self._extractor.flat_extract, url, size)
            for entry in entries[:size]:
                if not isinstance(entry, dict) or entry.get("ie_key") not in (None, "YoutubeTab"):
                    continue
                key = entry.get("id")
                if not isinstance(key, str) or not _CHANNEL_ID.fullmatch(key) or key in results:
                    continue
                if entry.get("channel_id") not in (None, key):
                    continue
                name = entry.get("channel") or entry.get("title")
                if not isinstance(name, str) or not name.strip():
                    continue
                name = name.strip()
                thumb = select_thumbnail(entry)
                avatar = thumb.url if thumb else None
                _remember(self._artist_info, key, (name, avatar), MAX_METADATA)
                results[key] = self._artist(key, name, avatar)
        except Exception as err:
            self.logger.warning("YouTube channel search failed (%s)", type(err).__name__)
        return list(results.values())

    async def _search_videos(self, query: str, size: int, generation: int) -> list[Track]:
        entries = await asyncio.to_thread(self._extractor.flat_extract, f"ytsearch{size}:{query}", size)
        tracks = self._tracks_from_entries(entries[:size])
        if self._prefetch_count and generation == self._search_gen:
            self._schedule_prefetch([t.item_id for t in tracks[:self._prefetch_count]], generation)
        return tracks

    async def _search_playlists(self, query: str, size: int) -> list[Playlist]:
        results: dict[str, Playlist] = {}
        try:
            # Leave headroom for MA's global search timeout when YouTube is slow.
            async with asyncio.timeout(5):
                entries = await asyncio.to_thread(
                    self._extractor.flat_extract, playlists.search_url(query), size
                )
            for entry in entries[:size]:
                if (info := playlists.PlaylistInfo.parse(entry)) and info.item_id not in results:
                    results[info.item_id] = info.as_playlist(self.domain, self.instance_id)
        except Exception as err:
            # A change in the playlist search response must not hide video results.
            self.logger.warning("YouTube playlist search failed (%s)", type(err).__name__)
        return list(results.values())

    # ------------------------------------------------------------- MA library

    async def sync_library(self, media_type: MediaType) -> None:
        """Keep MA's local library intact, even when yt-dlp has a session cookie."""
        # A completed empty sync can remove previously synced items and their likes.
        # Skip before MA compares library IDs, for both manual and scheduled runs.
        raise NothingToSync

    async def _empty_library(self) -> AsyncGenerator[Never]:
        """MA's default browse falls back to these iterators for empty folders."""
        return
        yield  # Keep this an async generator without emitting a placeholder.

    get_library_artists = _empty_library
    get_library_tracks = _empty_library
    get_library_playlists = _empty_library

    # ------------------------------------------------------------- public playlists

    async def get_playlist(self, prov_playlist_id: str) -> Playlist:
        """Return a read-only public playlist, independent of YouTube Mix."""
        snapshot = await self._playlist_snapshot(prov_playlist_id)
        return snapshot.info.as_playlist(self.domain, self.instance_id)

    async def get_playlist_tracks(self, prov_playlist_id: str, page: int = 0) -> list[Track]:
        """Serve zero-based pages from one snapshot. MA stops at the first empty page."""
        if page < 0:
            return []
        snapshot = await self._playlist_snapshot(
            prov_playlist_id, refresh=page == 0 and BYPASS_CACHE.get()
        )
        start = page * playlists.PAGE_SIZE
        tracks = []
        for position, entry in enumerate(snapshot.entries[start:start + playlists.PAGE_SIZE], start + 1):
            # Avoid evicting search and mix metadata when listing thousands of videos.
            cached = self._meta.get(entry["id"])
            track = self._track_from_meta(cached if cached and cached.get("_full") else entry)
            track.position = position
            tracks.append(track)
        return tracks

    async def _playlist_snapshot(
        self, playlist_id: str, *, refresh: bool = False
    ) -> playlists.PlaylistSnapshot:
        """Share extraction across concurrent detail and listing requests."""
        if not playlists.PLAYLIST_ID.fullmatch(playlist_id):
            raise MediaNotFoundError("Invalid YouTube playlist ID")
        task = self._playlist_requests.get(playlist_id)
        if task is None:
            cached = self._playlists.get(playlist_id)
            if not refresh and cached and cached[0] > time.monotonic():
                return cached[1]

            def finished(done: asyncio.Task[playlists.PlaylistSnapshot]) -> None:
                self._playlist_requests.pop(playlist_id, None)
                if not done.cancelled() and done.exception() is None:
                    _remember(
                        self._playlists, playlist_id,
                        (time.monotonic() + PLAYLIST_TTL, done.result()), MAX_PLAYLISTS,
                    )

            task = asyncio.create_task(
                asyncio.to_thread(playlists.load_playlist, self._extractor, playlist_id)
            )
            self._playlist_requests[playlist_id] = task
            task.add_done_callback(finished)
        return await asyncio.shield(task)

    # ------------------------------------------------------------- items

    async def get_track(self, prov_track_id: str) -> Track:
        """Get track details by video id."""
        return await self._get_track(prov_track_id, origin="metadata")

    async def _get_track(self, prov_track_id: str, *, origin: str) -> Track:
        meta = self._meta.get(prov_track_id)
        if not meta or not meta.get("_full"):
            try:
                _, _, meta = await self._resolve(prov_track_id, origin=origin)
            except UnplayableMediaError:
                if not meta:
                    raise
                # Keep the search result usable and retry on the next detail request.
                self.logger.debug("Using partial metadata for %s", prov_track_id)
        return self._track_from_meta(meta)

    async def get_similar_tracks(self, prov_track_id: str, limit: int = 25) -> list[Track]:
        """Return a YouTube Mix in source order. MA owns queue management."""
        if not self.config.get_value(config.CONF_RECOMMENDATIONS, True):
            return []
        if limit <= 0 or not _VIDEO_ID.fullmatch(prov_track_id):
            return []
        ids = self._cached_mix(prov_track_id)
        task = self._mix_requests.get(prov_track_id)
        state = "hit" if ids else "join" if task else "miss"
        with self._extractor.timed("similar", prov_track_id, cache=state) as event:
            if not ids:
                task = task or self._start_mix(prov_track_id, origin="similar")
                ids = await asyncio.shield(task)
            # Build fresh objects so later full metadata and stream details take precedence.
            tracks = [self._track_from_meta(self._meta[key]) for key in ids[:limit] if key in self._meta]
            event["count"] = len(tracks)
            return tracks

    def _cached_mix(self, seed: str) -> list[str]:
        """Mixes reference metadata that may have been evicted independently."""
        expires, ids = self._mixes.get(seed, (0, []))
        if expires > time.monotonic() and all(key in self._meta for key in ids):
            return ids
        return []

    def _prefetch_mix(self, seed: str) -> None:
        """Skip speculative work while any mix is in flight. Never queue a backlog."""
        if (
            not self._mix_requests
            and self.config.get_value(config.CONF_RECOMMENDATIONS, True)
            and _VIDEO_ID.fullmatch(seed)
            and not self._cached_mix(seed)
        ):
            self._start_mix(seed, origin="prefetch")

    def _start_mix(self, seed: str, *, origin: str) -> asyncio.Task[list[str]]:
        """Let MA join an ongoing lookup even if the original caller goes away."""

        def finished(task: asyncio.Task[list[str]]) -> None:
            self._mix_requests.pop(seed, None)
            # A speculative lookup may finish without anyone waiting for it.
            if not task.cancelled() and (err := task.exception()):
                self.logger.debug("Mix for %s failed: %s", seed, type(err).__name__)

        task = asyncio.create_task(self._load_mix(seed, origin=origin))
        self._mix_requests[seed] = task
        task.add_done_callback(finished)
        return task

    async def _load_mix(self, seed: str, *, origin: str) -> list[str]:
        """Fetch one bounded, flat playlist without resolving individual audio URLs."""
        with self._extractor.timed("mix", seed, origin=origin) as event:
            url = f"https://www.youtube.com/watch?v={seed}&list=RD{seed}"
            entries = await asyncio.to_thread(self._extractor.flat_extract, url, MIX_FETCH_SIZE)
            seen = {seed}
            ids = []
            for entry in entries[:MIX_FETCH_SIZE]:
                if not isinstance(entry, dict) or entry.get("ie_key") not in (None, "Youtube"):
                    continue
                key = entry.get("id")
                if not isinstance(key, str) or not _VIDEO_ID.fullmatch(key) or key in seen:
                    continue
                if entry.get("live_status") in ("is_live", "is_upcoming", "post_live"):
                    continue
                if entry.get("is_live") or entry.get("availability") == "private":
                    continue
                if not isinstance(entry.get("title"), str) or not entry["title"].strip():
                    continue
                if entry["title"] in ("[Private video]", "[Deleted video]"):
                    continue
                self._cache_metadata(key, entry, full=False)
                seen.add(key)
                ids.append(key)
                if len(ids) == MIX_SIZE:
                    break
            if ids:
                _remember(self._mixes, seed, (time.monotonic() + MIX_TTL, ids), MAX_MIXES)
            event["count"] = len(ids)
            return ids

    async def get_album(self, prov_album_id: str) -> Album:
        """Resolve the informational album mapping MA follows on track detail requests."""
        artist_key, _, album_key = prov_album_id.partition(":")
        if not artist_key or not album_key:
            raise MediaNotFoundError("Invalid YouTube album reference")
        artist = unquote(artist_key)
        return Album(
            item_id=prov_album_id,
            provider=self.instance_id,
            name=unquote(album_key),
            year=self._album_years.get(prov_album_id),
            is_playable=False,
            artists=UniqueList([
                ItemMapping(
                    media_type=MediaType.ARTIST,
                    item_id="name:" + artist.replace("/", " "),
                    provider=self.instance_id,
                    name=artist,
                )
            ]),
            provider_mappings={
                ProviderMapping(
                    item_id=prov_album_id,
                    provider_domain=self.domain,
                    provider_instance=self.instance_id,
                    available=False,
                )
            },
        )

    async def get_album_tracks(self, prov_album_id: str) -> list[Track]:
        """A credited album has no YouTube playlist ID or reliable track list."""
        return []

    @use_cache(CHANNEL_TTL, cache_none=False)
    async def _channel_page(self, channel_id: str) -> dict[str, Any] | None:
        """Share one anonymous /videos lookup between the artist and its uploads."""
        try:
            async with asyncio.timeout(5):
                info = await asyncio.to_thread(
                    self._extractor.flat_extract,
                    f"https://www.youtube.com/channel/{channel_id}/videos",
                    CHANNEL_UPLOADS,
                    True,
                )
        except Exception as err:
            self.logger.warning("YouTube channel lookup failed (%s)", type(err).__name__)
            return None
        if not isinstance(info, dict) or not info:
            return None
        if any(info.get(k) not in (None, channel_id) for k in ("id", "channel_id")):
            return None
        name = info.get("channel") or info.get("title")
        name = name.strip() if isinstance(name, str) else ""
        description = info.get("description")
        uploads = self._channel_uploads(info.get("entries"), channel_id, name)
        if not name and not uploads:
            return None
        return {
            "name": name,
            "description": description.strip() if isinstance(description, str) else None,
            "uploads": uploads,
            **channel_artwork(info),
        }

    @staticmethod
    def _channel_uploads(entries: Any, channel_id: str, name: str) -> list[dict[str, Any]]:
        """Cache only public display fields, never full yt-dlp responses or stream URLs."""
        if not isinstance(entries, list):
            return []
        uploads = []
        for row in entries[:CHANNEL_UPLOADS]:
            if not isinstance(row, dict):
                continue
            key = row.get("id")
            if not isinstance(key, str) or not _VIDEO_ID.fullmatch(key):
                continue
            if row.get("is_live") or row.get("live_status") in ("is_live", "is_upcoming"):
                continue
            if row.get("availability") not in (None, "public", "unlisted"):
                continue
            entry = {k: row[k] for k in (
                "id", "title", "duration", "channel", "channel_id", "uploader",
                "track", "artist", "artists", "album", "album_artist", "release_year",
            ) if k in row}
            # Flat /videos rows often omit their parent channel entirely.
            if name and not any(entry.get(k) for k in ("channel", "uploader", "channel_id")):
                entry.update(channel=name, channel_id=channel_id)
            if thumb := select_thumbnail(row):
                entry["thumbnail"] = thumb.url
            uploads.append(entry)
        return uploads

    async def get_artist(self, prov_artist_id: str) -> Artist:
        """Enrich real channels even when a track or search already supplied a name."""
        name, avatar = self._artist_info.get(prov_artist_id, (None, None))
        if prov_artist_id.startswith("name:"):
            return self._artist(prov_artist_id, name or prov_artist_id[5:], avatar)
        page = (
            await self._channel_page(prov_artist_id)
            if _CHANNEL_ID.fullmatch(prov_artist_id) else None
        )
        if not page:
            return self._artist(prov_artist_id, name or prov_artist_id, avatar)
        if not name and page["name"]:
            name = page["name"]
            if self._metadata_mode == "auto":
                name = clean_channel(name)
        avatar = page["avatar"] or avatar
        if name:
            _remember(self._artist_info, prov_artist_id, (name, avatar), MAX_METADATA)
        return self._artist(prov_artist_id, name or prov_artist_id, avatar, page)

    def _artist(
        self, prov_artist_id: str, name: str, avatar: str | None, page: dict | None = None
    ) -> Artist:
        """Use the same identity and provider mapping in search and artist details."""
        url = (
            "https://www.youtube.com/results?" + urlencode({"search_query": name})
            if prov_artist_id.startswith("name:")
            else f"https://www.youtube.com/channel/{prov_artist_id}"
        )
        artist = Artist(
            item_id=prov_artist_id,
            provider=self.instance_id,
            name=name,
            provider_mappings={
                ProviderMapping(
                    item_id=prov_artist_id,
                    provider_domain=self.domain,
                    provider_instance=self.instance_id,
                    url=url,
                )
            },
        )
        if _CHANNEL_ID.fullmatch(prov_artist_id):
            artist.metadata.links = {MediaItemLink(type=LinkType.YOUTUBE, url=url)}
        images = {ImageType.THUMB: avatar}
        if page:
            artist.metadata.description = page["description"] or None
            images[ImageType.BANNER] = page["banner"]
            images[ImageType.FANART] = page["background"]
        artist.metadata.images = UniqueList([
            MediaItemImage(type=kind, path=path, provider=self.instance_id, remotely_accessible=True)
            for kind, path in images.items() if path
        ])
        return artist

    async def get_artist_toptracks(self, prov_artist_id: str) -> list[Track]:
        """Channel uploads, or a search for the artist name."""
        if prov_artist_id.startswith("name:"):
            entries = await asyncio.to_thread(
                self._extractor.flat_extract, f"ytsearch20:{prov_artist_id[5:]}", CHANNEL_UPLOADS
            )
            return self._tracks_from_entries(entries)
        if not _CHANNEL_ID.fullmatch(prov_artist_id):
            return []
        page = await self._channel_page(prov_artist_id)
        return self._tracks_from_entries(page["uploads"]) if page else []

    # ------------------------------------------------------------- streaming

    def _availability_delay(self, fmt: dict, event: dict) -> float:
        """Check the selected audio URL's absolute start time at the point of use."""
        if not self._use_available_at:
            event["availability"] = "unsupported"
            return 0.0
        if fmt.get("available_at") is None:
            event["availability"] = "missing"
            return 0.0
        try:
            available_at = float(fmt["available_at"])
        except (TypeError, ValueError, OverflowError):
            available_at = math.nan
        if not math.isfinite(available_at):
            event["availability"] = "invalid"
            return 0.0
        delay = max(0.0, available_at - time.time())
        if delay > MAX_STREAM_WAIT:
            # A partial wait would still hand MA a URL before its reported start.
            event["availability"] = "over_limit"
            return 0.0
        event["available_in_ms"] = round(delay * 1000)
        return delay

    async def get_stream_details(self, item_id: str, media_type: MediaType) -> StreamDetails:
        """Return stream details (direct googlevideo url) for a video."""
        cached = self._streams.get(item_id)
        remaining = cached[1] - time.time() if cached else 0
        state = "miss" if not cached else "hit" if remaining > 0 else "stale"
        with self._extractor.timed("stream", item_id, cache=state, ttl_s=int(remaining)) as event:
            if cached and state == "hit":
                fmt, expires_at = cached
            else:
                fmt, expires_at, _ = await self._resolve(item_id, origin="playback")
            event["format"] = fmt.get("format_id")
            # download=False skips yt-dlp's own wait. Keep it outside shared
            # resolution so prefetch and metadata never have to wait for playback.
            event["wait_ms"] = 0
            if delay := self._availability_delay(fmt, event):
                start = time.perf_counter()
                try:
                    await asyncio.sleep(delay)
                finally:
                    event["wait_ms"] = round((time.perf_counter() - start) * 1000)
            return StreamDetails(
                provider=self.instance_id,
                item_id=item_id,
                audio_format=audio_format_from_stream(fmt),
                stream_type=StreamType.HTTP,
                path=fmt["url"],
                can_seek=True,
                allow_seek=True,
                expiration=max(1, int(expires_at - time.time())),
            )

    async def _resolve(
        self, video_id: str, *, origin: str
    ) -> tuple[dict, float, dict]:
        """A cancelled search must not cancel a concurrent playback request."""
        task = self._inflight.get(video_id)
        joined = task is not None
        if task is None:
            def finished(task: asyncio.Task) -> None:
                self._inflight.pop(video_id, None)
                if not task.cancelled():
                    task.exception()  # observe failures even if every waiter cancelled

            task = asyncio.create_task(self._do_resolve(video_id, origin))
            self._inflight[video_id] = task
            task.add_done_callback(finished)

        # MA requests track details before similar tracks. Give audio first access
        # to the worker pool, including when we join an existing search prefetch.
        if origin == "metadata":
            self._prefetch_mix(video_id)
        if joined:
            with self._extractor.timed("join", video_id, origin=origin):
                return await asyncio.shield(task)
        return await asyncio.shield(task)

    async def _do_resolve(self, video_id: str, origin: str) -> tuple[dict, float, dict]:
        with self._extractor.timed("resolve", video_id, origin=origin) as event:
            info, fmt = await asyncio.to_thread(self._extractor.full_extract, video_id, origin)
            event["format"] = fmt.get("format_id")
            if self._extractor.diagnostics:
                self._availability_delay(fmt, event)
        now = time.time()
        # Apply the safety margin to YouTube's deadline, never to the user's shorter TTL.
        expiry = parse_qs(urlparse(fmt["url"]).query).get("expire", [""])[0]
        expires_at = now + DEFAULT_STREAM_URL_EXPIRATION
        if expiry.isdecimal():
            expires_at = int(expiry) - STREAM_MIN_REMAINING
        if self._max_age:
            expires_at = min(expires_at, now + self._max_age)
        _remember(self._streams, video_id, (fmt, expires_at), MAX_STREAMS)
        meta = self._cache_metadata(video_id, info, full=True)
        return fmt, expires_at, meta

    def _schedule_prefetch(self, video_ids: list[str], gen: int) -> None:
        # MA searches while you type: only prefetch for the search that is
        # still the latest after PREFETCH_DELAY seconds.

        async def _prefetch(video_id: str) -> None:
            await asyncio.sleep(PREFETCH_DELAY)
            if gen != self._search_gen:
                return
            async with self._prefetch_sem:
                if gen != self._search_gen:
                    return
                cached = self._streams.get(video_id)
                if cached and cached[1] - time.time() > 0:
                    return
                try:
                    await self._resolve(video_id, origin="prefetch")
                except Exception as err:
                    self.logger.debug("Prefetch of %s failed: %s", video_id, type(err).__name__)

        for video_id in video_ids:
            self.mass.create_task(_prefetch(video_id))

    # ------------------------------------------------------------- parsing

    def _tracks_from_entries(self, entries: list[dict[str, Any]]) -> list[Track]:
        tracks: list[Track] = []
        for entry in entries:
            if not entry:
                continue
            video_id = entry.get("id")
            if not video_id or len(video_id) != 11:
                continue  # channel / playlist result
            if entry.get("live_status") in ("is_upcoming", "is_live"):
                continue
            meta = self._cache_metadata(video_id, entry, full=False)
            tracks.append(self._track_from_meta(meta))
        return tracks

    def _cache_metadata(self, video_id: str, info: dict[str, Any], *, full: bool) -> dict[str, Any]:
        """Merge search and playback data without downgrading resolved metadata."""
        meta = self._meta.get(video_id, {"id": video_id})
        for key in (
            "title", "channel", "uploader", "channel_id", "duration", "artists", "artist",
            "track", "album", "album_artist", "release_date", "release_year",
            "description", "genres", "genre",
        ):
            value = info.get(key)
            if key not in ("artists", "genres", "duration", "release_year"):
                if not isinstance(value, str) or not value.strip():
                    continue
            if value is not None and value != "" and (full or key not in meta):
                meta[key] = value
        if full:
            meta["_full"] = True
            meta["chapters"] = parse_chapters(info.get("chapters"), info.get("duration"))
            meta["upload_date"] = parse_date(info.get("upload_date"))
            meta["language"] = info.get("language")
            for key in ("track_number", "disc_number"):
                number = str(info.get(key) or "")
                if number.isascii() and number.isdigit() and len(number) <= 5 and int(number):
                    meta[key] = int(number)
        meta["thumbnail"] = select_thumbnail(info, meta.get("thumbnail"))
        _remember(self._meta, video_id, meta, MAX_METADATA)
        return meta

    def _track_from_meta(self, meta: dict[str, Any]) -> Track:
        video_id = meta["id"]
        channel = meta.get("channel") or meta.get("uploader") or "YouTube"
        title = meta.get("title") or meta.get("track") or video_id
        credits = text_values(meta.get("artists"), meta.get("artist"))
        if self._metadata_mode == "original":
            names = [channel]
        elif self._metadata_mode == "credits":
            title = meta.get("track") or title
            names = credits or [channel]
        else:
            channel = clean_channel(channel)
            parsed_artist, parsed_title = split_artist_title(title, channel)
            title = meta.get("track") or parsed_title
            names = credits or [parsed_artist or channel]
        cached = self._streams.get(video_id)
        audio_format = (
            audio_format_from_stream(cached[0])
            if cached and cached[1] - time.time() > 0
            else AudioFormat()
        )
        video_url = f"https://www.youtube.com/watch?v={video_id}"
        uploaded = meta.get("upload_date")
        track = Track(
            item_id=video_id,
            provider=self.instance_id,
            name=title,
            provider_mappings={
                ProviderMapping(
                    item_id=video_id,
                    provider_domain=self.domain,
                    provider_instance=self.instance_id,
                    available=True,
                    url=video_url,
                    details=json.dumps({"upload_date": uploaded.date().isoformat()}) if uploaded else None,
                    audio_format=audio_format,
                )
            },
            disc_number=meta.get("disc_number", 1),
            track_number=meta.get("track_number", 0),
        )
        for name in names:
            # A label, festival or uploader is not necessarily the performer.
            artist_id = "name:" + name.replace("/", " ")
            if name.casefold() == channel.casefold() and meta.get("channel_id"):
                artist_id = meta["channel_id"]
            # Keep channel details obtained from a direct channel search.
            if artist_id not in self._artist_info:
                _remember(self._artist_info, artist_id, (name, None), MAX_METADATA)
            track.artists.append(
                ItemMapping(
                    media_type=MediaType.ARTIST,
                    item_id=artist_id,
                    provider=self.instance_id,
                    name=name,
                )
            )
        track.metadata.links = {MediaItemLink(type=LinkType.YOUTUBE, url=video_url)}
        if channel_id := meta.get("channel_id"):
            track.metadata.links.add(MediaItemLink(
                type=LinkType.YOUTUBE,
                url=f"https://www.youtube.com/channel/{quote(channel_id, safe='')}",
            ))
        track.metadata.chapters = meta.get("chapters")
        language = meta.get("language")
        if isinstance(language, str) and language.strip():
            track.metadata.languages = UniqueList([language.strip()])
        track.metadata.description = meta.get("description")
        track.metadata.genres = set(text_values(meta.get("genres"), meta.get("genre"))) or None
        track.metadata.release_date, year = release_info(meta)
        if album := meta.get("album"):
            # YouTube supplies a name, but no browsable album ID.
            artist = meta.get("album_artist") or (credits or names)[0]
            album_id = f"{quote(artist, safe='')}:{quote(album, safe='')}"
            if year is not None:
                _remember(self._album_years, album_id, year, MAX_METADATA)
            track.album = ItemMapping(
                media_type=MediaType.ALBUM,
                item_id=album_id,
                provider=self.instance_id,
                name=album,
                year=year,
                available=False,
                is_playable=False,
            )
        if (duration := meta.get("duration")) is not None:
            try:
                track.duration = max(0, int(duration))
            except (TypeError, ValueError, OverflowError):
                pass  # An unknown duration should not discard the entire search page.
        thumbnail = meta.get("thumbnail")
        track.metadata.images = UniqueList(
            [
                MediaItemImage(
                    type=ImageType.THUMB,
                    path=(
                        thumbnail.url if thumbnail else f"https://i.ytimg.com/vi/{video_id}/hqdefault.jpg"
                    ),
                    provider=self.instance_id,
                    remotely_accessible=True,
                )
            ]
        )
        return track
