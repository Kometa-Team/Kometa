# Jellyfin and Emby search and filtering

Filters choose items using the metadata saved on your server. A missing value does not match, even when a filter asks for items that do not have a particular value.

[Back to Jellyfin and Emby setup](jellyfin.md)

To require native smart collections, set
[`allow_smart_fallback: false`](settings.md#allow-smart-fallback) in global or library
settings. Definitions that need an ordinary collection fallback are then skipped
with a warning, leaving existing collections untouched.

## Select all items

Use `library_all: true` to select every item. It works at movie, show, season, and episode levels, including overlays.

The older names `jellyfin_all`, `emby_all` and `plex_all` still work but are deprecated: Kometa logs a warning and treats them as `library_all`. `jellyfin_all` and `emby_all` only work on their own server type. Selecting all items does not force Kometa to fetch every item's media details; filters request those details when needed.

## Search and filtering fields

Jellyfin and Emby evaluate `library_search`, supported `smart_filter` definitions, and ordinary `filters` against native metadata. Smart filters produce ordinary collections rebuilt on each Kometa run. The `validate` boolean is a control option, not a field to match. Unknown fields still produce an explicit error.

| Metadata | Fields |
| :--- | :--- |
| Titles and descriptions | `title`, `summary`, `original_title`, `sort_title`, `tagline`, `show_title`, `album_title`, `type`, `status`/`show_status` |
| Tags and people | `genre`, `studio`, `country`, `content_rating`, `label`, `collection`, `actor`, `director`, `producer`, `writer`, `artist`, `album_artist` |
| Dates | `release`, `added`, `last_played`, `ended`, `updated` |
| Years and counts | `year`, `decade`, `versions`, `seasons`, `episodes`, `season_number`, `episode_number` |
| Video | `resolution`, `aspect`, `width`, `height`, `video_codec`, `video_profile`, `video_range`, `video_bit_depth`, `video_bitrate`, `frame_rate`, `reference_frames`, `dovi_profile`, `dovi_level` |
| Audio and subtitles | `channels`, `audio_codec`, `audio_profile`, `audio_track_title`, `subtitle_track_title`, `audio_language`, `subtitle_language`, `original_language`, `audio_bit_depth`, `audio_sample_rate`, `audio_bitrate` |
| Files | `filepath`, `folder`/`folder_location`, `container`, `edition`, `file_size`, `bitrate` |
| Duration and ratings | `duration`/`runtime`, `duration_seconds`, `audience_rating`, `critic_rating`, `user_rating` |
| Flags | `duplicate`, `hdr`, `has_dolby_vision`/`dovi`, `hdr10plus`, `interlaced`, `atmos`, `has_edition`, `has_subtitles`, `is_3d`, `watched`, `unwatched`/`unplayed`, `is_favorite`, `is_in_progress`/`progress`, `unmatched`, `is_missing`, `is_locked` |
| Playback | `plays`, `position_seconds`, `progress_ratio` |

## Write a filter

| Value type | Available comparisons |
| :--- | :--- |
| Number | Equality, `.not`, `.gt`, `.gte`, `.lt`, `.lte` |
| Text | Contains, `.is`, `.isnot`, `.not`, `.begins`, `.ends`, `.regex` |
| Tags | Comma-separated alternatives, `.and`, `.count_gt`, `.count_gte`, `.count_lt`, `.count_lte` |
| Date | Relative day counts, `.before`, `.after`, `.regex` |
| Yes/no | YAML `true` or `false` |

For example, this collection filter keeps items released in 2000 or later that have a runtime of at least 90 minutes:

```yaml
filters:
  year.gte: 2000
  duration.gte: 90
```

Use nested `all` and `any` groups to combine conditions. These groups accept mappings or lists. Unknown fields produce an error rather than silently being ignored.

## Units and missing values

- `duration` and `runtime` use minutes; `duration_seconds` uses seconds.
- Total `bitrate` uses `kbps`. Audio and video stream bit rates use bits per second.
- Ratings use a 0–10 scale. Kometa converts native critic scores from 0–100.
- `progress` asks whether an item is in progress; `progress_ratio` is the fraction played.
- Boolean fields require `true` or `false`.

Missing numeric, date, and boolean values do not match negative filters either. Available metadata depends on your server, its version, and the selected user.

??? info "Metadata sources and additional field rules"

    Duration is in minutes unless `duration_seconds` is selected. Total `bitrate` is in `kbps`; stream bit rates are in bits per second. Ratings use a 0–10 scale, including conversion of native critic scores from 0–100. `progress` is a boolean in-progress selector; `progress_ratio` is a fraction from the server's played percentage. Missing numeric, date, and boolean values do not match, including negative filters. An original audio language is available only when the server explicitly marks an audio stream as original. Episode and season counts use the corresponding reported counts, not unrelated recursive item totals.

    These mappings follow the [Jellyfin item contract](https://kotlin-sdk.jellyfin.org/dokka/jellyfin-model/org.jellyfin.sdk.model.api/-base-item-dto/index.html), [Jellyfin stream contract](https://kotlin-sdk.jellyfin.org/dokka/jellyfin-model/org.jellyfin.sdk.model.api/-media-stream/index.html), and [Emby item contract](https://dev.emby.media/reference/pluginapi/MediaBrowser.Model.Dto.BaseItemDto.html). A field may remain unknown when the selected server, version, or user does not report it.

## Sort and limit results

`sort_by` supports ascending and descending numeric, text, and date fields, placing unknown values last. A positive `limit` caps the result. Sorting happens before the limit is applied.

For a rebuilt smart collection, selection order and the order displayed by your server are separate settings. See [smart collections](jellyfin_collections.md#smart-collections-update-when-kometa-runs) and [collection order](jellyfin_collections.md#collection-order).

??? info "Sorting, labels, and collection membership"

    `sort_by` supports ascending or descending supported numeric, text, and date fields, with unknown values last, plus a positive `limit`. Media details are fetched only for fields that need them and reused during the run. Collection membership is loaded on demand and refreshed after Kometa changes membership. Labels match native `Tags`/`TagItems`. Fields that exist only in Plex are not inferred from unrelated metadata.

## Versions, episodes, and seasons

`duplicate` matches an item with multiple media sources (alternate versions). It does not find separate catalog entries for the same movie or episode. If the source count is unknown, the item matches neither `duplicate: true` nor `duplicate: false`.

For TV libraries, `smart_filter` can select `episodes` or `seasons` (singular aliases also work). These scopes are unsupported for movie libraries. In a show collection, Kometa adds the shows containing matching episodes or seasons, each once. Use `builder_level: episode` or `season` to add the episodes or seasons themselves.

The `episode_duplicate` local search field checks whether episodes have multiple media sources. Show and season searches evaluate their child episodes, reusing the shared episode catalog and detail cache. Missing source data is loaded before checking; partial catalog records are not assumed to be single versions.

The `episode_air_date` field uses episode premiere dates. Show and season searches check their child episodes.

For shows and seasons, `resolution`, `hdr`, `has_dolby_vision`, `audio_language`, and `subtitle_language` match when any child episode matches. This lets resolution and language overlays apply to shows and seasons. Episode details are loaded once and reused.

For selecting which items receive an overlay, see [overlay selectors](jellyfin_overlays.md#choose-items-for-overlays).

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

Unmatched means a provider-ID mapping with no populated IDs, rather than a Plex match flag.

### Additional local sorts

Local searches and rebuilt smart filters support `season`, `show`, `viewed`,
`episode_added`, `episode_release`, `unplayed`, `resolution`, `content_rating`,
`progress`, and standalone `random` at their supported item levels. See the
[sort reference](../files/builders/plex/sort-options.md#sorting-on-jellyfin-emby-and-silo)
for aggregation rules and server differences. A YAML list supports multiple sort
fields. Unknown values stay last, and sorting or shuffling runs before `limit`.
