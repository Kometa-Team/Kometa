---
hide:
  - toc
---
# Config File

Kometa uses a YAML configuration file for its settings, libraries, and service connections. You must configure **at least one [media server](media_servers.md)** (Plex, Jellyfin, Emby, or Silo) and a **[TMDb API key](tmdb.md)**. Plex is required only for libraries that use Plex; connections such as Radarr and Sonarr are optional.

By default, and unless otherwise stated, Kometa looks for the configuration file at `/config/config.yml`.

A template Configuration Template File can be found in the  [GitHub Repo](https://github.com/Kometa-Team/Kometa/blob/master/config/config.yml.template).

If Kometa cannot find the `config.yml` at the default location, it will attempt to rename `config.yml.template` for the user. If the template file cannot be found,
Kometa will attempt to download a copy from the GitHub repository in line with the user's current branch. 
If this also fails, the user will have to download the Configuration Template File from  the above link and manually rename it to `config.yml`.

## Quickstart web UI

The team at Kometa have developed a tool called [Quickstart](../kometa/scripts/quickstart.md) which is a guided Web UI that helps you create a Configuration File for use with Kometa.

## Connectors

This table outlines the third-party services (also known as **Connectors**) that Kometa can make use of. Each service has specific 
requirements for setup that can be found by clicking the links within the table or in the sidebar.

???+ tip "Connectors"

    At least one media server and TMDb are required. Other connectors are optional unless a feature you choose needs them; for example, MDBList builders need an MDBList connection.

    Hover over the numbered icons for additional information

| Attribute                                                                                                                                                                                                             |                  Required                  |
|:----------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------|:------------------------------------------:|
| At least one [media server connection](media_servers.md): Plex, Jellyfin, Emby, or Silo | :fontawesome-solid-circle-check:{ .green } |
| [`plex`](plex.md):material-numeric-1-circle:{ .aqua title="Required for libraries that use Plex. A Silo, Jellyfin, or Emby library can omit it. It can be set at the root, per library, or as a media_servers entry." }          |  :fontawesome-solid-circle-xmark:{ .red }  |
| [`media_servers`](media_servers.md)                                                                                                                                                                                            |  :fontawesome-solid-circle-xmark:{ .red }  |
| [`tmdb`](tmdb.md)                                                                                                                                                                                                     | :fontawesome-solid-circle-check:{ .green } |
| [`libraries`](libraries.md)                                                                                                                                                                                           | :fontawesome-solid-circle-check:{ .green } |
| [`playlist_files`](playlists.md)                                                                                                                                                                                      |  :fontawesome-solid-circle-xmark:{ .red }  |
| [`settings`](settings.md)                                                                                                                                                                                             |  :fontawesome-solid-circle-xmark:{ .red }  |
| [`webhooks`](webhooks.md):material-numeric-1-circle:{ .aqua title="This connector can be configured either at the root level of the Config File, or per-library – examples are available on the connector's page." }  |  :fontawesome-solid-circle-xmark:{ .red }  |
| [`tautulli`](tautulli.md):material-numeric-1-circle:{ .aqua title="This connector can be configured either at the root level of the Config File, or per-library – examples are available on the connector's page." }  |  :fontawesome-solid-circle-xmark:{ .red }  |
| [`tracearr`](tracearr.md):material-numeric-1-circle:{ .aqua title="This connector can be configured either at the root level of the Config File, or per-library – examples are available on the connector's page." }  |  :fontawesome-solid-circle-xmark:{ .red }  |
| [`github`](github.md)                                                                                                                                                                                                 |  :fontawesome-solid-circle-xmark:{ .red }  |
| [`omdb`](omdb.md)                                                                                                                                                                                                     |  :fontawesome-solid-circle-xmark:{ .red }  |
| [`mdblist`](mdblist.md)                                                                                                                                                                                               |  :fontawesome-solid-circle-xmark:{ .red }  |
| [`notifiarr`](notifiarr.md)                                                                                                                                                                                           |  :fontawesome-solid-circle-xmark:{ .red }  |
| [`gotify`](gotify.md)                                                                                                                                                                                                 |  :fontawesome-solid-circle-xmark:{ .red }  |
| [`ntfy`](ntfy.md)                                                                                                                                                                                                     |  :fontawesome-solid-circle-xmark:{ .red }  |
| [`apprise`](apprise.md)                                                                                                                                                                                               |  :fontawesome-solid-circle-xmark:{ .red }  |
| [`anidb`](anidb.md)                                                                                                                                                                                                   |  :fontawesome-solid-circle-xmark:{ .red }  |
| [`radarr`](radarr.md):material-numeric-1-circle:{ .aqua title="This connector can be configured either at the root level of the Config File, or per-library – examples are available on the connector's page." }      |  :fontawesome-solid-circle-xmark:{ .red }  |
| [`sonarr`](sonarr.md):material-numeric-1-circle:{ .aqua title="This connector can be configured either at the root level of the Config File, or per-library – examples are available on the connector's page." }      |  :fontawesome-solid-circle-xmark:{ .red }  |
| [`floppy`](floppy.md)                                                                                                                                                                                                 |  :fontawesome-solid-circle-xmark:{ .red }  |
| [`yamtrack`](yamtrack.md)                                                                                                                                                                                             |  :fontawesome-solid-circle-xmark:{ .red }  |
| [`flicklist`](flicklist.md)                                                                                                                                                                                           |  :fontawesome-solid-circle-xmark:{ .red }  |
| [`listrr`](listrr.md)                                                                                                                                                                                                 |  :fontawesome-solid-circle-xmark:{ .red }  |
| [`wetrakr`](wetrakr.md)                                                                                                                                                                                               |  :fontawesome-solid-circle-xmark:{ .red }  |
| [`mal`](myanimelist.md)                                                                                                                                                                                               |  :fontawesome-solid-circle-xmark:{ .red }  |

The `plex` and `media_servers` blocks are alternative ways to configure connections; neither block is individually required in every configuration. Use `media_servers` for named connections, or a root or library-level `plex` block for Plex. See [at least one media server](media_servers.md) for examples.

## Configuration template file example

The below in an extract of the `config.yml.template` and is the initial values that are set if you follow any of the installation guides.

```yaml title="config.yml.template"
{%    
  include-markdown "../templates/config.yml.template"
  comments=false
%}
```
