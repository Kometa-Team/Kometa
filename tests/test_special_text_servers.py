"""Offline special-text matrix using real server item wrappers.

Only child enumeration and rating-provider responses are stubbed.
Run: pytest tests/test_special_text_servers.py -q
"""

from datetime import datetime
from types import SimpleNamespace
from unittest.mock import MagicMock
from xml.etree.ElementTree import Element, SubElement

import pytest
from plexapi.audio import Album, Artist, Track
from plexapi.video import Episode, Movie, Season, Show

import modules.builder  # noqa: F401 -- break circular imports
from modules import overlay
from modules.mediabrowser import MediaBrowserItem
from modules.overlays import Overlays
from modules.plex import Plex
from modules.silo import SiloItem
from modules.util import Failed, OverlayError
from tests.conftest import FakeLogger
from tests.test_mediabrowser import _library as browser_library
from tests.test_silo import _library as silo_library

SERVERS = ("plex", "jellyfin", "emby", "silo")
PLEX_CLASSES = {"movie": Movie, "show": Show, "season": Season, "episode": Episode, "artist": Artist, "album": Album, "track": Track}
STRINGS = {
    "title": "mixed TITLE",
    "original_title": "original TITLE",
    "content_rating": "PG-13",
    "edition": "director CUT",
    "show_title": "series TITLE",
    "season_title": "season THREE",
}
INTEGERS = {"season_number": 3, "episode_number": 7, "episode_count": 2, "versions": 3}
WORDS = {2: "two", 3: "three", 7: "seven"}
RATING = 7.4


def cases():
    for server in SERVERS:
        for level, tokens in overlay.vars_by_type.items():
            if server != "plex" and level in ("artist", "album"):
                continue  # Native adapters do not support music libraries.
            for token in tokens:
                variable, modifier = next((variable, modifier) for variable, modifiers in overlay.var_mods.items() for modifier in modifiers if token == variable + modifier)
                if modifier == "[":
                    for date_format in ("%Y/%m/%d", "%b %d, %Y"):
                        yield server, level, variable, f"[{date_format}]"
                else:
                    yield server, level, variable, modifier


CASES = list(cases())


def expected(server, level, variable, modifier):
    if variable in STRINGS:
        value = STRINGS[variable]
        return {"": value, "U": value.upper(), "L": value.lower(), "P": value.title()}[modifier]
    if variable in INTEGERS:
        value = INTEGERS[variable]
        word = WORDS[value]
        return {"": str(value), "W": word, "WU": word.upper(), "WL": word.lower(), "0": f"{value:02}", "00": f"{value:03}"}[modifier]
    if variable == "bitrate":
        return {"": "12000", "H": "24000", "L": "6000"}[modifier]
    if variable == "runtime" and level in ("season", "artist", "album") and server == "plex":
        return {"": "45", "H": "0", "M": "45"}[modifier]
    if variable in ("runtime", "total_runtime"):
        return {"": "90", "H": "1", "M": "30"}[modifier]
    if variable == "originally_available":
        return datetime(2020, 2, 3).strftime(modifier[1:-1] if modifier else "%Y-%m-%d")
    if server == "silo" and variable == "user_rating":
        return {"": "3.7", "%": "37", "#": "3.7", "/": "1.9"}[modifier]
    if variable in overlay.float_vars:
        return {"": "7.4", "%": "74", "#": "7.4", "/": "3.7"}[modifier]
    pytest.fail(f"Add expected output for newly registered variable {variable!r}")


