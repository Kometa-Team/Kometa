# Jellyfin and Emby artwork, metadata, and overlays

Kometa can update titles, summaries, tags, genres, and studios, and upload posters, backdrops, logos, banners, and overlay images.

[Back to Jellyfin and Emby setup](jellyfin.md)

## Artwork and metadata

A local image file is uploaded directly. For an image URL, your server downloads the image, so it must be able to reach that address.

If the server reports that a poster is missing, Kometa retries the configured poster even if its artwork cache records an earlier upload.

See [Native mass metadata operations](native_metadata.md) for supported changes, artwork, backups, and unsupported settings.

## Choose items for overlays

Use `jellyfin_all: true` or `emby_all: true` to select every item at the configured movie, show, season, or episode level. The compatibility name `plex_all: true` also works.

Supported `plex_search` overlay selectors use your server's metadata. Keeping `plex` in the setting name does not require a Plex connection. See the [field reference](jellyfin_filtering.md#search-and-filtering-fields) for available metadata.

An unsupported overlay field, modifier, or sort/limit/type option reports an error. Support for selectors does not mean every Plex overlay definition or rendering feature is supported.

??? info "Overlay matching rules"

    Supported `plex_search` overlay expressions are evaluated locally against item and media-source metadata. Nested `all`/`any` groups support title, year, resolution, edition, filepath, HDR, Dolby Vision, genre, studio, and country selectors. String fields support regex and basic text comparisons. Resolution is derived from video-stream dimensions, including cropped 4K video; HDR/Dolby Vision use the available video-range and Dolby Vision profile fields. Details are reused within a run. Missing metadata does not match, including negative filters. Edition matching requires an explicit `EditionName`; it is not inferred from a version's display name. Unsupported fields, sort/limit/type options, and modifiers report errors. This adds selector matching, not blanket compatibility with every Plex overlay definition or rendering feature.

## Episode images and runtime text

Episode overlays use a 1920 × 1080 landscape canvas. If older episode overlays were rendered in portrait format, set `reapply_overlays: true` for one run to rebuild them from their original backups.

Runtime text supports `<<runtime>>`, `<<runtimeH>>`, and `<<runtimeM>>` using the runtime stored on your server. No extra request is needed when the library listing already includes it.

## Remove overlays

Keep your library's original-poster backup directory until overlay removal finishes. Kometa uses both the server's `Overlay` tags and its local backup records to find posters to restore.

On Emby, this also allows posters saved before tag tracking was fixed to be restored.

??? info "Tag handling and cleanup requests"

    Emby tags are read from `TagItems` when needed and tag edits include both `Tags` and `TagItems`. Overlay removal discovers items through the `Overlay` tag and local original-poster backups, so originals saved before tag tracking was fixed can still be restored. Keep the library's original-poster backup directory until removal completes.

    Overlay cleanup checks existing overlay tags and local backup records against the cached catalog at each show, season, or episode level. Warm catalogs do not trigger a separate server tag search. Request diagnostics include tag filters and the user-data flag when a server request is required.

## Cached ratings and metadata updates

Overlay text and provider ratings are cached separately for each server, library, credentials, and acting user. Items with the same ID on different servers do not share cached scores.

Metadata operations combine changes for each item into one request. Personal ratings use a separate request. Progress messages show elapsed time and failures during long updates.

??? info "Value caches and metadata-write progress"

    Overlay text and provider-rating value caches are also isolated by server, credentials, library, and acting user, so matching item IDs on Plex, Jellyfin, and Emby do not share cached scores. Native entries saved before this isolation are ignored and fetched again on demand; Plex cache keys and saved original posters are unchanged. Rendering, value filters, and MDBList cache checks use the same scoped entries.

    During operation metadata updates, Jellyfin/Emby changes are queued by item, then combined into one metadata request per item using the already loaded record. Personal ratings use a separate user-data request. Server writes remain sequential. Progress is reported every 100 items or about 10 seconds between completed requests, with elapsed time and failure counts. Successful local cache patches are flushed every 100 items and at completion, rather than rewriting the catalog for each attribute; only successful writes are patched and original cache expiration is retained.
