---
search:
  boost: 2
hide:
  - toc
---
# Overlays Guide

Kometa can apply overlays to movie, show, and season posters and to episode images on Plex, Jellyfin, Emby, and Silo.

This guide explains what Kometa does during an overlay run, and where the four servers differ. To set overlays up, see:

- [Overlay files](../../files/overlays.md) for writing your own overlays.
- [Default overlays](../../defaults/overlays/usage.md) for the ready-made ones.
- [Jellyfin and Emby overlays](../../config/jellyfin_overlays.md) and [Silo overlays](../../config/silo_overlays.md) for the details of those servers.

## How the servers differ

Kometa chooses overlays and draws them the same way on every server. The differences are in how it recognizes an item that already has overlays, and whether it notices that you changed a poster on the server.

| | Plex | Jellyfin and Emby | Silo |
| :--- | :--- | :--- | :--- |
| **How Kometa knows an item has overlays** | `Overlay` label | `Overlay` tag, or an original-poster backup | Original-poster backup only |
| **You change the poster on the server** | Not noticed until you remove the `Overlay` label | Noticed on the next overlay run | Noticed on the next overlay run |
| **The original-poster backup is lost** | Looks for a poster without overlays on Plex, then on TMDb | Uses a poster the server offers, then one from TMDb | Treats the item as new and uses the current poster, which may already have overlays |
| **Kometa can recognize its own overlaid image** | Yes | Yes, if the server returns the image unmodified | No, Silo removes the marker |

Noticing a changed poster requires Kometa's [cache](../../config/settings.md#cache), which is on by default.

## Before you start

### You don't need to remove overlays to change them

Edit your config and run Kometa. It adds, updates, and removes overlays to match. For example, if you use the default `network` and `streaming` overlays and decide against `streaming`, delete it from the config. The next run redraws those posters without it.

You don't need `remove_overlays` or `reapply_overlays` for this.

### Every run needs your complete set of overlays

Kometa makes each item match the overlays in the current run. An overlay that isn't part of the run is treated as one you no longer want, so you can't apply show overlays on Monday and episode overlays on Tuesday: each run would remove the other's work.

