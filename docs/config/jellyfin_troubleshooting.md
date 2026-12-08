# Jellyfin and Emby caching and troubleshooting

Use this guide when a run takes longer than expected, external changes are missing, or Kometa has trouble connecting.

[Back to Jellyfin and Emby setup](jellyfin.md)

## Changes are missing from a run

With caching enabled, Kometa saves library listings and item details between runs. Before reusing a listing, it checks which item IDs are currently on the server. Added or removed items trigger a fresh listing.

If the item IDs have not changed, Kometa can reuse saved metadata. Metadata and playback changes made outside Kometa become visible after `cache_expiration` or an explicit refresh. Each server, user, and library has a separate cache.

With caching disabled, information is reused only during the current run.

## Large libraries and interrupted scans

Kometa reports progress as it loads library pages and scans items. Technical filters, such as resolution or audio language, may need more details than filters for years, genres, or people.

Completed item-detail requests survive an interrupted run when caching is enabled. An interrupted library listing starts again with fresh pages so removed items are not retained. Partial listings are never used for filtering.

??? info "Catalog caching and request sizes"

    Catalog loads report progress after each page. Rich series listings use pages of 20 shows to bound per-request metadata work; other default item pages remain 200.

    With caching enabled, movie/show/season/episode catalogs and full item details persist in SQLite between runs, using `cache_expiration`. Cache data is isolated by server type, server address, credentials, resolved user, and library. Selectors reuse the same detail response across fields, and interrupted scans retain completed detail requests.

    Catalog pages are saved as they arrive, but interrupted catalog loads restart with fresh pages to avoid retaining removed items. Partial catalogs are not used for filtering; only a finished load becomes the complete catalog cache. Forced reloads start a new page generation, and expiration discards incomplete generations. Explicit catalog reloads and forced item reloads bypass the corresponding saved data.

    Metadata and user-state writes patch matching cached items without extending expiration. Artwork writes invalidate only the affected item detail; unrelated catalogs and details remain cached. Deletes, refreshes, version splitting, and unclassified media writes retain scope invalidation.

    Before reusing a saved catalog, Kometa checks current library item IDs with a lightweight server listing. Additions, removals, and same-size replacements trigger a fresh catalog; unchanged membership retains cached metadata. External metadata and playback changes become visible after expiration or explicit refresh. With caching disabled, catalogs and details are reused only within the run.

    Show and season episode-percentage filters (including aspect-ratio collections) group the shared episode catalog by series/season ID and reuse media details. If catalog ancestry is unavailable, the exact parent-specific episode list is cached in memory and SQLite instead.

    Local searches display an item counter and write periodic scan checkpoints to the log. Metadata-only filters, such as people, years, and genres, use catalog metadata without fetching every item's media details. Technical filters fetch those details as needed and reuse them during the run.

## Collection loading

Kometa reuses its collection listing during a run. If it cannot load the listing, it stops the affected definition rather than assuming the collection is missing and creating another one.

Item counts are loaded when needed, for example for `minimum_items`. Disabling size filtering with `delete_collections.less: all` avoids requesting those counts for collection operations.

??? info "Collection requests, reloads, and item counts"

    Collection name lookups reuse the in-memory collection listing during the run, including missing-name results. Collection creation/deletion invalidates that listing; explicit collection-list reloads fetch fresh data. A request for the collection listing loads it again, with item counts, when the current listing was loaded without them.

    Collection name lookups use pages of 20 box sets without user-state aggregation, and reuse the completed listing during the run. A failed listing stops that collection definition rather than treating the collection as missing and attempting creation.

    Jellyfin collection metadata reloads also use an ID-filtered listing with user data disabled, avoiding expensive box-set playback-state aggregation. Movie and episode reads retain their user data.

    Collection operations refresh the paginated collection listing once, including tags and item counts, and evaluate it directly without a request per box set. Collection listing and reload requests use a dedicated metadata field set rather than the general movie/show fields.

    Reads of known Jellyfin collections before metadata writes also disable user-data aggregation. Those reads retain the broader metadata fields needed to preserve existing values during the update.

    Set `delete_collections.less: all` to disable size filtering explicitly. Collection operations omit expensive count fields when `less` is `all` or absent, while retaining configured/managed checks. Numeric thresholds keep their exact meaning and require counts.

    Collection definitions need the item count of an existing collection for `minimum_items` and `delete_below_minimum`. When collection operations omit the item counts, the first request that needs them loads the listing again, with the item counts. That request is usually a collection name lookup. The later lookups reuse that listing.

## Connection errors and logs

Check that `url` points to the server's final address. If Kometa logs an address after a redirect, use that address in your connection settings.

Connection logs show the server name and version, plus operating-system details when available. Missing system information produces a warning but does not stop library setup.

Use `--trace` or `--log-requests` for more detail. These logs show when each request starts, its HTTP status and elapsed time, or the exception type. Credentials, headers, and request bodies are omitted.

??? info "Authentication and redirects"

    Both servers use the MediaBrowser API. Kometa sends `token` on the `X-Emby-Token` header, and only to the scheme, host, and port that `url` names. An image download from another host does not carry it. If the server redirects a request to another host, port, or scheme, the header is dropped and Kometa logs the address to use as `url`: the scheme, host, port, and any path prefix, without the path of the request. A redirect from `http` on port 80 to `https` on port 443 keeps the header. `user` selects the user for catalog and playlist calls. When `user` is omitted, Kometa uses the first administrator from `/Users`.

    Jellyfin 12 and later ignore `X-Emby-Token` unless legacy authorization is enabled, so Kometa also sends the key to Jellyfin as `Authorization: MediaBrowser Token="<key>"`. That header follows the same rule as `X-Emby-Token` and goes only to the server named by `url`. Do not put `user:password@` in `url`. Those credentials replace the `Authorization` header, so Jellyfin 12 does not receive the key.

## Temporary server failures

Kometa retries supported requests after temporary connection failures or timeouts, waiting one second and then two seconds. It retries only the failed request or batch.

After a failed collection-creation response, Kometa checks for an exact name match before trying again. Ambiguous matches or a failed recovery lookup stop processing to avoid creating duplicates.

??? info "Which requests are retried"

    The shared Jellyfin/Emby client retries transient connection failures and timeouts up to twice, waiting 1 then 2 seconds, for reads, item metadata updates/deletions, and collection membership changes. Poster, logo, banner, and thumb uploads use the same retries and resend identical image bytes. Only the failed request or batch is retried. A deletion that returns 404 after a connection failure is treated as complete. After a failed collection-creation response, Kometa first searches for an exact name match and reuses its ID; creation is retried only if none is found. Ambiguous matches or failed recovery lookups stop processing instead of blindly creating another collection. Other write operations are not automatically replayed.
