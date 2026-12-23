"""Sorting for locally evaluated media server searches."""

import math
import random
from datetime import datetime, timezone

from modules.util import Failed

EXTRA_SORTS = {"season", "show", "viewed", "episode_added", "episode_release", "unplayed", "resolution", "progress", "content_rating"}
SORT_LEVELS = {
    "season": {"season"},
    "show": {"season", "episode"},
    "episode_added": {"show"},
    "episode_release": {"show", "season", "episode"},
    "unplayed": {"show"},
    "resolution": {"movie", "episode"},
    "progress": {"movie", "episode"},
}


def validate_sort(sort_by, fields, level, server_name):
    sorts = sort_by if isinstance(sort_by, list) else [sort_by]
    if not sorts:
        raise Failed(f"{server_name} Error: sort_by must not be empty")
    for sort in sorts:
        if sort == "random" and len(sorts) == 1:
            continue
        if not isinstance(sort, str):
            raise Failed(f"{server_name} Error: Unsupported sort_by: {sort}")
        field, _, direction = sort.rpartition(".")
        if field not in set(fields) | EXTRA_SORTS or direction not in ("asc", "desc"):
            raise Failed(f"{server_name} Error: Unsupported sort_by: {sort}")
        if field in SORT_LEVELS and level not in SORT_LEVELS[field]:
            raise Failed(f"{server_name} Error: sort_by {sort} is not supported at {level} level")


def sort_metadata(definition, progress_field):
    """Expose sort dependencies to the adapters' existing detail-load checks."""
    sort_by = definition.get("sort_by", "title.asc")
    sorts = sort_by if isinstance(sort_by, list) else [sort_by]
    dependencies = {"resolution": ["height"], "viewed": ["last_played"], "season": ["season_number"], "show": ["show_title", "season_number", "episode_number", "release"], "progress": [progress_field]}
    return [definition, *[{"sort_by": f"{name}.asc"} for sort in sorts for name in dependencies.get(sort.partition(".")[0], [sort.partition(".")[0]])]]


def sort_items(items, sort_by, field_types, values, children, unplayed, progress_field):
    """Sort before limiting; keep missing values last in either direction."""
    ordered = list(items)
    sorts = sort_by if isinstance(sort_by, list) else [sort_by]
    if sorts == ["random"]:
        random.shuffle(ordered)
        return ordered

    def first(item, field, load=False):
        found = values(item, field, load)
        return found[0] if found else None

    def number(value):
        try:
            result = float(value)
            return result if math.isfinite(result) else None
        except (ValueError, TypeError, OverflowError):
            return None

    def date(value):
        try:
            parsed = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
            return (parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)).timestamp()
        except (ValueError, TypeError, OverflowError, OSError):
            return None

    def normalized(item, field, load=False):
        value = first(item, field, load)
        if field_types.get(field) == "number":
            return number(value)
        if field_types.get(field) == "date":
            return date(value)
        return str(value).casefold() if value is not None else None

    def latest(item, field):
        episodes = [item] if item.type == "episode" else children(item)
        dates = [parsed for episode in episodes if (parsed := date(first(episode, field, True))) is not None]
        return max(dates) if dates else None

    def unplayed_count(item):
        states = [unplayed(episode) for episode in children(item)]
        return sum(sample[0] for sample in states) if all(sample and isinstance(sample[0], bool) for sample in states) else None

    # Expand compound keys so descending show order still keeps episodes in
    # ascending narrative order within each show.
    components = []
    for sort in sorts:
        field, _, direction = sort.rpartition(".")
        reverse = direction == "desc"
        if field == "show":
            components.extend([(lambda item: normalized(item, "show_title"), reverse), (lambda item: number(first(item, "season_number")), False)])
            components.extend([(lambda item: number(first(item, "episode_number")), False), (lambda item: date(first(item, "release")), False), (lambda item: normalized(item, "title"), False)])
        elif field == "season":
            components.extend([(lambda item: number(first(item, "season_number")), reverse), (lambda item: normalized(item, "title"), False)])
        elif field in ("episode_added", "episode_release"):
            components.append((lambda item, field="added" if field == "episode_added" else "release": latest(item, field), reverse))
        elif field == "unplayed":
            components.append((unplayed_count, reverse))
        else:
            field = {"viewed": "last_played", "resolution": "height", "progress": progress_field}.get(field, field)
            components.append((lambda item, field=field: normalized(item, field), reverse))
    for read, reverse in reversed(components):
        decorated = [(item, read(item)) for item in ordered]
        known = [(item, value) for item, value in decorated if value is not None]
        known.sort(key=lambda pair: pair[1], reverse=reverse)
        ordered = [item for item, _ in known] + [item for item, value in decorated if value is None]
    return ordered
