"""Public YouTube playlists. Keep only display data between MA page requests."""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Any
from urllib.parse import parse_qs, urlencode, urlsplit

from music_assistant_models.enums import ImageType, LinkType
from music_assistant_models.errors import MediaNotFoundError, ResourceTemporarilyUnavailable
from music_assistant_models.media_items import (
    MediaItemImage,
    MediaItemLink,
    Playlist,
    ProviderMapping,
    UniqueList,
)

from .extractor import YouTubeExtractor
from .parsers import Thumbnail, select_thumbnail

# Ordinary user playlists have PL IDs of different lengths. Exclude Mix, uploads,
# account lists and auto-generated albums, which have different semantics.
PLAYLIST_ID = re.compile(r"PL[A-Za-z0-9_-]{1,100}")
_VIDEO_ID = re.compile(r"[A-Za-z0-9_-]{11}")
PAGE_SIZE = 100


def search_url(query: str) -> str:
    """YouTube's Playlists filter. ytsearchN selects videos only."""
    return "https://www.youtube.com/results?" + urlencode(
        {"search_query": query, "sp": "EgIQAw=="}
    )


def configured_id(value: str) -> str | None:
    """Keep the original case. Never pass a user-supplied URL to the extractor."""
    value = value.strip()
    if PLAYLIST_ID.fullmatch(value):
        return value
    try:
        parts = urlsplit(value)
    except ValueError:
        return None
    if parts.scheme not in ("https", "http"):
        return None
    host = parts.netloc.lower()
    if host == "youtu.be":
        if not _VIDEO_ID.fullmatch(parts.path.strip("/")):
            return None
    elif host in ("youtube.com", "www.youtube.com", "music.youtube.com", "m.youtube.com"):
        if parts.path.rstrip("/") not in ("/playlist", "/watch"):
            return None
    else:
        return None
    ids = parse_qs(parts.query, keep_blank_values=True).get("list", [])
    return ids[0] if len(ids) == 1 and PLAYLIST_ID.fullmatch(ids[0]) else None


def playlist_url(playlist_id: str) -> str:
    return f"https://www.youtube.com/playlist?list={playlist_id}"


def _text(value: Any) -> str:
    return value.strip() if isinstance(value, str) else ""


@dataclass(frozen=True, slots=True)
class PlaylistInfo:
    """Metadata shared by search results and opened playlists."""

    item_id: str
    title: str
    owner: str
    thumbnail: Thumbnail | None

    @classmethod
    def parse(cls, raw: Any) -> PlaylistInfo | None:
        if not isinstance(raw, dict) or raw.get("ie_key") not in (None, "YoutubeTab"):
            return None
        key = _text(raw.get("id"))
        title = _text(raw.get("title"))
        if not PLAYLIST_ID.fullmatch(key) or not title:
            return None
        if raw.get("availability") not in (None, "public"):
            return None
        owner = _text(raw.get("channel")) or _text(raw.get("uploader"))
        return cls(key, title, owner, select_thumbnail(raw))

    def as_playlist(self, domain: str, instance_id: str) -> Playlist:
        url = playlist_url(self.item_id)
        playlist = Playlist(
            item_id=self.item_id, provider=instance_id, name=self.title, owner=self.owner,
            is_editable=False, is_dynamic=False,
            provider_mappings={ProviderMapping(
                item_id=self.item_id, provider_domain=domain,
                provider_instance=instance_id, url=url,
            )},
        )
        playlist.metadata.links = {MediaItemLink(type=LinkType.YOUTUBE, url=url)}
        if self.thumbnail:
            playlist.metadata.images = UniqueList([MediaItemImage(
                type=ImageType.THUMB, path=self.thumbnail.url,
                provider=instance_id, remotely_accessible=True,
            )])
        return playlist


@dataclass(slots=True)
class PlaylistSnapshot:
    """One consistent, filtered sequence for all pages, independent of the video cache."""

    info: PlaylistInfo
    entries: list[dict[str, Any]]


def _public_info(raw: Any, playlist_id: str) -> PlaylistInfo:
    """Require explicit public visibility on direct playlist lookups."""
    if not isinstance(raw, dict) or not raw:
        raise ResourceTemporarilyUnavailable("Could not retrieve YouTube playlist")
    info = PlaylistInfo.parse(raw)
    if not info or info.item_id != playlist_id or raw.get("availability") != "public":
        raise MediaNotFoundError("YouTube playlist is unavailable or not public")
    return info


def load_preview(extractor: YouTubeExtractor, playlist_id: str) -> PlaylistInfo:
    """Get title, owner and image without loading subsequent YouTube pages."""
    return _public_info(extractor.flat_extract(playlist_url(playlist_id), 1, True), playlist_id)


def load_playlist(extractor: YouTubeExtractor, playlist_id: str) -> PlaylistSnapshot:
    """Extract a finite list once in a worker. Never resolve individual videos here."""
    raw = extractor.flat_extract(playlist_url(playlist_id), None, True)
    info = _public_info(raw, playlist_id)
    if not isinstance(raw.get("entries"), list):
        raise ResourceTemporarilyUnavailable("Incomplete YouTube playlist response")
    entries = []
    for row in raw["entries"]:
        if not isinstance(row, dict) or row.get("ie_key") not in (None, "Youtube"):
            continue
        key = _text(row.get("id"))
        title = _text(row.get("title"))
        if not _VIDEO_ID.fullmatch(key) or not title:
            continue
        if title.casefold() in ("[private video]", "[deleted video]"):
            continue
        if row.get("is_live") or row.get("live_status") in ("is_live", "is_upcoming", "post_live"):
            continue
        if row.get("availability") not in (None, "public", "unlisted"):
            continue
        entries.append({
            "id": key, "title": title, "duration": row.get("duration"),
            "channel": _text(row.get("channel")) or _text(row.get("uploader")),
            "channel_id": _text(row.get("channel_id")), "thumbnail": select_thumbnail(row),
        })
    return PlaylistSnapshot(info, entries)
