# Upgrading to 3.0

Kometa 3.0 adds support for Jellyfin, Emby and Silo alongside Plex. Your existing `plex` settings keep working. Read the points below before your first 3.0 run, especially the two under **Check your config first**. The [release notes](../release-notes.md) list every change.

## Update your install

- **Docker:** pull the new image and recreate your container. The image already includes a supported Python. To get every 3.x update without being moved to 4.0 automatically later, you can use the `kometateam/kometa:v3` tag. See [Docker Images](images.md).
- **Local:** Kometa now needs Python 3.12 or newer and will not start on an older version. 3.0 also adds new packages, so run `git pull` followed by `uv sync`.

## Check your config first

- **Lidarr:** `lidarr.add_missing` used to do nothing. If it is `true`, Kometa now adds missing albums from album-level Music collections. See [Lidarr Attributes](../../config/lidarr.md).
- **Remove by tag:** `radarr_remove_by_tag`, `sonarr_remove_by_tag` and `lidarr_remove_by_tag` now read a string such as `tag1, tag2` correctly. The next run removes every item that has all of those tags from the whole Radarr, Sonarr or Lidarr, not only those in the library. Files are kept.

## Changes you may notice

- Collections using the `tmdb_year`, `tmdb_vote_count` or `tmdb_vote_average` filters without a modifier or with `.not` can get smaller. These filters used to let every item through.
- `mojo_international` now returns the international chart, or the one set in `chart`, instead of the US domestic chart.
- `mal_userlist` now includes anime marked as not safe for work, so adult titles can be sent to Radarr, Sonarr or Seerr when adding missing items is on.
- An invalid schedule with `.not` no longer counts as scheduled. A collection with `delete_not_scheduled: true` and such a schedule is now deleted.
- A text overlay using a variable that its item type does not support, such as `<<bitrate>>` on a show, is now a config error.
- Titles starting with `The`, `A` or `An` are re-sorted where `sort_title` uses `<<title>>`, including in the default collections.
- A `db_cache` above 1024 is now treated as 1024, one from 1 to 7 as 8, and a negative one is a config error. Restart Plex after Kometa changes the setting.
- People Posters for actors, directors, producers and writers are now generated on your machine and cached in `cache/people_posters` next to your config file.
- With `auto_sort_hubs`, sorted collections now stay below Continue Watching instead of sometimes appearing above it.

## Old builder names

`plex_all`, `plex_search` and `plex_pilots` still work but are deprecated. Use `library_all`, `library_search` and `library_pilots`.
