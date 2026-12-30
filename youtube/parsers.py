"""Parse YouTube links, display names and audio format metadata."""

from __future__ import annotations

import math
import re
from datetime import datetime
from typing import Any, NamedTuple
from urllib.parse import urlsplit

from music_assistant_models.enums import ContentType
from music_assistant_models.media_items import AudioFormat, MediaItemChapter

# MA replaces "/" with " " in the query before calling providers, so accept both
_VIDEO_ID_RE = re.compile(
    r"(?:youtube\.com[/\s]+(?:watch\?(?:\S*&)?v=|shorts[/\s]+|live[/\s]+|embed[/\s]+|v[/\s]+)"
    r"|youtu\.be[/\s]+)([A-Za-z0-9_-]{11})"
)
# Only remove standalone video labels. Parentheses can be part of a song title.
_JUNK_RE = re.compile(
    r"\s*[\(\[【]\s*(?:official\s+)?(?:hd\s+|hq\s+|4k\s+)?"
    r"(?:(?:music\s+)?video|audio(?:\s+only)?|art\s+track|lyrics?(?:\s*video)?|"
    r"video\s*clip|clip|hd|hq|4k|full\s*hd|visuali[sz]er|official)\s*[\)\]】]",
    re.IGNORECASE,
)
_LEADING_TAG_RE = re.compile(
    r"^(?:\s*[|│]?\s*[\[【\(]\s*(?:mv|full version)\s*[\]】\)]\s*[|│]?\s*)+",
    re.IGNORECASE,
)
_LIVE_LABEL_RE = re.compile(r"\(official live video\)", re.IGNORECASE)
_MUSIC_LABEL_RE = re.compile(
    r"[\[(【]\s*(?:official\s+video|(?:official\s+)?(?:lyrics?(?:\s+video)?|music\s+video|"
    r"audio(?:\s+only)?|art\s+track|live\s+video))\s*[\])】]",
    re.IGNORECASE,
)
_MONTH = (
    r"(?:jan(?:uary)?|ene(?:ro)?|feb(?:ruary|rero)?|mar(?:ch|zo)?|apr(?:il)?|abr(?:il)?|"
    r"may(?:o)?|jun(?:e|io)?|jul(?:y|io)?|aug(?:ust)?|ago(?:sto)?|sep(?:t(?:ember|iembre)?)?|"
    r"oct(?:ober|ubre)?|nov(?:ember|iembre)?|dec(?:ember)?|dic(?:iembre)?)\.?"
)
_DATE_PREFIX_RE = re.compile(
    r"^(?:\d{4}[-./]\d{1,2}[-./]\d{1,2}|\d{1,2}[-./]\d{1,2}[-./]\d{2,4}|"
    rf"\d{{1,2}}\s+(?:de\s+)?{_MONTH}\s+(?:de\s+)?\d{{2,4}}|"
    rf"{_MONTH}\s+\d{{1,2}},?\s+\d{{2,4}})\b",
    re.IGNORECASE,
)
_CONCERT_RE = re.compile(
    r"^(?P<artist>[^|,()]+?),?\s+(?P<title>(?:full\s+)?live\s+(?:at|from)\s+.+)$",
    re.IGNORECASE,
)
MAX_ARTIST_LEN = 40
_CHANNEL_SUFFIX_RE = re.compile(r"(?:\s*-\s*Topic|VEVO|\s+Official)$", re.IGNORECASE)


class Thumbnail(NamedTuple):
    """Keep only the selected image and its pixel count in the metadata cache."""

    pixels: int
    url: str


def _thumbnail_url(value: Any) -> str | None:
    """Accept HTTPS YouTube image URLs, preserving any signed query string."""
    if not isinstance(value, str) or any(c.isspace() for c in value):
        return None
    # YouTube sometimes omits the scheme on channel avatars.
    if value.startswith("//"):
        value = "https:" + value
    try:
        parts = urlsplit(value)
    except ValueError:
        return None
    if (
        parts.scheme == "https"
        and (
            re.fullmatch(r"[a-z0-9-]+\.ytimg\.com", parts.netloc.lower())
            or parts.netloc.lower() in {"yt3.ggpht.com", "yt3.googleusercontent.com"}
        )
        and parts.path
    ):
        return value
    return None


