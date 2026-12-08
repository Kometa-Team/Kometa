---
search:
  boost: 3
hide:
  - toc
---
# Jellyfin and Emby Attributes

For migration and behavior changes, see [Jellyfin: differences from Plex](jellyfin_differences.md) and [Emby: differences from Plex](emby_differences.md).

[Jellyfin](https://jellyfin.org/) and [Emby](https://emby.media/) are media servers. A library uses one when its [`server`](libraries.md#server) attribute names a `media_servers` entry with `type: jellyfin` or `type: emby`. That library does not need a `plex` block. [`tmdb`](tmdb.md) stays required.

Collection name lookups reuse the in-memory collection listing during the run, including missing-name results. Collection creation/deletion invalidates that listing; explicit collection-list reloads fetch fresh data. A request for the collection listing loads it again, with item counts, when the current listing was loaded without them.

Both servers use the MediaBrowser API. Kometa sends `token` on the `X-Emby-Token` header, and only to the scheme, host, and port that `url` names. An image download from another host does not carry it. If the server redirects a request to another host, port, or scheme, the header is dropped and Kometa logs the address to use as `url`: the scheme, host, port, and any path prefix, without the path of the request. A redirect from `http` on port 80 to `https` on port 443 keeps the header. `user` selects the user for catalog and playlist calls. When `user` is omitted, Kometa uses the first administrator from `/Users`.

Connection logs include the remote server name, version, and available OS information from `/System/Info`. Missing OS details are logged as not reported. Failure to read this optional information warns without preventing library setup.

Jellyfin 12 and later ignore `X-Emby-Token` unless legacy authorization is enabled, so Kometa also sends the key to Jellyfin as `Authorization: MediaBrowser Token="<key>"`. That header follows the same rule as `X-Emby-Token` and goes only to the server named by `url`. Do not put `user:password@` in `url`. Those credentials replace the `Authorization` header, so Jellyfin 12 does not receive the key.

Movie and TV libraries can build boxset collections and playlists. Kometa can edit titles, summaries, tags, genres, and studios, and it can upload poster, backdrop, logo, banner, and overlay images. A local file is uploaded as bytes. A URL is sent to the server, which downloads it. Plex smart-filter addresses are not accepted. A collection that needs a dynamic Plex filter stops with an error for that collection.

Jellyfin collection sort titles use its custom sort-name field, including separator collections. If Jellyfin or Emby reports no primary image, Kometa retries the configured poster even when its local artwork cache records an earlier upload.

Emby sort-title updates write both `ForcedSortName` and `SortName`, matching its native metadata editor. This applies to people collections, separators, and other configured sort titles.

Kometa also locks the Emby `SortName` field while preserving existing field locks, then reads back the saved sort title. A value that was not retained reports an error instead of a successful edit.

Verification accepts differences in accents and letter case, such as `Toshirō Mifune` becoming `Toshiro Mifune`, while still checking the section prefix and name.

New Jellyfin collections are created with locked metadata to prevent automatic movie-franchise matches from replacing their names. If an existing collection was renamed by a provider, Kometa can recover it when its original `[boxset]` folder exactly and uniquely matches the requested name. Recovery restores the name, locks metadata, and clears the incorrect provider IDs; the collection then continues through configured metadata and artwork updates.

Actor, director, producer, and writer dynamic collections use the credits stored on the selected server. Their discovery cache is scoped to that server, library, profile/user, and item; credits cached from another server are not reused. Missing crew credits must be populated on Jellyfin or Emby before Kometa can discover and match those people.

Dynamic content-rating, genre, studio, and country collections discover values from the library's native metadata. Content-rating defaults match the stored `OfficialRating`. A rating stored with its country in front, such as `GB-15`, is matched as `gb/15`, the form the defaults use, and filters can use either form. US ratings such as `PG-13` and `TV-MA` are matched as stored. Enabling several countries' rating defaults does not translate a movie's rating into those countries' classification systems.

Audio- and subtitle-language dynamic collections discover language codes from native media streams across all reported versions, including external subtitle tracks. Track details are reused during the run. Tracks without a language code are omitted.

Three-letter language codes are normalized to their two-letter equivalents when available (for example, `eng` to `en` and `fra`/`fre` to `fr`) for both discovery and matching. Languages without a two-letter equivalent retain their code.

Resolution dynamic collections discover video resolutions across reported media versions. Collection keys use the defaults' `480`, `576`, `720`, `1080`, `2k`, `4k`, and `8k` forms; matching also accepts their `p` equivalents. Items without video dimensions are omitted.

Year and decade dynamic collections use native production years. Decades cover ten calendar years (for example, 1990–1999); missing or invalid years are omitted from discovery.

### Search and filtering fields

Jellyfin and Emby evaluate `plex_search`, supported `smart_filter` definitions, and ordinary `filters` against native metadata. Smart filters produce ordinary collections rebuilt on each Kometa run. The `validate` boolean is a control option, not a field to match. Unknown fields still produce an explicit error.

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

Numeric fields support equality, `.not`, `.gt`, `.gte`, `.lt`, and `.lte`. Text supports contained text, `.is`, `.isnot`, `.not`, `.begins`, `.ends`, and `.regex`. Tags accept comma-separated alternatives, `.and`, and `.count_gt`/`.count_gte`/`.count_lt`/`.count_lte`. Dates support relative day counts, `.before`/`.after` dates, and `.regex`. Nested `all`/`any` groups accept mappings or lists. Boolean fields require YAML `true` or `false`.

Duration is in minutes unless `duration_seconds` is selected. Total `bitrate` is in `kbps`; stream bit rates are in bits per second. Ratings use a 0–10 scale, including conversion of native critic scores from 0–100. `progress` is a boolean in-progress selector; `progress_ratio` is a fraction from the server's played percentage. Missing numeric, date, and boolean values do not match, including negative filters. An original audio language is available only when the server explicitly marks an audio stream as original. Episode and season counts use the corresponding reported counts, not unrelated recursive item totals.

`sort_by` supports ascending or descending supported numeric, text, and date fields, with unknown values last, plus a positive `limit`. Media details are fetched only for fields that need them and reused during the run. Collection membership is loaded on demand and refreshed after Kometa changes membership. Labels match native `Tags`/`TagItems`. Fields that exist only in Plex are not inferred from unrelated metadata.

These mappings follow the [Jellyfin item contract](https://kotlin-sdk.jellyfin.org/dokka/jellyfin-model/org.jellyfin.sdk.model.api/-base-item-dto/index.html), [Jellyfin stream contract](https://kotlin-sdk.jellyfin.org/dokka/jellyfin-model/org.jellyfin.sdk.model.api/-media-stream/index.html), and [Emby item contract](https://dev.emby.media/reference/pluginapi/MediaBrowser.Model.Dto.BaseItemDto.html). A field may remain unknown when the selected server, version, or user does not report it.

Catalog loads report progress after each page. Rich series listings use pages of 20 shows to bound per-request metadata work; other default item pages remain 200. With caching enabled, movie/show/season/episode catalogs and full item details persist in SQLite between runs, using `cache_expiration`. Cache data is isolated by server type, server address, credentials, resolved user, and library. Selectors reuse the same detail response across fields, and interrupted scans retain completed detail requests. Catalog pages are saved as they arrive, but interrupted catalog loads restart with fresh pages to avoid retaining removed items. Partial catalogs are not used for filtering; only a finished load becomes the complete catalog cache. Forced reloads start a new page generation, and expiration discards incomplete generations. Explicit catalog reloads and forced item reloads bypass the corresponding saved data. Metadata and user-state writes patch matching cached items without extending expiration. Artwork writes invalidate only the affected item detail; unrelated catalogs and details remain cached. Deletes, refreshes, version splitting, and unclassified media writes retain scope invalidation. Before reusing a saved catalog, Kometa checks current library item IDs with a lightweight server listing. Additions, removals, and same-size replacements trigger a fresh catalog; unchanged membership retains cached metadata. External metadata and playback changes become visible after expiration or explicit refresh. With caching disabled, catalogs and details are reused only within the run. Show and season episode-percentage filters (including aspect-ratio collections) group the shared episode catalog by series/season ID and reuse media details. If catalog ancestry is unavailable, the exact parent-specific episode list is cached in memory and SQLite instead. Local searches display an item counter and write periodic scan checkpoints to the log. Metadata-only filters, such as people, years, and genres, use catalog metadata without fetching every item's media details. Technical filters fetch those details as needed and reuse them during the run.

Overlay text and provider-rating value caches are also isolated by server, credentials, library, and acting user, so matching item IDs on Plex, Jellyfin, and Emby do not share cached scores. Native entries saved before this isolation are ignored and fetched again on demand; Plex cache keys and saved original posters are unchanged. Rendering, value filters, and MDBList cache checks use the same scoped entries.

With `--trace` or `--log-requests`, the native client logs each request before waiting for the server, followed by HTTP status and elapsed time or the exception type. Diagnostics include pagination parameters but omit credentials, headers, and request bodies.

The shared Jellyfin/Emby client retries transient connection failures and timeouts up to twice, waiting 1 then 2 seconds, for reads, item metadata updates/deletions, and collection membership changes. Poster, logo, banner, and thumb uploads use the same retries and resend identical image bytes. Only the failed request or batch is retried. A deletion that returns 404 after a connection failure is treated as complete. After a failed collection-creation response, Kometa first searches for an exact name match and reuses its ID; creation is retried only if none is found. Ambiguous matches or failed recovery lookups stop processing instead of blindly creating another collection. Other write operations are not automatically replayed.

```yaml title="config.yml Jellyfin sample"
tmdb:
  apikey: ################################
media_servers:
  Cinema:
    type: jellyfin
    url: http://192.168.1.12:8096
    token: ####################
    user: USER_ID
    timeout: 60
    verify_ssl: true
libraries:
  Films:
    server: Cinema
    collection_files:
      - default: basic
```

```yaml title="config.yml Emby sample"
tmdb:
  apikey: ################################
media_servers:
  Theater:
    type: emby
    url: http://192.168.1.12:8096
    token: ####################
libraries:
  Films:
    server: Theater
    collection_files:
      - default: basic
```

`Films` uses the named server. Add a `plex` block when another library in the same file uses Plex.

<div class="annotate" markdown>

| Attribute    | Description                                                                                          | Allowed Values (default in **bold**)                         |                  Required                  |
|:-------------|:-----------------------------------------------------------------------------------------------------|:-------------------------------------------------------------|:------------------------------------------:|
| `type`       | Media server type.                                                                                   | `jellyfin` or `emby`                                         | :fontawesome-solid-circle-check:{ .green } |
| `url`        | Server URL.                                                                                          | Any valid URL<br><strong>Example:</strong> `http://192.168.1.12:8096` | :fontawesome-solid-circle-check:{ .green } |
| `token`      | API key.                                                                                             | Any valid API key                                            | :fontawesome-solid-circle-check:{ .green } |
| `user`       | User id for catalog and playlist calls. Omit to use the first administrator.                        | Any user id                                                  |  :fontawesome-solid-circle-xmark:{ .red }  |
| `timeout`    | Timeout for server communication, in seconds.                                                        | Integer, e.g. **`60`**                                       |  :fontawesome-solid-circle-xmark:{ .red }  |
| `verify_ssl` | Enable or disable SSL verification for this server.                                                 | `true`, `false`, or leave **blank**                          |  :fontawesome-solid-circle-xmark:{ .red }  |
| `collection_scope` | How libraries on this server share collections that have the same name. See [Collections shared between libraries](#collections-shared-between-libraries). | **`shared`** or `library` |  :fontawesome-solid-circle-xmark:{ .red }  |

</div>

### Collections shared between libraries

Jellyfin and Emby collections belong to the whole server, not to one library: a collection can hold items from any library, and the server allows only one collection with each name. When two libraries on the same server use the same collection name, such as `IMDb Popular` from the `imdb` default in both a movie and a TV library, `collection_scope` decides what happens:

* **`shared`** (the default): the libraries share one collection. Each library only adds and removes its own items in it, so a TV run never removes the movies. When a library would delete the collection, for example because it's below `minimum_items`, only that library's items are removed; the collection is deleted when no other library's items are left in it. The collection's poster, summary and sort title are shared, so the last library to run sets them.
* **`library`**: each library keeps its own collection, named after the library, for example `IMDb Popular (Movies)` and `IMDb Popular (TV)`. Kometa still matches and reports these collections by their configured name. It records which library a collection belongs to in its provider IDs, under `KometaLibrary`, and ignores collections that belong to another library. Collections created before you switch to `library`, under the plain name, are left as they are.

To give each library's collections different names instead, set the `name_<key>` template variables of the defaults.

Libraries that omit `server` keep using `plex`.

Jellyfin and Emby do not execute Plex smart-filter URIs. Supported `smart_filter` definitions are rebuilt as ordinary collections on each Kometa run using local metadata. Nested `all`/`any` expressions support the same fields as local overlay selectors, plus `release` and `added` with positive day counts. Missing dates and future dates do not match a recent-date window. Supported selection sorts are `title`, `release`, `added`, and `year` with `.asc`/`.desc`; sorting occurs before `limit` is applied. The server's supported collection display order is applied separately. `default: basic` Newly Released works this way; New Episodes skips movie libraries and still requires unsupported episode-level filtering on show libraries. Unknown fields/options and `smart_url` remain explicit errors.

Rebuilt smart filters default to `sync_mode: sync`, even when the library uses `append`, so items that no longer match are removed on the next run. An explicit `sync_mode` on the collection takes precedence. If no `collection_order` is set, Kometa uses the filter's sort when the server supports it as a display order, or alphabetical order otherwise. The filter's sort and limit still determine which items are selected. An explicit unsupported `collection_order` still warns and keeps the server's display order.

People defaults use native `People` metadata for actor, director, writer, and producer discovery and filtering. Person names resolved by `tmdb_person` are substituted for `tmdb` in selectors. Local collection selection also supports `audience_rating` (`CommunityRating`) and `critic_rating` (`CriticRating`) sorts, applied before any limit.

Simple `smart_label` definitions with an external list builder or a supported local `plex_all`/`plex_search` selector are converted to ordinary collections rebuilt each run, retaining filters, sorting, and limits. This includes sort-only smart labels and dictionaries whose only condition is `all: {label: <<smart_label>>}`, such as seasonal and aspect defaults. Aspect filters read native video aspect ratios, falling back to frame dimensions. Additional label conditions and definitions without a supported selector remain unsupported.

Emby collections are created with the builder's initial members. New blank collections are not supported. Emby chooses the collection's location; Kometa does not pass the movie library as its parent.

Emby tags are read from `TagItems` when needed and tag edits include both `Tags` and `TagItems`. Overlay removal discovers items through the `Overlay` tag and local original-poster backups, so originals saved before tag tracking was fixed can still be restored. Keep the library's original-poster backup directory until removal completes.

### Collection order

`collection_order: release` and `alpha` apply the native `DisplayOrder` field on both Jellyfin and Emby. Ascending `release.asc` and `title.asc` expressions are also supported. Jellyfin additionally supports ascending `added`, `year`, `duration`, and `content_rating` expressions. Existing metadata is preserved, and matching display orders are not rewritten. Client browsing preferences may override this default.

On Jellyfin 10.11.5 or later, `collection_order: custom` and `custom.desc` put a collection's items in the order the builders returned them. Kometa sets the collection's display order to `Default`, which shows items in the order they were added. Jellyfin can't move an item within a collection, so Kometa removes the items that are out of place and adds them back in order. While that runs, those items are briefly missing from the collection. A collection already in order is left alone. Items in the collection that this run didn't return, such as earlier `append` results or another library's items in a shared collection, go after the ordered items. If the server doesn't keep the order, Kometa logs a warning.

Emby doesn't support `custom` or `custom.desc`. Descending sort defaults and multiple sort fields aren't supported on either server. In those cases Kometa warns and keeps the server's display order; it doesn't change membership or sort titles to imitate the order. Collection metadata and artwork updates still apply.

Supported `plex_search` overlay expressions are evaluated locally against item and media-source metadata. Nested `all`/`any` groups support title, year, resolution, edition, filepath, HDR, Dolby Vision, genre, studio, and country selectors. String fields support regex and basic text comparisons. Resolution is derived from video-stream dimensions, including cropped 4K video; HDR/Dolby Vision use the available video-range and Dolby Vision profile fields. Details are reused within a run. Missing metadata does not match, including negative filters. Edition matching requires an explicit `EditionName`; it is not inferred from a version's display name. Unsupported fields, sort/limit/type options, and modifiers report errors. This adds selector matching, not blanket compatibility with every Plex overlay definition or rendering feature.

The `duplicate` search selector matches items with multiple media sources (alternate versions) on Jellyfin and Emby. Kometa loads media-source details as needed. Unknown source counts match neither `duplicate: true` nor `duplicate: false`; separate catalog entries are not detected as duplicates.

See [Native mass metadata operations](native_metadata.md) for supported metadata changes, artwork, backups, and explicit unsupported-option behavior.

Collection name lookups use pages of 20 box sets without user-state aggregation, and reuse the completed listing during the run. A failed listing stops that collection definition rather than treating the collection as missing and attempting creation.

Jellyfin collection metadata reloads also use an ID-filtered listing with user data disabled, avoiding expensive box-set playback-state aggregation. Movie and episode reads retain their user data.

Collection operations refresh the paginated collection listing once, including tags and item counts, and evaluate it directly without a request per box set. Collection listing and reload requests use a dedicated metadata field set rather than the general movie/show fields.

Reads of known Jellyfin collections before metadata writes also disable user-data aggregation. Those reads retain the broader metadata fields needed to preserve existing values during the update.

Set `delete_collections.less: all` to disable size filtering explicitly. Collection operations omit expensive count fields when `less` is `all` or absent, while retaining configured/managed checks. Numeric thresholds keep their exact meaning and require counts.

Collection definitions need the item count of an existing collection for `minimum_items` and `delete_below_minimum`. When collection operations omit the item counts, the first request that needs them loads the listing again, with the item counts. That request is usually a collection name lookup. The later lookups reuse that listing.

Network dynamic collections discover and filter shows using their stored `Studios` values: The Jellyfin TMDb series provider stores TV networks in this field. Results depend on the metadata populated by your chosen provider or local metadata files. No extra per-show external network lookup is performed.

The `episode_air_date` local search field uses episode premiere dates. Show and season searches match their child episode dates using the shared episode catalog cache. Jellyfin TV `studio` dynamic collections are skipped with a warning; use `network` for those stored values. Movie studio dynamic collections remain supported.

TV libraries accept `smart_filter` scopes `episodes` and `seasons` (and singular aliases). Kometa evaluates these against the corresponding cached catalog and rebuilds an ordinary collection on each run; Jellyfin does not maintain a native smart rule. In a show collection, the matching episodes or seasons are added as their shows, each once, as on Plex; with `builder_level: episode` or `season`, the episodes or seasons themselves are added. These scopes are rejected for movie libraries.

The compatibility builder `plex_all: true` selects all items at the configured movie, show, season, or episode level using the native catalog cache. Selecting all items does not itself load media details for every item; filters and overlays obtain details when needed. Silo supports the same builder levels.

The `episode_duplicate` local search field checks whether episodes have multiple media sources. Show and season searches evaluate their child episodes, reusing the shared episode catalog and detail cache. Missing source data is loaded before checking; partial catalog records are not assumed to be single versions.

The `resolution`, `hdr`, `has_dolby_vision`, `audio_language` and `subtitle_language` local search fields on show and season items match when any of their episodes does, so the default resolution and language overlays apply to shows and seasons. Episode details load once and are reused from the shared cache.

Use `jellyfin_all: true`, `emby_all: true`, or `silo_all: true` for the corresponding server. These builders mirror `plex_all: true` at movie, show, season, and episode levels, including overlays. Each native name requires its matching server type; `plex_all` remains compatible across servers.

Overlay cleanup checks existing overlay tags and local backup records against the cached catalog at each show, season, or episode level. Warm catalogs do not trigger a separate server tag search. Request diagnostics include tag filters and the user-data flag when a server request is required.

Runtime text overlays use the stored `RunTimeTicks` value converted to milliseconds, supporting `<<runtime>>`, `<<runtimeH>>`, and `<<runtimeM>>` without an additional request when the catalog already supplies runtime.

Episode overlays use a 1920 × 1080 landscape canvas. If episode images were previously rendered with portrait dimensions, enable `reapply_overlays: true` for one run to rebuild them from their original backups.

During operation metadata updates, Jellyfin/Emby changes are queued by item, then combined into one metadata request per item using the already loaded record. Personal ratings use a separate user-data request. Server writes remain sequential. Progress is reported every 100 items or about 10 seconds between completed requests, with elapsed time and failure counts. Successful local cache patches are flushed every 100 items and at completion, rather than rewriting the catalog for each attribute; only successful writes are patched and original cache expiration is retained.
