import contextlib
from types import SimpleNamespace
from unittest.mock import MagicMock
from urllib.parse import urlparse
from xml.etree import ElementTree

import pytest
from plexapi.exceptions import NotFound
from plexapi.server import PlexServer

import modules.builder as builder_module  # pre-import breaks the plex/meta circular import
from modules.library import Library
from modules.plex import Plex
from modules.util import Failed
from tests.conftest import FakeLogger
from tests.factories import make_builder, make_plex


def test_schedule_scope_includes_seasons_and_episodes_of_selected_show():
    library = SimpleNamespace(scheduled_item_keys={10})

    assert Library.is_scheduled_item(library, SimpleNamespace(ratingKey=10))
    assert Library.is_scheduled_item(library, SimpleNamespace(ratingKey=11, parentRatingKey=10))
    assert Library.is_scheduled_item(library, SimpleNamespace(ratingKey=12, parentRatingKey=11, grandparentRatingKey=10))
    assert not Library.is_scheduled_item(library, SimpleNamespace(ratingKey=20, parentRatingKey=21, grandparentRatingKey=22))


def test_scoped_library_all_episodes_loads_only_selected_show_episodes(monkeypatch):
    monkeypatch.setitem(Plex.get_rating_keys.__globals__, "logger", SimpleNamespace(info=lambda *_: None))
    selected_show = type("Show", (), {"ratingKey": 10})()
    monkeypatch.setitem(Plex.get_rating_keys.__globals__, "Show", type(selected_show))
    episodes = [SimpleNamespace(ratingKey=101), SimpleNamespace(ratingKey=102)]
    library = SimpleNamespace(
        has_schedule_scope=True,
        is_show=True,
        get_all=lambda target_keys=None: [selected_show],
        cached_item_subitems=lambda item, method_name: episodes if item is selected_show and method_name == "episodes" else [],
        remember_unscheduled_items=lambda items: None,
    )

    assert Plex.get_rating_keys(library, "library_all", "episode") == [(101, "ratingKey"), (102, "ratingKey")]


def test_library_all_with_nothing_in_schedule_scope_returns_empty(monkeypatch):
    # #3982: an empty scope (diff with nothing new) is expected, so it must not surface as a Plex error
    monkeypatch.setitem(Plex.get_rating_keys.__globals__, "logger", SimpleNamespace(info=lambda *_: None))
    library = SimpleNamespace(has_schedule_scope=True, schedule_mode="diff", is_show=False, get_all=lambda **_: [])

    assert Plex.get_rating_keys(library, "library_all", "movie") == []


def test_library_all_on_an_empty_unscoped_library_still_fails(monkeypatch):
    monkeypatch.setitem(Plex.get_rating_keys.__globals__, "logger", SimpleNamespace(info=lambda *_: None))
    library = SimpleNamespace(has_schedule_scope=False, is_show=False, get_all=lambda **_: [])

    with pytest.raises(Failed, match="No Items found in Plex"):
        Plex.get_rating_keys(library, "library_all", "movie")


def test_index_schedule_uses_sort_title():
    library = SimpleNamespace(schedule_mode="index(b)")
    items = [
        SimpleNamespace(ratingKey=1, title="The Boys", titleSort="Boys"),
        SimpleNamespace(ratingKey=2, title="Better Call Saul"),
        SimpleNamespace(ratingKey=3, title="The Last of Us", titleSort="Last of Us"),
    ]

    assert Library._schedule_item_keys(library, items) == {1, 2}


def test_refresh_maps_all_items_but_returns_only_current_scope():
    items = [SimpleNamespace(ratingKey=10), SimpleNamespace(ratingKey=20)]
    calls = []
    library = SimpleNamespace(
        has_schedule_scope=True,
        scheduled_item_keys={10},
        unscheduled_item_keys={201},
        is_music=False,
        get_all=lambda **kwargs: calls.append(kwargs) or items,
        map_guids=lambda mapped: calls.append(mapped),
    )

    assert Library.refresh_item_cache_and_mappings(library) == [items[0]]
    assert calls == [{"load": True, "ignore_schedule_scope": True}, items]
    assert set(library.cached_items) == {10, 20}
    assert library.unscheduled_item_keys == set()


def _diff_library(**overrides):
    attrs = {"schedule_mode": "diff", "is_show": False, "is_music": False, "remove_overlays": False, "cached_item_subitems": lambda item, method_name: []}
    attrs.update(overrides)
    return SimpleNamespace(**attrs)


