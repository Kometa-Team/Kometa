---
search:
  boost: 3
---
# At least one media server

Kometa needs a connection to **at least one media server**: Plex, Jellyfin, Emby, or Silo. Choose the server you use to manage your libraries. You can connect more than one server, including different types, in the same configuration.

A [TMDb API key](tmdb.md) is also required, whichever media server you choose. Other service connections are optional unless a feature you use needs them.

## Choose your server

| Media server | Connection guide | How to configure it |
| :--- | :--- | :--- |
| Plex | [Plex setup](plex.md) | A `plex` block at the root or per library, or a named `media_servers` entry with `type: plex` |
| Jellyfin | [Jellyfin setup](jellyfin.md) | A named `media_servers` entry with `type: jellyfin` |
| Emby | [Emby setup](jellyfin.md) | A named `media_servers` entry with `type: emby` |
| Silo | [Silo setup](silo.md) | A named `media_servers` entry with `type: silo` |

**Plex is required only for libraries that use Plex.** If all your libraries use Jellyfin, Emby, or Silo, omit the `plex` block.

Each server supports a different set of features. When adapting existing Plex definitions, read the [Jellyfin](jellyfin_differences.md), [Emby](emby_differences.md), or [Silo](silo_differences.md) compatibility guide.

## Connect a named media server

Add your connection under `media_servers`, then select it with the library's [`server`](libraries.md#server) setting. The connection name is yours to choose; the library name must match the name on your server, unless you set [`library_name`](libraries.md#library-name).

For example, this configuration uses Jellyfin without Plex:

```yaml title="config.yml Jellyfin example"
tmdb:
  apikey: YOUR_TMDB_API_KEY
media_servers:
  MainServer:
    type: jellyfin
    url: http://192.168.1.12:8096
    token: YOUR_JELLYFIN_API_KEY
libraries:
  Films:
    server: MainServer
    collection_files:
      - default: basic
```

For Emby, use `type: emby`. For Silo, use `type: silo` and follow its guide to choose a profile. For a named Plex connection, use `type: plex`. Use the address and credentials for your chosen server; see its connection guide for additional settings.

## Use a Plex block

Existing Plex configurations can keep using the `plex` block. Libraries without `server` or `servers` use the root `plex` settings, with any library-level `plex` overrides.

```yaml title="config.yml Plex example"
tmdb:
  apikey: YOUR_TMDB_API_KEY
plex:
  url: http://192.168.1.12:32400
  token: YOUR_PLEX_TOKEN
libraries:
  Movies:
    collection_files:
      - default: basic
```

You do not need a `media_servers` block when all libraries use Plex connections configured this way.

## Connect several servers

Add each named connection under `media_servers`, then select a connection for each library. A configuration can also combine named connections with libraries using a `plex` block.

To run the same library definition against several named servers, use [`servers`](libraries.md#shared-libraries-across-servers). Each target uses its own connection and the features supported by that server.
