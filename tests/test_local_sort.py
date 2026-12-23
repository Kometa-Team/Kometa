"""Local sort aliases, compound keys, aggregates, and missing metadata."""

from unittest.mock import MagicMock

import pytest

import modules.builder  # noqa: F401 -- break circular imports
from modules.mediabrowser import MediaBrowserItem
from modules.silo import SiloItem
from modules.util import Failed
from tests.test_mediabrowser import _library as browser_library
from tests.test_silo import _library as silo_library


@pytest.fixture(params=["jellyfin", "emby", "silo"])
def catalog(request):
    kind = request.param
    library = silo_library(MagicMock()) if kind == "silo" else browser_library(MagicMock(), kind=kind)
    library.is_movie, library.is_show, library.type = False, True, "Show"
    library._country_names = lambda: {}

    def make(key, media_type="episode", series="Alpha", season=1, episode=1, **fields):
        if kind == "silo":
            data = {"content_id": key, "type": "series" if media_type == "show" else media_type, "title": key, "series_id": series, "series_title": series, "season_number": season, "episode_number": episode, "versions": [], **fields}
            return SiloItem(data, library)
        names = {"show": "Series", "season": "Season", "episode": "Episode", "movie": "Movie"}
        data = {
            "Id": key,
            "Type": names[media_type],
            "Name": key,
            "SeriesId": series,
            "SeasonId": f"{series}-{season}",
            "SeriesName": series,
            "ParentIndexNumber": season,
            "IndexNumber": season if media_type == "season" else episode,
            "MediaSources": [],
            **fields,
        }
        return MediaBrowserItem(data, library)

    library._item_detail = MagicMock(return_value={})
    library.reload = MagicMock(side_effect=lambda item, **kwargs: item)
    return kind, library, make


def search(library, items, sort, level="episode", limit=None, children=None):
    library.get_all = MagicMock(side_effect=lambda builder_level=None, **kwargs: (children or []) if builder_level == "episode" and level == "show" else items)
    definition = {"type": level, "all": {"title.regex": ".*"}, "sort_by": sort}
    if limit is not None:
        definition["limit"] = limit
    built = library.build_local_search(definition)
    return [item.ratingKey for item in library.fetchItems(built[2])]


@pytest.mark.parametrize("direction,expected", [("asc", ["a1", "a2", "a10", "b"]), ("desc", ["b", "a1", "a2", "a10"])])
def test_show_order_keeps_numeric_episode_order(catalog, direction, expected):
    _, library, make = catalog
    items = [make("a10", episode=10), make("b", series="Beta"), make("a2", episode=2), make("a1", episode=1)]
    assert search(library, items, f"show.{direction}") == expected


def test_seasons_sort_numerically_with_title_ties(catalog):
    _, library, make = catalog
    items = [make("ten", "season", season=10), make("two-b", "season", season=2), make("two-a", "season", season=2)]
    assert search(library, items, "season.asc", "season") == ["two-a", "two-b", "ten"]
    assert search(library, items, "season.desc", "season") == ["ten", "two-a", "two-b"]


@pytest.mark.parametrize("field", ["resolution", "progress", "viewed", "content_rating"])
@pytest.mark.parametrize("direction", ["asc", "desc"])
def test_scalar_aliases_and_missing_values(catalog, field, direction):
    kind, library, make = catalog
    if kind == "silo":
        low = {"versions": [{"video_tracks": [{"height": 720}]}], "sort_metrics": {"progress_ratio": 0.2, "viewed_at": "2025-01-01T00:00:00Z"}, "content_rating": "PG"}
        high = {"versions": [{"video_tracks": [{"height": 1080}]}], "sort_metrics": {"progress_ratio": 0.8, "viewed_at": "2026-01-01T00:00:00Z"}, "content_rating": "R"}
    else:
        low = {"MediaSources": [{"MediaStreams": [{"Type": "Video", "Height": 720}]}], "UserData": {"PlaybackPositionTicks": 200, "LastPlayedDate": "2025-01-01T00:00:00Z"}, "OfficialRating": "PG"}
        high = {"MediaSources": [{"MediaStreams": [{"Type": "Video", "Height": 1080}]}], "UserData": {"PlaybackPositionTicks": 800, "LastPlayedDate": "2026-01-01T00:00:00Z"}, "OfficialRating": "R"}
    items = [make("unknown"), make("high", **high), make("low", **low)]
    expected = ["low", "high"] if direction == "asc" else ["high", "low"]
    assert search(library, items, f"{field}.{direction}") == expected + ["unknown"]
    assert search(library, items, f"{field}.{direction}", limit=1) == expected[:1]


