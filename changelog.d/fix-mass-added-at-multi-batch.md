### Fixed

- Prevent `mass_added_at_update` from failing with a `TypeError` on the second batch when `plex_bulk_edit_batch_size` splits items sharing the same date across multiple batches.
