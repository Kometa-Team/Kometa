---
search:
  boost: 3
---
# Jellyfin and Emby

Connect Kometa to [Jellyfin](https://jellyfin.org/) or [Emby](https://emby.media/) to build collections and playlists, update metadata, and add artwork and overlays to your movie and TV libraries.

## Connect your server

You need your server's address, its API key, and a [TMDb API key](tmdb.md). TMDb is required even when you do not use Plex.

1. Add your server under `media_servers` in `config.yml`.
2. Set `type` to `jellyfin` or `emby`, and enter your server's `url` and API key (`token`).
3. Under `libraries`, use the library's name as it appears on your server. Set its `server` to the name you chose under `media_servers`.

The examples below connect a library called `Films` and load the `basic` collection default. Replace the addresses and key placeholders with your own values.

```yaml title="config.yml Jellyfin sample"
tmdb:
  apikey: YOUR_TMDB_API_KEY
media_servers:
  Cinema:
    type: jellyfin
    url: http://192.168.1.12:8096
    token: YOUR_SERVER_API_KEY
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
  apikey: YOUR_TMDB_API_KEY
media_servers:
  Theater:
    type: emby
    url: http://192.168.1.12:8096
    token: YOUR_SERVER_API_KEY
libraries:
  Films:
    server: Theater
    collection_files:
      - default: basic
```

`Cinema` and `Theater` are names you choose for your connections. `Films` must match your library name. You can add more libraries using the same connection name.

A Jellyfin or Emby library does not need a `plex` block. Libraries that omit `server` continue to use Plex; keep the `plex` configuration if you also run Plex libraries.

## Connection settings

| Setting | What to enter | Required |
| :--- | :--- | :---: |
| `type` | `jellyfin` or `emby` | :fontawesome-solid-circle-check:{ .green } |
| `url` | Your server address, for example `http://192.168.1.12:8096` | :fontawesome-solid-circle-check:{ .green } |
| `token` | Your server's API key | :fontawesome-solid-circle-check:{ .green } |
| `user` | A user ID. If omitted, Kometa uses the first administrator. | :fontawesome-solid-circle-xmark:{ .red } |
| `timeout` | How many seconds to wait for the server. Default: `60`. | :fontawesome-solid-circle-xmark:{ .red } |
| `verify_ssl` | `true` or `false` to control SSL certificate verification for this server, or leave blank. | :fontawesome-solid-circle-xmark:{ .red } |
| `collection_scope` | `shared` (default) or `library`. See [sharing collections](jellyfin_collections.md#collections-shared-between-libraries). | :fontawesome-solid-circle-xmark:{ .red } |

If you leave out `user`, Kometa uses the first administrator it finds. Set a user ID to choose whose catalog and playlists Kometa uses.

Use the server's final address, including any path prefix. If the server redirects to a different address, Kometa logs the address to use. Do not include a username and password in the URL: this interferes with API-key authentication on Jellyfin 12 and later.

## Choose your next step

| I want to… | Read |
| :--- | :--- |
| Share collections between libraries, choose their order, or use defaults | [Collections](jellyfin_collections.md) |
| Choose items by genre, rating, language, resolution, or other details | [Search and filtering](jellyfin_filtering.md) |
| Add artwork, change metadata, or apply and remove overlays | [Artwork, metadata, and overlays](jellyfin_overlays.md) |
| Understand cached data, slow runs, connection errors, or logs | [Caching and troubleshooting](jellyfin_troubleshooting.md) |
| Move existing definitions from Plex | [Jellyfin differences](jellyfin_differences.md) or [Emby differences](emby_differences.md) |

## Collections shared between libraries

By default, two libraries using the same collection name share one collection. Set `collection_scope: library` to keep them separate. See [sharing options and examples](jellyfin_collections.md#collections-shared-between-libraries).

## Collection order

Both servers support alphabetical and release-date order. Jellyfin 10.11.5 and later also support the order returned by a list builder. See [collection order](jellyfin_collections.md#collection-order).

## Search and filtering fields

Many definitions still use names such as `library_search` and `smart_filter`. Supported definitions work with your Jellyfin or Emby library, but some Plex features are unavailable. See [supported fields and filtering rules](jellyfin_filtering.md#search-and-filtering-fields).