def _image_size(image: dict[str, Any]) -> tuple[int, int]:
    try:
        width, height = int(image["width"]), int(image["height"])
    except (KeyError, TypeError, ValueError, OverflowError):
        return 0, 0
    return (width, height) if width > 0 and height > 0 else (0, 0)


def select_thumbnail(info: dict[str, Any], previous: Thumbnail | None = None) -> Thumbnail | None:
    """Prefer the largest measured image. yt-dlp also lists unverified, unsized URLs."""
    best = previous
    primary = _thumbnail_url(info.get("thumbnail"))
    if primary and (best is None or not best.pixels):
        best = Thumbnail(0, primary)
    images = info.get("thumbnails")
    if not isinstance(images, (list, tuple)):
        return best
    for image in images:
        if not isinstance(image, dict):
            continue
        url = _thumbnail_url(image.get("url"))
        if not url:
            continue
        width, height = _image_size(image)
        if not width:
            continue
        pixels = width * height
        if best is None or pixels > best.pixels or (pixels == best.pixels and url == primary):
            best = Thumbnail(pixels, url)
    return best


def channel_artwork(info: dict[str, Any]) -> dict[str, str | None]:
    """Keep the square channel icon separate from YouTube's wide banner crops."""
    avatar = banner = background = None
    icon_size = banner_size = 0
    images = info.get("thumbnails")
    if not isinstance(images, (list, tuple)):
        images = ()
    for image in images:
        if not isinstance(image, dict):
            continue
        url = _thumbnail_url(image.get("url"))
        if not url:
            continue
        # yt-dlp labels the original images but reports no dimensions for them.
        if image.get("id") == "banner_uncropped":
            background = url
            continue
        if image.get("id") == "avatar_uncropped":
            avatar = avatar or url
            continue
        width, height = _image_size(image)
        if width == height and width > icon_size:
            avatar, icon_size = url, width
        elif width > height and width * height > banner_size:
            banner, banner_size = url, width * height
    return {
        "avatar": avatar,
        "banner": banner or background,
        "background": background or banner,
    }


def extract_video_id(text: str) -> str | None:
    """Return the video id if text is a YouTube link."""
    if match := _VIDEO_ID_RE.search(text):
        return match.group(1)
    return None


def clean_channel(name: str) -> str:
    """Strip ' - Topic' / 'VEVO' style suffixes from a channel name."""
    return _CHANNEL_SUFFIX_RE.sub("", name or "").strip() or (name or "Unknown")


def split_artist_title(raw_title: str, channel: str) -> tuple[str | None, str]:
    """Split 'Artist - Title (Official Video)' into (artist, title).

    Returns artist None when the title has no artist part (use the channel).
    """
    title = _LIVE_LABEL_RE.sub("(Live)", raw_title)
    title = _LEADING_TAG_RE.sub("", title).strip() or title
    if _DATE_PREFIX_RE.match(title):
        return None, raw_title
    title = _JUNK_RE.sub("", title).strip() or raw_title
    # Match the concert before splitting venue names such as AB - Ancienne Belgique.
    if match := _CONCERT_RE.fullmatch(title):
        artist = match["artist"].strip()
        if (
            artist and len(artist) <= MAX_ARTIST_LEN
            and not artist.endswith(("-", "–", "—"))
            and not re.search(r"\s[-–—]\s", artist)
        ):
            concert = match["title"]
            for sep in (" – ", " — ", " - "):
                prefix, found, suffix = concert.rpartition(sep)
                if found and prefix and suffix.casefold() == channel.casefold():
                    concert = prefix
                    break
            return artist, concert[0].upper() + concert[1:]
    for sep in (" - ", " – ", " — ", " | "):
        if sep in title:
            artist, name = title.split(sep, 1)
            artist, name = artist.strip(), name.strip()
            if artist and name and sep != " | ":
                if len(artist) > MAX_ARTIST_LEN or "|" in artist:
                    # not a real artist name -> keep full title, use the channel
                    return None, title
                return artist, name
            if sep == " | " and artist and name.casefold() == channel.casefold():
                # Keep both parts unless the suffix repeats the channel.
                return None, artist
    # Spaced separators take priority over hyphens inside artist and song names.
    # A matching channel also disambiguates names such as "blink-182".
    if "|" not in title and title.casefold() != channel.casefold():
        dashes = list(re.finditer(r"[-–—]", title))
        for dash in dashes:
            if dash.start() > MAX_ARTIST_LEN:
                break
            artist = title[:dash.start()].strip()
            name = title[dash.end():].strip()
            if not artist or not name:
                continue
            if artist.casefold() == channel.casefold():
                return artist, name
            # Short prefixes can be part of a compound name such as Wu-Tang Clan.
            if len(dashes) == 1 and any(c.isalpha() for c in artist):
                multiword = len(artist) >= 3 and name[0].isupper() and len(name.split()) > 1
                if multiword or (name[0].isalpha() and _MUSIC_LABEL_RE.search(raw_title)):
                    return artist, name
        if dashes:
            return None, raw_title
    return None, title


