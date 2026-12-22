# Jellyfin and Emby collections

Choose how collections are shared, how their items are ordered, and how Kometa keeps them up to date.

[Back to Jellyfin and Emby setup](jellyfin.md)

## Collections shared between libraries

Jellyfin and Emby collections belong to the whole server, not to one library: a collection can hold items from any library, and the server allows only one collection with each name. When two libraries on the same server use the same collection name, such as `IMDb Popular` from the `imdb` default in both a movie and a TV library, `collection_scope` decides what happens:

* **`shared`** (the default): the libraries share one collection. Each library only adds and removes its own items in it, so a TV run never removes the movies. When a library would delete the collection, for example because it's below `minimum_items`, only that library's items are removed; the collection is deleted when no other library's items are left in it. The collection's poster, summary and sort title are shared, so the last library to run sets them. Library operations such as `delete_collections`, `show_unconfigured` and `assets_for_all_collections`, and dynamic collections with `sync: true`, skip collections that hold only another library's items.
* **`library`**: each library keeps its own collection, named after the library, for example `IMDb Popular (Movies)` and `IMDb Popular (TV)`. Kometa still matches and reports these collections by their configured name. It records which library a collection belongs to in its provider IDs, under `KometaLibrary`, and ignores collections that belong to another library. Collections created before you switch to `library`, under the plain name, are left as they are.

To give each library's collections different names instead, set the `name_<key>` template variables of the defaults.

For example, add this to your server connection to keep movie and TV collections separate:

```yaml
media_servers:
  Cinema:
    type: jellyfin
    url: http://192.168.1.12:8096
    token: YOUR_API_KEY
    collection_scope: library
```

## Collection order

| Order | Jellyfin | Emby |
| :--- | :--- | :--- |
| Alphabetical (`alpha` or `title.asc`) | Supported | Supported |
| Release date (`release` or `release.asc`) | Supported | Supported |
| Ascending `added`, `year`, `duration`, or `content_rating` | Supported | Unsupported |
| Builder/list order (`custom` or `custom.desc`) | Requires Jellyfin 10.11.5 or later | Unsupported |
| Descending metadata sorts (listed below) | Requires Jellyfin 10.11.5 or later | Unsupported |
| Multiple sort fields | Unsupported | Unsupported |

Your app's browsing preferences may override the collection's default display order. Unsupported orders produce a warning; metadata and artwork updates still run.

