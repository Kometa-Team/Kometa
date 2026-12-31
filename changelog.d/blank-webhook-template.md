### Fixed

- A blank library webhook such as `collection_creation:` no longer stops Kometa at startup. It is ignored, so the library uses the global webhook.
- A blank `template:` on a collection, playlist or overlay now reports that the attribute is blank instead of failing with a `TypeError`.