def test_diff_target_keys_lists_new_movies():
    items = [SimpleNamespace(ratingKey=1), SimpleNamespace(ratingKey=2)]

    assert Library.diff_target_keys(_diff_library(), items) == {1, 2}


def test_diff_target_keys_is_empty_when_nothing_is_new():
    assert Library.diff_target_keys(_diff_library(), []) == set()


def test_diff_target_keys_expands_shows_to_seasons_and_episodes():
    show = SimpleNamespace(ratingKey=10)
    subitems = {"seasons": [SimpleNamespace(ratingKey=11)], "episodes": [SimpleNamespace(ratingKey=111), SimpleNamespace(ratingKey=112)]}
    library = _diff_library(is_show=True, cached_item_subitems=lambda item, method_name: subitems[method_name] if item is show else [])

    assert Library.diff_target_keys(library, [show]) == {10, 11, 111, 112}


def test_diff_target_keys_limits_added_and_index_runs_to_the_items_in_scope():
    items = [SimpleNamespace(ratingKey=1), SimpleNamespace(ratingKey=2)]

    for mode in ("added(12h)", "index(A-F)", "items(tmdb:603)"):
        assert Library.diff_target_keys(_diff_library(schedule_mode=mode), items) == {1, 2}
    assert Library.diff_target_keys(_diff_library(schedule_mode="added(12h)"), []) == set()


def test_diff_target_keys_expands_shows_in_added_runs():
    show = SimpleNamespace(ratingKey=10)
    subitems = {"seasons": [SimpleNamespace(ratingKey=11)], "episodes": [SimpleNamespace(ratingKey=111)]}
    library = _diff_library(schedule_mode="added(12h)", is_show=True, cached_item_subitems=lambda item, method_name: subitems[method_name] if item is show else [])

    assert Library.diff_target_keys(library, [show]) == {10, 11, 111}


def test_diff_target_keys_limits_added_and_index_runs_only_on_plex():
    items = [SimpleNamespace(ratingKey=1), SimpleNamespace(ratingKey=2)]
    jellyfin = SimpleNamespace(type_name="jellyfin")

    assert Library.diff_target_keys(_diff_library(schedule_mode="added(12h)", server=SimpleNamespace(type_name="plex")), items) == {1, 2}
    assert Library.diff_target_keys(_diff_library(schedule_mode="added(12h)", server=jellyfin), items) is None
    assert Library.diff_target_keys(_diff_library(schedule_mode="diff", server=jellyfin), items) == {1, 2}


def test_diff_target_keys_gathers_library_wide_for_full_music_remove_overlays_or_when_too_large(monkeypatch):
    items = [SimpleNamespace(ratingKey=1), SimpleNamespace(ratingKey=2)]

    assert Library.diff_target_keys(_diff_library(schedule_mode="full"), items) is None
    assert Library.diff_target_keys(_diff_library(is_music=True), items) is None
    assert Library.diff_target_keys(_diff_library(remove_overlays=True), items) is None
    monkeypatch.setitem(Library.diff_target_keys.__globals__, "DIFF_TARGET_KEY_LIMIT", 1)
    assert Library.diff_target_keys(_diff_library(), items) is None


LIBRARY_XML = {
    1: '<Video type="movie" title="Movie 1"/>',
    2: '<Video type="movie" title="Movie 2"/>',
    3: '<Video type="movie" title="Movie 3"/>',
    10: '<Directory type="show" childCount="1" title="Show 10"/>',
    20: '<Directory type="show" childCount="1" title="Show 20"/>',
    101: '<Video type="episode" title="Episode 101" index="1" parentIndex="1" parentRatingKey="11" grandparentRatingKey="10" grandparentTitle="Show 10" grandparentKey="/library/metadata/10"/>',
    201: '<Video type="episode" title="Episode 201" index="1" parentIndex="1" parentRatingKey="21" grandparentRatingKey="20" grandparentTitle="Show 20" grandparentKey="/library/metadata/20"/>',
    202: '<Video type="episode" title="Episode 202" index="2" parentIndex="1" parentRatingKey="21" grandparentRatingKey="20" grandparentTitle="Show 20" grandparentKey="/library/metadata/20"/>',
    # Plex leaves the season out when the show hides its seasons.
    209: '<Video type="episode" title="Episode 209" index="9" parentIndex="1" skipParent="1" grandparentRatingKey="20" grandparentTitle="Show 20" grandparentKey="/library/metadata/20"/>',
    # A search result without its show. This episode was deleted since, so loading it fails.
    203: '<Video type="episode" title="Episode 203" index="3" parentIndex="1" parentRatingKey="21" grandparentTitle="Show 20"/>',
    30: '<Directory type="artist" title="Artist 30"/>',
    40: '<Directory type="artist" title="Artist 40"/>',
    301: '<Track type="track" title="Track 301" index="1" parentRatingKey="31" grandparentRatingKey="30"/>',
    401: '<Track type="track" title="Track 401" index="1" parentRatingKey="41" grandparentRatingKey="40"/>',
}


