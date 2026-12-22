# Jellyfin: differences from Plex

This page describes how the Jellyfin adapter differs from the Plex adapter in Kometa. It covers Kometa behavior, rather than every feature available in Jellyfin itself. Use the [connection reference](jellyfin.md) for setup and the full list of supported search fields.

## Connecting and selecting a library

Define a `media_servers` entry with `type: jellyfin`, then select it with the library's `server` attribute. A Jellyfin-only configuration does not need a root `plex` block; `tmdb` is still required. Use an API key for `token`. The optional `user` selects the account used for catalog, playlist, and personal-rating calls; otherwise Kometa selects the first administrator.

Use `library_all` to select every item and `library_search` to search the library. Both use the metadata in Jellyfin, but they don't accept every Plex field, filter or URL. The older names `jellyfin_all`, `plex_all` and `plex_search` still work but are deprecated.

## Collections, searches, and defaults

| Plex-oriented behavior | What happens on Jellyfin |
| :--- | :--- |
| Native smart collections | Supported `smart_filter` definitions become ordinary boxset collections, rebuilt when Kometa runs. They do not update continuously between runs. |
| Plex smart-filter URLs and addresses | Not accepted. Replace them with supported local search fields or builders. |
| Smart labels | Supported simple `smart_label` definitions become ordinary collections. Additional label conditions and unsupported selectors still produce errors. |
| Collections with the same name in several libraries | Jellyfin collections belong to the whole server. By default, libraries that use the same collection name share one collection and each manages only its own items in it; set `collection_scope: library` on the server to give each library its own collection, named after the library. See [Collections shared between libraries](jellyfin_collections.md#collections-shared-between-libraries). |
| Collection visibility and Plex collection modes | They have no native equivalent. Shared mass collection-mode settings warn and skip. |
| Collection metadata providers | New collections are metadata-locked to prevent automatic franchise matches from replacing their names. Existing provider-renamed collections can be recovered only when the original boxset folder uniquely matches the requested name. |
| Collection sort title | Uses the Jellyfin custom sort-name field. Client browsing preferences can override the configured display order. |
| Custom collection order | On Jellyfin 10.11.5 or later, `collection_order: custom`, `custom.desc`, and descending metadata sorts such as `release.desc` and `year.desc` are supported. Kometa reorders a collection by removing the items that are out of place and adding them back, so those items are briefly missing from the collection during a run. See [Collection order](jellyfin_collections.md#collection-order). |
| People, genre, country, and classification defaults | Discovery uses metadata populated on Jellyfin. Missing credits or classifications are not filled automatically by discovery. Enabling several classification-country defaults does not translate stored ratings. |
| TV studio defaults | TV `studio` dynamic collections are skipped; use `network` for the values stored in show `Studios`. Movie studio defaults remain supported. |

Supported searches and collection filters are evaluated against native catalogs and media details. Missing metadata does not match, including negative filters. Unknown fields and unsupported Plex options report errors. See [search and filtering fields](jellyfin_filtering.md#search-and-filtering-fields) before moving an existing Plex definition unchanged.

## Labels, overlays, and local state

Kometa maps labels to Jellyfin tags. Those tags can mark Kometa-managed collections and overlaid items. Original-poster backups also count as overlay markers, so an item can still be treated as overlaid when its `Overlay` tag is absent.

Keep `config/overlays/<library mapping name> Original Posters/` and the configuration's SQLite `.cache` file when moving an installation. Backups preserve original artwork; cache records preserve applied overlay definitions and values. A metadata YAML backup does not contain either. Backup filenames use Jellyfin item IDs rather than provider IDs, so rebuilding the server catalog can break those associations.

`assets_for_all` and poster operations with `ignore_overlays` protect posters identified as overlaid. Removing an overlay restores a matching asset or saved original, then deletes the backup after a successful upload. Disabling overlay definitions alone does not request removal; use `remove_overlays: true` and run the overlay stage. Native episodes use landscape overlay canvases.

Local artwork is uploaded directly. For remote URLs, Jellyfin downloads the image. Kometa retries transient fixed-slot replacements; backdrop retries first check that the server image list is unchanged. An uncertain result remains an error to avoid blindly appending another backdrop.

## Metadata, ratings, and maintenance

Native metadata operations support the documented sources, mappings, schedules, and destinations, rather than all Plex field controls. Metadata-file restore supports the regular backup attributes; it is not a complete implementation of every Plex metadata-file directive. See [native mass metadata operations](native_metadata.md).

Jellyfin has generic audience/community and critic score destinations. Kometa normalizes scores to its usual 0–10 scale. The `jellyfin_audience`, `jellyfin_critic`, and `jellyfin_user` sources read scores already stored on this server; the generic score slots do not identify an external provider.

Jellyfin does not expose the same individual lock fields as Plex. Lock-only requests for original titles and community/critic scores are unsupported. Clearing a numeric personal rating is also unsupported because Jellyfin ignores the null value. Supported individual locks and existing unrelated locks are preserved.

`split_duplicates` separates grouped alternate versions through the native Jellyfin endpoint; it does not delete files or find separate duplicate catalog entries. Plex clean-bundles, empty-trash, and optimize operations do not run on Jellyfin. Theme-song and theme-video uploads are unsupported by this adapter.

## Caching and external changes

With caching enabled, catalogs and details persist between runs. Before reusing a catalog, Kometa checks its current server item IDs. Added or removed IDs trigger a fresh catalog and are logged with titles and IDs. Unchanged membership retains cached metadata, so external metadata and playback changes require expiration or an explicit refresh. Cache identity includes the server, credentials, user, and library; a Plex cache is not reused as a Jellyfin cache.

See also [Emby differences](emby_differences.md) and [Silo differences](silo_differences.md).

## Poster changes and overlays

Poster image operations invalidate the saved applied-overlay state so a retained `Overlay` tag cannot suppress rendering after a reset. Before the overlay pass, Kometa refreshes item details; after rendering, it reads and saves the uploaded poster's image tag. A different Primary image tag on a later run causes the replacement original to be downloaded and overlaid, while unchanged artwork keeps its existing overlay. Original backups remain intact if replacement validation fails.

Older overlay-cache records stored the image tag from before upload. On the first run after upgrading, Kometa adopts the current tag as a versioned baseline and preserves the saved original instead of downloading a potentially overlaid image. Explicit poster resets still force reapplication.

Change detection requires one fresh item-detail request per overlay item per run, plus one after each uploaded overlay to read its resulting image tag. A matching cached tag cannot establish that the server artwork is unchanged.
