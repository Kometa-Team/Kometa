---
search:
  boost: 3
---
# Silo

Connect Kometa to [Silo](https://silo.pzyzbyx.pw/api/v2/docs) to build collections, organize shelves, update metadata, and apply artwork and overlays.

## Connect your server

You need your Silo server address, a session token or API key, and a [TMDb API key](tmdb.md). TMDb is required even when you do not use Plex.

1. Add a connection under `media_servers` with `type: silo`.
2. Enter your server's `url` and `token`, and choose a profile by name or ID.
3. Under `libraries`, use the library name as it appears in Silo. Set its `server` to your connection name.

This example connects a library called `Films` and loads the `basic` collection default. Replace the address and key placeholders with your own values.

```yaml title="config.yml Silo sample"
tmdb:
  apikey: YOUR_TMDB_API_KEY
media_servers:
  Shelf:
    type: silo
    url: http://192.168.1.12:8090
    token: YOUR_SILO_TOKEN
    profile_name: Home
libraries:
  Films:
    server: Shelf
    collection_files:
      - default: basic
```

`Shelf` is a connection name you choose. `Films` must match your library name, and `Home` must match an available profile. More libraries can use the same connection.

A Silo library does not need a `plex` block. Libraries that omit `server` continue to use Plex; keep the `plex` configuration if you also run Plex libraries.

## Connection settings

Kometa requires Silo with the December 1, 2026 episode image upload support ([Silo PR #5717](https://github.com/Silo-Server/silo-server/pull/5717), commit `4db29099b`) or later. At connection time, Kometa verifies that the server API contract supports image uploads including episode stills. Servers without that support stop with an upgrade error before library processing. Silo reports a diagnostic commit identity, so Kometa checks the API contract instead of comparing version numbers.

| Setting | What to enter | Required |
| :--- | :--- | :---: |
| `type` | `silo` | :fontawesome-solid-circle-check:{ .green } |
| `url` | Your server address, for example `http://192.168.1.12:8090`. Kometa adds `/api/v2` if needed. | :fontawesome-solid-circle-check:{ .green } |
| `token` | A Silo session token or API key | :fontawesome-solid-circle-check:{ .green } |
| `profile_name` | The display name of the profile to use. Choose this or `profile_id`. | :fontawesome-solid-right-left:{ .orange title="Exactly one of profile_name or profile_id is required" } |
| `profile_id` | The ID of the profile to use. Choose this or `profile_name`. | :fontawesome-solid-right-left:{ .orange title="Exactly one of profile_name or profile_id is required" } |
| `pace_requests` | `true` to space requests and help reduce rate limiting. Default: `false`. | :fontawesome-solid-circle-xmark:{ .red } |
| `collection_scope` | `library` (default) or `shared`. See [sharing collections](silo_collections.md#collections-shared-between-libraries). | :fontawesome-solid-circle-xmark:{ .red } |
| `timeout` | How many seconds to wait for Silo. Default: `60`. | :fontawesome-solid-circle-xmark:{ .red } |
| `verify_ssl` | `true` or `false` to control SSL certificate verification for this server, or leave blank. | :fontawesome-solid-circle-xmark:{ .red } |

:fontawesome-solid-right-left:{ .orange } **Either/or required:** set exactly one of `profile_name` or `profile_id`.

## Selecting a profile by name

Use `profile_name` to choose a profile by its display name, as in the example above. Matching ignores letter case and surrounding spaces. Set only one of `profile_name` and `profile_id`.

If no profile matches, or several have the same name, Kometa reports the available names and IDs. Use `profile_id` to select a specific one. If you rename a profile, update `profile_name` or use its stable ID.

??? info "How profile selection works"

    Kometa lists the profiles available to the token and resolves a unique name before reading the catalog. Matching ignores letter case and surrounding whitespace. Requests and cache keys then use the resolved profile ID. Set only one of `profile_name` and `profile_id`. If no profile matches or several profiles share the name, configuration fails with the available names and IDs; use `profile_id` to disambiguate. An existing `profile_id` configuration requires no extra lookup. If a profile is renamed, update `profile_name` or use its stable ID.

## Choose your next step

| I want to… | Read |
| :--- | :--- |
| Build collections, choose their order, or use defaults | [Collections](silo_collections.md) |
| Group collections on shelves or feature them on Home | [Shelves and Home placement](silo_layout.md) |
| Select items by genre, rating, language, resolution, or other details | [Search and filtering](silo_filtering.md) |
| Add artwork, apply overlays, or restore original posters | [Artwork and overlays](silo_overlays.md) |
| Update stored provider scores or personal ratings | [Metadata and ratings](silo_metadata.md) |
| Understand caching, slow runs, or connection problems | [Caching and troubleshooting](silo_troubleshooting.md) |
| Move definitions from Plex | [Silo differences from Plex](silo_differences.md) |

## What works differently

Silo supports manual and smart collections. Playlists, item deletion, and Plex-style labels are unavailable through this adapter. Unsupported metadata and display settings warn and skip while supported updates continue; unsupported builders and search conditions produce errors.

Kometa uploads local artwork, rendered overlays, and restored original posters directly to Silo using multipart requests. Existing remote artwork URLs go directly to Silo. Item uploads require a Silo version with `POST /api/v2/admin/items/{id}/images/upload` and configured artwork storage. Episode uploads require the December 1, 2026 episode-still upload support ([Silo PR #5717](https://github.com/Silo-Server/silo-server/pull/5717), commit `4db29099b`). JPEG, PNG, and WebP images up to 10 MiB are supported.

### Tracking without labels

Keep the original-poster backups and Kometa's cache: Silo overlay tracking depends on local files. See [tracking and overlay removal](silo_overlays.md#tracking-without-labels).

<span id="updating-and-removing-overlays"></span>
<span id="preserving-tracking-when-moving-kometa"></span>
<span id="collection-ownership-and-deletion"></span>

For the old tracking subsections, see [removing overlays](silo_overlays.md#updating-and-removing-overlays), [moving Kometa](silo_overlays.md#preserving-tracking-when-moving-kometa), and [collection deletion](silo_collections.md#collection-ownership-and-deletion).

### Collection promotion

Feature a collection on a library landing page or Home with the visibility settings. See [collection promotion](silo_layout.md#collection-promotion).

### Collection shelves

Use `silo_shelf` for a named shelf or `silo_shelves` to group defaults automatically. See [collection shelves](silo_layout.md#collection-shelves).

### Search and filter fields

Supported `library_search` definitions can use Silo metadata without a Plex connection. See [supported fields and filtering rules](silo_filtering.md#search-and-filter-fields).

### Mass rating updates

Silo uses named provider scores and profile stars. See [mass rating updates](silo_metadata.md#mass-rating-updates) for targets, examples, and conversion rules.