On Jellyfin 10.11.5 or later, `collection_order: custom` and `custom.desc` put a collection's items in the order the builders returned them. Kometa sets the collection's display order to `Default`, which shows items in the order they were added. Jellyfin can't move an item within a collection, so Kometa removes the items that are out of place and adds them back in order. While that runs, those items are briefly missing from the collection. A collection already in order is left alone. Items in the collection that this run didn't return, such as earlier `append` results, go after the ordered items. In a [shared collection](#collections-shared-between-libraries), another library's items keep their places and this library's items are ordered around them, so libraries that order the same collection don't move each other's items. If the server doesn't keep the order, Kometa logs a warning.

Descending orders use the same remove-and-add mechanism: `title.desc`, `release.desc` (or `originally_available.desc`), `year.desc`, `added.desc`, `duration.desc`, `content_rating.desc`, `audience_rating.desc`, `critic_rating.desc`, `user_rating.desc`, `plays.desc`, `viewed.desc`, and `progress.desc`. Kometa sorts all of this library's collection members, including earlier `append` results, using their current Jellyfin metadata. Missing values go last, equal values keep their current relative order, and other libraries' members keep their places. Personal ratings and play history use the configured Jellyfin user. These orders are refreshed when Kometa runs.

??? info "How display order is saved"

    `collection_order: release` and `alpha` apply the native `DisplayOrder` field on both Jellyfin and Emby. Ascending `release.asc` and `title.asc` expressions are also supported. Jellyfin additionally supports ascending `added`, `year`, `duration`, and `content_rating` expressions. Existing metadata is preserved, and matching display orders are not rewritten. Client browsing preferences may override this default.

    Emby doesn't support `custom` or `custom.desc`. Descending sorts aren't supported on Emby, and multiple sort fields aren't supported on either server. Unsupported sorts warn and keep the server's display order. Collection metadata and artwork updates still apply.

## Smart collections update when Kometa runs

Jellyfin and Emby do not maintain Plex smart-collection rules. Kometa turns supported `smart_filter` and `smart_label` definitions into ordinary collections and rebuilds them each run.

Items that stop matching a smart filter are removed on the next run by default, even if your library uses `sync_mode: append`. An explicit `sync_mode` on the collection overrides this behavior.

Plex smart-filter URLs (`smart_url`) are unsupported. Check [search and filtering](jellyfin_filtering.md) before reusing a Plex definition.

??? info "Supported smart filters, labels, and sorting"

    Jellyfin and Emby do not execute Plex smart-filter URIs. Supported `smart_filter` definitions are rebuilt as ordinary collections on each Kometa run using local metadata. Nested `all`/`any` expressions support the same fields as local overlay selectors, plus `release` and `added` with positive day counts. Missing dates and future dates do not match a recent-date window. Supported selection sorts are `title`, `release`, `added`, and `year` with `.asc`/`.desc`; sorting occurs before `limit` is applied. The server's supported collection display order is applied separately. `default: basic` Newly Released works this way; New Episodes skips movie libraries and still requires unsupported episode-level filtering on show libraries. Unknown fields/options and `smart_url` remain explicit errors.

    Rebuilt smart filters default to `sync_mode: sync`, even when the library uses `append`, so items that no longer match are removed on the next run. An explicit `sync_mode` on the collection takes precedence. If no `collection_order` is set, Kometa uses the filter's sort when the server supports it as a display order, or alphabetical order otherwise. The filter's sort and limit still determine which items are selected. An explicit unsupported `collection_order` still warns and keeps the server's display order.

    Simple `smart_label` definitions with an external list builder or a supported local `library_all`/`library_search` selector are converted to ordinary collections rebuilt each run, retaining filters, sorting, and limits. This includes sort-only smart labels and dictionaries whose only condition is `all: {label: <<smart_label>>}`, such as seasonal and aspect defaults. Aspect filters read native video aspect ratios, falling back to frame dimensions. Additional label conditions and definitions without a supported selector remain unsupported.

    TV libraries accept `smart_filter` scopes `episodes` and `seasons` (and singular aliases). Kometa evaluates these against the corresponding cached catalog and rebuilds an ordinary collection on each run; Jellyfin does not maintain a native smart rule. These scopes are rejected for movie libraries.

## Defaults use the metadata on your server

Missing or incomplete metadata can leave a dynamic collection empty. Check the affected item's details in Jellyfin or Emby first.

| Collection type | What Kometa uses |
| :--- | :--- |
| Actors, directors, producers, writers | Credits saved on your server |
| Genres, studios, countries, content ratings | The item's stored metadata |
| Audio and subtitle languages | Language codes on media tracks, including external subtitles |
| Resolution | Video dimensions across the item's reported versions |
| Years and decades | Production year; a decade runs from, for example, 1990 through 1999 |
| TV networks | Stored studio values; on Jellyfin TV libraries, use `network` instead of `studio` |

Content-rating defaults use the rating already stored on each item. Enabling several countries' defaults does not translate a rating into other countries' systems.

??? info "People, ratings, languages, and resolution matching"

    Actor, director, producer, and writer dynamic collections use the credits stored on the selected server. Their discovery cache is scoped to that server, library, profile/user, and item; credits cached from another server are not reused. Missing crew credits must be populated on Jellyfin or Emby before Kometa can discover and match those people.

    Dynamic content-rating, genre, studio, and country collections discover values from the library's native metadata. Content-rating defaults match the stored `OfficialRating`. A rating stored with its country in front, such as `GB-15`, is matched as `gb/15`, the form the defaults use, and filters can use either form. US ratings such as `PG-13` and `TV-MA` are matched as stored. Enabling several countries' rating defaults does not translate a movie's rating into those countries' classification systems.

    Audio- and subtitle-language dynamic collections discover language codes from native media streams across all reported versions, including external subtitle tracks. Track details are reused during the run. Tracks without a language code are omitted.

    Three-letter language codes are normalized to their two-letter equivalents when available (for example, `eng` to `en` and `fra`/`fre` to `fr`) for both discovery and matching. Languages without a two-letter equivalent retain their code.

    Resolution dynamic collections discover video resolutions across reported media versions. Collection keys use the defaults' `480`, `576`, `720`, `1080`, `2k`, `4k`, and `8k` forms; matching also accepts their `p` equivalents. Items without video dimensions are omitted.

    Year and decade dynamic collections use native production years. Decades cover ten calendar years (for example, 1990–1999); missing or invalid years are omitted from discovery.

    People defaults use native `People` metadata for actor, director, writer, and producer discovery and filtering. Person names resolved by `tmdb_person` are substituted for `tmdb` in selectors. Local collection selection also supports `audience_rating` (`CommunityRating`) and `critic_rating` (`CriticRating`) sorts, applied before any limit.

    Network dynamic collections discover and filter shows using their stored `Studios` values: The Jellyfin TMDb series provider stores TV networks in this field. Results depend on the metadata populated by your chosen provider or local metadata files. No extra per-show external network lookup is performed.

    The `episode_air_date` local search field uses episode premiere dates. Show and season searches match their child episode dates using the shared episode catalog cache. Jellyfin TV `studio` dynamic collections are skipped with a warning; use `network` for those stored values. Movie studio dynamic collections remain supported.

## Collection names and metadata

Kometa locks metadata on new Jellyfin collections so a provider cannot replace their names with a movie-franchise match. It can also recover an existing renamed collection when its original `[boxset]` folder exactly and uniquely matches the configured name.

Emby requires initial members when creating a collection, so Kometa cannot create an empty collection there.

??? info "Name recovery and sort-title updates"

    New Jellyfin collections are created with locked metadata to prevent automatic movie-franchise matches from replacing their names. If an existing collection was renamed by a provider, Kometa can recover it when its original `[boxset]` folder exactly and uniquely matches the requested name. Recovery restores the name, locks metadata, and clears the incorrect provider IDs; the collection then continues through configured metadata and artwork updates.

    Emby sort-title updates write both `ForcedSortName` and `SortName`, matching its native metadata editor. This applies to people collections, separators, and other configured sort titles.

    Kometa also locks the Emby `SortName` field while preserving existing field locks, then reads back the saved sort title. A value that was not retained reports an error instead of a successful edit.

    Verification accepts differences in accents and letter case, such as `Toshirō Mifune` becoming `Toshiro Mifune`, while still checking the section prefix and name.

    Emby collections are created with the builder's initial members. New blank collections are not supported. Emby chooses the collection's location; Kometa does not pass the movie library as its parent.

## Deleting collections

Use `delete_collections.less: all` to turn off size filtering explicitly. Numeric thresholds still require item counts. With shared collections, a library removes only its own items; the collection is deleted once no other library's items remain.

For request and item-count details, see [collection loading](jellyfin_troubleshooting.md#collection-loading).
