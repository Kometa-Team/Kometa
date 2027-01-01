### Fixed

- Convert Radarr tag names with spaces, accents, or punctuation to valid tags before adding or editing movies, avoiding 400 responses. `radarr_taglist` and `radarr_remove_by_tag` now match those converted names, including when removing movies. (#4146)
