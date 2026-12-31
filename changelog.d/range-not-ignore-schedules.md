### Fixed

- `--ignore-schedules` no longer overrides `range.not(...)` during its excluded dates, on its own or inside `all[...]`. With `delete_not_scheduled: true`, such a collection is now deleted on those dates in a run with the flag, like one with a missed `range(...)`.
