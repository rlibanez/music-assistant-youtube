"""Synchronous yt-dlp operations for use in worker threads."""

from __future__ import annotations

import asyncio
import logging
import re
import time
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from io import StringIO
from itertools import count
from typing import Any
from urllib.parse import parse_qs, urlsplit

from music_assistant_models.errors import MediaNotFoundError, UnplayableMediaError

_EVENT_IDS = count(1)
CHANNEL_FILTER = "EgIQAg=="


def to_netscape(cookie: str) -> str:
    """Convert a raw 'a=b; c=d' cookie header to netscape format for yt-dlp."""
    lines = ["# Netscape HTTP Cookie File"]
    for part in cookie.split(";"):
        if "=" not in part:
            continue
        name, value = part.strip().split("=", 1)
        lines.append(f".youtube.com\tTRUE\t/\tTRUE\t2000000000\t{name}\t{value}")
    return "\n".join(lines) + "\n"


@dataclass(slots=True, repr=False)
class YouTubeExtractor:
    """Hold per-instance options and create a fresh YoutubeDL for each request."""

    _yt_dlp: Any
    logger: logging.Logger
    selector: str
    pot_url: str | None
    netscape_cookie: str | None
    diagnostics: bool

    @contextmanager
    def timed(self, operation: str, video_id: str, **fields: Any) -> Iterator[dict[str, Any]]:
        """Log correlated timings without recording search text, URLs or credentials."""
        if not self.diagnostics or not self.logger.isEnabledFor(logging.INFO):
            yield fields
            return
        safe_id = video_id if re.fullmatch(r"[a-zA-Z0-9_-]{11}", video_id) else "-"
        tag = f"YTDIAG id={next(_EVENT_IDS)} op={operation} video={safe_id}"
        details = " ".join(f"{key}={value}" for key, value in fields.items())
        self.logger.info("%s start %s", tag, details)
        status = "ok"
        start = time.perf_counter()
        try:
            yield fields
        except (Exception, asyncio.CancelledError) as err:
            status = type(err).__name__
            raise
        finally:
            elapsed_ms = (time.perf_counter() - start) * 1000
            details = " ".join(f"{key}={value}" for key, value in fields.items())
            self.logger.info("%s end status=%s ms=%.1f %s", tag, status, elapsed_ms, details)

    def _base_opts(self) -> dict[str, Any]:
        opts: dict[str, Any] = {
            "quiet": True,
            "no_warnings": True,
            "noplaylist": True,
            "extractor_args": {
                "youtube": {"skip": ["translated_subs", "dash"]},
            },
        }
        if self.pot_url is not None:
            opts["extractor_args"]["youtubepot-bgutilhttp"] = {"base_url": [self.pot_url]}
        else:
            # An already installed plugin can otherwise probe its default localhost URL.
            opts["extractor_args"]["youtube"]["fetch_pot"] = ["never"]
        if self.netscape_cookie:
            opts["cookiefile"] = StringIO(self.netscape_cookie)
        return opts

    def flat_extract(self, src: str, max_items: int | None = 20, whole: bool = False) -> Any:
        opts = self._base_opts()
        opts.update({"extract_flat": "in_playlist", "skip_download": True, "playlistend": max_items})
        opts.pop("noplaylist")
        origin = "search" if src.startswith("ytsearch") else "channel"
        if "&list=RD" in src:
            origin = "mix"
        elif src.startswith("https://www.youtube.com/results?"):
            filters = parse_qs(urlsplit(src).query)
            origin = "channel_search" if filters.get("sp") == [CHANNEL_FILTER] else "playlist_search"
        elif src.startswith("https://www.youtube.com/playlist?"):
            origin = "playlist"
        if origin in ("channel", "channel_search", "playlist_search"):
            opts.update(socket_timeout=4, extractor_retries=0)
        if origin in ("channel", "channel_search", "playlist_search", "playlist"):
            # Public lookups must not use a playback cookie.
            opts.pop("cookiefile", None)
        with self._yt_dlp.YoutubeDL(opts) as ydl:
            try:
                with self.timed("yt-dlp.flat", "-", origin=origin):
                    info = ydl.extract_info(src, download=False) or {}
            except self._yt_dlp.utils.DownloadError as err:
                self.logger.warning("YouTube %s failed (%s)", origin, type(err).__name__)
                return {} if whole else []
        if whole:
            return info
        return info.get("entries") or []

    def full_extract(self, video_id: str, origin: str) -> tuple[dict[str, Any], dict[str, Any]]:
        url = f"https://www.youtube.com/watch?v={video_id}"
        with self._yt_dlp.YoutubeDL(self._base_opts()) as ydl:
            try:
                with self.timed("yt-dlp.full", video_id, origin=origin):
                    info = ydl.extract_info(url, download=False)
            except self._yt_dlp.utils.DownloadError as err:
                msg = str(err)
                if "unavailable" in msg.lower() or "private" in msg.lower():
                    raise MediaNotFoundError(f"Video {video_id} is unavailable") from None
                raise UnplayableMediaError(f"Could not resolve audio for {video_id}") from None
            if not info or info.get("live_status") in ("is_upcoming", "is_live"):
                raise UnplayableMediaError(f"Video {video_id} is not available on demand")
            selector = ydl.build_format_selector(self.selector)
            fmt = next(selector({"formats": info.get("formats") or []}), None)
        if not fmt or not fmt.get("url"):
            raise UnplayableMediaError(f"No audio stream found for {video_id}")
        return info, fmt
