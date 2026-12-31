# Silo collections

Build collections from lists or saved metadata, choose their item order, and understand which Plex settings need adjusting.

[Back to Silo setup](silo.md)

## Manual and smart collections

Silo supports manual collections and native smart collections. Use `library_all: true` to select all items at the configured movie, show, season, or episode level. The older names `silo_all` and `plex_all` still work but are deprecated.

Supported `smart_filter` rules become Silo queries. If a supported condition cannot run as a native query, Kometa builds an ordinary collection and updates it on each run. The log reports this fallback. Plex smart-filter URLs are unsupported.

See [search and filtering](silo_filtering.md) for supported fields, native queries, and episode selection.

## Collections shared between libraries

A Silo collection can belong to several libraries. When two libraries on the same server use the same collection name, `collection_scope` decides what happens:

* **`library`** (the default): each library creates its own collection, so you get one `Alien` collection with movies and another with shows.
* **`shared`**: the first library creates the collection, and the others join it.

```yaml
media_servers:
  Shelf:
    type: silo
    url: http://192.168.1.12:8090
    token: YOUR_SILO_TOKEN
    profile_name: Home
    collection_scope: shared
```

In a shared collection:

* Each library only counts, adds and removes its own items, so a TV run never removes the movies.
* When a library would delete the collection, for example because it's below `minimum_items`, that library and its items are taken out. The collection is deleted when no other library's items are left in it.
* `collection_order: custom` orders each library's items around the others'.
* The poster, summary and sort order are shared, so the last library to run sets them. Shelves and `visible_library` stay separate for each library.

These protections also apply when you attach a second library to a collection in Silo yourself, whichever `collection_scope` you use.

### Combine existing collections

Setting `collection_scope: shared` doesn't merge collections you already have. A library that has its own collection keeps using it. To combine two, delete one of them in Silo and run Kometa: that library then joins the remaining collection.

If several other collections have the name, or the existing one is a different type, Kometa logs a warning and creates a separate collection.

### Shared smart collections

Libraries share a smart collection when their filter, sort and limit are the same. Its rules then select from all of those libraries.

* If the rules differ when a library first runs, Kometa logs a warning and creates a separate collection.
* Once a collection is shared, its rules apply to every library in it. If you later give the libraries different rules, the last one to run sets them.
* `limit` applies to the whole collection: `limit: 50` means 50 items in total, not 50 for each library.
* A query document you write yourself is not changed. Libraries share it only if the whole query is the same, including `library_ids`.

## Collection order

| Setting | What viewers see |
| :--- | :--- |
| `alpha` | Alphabetical title order |
| `release` | Release-date order |
| `custom` or `custom.asc` | The order returned by the builders |
| `custom.desc` | The builders' order, reversed |
| A single sort expression | `title`, `release`, `added`, `year`, `duration`, or `content_rating`, with `.asc` or `.desc` |

Extra members retained by append mode follow the builders' items. A Silo client's browsing sort can override the collection default. Multiple sort fields and unsupported expressions produce errors.

Custom sorting removes and re-adds members whose positions need changing. An interruption can leave the collection partly ordered; a failed restoration can leave a member missing. Rerun Kometa to reconcile it, and avoid editing the same collection while sorting runs.

??? info "How custom order is saved"

    `collection_order: release` and `alpha` set Silo's native default sort. `custom`/`custom.asc` preserve the builder's order, and `custom.desc` reverses it; extra members retained in append mode follow the builder's items. Custom ordering changes manual member positions by removing and re-adding members whose positions differ, because Silo's add endpoint preserves existing positions. If a re-add fails, Kometa attempts to restore that member at its old position. These requests are not atomic: an interruption can leave a partial order, and a failed restoration can leave a missing member. Rerun Kometa to reconcile membership and ordering. Do not edit the same collection concurrently while sorting.

    Single-field sort expressions support `title`, `release`, `added`, `year`, `duration`, and `content_rating`, each with `.asc` or `.desc`. Multiple sort fields and other sort expressions report errors rather than silently changing their meaning. Silo clients can override the collection default with their own browsing sort.

## Defaults use Silo metadata

A default can only discover values your selected library and profile can see. Check the item's details in Silo if a collection is empty or missing members.

