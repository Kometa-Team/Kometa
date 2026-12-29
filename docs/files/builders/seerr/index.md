# Seerr Builders

Select existing library movies or shows from Seerr request records.
This builder does not support music libraries, playlists, season or episode collection levels, or custom sorting.

!!! warning "Configure Seerr first"

    This builder requires [Seerr configuration](../../../config/seerr.md)
    and a movie or show library.

## Choose a builder

| Builder | Selects | Value |
|:--------|:--------|:------|
| [`seerr_requests`](#seerr-requests) | Movies or shows requested in Seerr that are already in this library | `true` |

## Seerr requests {#seerr-requests}

<span id="example-seerr-requests-builders"></span>

Selects movies or shows from Seerr requests that are already present in your library (Plex, Jellyfin, Emby, or Silo).
`true` is an unquoted boolean, rather than a string or a result limit.

- **Library match required**: Titles in Seerr that are not already in the library are skipped and are not recorded as missing items (so they will not be re-submitted through `seerr_add_missing`).
- **Declined requests excluded**: Pending, approved, failed, and completed requests are included; declined requests are skipped. Duplicate requests (such as Standard and 4K requests for the same title) are deduplicated.
- **API key scope**: Kometa reads requests using the configured Seerr API key. An admin or manage-requests key returns all requests; other keys return only the requests that key is permitted to view. If a successful read matches no items in the library, a `sync_mode: sync` collection is emptied, matching `radarr_all` and `sonarr_all`.
- **Outage safety**: If Seerr cannot be reached or returns an error, Kometa logs a warning, marks the collection as failed, and leaves existing collection membership unchanged.

=== "Movies"

    ```yaml
    collections:
      Seerr Requested Movies:
        seerr_requests: true
    ```

=== "Shows"

    ```yaml
    collections:
      Seerr Requested Shows:
        seerr_requests: true
    ```
