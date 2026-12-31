### Added

- Add `collection_scope: shared` for Silo, so libraries that use the same collection name share one collection instead of each creating its own. It works for ordinary collections and for smart collections with the same rules. The default on Silo is `library`, which keeps separate collections.

### Fixed

- Stop a library from removing or deleting other libraries' items in a Silo collection that is attached to several libraries.
- Fix the error when a Silo collection changes from ordinary to smart, or from smart to ordinary.
- Stop rewriting unchanged Silo smart collections that have no `limit` on every run.
