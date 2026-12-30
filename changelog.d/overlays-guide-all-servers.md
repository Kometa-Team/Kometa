### Added

- Add the `replace_overlaid_posters` library attribute (`server`, `plex` or `tmdb`). When an item's poster already has overlays, Kometa uses the item's original-poster backup if it has one, or else a poster from that source, instead of skipping the item with `This item's poster already has an Overlay`. It has no effect on Silo, where Kometa can't detect this.
- Accept `server` for `reset_overlays` on every media server, with `plex` kept as an alias, matching the image operations. The documentation now says that asset posters take priority over this setting, as they already did.

### Fixed

- When every poster uploaded to a Plex item already has overlays, Kometa no longer picks the last of them as the original. It now continues to TMDb, or reports that no poster was found.

### Docs

- Rewrite the Overlays Guide to cover Plex, Jellyfin, Emby, and Silo, including limited `--mode` runs, and replace its single Plex flowchart with four: the overall run, choosing the clean poster on Plex, choosing it on Jellyfin, Emby, and Silo, and applying overlays.
