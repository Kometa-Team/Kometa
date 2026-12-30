---
search:
  boost: 3
hide:
  - toc
---
# Lidarr Attributes

Lidarr integration is optional. It manages **artists** from a music library and, when `add_missing` is enabled (or overridden per collection with [`lidarr_add_missing`](../files/arr.md#lidarr-definition-settings)), can also add and monitor individual missing **albums** (by MusicBrainz album ID) from album-level Music collections (not track collections or `music_playlists`). For artist-level operations (`lidarr_add_all_existing`), Kometa reads the library artist's MusicBrainz ID and adds the artist only when it contains a valid MusicBrainz artist ID; artists without that GUID are reported and skipped. See the [Lidarr builders](../files/builders/lidarr/index.md) for artist collections sourced from Lidarr.

!!! warning "Upgrade note for existing configs"

    `add_missing` was previously reserved and did not add items. Existing configurations with `lidarr.add_missing: true` will begin adding missing albums from album-level Music collections on upgrade unless you set `add_missing: false` or opt out per collection with `lidarr_add_missing: false`.

```yaml title="config.yml Lidarr sample"
lidarr:
  url: http://localhost:8686
  token: LIDARR_API_KEY
  add_missing: false
  add_existing: false
  upgrade_existing: false
  monitor_existing: false
  ignore_cache: false
  root_folder_path: /music
  monitor: all
  monitor_new_albums: all
  quality_profile: Lossless
  tag: kometa
  search: false
  lidarr_path: /music
  plex_path: /mnt/media/music
```

The settings may be declared globally or overridden in an individual library's `lidarr` mapping.

| Attribute | Description |
|:--|:--|
| `url` | Lidarr URL. |
| `token` | Lidarr API key. |
| `add_missing` | Adds missing albums from album-level Music collections (not track collections or `music_playlists`) to Lidarr by MusicBrainz album ID (both MusicBrainz release-group IDs and release IDs, such as Last.fm album IDs, are accepted because Lidarr's lookup resolves them). Can be overridden per collection with [`lidarr_add_missing`](../files/arr.md#lidarr-definition-settings). Newly added artists are created monitored (`monitored: true`, `monitorNewItems: none`) with only the requested albums monitored so Lidarr RSS sync and missing searches can pick them up; existing artists keep their current artist-level monitored and `monitor_new_albums` settings (an album under an artist that is not monitored will not be grabbed automatically until the artist is monitored). Ambiguous library matches, missing IDs, and Lidarr 404 responses are skipped, and a failed album add is logged without stopping remaining albums. |
| `add_existing` | Enables `lidarr_add_all_existing`, which adds the current artists. |
| `upgrade_existing` | Changes an existing artist to the configured quality profile. |
| `monitor_existing` | Changes an existing artist's monitored state. |
| `ignore_cache` | Ignores Kometa's successful-add cache. |
| `root_folder_path` | Lidarr root folder for new artists. |
| `monitor` | Which current albums to monitor: `all`, `future`, `missing`, `existing`, `first`, `latest`, or `none`. |
| `monitor_new_albums` | Which albums released after an artist is added to monitor: `all`, `none`, or `new`. |
| `quality_profile` | Lidarr quality-profile name (case-insensitive) or numeric ID. |
| `tag` | Tag or list of tags applied to new artists. |
| `search` | Search for missing albums after adding an artist. |
| `lidarr_path` | Lidarr's view of the music root when its path differs from the media library's. |
| `plex_path` | The media library's corresponding music-root path. |

Use these library operations for artist-level synchronization:

```yaml
operations:
  lidarr_add_all_existing: true
  lidarr_remove_by_tag:
    - kometa
```

`lidarr_add_all_existing` adds every artist with a valid MusicBrainz artist GUID. `lidarr_remove_by_tag` removes artists that have all the given tags from Lidarr but preserves their files and does not create a Lidarr exclusion. It checks every artist in the connected Lidarr, not only the artists in this library, and accepts the same values as [`radarr_remove_by_tag`](operations.md#radarr-remove-by-tag).