def text_values(plural: Any, singular: Any) -> list[str]:
    """Prefer a structured list and preserve names containing commas or slashes."""
    for value in (plural, singular):
        items = value if isinstance(value, (list, tuple)) else [value]
        names = [item.strip() for item in items if isinstance(item, str) and item.strip()]
        if names:
            return list(dict.fromkeys(names))
    return []


def parse_chapters(raw: Any, duration: Any) -> list[MediaItemChapter] | None:
    """Keep ordered, named YouTube chapters without guessing timestamps."""
    if not isinstance(raw, list):
        return None

    def seconds(value: Any) -> float | None:
        if type(value) in (float, int) and 0 <= value < math.inf:
            return float(value)
        return None

    limit = seconds(duration)
    chapters: list[MediaItemChapter] = []
    for item in raw:
        if not isinstance(item, dict):
            continue
        name = item.get("title")
        start = seconds(item.get("start_time"))
        end = seconds(item.get("end_time"))
        if not isinstance(name, str) or not name.strip() or start is None:
            continue
        if limit and start >= limit:
            continue
        if chapters and (start <= chapters[-1].start or start < (chapters[-1].end or 0)):
            continue
        if end is not None and (end <= start or (limit and end > limit)):
            end = None
        chapters.append(MediaItemChapter(
            position=len(chapters) + 1, name=name.strip(), start=start, end=end,
        ))
    return chapters or None


def parse_date(value: Any) -> datetime | None:
    """Read an eight-digit yt-dlp date without filling in missing parts."""
    date = str(value or "")
    if re.fullmatch(r"[0-9]{8}", date):
        try:
            return datetime.strptime(date, "%Y%m%d")
        except ValueError:
            pass
    return None


def release_info(meta: dict[str, Any]) -> tuple[datetime | None, int | None]:
    """A full release date takes precedence over a recording copyright year."""
    if released := parse_date(meta.get("release_date")):
        return released, released.year
    year = str(meta.get("release_year") or "")
    return None, int(year) if re.fullmatch(r"[1-9][0-9]{3}", year) else None


def audio_format_from_stream(fmt: dict[str, Any]) -> AudioFormat:
    """Map the selected yt-dlp audio format to MA, without guessing a codec."""
    container = ContentType.try_parse(fmt.get("audio_ext") or fmt.get("ext") or "?")
    codec_name = (fmt.get("acodec") or "?").lower()
    codec = (
        ContentType.AAC if codec_name.startswith("mp4a.40.") else ContentType.try_parse(codec_name)
    )
    # MA 2.11 has no WebM content type. Use the actual audio codec in that case.
    audio = AudioFormat(
        content_type=codec if container == ContentType.UNKNOWN else container,
        codec_type=codec,
    )
    if str(fmt.get("audio_channels")).isdigit():
        audio.channels = int(fmt["audio_channels"])
    if fmt.get("asr"):
        audio.sample_rate = int(fmt["asr"])
    if fmt.get("abr"):
        audio.bit_rate = round(fmt["abr"])
    return audio
