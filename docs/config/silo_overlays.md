# Silo artwork and overlays

Apply artwork and overlays, keep the original posters safe, and remove overlays using Kometa’s local backups.

[Back to Silo setup](silo.md)

## How artwork reaches Silo

Kometa uploads local artwork, rendered overlays, and restored original posters directly to Silo using multipart requests. Existing remote artwork URLs go directly to Silo. Item uploads require a Silo version with `POST /api/v2/admin/items/{id}/images/upload` and configured artwork storage. Episode uploads require the December 1, 2026 episode-still upload support ([Silo PR #5717](https://github.com/Silo-Server/silo-server/pull/5717), commit `4db29099b`). JPEG, PNG, and WebP images up to 10 MiB are supported.

Optional `pace_requests: true` spaces Silo API requests, including direct uploads. See [request pacing](silo_troubleshooting.md#request-pacing).

Collection posters and backdrops are supported. Collection logos and square artwork warn and skip; their local files are not uploaded. Movie and show logos are supported. Episodes accept poster/still images only; episode backgrounds and logos are skipped with a warning.

## Apply overlays and local assets

Use `library_all: true` to select all items at the configured level, or a supported [overlay selector](silo_filtering.md#select-items-for-overlays) to choose items by metadata.

Season overlays discover seasons through each show's season list and load season details from the season endpoint. Episode-based season filters use the episodes belonging to that season.

`assets_for_all` can upload local artwork without labels. Movie assets use the media file's directory name, falling back to the title if no path is available. A poster with an original-poster backup is preserved for the overlay run; other supported artwork can still update.

??? info "Asset loading and overlay protection"

    The `assets_for_all` operation uploads local artwork without requiring Silo labels. Movie assets use the media file directory name, matching Plex asset naming, and fall back to the title when no file path is available. Posters with local overlay backups are preserved for the overlay run; other supported artwork can still update. Full item details are loaded with progress and reused within the run.

    Local backups also protect posters during `assets_for_all` and poster operations using `ignore_overlays`: an item with a backup is treated as overlaid even though Silo has no label. Items whose original comes from an asset directory have a backup too: a copy of the asset. Keep the backup until overlays have been removed successfully.

## Native rating overlays

Native rating overlays support `silo_imdb`, `silo_tmdb`, `silo_tomatoes`, `silo_tomatoesaudience`, and `silo_user`. Use the `_rating` suffix for text variables and value filters. These read Silo's stored rating metadata and the active profile's personal rating, without external provider requests. See [Ratings overlays](../defaults/overlays/ratings.md).

## Poster changes

Kometa refreshes Silo item details before the overlay pass, independently of the metadata cache. This costs one detail request per overlay item per run; with `pace_requests: true`, these requests are paced at two per second. A matching cached revision cannot detect artwork replaced on the server, so it does not skip this check. Signed artwork URLs are refreshed when needed for image access. Successful uploads record the applied poster URL. A different artwork revision on a later run causes Kometa to download the replacement as the new original and reapply the overlays. Renewed signatures and different sizes of the same artwork revision do not trigger rendering.

Keep caching enabled for poster-change tracking. Silo strips the EXIF overlay marker from served artwork, so Kometa uses a versioned applied-artwork identity rather than that marker. Older cache entries identify the original poster, not the uploaded result. On the first run after upgrading, Kometa adopts the current artwork as the comparison baseline and preserves the saved original, regardless of whether the artwork is stored under `tmdb/`, `local/`, or another provider. This avoids downloading an already-overlaid poster as a new original. An explicit poster image operation still forces reapplication from the chosen original. Failed or invalid replacement downloads leave the saved original intact.

## Tracking without labels

Silo does not provide Plex-style management labels through this adapter. Kometa uses local original-poster backups to identify overlaid items and its SQLite cache to remember what it applied.

**Keep both the original-poster directories and the cache.** The cache alone cannot identify Silo items for overlay removal.

| What Kometa tracks | Where it is stored | How it is used |
| :--- | :--- | :--- |
| Original poster and overlay presence | `config/overlays/<library mapping name> Original Posters/<Silo item ID>.jpg`, `.png`, or `.webp` | An existing backup marks the item as overlaid and provides its original image for updates and removal. |
| Applied overlay definitions, resolved text values, and poster comparisons | Library-specific records in Kometa's SQLite cache | Kometa compares the current definitions and values with saved state to decide whether to render again. |
| Whether a collection is configured | Collection names resolved from the current Kometa configuration | Name matching identifies configured and unconfigured collections for this run. |
| Whether a collection is Kometa-managed | No equivalent Silo label or local ownership registry | Kometa cannot distinguish collections it previously created from other collections by ownership. |

??? info "Backup paths, library names, and value caches"

    Silo does not expose Plex-style item labels through this adapter. Kometa does not write an `Overlay`, `Kometa`, or `PMM` label to Silo. Genres, studios, countries, and other searchable metadata are separate from these management labels; their availability does not provide label support.

    The paths above assume the standard `config` directory. The mapping name is the library key in your Kometa configuration, sanitized for use as a filename; it can differ from the library's name in Silo. The cache sits beside the configuration YAML with a `.cache` extension, for example `config/test-config.cache` for `config/test-config.yml`. Overlay records use Silo item IDs, not TMDb or TVDb IDs.

    Overlay text and provider-rating values in the cache are keyed by server, credentials, library, profile/user, and item ID. Matching item IDs on another server or library do not share those values. Older native value entries without this scope are ignored and fetched again on demand; the original-poster backups and library-specific applied-overlay records remain in place. Rendering, value filters, and MDBList cache checks share the scoped value entries.

For collection ownership and deletion limits, see [collection ownership and deletion](silo_collections.md#collection-ownership-and-deletion).

## Updating and removing overlays

When an item stops matching an overlay, the overlay run restores its poster. To remove overlays from every locally tracked item in a library:

1. Keep the original-poster backups in place.
2. Set `remove_overlays: true` for that library.
3. Run the overlay stage.

Commenting out `overlay_files` alone does not request removal.

Restoration prefers a matching local poster asset, then the original-poster backup, then a poster offered by Silo or TMDb. After a successful restoration, Kometa removes the backup and saved overlay state. A failed upload leaves the backup in place.

??? info "How later runs find overlaid items"

    On later overlay runs, Kometa scans the original-poster directory to find items with overlays, including shows, seasons, and episodes. The cache records what was applied; the backup file supplies the presence marker and original image. Plex legacy overlay-label cleanup does not run on Silo.

    When an item no longer matches an overlay, the overlay run restores its poster. Setting `remove_overlays: true` requests removal for all locally tracked items in that library. Restoration prefers a matching local poster asset, then the original-poster backup, then a poster offered by Silo or TMDb. After a successful restoration, Kometa deletes the backup and the item's saved overlay state. A failed poster upload leaves the backup in place. Commenting out `overlay_files` alone does not request removal; use `remove_overlays: true` and run the overlay stage.

## Preserving tracking when moving Kometa

Copy the original-poster directories and SQLite cache together. Keep library mapping names and Silo item IDs consistent: changing a library key changes its backup directory, and rebuilding the Silo catalog can change IDs. Kometa does not remap backups by TMDb or TVDb ID.

| Lost state | What happens |
| :--- | :--- |
| SQLite cache only | Overlays may render again; original-poster files still identify overlaid items |
| Original-poster backups | Kometa loses the overlay presence markers and saved originals; the cache alone cannot identify items for removal |

A metadata YAML backup does not contain poster images or overlay tracking records. Another Kometa installation needs the same local state to recognize these overlays.

??? info "Moving and restoring local tracking"

    Preserve the original-poster directories and SQLite cache together when moving or restoring an installation. Keep the library mapping names and the Silo item IDs consistent. Renaming a library key changes its backup directory, and rebuilding the Silo catalog can change item IDs; Kometa does not automatically remap those files by external provider ID.

    Deleting the cache loses saved overlay comparisons and values, which can cause overlays to render again, but retained original-poster files still identify overlaid items. Deleting the backups loses both the presence markers and the saved originals; the SQLite cache alone does not identify items for Silo overlay removal. A metadata YAML backup does not contain these image files or tracking records. Another Kometa installation needs the same local state to recognize these overlays.
