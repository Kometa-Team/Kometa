# Silo metadata and ratings

Update supported metadata and choose explicit provider scores or profile stars for rating operations.

[Back to Silo setup](silo.md)

## Supported metadata operations

See [Native mass metadata operations](native_metadata.md) for supported fields, artwork, backups, and unsupported options. Unsupported metadata settings warn and skip while supported changes continue.

Silo does not support Plex clean-bundles, empty-trash, or optimize operations through this adapter. Playlists and item deletion are unavailable.

Automatic `split_duplicates` is also unsupported: Silo's grouping repair needs explicit files and targets. Kometa warns and disables that operation before processing the library; other operations continue.

## Mass rating updates

Silo stores named provider scores rather than generic critic and audience ratings. Choose the target you want to update:

```yaml
operations:
  mass_metadata_update:
    ratings:
      silo_imdb: imdb
      silo_tmdb: tmdb
      silo_tomatoes: mdb_tomatoes
      silo_tomatoesaudience: mdb_tomatoesaudience
      silo_user: mdb_tomatoes
```

Each target accepts a source, a fallback list of sources, a constant 0–10 score, or `clear`. You can also use `{source: ..., schedule: ...}` or a shared ratings schedule. Sources are tried in order; missing or invalid values leave the existing score unchanged.

| Target | Stored value |
| :--- | :--- |
| `silo_imdb`, `silo_tmdb` | 0–10 decimal score |
| `silo_tomatoes`, `silo_tomatoesaudience` | 0–100 integer percentage; half values round upward |
| `silo_user` | Whole 1–5 stars; divide the source score by two, round halves upward, and clamp to this range |

### Personal ratings use stars

A score of 7 becomes 4 stars; zero becomes 1 star. Use `clear` to remove a personal rating or set a provider score to null.

The common `user` target also selects profile stars on Silo. If both `user` and `silo_user` are configured, Kometa reports the conflict and uses `silo_user`.

### Unsupported rating options

| Option | What to use instead |
| :--- | :--- |
| Generic `critic` or `audience` target | An explicit `silo_` provider target |
| Episode rating targets | Unsupported on Silo |
| `random`, `lock`, `unlock`, `remove`, `reset` | Unsupported; use `clear` to delete a rating |
| `plex_` source | Requires Plex; choose a source available on Silo |

Silo-specific targets and `silo_` sources are unsupported on other server types. Kometa validates rating options before scanning items.

??? info "Rating requests, schedules, and server-specific behavior"

    Targets accept a provider source, a fallback list, a constant score from 0–10, or `clear`. The usual `{source: ..., schedule: ...}` form and a shared ratings schedule are supported. Sources are tried in order; missing or invalid source values leave existing ratings unchanged. Provider updates for one item share a single metadata PATCH. Profile stars use the configured acting profile and a separate rating request.

    For example, a normalized score of 7 becomes 4 stars; zero becomes 1 star. Use `clear` to remove a profile rating or set a provider score to null. The common `user` target also selects profile stars on Silo. If both `user` and `silo_user` are configured, Kometa reports the conflict and uses `silo_user`.

    Generic `critic`, `audience`, and episode rating targets are reported as unsupported on Silo. Silo-specific targets and `silo_` rating sources are reported as unsupported on other servers. Sources beginning `plex_` require Plex. Native Silo operations do not implement `random`, `lock`, `unlock`, `remove`, or `reset`; those options are reported as unsupported, with `clear` suggested for deletion. These rating options are validated before item scanning. Named provider scores do not change the generic target semantics on Plex, Jellyfin, or Emby.

For displaying stored scores on posters, see [native rating overlays](silo_overlays.md#native-rating-overlays).