| Default | What it uses |
| :--- | :--- |
| Actors, directors, writers, producers | Stored cast and crew credits |
| Audio and subtitle languages | Track language codes across all file versions, including external subtitles |
| Resolution | Video resolutions across file versions |
| Content ratings | Stored certification strings; a regional default does not replace or fetch ratings |
| Years and decades | Stored years; decades cover the full ten years |
| Country, region, continent | Silo's country metadata |
| Networks | Stored show network metadata |

??? info "Discovery and matching details"

    Silo dynamic actor collections read cast metadata; director, writer, and producer discovery reads the corresponding crew jobs. Person smart filters match native names, including names resolved by `tmdb_person` for `default: actor`.

    Dynamic language collections (`default: audio_language` and `default: subtitle_language`) discover language codes across all file versions and tracks, reusing item details within the run. Subtitle discovery includes embedded and external tracks. Missing track languages are ignored. Smart filters support `audio_language` and `subtitle_language` with `.is`/`.not` modifiers and language-code lists.

    Resolution and content-rating defaults also use native Silo metadata. Resolution discovery includes all file versions and translates default keys such as `480`, `1080`, and `4k` into Silo's resolution values. Content-rating collections match Silo's stored certification strings; choosing a regional default such as `content_rating_nz` does not fetch or replace certifications in Silo.

    Decade and year collections use Silo's stored years. Decade filters cover the entire decade. The decade default's `critic_rating.desc` sort uses Silo's stored Rotten Tomatoes critic score; missing scores are not fetched. Override `sort_by` with `release.desc`, `title.asc`, or another supported field to choose a different order.

    Country, region, and continent defaults discover countries through Silo's library/profile-scoped catalog facets, cached for the run. Codes such as `US` are exposed as country names for the defaults, and generated filters match both native codes and legacy country-name values.

    Network dynamic collections discover networks from native show metadata and use Silo network filters; they do not require a Plex TV agent.

## Collection names, separators, and artwork

Silo has no collection sort titles, so Kometa skips `sort_title` and separator collections with a warning or note. Other collections in the same defaults file still run. Existing separators are left in place.

Use [shelves](silo_layout.md#collection-shelves) to group collections under category headings. To feature them on Home or a library landing page, use [promotion settings](silo_layout.md#collection-promotion).

Collection summaries, posters, and backdrops are supported. Collection logos and square artwork are skipped with warnings. Unsupported collection labels, content ratings, Plex collection modes, and filtering options also warn and skip; supported updates continue.

??? info "Unsupported collection settings"

    Collection summary updates use Silo's native description field. Kometa does not add its automatic collection label on Silo. Collection `sort_title` is skipped with a warning. Explicit collection label, content rating, Plex collection mode, and filtering options are skipped with warnings.

    Collection artwork supports posters and backdrops. Collection logos and square artwork are skipped with warnings; local files for those unsupported types are not uploaded. Item logos remain supported.

    Collections using the `separator` template are skipped with a note on Silo because collection sort titles are unavailable. Other collections in the same defaults file continue to run. Existing separators are not automatically deleted.

    Collection `sort_title`, `label`, `label.remove`, and `label.sync` settings warn and skip on Silo. Supported metadata and artwork continue updating, including artwork on yearly award and seasonal collections. Collection visibility settings manage native sections as described below.

## Collection ownership and deletion

Silo does not expose Kometa ownership labels. A collection being present in your configuration tells Kometa that it is configured, but does not establish who created it.

| Deletion condition | Silo behavior |
| :--- | :--- |
| `managed: true` | Selects no collections |
| `managed: false` | Can select collections created by Kometa as well as manually created collections |
| Configured-name checks | Use the current run's configuration, including for collections created by earlier runs |

Use configured-name and size conditions deliberately; every supplied deletion condition must match. `show_unmanaged` cannot distinguish manually created collections from Kometa-created ones.

??? info "Collection tracking and disappearing collections"

    Configured collection names are not an ownership record. Without labels, the shared collection checks treat Silo collections as unmanaged, including collections created by Kometa. Consequently, `show_unmanaged` cannot identify which Silo collections were created manually, and `delete_collections.managed: false` does not limit deletion to collections created outside Kometa. `managed: true` does not select Silo collections. Use the configured-name and size conditions deliberately; all supplied deletion conditions must match. Collections absent from the current configuration can be considered unconfigured even if an earlier Kometa run created them.

    If a collection disappears between listing and reloading during collection operations, Kometa warns and skips it rather than aborting the library run. Other reload errors still surface as failures.
