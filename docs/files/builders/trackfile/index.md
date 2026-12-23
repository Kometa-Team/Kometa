# Track Lists

Build track-level Music collections and `music_playlists` from local `.csv`,
`.m3u`, or `.m3u8` files in file order. No external service configuration or
third-party account is required.

`track_file` only runs on Music libraries at track level. Movie and Show
libraries reject it, and `http://` or `https://` URLs are not accepted.

## Usage {#track-file-builder}

`track_file` accepts a single local file path or a YAML list of local file
paths. Multiple files are read in the listed order and combined as one ordered
builder, so `collection_order: custom` and `music_playlists` accept them without
hitting the single-builder limit.

=== "Single collection file"

    Builds a track-level collection in the order listed in the file. Omitting
    `builder_level` defaults to `track`.

    ```yaml
    collections:
      Road Trip:
        track_file: config/lists/road-trip.csv
        collection_order: custom
        sync_mode: sync
    ```

=== "Multiple files"

    Reads the opening file first, then appends the second file in order as a
    single builder.

    ```yaml
    collections:
      Combined Mix:
        track_file:
          - config/lists/warmup.m3u8
          - config/lists/main-set.csv
        collection_order: custom
        sync_mode: sync
    ```

=== "Music playlist"

    Creates or updates a regular playlist in configured Music libraries from a
    local file.

    ```yaml
    music_playlists:
      Evening Acoustic:
        track_file: config/lists/evening-acoustic.m3u
        sync_mode: sync
    ```

## CSV format {#csv-format}

CSV files are read as UTF-8 (with or without a BOM). The first row must be a
header row containing `artist`, `album`, and `title` (matched case-insensitively
after trimming whitespace). The `album` header is required, though individual
`album` cells may be blank.

| Field | Required | Accepted headers | Notes |
|:------|:---------|:-----------------|:------|
| Artist | Yes | `artist`, `artist name`, `artist name(s)` | Required on each track row |
| Album | Yes | `album`, `album name` | Header required; cell may be empty |
| Title | Yes | `title`, `track`, `track name`, `name` | Required on each track row |
| Duration | No | `duration`, `time` | Positive seconds (whole or decimal), `m:ss`, or `h:mm:ss` up to 24 hours; unusable or out-of-range values are logged and ignored |
| Duration (ms) | No | `duration (ms)`, `track duration (ms)` | Positive milliseconds up to 24 hours (such as Exportify exports); used when no `duration` or `time` header is present; unusable or out-of-range values are logged and ignored |

Extra columns such as `Playlist name`, `Type`, `ISRC`, or `Spotify - id` are
ignored. One collection or playlist definition always creates one list; a
playlist-name column does not split the file into multiple playlists.

If any required header is missing, or if no tracks are parsed from the file(s),
Kometa fails the definition and leaves the collection unchanged. Blank rows are
ignored, and rows missing either artist or title are skipped and logged.

```csv
Track name,Artist Name(s),Album,Duration,Playlist name
First Song,First Artist,Album A,3:00.5,Road Trip
Second Song,Second Artist,,210,Road Trip
```

## M3U and M3U8 format {#m3u-format}

Extended playlist files (`.m3u` and `.m3u8`) are read as UTF-8 (with or without
a BOM) using their metadata directives:

* `#EXTINF:<duration>,<artist> - <title>` supplies the track metadata. Positive
  seconds (whole or decimal), `m:ss`, or `h:mm:ss` values up to 24 hours set the
  duration; `-1` and `0` count as no duration, and values that cannot be parsed
  or exceed 24 hours are logged and ignored. Artist and title split on the first
  ` - `.
* Optional `#EXTALB:<album>` or `#EXTALBUM:<album>` before the location line
  sets the album name for that track.
* Blank lines and other `#` lines (such as `#EXTM3U` and comments) are ignored.
* Location lines are **never opened, checked on disk, or fetched**. A location
  line without a preceding `#EXTINF` entry is skipped and logged.

```text
#EXTM3U
#EXTINF:210,First Artist - First Song
#EXTALB:Album A
/music/First Artist/Album A/01 First Song.flac
#EXTINF:-1,Second Artist - Second Song
/music/Second Artist/Single/Second Song.mp3
```

## Track matching and skips {#track-matching}

Kometa matches each entry against tracks already in your Music library in this
order:

1. Exact artist, album, and title match when all three are present.
2. Artist, title, and duration match (within 2 seconds) when a positive duration
   is provided.
3. Unique artist and title match when only one track in the library shares that
   artist and title.

At each step, Kometa compares the artist against the Plex album artist first and
falls back to the Plex track artist (used on compilation albums such as Various
Artists) when no album-artist match exists.

Kometa does not guess an album when multiple tracks share the same artist and
title without a deciding album or duration. Tracks matched more than once stay
at their first position.

Any entry that cannot be matched (not found or ambiguous) is omitted from the
collection or playlist, logged as `Track File: skipped ...`, and recorded in the
missing-tracks report. If no tracks are parsed from the configured file(s) (such
as a header-only CSV or an empty M3U), Kometa raises
`Track File Error: No tracks found.` so `sync_mode: sync` will not clear the
collection.
