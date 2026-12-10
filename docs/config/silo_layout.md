# Silo shelves and Home placement

Use shelves to organize the Collections tab, and promotion settings to feature collections on a library landing page or Home.

[Back to Silo setup](silo.md)

| I want to… | Setting |
| :--- | :--- |
| Put collections on a named shelf | `silo_shelf` on each collection |
| Group defaults under their category headings | `silo_shelves: true` on the library |
| Show a collection on a library landing page | `visible_library` |
| Show a collection on the acting profile's Home | `visible_home` |
| Set a default Home row for other profiles | `visible_shared` |

These settings require an acting administrator profile and access to the corresponding Silo APIs. Shelves and Home rows are separate: assigning a shelf does not add a Home row or change access permissions.

## Collection shelves

### Assign a shelf by name

Use `silo_shelf` on each collection that should share a shelf:

```yaml
collections:
  Family Favorites:
    silo_shelf: Family Movie Night
    library_search:
      all:
        genre: Family
  Weekend Adventures:
    silo_shelf: Family Movie Night
    tmdb_list: 12345
```

Use a nonempty shelf name. You can also set it in a collection template. No library option is needed for explicit assignments. This setting is for collections; playlists and overlays cannot use it. Other server types skip it with a warning.

### Group defaults automatically

Set `silo_shelves: true` on the library. It defaults to `false`.

```yaml
libraries:
  Movies:
    server: my-silo
    silo_shelves: true
    collection_files:
      - default: both/genre
      - default: both/studio
```

A collection file with one separator heading supplies a shelf name, such as **Genre Collections**. This works even with `use_separator: false`; Silo does not create the separator collection itself. An explicit `silo_shelf` overrides automatic grouping.

Files with several separator headings need explicit assignments and automatic shelves disabled for that library.

| Packaged defaults | Shared shelf | Extra separator file needed? |
| :--- | :--- | :--- |
| Awards, including dynamic yearly collections | Award Collections | No |
| Charts, including Basic, TMDb, and IMDb | Chart Collections | No |

??? info "Translated headings, awards, and chart grouping"

    Each collection file with one separator heading supplies a shelf name, such as **Genre Collections**. Kometa resolves the heading's template name and translation before grouping the file's collections, including dynamic collections. This works even when `use_separator` is false. A collection's explicit or template-provided `silo_shelf` overrides automatic grouping. Silo still skips creating the separator collection itself. Files with multiple separator headings require explicit shelf assignments with automatic shelves disabled for that library.

    The packaged awards defaults use a separate shared separator. With `silo_shelves: true`, Oscars, Emmys, BAFTA, and the other awards defaults automatically use **Award Collections**, including their dynamic yearly collections. You do not need to add `award/separator_award` to your config. The shelf heading comes from that canonical separator, while section ordering and template variable overrides come from each awards file (section `130` by default). Explicit `silo_shelf` assignments still take precedence. Custom copies of awards files can use explicit shelf assignments or include their own category heading.

    Packaged chart defaults work the same way: TMDb, IMDb, Basic, and the other charts share **Chart Collections**, without requiring `chart/separator_chart` in the config. Each file's section is respected (`020` for most charts, `010` for Basic); the lowest section among files sharing the shelf determines its position. Name overrides and explicit `silo_shelf` assignments work as they do for awards.

### Choose shelf order

Category shelves used in the current run appear first, ordered by the defaults' `collection_section`. For example, `020` comes before `060` regardless of file order. Override that template variable to choose a different position.

Shelves without a category section follow alphabetically, ignoring case, including the “No heading” entry. New shelves sort their collections by name; existing sorting within shelves is preserved.

??? info "Section values, shared names, and ordering ties"

    New shelves sort their collections by name. Kometa preserves existing sorting inside shelves and other members. Category shelves participating in the current run form a block at the top, ordered by their resolved `collection_section`: `020` precedes `060`, regardless of collection file order. Override the defaults' `collection_section` template variable to change this order. Use an integer of zero or greater, or a string of digits. Equal sections retain their existing relative order. Collections with the same shelf name share that shelf even when their section values differ; the lowest section encountered in the current run determines its order, regardless of file order. Shelves without a category section follow that block alphabetically by name, ignoring case. The synthetic “No heading” entry sorts under that displayed name. This alphabetical ordering also applies when only custom shelves are being assigned, with no category sections.

### Change shelf assignments later

Kometa moves only collections assigned during the current run. Removing an assignment leaves the collection where it is. Changing a shelf name creates or reuses the new shelf and moves processed collections; it does not rename or delete the old shelf.

Reserved or ambiguous shelf names produce errors. If someone changes a shelf at the same time, Kometa reports a conflict rather than overwriting their edits.

??? info "Shelf membership and concurrent changes"

    Kometa moves only collections explicitly assigned or automatically grouped during this run; omitting an assignment later leaves their current placement intact. Renaming a configured shelf creates or reuses that new name and moves the processed collections; it does not rename or delete the old shelf. Reserved shelves and ambiguous names produce errors.

    Shelf membership is local to the library. Updates use the current shelf revision; a concurrent change produces an error rather than overwriting another user's edits. Shelves do not create Home rows, change the movie order inside a collection, or grant collection ownership. Use an acting administrator profile with access to Silo's collection-group API.

## Collection promotion

Use these settings to feature collections outside the Collections tab. Each accepts `true`, `false`, or a [schedule](schedule.md), including visibility template variables in defaults.

| Attribute | Silo behavior |
| :--- | :--- |
| `visible_library` | Enable or disable a collection-backed row on this library's landing page. |
| `visible_home` | Show or hide the collection row on the acting profile's Home page. |
| `visible_shared` | Enable or disable the administrator's default collection row on Home for other profiles. Their own hidden/reordered settings remain in effect. |

```yaml
collections:
  Featured Movies:
    library_all: true
    limit: 10
    visible_library: true
    visible_home: true
    visible_shared: false
```

This example shows the collection on the library landing page and the acting profile's Home. It does not add a default Home row for other profiles.

Omitted settings leave existing placement alone. Scheduled settings turn the corresponding row on or off each run. Promotion does not change collection access permissions, personal sharing, or shelf membership. Other profiles' hidden and reordered Home preferences remain in effect.

Avoid changing the acting profile's Home layout while Kometa is updating visibility: Silo cannot guarantee that simultaneous profile changes are preserved.

??? info "Existing rows, profile overrides, and concurrent changes"

    The example promotes the collection on the library landing page and the acting profile's Home without adding a default Home row for other profiles. Setting only one visibility attribute preserves the other Home setting; omitted attributes leave existing placement alone. Scheduled values turn the corresponding promotion on or off on each run. These settings do not change collection access permissions, personal collection sharing, or Collections-tab shelf membership.

    Kometa reuses an existing collection-backed administrator row for the collection and scope, preserving its position and display settings. Multiple matching rows are ambiguous and produce an error before that scope is changed. Disabled rows are retained for reuse. When Home is enabled only for the acting profile, Kometa creates a profile-owned row with a stable identifier; switching to a shared row removes that managed personal row. Other personal rows are preserved.

    An acting administrator profile and Silo's v2 admin/profile section APIs are required. Administrator updates use the current `ETag`. The profile API replaces the complete override set and has no conditional-write facility: Kometa preserves unrelated settings and checks for changes immediately before writing, but edits made in the interval between that check and the write cannot be detected. Avoid editing that profile's Home layout during a Kometa visibility run. Other profiles' overrides are never replaced.
