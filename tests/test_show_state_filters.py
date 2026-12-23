"""Show flags retain aggregate versus per-episode semantics on native servers."""

from datetime import datetime
from unittest.mock import MagicMock

import pytest

import modules.builder  # noqa: F401 -- break circular imports
from modules.local_search import SHOW_BOOLEAN_FIELDS
from modules.mediabrowser import MediaBrowserItem
from modules.silo import SiloItem
from modules.util import Failed
from tests.test_mediabrowser import _library as browser_library
from tests.test_silo import _library as silo_library


@pytest.fixture(params=["jellyfin", "emby", "silo"])
def catalog(request):
    kind = request.param
    library = silo_library(MagicMock(), is_movie=False, is_show=True, type="Show") if kind == "silo" else browser_library(MagicMock(), kind=kind, is_movie=False, is_show=True, type="Show")
    library.is_movie, library.is_show, library.type = False, True, "Show"
    library._country_names = lambda: {}

    def make(key, parent=None, played=None, progress=None, unmatched=None, season=1):
        if kind == "silo":
            data = {"content_id": key, "type": "episode" if parent else "series", "title": key, "versions": []}
            if parent:
                data.update(series_id=parent, season_number=season)
            if played is not None:
                data["user_state"] = {"played": played}
            if progress is not None:
                data["user_data"] = {"is_in_progress": progress}
            if unmatched is not None:
                data["status"] = "unmatched" if unmatched else "matched"
            return SiloItem(data, library)
        data = {"Id": key, "Type": "Episode" if parent else "Series", "Name": key, "MediaSources": []}
        if parent:
            data.update(SeriesId=parent, SeasonId=f"{parent}-{season}")
        if played is not None:
            data["UserData"] = {"Played": played}
        if progress is not None:
            data.setdefault("UserData", {}).update(Played=False, PlaybackPositionTicks=100 if progress else 0)
        if unmatched is not None:
            data["ProviderIds"] = {} if unmatched else {"Tvdb": "123"}
        return MediaBrowserItem(data, library)

    shows = [make(key, unmatched=key == "mixed") for key in ("mixed", "watched", "unknown", "empty")]
    episodes = [
        make("m1", "mixed", played=True, unmatched=False),
        make("m2", "mixed", played=False, progress=True, unmatched=True, season=2),
        make("w1", "watched", played=True, unmatched=False),
        make("u1", "unknown", played=True, unmatched=False),
        make("u2", "unknown"),
        make("foreign", "different-show", played=False, progress=True, unmatched=True),
    ]
    # An explicitly played episode with zero position is not in progress.
    for episode in (episodes[0], episodes[2], episodes[3]):
        if kind == "silo":
            episode.data["user_data"] = {"is_in_progress": False}
        else:
            episode.data["UserData"]["PlaybackPositionTicks"] = 0
    library.get_all = MagicMock(side_effect=lambda builder_level=None, **kwargs: episodes if builder_level == "episode" else shows)
    library._item_detail = MagicMock(return_value={})
    library.reload = MagicMock(side_effect=lambda item, **kwargs: item)
    return kind, library, shows, episodes


def select(library, field, expected):
    built = library.build_local_search({"all": {field: expected}, "sort_by": "title.asc"})
    return [item.ratingKey for item in library.fetchItems(built[2])]


def test_aggregate_and_existential_unplayed_differ(catalog):
    _, library, _, _ = catalog
    assert select(library, "unplayed_episodes", True) == ["mixed"]
    assert select(library, "unplayed_episodes", False) == ["empty", "watched"]
    assert select(library, "episode_unplayed", True) == ["mixed"]
    assert select(library, "episode_unplayed", False) == ["mixed", "unknown", "watched"]
    assert sum(call.kwargs.get("builder_level") == "episode" for call in library.get_all.call_args_list) == 1


@pytest.mark.parametrize("field", ["episode_progress", "episode_unmatched"])
def test_episode_flags_match_each_boolean_without_inventing_unknown_state(catalog, field):
    _, library, _, _ = catalog
    assert select(library, field, True) == ["mixed"]
    assert select(library, field, False) == ["mixed", "unknown", "watched"]
    # Each episode is refreshed once across repeated selectors.
    select(library, field, True)
    assert library._item_detail.call_count + library.reload.call_count == 5


def test_show_unmatched_uses_show_metadata(catalog):
    _, library, _, _ = catalog
    assert select(library, "show_unmatched", True) == ["mixed"]
    assert select(library, "show_unmatched", False) == ["empty", "unknown", "watched"]
    assert not any(call.kwargs.get("builder_level") == "episode" for call in library.get_all.call_args_list)


