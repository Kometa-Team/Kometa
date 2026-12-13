# Silo caching and troubleshooting

Check saved data, connection settings, and request pacing when a run is slow or results are unexpected.

[Back to Silo setup](silo.md)

## Cached data and external changes

With caching enabled, Kometa saves library listings, item details, and resolved TMDb, TVDb, and IMDb IDs between runs. Each server, credentials, profile, and library has separate cache entries.

Before reusing a saved listing, Kometa checks the server's current item IDs and takes artwork URLs from that fresh listing. Signed poster URLs that expire during a run or come from cached item details trigger a forced detail refresh before use. Added or removed items trigger a fresh listing. If membership is unchanged, cached metadata can still be used: external metadata and playback changes become visible after `cache_expiration` or an explicit refresh.

Completed detail requests are saved individually, so an interrupted scan can reuse them next time. With caching disabled, data is reused only within the current run.

??? info "Catalogs, item details, and invalidation"

    With Kometa's cache enabled, Silo catalogs, full item details, and resolved TMDb, TVDb, and IMDb IDs persist between runs and refresh according to `cache_expiration`. This includes season and episode catalogs.

    Audio-language, subtitle-language, resolution, and other selectors reuse the same saved detail response rather than fetching each field separately. Detail responses are saved individually, so an interrupted scan can reuse its completed requests on the next run.

    Cache entries are scoped to server, credentials, profile, and library. Explicit catalog reloads bypass the saved catalog, and forced item reloads bypass saved details. Successful item metadata, artwork, refresh, and rating writes invalidate persisted catalog/detail data for that scope.

    Before reusing a persisted catalog, Kometa lists current library items and compares their IDs with the saved catalog. Added or removed IDs trigger a fresh catalog. If membership is unchanged, saved metadata is reused; external metadata and playback changes become visible when the cached data expires or is explicitly refreshed. Disabling the cache keeps only in-run reuse.

## Connection settings and logs

Use your server's final URL, including any path prefix. Kometa adds `/api/v2` when needed. If a request redirects to a different address, Kometa logs the address to use in `url`.

Connection logs show Silo's version and revision. Silo's system-information endpoint does not report the server OS. If the information endpoint is unavailable, Kometa warns but still sets up the library.

For profile-name errors, use the names and IDs Kometa lists to choose a unique name or set `profile_id`. See [selecting a profile](silo.md#selecting-a-profile-by-name).

??? info "Authentication, redirects, and maintenance settings"

    Kometa calls Silo's `/api/v2` API. `token` is a session token or an API key sent on the `Authorization` header, and only to the scheme, host, and port that `url` names. An image download from another host does not carry it. If the server redirects a request to another host, port, or scheme, the header is dropped and Kometa logs the address to use as `url`: the scheme, host, port, and any path prefix, without the path of the request. A redirect from `http` on port 80 to `https` on port 443 keeps the header. Select a profile with either `profile_id` or `profile_name`. Kometa resolves a unique profile name once during connection setup and sends the resulting ID on the `X-Profile-Id` header. Silo has no clean bundles, empty trash, or optimize operation, so those Plex settings are skipped for a Silo library.

    Connection logs include the server version/revision reported by `/api/v2/system/info`. That endpoint does not report the server OS, so Kometa explicitly logs it as not reported. An unavailable information endpoint warns without preventing library setup.

## Request pacing

If Silo rate-limits requests, set `pace_requests: true` on its server connection:

```yaml
media_servers:
  Shelf:
    type: silo
    url: http://192.168.1.12:8090
    token: YOUR_SILO_TOKEN
    profile_name: Home
    pace_requests: true
```

This spaces Silo API requests at least half a second apart. It defaults to `false`. Automatic retries for HTTP 429 responses work with either setting and respect `Retry-After` when supplied.

Local artwork goes directly to Silo with no intermediary file host or publishing delay. Other applications or Kometa processes can still cause throttling.

??? info "Shared pacing and retries"

    Kometa uploads local artwork, rendered overlays, and restored original posters directly to Silo using multipart requests. Existing remote artwork URLs go directly to Silo. Item uploads require a Silo version with `POST /api/v2/admin/items/{id}/images/upload` and configured artwork storage. Episode uploads require the December 1, 2026 episode-still upload support ([Silo PR #5717](https://github.com/Silo-Server/silo-server/pull/5717), commit `4db29099b`). JPEG, PNG, and WebP images up to 10 MiB are supported.

    Set `pace_requests: true` on a Silo entry under `media_servers` to space all Silo API requests at least 0.5 seconds apart (at most two requests per second per server), including catalog reads, queries, collection detail reads, additions, removals, sorting, and retries. Library clients with pacing enabled targeting the same normalized API base URL share a thread-safe limiter within the Kometa process, even when using different tokens or profiles. Time spent on requests counts toward this interval. Separate Kometa processes and other applications do not share this limiter. Pacing defaults to `false`, so requests normally proceed without the additional spacing. Silo's 429 responses always use `Retry-After` or increasing retry delays; other clients and stricter server limits can still cause throttling.

## Concurrent edits and interrupted updates

Avoid editing the same collection or the acting profile's Home layout while Kometa updates it. Shelf conflicts stop rather than replaying changes over another edit. Some collection reads and metadata updates can be retried safely.

Collection editor reads that return a revision conflict are retried up to twice. A collection metadata update rejected with a stale revision is refreshed and retried once only when the fields Kometa intends to update still match its original read. Fields already at the desired value need no further write; competing edits to the same fields remain errors. Shelf ordering and membership conflicts still stop without replaying their writes.

For interrupted custom sorting, rerun Kometa to reconcile collection membership and order. See [collection order](silo_collections.md#collection-order), [shelf updates](silo_layout.md#change-shelf-assignments-later), and [Home placement](silo_layout.md#collection-promotion) for their specific behavior.

## Plex connections in the same configuration

A `type: plex` entry under `media_servers` is a separate Plex connection. Silo does not use its database-cache or Plex maintenance options.

??? info "Plex-only connection settings and precedence"

    A `type: plex` entry is another Plex server. Its `url`, `token`, `timeout`, `verify_ssl`, and `db_cache` replace that library's `plex` values. Its `clean_bundles`, `empty_trash`, and `optimize` replace the global `plex` block's values for libraries on that server; a library's own `plex` block still takes precedence.

See [Plex settings](plex.md) for `db_cache`, `clean_bundles`, `empty_trash`, and `optimize`.