To control when overlays run, schedule them all together with [`schedule_overlays`](../../config/libraries.md#schedule-overlays).

### Limiting a run to some items

You can limit *which items* a run looks at with a [library schedule mode](../../config/schedule.md#library-schedule-modes), either in your config or with `--mode`. For example, this applies overlays only to movies and shows that are new since the last run:

```shell
python kometa.py --run --overlays-only --mode diff
```

This works on every server. In a limited run, Kometa adds, updates, and removes overlays only on the items in scope. For shows, that includes their seasons and episodes.

On Jellyfin, Emby, and Silo, `diff` notices new shows and new seasons, but not new episodes in a season it has already seen.

Overlays outside the scope aren't updated, so a ribbon such as "IMDb Top 250" can stay on a movie that has left the list. Schedule a regular `full` run to correct these. See [What a limited run changes](scheduling.md#what-a-limited-run-changes).

## What happens during an overlay run

```mermaid
%%{init: {"flowchart": {"wrappingWidth": 340}}}%%
flowchart TD
    start([Overlay run starts]) --> removeall{"Is remove_overlays<br/>set to true?"}
    removeall -->|No| match["<b>Step 1</b><br/>Work out which overlays<br/>each item gets"]
    removeall -->|Yes| none["No item gets overlays"]
    match --> find["<b>Step 2</b><br/>Find items that have overlays<br/>but no longer get any"]
    none --> find
    find --> restore["Restore their original posters"]
    restore --> more{"Any items left<br/>that get overlays?"}
    more -->|Yes| clean["<b>Step 3</b><br/>Choose the item's clean poster"]
    clean --> apply["<b>Step 4</b><br/>Draw and upload the overlays,<br/>if anything changed"]
    apply --> more
    more -->|No| done([Overlay run ends])
```

In a [limited run](#limiting-a-run-to-some-items), Kometa does this only for the items in scope.

### Step 1: work out which overlays each item gets

Kometa processes the overlays in your config in sequence, tracking which items meet the criteria for each.

This ends up with something like this:

```shell
|                     Overlay                      | Number |
| ================================================ | ====== |
| Overlay File (0) Oscars Best Picture             |   20   |
| Overlay File (0) Oscars Best Director            |   21   |
| Overlay File (0) Golden Globe Winner             |   30   |
| Overlay File (0) Golden Globe Best Director      |   17   |
| Overlay File (0) BAFTA Winners                   |   14   |
| Overlay File (0) Cannes Winners                  |   6    |
| Overlay File (0) Berlinale Winners               |   0    |
| Overlay File (0) Venice Winners                  |   3    |
| Overlay File (0) Sundance Winners                |   3    |
| Overlay File (0) Emmys Winner                    |   0    |
| Overlay File (0) Critics Choice Winners          |   9    |
| Overlay File (0) Spirit Winners                  |   8    |
| Overlay File (0) Cesar Winners                   |   1    |
| Overlay File (0) IMDb Top 250                    |  117   |
| Overlay File (0) Letterboxd Top 250              |   67   |
| Overlay File (0) Rotten Tomatoes Verified Hot    |   47   |
| Overlay File (0) Rotten Tomatoes Certified Fresh |  450   |
| Overlay File (0) Metacritic Must See             |  152   |
| Overlay File (0) Commonsense Selection           |   52   |
| Overlay File (0) Razzies Winner                  |   0    |
```

That's a single overlay [the default `ribbon`], just for illustration.

Let's discuss the numbers.

This library contains 806 items:

```shell
| Loading All Movies from Library: Movies
| Loaded 806 Movies
```

but you will note that those values in the table sum to 1017.

This is because a couple hundred items qualify for more than one ribbon; for example there are surely movies that meet all these:

```
| Overlay File (0) Oscars Best Picture             |   20   |
| Overlay File (0) Golden Globe Winner             |   30   |
| Overlay File (0) IMDb Top 250                    |  117   |
| Overlay File (0) Letterboxd Top 250              |   67   |
| Overlay File (0) Rotten Tomatoes Certified Fresh |  450   |
| Overlay File (0) Metacritic Must See             |  152   |
```

These are weighted, and only one will end up being applied.

When several overlays belong to the same group, such as these ribbons, their weights decide which one is used.

### Step 2: remove overlays that no longer apply

Kometa finds every item that has overlays, using the label, tag, or backup listed in [How the servers differ](#how-the-servers-differ). If an item no longer gets any overlays, Kometa restores its poster from the first of these that exists:

1. The poster in your [asset directory](assets.md)
2. The original-poster backup
3. A poster that the server offers, or one from TMDb

After the upload succeeds, Kometa removes the label or tag and deletes the backup. If the upload fails, it keeps them and tries again on the next run.

### Step 3: choose the clean poster

Overlays must be drawn on a poster that doesn't already have any. This is where the servers differ most, so there are two flowcharts.

A poster in your asset directory always comes first, on every server. Kometa then deletes any backup it had for that item. On Silo, where the backup is what marks the item, it saves a copy of the asset as the backup instead.

#### Plex

```mermaid
%%{init: {"flowchart": {"wrappingWidth": 340}}}%%
flowchart TD
    start([Item gets overlays]) --> asset{"Is there a poster in<br/>the asset directory?"}
    asset -->|Yes| useasset(["Use the asset"])
    asset -->|No| marked{"Does the item have<br/>the Overlay label?"}
    marked -->|No| current["Download the<br/>current poster"]
    marked -->|Yes| backup{"Is there an<br/>original-poster backup?"}
    backup -->|Yes| usebackup(["Use the backup"])
    backup -->|No| search["Look for a poster without overlays<br/>on Plex, then on TMDb"]
    current --> check{"Did Kometa already<br/>put overlays on it?"}
    search --> check
    check -->|Yes| allowed{"Is replace_overlaid_posters<br/>set?"}
    allowed -->|No| error(["Log an error<br/>and skip the item"])
    allowed -->|Yes| kept{"Is there an<br/>original-poster backup?"}
    kept -->|Yes| usebackup
    kept -->|No| replace{"Does the source you set<br/>have a clean poster?"}
    replace -->|No| error
    replace -->|Yes| save
    check -->|No| save["Save it as the backup"]
    save --> usebackup
```

While the item has the label and a backup, Kometa doesn't check whether its poster changed in Plex. To use a different poster, see [Change the poster on an item that has overlays](#change-the-poster-on-an-item-that-has-overlays).

#### Jellyfin, Emby, and Silo

```mermaid
%%{init: {"flowchart": {"wrappingWidth": 340}}}%%
flowchart TD
    start([Item gets overlays]) --> asset{"Is there a poster in<br/>the asset directory?"}
    asset -->|Yes| useasset(["Use the asset"])
    asset -->|No| marked{"Is the item marked<br/>as having overlays?"}
    marked -->|No| current["Download the server's<br/>current poster"]
    marked -->|Yes| backup{"Is there an<br/>original-poster backup?"}
    backup -->|"No (Jellyfin and Emby)"| search["Look for a poster the server<br/>offers, then on TMDb"]
    search --> check
    backup -->|Yes| changed{"Has the server's poster changed<br/>since Kometa uploaded its own?"}
    changed -->|No| usebackup(["Use the backup"])
    changed -->|Yes| current
    current --> check{"Does the image carry<br/>Kometa's overlay marker?"}
    check -->|"Yes (Jellyfin and Emby)"| allowed{"Is replace_overlaid_posters<br/>set?"}
    allowed -->|No| error(["Log an error<br/>and skip the item"])
    allowed -->|Yes| kept{"Is there an<br/>original-poster backup?"}
    kept -->|Yes| usebackup
    kept -->|No| replace{"Does the source you set<br/>have a clean poster?"}
    replace -->|No| error
    replace -->|Yes| save
    check -->|No| save["Save it as the backup"]
    save --> usebackup
```

Silo removes Kometa's marker from the images it serves, so that check can't stop Kometa from drawing overlays on top of overlays. On Silo, the backups are the only protection.

#### Where the backups are

```text
config/overlays/<library name> Original Posters/
```

The library name is the one in your Kometa config. Each file is named after the item's ID on the server.

???+ warning "Keep the backups"

    Once Kometa uploads a poster with overlays, the backup is its only record of the original. Don't edit, rename, or delete these files. If you move Kometa, move this folder and the cache file along with your config.

    The IDs can change if you rebuild a library on the server, and the folder changes if you rename the library in your config. Kometa can't match the old backups in either case. Before doing either, run once with [`remove_overlays: true`](../../config/libraries.md#remove-overlays).

### Step 4: draw and upload the overlays

```mermaid
%%{init: {"flowchart": {"wrappingWidth": 340}}}%%
flowchart TD
    start([Clean poster chosen]) --> needed{"Has anything changed,<br/>or is reapply_overlays on?"}
    needed -->|No| skip(["Log 'Overlay Update Not Needed'"])
    needed -->|Yes| draw["Draw the overlays on a copy<br/>of the clean poster"]
    draw --> upload["Upload it to the server"]
    upload --> server{"Which server?"}
    server -->|Plex| label["Add the Overlay label"]
    server -->|"Jellyfin or Emby"| tag["Add the Overlay tag"]
    server -->|Silo| nothing["Add nothing: the backup<br/>marks the item"]
    label --> cache["Record what was applied<br/>in Kometa's cache"]
    tag --> cache
    nothing --> cache
    cache --> done([Next item])
```

Kometa redraws an item when:

- It isn't marked as having overlays yet.
- An overlay was added, removed, or edited, or its image file was updated.
- The text an overlay shows has changed, such as a rating.
- Its clean poster changed.
- [`reapply_overlays`](../../config/libraries.md#reapply-overlays) is `true`.

The clean poster is resized to 1000 × 1500, or 1920 × 1080 for episodes, and the overlays are drawn on top. The [file type](../../config/settings.md#overlay-filetype) and [quality](../../config/settings.md#overlay-quality) come from your settings. Kometa also puts a hidden marker (an EXIF tag) in the image so it can recognize its own work later.

On Plex, the label looks like this:

![Overlay label on an item in Plex](../../assets/images/overlay_label.png)

The cache is what lets Kometa skip unchanged items. Without it, every item is redrawn and uploaded on every run.

???+ warning "Avoid unnecessary uploads"

    Plex keeps every image uploaded to it, so repeatedly reapplying overlays takes up more and more disk space. Leave `reapply_overlays` off, and see [ImageMaid](../scripts/imagemaid.md) for cleaning up old images.

## Check the log

If Kometa applied overlays to an item, you'll see:

```
           | Some Cool Movie
[INFO]     |   Overlays Applied: Overlay File (0) 1080P, Overlay File (5) WEB
```

If nothing changed since the last run, you'll see:

```
           | Some Cool Movie
[INFO]     |   Overlay Update Not Needed (Current Overlays: Overlay File (0) 1080P, Overlay File (5) WEB)
```

## Common problems

### An item doesn't get the overlay you expected

It usually doesn't meet the overlay's criteria. Some default overlays look for details in the file name and expect TRaSH naming, so check that first.

On Jellyfin, Emby, and Silo, the overlay may also depend on something that the server doesn't store. See what each one supports: [Jellyfin and Emby](../../config/jellyfin_filtering.md), [Silo](../../config/silo_filtering.md).

### This item's poster already has an Overlay

```
| Overlay Error: This item's poster already has an Overlay. Choose a poster without overlays for it, or set the library attribute 'replace_overlaid_posters' to 'server' or 'tmdb'.
```

The poster Kometa downloaded as the clean one already has Kometa's overlays on it. On Plex, this is often a season with no poster of its own, because Plex supplies the show's poster instead.

To have Kometa fix this itself, set [`replace_overlaid_posters`](../../config/libraries.md#replace-overlaid-posters) on the library. For items with this problem, Kometa then uses the original-poster backup if it has one. Otherwise, it gets a new poster from TMDb (`tmdb`) or your media server (`server`):

```yaml
libraries:
  TV Shows:
    replace_overlaid_posters: tmdb
```

Or choose a poster without overlays for that item on your server, then run Kometa again.

If the setting is on and you still see this error, there was no backup, and the source had no poster without overlays for that item.

### No poster found

```
| Overlay Error: No poster found
```

The server has no image for that item. Add one on the server or in your asset directory.

### Cannot read poster image

```
| Overlay Error: Cannot read poster image '/config/overlays/TV Shows Original Posters/18482.jpg': unsupported image format or corrupt file. Check the poster source and replace this file with a valid original poster before rerunning overlays.
```

The image Kometa downloaded isn't a usable image file. Replace the file named in the message with a good poster, or choose another poster on the server. If this happens to many items, check your disk for problems.

## How do I...

### Change the poster on an item that has overlays

**On any server**, the simplest way is to use an [asset directory](assets.md):

1. Put the new image in the item's asset folder.
2. Run Kometa. It draws the overlays on the new image and uploads it.

**On Jellyfin, Emby, or Silo**, you can also change the poster on the server and run Kometa. It saves the new poster as the original and draws the overlays on it. This works only if the item has no asset poster and Kometa's cache is on.

**On Plex**, you can also change the poster in Plex, but you must remove the `Overlay` label from the item before running Kometa. With Plex Pass, you can remove the label from movies and shows in Plex. For seasons and episodes, use Kometa:

??? "Removing the Overlay label from seasons (Click to Expand)"

    ```yaml
    collections:
      Remove Overlay Labels:
        build_collection: false
        builder_level: season
        item_label.remove: Overlay
        library_search:
          all:
            season_label: Overlay
            title:  NAME OF SHOW HERE
    ```

??? "Removing the Overlay label from episodes (Click to Expand)"

    ```yaml
    collections:
      Remove Overlay Labels:
        build_collection: false
        builder_level: episode
        item_label.remove: Overlay
        library_search:
          all:
            episode_label: Overlay
            title:  NAME OF SHOW HERE
    ```

### Remove all overlays

Set [`remove_overlays: true`](../../config/libraries.md#remove-overlays) on the library and run Kometa. Keep the backups until it finishes. Set it back to `false` when you want overlays again.

Deleting `overlay_files` from the library isn't enough, because Kometa then skips overlays altogether and leaves the posters as they are.

### Start again from new posters

[`reset_overlays`](../../config/libraries.md#reset-overlays) replaces the backups with new posters and draws the overlays on those. Set it to `tmdb` to use TMDb's posters, or to `server` to use the first poster your media server offers for each item.

Items with a poster in your asset directory aren't reset, because the asset is always used.

Remove the setting after one run, or every run will reset the posters and redraw the overlays.
