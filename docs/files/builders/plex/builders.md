# Server builders

Build collections from items in your media server library. Use a
[smart filter](smart-filter.md) for rule-based membership, or a manual builder
when Kometa should select the members on each run. Depending on the server and
supported rules, smart-filter results may be evaluated by the server or by Kometa.

## Understanding smart vs manual collections

| Behaviour | Smart collection | Manual collection |
|:----------|:-----------------|:------------------|
| Membership updates | The server reevaluates native rules as library data changes; Kometa reevaluates supported local rules when it runs | Kometa updates membership when it runs; items can also be edited manually |
| Selection | Server-native or Kometa-evaluated filter rules | Library items selected by builders and filters |
| Typical use | Rules, such as highly rated thrillers | Specific IDs, curated lists, or external sources |
| Editing | Change the filter rules | Change items or the configuration selecting them |
| Display | Server-specific; Plex uses a gear icon | Standard collection |

Smart collections are usually lighter and faster when all criteria can be
evaluated natively by the media server.
[Smart label collections](../../settings.md#smart-label-definitions) are an
exception to this simple distinction.

## Choose a builder {#plex-builder-types}

The server icons show where each builder is supported. Select an icon to open
that server's collection or search documentation; no icon means unsupported.
Fields, media levels and sorting can still differ by server.

| Builder | Selects | Supports | Playlists / custom sort | Servers |
|:--------|:--------|:---------|:-----------------------|:-------:|
| [`smart_filter`](smart-filter.md) | Items matching supported filter rules | Movies, shows, music | Custom sort; music smart playlists only | [![Plex supported](../../../assets/images/media-servers/plex.svg){ width="18" height="18" }](smart-filter.md "Plex collection docs")&nbsp;[![Jellyfin supported](../../../assets/images/media-servers/jellyfin.svg){ width="18" height="18" }](../../../config/jellyfin_collections.md#smart-collections-update-when-kometa-runs "Jellyfin collection docs")&nbsp;[![Emby supported](../../../assets/images/media-servers/emby.svg){ width="18" height="18" }](../../../config/jellyfin_collections.md#smart-collections-update-when-kometa-runs "Emby collection docs")&nbsp;[![Silo supported](../../../assets/images/media-servers/silo.png){ width="18" height="18" }](../../../config/silo_collections.md#manual-and-smart-collections "Silo collection docs") |
| [`library_search`](search.md) | Search results when Kometa runs | See search attributes for library support | Yes | [![Plex supported](../../../assets/images/media-servers/plex.svg){ width="18" height="18" }](search.md "Plex search docs")&nbsp;[![Jellyfin supported](../../../assets/images/media-servers/jellyfin.svg){ width="18" height="18" }](../../../config/jellyfin_filtering.md#search-and-filtering-fields "Jellyfin search docs")&nbsp;[![Emby supported](../../../assets/images/media-servers/emby.svg){ width="18" height="18" }](../../../config/emby_differences.md#collections-searches-and-defaults "Emby search docs")&nbsp;[![Silo supported](../../../assets/images/media-servers/silo.png){ width="18" height="18" }](../../../config/silo_filtering.md#search-and-filter-fields "Silo search docs") |
| [`library_all`](#library-all) | Every library item | Movies, shows | No | [![Plex supported](../../../assets/images/media-servers/plex.svg){ width="18" height="18" }](#library-all "Plex builder docs")&nbsp;[![Jellyfin supported](../../../assets/images/media-servers/jellyfin.svg){ width="18" height="18" }](../../../config/jellyfin_collections.md "Jellyfin collection docs")&nbsp;[![Emby supported](../../../assets/images/media-servers/emby.svg){ width="18" height="18" }](../../../config/emby_differences.md#collections-searches-and-defaults "Emby collection docs")&nbsp;[![Silo supported](../../../assets/images/media-servers/silo.png){ width="18" height="18" }](../../../config/silo_collections.md#manual-and-smart-collections "Silo collection docs") |
| [`plex_id`](#plex-id) | Plex metadata IDs or GUIDs | Movies, shows, music | No | [![Plex supported](../../../assets/images/media-servers/plex.svg){ width="18" height="18" }](#plex-id "Plex builder docs") |
| [`plex_rating_key`](#plex-rating-key) | Server-local rating keys | Movies, shows, music | No | [![Plex supported](../../../assets/images/media-servers/plex.svg){ width="18" height="18" }](#plex-rating-key "Plex builder docs") |
| [`server_watchlist`](#server-watchlist) | Watchlist items | Movies, shows | Yes | [![Plex supported](../../../assets/images/media-servers/plex.svg){ width="18" height="18" }](#server-watchlist "Plex watchlist docs")&nbsp;[![Silo supported](../../../assets/images/media-servers/silo.png){ width="18" height="18" }](#server-watchlist "Silo watchlist docs") |
| [`library_pilots`](#library-pilots) | First episode of each show | Shows, episode level | Yes | [![Plex supported](../../../assets/images/media-servers/plex.svg){ width="18" height="18" }](#library-pilots "Plex builder docs")&nbsp;[![Jellyfin supported](../../../assets/images/media-servers/jellyfin.svg){ width="18" height="18" }](../../../config/jellyfin_filtering.md#versions-episodes-and-seasons "Jellyfin episode docs")&nbsp;[![Emby supported](../../../assets/images/media-servers/emby.svg){ width="18" height="18" }](../../../config/emby_differences.md#collections-searches-and-defaults "Emby collection docs")&nbsp;[![Silo supported](../../../assets/images/media-servers/silo.png){ width="18" height="18" }](../../../config/silo_collections.md#manual-and-smart-collections "Silo collection docs") |
| [`plex_collectionless`](#plex-collectionless) | Items outside the considered collections | Movies, shows | No | [![Plex supported](../../../assets/images/media-servers/plex.svg){ width="18" height="18" }](#plex-collectionless "Plex builder docs") |

## Builder attributes

These query options apply to search and smart filters. Individual builders below
have their own input forms.

{%
    include-markdown "./search.md"
    start="<!--query-options-start-->"
    end="<!--query-options-end-->"
%}

{%
    include-markdown "./search-options.md"
    start="<!--shared-content-start-->"
%}

{%
    include-markdown "./sort-options.md"
    start="<!--shared-content-start-->"
%}

## All library items {#library-all}

<span id="plex-all"></span>

`library_all` accepts a boolean. Use `true` to select the library, optionally narrowing
it with Kometa [filters](../../filters.md).

`library_all` works with every media server. It was called `plex_all`, and
Jellyfin, Emby and Silo had `jellyfin_all`, `emby_all` and `silo_all`. Those
names still work but are deprecated: Kometa logs a warning the first time each
file uses one.

<span id="example-plex-all-builders"></span>

Selects items whose user rating is at least 9. `true` is an unquoted boolean and
`9` is an inclusive numeric threshold. These are Kometa filters, rather than a
server-maintained smart-filter rules.

```yaml
collections:
  My 9.0 Movies:
    library_all: true
    filters:
      user_rating.gte: 9
```

## Specific identifiers

Neither ID builder guarantees a collection ordered like the input list.

### Metadata IDs {#plex-id}

`plex_id` accepts one value or a YAML list. Values are bare 24-character metadata
IDs or complete `plex://` GUIDs. Missing library items are skipped with a warning.
Episode GUIDs, such as `plex://episode/63e3eedd166819851638a317`, are also supported
for show-part collections. On Music libraries, `plex://artist/...`, `plex://album/...`,
`plex://track/...`, and bare 24-character IDs are supported; `builder_level` defaults
to `track` when omitted and can be set to `artist`, `album`, or `track`.

Selects two movies using different identifier forms. Replace the example values
with Plex metadata identifiers for the items you want.

```yaml
collections:
  Selected Plex Movies:
    plex_id:
      - 5d7768243c3c2a001fbca85b
      - plex://movie/5d776824880197001ec901ab
```

### Rating keys {#plex-rating-key}

`plex_rating_key` accepts one numeric key or a YAML list. Keys are local to your
Plex server and may change if a library is rebuilt. Prefer `plex_id` when a stable
metadata identifier is available. On Music libraries, `builder_level` defaults to
`track` when omitted and can be set to `artist`, `album`, or `track`.

Selects items with local keys 123 and 456. Replace these integers with keys from
your server; they are not IMDb, TMDb, or Plex metadata IDs.

```yaml
collections:
  Selected Local Items:
    plex_rating_key:
      - 123
      - 456
```

<span id="plex-pilots"></span>

## Pilot episodes {#library-pilots}

!!! important "Episode level required"

    `library_pilots` requires `builder_level: episode` and a show library. The deprecated
    `plex_pilots` name remains available as an alias.

<span id="example-plex-pilots-builders"></span>

Selects Season 1, Episode 1 from every show with a pilot episode, using the
media server's native episode identifiers. `true` enables the builder; the
collection contains episodes rather than complete shows.

```yaml
collections:
  Pilots:
    builder_level: episode
    library_pilots: true
```

<span id="plex-watchlist"></span>

## Watchlist {#server-watchlist}

`server_watchlist` selects the configured server user's native watchlist. On Plex,
it uses the Plex account watchlist, including titles outside the library. On Silo,
it selects movies or shows on the watchlist in the configured library. Jellyfin and Emby
are unsupported and report an error; favorites are not treated as watchlists.

It takes a sort string, defaulting to `added.asc` for invalid values, as with
`plex_watchlist`, which remains available for Plex. Silo supports `title`, `release`,
and `critic_rating` in either direction. Silo does not expose watchlist-added dates,
so `added.asc` and `added.desc` report an error there; choose an explicit supported sort.

### Watchlist sort options {#watchlist-sort-options}

Append `.asc` or `.desc` to `title`, `release`, `critic_rating`, or `added`.
These sort by title, original release date, critic rating, or watchlist-added date.

<span id="example-plex-watchlist-builders"></span>

Selects watchlist items highest critic rating first. Custom ordering preserves
that order; synchronization aligns membership on Kometa runs.

```yaml
collections:
  My Watchlist:
    server_watchlist: critic_rating.desc
    collection_order: custom
    sync_mode: sync
```

## Collectionless items {#plex-collectionless}

Selects items not in a collection, ignoring collections named by your exclusions.
**At least one exclusion is required.** This is not needed with
[smart label collections](../../settings.md#smart-label-definitions).

| Attribute | Value | Ignores when checking membership | Servers |
|:----------|:------|:--------------------------------|:-------:|
| `exclude` | Collection title or YAML list | Named collections | [![Plex supported](../../../assets/images/media-servers/plex.svg){ width="18" height="18" }](#plex-collectionless "Plex builder docs") |
| `exclude_prefix` | Prefix or YAML list | Titles or sort titles starting with a prefix | [![Plex supported](../../../assets/images/media-servers/plex.svg){ width="18" height="18" }](#plex-collectionless "Plex builder docs") |

This can help when overlapping collection display modes expose or hide items
unexpectedly. A broad Marvel Cinematic Universe collection can conflict with a
hidden-items Iron Man collection. Set normal collections to hide their items,
then use a hidden collection to hold items that should remain visible. See the
[Plex display issue discussion](https://forums.plex.tv/t/collection-display-issue/305406).

<span id="example-plex-collectionless-builders"></span>

Builds a hidden collection of items that are collectionless after ignoring Marvel
Cinematic Universe and collections starting with `!`, `+`, or `~`. These exclusions
apply to the membership check, rather than excluding movies from the result.

```yaml
collections:
  Collectionless:
    plex_collectionless:
      exclude_prefix:
        - "!"
        - "+"
        - "~"
      exclude:
        - Marvel Cinematic Universe
    sort_title: ~_Collectionless
    collection_order: alpha
    collection_mode: hide
```