@pytest.fixture
def scoped_plex(monkeypatch):
    """Real plexapi objects on a server that records every request, including the ones plexapi sends by itself."""
    logger = FakeLogger()
    monkeypatch.setattr(builder_module, "logger", logger)
    server = PlexServer.__new__(PlexServer)
    server.machineIdentifier = "machine-1"
    server._server = server
    requests = []

    def element(key):
        item = ElementTree.fromstring(LIBRARY_XML[key])
        item.set("ratingKey", str(key))
        item.set("key", f"/library/metadata/{key}")
        return item

    def query(path, *args, **kwargs):
        requests.append(urlparse(path).path)
        key, *children = urlparse(path).path.removeprefix("/library/metadata/").split("/")
        keys = [int(k) for k in key.split(",") if k != "203"]
        if not keys:
            raise NotFound(f"(404) not_found; {path}")
        container = ElementTree.Element("MediaContainer")
        container.extend([element(child) for child in LIBRARY_XML if element(child).get("grandparentRatingKey") == key] if children else [element(k) for k in keys])
        return container

    server.query = query

    def listed(keys):
        container = ElementTree.Element("MediaContainer")
        container.extend([element(key) for key in keys])
        return server.findItems(container, initpath="/library/sections/1/all")

    def build(top_level, scope, found=(), schedule_mode="added(1d)", **attrs):
        library = make_plex(PlexServer=server, schedule_mode=schedule_mode, scheduled_item_keys=scope, unscheduled_item_keys=set(), is_music=False, movie_map={}, show_map={}, imdb_map={}, **attrs)
        library.cached_items = {item.ratingKey: (item, False) for item in listed(top_level)}
        library.Plex.key = "1"
        library.Plex.fetchItems = lambda uri: listed(found)
        library.get_all = lambda **kwargs: listed(found)
        library.requests = requests
        return library

    build.logger = logger
    return build


def _scoped_builder(library, level, **attrs):
    config = SimpleNamespace(Cache=MagicMock(), get_service_lock=lambda key: contextlib.nullcontext())
    config.Cache.query_list_cache.return_value = (None, None)
    config.Cache.update_list_cache.return_value = 7
    builder = make_builder(library=library, libraries=[library], builder_level=level, parts_collection=level in ("season", "episode", "album", "track"), config=config, **attrs)
    builder.details["cache_builders"] = 1
    return builder


def _found(builder):
    return [item.ratingKey for item in builder.found_items]


def _loaded(library):
    """Rating keys of the items that were requested, one by one or in a batch."""
    return {int(key) for path in library.requests if path.count("/") == 3 for key in path.rsplit("/", 1)[1].split(",")}


@pytest.mark.parametrize(
    "method, level, found, top_level, in_scope",
    [("library_search", "episode", [201, 101, 202], [10, 20], 101), ("library_all", "track", [401, 301], [30, 40], 301)],
)
def test_scoped_search_loads_only_children_in_scope(scoped_plex, method, level, found, top_level, in_scope):
    library = scoped_plex(top_level, {top_level[0]}, found=found)
    builder = _scoped_builder(library, level)

    ids = builder.gather_ids(method, (None, "Search", "?type=4") if method == "library_search" else level)
    # A limited run saves nothing, so a later full run can't reuse a partial list.
    builder.config.Cache.update_list_ids.assert_not_called()
    builder.filter_and_save_items(ids)

    assert _found(builder) == [in_scope]
    if level == "episode":
        assert "3 Episodes Expanded from 3 IDs" in scoped_plex.logger.info_messages
        assert "1 Unique Episode Kept" in scoped_plex.logger.info_messages
    assert _loaded(library) == {in_scope}


def test_scoped_run_loads_children_whose_parent_is_unknown(scoped_plex):
    library = scoped_plex([10, 20], {10}, found=[101, 209])
    builder = _scoped_builder(library, "episode")

    ids = builder.gather_ids("library_search", (None, "Search", "?type=4"))
    assert library.requests == []
    # 201 comes from a cached list, so no search has returned its parent.
    builder.filter_and_save_items(ids + [(201, "ratingKey")])

    assert _found(builder) == [101]
    assert _loaded(library) == {101, 209, 201}


