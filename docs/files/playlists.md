---
hide:
  - tags
  - toc
tags:
  - libraries
  - sync_to_users
  - exclude_users
  - delete_playlist
---

# Playlist Files

Playlist files are used to create and maintain playlists on the Plex Server.

If utilized to their fullest, these files can be used to maintain the entire server's collections and playlists, and can 
be used as a backup for these in the event of a restore requirement.

???+ tip

    Playlists are defined in one or more Playlist files that are mapped in the 
    [Playlist Files Attribute](../config/playlists.md) within the Configuration File.

You can use the [`playlist_report` setting](../config/settings.md#playlist-report) to get a list of your playlists 
printed out in your log. 

## Example

This example is a Playlist file with a basic playlist which is saved in a file called `MyPlaylists.yml` within the 
location mapped as `config` in my setup.


???+ example "Example "MyPlaylists.yml""

    Click the :fontawesome-solid-circle-plus: icon to learn more

    ```yaml
    playlists: #(1)!
      Marvel Cinematic Universe Chronological Order:
        sync_mode: sync
        libraries: Movies, TV Shows #(2)!
        sync_to_users: User1, someone@somewhere.com, User3 #(3)!
        mdblist_list: https://mdblist.com/lists/stealthgyro/marvel-cinematic-universe-mcu
        summary: Marvel Cinematic Universe In Chronological Order
    ```

    1. This must appear once and **only once** in any Playlist file
    2. These libraries must exist in your Plex library. If `libraries` is not specified, the playlist uses every library processed as part of the run.
    3. Leave this blank if you only only want the Playlist to sync to the server owner's account

This file would then be defined in my `config.yml` file as a `playlist_files` item:

???+ warning "Important Note"

    Playlist files are not called within the `libraries` section, they are defined at the root indentation as you can see 
    in the below example.

???+ example "config.yml Example Playlists Addition"

    Click the :fontawesome-solid-circle-plus: icon to learn more

    ```yaml
    libraries:
      Movies:
        # Metadata and Overlay files here
      TV Shows:
        # Metadata and Overlay files here
    playlist_files: #(1)!
      - file: config/MyPlaylists.yml #(2)!
    ```

    1. Note that Playlist files are not called within the `libraries` section, they are defined at the root indentation 
    as you can see here
    2. `config` refers to the location that you mapped to `config` when following the Kometa Installation Guides.

## Playlist attributes

Kometa can automatically build and update regular playlists defined under `playlists` and Music library playlists defined under `music_playlists`.

These are the attributes which can be utilized within the Playlist File:

| Attribute                            | Description                                                                                                             |
|:-------------------------------------|:------------------------------------------------------------------------------------------------------------------------|
| [`playlists`](#playlist-attributes)       | contains regular playlist definitions that can combine items from configured libraries                                  |
| [`music_playlists`](#music-playlists)     | contains Music library playlist definitions                                                                              |
| [`templates`](templates.md)               | contains definitions of templates that can be leveraged by multiple playlists                                           |
| [`external_templates`](templates.md)      | contains [file blocks](../config/files.md) that point to external templates that can be leveraged by multiple playlists |

* At least one of `playlists` or `music_playlists` is required in order to run the Playlist File.
* You can find example Playlist Files in the 
[Kometa Community Configs Repository](https://github.com/Kometa-Team/Community-Configs)
* Plex does not support the "Continue Watching" feature for playlists, you can
[vote for the feature here](https://forums.plex.tv/t/playlists-remember-position-for-subsequent-resume/84866/39)


Each regular playlist requires its own section within `playlists`.

```yaml
playlists:
  Marvel Cinematic Universe Chronological Order:
    # ... builder, details, and filters for this playlist
  Star Wars Clone Wars Chronological Order:
    # ... builder, details, and filters for this playlist
  etc:
    # ... builder, details, and filters for this playlist
```

### One builder per playlist

Unlike a collection, a playlist can use only one builder, because a playlist keeps the order its builder returns. A playlist with more than one builder is skipped with `Playlists can only be used with a single builder per playlist`.

That includes giving one builder several lists: `imdb_list` with two URLs counts as two builders.

```yaml
playlists:
  Not Allowed:
    imdb_list:
      - https://www.imdb.com/list/ls566667558/
      - https://www.imdb.com/list/ls527553583/
```

A playlist can still:

* use several libraries, such as `libraries: Movies, TV Shows`; the one builder is matched against each of them
* use [filters](filters.md) alongside its builder
* use one builder that combines several conditions, such as a single `library_search` with `any` or `all`

To combine several lists, combine them into one list on the list's site, such as MDBList or Trakt, or make one playlist for each list.

### Smart playlists

Smart playlists, which Plex updates from a filter without waiting for Kometa, are only available for Music libraries, under [`music_playlists`](#music-playlists). A playlist under `playlists` can't use `smart_filter`, `smart_label` or `smart_url`; Kometa skips it with `'smart_filter' is only supported for music_playlists`.

For a playlist of movies and shows that follows a search, use `library_search` with `sync_mode: sync`. Kometa rebuilds it each time it runs, adding items that now match and removing ones that no longer do.

```yaml
playlists:
  Holiday Favorites:
    libraries: Movies, TV Shows
    sync_mode: sync
    library_search:
      any:
        genre: Holiday
```

## Music playlists

Use `music_playlists` in a Playlist File to create playlists from Music library builders or Plex smart playlist filters. Kometa runs each definition against every configured Music library. Configure those libraries under `libraries` in the main Configuration File.

Music builders such as Lidarr, Last.fm, YouTube Music, and `track_file` create regular playlists that Kometa refreshes when it runs. Use one of `smart_filter`, `smart_label`, or `smart_url` to create a Plex smart playlist that updates from its filter automatically.

```yaml
music_playlists:
  Last.fm Top Tracks:
    lastfm_chart_top_tracks:
      limit: 50

  Recently Added Tracks:
    smart_filter:
      type: track
      limit: 50
      sort_by: added.desc
      all:
        plays.gte: 1
```

Each definition uses one builder. A smart playlist can use one smart rule (`smart_filter`, `smart_label`, or `smart_url`) and cannot combine that rule with another builder. Smart labels filter existing Plex music labels; they do not apply labels to tracks.

There are multiple types of attributes that can be utilized within a playlist:

NOTE: these lists are references for collections and playlists, not everything applies to both:

* [Builders](definition-components.md#builders)
* [Filters](filters.md)
* [Settings](settings.md)
* [Radarr/Sonarr Settings](settings.md)
* [Metadata updates](updates.md)

### Special playlist attributes

| Attribute         | Description                                                                                                                                                                                                                                                                                                                                                                                         |                  Required                  |
|:------------------|:----------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------|:------------------------------------------:|
| `delete_playlist` | Will delete this playlist for the users defined by sync_to_users.<br>**Options:** `true` or `false`                                                                                                                                                                                                                                                                                                 |  :fontawesome-solid-circle-xmark:{ .red }  |
| `exclude_users`   | Determine which Users will be excluded from having the playlist synced.<br>This will override the global [`playlist_excude_users` Setting](../config/settings.md).<br>**Options:** Comma-separated string or list :material-information-outline:{ data-tooltip data-tooltip-id="tippy-yaml-lists" } of users, `all` for every user who has server access, or leave blank for just the server owner. |  :fontawesome-solid-circle-xmark:{ .red }  |
| `libraries`       | Determine which libraries the playlist will be built from.<br>**Default:** All libraries processed as part of the run.<br>**Options:** Comma-separated string or list :material-information-outline:{ data-tooltip data-tooltip-id="tippy-yaml-lists" } of library mapping names defined in the `libraries` attribute in the base of your [Configuration File](../config/overview.md).                                                                          |  :fontawesome-solid-circle-xmark:{ .red }  |
| `sync_to_users`   | Determine which Users have the playlist synced.<br>This will override the global [`playlist_sync_to_users` Setting](../config/settings.md).<br>**Options:** Comma-separated string or list :material-information-outline:{ data-tooltip data-tooltip-id="tippy-yaml-lists" } of users, `all` for every user who has server access, or leave blank for just the server owner.                        |  :fontawesome-solid-circle-xmark:{ .red }  |

`sync_to_users` and `exclude_users` are supported only on Plex. On Jellyfin and Emby, Kometa logs a warning and ignores these options, including values inherited from the global `playlist_sync_to_users` and `playlist_exclude_users` settings. Playlists are still created and updated for the user configured under `media_servers`.

* Any defined playlist will be always be visible by The Plex Media Server owner, so it doesn't need to be defined within `sync_to_users`.

## Example playlists

In the following example, media is pulled from the `Movies` and `TV Shows` libraries into the one Playlist, and the 
playlist is shared with a specific set of users:

```yaml
playlists:
  Marvel Cinematic Universe Chronological Order:
    sync_mode: sync
    libraries: Movies, TV Shows
    sync_to_users: User1, someone@somewhere.com, User3
    mdblist_list: https://mdblist.com/lists/stealthgyro/marvel-cinematic-universe-mcu
    summary: Marvel Cinematic Universe In Chronological Order
``` 

If `libraries` is omitted from a playlist, Kometa uses every library processed as part of the run. Defining `libraries` on the playlist overrides that default for that playlist only.