@pytest.mark.parametrize("field", sorted(SHOW_BOOLEAN_FIELDS))
def test_collection_filters_and_validation(catalog, field):
    _, library, shows, _ = catalog
    assert library.check_filters(shows[0], [(field, True)], datetime.now())
    assert not library.check_filters(shows[1], [(field, True)], datetime.now())
    with pytest.raises(Failed, match="boolean"):
        library.build_local_search({"all": {field: "true"}})


def test_nested_groups_and_limit_run_after_episode_matching(catalog):
    _, library, _, _ = catalog
    built = library.build_local_search({"all": {"episode_unplayed": False, "any": {"episode_progress": True, "show_unmatched": True}}, "sort_by": "title.asc", "limit": 1})
    assert [item.ratingKey for item in library.fetchItems(built[2])] == ["mixed"]


def test_episode_scope_inspects_only_selected_episode(catalog):
    _, library, _, _ = catalog
    built = library.build_local_search({"type": "episode", "all": {"episode_unplayed": False}, "sort_by": "title.asc"})
    assert [item.ratingKey for item in library.fetchItems(built[2])] == ["m1", "u1", "w1"]


def test_missing_episode_state_matches_neither_boolean(catalog):
    kind, library, _, episodes = catalog
    unknown = episodes[4]
    if kind == "silo":
        from modules.silo_search import compile_selector

        metadata = unknown
    else:
        from modules.mediabrowser_search import compile_selector

        metadata = library._search_metadata(unknown)
    for field in ("unplayed_episodes", "episode_unplayed", "episode_progress", "episode_unmatched"):
        for expected in (True, False):
            assert not compile_selector({field: expected})(metadata)


def test_season_only_reads_its_own_episode_state(catalog):
    kind, library, _, _ = catalog
    if kind == "silo":
        season = SiloItem({"content_id": "mixed-1", "type": "season", "series_id": "mixed", "season_number": 1}, library)
    else:
        season = MediaBrowserItem({"Id": "mixed-1", "Type": "Season", "Name": "Season 1", "IndexNumber": 1}, library)
    assert library.check_filters(season, [("unplayed_episodes", False)], datetime.now())
    assert not library.check_filters(season, [("episode_unplayed", True)], datetime.now())


def test_music_flags_still_explicitly_unsupported(catalog):
    _, library, _, _ = catalog
    for field in ("artist_unmatched", "album_unmatched"):
        with pytest.raises(Failed, match="Unsupported"):
            library.build_local_search({"all": {field: True}})


def test_partial_episode_metadata_is_loaded_before_matching(catalog):
    kind, library, _, episodes = catalog
    episode = episodes[4]
    if kind == "silo":
        library.reload.side_effect = lambda item, **kwargs: item.apply({"user_state": {"played": False}, "user_data": {"is_in_progress": True}, "status": "unmatched"})
    else:
        library._item_detail.return_value = {"UserData": {"Played": False, "PlaybackPositionTicks": 100}, "ProviderIds": {}}
    for field in ("episode_unplayed", "episode_progress", "episode_unmatched", "unplayed_episodes"):
        assert library.check_filters(episode, [(field, True)], datetime.now())
    assert library._item_detail.call_count + library.reload.call_count == 1


def test_known_cached_state_is_refreshed_once_and_reused(catalog):
    kind, library, _, episodes = catalog
    episode = episodes[0]  # Catalog says played; current server detail says unplayed.
    if kind == "silo":
        from modules.silo import Silo

        library.reload = Silo.reload.__get__(library)
        library.require = MagicMock()
        library._search_details = {episode.content_id: episode}
        library._item_detail.return_value = {"user_state": {"played": False}, "user_data": {"is_in_progress": True}}
    else:
        library._item_detail.return_value = {"UserData": {"Played": False, "PlaybackPositionTicks": 100}}
    assert library.episode_state_values(episode, "episode_unplayed") == [True]
    assert library.episode_state_values(episode, "episode_progress") == [True]
    library._item_detail.assert_called_once_with(episode.ratingKey, force=True)
    # Another wrapper of the same episode receives the refreshed details too.
    duplicate = type(episode)(dict(episode.data), library)
    if kind == "silo":
        duplicate.data["user_state"] = {"played": True}
    else:
        duplicate.data["UserData"] = {"Played": True}
    assert library.episode_state_values(duplicate, "episode_unplayed") == [True]
    assert library._item_detail.call_count == 1