def make_item(server, level, library, duration=5_400_000):
    if server == "plex":
        data = Element(
            level.title(),
            {
                "type": level,
                "ratingKey": "1",
                "key": "/library/metadata/1",
                "title": STRINGS["title"],
                "originalTitle": STRINGS["original_title"],
                "contentRating": STRINGS["content_rating"],
                "editionTitle": STRINGS["edition"],
                "duration": str(duration),
                "rating": str(RATING),
                "audienceRating": str(RATING),
                "userRating": str(RATING),
                "originallyAvailableAt": "2020-02-03",
                "index": "7" if level == "episode" else "3",
                "parentIndex": "3",
                "leafCount": "2",
                "parentTitle": STRINGS["season_title"] if level == "episode" else STRINGS["show_title"],
                "grandparentTitle": STRINGS["show_title"],
            },
        )
        for bitrate in (12000, 24000, 6000):
            SubElement(data, "Media", {"bitrate": str(bitrate)})
        server = MagicMock()
        server.query.side_effect = AssertionError("Unexpected Plex request in synthetic test")
        return PLEX_CLASSES[level](server, data, initpath="/library/metadata/1")
    if server == "silo":
        return SiloItem(
            {
                "content_id": "1",
                "type": "series" if level == "show" else level,
                "title": STRINGS["title"],
                "original_title": STRINGS["original_title"],
                "content_rating": STRINGS["content_rating"],
                "duration_seconds": duration / 1000,
                "runtime": duration / 60000,
                "user_rating": 3.7,
                "rating_imdb": RATING,
                "rating_tmdb": RATING,
                "rating_rt_critic": 74,
                "rating_rt_audience": 74,
                "release_date": "2020-02-03",
                "first_air_date": "2020-02-03",
                "air_date": "2020-02-03",
                "season_number": 3,
                "episode_number": 7,
                "episode_count": 2,
                "series_title": STRINGS["show_title"],
                "season_title": STRINGS["season_title"],
                "versions": [{"bitrate": value, "duration": duration / 1000, "edition_raw": STRINGS["edition"]} for value in (12000, 24000, 6000)],
            },
            library,
        )
    return MediaBrowserItem(
        {
            "Id": "1",
            "Type": {"movie": "Movie", "show": "Series", "season": "Season", "episode": "Episode"}[level],
            "Name": STRINGS["title"],
            "OriginalTitle": STRINGS["original_title"],
            "OfficialRating": STRINGS["content_rating"],
            "EditionName": STRINGS["edition"],
            "RunTimeTicks": duration * 10000,
            "UserData": {"Rating": RATING},
            "CommunityRating": RATING,
            "CriticRating": 74,
            "PremiereDate": "2020-02-03T00:00:00Z",
            "IndexNumber": 7 if level == "episode" else 3,
            "ParentIndexNumber": 3,
            "ChildCount": 2,
            "RecursiveItemCount": 2,
            "SeriesName": STRINGS["show_title"],
            "SeasonName": STRINGS["season_title"],
            "MediaSources": [{"Bitrate": rate * 1000} for rate in (12000, 24000, 6000)],
        },
        library,
    )


@pytest.fixture
def catalog(monkeypatch):
    monkeypatch.setattr("modules.overlays.logger", FakeLogger())

    def no_network(*args, **kwargs):
        pytest.fail("Synthetic text tests must not access the network")

    monkeypatch.setattr("requests.sessions.Session.request", no_network)

    def build(server, level):
        library = Plex.__new__(Plex) if server == "plex" else silo_library(MagicMock()) if server == "silo" else browser_library(MagicMock(), kind=server)
        library.name = "Synthetic"
        item = make_item(server, level, library)
        child_level = "track" if level in ("artist", "album") else "episode"
        children = [make_item(server, child_level, library, duration=value) for value in (1_800_000, 3_600_000)]
        library.cached_item_subitems = MagicMock(return_value=children)
        if server != "plex":
            library._item_detail = MagicMock(return_value=item.data)
        real_fetch = library.fetch_overlay_value

        def fetch_rating(item, variable):
            if variable.startswith(("jellyfin_", "emby_", "silo_")):
                return real_fetch(item, variable)
            return RATING

        library.fetch_overlay_value = MagicMock(side_effect=fetch_rating)
        engine = Overlays(SimpleNamespace(Cache=None), library)
        return engine, item

    return build


@pytest.mark.parametrize("server,level,variable,modifier", CASES, ids=["/".join(case) for case in CASES])
def test_special_text_server_contract(catalog, server, level, variable, modifier):
    engine, item = catalog(server, level)
    token = f"<<{variable}{modifier}>>"
    definition = SimpleNamespace(name=f"text(value={token}!)", level=level)
    if variable.startswith(("jellyfin_", "emby_", "silo_")) and not variable.startswith(f"{server}_"):
        with pytest.raises(OverlayError):
            engine._overlay_text(item, item.title, definition)
        engine.library.fetch_overlay_value.assert_called_once_with(item, variable)
        return
    assert engine._overlay_text(item, item.title, definition) == f"value={expected(server, level, variable, modifier)}!"
    if variable in overlay.rating_sources:
        engine.library.fetch_overlay_value.assert_called_once_with(item, variable)


