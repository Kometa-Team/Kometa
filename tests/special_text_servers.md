# Synthetic special text tests

Run from this checkout (which includes the Jellyfin/Emby bitrate fix):

```bash
python -m pytest tests/test_special_text_servers.py -q
```

The matrix is generated from `modules.overlay.vars_by_type` and `var_mods`.
It exercises every registered variable and modifier, including two custom date
formats and literal text surrounding substitutions. Expected strings are defined
independently of the production text rendering code. Adding a variable without defining
its expected output fails the coverage check or matrix.

Plex covers movies, shows, seasons, episodes, artists, and albums. Jellyfin,
Emby, and Silo cover movies, shows, seasons, and episodes; their Kometa adapters
do not support music libraries. Items and child items use real PlexAPI or native
wrappers built from synthetic XML/JSON, including multiple media versions.
No Plex-compatible media attributes are added to native items.

Child enumeration is stubbed. External/Plex provider rating lookup is stubbed
at the rating lookup boundary, so this tests formatting rather than provider
API access or availability. Matching Jellyfin/Emby/Silo rating sources use the
real adapter lookup and normalization with synthetic detail responses. A native
rating source used on the wrong server must produce an overlay warning.
Additional cases exercise missing/failed ratings and empty runtime aggregates.
HTTP requests and unexpected Plex metadata requests fail the test.

## Contracts covered

Native versions, episode counts, editions, season titles, Silo bitrate and
runtime units, and generic Silo critic/audience ratings are exercised as ordinary
passing contracts. There are no expected-failure marks.

Missing media sources trigger one detail refresh shared by bitrate and version
count lookups. Explicitly empty media sources produce zero versions, while
unavailable media details produce an overlay warning. Show episode counts use
recursive episode counts or enumerate episodes, rather than counting seasons;
a season's `ChildCount`, which can include missing episodes, is not used.
Untitled seasons render as `Season N`, or `Specials` for season 0. Silo catalog
episodes read custom season titles from one season list request per series.
Average and total runtime report overlay warnings when no durations exist.

The variable registry accepts original_title for movies and shows, matching the
documented scope; PlexAPI seasons do not expose that field. Registered variables
used on unsupported item types produce a configuration error rather than a literal
placeholder.

Use the -k option of pytest to narrow the matrix, for example -k bitrate or
-k 'jellyfin and versions'.
