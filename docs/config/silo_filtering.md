# Silo search and filtering

Select items using the metadata available to your Silo account and profile. Missing values do not match, including negative filters.

[Back to Silo setup](silo.md)

To require native smart collections, set
[`allow_smart_fallback: false`](settings.md#allow-smart-fallback) in global or library
settings. Definitions that need an ordinary collection fallback are then skipped
with a warning, leaving existing collections untouched.

## Choose how to select items

| Method | Use it for |
| :--- | :--- |
| `library_all: true` | All items at the configured movie, show, season, or episode level |
| `library_search` | Supported metadata searches against your Silo library |
| Collection `filters` | Narrowing the items returned by builders |
| `smart_filter` | A native Silo query, or supported rules Kometa translates or evaluates locally |

`library_all` and `library_search` don't need a Plex connection. The older names `silo_all`, `plex_all` and `plex_search` still work but are deprecated. Unsupported Plex-only fields, labels, and collection-membership conditions produce errors.

## Smart collections and local filtering

Silo accepts native query documents under `smart_filter`. Supported metadata rules cover tags, people, years, relative dates, runtime, stored ratings, and bitrate.

When a supported rule cannot run as a native query, Kometa creates an ordinary collection and rebuilds it each run. The log identifies the fallback. Matching and sorting happen before the result limit is applied.

??? info "Shared field readers and native queries"

    Silo smart collections accept native query documents under `smart_filter`. Kometa translates supported metadata rules to native queries, including tags, people, production years, relative dates, runtime, stored ratings, and bitrate. For supported fields or modifiers that the native query engine cannot express, `smart_filter` becomes an ordinary collection rebuilt by Kometa on each run. The log identifies that fallback; matching and sorting happen before the result limit is applied. `library_search`, collection `filters`, and overlays use the same metadata-backed field readers. Unsupported Plex-only fields, labels, and unavailable collection-membership state still report explicit errors.

## Search and filter fields

| Metadata | Supported fields |
| --- | --- |
| Titles and descriptions | `title`, `summary`/`overview`, `original_title`, `sort_title`, `tagline`, `show_title` |
| Tags and identity | `genre`, `studio`, `network`, `country`/`origin_country`, `keyword`, `original_language`, `content_rating`, `actor`, `director`, `writer`, `producer`, `type`, `status`, `show_status` |
| Dates | `release`, `added`, `first_episode_aired`, `last_episode_aired`, `last_played` when reported |
| Years and counts | `year`, `decade`, `versions`, `seasons`, `episodes`, `season_number`, `episode_number`, `advisory_age` |
| Video | `resolution`, `aspect`, `width`, `height`, `video_codec`, `video_profile`, `video_range`, `video_bit_depth`, `video_bitrate`, `frame_rate`, `reference_frames`, `dovi_profile`, `dovi_level` |
| Audio and subtitles | `channels`, `audio_codec`, `audio_profile`, `audio_track_title`, `subtitle_track_title`, `audio_language`, `subtitle_language`, `audio_bit_depth`, `audio_sample_rate`, `audio_bitrate` |
| Files | `filepath`, `folder`, `container`, `edition`, `release_type`, `file_size`, `bitrate` |
| Duration and ratings | `duration`/`runtime` (minutes), `duration_seconds`, `critic_rating`, `audience_rating`, `user_rating` (0–10), `rating_imdb`, `rating_tmdb`, `rating_rt_critic`, `rating_rt_audience` (Rotten Tomatoes raw scores are 0–100) |
| Flags and progress | `duplicate`, `hdr`, `has_dolby_vision`, `hdr10plus`, `atmos` (reported track title/profile), `interlaced`, `has_edition`, `unmatched`, `watched`, `is_favorite`, `in_watchlist`, `not_interested`, `is_in_progress`, `position_seconds`, `plays`/`progress` when listing metrics report them |

## Comparisons and groups

| Value type | Available comparisons |
| :--- | :--- |
| Number | Equality, `.not`, `.gt`, `.gte`, `.lt`, `.lte` |
| Text | Contains, `.is`, `.isnot`, `.not`, `.begins`, `.ends`, `.regex` |
| Tags | Comma-separated alternatives, plus `.count_gt`, `.count_gte`, `.count_lt`, `.count_lte` |
| Date | Relative day counts, `.before`, `.after`, `.regex` |

Combine conditions in nested `all` and `any` groups, using mappings or lists of mappings. Regular expressions and values in explicit lists keep literal commas.

For example, these filters select items with an aspect ratio near 4:3 and at least six audio channels:

```yaml
filters:
  aspect.gt: 1.32
  aspect.lt: 1.34
  channels.gte: 6
```

## Units and missing metadata

- `duration` and `runtime` use minutes; `duration_seconds` uses seconds.
- File `bitrate` uses `kbps` (1,000 bits per second). Audio and video track bit rates use bits per second.
- Generic rating fields use 0–10. The raw Rotten Tomatoes fields use 0–100.
- The explicit content-rating alternative `None` matches unrated items. Other missing ratings do not match a known rating.
- Unknown numbers and flags are not treated as zero or false.

Aspect ratios use the reported ratio or video dimensions. For aspect, dimensions, channels, file size, and bit rates, filters use the largest known value across versions.

??? info "Aspect, rating sources, and metadata visibility"

    Tag searches accept comma-separated alternatives, as used by the content-rating overlay defaults. Regular expressions and individual values in explicit lists keep literal commas. The explicit content-rating alternative `None` matches unrated items; other missing ratings do not match a known rating.

    Aspect ratios accept the reported ratio (`1.33:1`, `4:3`) or fall back to width divided by height, rounded to two decimal places. Aspect, dimensions, channel count, and file sizes and bit rates use the largest known value across versions, matching Kometa's media-filter behavior. File `bitrate` is in `kbps` (1,000 bits per second); track `audio_bitrate` and `video_bitrate` are in bits per second, as Silo reports them. Rating sources also use stored `ratings`/`rating_sources` when the direct field is absent. Missing numeric, date, and boolean metadata does not match, including negative filters; unknown values are not treated as zero or false.

    These capabilities use metadata Silo returns for the acting account/profile. They do not fetch missing provider data, infer file paths from names, or manufacture play counts. Some listing metrics are only present for the corresponding listing sort, and metadata visibility may hide paths or ratings.

## Episodes and alternate versions

Episode collections accept `type: episodes` (or `episode`) within a show library. `episode_air_date` matches episode air dates, with release dates as a fallback. On show or season selectors it matches any dated child episode, using the shared episode catalog. These filters are rebuilt locally when they cannot be expressed as a native smart query.

The `duplicate` flag matches items with more than one file version, including alternate resolutions or editions grouped under one Silo item. It does not detect separate catalog entries for the same movie. Unknown version metadata matches neither `duplicate: true` nor `duplicate: false`.

## Select items for overlays

Supported `library_search` overlay selectors run locally. Their options are narrower than the general field reference above; unsupported fields and modifiers produce errors. Plex sort, limit, and type options are unavailable in these selectors.

??? info "Supported overlay fields and matching rules"

    Silo evaluates a subset of `library_search` overlay selectors locally using catalog item details. Nested `all`/`any` groups support `title`, `year`, `resolution`, `edition`, `filepath`, `hdr`, `has_dolby_vision`, `genre`, `studio`, and `country`. String fields accept `.regex`, `.is`, `.not`, `.isnot`, `.begins`, and `.ends`; HDR and Dolby Vision selectors require boolean values. Item details are reused within a run. Filepath matching requires Silo to expose `file_path` to the configured user; missing metadata does not match, including negative filters. Dolby Vision matching uses Silo's `overlay_summary.hdr` value. Unknown fields and modifiers report errors rather than selecting the entire library. Plex sorting/limit/type options are not yet supported in these local selectors. This selector support does not imply full compatibility with every Plex overlay definition or rendering feature.

See [artwork and overlays](silo_overlays.md) for tracking, original-poster backups, and removal.

### Show and episode state

`unplayed_episodes`, `episode_unplayed`, `episode_progress`, `episode_unmatched`,
and `show_unmatched` are supported in local searches, collection filters, and
locally rebuilt smart filters. The episode fields inspect the selected show's
child episodes (or the selected season's episodes); on an episode they inspect
that episode. `show_unmatched` applies to shows.

`unplayed_episodes: false` requires no unplayed episodes and no unknown episode
watched state. `episode_unplayed: false` matches a played episode, even when other
episodes remain unplayed. Likewise, `episode_progress` and `episode_unmatched`
match any episode with the requested boolean state. Missing state matches neither
boolean value. An empty show matches `unplayed_episodes: false`, but neither value
of the other episode fields. State uses the configured user/profile, and episode
metadata is reused within a run.

Unmatched uses Silo's reported `matched`/`unmatched` status.

### Additional local sorts

Local searches and rebuilt smart filters support `season`, `show`, `viewed`,
`episode_added`, `episode_release`, `unplayed`, `resolution`, `content_rating`,
`progress`, and standalone `random` at their supported item levels. See the
[sort reference](../files/builders/plex/sort-options.md#sorting-on-jellyfin-emby-and-silo)
for aggregation rules and server differences. A YAML list supports multiple sort
fields. Unknown values stay last, and sorting or shuffling runs before `limit`.