def test_every_registered_variable_has_a_synthetic_case():
    assert {variable for _, _, variable, _ in CASES} == set(overlay.var_mods)


RATING_CASES = [case[:3] for case in CASES if case[3] == "" and case[2] in overlay.rating_sources]


@pytest.mark.parametrize("server,level,variable", RATING_CASES, ids=["/".join(case) for case in RATING_CASES])
@pytest.mark.parametrize("failure", ["missing", "failed"])
def test_unavailable_provider_rating_is_an_overlay_warning(catalog, server, level, variable, failure):
    engine, item = catalog(server, level)
    if failure == "missing":
        engine.library.fetch_overlay_value = MagicMock(return_value=None)
    else:
        engine.library.fetch_overlay_value = MagicMock(side_effect=Failed("Synthetic provider unavailable"))
    definition = SimpleNamespace(name=f"text(<<{variable}>>)", level=level)
    with pytest.raises(OverlayError, match=f"No '{variable}' found"):
        engine._overlay_text(item, item.title, definition)


GROUP_CASES = [(server, level) for server in SERVERS for level in ("show", "season", "artist", "album") if server == "plex" or level in ("show", "season")]


@pytest.mark.parametrize("server,level", GROUP_CASES)
def test_runtime_without_any_durations_is_an_overlay_warning(catalog, server, level):
    engine, item = catalog(server, level)
    if server == "silo":
        item.data.pop("runtime", None)
        item.data.pop("duration_seconds", None)
        for version in item.data["versions"]:
            version.pop("duration", None)
    else:
        item.duration = 0
    engine.library.cached_item_subitems.return_value = []
    with pytest.raises(OverlayError):
        engine._overlay_text(item, item.title, SimpleNamespace(name="text(<<runtime>>)", level=level))


@pytest.mark.parametrize("server", ("jellyfin", "emby", "silo"))
def test_native_show_episode_count_does_not_count_seasons(catalog, server):
    engine, item = catalog(server, "show")
    for key in ("episode_count", "RecursiveItemCount"):
        item.data.pop(key, None)
    item.data["ChildCount"] = 12
    definition = SimpleNamespace(name="text(<<episode_count>>)", level="show")
    assert engine._overlay_text(item, item.title, definition) == "2"
    engine.library.cached_item_subitems.assert_called_once_with(item, "episodes")


@pytest.mark.parametrize("server", ("jellyfin", "emby", "silo"))
def test_native_media_details_are_loaded_once_for_multiple_variables(catalog, server):
    engine, item = catalog(server, "movie")
    key = "versions" if server == "silo" else "MediaSources"
    sources = item.data.pop(key)
    engine.library._item_detail = MagicMock(return_value={**item.data, key: sources})
    for variable, value in (("bitrate", "12000"), ("versions", "3"), ("bitrateH", "24000")):
        assert engine._overlay_text(item, item.title, SimpleNamespace(name=f"text(<<{variable}>>)", level="movie")) == value
    # One detail read, allowed to come from the persistent native response cache.
    engine.library._item_detail.assert_called_once_with(item.ratingKey, force=False)


@pytest.mark.parametrize("server", ("jellyfin", "emby", "silo"))
def test_missing_native_media_is_unknown_and_not_zero_versions(catalog, server):
    engine, item = catalog(server, "movie")
    item.data.pop("versions" if server == "silo" else "MediaSources")
    engine.library._item_detail = MagicMock(return_value=dict(item.data))
    for variable in ("bitrate", "versions"):
        with pytest.raises(OverlayError, match=f"No '{variable}' found"):
            engine._overlay_text(item, item.title, SimpleNamespace(name=f"text(<<{variable}>>)", level="movie"))
    # A detail read that has no media sources is not repeated or forced.
    engine.library._item_detail.assert_called_once_with(item.ratingKey, force=False)


@pytest.mark.parametrize("server", ("jellyfin", "emby", "silo"))
def test_native_media_already_loaded_this_run_is_not_read_again(catalog, server):
    engine, item = catalog(server, "movie")
    key = "versions" if server == "silo" else "MediaSources"
    sources = item.data.pop(key)
    cached = type(item)({**item.data, key: sources}, engine.library)
    vars(engine.library)["_search_details"] = {item.ratingKey: cached}
    vars(engine.library)["_loaded_search_details" if server == "silo" else "_media_details_loaded"] = set()
    engine.library._item_detail = MagicMock(side_effect=AssertionError("cached detail should be reused"))
    assert engine._overlay_text(item, item.title, SimpleNamespace(name="text(<<versions>>)", level="movie")) == "3"


