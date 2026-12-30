# YouTube – a custom Music Assistant provider

Search YouTube and play audio from videos and public playlists in Music Assistant. This unofficial
fork of [Csaba Rácz’s provider](https://github.com/raczcsaba/ma-youtube-provider)
adds configurable audio selection, URL caching, diagnostics and Spanish translations.

- **Native MA search:** results appear in MA's normal search, in their own "YouTube" section.
- **YouTube channels** appear in All and Artists. Open a channel to see its uploads
  or save it to your MA library.
- **Public playlists** appear in All and Playlists searches by default. Search by name,
  open a playlist and use MA's play, shuffle or queue controls.
- **Browse → YouTube** shows artists, tracks and playlists saved in Music Assistant.
  No YouTube sign-in is required.
- **Video links** (`watch`, `youtu.be`, `shorts`, `music.youtube.com`) open the video if
  the search client and server preserve its ID. MA 2.11.3 can lowercase search text,
  which can break case-sensitive YouTube IDs.
- **Video thumbnails** use the largest measured image reported by yt-dlp. If dimensions
  are missing, the provider uses yt-dlp’s primary thumbnail or falls back to `hqdefault.jpg`.
  Playback or preloading can improve the cached image for later views. Selecting an
  image adds no network requests.
- **Similar tracks** come from YouTube Mix by default. Music Assistant controls autoplay.
- **Preloading** prepares the stream addresses of the first three results by default.
- **Artist view:** public channel artwork, description, a YouTube link and up to 25 recent
  uploads when available. Artists identified only by name still use a video search.
- **Optional PO Token server:** off by default. Some videos may require authentication.

This fork targets Music Assistant **2.11.3** and is marked **Beta** in the Marketplace.

> **Disclaimer.** This project is not affiliated with, endorsed by, or supported by Music Assistant, YouTube or
> Google. It contains no YouTube code or content. Playback relies on [yt-dlp](https://github.com/yt-dlp/yt-dlp)
> and [bgutil-ytdlp-pot-provider](https://github.com/Brainicism/bgutil-ytdlp-pot-provider), which is optional.
> Using it may conflict with YouTube's Terms of Service. You are responsible for how you use it. Please
> don't report problems with it to the Music Assistant team.

## Docker Compose installation (MA 2.11.3)

For a new installation, run these commands from the directory containing your Compose file.

```sh
mkdir -p providers
git clone https://github.com/rlibanez/music-assistant-youtube.git providers/music-assistant-youtube
```

Check the provider directory of the running image before installing or upgrading:

```sh
docker exec music-assistant-server python -c 'import music_assistant; print(music_assistant.__path__[0] + "/providers")'
```

Add the following entry to the existing MA service volumes, adjusting both paths.
Mount only the youtube directory. Keep the existing data and music mounts.
If your clone is still named `ma-youtube-provider`, keep that name in the source path.

```yaml
- type: bind
  source: ./providers/music-assistant-youtube/youtube
  target: /app/venv/lib/python3.14/site-packages/music_assistant/providers/youtube
  read_only: true
  bind:
    create_host_path: false
```

Run `docker compose up -d` for a new mount. For Python changes within the
existing mount, restart the MA container. Skip the legacy injector and cron.
Add YouTube in Marketplace once. An existing instance keeps its ID (domain `youtube`).
Open its settings under Music sources. Advanced options may be hidden.
This code runs with the server's permissions. Review changes before deploying.

## Provider settings

Music Assistant uses the language of each connected client. English is the
default and fallback. Spanish is included. Enable **Show advanced settings**
to see the cache, diagnostic, PO Token and cookie options.

| English | Español | Default | Behavior |
|---|---|---|---|
| Audio preference | Preferencia de audio | Automatic (bestaudio) | Prefer Opus or Prefer AAC prioritizes that codec when available. Both fall back to automatic selection. |
| Metadata handling | Tratamiento de metadatos | Music metadata without inference | Choose how the provider presents titles and artists in search and playback. |
| Enable YouTube recommendations | Activar recomendaciones de YouTube | On | Use YouTube Mix for similar tracks and continuous playback. |
| Search YouTube channels | Buscar canales de YouTube | On | Include public channels when MA requests artists. |
| Search YouTube playlists | Buscar listas de reproducción de YouTube | On | Include public playlists when MA requests them. |
| Search results to preload | Resultados que se precargan | 3 | Prepare URLs for 0–5 results. Set to 0 to disable search preloading. |
| Maximum URL cache duration (minutes) | Duración máxima de la caché de URL (minutos) | 0 | Use YouTube’s expiration with a 10-minute safety margin, or one hour if no expiration is available. Set 1–360 to cap reuse. |
| YouTube diagnostics (YTDIAG) | Diagnóstico de YouTube (YTDIAG) | Off | Log timings and video IDs at INFO level. |
| Use a PO Token server | Utilizar servidor PO Token | Off | Enable only for an existing server. |
| PO Token server URL | URL del servidor PO Token | `http://127.0.0.1:4416` | Editable when the preceding switch is on. |
| YouTube cookie (optional) | Cookie de YouTube (opcional) | Empty | Use a private session cookie in HTTP Cookie header format only if needed. |

Save any changes and test a new track. The provider keeps up to 128 stream URLs
and 1,024 entries each for videos and artists in memory, evicting the oldest
writes first. Music Assistant maintains its own cache. The provider streams
audio on demand and leaves pause behavior to MA.

### Find YouTube channels

Search by name in **Artists** or **All** (**Artistas** or **Todo**). Select
**YouTube** under **Sources** to narrow the results. Try `Metallica` or
`ARTE Concert`. YouTube channels can belong to performers, labels, broadcasters
or other uploaders. The provider keeps the channel name and ID, so you can
distinguish `Metallica` from `Metallica - Topic`. See [YouTube channels and artist
identification](#youtube-channels-and-artist-identification) before saving a channel.

Use **⋮ → Add to library** to save the channel under **Browse → YouTube → Artists**.
Searching alone does
not save channels or change how the provider credits artists on videos.

**Search YouTube channels** is on by default. It runs one anonymous lookup
in parallel with other requested categories, with a five-second timeout and
up to 20 results. It does not preload audio. Turning it off skips this lookup
and leaves saved channels accessible. MA may still show cached results.

### Channel details

Open a channel from search, a track or **Browse → YouTube → Artists**. When MA
requests a channel by its YouTube ID, the provider supplies its public description,
avatar, banner, background and a link to YouTube where available. The MA client
chooses which images to display. A channel can have artwork without a description.
The **Top tracks** section lists up to 25 recent uploads in YouTube order.

The channel page and uploads share a single anonymous, lightweight lookup of the
channel's Videos tab. MA caches the public display data for 30 minutes. A refresh
that bypasses MA's cache requests a fresh copy. If the lookup fails or times out
after five seconds, the provider keeps any known name and avatar and can retry
on the next request. Searching for channels and resolving audio do not fetch
channel pages.

Credits identified only by name (`name:`) keep their existing search results.
The provider never assigns another channel's images or description by matching
names. This feature leaves existing MA library entries and favorites untouched.

### Public YouTube playlists

Search for a name such as `Alcest Kodama` in **All** or **Playlists**. Look for
the playlist title, channel and thumbnail. Open it to play or shuffle the
whole list, play a single track or add selections to the queue. MA manages
these actions. Videos keep their original order, including repeated entries.

**Search YouTube playlists** defaults to on, including existing installations.
When MA requests tracks and playlists, their searches run in parallel,
with up to 20 results of each type. The provider waits up to five seconds for
playlist search. If that lookup fails, video results are still available.
Turn the setting off to skip playlist searches. Already known playlists remain
playable. This setting is independent of YouTube Mix and search preloading.
MA may continue to show cached results after settings change.

Only ordinary public playlists with `PL` IDs are supported. Search by name
because the MA search box can alter playlist links. A video link containing
both `v` and `list` still targets the video. Playlist search and listing use
anonymous requests, even if a playback cookie is configured. The provider
offers read-only access and does not sync your YouTube account.

Opening a playlist fetches its full list of lightweight video entries once.
Large playlists can take several seconds. The provider skips entries marked
private, deleted, live, upcoming or otherwise restricted before dividing
the list into pages of 100 for MA. Actual availability can change at playback.
Listing never resolves audio URLs. Concurrent requests share the same lookup.
The provider caches up to eight lists in memory for ten minutes. Refreshing
the track list in MA requests a new copy.

### Browse the Music Assistant library

Open **Browse → YouTube** (**Explorar → YouTube** in Spanish). Music Assistant
provides the **Artists**, **Tracks** and **Playlists** folders (**Artistas**,
**Canciones** and **Listas de reproducción**). Each folder shows items saved
to the local MA library from this YouTube source. MA handles sorting and paging.

Use **⋮ → Add to library** (**Añadir a la biblioteca**) on a YouTube item.
For example, save a public playlist from search and open it under **Playlists**.
It stays available if you disable playlist search. Use **⋮ → Remove from library**
(**Eliminar de la biblioteca**) to remove it. Favorites and listening history
remain available in MA's usual views.

MA may display synchronization settings for these folders. The provider skips
both manual and scheduled account syncs, even when a cookie is configured for
yt-dlp. MA keeps your saved items and favorites when you select **Sync now**.
Library changes stay in MA. Opening a playlist or playing a track can still
contact YouTube.

If you tested the earlier Browse preview, playlists listed only in its URL
field are not imported. Save them through **Add to library** to keep them in
Browse. Playlists already saved in MA appear automatically.

### YouTube recommendations

**Enable YouTube recommendations** is on by default, including upgrades with no
saved preference. Save the setting to reload the provider. When enabled, the
provider advertises `SIMILAR_TRACKS`. Open a YouTube track in Music Assistant
to see similar tracks or start a continuous mix. To keep an ordinary queue
playing after your selections end, enable Autoplay in MA and choose similar
tracks as its source. MA decides what to enqueue and may use other sources.
MA 2.11.3 excludes suggestions longer than 20 minutes from dynamic radio mixes.

Turn this option off to withdraw the capability and stop YouTube Mix lookups.
MA can still show suggestions from other providers, such as Last.fm. If a
video has no mix or yt-dlp cannot retrieve it, the provider returns an empty
list so MA can try another source.

When MA needs full details for a track, the provider can fetch its YouTube Mix
while yt-dlp resolves the metadata and audio URL. MA can use the track as soon
as those details are ready. If MA asks for recommendations, it reuses the mix
or waits for the lookup already in progress.

This can add a YouTube request even if MA never asks for similar tracks.
Each provider instance starts at most one background mix at a time and skips
preloading while another mix is loading. Searches (including pasted links),
search preloading and stream URL requests alone never start a mix. The search
preload count only controls search results.

For each mix, yt-dlp reads a limited set of playlist entries without
resolving their audio URLs. The provider returns up to 25 distinct videos in
YouTube order, excluding the starting video, live streams, upcoming premieres
and entries marked private or deleted. Availability is checked again on playback.
Concurrent requests for the same video share a lookup. The provider caches
up to 32 nonempty mixes in memory for 15 minutes each. This cache is separate
from the stream URL cache and MA's own caches.

### Optional PO Token server

The switch defaults to off even if a URL is already saved. When off, the
provider skips installing `bgutil-ytdlp-pot-provider`, skips the `/ping` check
and disables token requests in yt-dlp. Existing plugins remain installed.

To use a running server, enable the switch, enter a URL reachable from the MA
container and save. The provider installs the client plugin and checks the
connection. An unavailable server triggers a warning. Deploy the server
separately. Turn the switch off to disable the integration.

### Translations

- [youtube/strings.json](youtube/strings.json) holds the English source.
- [youtube/translations/es.json](youtube/translations/es.json) holds Spanish.
- [youtube/manifest.json](youtube/manifest.json) also carries the English
  description for Marketplace before the provider loads.

The provider registers its strings at setup for Docker bind mounts. MA resolves
the description, labels, help text and audio preference titles for each client.
MA supplies the standard Browse folder names and shared controls such as log
level. Changing language keeps the same configuration keys and saved values.

To add a language, copy `youtube/strings.json` to `youtube/translations/<locale>.json`
using a locale supported by MA. Translate the text values only. Keep the keys,
including `auto`, `credits`, `original`, `opus` and `aac`, unchanged. Missing translations fall back
to English. Deploy the whole `youtube/` directory, restart the MA container
and reopen the settings page. No provider reinstallation is needed.

### Icons

The color and monochrome SVGs use the [official YouTube brand assets](https://brand.youtube/youtube-icon).
YouTube is a trademark of Google LLC. This independent provider uses the domain `youtube`.

## Music metadata

Choose **Metadata handling** in the YouTube provider settings. Save the change
and run a new search. Previously cached results or queued tracks may retain their
earlier labels.

The default applies when there is no stored `metadata_mode` value. Music Assistant
may omit settings that matched the previous default. To keep title inference after
upgrading, select **Music metadata with inference** and save.

- **Music metadata with inference** (*Metadatos musicales con inferencias*)
  uses music credits when available and otherwise
  interprets the title. For example, `AC/DC - Thunderstruck (Official Video)`
  appears as `Thunderstruck` by `AC/DC`. Compact titles such as
  `Metallica-Master Of Puppets (Lyrics)` also work. Spaced separators take
  priority. A matching channel can disambiguate compact titles, even with
  multiple hyphens. Otherwise, a single compact dash needs a music label
  such as `(Lyrics)` or a capitalized, multiword song title with an artist
  prefix of at least three characters. This keeps names like `Wu-Tang Clan`
  intact. Titles starting with common numeric, English or Spanish dates
  keep their original wording. Inference can still misidentify ambiguous titles.
- **Music metadata without inference** (*Metadatos musicales sin inferencias*, default)
  uses
  `track` for the song title and `artists` or `artist` for the performers. Each
  missing field falls back independently to the unmodified video title or channel.
  For example, a title beginning with `30 Sep 26 -` stays intact when no song title
  is supplied. Quick searches may initially show the video title and channel.
  Later views can display credits once track details, preloading or playback supply them.
- **Keep original YouTube titles** (*Conservar títulos originales de YouTube*)
  uses the video title verbatim and displays
  the channel as the artist, even after preloading. This is useful for interviews,
  podcasts and uploads with similar titles. The channel can be a label or festival.

All three modes send the same search terms to YouTube and keep the same video IDs,
thumbnails and audio selection. The setting affects how the provider presents
results. It does not change the search query or request extra data.

With inference enabled, the provider
recognizes concert titles such as `Artist Live at Venue` and keeps live versions distinct
from studio recordings. A channel can belong to a festival or label, so it serves as
the artist only when the title and structured credits provide no better match.

### Track details

Text searches still use lightweight results and the configured prefetch count.
When Music Assistant requests an individual track, the provider fetches full
details if it only has a search result. It shares the extraction with concurrent
preloading or playback and caches the result even if the video has no music
credits. If audio resolution fails temporarily, the search details remain
available and the next request can retry.

Full details can include song and artist credits, album, description, genres,
disc and track numbers, language and named chapters with timestamps. The provider
supplies links to the video and, when its ID is available, the publishing channel.
The YouTube upload date is stored as ISO `upload_date` in the source mapping's
`details` JSON. Music Assistant clients decide which fields to display. Chapters
do not create separate tracks. When Music Assistant opens a track, the provider
resolves its album credit locally using the album name, artist and cached year.
These credits have no YouTube playlist ID, so the album remains informational
with no playback or track list.

The release date takes priority over the copyright year for the album year.
If only the year is known, it is shown on the album without inventing a track date.
The upload date and YouTube categories are never used as release dates or genres.

## Provider layout

Deploy the entire `youtube/` directory together. Updating only `__init__.py`
from a single-file release will leave the required modules missing.

| Module | Responsibility |
|---|---|
| `__init__.py` | Music Assistant entry point, supported features and translation registration |
| `provider.py` | Search, local library support, media items, stream resolution, caching and preloading |
| `playlists.py` | Public playlist search filter, read-only metadata and lightweight track listings |
| `config.py` | Settings, defaults and audio format preferences |
| `extractor.py` | yt-dlp requests, cookie handling and diagnostic timings |
| `parsers.py` | Video IDs, channel names, titles and audio metadata |

## Tests

[![Tests](https://github.com/rlibanez/music-assistant-youtube/actions/workflows/tests.yml/badge.svg?branch=main)](https://github.com/rlibanez/music-assistant-youtube/actions/workflows/tests.yml)

GitHub Actions runs the suite on Python 3.14 for pushes to branches and pull
requests targeting `main`. To start a run manually, open **Actions → Tests → Run workflow**.

To reproduce the checks locally, run these commands from the repository root
with Python 3.14 in an active virtual environment.

```sh
python -m pip install -r requirements-test.txt
python -m unittest discover -s tests -v
```

The pinned dependencies apply only to tests. The suite uses the real yt-dlp
format selector and Music Assistant models with simulated server and network
responses. It runs offline after installation and needs no YouTube credentials.
Tests cover English and Spanish settings, translation fallback, native Browse
capabilities, empty folders and the sync guard with and without a cookie. Channel
tests cover artwork selection, missing metadata, anonymous requests, failures
and separation of artist credits from uploader details.
Stream timing tests use a simulated clock to cover preloading, cached and fresh
URLs, cancellation, and compatibility with older yt-dlp versions.

## How it works
| Step | What happens |
|---|---|
| Search | Flat video search (`ytsearchN:`) and separate channel and playlist searches when requested. These lookups do not resolve audio. |
| Prefetch | Stream URLs for the top 3 results by default are resolved 1 s after the last search. Search-as-you-type only prefetches the newest query. |
| Play | Uses the cached stream URL if it's still valid, otherwise resolves one (about 1.5–4.5 s). By default, this fork uses yt-dlp’s `bestaudio` selector and reports the selected codec, bitrate, sample rate and channel count when available. |
| Titles | With inference enabled, splits `Artist - Title (Official Video)` into artist and title, removes common junk tags, and falls back to the channel name. |

`yt-dlp[default]` is installed at startup. The PO Token plugin is only requested when enabled.

### When a stream URL becomes available

YouTube can return HTTP 403 if a player opens an audio URL too early. With
yt-dlp 2025.12.08 or later, the provider checks the selected audio format's
`available_at` timestamp just before handing the URL to Music Assistant.
It waits only for the time left, even on a cache hit. Search, metadata lookups
and preloading can finish while the URL is still pending. For example, if
the URL becomes available after five seconds and preloading gave it a
three-second head start, playback waits two seconds. Reusing the same URL
after that adds no delay.

Some older yt-dlp versions reported a fixed delay for every track. The provider
hands over the URL immediately if the version is older or unrecognized, the
timestamp is missing or invalid, or the remaining delay exceeds 45 seconds.

## Known limitations
- Audio only (MA has no video playback).
- Unofficial and unsupported: a future MA version may change internal APIs and break it.
- Live streams and upcoming premieres are skipped.
- HTTP 403 errors can still occur if YouTube refuses the URL for another reason
  or the provider has no usable start time.

### YouTube channels and artist identification

> [!WARNING]
> Music Assistant treats saved YouTube channels as artists. A broadcaster such
> as **ARTE Concert** or a label such as **Napalm Records** can therefore appear
> in your **Artists** library even when someone else performs the music.

MA may group a YouTube channel with an artist of the same name from another
provider. Check the provider icons on the artist page before selecting
**Add to library**. If MA has linked several sources, the saved artist may
appear in each provider’s **Artists** folder in Browse.

Turning off **Search YouTube channels** only skips channel searches. It leaves
saved artists and their links intact. Depending on your [metadata settings](#music-metadata)
and the credits available, a video may still show its channel as the artist.

## License
[Apache-2.0](LICENSE), the same license as Music Assistant. See [NOTICE](NOTICE) for attributions.

## Diagnosing playback delays

INFO diagnostics are off by default. Enable them in the provider options. Setting
`MA_YOUTUBE_DIAGNOSTICS=1` alone no longer enables logging. To force it off, set
`MA_YOUTUBE_DIAGNOSTICS=0` in the server environment and recreate the container.
For Docker, follow the server log (adjust the container name if needed):

```sh
docker logs --since 1m -f --timestamps music-assistant-server 2>&1 | grep --line-buffered YTDIAG
```

Play a video, wait for prefetch to finish, then pause, resume, seek forward
and seek back, spacing the actions apart. Note the time of each action.
Match start and end by id. Durations are in milliseconds and overlap, so
do not add them together. Video IDs are logged and can reveal listening history.

- `stream` measures MA's request for stream details. A hit reuses the URL.
  A miss or stale entry needs resolution. `ttl_s` reports remaining reuse time
  at the start of the request. `wait_ms` measures time spent waiting for availability.
- Compare `available_in_ms` on the `resolve` and `stream` end lines for the same
  video. It shows the time remaining until the reported start at each check. A zero
  means the reported start time has passed. If the check is skipped, look for
  `availability=unsupported` (yt-dlp version), `missing`, `invalid` or `over_limit`.
- `join` waits for an existing resolution instead of starting another.
- `resolve` includes worker scheduling, yt-dlp setup, extraction and format selection.
- `yt-dlp.full` times the actual extract_info call for playback, metadata,
  pasted links or search preloading. `yt-dlp.flat` is a search, channel, playlist or mix lookup.
  Look for `origin=channel_search` for channel searches, `origin=channel` for channel
  pages and uploads, `origin=playlist_search` for playlists and `origin=playlist`
  when loading a playlist from YouTube.
- `mix` measures a YouTube Mix lookup for a seed video. Check whether
  `origin=prefetch` overlaps `resolve` for the same video ID. An explicit
  request that starts a new lookup uses `origin=similar`.
- `similar` measures how long MA waits for recommendations and reports the
  result count. A `cache=hit` reuses a completed mix, `cache=join` waits for
  an ongoing lookup and `cache=miss` starts a new one.
- The provider cannot see the seek position or distinguish resume from seek.
  MA may reuse stream details without calling the provider. These timers do
  not measure audio transfers, FFmpeg or player buffering.