@pytest.mark.parametrize("field", ["episode_added", "episode_release"])
def test_latest_child_date_in_both_directions_and_scope(catalog, field):
    kind, library, make = catalog
    dates = [{"added_at": value, "air_date": value} if kind == "silo" else {"DateCreated": value, "PremiereDate": value} for value in ("2020-01-01", "2026-01-01", "2024-01-01", "2099-01-01")]
    shows = [make(key, "show") for key in ("alpha", "beta", "empty")]
    episodes = [make("a1", series="alpha", **dates[0]), make("a2", series="alpha", **dates[1]), make("b1", series="beta", **dates[2]), make("foreign", series="other", **dates[3])]
    assert search(library, shows, f"{field}.asc", "show", children=episodes) == ["beta", "alpha", "empty"]
    assert search(library, shows, f"{field}.desc", "show", limit=1, children=episodes) == ["alpha"]


def test_unplayed_counts_require_complete_known_state(catalog):
    kind, library, make = catalog

    def state(played):
        return {"user_state": {"played": played}} if kind == "silo" else {"UserData": {"Played": played}}

    shows = [make(key, "show") for key in ("two", "one", "empty", "unknown")]
    episodes = [
        make("t1", series="two", **state(False)),
        make("t2", series="two", **state(False)),
        make("o1", series="one", **state(False)),
        make("o2", series="one", **state(True)),
        make("u1", series="unknown", **state(False)),
        make("u2", series="unknown"),
    ]
    assert search(library, shows, "unplayed.asc", "show", children=episodes) == ["empty", "one", "two", "unknown"]
    assert search(library, shows, "unplayed.desc", "show", children=episodes) == ["two", "one", "empty", "unknown"]


def test_multiple_sort_keys_and_random_before_limit(catalog, monkeypatch):
    _, library, make = catalog
    items = [make("b", episode=1), make("c", episode=2), make("a", episode=1)]
    assert search(library, items, ["episode_number.asc", "title.desc"], limit=2) == ["b", "a"]
    monkeypatch.setattr("modules.local_sort.random.shuffle", lambda rows: rows.reverse())
    assert search(library, items, "random", limit=2) == ["a", "c"]


@pytest.mark.parametrize(
    "sort,level", [("season.asc", "show"), ("show.desc", "show"), ("unplayed.asc", "episode"), ("episode_added.desc", "episode"), ("random.asc", "episode"), ([], "episode"), (["random", "title.asc"], "episode"), ("album.asc", "episode")]
)
def test_invalid_sort_and_media_level_rejected_before_fetch(catalog, sort, level):
    _, library, _ = catalog
    library.get_all = MagicMock()
    with pytest.raises(Failed, match="sort_by"):
        library.build_local_search({"type": level, "all": {"title": "Example"}, "sort_by": sort})
    library.get_all.assert_not_called()


def test_episode_release_uses_own_date_at_episode_level(catalog):
    kind, library, make = catalog
    dates = [{"air_date": date} if kind == "silo" else {"PremiereDate": date} for date in ("2026-01-01", "2020-01-01")]
    assert search(library, [make("new", **dates[0]), make("old", **dates[1]), make("unknown")], "episode_release.desc") == ["new", "old", "unknown"]


def test_compound_show_keys_place_missing_episode_numbers_last(catalog):
    kind, library, make = catalog
    unknown = make("unknown")
    unknown.data.pop("episode_number" if kind == "silo" else "IndexNumber", None)
    assert search(library, [unknown, make("ten", episode=10), make("two", episode=2)], "show.desc") == ["two", "ten", "unknown"]


def test_child_dates_load_partial_details_once(catalog):
    kind, library, make = catalog
    show, episode = make("parent", "show"), make("child", series="parent")
    if kind == "silo":
        library.reload.side_effect = lambda item, **kwargs: item.apply({"air_date": "2025-01-01", "added_at": "2026-01-01"})
    else:
        library._item_detail.return_value = {"PremiereDate": "2025-01-01", "DateCreated": "2026-01-01"}
    assert search(library, [show], ["episode_release.desc", "episode_added.desc"], "show", children=[episode]) == ["parent"]
    assert library._item_detail.call_count + library.reload.call_count == 1


def test_silo_missing_sort_date_bypasses_partial_cache():
    from modules.silo import Silo

    library = silo_library(MagicMock())
    item = SiloItem({"content_id": "partial", "type": "episode", "versions": []}, library)
    library._search_details = {item.content_id: item}
    library.require = MagicMock()
    library.reload = Silo.reload.__get__(library)
    library._item_detail = MagicMock(return_value={"air_date": "2026-01-01"})
    assert library._local_sort_values(item, "release", load=True)
    library._item_detail.assert_called_once_with("partial", force=True)


@pytest.mark.parametrize("sort", ["typo.asc", "title.typo"])
def test_silo_invalid_sort_is_a_validation_error(sort):
    from modules.util import BuilderValidationError

    library = silo_library(MagicMock())
    with pytest.raises(BuilderValidationError):
        library.validate_collection_search({"sort_by": sort})