@pytest.mark.parametrize("server", ("jellyfin", "emby"))
def test_catalog_row_without_media_sources_forces_one_detail_read(catalog, server):
    engine, item = catalog(server, "movie")
    sources = item.data.pop("MediaSources")
    # The run cache holds the catalog row, which never had item detail loaded.
    vars(engine.library)["_search_details"] = {item.ratingKey: type(item)(dict(item.data), engine.library)}
    engine.library._item_detail = MagicMock(return_value={**item.data, "MediaSources": sources})
    for variable in ("bitrate", "versions"):
        engine._overlay_text(item, item.title, SimpleNamespace(name=f"text(<<{variable}>>)", level="movie"))
    engine.library._item_detail.assert_called_once_with(item.ratingKey, force=True)


@pytest.mark.parametrize("server", SERVERS)
def test_explicitly_empty_media_has_zero_versions(catalog, server):
    engine, item = catalog(server, "movie")
    if server == "plex":
        # A fully loaded empty media list should stay empty, not trigger lazy I/O.
        item._autoReload = False
        item.media = []
    else:
        item.data["versions" if server == "silo" else "MediaSources"] = []
    assert engine._overlay_text(item, item.title, SimpleNamespace(name="text(<<versions>>)", level="movie")) == "0"


@pytest.mark.parametrize("server,level", GROUP_CASES)
def test_total_runtime_without_durations_is_an_overlay_warning(catalog, server, level):
    engine, item = catalog(server, level)
    engine.library.cached_item_subitems.return_value = []
    with pytest.raises(OverlayError, match="No 'total_runtime' found"):
        engine._overlay_text(item, item.title, SimpleNamespace(name="text(<<total_runtime>>)", level=level))


@pytest.mark.parametrize("server,level", GROUP_CASES)
def test_average_runtime_uses_children_when_parent_duration_is_absent(catalog, server, level):
    engine, item = catalog(server, level)
    if server == "silo":
        for key in ("runtime", "duration_seconds"):
            item.data.pop(key, None)
        for source in item.data["versions"]:
            source.pop("duration", None)
    else:
        item.duration = 0
    assert engine._overlay_text(item, item.title, SimpleNamespace(name="text(<<runtime>>)", level=level)) == "45"


@pytest.mark.parametrize(
    "data,expected_ms",
    [
        ({"runtime": 90}, 5_400_000),
        ({"duration_seconds": 5400}, 5_400_000),
        ({"duration_seconds": "5400"}, 5_400_000),
        ({"versions": [{"duration": 5400}, {"duration": 3600}]}, 5_400_000),
        ({"duration_seconds": 0}, 0),
        ({"duration_seconds": -1}, None),
        ({"duration_seconds": True}, None),
        ({"duration_seconds": "bad"}, None),
        ({"duration_seconds": "NaN"}, None),
        ({}, None),
    ],
)
def test_silo_duration_units_and_unavailable_values(data, expected_ms):
    library = silo_library(MagicMock())
    item = SiloItem({"content_id": "duration", "type": "movie", **data}, library)
    assert item.duration == expected_ms


def test_original_title_registry_matches_documented_levels():
    from modules.overlay import get_text_variables

    for level in ("movie", "show"):
        assert get_text_variables("<<original_title>>", level) == {"original_title"}
    with pytest.raises(OverlayError, match="not supported for season"):
        get_text_variables("<<original_title>>", "season")


def test_silo_episode_enumeration_preserves_distinct_parent_titles():
    client = MagicMock()
    library = silo_library(client)
    season = SiloItem({"content_id": "season", "type": "season", "series_id": "series", "series_title": "Series", "title": "The Third Season", "season_number": 3}, library)
    client.request.return_value = ({"items": [{"content_id": "episode", "episode_number": 7}]}, {})
    episode = library.list_episodes(season)[0]
    assert episode.parentTitle == "The Third Season"
    assert episode.grandparentTitle == "Series"