@pytest.mark.parametrize("attrs, expected", [({}, [101]), ({"playlist": True}, [101, 201])])
def test_a_deleted_search_result_without_a_show_only_skips_itself(scoped_plex, attrs, expected):
    library = scoped_plex([10, 20], {10}, found=[101, 203, 201])
    builder = _scoped_builder(library, "episode", **attrs)

    ids = builder.gather_ids("library_search", (None, "Search", "?type=4"))
    assert library.requests == []
    builder.filter_and_save_items(ids)

    assert _found(builder) == expected
    assert "Plex Error: Item 203 not found" in scoped_plex.logger.error_messages
    assert library.unscheduled_item_keys == (set() if attrs else {201})


@pytest.mark.parametrize("method, value", [("library_search", (None, "Search", "?type=4")), ("library_all", "episode")])
def test_a_later_list_corrects_an_item_that_was_out_of_scope(scoped_plex, monkeypatch, method, value):
    library = scoped_plex([10, 20], {10}, found=[101, 201], is_show=True)
    builder = _scoped_builder(library, "episode")
    builder.gather_ids("library_search", (None, "Search", "?type=4"))
    assert library.unscheduled_item_keys == {201}

    # The episode was matched to another show during the run.
    monkeypatch.setitem(LIBRARY_XML, 201, LIBRARY_XML[201].replace('"20"', '"10"'))
    library.get_all = lambda **kwargs: [library.cached_items[10][0]]
    builder.filter_and_save_items(builder.gather_ids(method, value))

    assert _found(builder) == [101, 201]


@pytest.mark.parametrize("scope, expected", [({2}, [2]), (set(), [])])
@pytest.mark.parametrize("id_type", ["ratingKey", "tmdb", "imdb"])
def test_scoped_collection_loads_only_movies_in_scope(scoped_plex, id_type, scope, expected):
    library = scoped_plex([1, 2, 3], scope)
    library.movie_map = {101: [1], 102: [2], 103: [3]}
    library.imdb_map = {"tt1": [1], "tt2": [2], "tt3": [3]}
    builder = _scoped_builder(library, "movie")
    ids = {"ratingKey": [3, 2, 1], "tmdb": [103, 102, 999, 101], "imdb": ["tt3", "tt2", "tt1"]}[id_type]

    builder.filter_and_save_items([(value, id_type) for value in ids])

    assert _found(builder) == expected
    assert builder.missing_movies == ([999] if id_type == "tmdb" else [])
    assert _loaded(library) == set(expected)


def test_scoped_episode_collection_skips_episodes_of_shows_out_of_scope(scoped_plex):
    library = scoped_plex([10, 20], {10}, is_show=True)
    library.show_map = {1010: [10], 1020: [20]}
    builder = _scoped_builder(library, "episode")

    builder.filter_and_save_items([(1020, "tvdb"), (1010, "tvdb"), (1030, "tvdb")])

    assert _found(builder) == [101]
    assert builder.missing_shows == [1030]
    assert "4 Episodes Expanded from 3 IDs" in scoped_plex.logger.info_messages
    assert _loaded(library) == {10, 20, 101, 209}


@pytest.mark.parametrize("attrs, mode", [({"playlist": True}, "added(1d)"), ({}, "full")])
def test_playlists_and_full_runs_load_every_item(scoped_plex, attrs, mode):
    library = scoped_plex([1, 2, 3], {2}, found=[201, 101], schedule_mode=mode)
    builder = _scoped_builder(library, "item", **attrs)

    ids = builder.gather_ids("library_search", (None, "Search", "?type=4"))
    builder.filter_and_save_items([(3, "ratingKey"), (1, "ratingKey"), *ids])

    assert _found(builder) == [3, 1, 201, 101]
    assert _loaded(library) == {3, 1, 201, 101}
    assert library.unscheduled_item_keys == set()


def test_scoped_value_filters_look_up_only_items_in_scope(scoped_plex):
    library = scoped_plex([1, 2, 3], {2})
    builder = _scoped_builder(library, "movie", value_filters=[("mdb_tomatoes_rating", "gte", 6.0)], check_filters=MagicMock(return_value=True))
    builder._prefetch_mdblist_value_filters = MagicMock()
    builder.check_value_filter = MagicMock(return_value=True)

    builder.filter_and_save_items([(1, "ratingKey"), (2, "ratingKey"), (3, "ratingKey")])

    assert _found(builder) == [2]
    builder._prefetch_mdblist_value_filters.assert_called_once_with(builder.found_items)
    builder.check_filters.assert_called_once_with(builder.found_items[0], "2/3")