@pytest.mark.parametrize("server", ("jellyfin", "emby", "silo"))
def test_native_season_count_uses_direct_episode_count(catalog, server):
    engine, item = catalog(server, "season")
    item.data["episode_count" if server == "silo" else "RecursiveItemCount"] = 12
    assert engine._overlay_text(item, item.title, SimpleNamespace(name="text(<<episode_count>>)", level="season")) == "12"
    engine.library.cached_item_subitems.assert_not_called()


@pytest.mark.parametrize("server", ("jellyfin", "emby"))
def test_native_season_count_does_not_use_child_count(catalog, server):
    # A season's ChildCount can include virtual (missing) episodes; RecursiveItemCount does not.
    engine, item = catalog(server, "season")
    item.data.pop("RecursiveItemCount")
    item.data["ChildCount"] = 12
    assert engine._overlay_text(item, item.title, SimpleNamespace(name="text(<<episode_count>>)", level="season")) == "2"
    engine.library.cached_item_subitems.assert_called_once_with(item, "episodes")


@pytest.mark.parametrize("server", ("jellyfin", "emby", "silo"))
@pytest.mark.parametrize("number,expected_title", [(0, "Specials"), (3, "Season 3")])
def test_native_untitled_season_matches_plex_names(catalog, server, number, expected_title):
    engine, item = catalog(server, "episode")
    for key in ("season_title", "SeasonName"):
        item.data.pop(key, None)
    item.data["season_number" if server == "silo" else "ParentIndexNumber"] = number
    if server == "silo":
        item.data.pop("series_id", None)
    assert engine._overlay_text(item, item.title, SimpleNamespace(name="text(<<season_title>>)", level="episode")) == expected_title


@pytest.mark.parametrize("server", ("jellyfin", "emby", "silo"))
def test_native_episode_without_season_is_an_overlay_warning(catalog, server):
    engine, item = catalog(server, "episode")
    for key in ("season_title", "SeasonName", "season_number", "ParentIndexNumber", "series_id"):
        item.data.pop(key, None)
    with pytest.raises(OverlayError, match="No 'season_title' found"):
        engine._overlay_text(item, item.title, SimpleNamespace(name="text(<<season_title>>)", level="episode"))


def _catalog_episode(library, identity, season):
    # Catalog cards carry series and season numbers but no season title.
    return SiloItem({"content_id": identity, "type": "episode", "series_id": "series", "series_title": "Series", "season_number": season, "episode_number": 1}, library)


def test_silo_catalog_episodes_read_custom_season_titles_once_per_series():
    client = MagicMock()
    library = silo_library(client)
    client.request.return_value = ({"items": [{"content_id": "s1", "season_number": 1, "title": "The First Season"}, {"content_id": "s0", "season_number": 0, "title": ""}]}, {})
    engine = Overlays(SimpleNamespace(Cache=None), library)
    text = SimpleNamespace(name="text(<<season_title>>)", level="episode")
    assert engine._overlay_text(_catalog_episode(library, "e1", 1), "Episode", text) == "The First Season"
    assert engine._overlay_text(_catalog_episode(library, "e2", 1), "Episode", text) == "The First Season"
    assert engine._overlay_text(_catalog_episode(library, "e3", 0), "Episode", text) == "Specials"
    client.request.assert_called_once_with("GET", "/catalog/series/series/seasons")


def test_silo_unavailable_season_titles_warn_without_repeating_the_request():
    client = MagicMock()
    library = silo_library(client)
    client.request.side_effect = Failed("Silo Error: unavailable")
    engine = Overlays(SimpleNamespace(Cache=None), library)
    text = SimpleNamespace(name="text(<<season_title>>)", level="episode")
    for identity in ("e1", "e2"):
        with pytest.raises(OverlayError, match="Season titles unavailable for 'Series'"):
            engine._overlay_text(_catalog_episode(library, identity, 1), "Episode", text)
    client.request.assert_called_once()


@pytest.mark.parametrize(
    "level,token",
    [
        ("show", "bitrateH"),
        ("movie", "episode_count"),
        ("season", "originally_available[%Y]"),
        ("episode", "edition"),
    ],
)
def test_registered_variables_cannot_silently_render_on_unsupported_levels(level, token):
    from modules.overlay import get_text_variables

    with pytest.raises(OverlayError, match=f"not supported for {level}"):
        get_text_variables(f"<<{token}>>", level)
