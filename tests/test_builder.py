"""Tests for modules/builder.py — the CollectionBuilder class.

The builder module is 277 KB with ~60 public methods.  These tests
focus on the most critical and bug-prone areas: key resolution, item
filtering, deletion, and method dispatching.
"""

from __future__ import annotations

import contextlib
import random
import threading
import time
from concurrent.futures import ThreadPoolExecutor, wait
from types import SimpleNamespace
from unittest.mock import MagicMock, PropertyMock
from xml.etree import ElementTree

import pytest
from plexapi.collection import Collection
from plexapi.exceptions import BadRequest, NotFound

import modules.builder as builder_module
from modules.builder import CollectionBuilder, _items_to_move, custom_sort_builders, parts_collection_valid, playlist_attributes
from modules.util import Failed, ServiceError
from tests.conftest import FakeLogger
from tests.factories import make_builder, make_library_builder, make_plex

# ═══════════════════════════════════════════════════════════════════════
# Shared fakes
# ═══════════════════════════════════════════════════════════════════════


@pytest.mark.parametrize("templates", [{"name": "separator", "separator": "genre"}, [{"name": "shared"}, {"name": "separator", "separator": "actor"}]])
def test_silo_separator_skipped_before_template_expansion(templates, monkeypatch):
    from modules.silo import SiloMediaServer
    from modules.util import NotScheduled

    monkeypatch.setattr(builder_module, "logger", FakeLogger())
    library = SimpleNamespace(name="Movies", server=SiloMediaServer(url="http://silo", token="token"))
    metadata = MagicMock()
    with pytest.raises(NotScheduled, match="Silo does not support collection separators"):
        CollectionBuilder(MagicMock(), metadata, "Genre Collections", {"template": templates}, library=library)
    metadata.apply_template.assert_not_called()


def test_blank_template_is_a_builder_error(monkeypatch):
    from modules.util import BuilderValidationError

    monkeypatch.setattr(builder_module, "logger", FakeLogger())
    library = SimpleNamespace(name="Movies")
    with pytest.raises(BuilderValidationError, match="'template' attribute is blank"):
        CollectionBuilder(MagicMock(), MagicMock(), "Test", {"template": None}, library=library)


@pytest.mark.parametrize("kind", ["jellyfin", "emby"])
@pytest.mark.parametrize("definition", ["release.desc", {"sort_by": "release.desc", "limit": 20, "all": {"label": "<<smart_label>>"}}])
@pytest.mark.parametrize("selector,value", [("imdb_list", "https://imdb.com/list/example"), ("library_all", True), ("library_search", {"all": {"resolution": "1080p"}})])
def test_mediabrowser_list_smart_labels_become_ordinary_collections(kind, definition, selector, value, monkeypatch):
    from modules.mediabrowser import EmbyMediaServer, JellyfinMediaServer

    monkeypatch.setattr(builder_module, "logger", FakeLogger())
    server = (JellyfinMediaServer if kind == "jellyfin" else EmbyMediaServer)(url="http://server", token="token")
    library = SimpleNamespace(server=server)
    data = {"smart_label": definition, selector: value, "schedule": "daily", "sync_mode": "sync", "filters": {"aspect": 1.33}}
    methods = {key: key for key in data}
    CollectionBuilder._adapt_list_smart_label(library, data, methods)
    CollectionBuilder._validate_smart_server(library, methods)
    assert "smart_label" not in data and "smart_label" not in methods
    assert data["collection_order"] == "release.desc"
    assert data["schedule"] == "daily" and data["sync_mode"] == "sync"
    assert data[selector] == value and data["filters"] == {"aspect": 1.33}
    if isinstance(definition, dict):
        assert data["limit"] == 20


@pytest.mark.parametrize("definition,builders", [({"all": {"label": "Different"}}, {"imdb_list": "list"}), ("title.asc", {})])
def test_mediabrowser_smart_labels_reject_untranslatable_definitions(definition, builders):
    from modules.mediabrowser import JellyfinMediaServer
    from modules.util import BuilderValidationError

    data = {"smart_label": definition, **builders}
    library = SimpleNamespace(server=JellyfinMediaServer(url="http://server", token="token"))
    with pytest.raises(BuilderValidationError):
        CollectionBuilder._adapt_list_smart_label(library, data, {key: key for key in data})


@pytest.mark.parametrize("method_name", ["tautulli_popular", "tautulli_top", "tautulli_watched"])
@pytest.mark.parametrize("minimum, expected, warns", [(None, 0, False), (0, 0, False), (2, 2, False), (-1, 0, True), ("invalid", 0, True)])
def test_tautulli_list_minimum_defaults_and_validation(monkeypatch, method_name, minimum, expected, warns):
    logger = MagicMock()
    monkeypatch.setattr(builder_module.util, "logger", logger)
    builder = make_builder(Type="Collection", builders=[], library=SimpleNamespace(is_music=False, Tautulli=SimpleNamespace(has_section=True)))
    data = {"list_days": 30, "list_size": 10}
    if minimum is not None:
        data["LIST_MINIMUM"] = minimum

    builder._tautulli(method_name, data)
    assert builder.builders[0][1]["list_minimum"] == expected
    assert logger.warning.called == warns


class FakeShowLibrary:
    def __init__(self):
        self.plex_map = {}
        self.is_show = True
        self.ensure_calls = []

    def ensure_plex_map(self, builder_level):
        self.ensure_calls.append(builder_level)
        if builder_level == "show":
            self.plex_map["plex://show/63e3eedd166819851638a316"] = [101]
        elif builder_level == "episode":
            self.plex_map["plex://episode/63e3eedd166819851638a317"] = [201]


class FakeEpisode:
    def __init__(self, rating_key, title):
        self.ratingKey = rating_key
        self.key = f"/library/metadata/{rating_key}"
        self.title = title


class FakeSeason:
    def __init__(self, episodes):
        self._episodes = episodes

    def episodes(self):
        return self._episodes


class FakeShow:
    def __init__(self, title, seasons=None, episodes=None):
        self.title = title
        self._seasons = seasons or {}
        self._episodes = episodes or {}

    def season(self, season):
        if season not in self._seasons:
            raise NotFound(f"Season {season} not found")
        return self._seasons[season]

    def episode(self, season, episode):
        if (season, episode) not in self._episodes:
            raise NotFound(f"Episode {season}/{episode} not found")
        return self._episodes[(season, episode)]


class FakeTVDbLibrary:
    def __init__(self, show_item, tvdb_id=383275, rating_key=101):
        self.show_map = {tvdb_id: [rating_key]}
        self._show_item = show_item

    def fetch_item(self, rating_key):
        if rating_key != 101:
            raise AssertionError(f"Unexpected rating key: {rating_key}")
        return self._show_item

    def cached_item_subitems(self, item, method_name):
        # Mirrors the real Plex.cached_item_subitems() contract (modules/plex.py) without the memoization - these tests don't depend on cache identity, just the same seasons()/episodes() results.
        return list(getattr(item, method_name)())


# ═══════════════════════════════════════════════════════════════════════
# Helpers
# ═══════════════════════════════════════════════════════════════════════


def _episode_builder(library) -> CollectionBuilder:
    return make_builder(
        builder_level="episode",
        libraries=[library],
        details={"show_filtered": False, "show_unfiltered": False, "only_filter_missing": False},
    )


def test_load_collection_items_rejects_empty_standard_mdblist_sync(monkeypatch):
    monkeypatch.setattr(builder_module, "logger", FakeLogger())
    builder = make_builder(build_collection=False, sync_to_mdb_list={"name": "List", "mode": "sync"})

    with pytest.raises(Failed, match="No Collection items found"):
        builder.load_collection_items()


def test_load_collection_items_allows_empty_arr_mdblist_sync(monkeypatch):
    monkeypatch.setattr(builder_module, "logger", FakeLogger())
    builder = make_builder(build_collection=False, sync_to_mdb_list={"name": "List", "mode": "sync"}, mdb_list_arr_ids=[])

    builder.load_collection_items()

    assert builder.items == []


def test_load_collection_items_without_items_or_mdblist_sync_raises(monkeypatch):
    monkeypatch.setattr(builder_module, "logger", FakeLogger())
    builder = make_builder(build_collection=False, mdb_list_arr_ids=None)

    with pytest.raises(Failed, match="No Collection items found"):
        builder.load_collection_items()


@pytest.mark.parametrize("source", ["mdblist", "flicklist", "wetrakr", "tmdb", "floppy"])
def test_list_export_validates_destination_and_defaults_to_sync(source):
    config = SimpleNamespace(MDBList=MagicMock(), FlickList=MagicMock(), WeTrakr=MagicMock(), TMDb=MagicMock(), Floppy=MagicMock())
    builder = make_builder(config=config)

    builder._list_export({"source": source, "name": "My List"})

    assert builder.list_export == {"source": source, "name": "My List", "mode": "sync"}


@pytest.mark.parametrize(
    "data",
    [
        {"source": "unknown", "name": "My List"},
        {"source": "flicklist", "name": "My List", "mode": "replace"},
        {"source": "flicklist", "name": ""},
        {"source": "wetrakr", "name": "My List", "extra": True},
    ],
)
def test_list_export_rejects_invalid_options(data):
    builder = make_builder(config=SimpleNamespace(MDBList=MagicMock(), FlickList=MagicMock(), WeTrakr=MagicMock()))

    with pytest.raises(Failed, match="list_export"):
        builder._list_export(data)


@pytest.mark.parametrize("source", ["mdblist", "flicklist", "wetrakr", "tmdb", "floppy"])
def test_list_export_syncs_empty_builder_results(source, monkeypatch):
    logs = FakeLogger()
    monkeypatch.setattr(builder_module, "logger", logs)
    config = SimpleNamespace(MDBList=MagicMock(), FlickList=MagicMock(), WeTrakr=MagicMock(), TMDb=MagicMock(), Floppy=MagicMock(), Convert=MagicMock(), forget_lists=MagicMock())
    builder = make_builder(config=config, list_export={"source": source, "name": "My List", "mode": "sync"}, found_items=[])

    builder.export_list()

    if source in ("mdblist", "tmdb", "floppy"):
        getattr(config, {"mdblist": "MDBList", "tmdb": "TMDb", "floppy": "Floppy"}[source]).sync_list.assert_called_once_with("My List", [], "sync")
    else:
        getattr(config, "FlickList" if source == "flicklist" else "WeTrakr").sync_list.assert_called_once_with(config.Convert, "My List", [], mode="sync")
    assert logs.info_messages == [f"Exporting 'Test Collection' Collection to {source}"]


def test_list_export_uses_builder_results_instead_of_existing_collection_items(monkeypatch):
    monkeypatch.setattr(builder_module, "logger", FakeLogger())
    movie_type = type("Movie", (), {})
    monkeypatch.setattr(builder_module, "Movie", movie_type)
    found = movie_type()
    found.ratingKey = 101
    stale = movie_type()
    stale.ratingKey = 202
    config = SimpleNamespace(MDBList=MagicMock(), forget_lists=MagicMock())
    library = SimpleNamespace(movie_rating_key_map={101: 550, 202: 660})
    builder = make_builder(config=config, libraries=[library], found_items=[found], items=[stale], list_export={"source": "mdblist", "name": "My List", "mode": "sync"})

    builder.export_list()

    config.MDBList.sync_list.assert_called_once_with("My List", [(550, "tmdb")], "sync")


def test_load_collection_items_recognizes_empty_existing_collection(monkeypatch):
    monkeypatch.setattr(builder_module, "logger", FakeLogger())

    class EmptyCollection(SimpleNamespace):
        def __len__(self):
            return 0

    collection = EmptyCollection(title="Existing Collection")
    library = SimpleNamespace(get_collection_items=MagicMock(return_value=[]))
    builder = make_builder(build_collection=True, obj=collection, library=library)

    with pytest.raises(Failed, match="No Collection items found"):
        builder.load_collection_items()

    library.get_collection_items.assert_called_once_with(collection, False)


# ═══════════════════════════════════════════════════════════════════════
# custom_sort_builders
# ═══════════════════════════════════════════════════════════════════════


@pytest.mark.parametrize("method", builder_module.letterboxd.semantic_builders)
def test_letterboxd_discovery_builders_support_custom_sort(method):
    assert method in custom_sort_builders


@pytest.mark.parametrize("method", ["tracearr_binged", "tracearr_transcoded", "tracearr_watch_time", "tracearr_in_progress", "tracearr_watched_media"])
def test_tracearr_activity_builders_support_custom_sort(method):
    assert method in builder_module.tracearr.builders
    assert method in custom_sort_builders
    assert method in builder_module.playlist_attributes


def test_tracearr_parser_supports_user_and_quality_filters():
    builder = make_builder()

    builder._tracearr(
        "tracearr_watch_time",
        {
            "user": "Anthony",
            "watched": True,
            "minimum_progress": 25,
            "maximum_progress": 90,
            "transcode": True,
            "video_decision": "transcode",
            "platform": "Apple TV",
        },
    )

    _, data = builder.builders[0]
    assert data["list_type"] == "watch_time"
    assert data["user"] == "Anthony"
    assert data["minimum_progress"] == 25
    assert data["maximum_progress"] == 90
    assert data["transcode"] is True


def test_tracearr_in_progress_requires_user():
    builder = make_builder(playlist=True)

    with pytest.raises(Failed, match="requires user"):
        builder._tracearr("tracearr_in_progress", {"list_days": 30})


def test_tracearr_in_progress_sets_progress_defaults():
    builder = make_builder(playlist=True)

    builder._tracearr("tracearr_in_progress", {"user": "Anthony"})

    _, data = builder.builders[0]
    assert data["watched"] is False
    assert data["minimum_progress"] == 1
    assert data["maximum_progress"] == 84


def test_tracearr_watched_media_parser_uses_distinct_defaults():
    builder = make_builder()

    builder._tracearr("tracearr_watched_media", {"user": "Anthony", "min_state": "partial"})

    _, data = builder.builders[0]
    assert data == {
        "list_type": "watched_media",
        "list_size": 10,
        "list_days": None,
        "min_state": "partial",
        "user": "Anthony",
        "builder_level": "movie",
    }


# ═══════════════════════════════════════════════════════════════════════
# _find_plex_keys
# ═══════════════════════════════════════════════════════════════════════


class TestFindPlexKeys:
    def test_show_guid(self):
        library = FakeShowLibrary()
        builder = make_builder(libraries=[library], builder_level="show")
        assert builder._find_plex_keys("plex://show/63e3eedd166819851638a316") == [101]
        assert library.ensure_calls == ["show"]

    def test_episode_guid(self):
        library = FakeShowLibrary()
        builder = make_builder(libraries=[library], builder_level="episode")
        assert builder._find_plex_keys("plex://episode/63e3eedd166819851638a317") == [201]
        assert library.ensure_calls == ["episode"]

    def test_returns_none_for_unmapped_movie_guid(self):
        library = MagicMock()
        library.plex_map = {}
        library.is_show = False
        builder = make_builder(libraries=[library], builder_level="movie")
        assert builder._find_plex_keys("plex://movie/5d7768244de0ee001fcc7ff0") is None

    def test_unknown_prefix_returns_none(self):
        library = MagicMock()
        library.plex_map = {}
        builder = make_builder(libraries=[library], builder_level="movie")
        assert builder._find_plex_keys("unknown://id") is None


# ═══════════════════════════════════════════════════════════════════════
# validate_attribute — audio_language / subtitle_language
# ═══════════════════════════════════════════════════════════════════════


class FakeLangLibrary:
    """Stands in for the Plex library used by validate_attribute's language handling."""

    def __init__(self, language_map, search_choices=None, names=None):
        # language_map: {"audio_language": {"es": ["es-419", "spa"]}, ...}
        self.language_map = language_map
        self.search_choices = search_choices or {}
        self.names = names or {}
        self.get_tags_calls = []
        self.get_search_choices_calls = []

    def get_search_choices(self, attribute, title=True, name_pairs=False, libtype=None):
        self.get_search_choices_calls.append(attribute)
        return self.search_choices.get(attribute, {}), self.names.get(attribute, [])

    def get_language_search_values(self, attribute, code):
        self.get_tags_calls.append((attribute, code))
        return self.language_map.get(attribute, {}).get(code, [])

    def get_language_search_options(self, attribute):
        return self.names.get(attribute, [])


def make_lang_builder(library, **attrs) -> CollectionBuilder:
    defaults = {"details": {"show_options": False}, "ignore_blank_results": False}
    defaults.update(attrs)
    return make_builder(library=library, **defaults)


class TestValidateAttributeLanguage:
    def test_expands_base_code_to_every_library_variant_for_plex_search(self):
        library = FakeLangLibrary({"audio_language": {"es": ["es-419", "es-MX", "spa"]}})
        builder = make_lang_builder(library)
        result = builder.validate_attribute("audio_language", "", "audio_language", "es", True, plex_search=True)
        assert result == [("es", ["es-419", "es-MX", "spa"])]

    def test_does_not_call_the_uncached_get_search_choices_for_plex_search_language(self):
        """The generic (uncached) listFilterChoices lookup must be skipped entirely for
        audio_language/subtitle_language under plex_search — get_language_search_values (cached)
        is the only choices lookup that should fire."""
        library = FakeLangLibrary({"audio_language": {"es": ["es-419"], "en": ["en-US"]}})
        builder = make_lang_builder(library)
        builder.validate_attribute("audio_language", "", "audio_language", ["es", "en"], True, plex_search=True)
        assert library.get_search_choices_calls == []

    def test_subtitle_language_uses_its_own_cache_key(self):
        library = FakeLangLibrary({"subtitle_language": {"fr": ["fr-CA", "fre"]}})
        builder = make_lang_builder(library)
        result = builder.validate_attribute("subtitle_language", "", "subtitle_language", "fr", True, plex_search=True)
        assert result == [("fr", ["fr-CA", "fre"])]
        assert library.get_tags_calls == [("subtitle_language", "fr")]

    def test_is_case_insensitive(self):
        library = FakeLangLibrary({"audio_language": {"es": ["es-419"]}})
        builder = make_lang_builder(library)
        result = builder.validate_attribute("audio_language", "", "audio_language", "ES", True, plex_search=True)
        assert result == [("ES", "es-419")]

    def test_exact_locale_value_passes_through_as_a_single_variant(self):
        """When the library resolves a code to a single exact variant (e.g. the user configured
        the specific locale "es-419" rather than the base "es"), only that variant is used."""
        library = FakeLangLibrary({"audio_language": {"es-419": ["es-419"]}})
        builder = make_lang_builder(library)
        result = builder.validate_attribute("audio_language", "", "audio_language", "es-419", True, plex_search=True)
        assert result == [("es-419", "es-419")]

    def test_multiple_configured_languages_each_expand_independently(self):
        library = FakeLangLibrary({"audio_language": {"es": ["es-419", "spa"], "en": ["en-US"]}})
        builder = make_lang_builder(library)
        result = builder.validate_attribute("audio_language", "", "audio_language", ["es", "en"], True, plex_search=True)
        assert result == [("es", ["es-419", "spa"]), ("en", "en-US")]

    def test_raises_filter_failed_when_language_not_present_in_library(self):
        library = FakeLangLibrary({"audio_language": {}}, names={"audio_language": ["Dutch", "English"]})
        builder = make_lang_builder(library, details={"show_options": True})
        with pytest.raises(builder_module.FilterFailed, match=r"Options: \['Dutch', 'English'\]"):
            builder.validate_attribute("audio_language", "", "audio_language", "zh", True, plex_search=True)

    def test_logs_instead_of_raising_when_validate_is_false_and_ignoring_blank_results(self, monkeypatch):
        monkeypatch.setattr(builder_module, "logger", FakeLogger())
        library = FakeLangLibrary({"audio_language": {}})
        builder = make_lang_builder(library, ignore_blank_results=True)
        result = builder.validate_attribute("audio_language", "", "audio_language", "zh", False, plex_search=True)
        assert result == []

    def test_non_plex_search_path_is_unaffected_and_uses_exact_choices_only(self):
        """The filters: (client-side) path doesn't go through get_language_search_values."""
        library = FakeLangLibrary({"audio_language": {"es": ["es-419"]}}, search_choices={"audio_language": {"es-419": "es-419"}})
        builder = make_lang_builder(library)
        result = builder.validate_attribute("audio_language", "", "audio_language", "es-419", True, plex_search=False)
        assert result == ["es-419"]
        assert library.get_tags_calls == []

    def test_regex_on_plex_search_language_matches_against_the_raw_locale_tagged_key(self):
        """The .regex branch only ever reads names (title, key) pairs, never a stripped value,
        so a locale-tagged key like "es-ES" is returned as-is rather than normalized to "es"."""
        library = FakeLangLibrary({}, names={"audio_language": [("Spanish", "es-ES")]})
        builder = make_lang_builder(library)
        result = builder.validate_attribute("audio_language", ".regex", "audio_language", "Span", True, plex_search=True)
        assert result == [("Spanish", "es-ES")]


# ═══════════════════════════════════════════════════════════════════════
# _rating_key_is_ignored
# ═══════════════════════════════════════════════════════════════════════


class TestRatingKeyIsIgnored:
    def test_ignored_key(self):
        library = MagicMock()
        library.movie_map = {101: [500]}
        builder = make_builder(libraries=[library], ignore_ids=[101])
        assert builder._rating_key_is_ignored(500) is True

    def test_non_ignored_key(self):
        library = MagicMock()
        library.movie_map = {101: [500]}
        builder = make_builder(libraries=[library], ignore_ids=[101])
        assert builder._rating_key_is_ignored(999) is False

    def test_empty_ignore_ids(self):
        library = MagicMock()
        library.movie_map = {}
        builder = make_builder(libraries=[library], ignore_ids=[])
        assert builder._rating_key_is_ignored(101) is False


# ═══════════════════════════════════════════════════════════════════════
# filter_and_save_items
# ═══════════════════════════════════════════════════════════════════════


class TestFilterAndSaveItems:
    def test_lidarr_artist_uses_unique_plex_title_when_mbid_differs(self, monkeypatch):
        class FakeArtist:
            def __init__(self, rating_key, title):
                self.ratingKey = rating_key
                self.key = f"/library/metadata/{rating_key}"
                self.title = title
                self.guids = []

        artist = FakeArtist(101, "Alannah Myles")
        library = SimpleNamespace(
            name="Music",
            is_music=True,
            is_movie=False,
            Lidarr=SimpleNamespace(get_artist_name=lambda mbid: "Alannah Myles"),
            get_all=MagicMock(return_value=[artist]),
            fetch_item=MagicMock(return_value=artist),
        )
        monkeypatch.setattr(builder_module, "Artist", FakeArtist)
        monkeypatch.setattr(builder_module, "logger", FakeLogger())
        builder = make_builder(library=library, libraries=[library], builder_level="artist")

        builder.filter_and_save_items([("6bcf8d06-9648-456b-970f-ae9ba1c9ae95", "mbid")])

        assert builder.found_items == [artist]

    def test_lidarr_unmatched_artist_uses_shared_missing_music_path(self, monkeypatch):
        library = SimpleNamespace(
            name="Music",
            is_music=True,
            is_movie=False,
            Lidarr=SimpleNamespace(get_artist_name=lambda mbid: "Alannah Myles"),
            get_all=MagicMock(return_value=[]),
        )
        monkeypatch.setattr(builder_module, "logger", FakeLogger())
        builder = make_builder(library=library, libraries=[library], builder_level="artist", missing_artists=[])

        assert builder.filter_and_save_items([("6bcf8d06-9648-456b-970f-ae9ba1c9ae95", "mbid")]) is None
        assert builder.missing_artists == [{"name": "Alannah Myles", "mbid": "6bcf8d06-9648-456b-970f-ae9ba1c9ae95", "reason": "not found"}]

    def test_music_text_track_matches_one_track_and_skips_unmatched_and_ambiguous(self, monkeypatch):
        import json

        class FakeTrack:
            def __init__(self, rating_key, artist, album, title, guids=None):
                self.ratingKey = rating_key
                self.key = f"/library/metadata/{rating_key}"
                self.grandparentTitle = artist
                self.parentTitle = album
                self.title = title
                self.guids = guids or []

        digital_love = FakeTrack(201, "Daft Punk", "Discovery", "Digital Love")
        dash_track = FakeTrack(202, "AC\u2013DC", "Back in Black", "Shoot to Thrill")
        dup_one = FakeTrack(203, "Pink Floyd", "The Wall", "Another Brick")
        dup_two = FakeTrack(204, "Pink Floyd", "The Wall", "Another Brick")
        tracks_by_key = {track.ratingKey: track for track in (digital_love, dash_track, dup_one, dup_two)}

        library = SimpleNamespace(
            name="Music",
            is_music=True,
            is_movie=False,
            Lidarr=None,
            get_all=MagicMock(return_value=list(tracks_by_key.values())),
            fetch_item=MagicMock(side_effect=lambda rk: tracks_by_key[rk]),
        )
        logger = FakeLogger()
        monkeypatch.setattr(builder_module, "Track", FakeTrack)
        monkeypatch.setattr(builder_module, "logger", logger)
        builder = make_builder(
            library=library,
            libraries=[library],
            builder_level="track",
            missing_tracks=[],
            missing_artists=[],
            missing_albums=[],
        )

        ids = [
            (json.dumps({"artist": "daft punk", "album": "discovery", "title": "digital love"}), "music_track"),
            (json.dumps({"artist": "Missing Artist", "album": "Missing Album", "title": "Missing Track"}), "music_track"),
            (json.dumps({"artist": "Pink Floyd", "album": "The Wall", "title": "Another Brick"}), "music_track"),
            (json.dumps({"artist": "AC-DC", "album": "Back in Black", "title": "Shoot to Thrill"}), "music_track"),
        ]

        builder.filter_and_save_items(ids)

        assert builder.found_items == [digital_love, dash_track]
        assert library.get_all.call_count == 1
        assert builder.missing_tracks == []
        assert any("Missing Track" in msg and "not found" in msg for msg in logger.warning_messages)
        assert any("Another Brick" in msg and "ambiguous" in msg for msg in logger.warning_messages)

    def test_music_mbid_resolves_without_lidarr_at_active_level_and_skips_misses(self, monkeypatch):
        class FakeTrack:
            def __init__(self, rating_key, title, mbid):
                self.ratingKey = rating_key
                self.key = f"/library/metadata/{rating_key}"
                self.grandparentTitle = "Daft Punk"
                self.parentTitle = "Discovery"
                self.title = title
                self.guids = [SimpleNamespace(id=f"mbid://{mbid}")]

        track = FakeTrack(301, "Digital Love", "8f6bd1e4-fbe1-4f50-aa9b-94c450ec0f11")
        library = SimpleNamespace(
            name="Music",
            is_music=True,
            is_movie=False,
            Lidarr=None,
            get_all=MagicMock(return_value=[track]),
            fetch_item=MagicMock(return_value=track),
        )
        logger = FakeLogger()
        monkeypatch.setattr(builder_module, "Track", FakeTrack)
        monkeypatch.setattr(builder_module, "logger", logger)
        builder = make_builder(library=library, libraries=[library], builder_level="track", missing_tracks=[])

        builder.filter_and_save_items(
            [
                ("00000000-0000-0000-0000-000000000000", "music_mbid"),
                ("8f6bd1e4-fbe1-4f50-aa9b-94c450ec0f11", "music_mbid"),
            ]
        )

        assert builder.found_items == [track]
        assert library.get_all.call_args.kwargs["builder_level"] == "track"
        assert builder.missing_tracks == []
        assert any("00000000-0000-0000-0000-000000000000" in msg for msg in logger.warning_messages)

    def test_music_plex_guid_loads_music_plex_map_and_local_track_resolves_by_rating_key(self, monkeypatch):
        from modules.library import Library

        class FakeTrack:
            def __init__(self, rating_key, title, guid):
                self.ratingKey = rating_key
                self.key = f"/library/metadata/{rating_key}"
                self.title = title
                self.guid = guid

        class FakeArtist:
            def __init__(self, rating_key, title, guid):
                self.ratingKey = rating_key
                self.key = f"/library/metadata/{rating_key}"
                self.title = title
                self.guid = guid

        class FakeAlbum:
            def __init__(self, rating_key, title, guid):
                self.ratingKey = rating_key
                self.key = f"/library/metadata/{rating_key}"
                self.title = title
                self.guid = guid

        matched_track = FakeTrack(401, "Digital Love", "plex://track/5d07bc8c403c6402904a1b2c")
        local_track = FakeTrack(402, "Bootleg Demo", "local://402")
        artist = FakeArtist(403, "Daft Punk", "plex://artist/5d07bc8c403c6402904a1b2a")
        album = FakeAlbum(404, "Discovery", "plex://album/5d07bc8c403c6402904a1b2b")
        items_by_key = {401: matched_track, 402: local_track, 403: artist, 404: album}

        class FakeMusicLibrary:
            name = "Music"
            is_music = True
            is_movie = False
            is_show = False

            def __init__(self):
                self.plex_map = {}
                self.plex_map_levels = set()

            def get_all(self, builder_level=None):
                if builder_level == "track":
                    return [matched_track, local_track]
                if builder_level == "album":
                    return [album]
                return [artist]

            def fetch_item(self, rk):
                return items_by_key[rk]

            _add_to_plex_map = Library._add_to_plex_map
            map_plex_ids = Library.map_plex_ids
            ensure_plex_map = Library.ensure_plex_map

        library = FakeMusicLibrary()
        monkeypatch.setattr(builder_module, "Track", FakeTrack)
        monkeypatch.setattr(builder_module, "Album", FakeAlbum)
        monkeypatch.setattr(builder_module, "Artist", FakeArtist)
        monkeypatch.setattr(builder_module, "logger", FakeLogger())

        track_builder = make_builder(library=library, libraries=[library], builder_level="track")
        track_builder.filter_and_save_items(
            [
                ("plex://track/5d07bc8c403c6402904a1b2c", "plex"),
                ("local://402", "plex"),
                (402, "ratingKey"),
            ]
        )

        assert track_builder.found_items == [matched_track, local_track]
        assert "plex://track/5d07bc8c403c6402904a1b2c" in library.plex_map
        assert "local://402" not in library.plex_map

        album_builder = make_builder(library=library, libraries=[library], builder_level="album")
        album_builder.filter_and_save_items([("plex://album/5d07bc8c403c6402904a1b2b", "plex")])
        assert album_builder.found_items == [album]
        assert "album" in library.plex_map_levels

        artist_builder = make_builder(library=library, libraries=[library], builder_level="artist")
        artist_builder.filter_and_save_items([("5d07bc8c403c6402904a1b2a", "plex")])
        assert artist_builder.found_items == [artist]
        assert "artist" in library.plex_map_levels

    @staticmethod
    def _tmdb_filter_builder(monkeypatch, tmdb_error):
        class FakeMovie:
            def __init__(self, rating_key):
                self.ratingKey = rating_key
                self.key = f"/library/metadata/{rating_key}"
                self.title = "Movie with stale TMDb GUID"

        logger = FakeLogger()
        monkeypatch.setattr(builder_module, "logger", logger)
        monkeypatch.setattr(builder_module, "Movie", FakeMovie)
        monkeypatch.setattr(builder_module.util, "item_title", lambda item: item.title)
        item = FakeMovie(101)
        library = SimpleNamespace(
            fetch_item=MagicMock(return_value=item),
            reload=lambda value: value,
            split=lambda method: (method, "", method),
            movie_rating_key_map={101: 1450305},
            show_rating_key_map={},
            is_movie=True,
        )
        get_movie = MagicMock(side_effect=tmdb_error)
        builder = make_builder(
            library=library,
            config=SimpleNamespace(TMDb=SimpleNamespace(get_movie=get_movie)),
            filters=[[("tmdb_keyword", ["aftercreditsstinger", "duringcreditsstinger"])]],
        )
        del builder.check_filters
        return builder, logger, get_movie

    def test_tmdb_filter_skips_notfound_item_at_debug_level(self, monkeypatch):
        builder, logger, get_movie = self._tmdb_filter_builder(monkeypatch, builder_module.tmdb.NotFound("TMDb movie is gone"))

        builder.filter_and_save_items([(101, "ratingKey")])

        get_movie.assert_called_once_with(1450305)
        assert builder.found_items == []
        assert builder.filtered_keys == {101: "Movie with stale TMDb GUID"}
        assert "TMDb movie is gone" in logger.debug_messages
        assert logger.error_messages == []

    def test_tmdb_filter_keeps_other_failures_as_errors(self, monkeypatch):
        builder, logger, get_movie = self._tmdb_filter_builder(monkeypatch, Failed("TMDb service failed"))

        builder.filter_and_save_items([(101, "ratingKey")])

        get_movie.assert_called_once_with(1450305)
        assert builder.found_items == []
        assert builder.filtered_keys == {101: "Movie with stale TMDb GUID"}
        assert "TMDb service failed" not in logger.debug_messages
        assert logger.error_messages == ["TMDb service failed"]

    def test_imdb_show_with_malformed_tmdb_tvdb_id_is_skipped_as_conversion_warning(self, monkeypatch):
        from modules.convert import Convert

        logger = FakeLogger()
        monkeypatch.setattr(builder_module, "logger", logger)
        library = SimpleNamespace(imdb_map={}, show_map={})
        converter = Convert.__new__(Convert)
        converter.cache = MagicMock()
        converter.cache.query_imdb_to_tmdb_map.return_value = (None, None, None)
        converter.cache.query_tmdb_to_tvdb_map.return_value = (None, None)
        converter.tmdb = MagicMock()
        converter.tmdb.convert_imdb_to.return_value = (12345, "show")
        converter.tmdb.convert_from.return_value = "tt3348258"
        builder = make_builder(
            builder_level="show",
            library=library,
            libraries=[library],
            config=SimpleNamespace(Convert=converter),
        )

        builder.filter_and_save_items([("tt3348258", "imdb")])

        assert builder.found_items == []
        assert builder.missing_shows == []
        assert logger.error_messages == []
        assert "Convert Warning: No TVDb ID found for TMDb ID '12345'" in logger.warning_messages

    def test_mdblist_value_prefetch_runs_after_standard_filters(self, monkeypatch):
        class FakeMovie:
            def __init__(self, rating_key):
                self.ratingKey = rating_key
                self.key = f"/library/metadata/{rating_key}"
                self.title = f"Movie {rating_key}"

        monkeypatch.setattr(builder_module, "logger", FakeLogger())
        monkeypatch.setattr(builder_module, "Movie", FakeMovie)
        monkeypatch.setattr(builder_module.util, "item_title", lambda item: item.title)
        items = {1: FakeMovie(1), 2: FakeMovie(2)}
        library = MagicMock()
        library.fetch_item.side_effect = lambda rating_key: items[rating_key]
        builder = make_builder(
            library=library,
            config=SimpleNamespace(Cache=None, get_service_lock=lambda key: contextlib.nullcontext()),
            value_filters=[("mdb_tomatoes_rating", "gte", 6.0)],
            check_filters=MagicMock(side_effect=[False, True]),
        )
        builder.check_value_filter = MagicMock(return_value=True)

        builder.filter_and_save_items([(1, "ratingKey"), (2, "ratingKey")])

        library.prefetch_mdblist.assert_called_once_with([items[2]])
        assert builder.check_filters.call_count == 2
        builder.check_value_filter.assert_called_once_with(items[2])
        assert builder.found_items == [items[2]]

    def test_ratingkey_items_respect_shared_ignore_ids(self, monkeypatch):
        monkeypatch.setattr(builder_module, "logger", FakeLogger())

        class FakeLibrary:
            def __init__(self):
                self.movie_map = {353546: [101]}
                self.show_map = {}
                self.imdb_map = {}
                self.fetch_calls = []

            def fetch_item(self, rating_key):
                self.fetch_calls.append(rating_key)
                raise AssertionError("fetch_item should not be called for ignored rating keys")

        builder = make_builder(
            library=FakeLibrary(),
            libraries=[FakeLibrary()],
            ignore_ids=[353546],
        )
        assert builder.filter_and_save_items([(101, "ratingKey")]) is None
        assert builder.found_items == []
        assert builder.library.fetch_calls == []

    def test_empty_ids_returns_none(self, monkeypatch):
        monkeypatch.setattr(builder_module, "logger", FakeLogger())
        builder = make_builder()
        assert builder.filter_and_save_items([]) is None

    def test_logs_missing_tvdb_season(self, monkeypatch):
        logger = FakeLogger()
        monkeypatch.setattr(builder_module, "logger", logger)
        builder = _episode_builder(FakeTVDbLibrary(FakeShow("Example Show")))
        assert builder.filter_and_save_items([("383275_2", "tvdb_season")]) is None
        assert builder.missing_parts == ["Example Show Season: 2 Missing"]
        assert any("tvdb_season:383275_2" in m for m in logger.warning_messages)
        assert "0 Episodes Expanded from 1 ID" in logger.info_messages
        assert "0 Unique Episodes Kept" in logger.info_messages

    def test_logs_missing_tvdb_episode(self, monkeypatch):
        logger = FakeLogger()
        monkeypatch.setattr(builder_module, "logger", logger)
        builder = _episode_builder(FakeTVDbLibrary(FakeShow("Example Show")))
        assert builder.filter_and_save_items([("383275_2_1", "tvdb_episode")]) is None
        assert builder.missing_parts == ["Example Show Season: 2 Episode: 1 Missing"]

    def test_expands_tvdb_season_into_episodes(self, monkeypatch):
        monkeypatch.setattr(builder_module, "logger", FakeLogger())
        monkeypatch.setattr(builder_module, "Episode", FakeEpisode)
        monkeypatch.setattr(builder_module.util, "item_title", lambda item: item.title)
        episodes = [FakeEpisode(201, "Episode 1"), FakeEpisode(202, "Episode 2")]
        builder = _episode_builder(FakeTVDbLibrary(FakeShow("Example Show", seasons={2: FakeSeason(episodes)})))
        builder.filter_and_save_items([("383275_2", "tvdb_season")])
        assert builder.found_items == episodes

    @pytest.mark.parametrize("playlist", [False, True])
    def test_expands_tmdb_season_into_playlist_or_collection_episodes(self, monkeypatch, playlist):
        monkeypatch.setattr(builder_module, "logger", FakeLogger())
        monkeypatch.setattr(builder_module, "Episode", FakeEpisode)
        monkeypatch.setattr(builder_module.util, "item_title", lambda item: item.title)
        episodes = [FakeEpisode(201, "Episode 1"), FakeEpisode(202, "Episode 2")]
        builder = _episode_builder(FakeTVDbLibrary(FakeShow("Agent Carter", seasons={1: FakeSeason(episodes)})))
        builder.playlist = playlist
        builder.config = SimpleNamespace(Convert=SimpleNamespace(tmdb_to_tvdb=MagicMock(return_value=383275)))

        builder.filter_and_save_items([("61550_1", "tmdb_season")])

        builder.config.Convert.tmdb_to_tvdb.assert_called_once_with(61550, fail=True)
        assert builder.found_items == episodes

    def test_deduplicates_episodes(self, monkeypatch):
        logger = FakeLogger()
        monkeypatch.setattr(builder_module, "logger", logger)
        monkeypatch.setattr(builder_module, "Episode", FakeEpisode)
        monkeypatch.setattr(builder_module.util, "item_title", lambda item: item.title)
        ep1 = FakeEpisode(201, "Episode 1")
        ep2 = FakeEpisode(202, "Episode 2")
        builder = _episode_builder(
            FakeTVDbLibrary(
                FakeShow("Example Show", seasons={2: FakeSeason([ep1, ep2])}, episodes={(2, 1): ep1}),
            )
        )
        builder.filter_and_save_items([("383275_2", "tvdb_season"), ("383275_2_1", "tvdb_episode")])
        assert "3 Episodes Expanded from 2 IDs" in logger.info_messages
        assert "2 Unique Episodes Kept" in logger.info_messages
        assert builder.found_items == [ep1, ep2]


@pytest.mark.parametrize("rating,expected", [(None, False), (0.0, True), (9.2, True)])
def test_top_badge_availability_filter_rejects_missing_rating(rating, expected, monkeypatch):
    monkeypatch.setattr("modules.builder.logger", FakeLogger())
    library = MagicMock()
    library.fetch_overlay_value.return_value = rating
    builder = make_builder(library=library, value_filters=[("silo_tomatoesaudience_rating", "gte", 0.0)])
    assert builder.check_value_filter(SimpleNamespace(title="Dune")) is expected


class TestLidarrMissingAlbums:
    def test_run_missing_sends_only_not_found_albums_and_skips_ambiguous_tracks_and_artists(self, monkeypatch):
        logger = FakeLogger()
        monkeypatch.setattr(builder_module, "logger", logger)
        recorded = []
        lidarr_fake = SimpleNamespace(add_missing=True, add_albums=lambda items: recorded.extend(items), add_artists=MagicMock())
        library = SimpleNamespace(name="Music", is_movie=False, is_show=False, is_music=True, Lidarr=lidarr_fake, add_missing=MagicMock())
        builder = make_builder(
            library=library,
            details={"show_missing": False, "show_filtered": False, "missing_only_released": False},
            do_report=False,
            missing_artists=[{"name": "Artist Only", "mbid": "aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa", "reason": "not found"}],
            missing_albums=[
                {"artist": "Artist A", "name": "Album A", "mbid": "11111111-1111-4111-8111-111111111111", "reason": "not found"},
                {"artist": "Artist D", "name": "Album D", "mbid": "44444444-4444-4444-8444-444444444444", "reason": "ambiguous"},
            ],
            missing_tracks=[
                {"artist": "Artist B", "album": "Album B", "name": "Track B", "mbid": "22222222-2222-4222-8222-222222222222", "reason": "not found"},
                {"artist": "Artist C", "album": "Album C", "name": "Track C", "mbid": "", "reason": "not found"},
            ],
        )

        assert builder.run_missing() == (0, 0)
        assert recorded == [("11111111-1111-4111-8111-111111111111", "Artist A - Album A")]
        lidarr_fake.add_artists.assert_not_called()

    def test_run_missing_skips_lidarr_when_add_missing_is_off_or_playlist_or_no_albums_missing(self, monkeypatch):
        monkeypatch.setattr(builder_module, "logger", FakeLogger())
        add_albums = MagicMock()
        library = SimpleNamespace(name="Music", is_movie=False, is_show=False, is_music=True, Lidarr=SimpleNamespace(add_missing=False, add_albums=add_albums))
        builder = make_builder(
            library=library,
            details={"show_missing": False, "show_filtered": False, "missing_only_released": False},
            missing_albums=[{"artist": "Artist A", "name": "Album A", "mbid": "11111111-1111-4111-8111-111111111111", "reason": "not found"}],
            missing_tracks=[],
            missing_artists=[],
        )
        builder.run_missing()
        add_albums.assert_not_called()

        library.Lidarr = SimpleNamespace(add_missing=True, add_albums=add_albums)
        builder.playlist = True
        builder.music_playlist = True
        builder.run_missing()
        add_albums.assert_not_called()

        builder.playlist = False
        builder.music_playlist = False
        builder.missing_albums = [{"artist": "Artist D", "name": "Album D", "mbid": "44444444-4444-4444-8444-444444444444", "reason": "ambiguous"}]
        builder.missing_tracks = [{"artist": "Artist B", "album": "Album B", "name": "Track B", "mbid": "22222222-2222-4222-8222-222222222222", "reason": "not found"}]
        builder.missing_artists = [{"name": "Artist Only", "mbid": "aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa", "reason": "not found"}]
        builder.run_missing()
        add_albums.assert_not_called()

    def test_run_missing_logs_lidarr_failures_for_album_collections(self, monkeypatch):
        logger = FakeLogger()
        monkeypatch.setattr(builder_module, "logger", logger)
        add_albums = MagicMock(side_effect=Failed("Lidarr Error: 500 Server Error"))
        library = SimpleNamespace(name="Music", is_movie=False, is_show=False, is_music=True, Lidarr=SimpleNamespace(add_missing=True, add_albums=add_albums))
        builder = make_builder(
            library=library,
            details={"show_missing": False, "show_filtered": False, "missing_only_released": False},
            missing_artists=[],
            missing_albums=[{"artist": "Artist A", "name": "Album A", "mbid": "11111111-1111-4111-8111-111111111111", "reason": "not found"}],
            missing_tracks=[],
        )

        assert builder.run_missing() == (0, 0)
        add_albums.assert_called_once_with([("11111111-1111-4111-8111-111111111111", "Artist A - Album A")])
        assert logger.error_messages == ["Lidarr Error: 500 Server Error"]

    def test_run_missing_does_not_call_lidarr_on_non_music_backends(self, monkeypatch):
        monkeypatch.setattr(builder_module, "logger", FakeLogger())
        add_albums = MagicMock()
        library = SimpleNamespace(name="Movies", is_movie=True, is_show=False, is_music=False, Lidarr=SimpleNamespace(add_missing=True, add_albums=add_albums))
        builder = make_builder(
            library=library,
            details={"show_missing": False, "show_filtered": False, "missing_only_released": False},
            missing_albums=[{"artist": "Artist A", "name": "Album A", "mbid": "11111111-1111-4111-8111-111111111111", "reason": "not found"}],
            missing_tracks=[],
            missing_artists=[],
        )
        builder.run_missing()
        add_albums.assert_not_called()

    def test_lidarr_add_missing_collection_override_and_do_missing(self, monkeypatch):
        monkeypatch.setattr(builder_module, "logger", FakeLogger())

        def make_music_library(add_missing, add_albums_mock):
            library = MagicMock()
            library.is_movie = False
            library.is_show = False
            library.is_music = True
            library.type = "Artist"
            library.mass_collection_mode = None
            library.minimum_items = 1
            library.collection_order = "release"
            library.default_collection_order = "release"
            library.sync_mode = "sync"
            library.show_missing = False
            library.show_missing_assets = False
            library.save_report = False
            library.Radarr = None
            library.Sonarr = None
            library.Lidarr = SimpleNamespace(add_missing=add_missing, add_albums=add_albums_mock)
            library.split.side_effect = lambda key: (key, "", key)
            library.get_collection.side_effect = Failed("Plex Error: Collection not found")
            return library

        config = MagicMock()
        config.no_report = False
        config.no_missing = False
        config.show_missing = False
        config.save_report = False
        config.Seerr = None

        sample_album = [{"artist": "Artist A", "name": "Album A", "mbid": "11111111-1111-4111-8111-111111111111", "reason": "not found"}]

        # Inherited from library setting
        inherited_on_mock = MagicMock()
        inherited_on = CollectionBuilder(config, MagicMock(), "Albums", {"builder_level": "album", "library_all": True}, library=make_music_library(True, inherited_on_mock))
        assert inherited_on.lidarr_details["add_missing"] is True
        assert inherited_on.do_missing is True

        inherited_off_mock = MagicMock()
        inherited_off = CollectionBuilder(config, MagicMock(), "Albums", {"builder_level": "album", "library_all": True}, library=make_music_library(False, inherited_off_mock))
        assert inherited_off.lidarr_details["add_missing"] is False
        assert inherited_off.do_missing is False

        # Per-collection opt-out when library add_missing is true
        opted_out_mock = MagicMock()
        opted_out = CollectionBuilder(config, MagicMock(), "Albums", {"builder_level": "album", "library_all": True, "lidarr_add_missing": False}, library=make_music_library(True, opted_out_mock))
        assert opted_out.lidarr_details["add_missing"] is False
        assert opted_out.do_missing is False
        opted_out.missing_albums = list(sample_album)
        opted_out.run_missing()
        opted_out_mock.assert_not_called()

        # Per-collection opt-in when library add_missing is false
        opted_in_mock = MagicMock()
        opted_in = CollectionBuilder(config, MagicMock(), "Albums", {"builder_level": "album", "library_all": True, "lidarr_add_missing": True}, library=make_music_library(False, opted_in_mock))
        assert opted_in.lidarr_details["add_missing"] is True
        assert opted_in.do_missing is True
        opted_in.missing_albums = list(sample_album)
        opted_in.run_missing()
        opted_in_mock.assert_called_once_with([("11111111-1111-4111-8111-111111111111", "Artist A - Album A")])

        # Non-album Music levels stay off even when library add_missing is true
        track_mock = MagicMock()
        track_builder = CollectionBuilder(config, MagicMock(), "Tracks", {"builder_level": "track", "library_all": True}, library=make_music_library(True, track_mock))
        assert track_builder.lidarr_details["add_missing"] is False
        assert track_builder.do_missing is False

        # Excluded from playlists, included in music and parts-collection attributes
        assert "lidarr_add_missing" not in playlist_attributes
        assert "lidarr_add_missing" in builder_module.music_attributes
        assert "lidarr_add_missing" in parts_collection_valid


class TestMDBListValueFilterPrefetch:
    def test_skips_items_with_fresh_overlay_values(self):
        cache = MagicMock()
        cache.query_overlay_value_cache.side_effect = [("7.5", False), (None, None)]
        library = MagicMock()
        first = SimpleNamespace(ratingKey=1)
        second = SimpleNamespace(ratingKey=2)
        builder = make_builder(
            config=SimpleNamespace(Cache=cache, MDBList=SimpleNamespace(limit=False)),
            library=library,
            value_filters=[("mdb_tomatoes_rating", "gte", 6.0)],
        )

        builder._prefetch_mdblist_value_filters([first, second])

        library.prefetch_mdblist.assert_called_once_with([second])

    def test_ignores_non_mdblist_value_filters(self):
        library = MagicMock()
        builder = make_builder(
            config=SimpleNamespace(Cache=None, MDBList=SimpleNamespace(limit=False)),
            library=library,
            value_filters=[("tmdb_rating", "gte", 6.0)],
        )

        builder._prefetch_mdblist_value_filters([SimpleNamespace(ratingKey=1)])

        library.prefetch_mdblist.assert_not_called()

    def test_skips_cache_work_after_mdblist_limit_is_reached(self):
        cache = MagicMock()
        library = MagicMock()
        builder = make_builder(
            config=SimpleNamespace(Cache=cache, MDBList=SimpleNamespace(limit=True)),
            library=library,
            value_filters=[("mdb_tomatoes_rating", "gte", 6.0)],
        )

        builder._prefetch_mdblist_value_filters([SimpleNamespace(ratingKey=1)])

        cache.query_overlay_value_cache.assert_not_called()
        library.prefetch_mdblist.assert_not_called()


class TestIMDbValueFilterPrefetch:
    def test_batches_items_whose_imdb_rating_is_not_cached(self):
        cache = MagicMock()
        cache.query_overlay_value_cache.side_effect = [("8.0", False), (None, None)]
        library = MagicMock()
        first = SimpleNamespace(ratingKey=1)
        second = SimpleNamespace(ratingKey=2)
        builder = make_builder(
            config=SimpleNamespace(Cache=cache),
            library=library,
            value_filters=[("imdb_rating", "gte", 6.0)],
        )

        builder._prefetch_imdb_value_filters([first, second])

        library.prefetch_imdb.assert_called_once_with([second], ratings=True)

    def test_prefetches_every_item_when_there_is_no_overlay_cache(self):
        library = MagicMock()
        items = [SimpleNamespace(ratingKey=1), SimpleNamespace(ratingKey=2)]
        builder = make_builder(
            config=SimpleNamespace(Cache=None),
            library=library,
            value_filters=[("imdb_rating", "gte", 6.0)],
        )

        builder._prefetch_imdb_value_filters(items)

        library.prefetch_imdb.assert_called_once_with(items, ratings=True)


# ═══════════════════════════════════════════════════════════════════════
# _log_episode_count
# ═══════════════════════════════════════════════════════════════════════


class TestLogEpisodeCount:
    def test_logs_total_only(self, monkeypatch):
        logger = FakeLogger()
        monkeypatch.setattr(builder_module, "logger", logger)
        builder = make_builder(builder_level="episode")
        builder._log_episode_count(5, expanded_total=5)
        assert "5 Episodes Expanded from 5 IDs" in logger.info_messages[0]

    def test_logs_with_expanded_and_unique(self, monkeypatch):
        logger = FakeLogger()
        monkeypatch.setattr(builder_module, "logger", logger)
        builder = make_builder(builder_level="episode")
        builder._log_episode_count(5, expanded_total=15, unique_total=10)
        assert "15 Episodes Expanded from 5 IDs" in logger.info_messages[0]
        assert "10 Unique Episodes Kept" in logger.info_messages[1]

    def test_skips_logging_for_non_episode_builders(self, monkeypatch):
        logger = FakeLogger()
        monkeypatch.setattr(builder_module, "logger", logger)
        builder = make_builder(builder_level="movie")
        builder._log_episode_count(5)
        assert logger.info_messages == []


# ═══════════════════════════════════════════════════════════════════════
# _textfile
# ═══════════════════════════════════════════════════════════════════════


class TestTextfile:
    def test_tautulli_builders_are_allowed_for_music_collections(self):
        assert "tautulli_popular" in builder_module.music_attributes
        assert "tautulli_top" in builder_module.music_attributes
        assert "tautulli_watched" in builder_module.music_attributes
        assert "tautulli_popular" in parts_collection_valid
        assert "tautulli_top" in parts_collection_valid
        assert builder_module._default_music_level({"tautulli_popular": True}) == "artist"
        assert builder_module._default_music_level({"tautulli_top": True}) == "album"

    def test_registers_multiple_files_as_single_builder(self):
        builder = make_builder()
        builder.config = SimpleNamespace(
            TextFile=SimpleNamespace(validate_file=lambda data: ["/tmp/priority.txt", "/tmp/overflow.txt"]),
        )
        builder._textfile("text_file", ["config/lists/priority.txt", "config/lists/overflow.txt"])
        assert builder.builders == [("text_file", ["/tmp/priority.txt", "/tmp/overflow.txt"])]

    def test_is_allowed_for_episode_or_season_collections(self):
        assert "text_file" in parts_collection_valid

    def test_registers_inline_text_without_file_validation(self):
        text_file = MagicMock()
        text_file.validate_text.return_value = ["tt1234567", 12345]
        builder = make_builder()
        builder.config = SimpleNamespace(TextFile=text_file)

        builder._textfile("text", ["tt1234567", 12345])

        assert builder.builders == [("text", ["tt1234567", 12345])]
        text_file.validate_text.assert_called_once_with(["tt1234567", 12345])
        text_file.validate_file.assert_not_called()

    def test_inline_text_supports_custom_sort_and_show_parts(self):
        assert "text" in custom_sort_builders
        assert "text" in parts_collection_valid

    def test_music_attributes_and_default_level_for_text_builders(self):
        for method in ("text", "text_file", "plex_id", "plex_rating_key"):
            assert method in builder_module.music_attributes
        assert builder_module._default_music_level({"text": "text"}) == "track"
        assert builder_module._default_music_level({"text_file": "text_file"}) == "track"
        assert builder_module._default_music_level({"plex_id": "plex_id"}) == "track"
        assert builder_module._default_music_level({"plex_rating_key": "plex_rating_key"}) == "track"

    @pytest.mark.parametrize(("extra", "expected_level"), [({}, "track"), ({"builder_level": "album"}, "album"), ({"builder_level": "artist"}, "artist")])
    def test_music_text_collection_defaults_to_track_and_honors_explicit_level(self, monkeypatch, extra, expected_level):
        monkeypatch.setattr(builder_module, "logger", FakeLogger())
        library = MagicMock()
        library.name = "Music"
        library.is_movie = False
        library.is_show = False
        library.is_music = True
        library.type = "Music"
        library.collections = []
        library.mass_collection_mode = None
        library.minimum_items = 1
        library.default_collection_order = None
        library.collection_order = "release"
        library.sync_mode = "sync"
        library.split.side_effect = lambda key: (key, "", key)
        library.get_collection.return_value = None
        config = MagicMock()
        config.no_report = True
        config.no_missing = True
        config.TextFile.validate_text.side_effect = lambda value: value

        definition = {"text": "Daft Punk - Discovery - Digital Love", **extra}
        builder = CollectionBuilder(config, MagicMock(), "Late Night", definition, library=library)

        assert builder.builder_level == expected_level
        assert builder.builders == [("text", "Daft Punk - Discovery - Digital Love")]

    @staticmethod
    def _make_music_library(get_all_fn, items_by_key):
        import types

        from modules.library import Library

        library = MagicMock()
        library.name = "Music"
        library.is_movie = False
        library.is_show = False
        library.is_music = True
        library.type = "Music"
        library.collections = []
        library.mass_collection_mode = None
        library.minimum_items = 1
        library.default_collection_order = None
        library.collection_order = "release"
        library.sync_mode = "sync"
        library.users = []
        library.account = SimpleNamespace(username="owner")
        library.ignore_ids = []
        library.ignore_imdb_ids = []
        library.split.side_effect = lambda key: (key, "", key)
        library.get_collection.return_value = None
        library.get_playlist.return_value = None
        library.plex_map = {}
        library.plex_map_levels = set()
        library.get_all.side_effect = get_all_fn
        library.fetch_item.side_effect = lambda rk: items_by_key[rk]
        library._add_to_plex_map = types.MethodType(Library._add_to_plex_map, library)
        library.map_plex_ids = types.MethodType(Library.map_plex_ids, library)
        library.ensure_plex_map = types.MethodType(Library.ensure_plex_map, library)
        return library

    def test_music_playlist_explicit_artist_level_resolves_artist_ids(self, monkeypatch):
        class FakeArtist:
            def __init__(self, rating_key, title, guid, mbid):
                self.ratingKey = rating_key
                self.key = f"/library/metadata/{rating_key}"
                self.title = title
                self.guid = guid
                self.guids = [SimpleNamespace(id=f"mbid://{mbid}")]

        class FakeTrack:
            def __init__(self, rating_key, title, guid):
                self.ratingKey = rating_key
                self.key = f"/library/metadata/{rating_key}"
                self.grandparentTitle = "Other Artist"
                self.parentTitle = "Other Album"
                self.title = title
                self.guid = guid
                self.guids = []

        plex_artist = FakeArtist(501, "Daft Punk", "plex://artist/5d07bc8c403c6402904a1b2a", "056e4f3e-d505-4dad-8ec1-d04f521cbb56")
        mbid_artist = FakeArtist(502, "Air", "plex://artist/5d07bc8c403c6402904a1b2b", "8f6bd1e4-fbe1-4f50-aa9b-94c450ec0f11")
        track = FakeTrack(503, "Digital Love", "plex://track/5d07bc8c403c6402904a1b2c")
        items_by_key = {501: plex_artist, 502: mbid_artist, 503: track}
        get_all_levels = []

        def get_all(builder_level=None):
            get_all_levels.append(builder_level)
            return [plex_artist, mbid_artist] if builder_level == "artist" else [track]

        monkeypatch.setattr(builder_module, "Artist", FakeArtist)
        monkeypatch.setattr(builder_module, "Track", FakeTrack)
        monkeypatch.setattr(builder_module, "logger", FakeLogger())
        library = self._make_music_library(get_all, items_by_key)
        config = MagicMock()
        config.no_report = True
        config.no_missing = True
        config.general = {"playlist_sync_to_users": "all", "playlist_exclude_users": []}
        config.TextFile.validate_text.side_effect = lambda value: value

        definition = {
            "builder_level": "artist",
            "text": "plex:5d07bc8c403c6402904a1b2a\nmbid:8f6bd1e4-fbe1-4f50-aa9b-94c450ec0f11",
        }
        builder = CollectionBuilder(config, MagicMock(), "Artist Playlist", definition, library=library, music_playlist=True)

        assert builder.builder_level == "artist"
        builder.filter_and_save_items(
            [
                ("5d07bc8c403c6402904a1b2a", "plex"),
                ("8f6bd1e4-fbe1-4f50-aa9b-94c450ec0f11", "music_mbid"),
            ]
        )

        assert builder.found_items == [plex_artist, mbid_artist]
        assert library.plex_map_levels == {"artist"}
        assert set(get_all_levels) == {"artist"}

    def test_show_playlist_builder_level_show_keeps_item_while_music_playlist_sets_artist(self, monkeypatch):
        monkeypatch.setattr(builder_module, "logger", FakeLogger())
        show_library = MagicMock()
        show_library.name = "TV Shows"
        show_library.is_movie = False
        show_library.is_show = True
        show_library.is_music = False
        show_library.type = "Show"
        show_library.collections = []
        show_library.mass_collection_mode = None
        show_library.minimum_items = 1
        show_library.default_collection_order = None
        show_library.collection_order = "release"
        show_library.sync_mode = "sync"
        show_library.users = []
        show_library.account = SimpleNamespace(username="owner")
        show_library.split.side_effect = lambda key: (key, "", key)
        show_library.get_collection.return_value = None
        show_library.get_playlist.return_value = None

        music_library = self._make_music_library(lambda builder_level=None: [], {})
        config = MagicMock()
        config.no_report = True
        config.no_missing = True
        config.general = {"playlist_sync_to_users": "all", "playlist_exclude_users": []}
        config.library_map = {"TV Shows": show_library}
        config.TextFile.validate_text.side_effect = lambda value: value

        show_playlist = CollectionBuilder(
            config,
            MagicMock(),
            "Show Playlist",
            {"libraries": "TV Shows", "builder_level": "show", "text": "tvdb:361702"},
        )
        assert show_playlist.playlist is True
        assert show_playlist.library is show_library
        assert show_playlist.builder_level == "item"

        show_collection = CollectionBuilder(
            config,
            MagicMock(),
            "Show Collection",
            {"builder_level": "show", "text": "tvdb:361702"},
            library=show_library,
        )
        assert show_collection.playlist is False
        assert show_collection.builder_level == "show"

        music_playlist = CollectionBuilder(
            config,
            MagicMock(),
            "Music Playlist",
            {"builder_level": "artist", "text": "plex:5d07bc8c403c6402904a1b2a"},
            library=music_library,
            music_playlist=True,
        )
        assert music_playlist.playlist is True
        assert music_playlist.music_playlist is True
        assert music_playlist.builder_level == "artist"

    def test_music_plex_id_and_rating_key_default_to_track_and_honor_explicit_artist_level(self, monkeypatch):
        class FakeArtist:
            def __init__(self, rating_key, title, guid):
                self.ratingKey = rating_key
                self.key = f"/library/metadata/{rating_key}"
                self.title = title
                self.guid = guid

        class FakeTrack:
            def __init__(self, rating_key, title, guid):
                self.ratingKey = rating_key
                self.key = f"/library/metadata/{rating_key}"
                self.title = title
                self.guid = guid

        artist = FakeArtist(601, "Daft Punk", "plex://artist/5d07bc8c403c6402904a1b2a")
        track = FakeTrack(602, "Digital Love", "plex://track/5d07bc8c403c6402904a1b2c")
        items_by_key = {601: artist, 602: track}

        def get_all(builder_level=None):
            return [track] if builder_level == "track" else [artist]

        monkeypatch.setattr(builder_module, "Artist", FakeArtist)
        monkeypatch.setattr(builder_module, "Track", FakeTrack)
        monkeypatch.setattr(builder_module, "logger", FakeLogger())
        config = MagicMock()
        config.no_report = True
        config.no_missing = True

        track_id_library = self._make_music_library(get_all, items_by_key)
        track_id_builder = CollectionBuilder(
            config,
            MagicMock(),
            "Track By Plex ID",
            {"plex_id": "plex://track/5d07bc8c403c6402904a1b2c"},
            library=track_id_library,
        )
        assert track_id_builder.builder_level == "track"
        track_id_builder.filter_and_save_items([("plex://track/5d07bc8c403c6402904a1b2c", "plex")])
        assert track_id_builder.found_items == [track]

        rating_key_library = self._make_music_library(get_all, items_by_key)
        rating_key_builder = CollectionBuilder(
            config,
            MagicMock(),
            "Track By Rating Key",
            {"plex_rating_key": 602},
            library=rating_key_library,
        )
        assert rating_key_builder.builder_level == "track"
        rating_key_builder.filter_and_save_items([(602, "ratingKey")])
        assert rating_key_builder.found_items == [track]

        artist_id_library = self._make_music_library(get_all, items_by_key)
        artist_id_builder = CollectionBuilder(
            config,
            MagicMock(),
            "Artist By Plex ID",
            {"builder_level": "artist", "plex_id": "plex://artist/5d07bc8c403c6402904a1b2a"},
            library=artist_id_library,
        )
        assert artist_id_builder.builder_level == "artist"
        artist_id_builder.filter_and_save_items([("plex://artist/5d07bc8c403c6402904a1b2a", "plex")])
        assert artist_id_builder.found_items == [artist]

    def test_value_filter_is_allowed_for_episode_overlays(self):
        assert "value_filter" in parts_collection_valid

    @pytest.mark.parametrize("method", ["mdblist_list", "mdblist_list_details"])
    def test_mdblist_list_is_allowed_for_episode_collections(self, method):
        assert method in parts_collection_valid

    @pytest.mark.parametrize(
        "method",
        [
            "flicklist_list",
            "flicklist_list_details",
            "flicklist_user_lists",
            "wetrakr_list",
            "wetrakr_list_details",
            "wetrakr_user_lists",
            "floppy_list",
            "floppy_list_details",
            "floppy_tracked",
        ],
    )
    def test_tracker_part_builders_are_allowed_for_season_and_episode_collections(self, method):
        # Both builder levels use this allowlist in CollectionBuilder's validation gate.
        assert method in parts_collection_valid

    @pytest.mark.parametrize("method", ["flicklist_watchlist", "wetrakr_tracking"])
    def test_unrelated_tracker_builders_remain_disallowed_for_part_collections(self, method):
        assert method not in parts_collection_valid

    def test_floppy_list_details_is_allowed_for_playlists(self):
        assert "floppy_list_details" in playlist_attributes


# ═══════════════════════════════════════════════
# Direct Plex ID builders
# ═══════════════════════════════════════════════


class TestDirectPlexBuilders:
    def test_normalizes_rating_key_scalar_and_list(self):
        builder = make_builder()
        builder._plex("plex_rating_key", 123)
        builder._plex("plex_rating_key", ["456", 789])
        assert builder.builders == [("plex_rating_key", [123]), ("plex_rating_key", [456, 789])]

    def test_normalizes_metadata_ids_and_guids(self):
        builder = make_builder()
        builder._plex("plex_id", ["63E3EEDD166819851638A316", "plex://episode/63e3eedd166819851638a317"])
        assert builder.builders == [("plex_id", ["63e3eedd166819851638a316", "plex://episode/63e3eedd166819851638a317"])]

    @pytest.mark.parametrize("method,value", [("plex_rating_key", "abc"), ("plex_id", "not-a-plex-id"), ("plex_id", None)])
    def test_rejects_invalid_values(self, method, value):
        builder = make_builder()
        with pytest.raises(builder_module.BuilderValidationError):
            builder._plex(method, value)

    def test_are_available_to_part_collections_but_not_custom_sort(self):
        for method in ["plex_id", "plex_rating_key"]:
            assert method in parts_collection_valid
            assert method not in custom_sort_builders


# ═══════════════════════════════════════════════════════════════════════
# Batched item labels
# ═══════════════════════════════════════════════════════════════════════


class BatchLabelLibrary:
    def __init__(self, section_id, batch_size=None):
        self.Plex = SimpleNamespace(key=section_id, batchMultiEdits=MagicMock(), editTags=MagicMock())
        self.plex_bulk_edit_batch_size = batch_size
        self.cached_items = {}
        self._save_multi_edits_with_retry = MagicMock()
        self.edit_tags = MagicMock()
        self.tag_edit = MagicMock()
        self.search = MagicMock(return_value=[])
        self.Radarr = None
        self.Sonarr = None
        self.is_movie = True
        self.is_show = False
        self.movie_rating_key_map = {}
        self.show_rating_key_map = {}

    @staticmethod
    def reload(item):
        return item

    @staticmethod
    def item_labels(item):
        return item.labels


def label_item(rating_key, labels=None, section_id=1, item_type="movie"):
    return SimpleNamespace(
        ratingKey=rating_key,
        title=f"Item {rating_key}",
        labels=[SimpleNamespace(tag=label) for label in labels or []],
        librarySectionID=section_id,
        type=item_type,
        locations=[],
    )


class TestBatchedItemLabels:
    @pytest.fixture(autouse=True)
    def _logger(self, monkeypatch):
        monkeypatch.setattr(builder_module, "logger", FakeLogger())

    def test_adds_labels_in_configured_batches(self):
        library = BatchLabelLibrary(1, batch_size=2)
        items = [label_item(i) for i in range(1, 6)]
        library.cached_items = {item.ratingKey: (item, True) for item in items}
        builder = make_builder(library=library, libraries=[library], items=items, item_details={"item_label": ["Favorite"]})

        builder.update_item_details()

        assert [call.args[0] for call in library.Plex.batchMultiEdits.call_args_list] == [items[:2], items[2:4], items[4:]]
        assert library.Plex.editTags.call_args_list == [
            (("label", "Favorite"), {"remove": False}),
            (("label", "Favorite"), {"remove": False}),
            (("label", "Favorite"), {"remove": False}),
        ]
        assert library._save_multi_edits_with_retry.call_count == 3
        assert library.cached_items == {}
        assert all(call.args[0] == "genre" for call in library.edit_tags.call_args_list)

    def test_removes_only_items_that_have_the_label(self):
        library = BatchLabelLibrary(1)
        first = label_item(1, ["Favorite", "Keep"])
        second = label_item(2, ["Keep"])
        builder = make_builder(library=library, libraries=[library], items=[first, second], item_details={"item_label.remove": ["Favorite"]})

        builder.update_item_details()

        library.Plex.batchMultiEdits.assert_called_once_with([first])
        library.Plex.editTags.assert_called_once_with("label", "Favorite", remove=True)
        library._save_multi_edits_with_retry.assert_called_once()

    def test_sync_groups_each_label_delta(self):
        library = BatchLabelLibrary(1)
        first = label_item(1, ["A", "B"])
        second = label_item(2, ["B", "C"])
        builder = make_builder(library=library, libraries=[library], items=[first, second], item_details={"item_label.sync": ["A", "C"]})

        builder.update_item_details()

        assert [call.args[0] for call in library.Plex.batchMultiEdits.call_args_list] == [[first], [second], [first, second]]
        assert library.Plex.editTags.call_args_list == [
            (("label", "C"), {"remove": False}),
            (("label", "A"), {"remove": False}),
            (("label", "B"), {"remove": True}),
        ]
        assert library._save_multi_edits_with_retry.call_count == 3

    def test_batches_non_item_label_removals_and_excludes_collection_items(self):
        library = BatchLabelLibrary(1)
        collection_item = label_item(1, ["Cleanup"])
        non_item = label_item(2, ["Keep", "Cleanup"])
        library.search.return_value = [collection_item, non_item]
        builder = make_builder(
            library=library,
            libraries=[library],
            items=[collection_item],
            item_details={"non_item_remove_label": ["Cleanup", "Not Present"]},
        )

        builder.update_item_details()

        library.search.assert_called_once_with(label=["Cleanup", "Not Present"], libtype="movie")
        library.Plex.batchMultiEdits.assert_called_once_with([non_item])
        library.Plex.editTags.assert_called_once_with("label", "Cleanup", remove=True)
        library._save_multi_edits_with_retry.assert_called_once()
        assert all(call.args[0] == "genre" for call in library.edit_tags.call_args_list)

    def test_separates_playlist_libraries_and_item_types(self):
        first_library = BatchLabelLibrary(1)
        second_library = BatchLabelLibrary(2)
        movie = label_item(1, section_id=1)
        episode = label_item(2, section_id=1, item_type="episode")
        other_movie = label_item(3, section_id=2)
        builder = make_builder(library=first_library, libraries=[first_library, second_library])

        builder._batch_item_label_edits({"add": {"Shared": [movie, episode, other_movie]}, "remove": {}})

        assert [call.args[0] for call in first_library.Plex.batchMultiEdits.call_args_list] == [[movie], [episode]]
        second_library.Plex.batchMultiEdits.assert_called_once_with([other_movie])
        assert first_library._save_multi_edits_with_retry.call_count == 2
        second_library._save_multi_edits_with_retry.assert_called_once()


# ═══════════════════════════════════════════════════════════════════════
# TMDb lookup resilience
# ═══════════════════════════════════════════════════════════════════════


class TestTmdbLookupResilience:
    def test_item_tmdb_season_titles_skips_tmdb_exception(self, monkeypatch):
        logger = FakeLogger()
        monkeypatch.setattr(builder_module, "logger", logger)
        season = SimpleNamespace(index=1, title="Old Title", editTitle=MagicMock())
        item = SimpleNamespace(ratingKey=1, title="Example Show", seasons=[season], locations=[])
        library = SimpleNamespace(
            reload=lambda value: value,
            item_labels=lambda value: [],
            edit_tags=lambda *args, **kwargs: None,
            query=lambda value: value,
            show_rating_key_map={1: 383275},
            movie_rating_key_map={},
            is_movie=False,
            is_show=True,
            Radarr=None,
            Sonarr=None,
        )
        builder = make_builder(
            library=library,
            libraries=[library],
            items=[item],
            item_details={"item_tmdb_season_titles": True},
            config=SimpleNamespace(
                Convert=SimpleNamespace(tvdb_to_tmdb=lambda tvdb_id: 987),
                TMDb=SimpleNamespace(get_show=MagicMock(side_effect=builder_module.TMDbException("boom"))),
            ),
        )

        builder.update_item_details()

        assert any("unable to load show TMDb ID 987" in message for message in logger.warning_messages)
        assert not season.editTitle.called

    def test_run_collections_again_skips_tmdb_exception_for_missing_movie(self, monkeypatch):
        logger = FakeLogger()
        monkeypatch.setattr(builder_module, "logger", logger)
        library = SimpleNamespace(
            movie_map={},
            show_map={},
            is_movie=False,
            is_show=False,
            get_collection=lambda name, force_search=True: SimpleNamespace(title=name),
            get_collection_name_and_items=lambda obj, smart_label_collection: (obj.title, []),
            alter_collection=lambda *args, **kwargs: None,
        )
        builder = make_builder(
            library=library,
            libraries=[library],
            name="Test Collection",
            Type="Collection",
            run_again_movies=[123],
            details={"show_missing": True},
            config=SimpleNamespace(TMDb=SimpleNamespace(get_movie=MagicMock(side_effect=builder_module.TMDbException("boom")))),
        )
        builder.send_notifications = MagicMock()

        builder.run_collections_again()

        assert any("unable to load movie TMDb ID 123" in message for message in logger.warning_messages)

    def test_run_collections_again_passes_item_list_to_alter_collection(self, monkeypatch):
        logger = FakeLogger()
        monkeypatch.setattr(builder_module, "logger", logger)
        movie = SimpleNamespace(ratingKey=500, title="Dune", year=2021, fields=[])
        alter_calls = []

        def fake_alter_collection(items, name, smart_label_collection=False):
            alter_calls.append((list(items), name, smart_label_collection))

        library = SimpleNamespace(
            movie_map={123: [500]},
            movie_rating_key_map={500: 123},
            show_map={},
            is_movie=True,
            is_show=False,
            get_collection=lambda name, force_search=True: SimpleNamespace(title=name),
            get_collection_name_and_items=lambda obj, smart_label_collection: (obj.title, []),
            fetch_item=MagicMock(return_value=movie),
            alter_collection=fake_alter_collection,
        )
        builder = make_builder(
            library=library,
            libraries=[library],
            name="Test Collection",
            Type="Collection",
            builder_level="movie",
            smart_label_collection=False,
            run_again_movies=[123],
            details={"show_missing": False},
        )
        builder.send_notifications = MagicMock()

        builder.run_collections_again()

        assert alter_calls == [([movie], "Test Collection", False)]
        builder.send_notifications.assert_called_once()


# ═══════════════════════════════════════════════════════════════════════
# TVDb outage resilience
# ═══════════════════════════════════════════════════════════════════════


class TestTvdbOutageResilience:
    def test_run_missing_stops_after_tvdb_circuit_opens(self, monkeypatch):
        logger = FakeLogger()
        monkeypatch.setattr(builder_module, "logger", logger)
        get_tvdb_obj = MagicMock(side_effect=builder_module.tvdb.CircuitOpen("TVDb circuit open"))
        library = SimpleNamespace(is_movie=False, is_show=True, is_music=False, Sonarr=None)
        builder = make_builder(
            library=library,
            config=SimpleNamespace(TVDb=SimpleNamespace(get_tvdb_obj=get_tvdb_obj)),
            is_playlist=False,
            missing_shows=[1, 2, 3],
            details={"show_missing": False, "show_filtered": False, "missing_only_released": False},
            run_again=False,
        )

        builder.run_missing()

        get_tvdb_obj.assert_called_once_with(1)
        assert logger.warning_messages == []


# ═══════════════════════════════════════════════════════════════════════
# update_item_details — rating batching
# ═══════════════════════════════════════════════════════════════════════


class TestRatingBatching:
    # Rating batching goes through the same per-library/per-type grouping as label batching (see TestBatchedItemLabels
    # / BatchLabelLibrary), so mixed-library playlists route through the right library's Plex connection.
    @staticmethod
    def _library(section_id=1):
        return SimpleNamespace(
            name="Test Library",
            Plex=SimpleNamespace(key=section_id, batchMultiEdits=MagicMock(), editField=MagicMock()),
            plex_bulk_edit_batch_size=None,
            cached_items={},
            _save_multi_edits_with_retry=MagicMock(),
            reload=lambda item: item,
            item_labels=lambda item: [],
            show_rating_key_map={},
            movie_rating_key_map={},
            is_movie=True,
            is_show=False,
            Radarr=None,
            Sonarr=None,
        )

    def test_only_items_needing_change_are_batched(self, monkeypatch):
        monkeypatch.setattr(builder_module, "logger", FakeLogger())
        library = self._library()
        needs_change = SimpleNamespace(ratingKey=1, title="Needs Change", rating=None, librarySectionID=1, type="movie")
        already_set = SimpleNamespace(ratingKey=2, title="Already Set", rating=5.5, librarySectionID=1, type="movie")
        builder = make_builder(
            library=library,
            libraries=[library],
            items=[needs_change, already_set],
            item_details={"item_critic_rating": 5.5},
        )

        builder.update_item_details()

        library.Plex.batchMultiEdits.assert_called_once_with([needs_change])
        library.Plex.editField.assert_called_once_with("rating", 5.5)
        library._save_multi_edits_with_retry.assert_called_once()

    def test_multiple_rating_attrs_batched_separately(self, monkeypatch):
        monkeypatch.setattr(builder_module, "logger", FakeLogger())
        library = self._library()
        item = SimpleNamespace(ratingKey=1, title="Example", rating=None, userRating=None, librarySectionID=1, type="movie")
        builder = make_builder(
            library=library,
            libraries=[library],
            items=[item],
            item_details={"item_critic_rating": 5.5, "item_user_rating": 7.0},
        )

        builder.update_item_details()

        assert library.Plex.editField.call_args_list == [
            (("rating", 5.5),),
            (("userRating", 7.0),),
        ]
        assert library._save_multi_edits_with_retry.call_count == 2

    def test_no_items_need_change_skips_batch_call(self, monkeypatch):
        monkeypatch.setattr(builder_module, "logger", FakeLogger())
        library = self._library()
        item = SimpleNamespace(ratingKey=1, title="Already Set", rating=5.5, librarySectionID=1, type="movie")
        builder = make_builder(
            library=library,
            libraries=[library],
            items=[item],
            item_details={"item_critic_rating": 5.5},
        )

        builder.update_item_details()

        library.Plex.batchMultiEdits.assert_not_called()
        library.Plex.editField.assert_not_called()

    def test_separates_playlist_libraries_for_ratings(self, monkeypatch):
        monkeypatch.setattr(builder_module, "logger", FakeLogger())
        first_library = self._library(section_id=1)
        second_library = self._library(section_id=2)
        first_item = SimpleNamespace(ratingKey=1, title="First", rating=None, librarySectionID=1, type="movie")
        second_item = SimpleNamespace(ratingKey=2, title="Second", rating=None, librarySectionID=2, type="movie")
        builder = make_builder(
            library=first_library,
            libraries=[first_library, second_library],
            items=[first_item, second_item],
            item_details={"item_critic_rating": 5.5},
        )

        builder.update_item_details()

        first_library.Plex.batchMultiEdits.assert_called_once_with([first_item])
        second_library.Plex.batchMultiEdits.assert_called_once_with([second_item])


# ═══════════════════════════════════════════════════════════════════════
# sort_collection
# ═══════════════════════════════════════════════════════════════════════


def _longest_increasing_length(values):
    """Plain O(n^2) reference for the number of items a minimal sort leaves in place."""
    lengths = []
    for i, value in enumerate(values):
        lengths.append(1 + max((lengths[j] for j in range(i) if values[j] < value), default=0))
    return max(lengths, default=0)


class TestSortCollection:
    def _library(self, move_side_effect=None):
        library = MagicMock()
        library.moveItem = MagicMock(side_effect=move_side_effect)
        library.query = MagicMock(side_effect=lambda method: method())
        return library

    def _items(self, count):
        return [SimpleNamespace(ratingKey=key, title=f"Item {key}") for key in range(1, count + 1)]

    def _playlist_builder(self, library, items, obj):
        return make_builder(playlist=True, Type="Playlist", obj=obj, library=library, custom_sort="custom.asc", found_items=items, items=list(reversed(items)))

    def test_issue_2265_playlist_ids_are_refreshed_before_moving(self, monkeypatch):
        """Regression test for #2265. update_item_details() blanks the playlistItemID plexapi
        caches for each item, so every move went to /playlists/<id>/items/None/move."""
        monkeypatch.setattr(builder_module, "logger", FakeLogger())
        calls = []
        playlist = SimpleNamespace(reload=lambda: calls.append("reload"))
        library = self._library()
        library.moveItem.side_effect = lambda *args: calls.append("move")
        items = self._items(2)

        self._playlist_builder(library, items, playlist).sort_collection()

        assert calls[0] == "reload"
        assert "move" in calls

    def test_a_copy_taken_after_sorting_sees_the_post_move_order(self, monkeypatch):
        monkeypatch.setattr(builder_module, "logger", FakeLogger())
        items = self._items(3)
        server_order = list(reversed(items))
        cached_order = list(server_order)

        def move(_obj, item, after):
            server_order.remove(item)
            server_order.insert(0 if after is None else server_order.index(after) + 1, item)

        playlist = SimpleNamespace(reload=lambda: cached_order.__setitem__(slice(None), server_order))
        library = self._library(move_side_effect=move)
        builder = make_builder(playlist=True, Type="Playlist", obj=playlist, library=library, custom_sort="custom.asc", found_items=items, items=list(cached_order))

        builder.sort_collection()

        assert server_order == items
        assert cached_order == items, "copyToUser() reads this cache, so a synced user would get the pre-sort order"

    def test_a_sort_where_every_move_failed_does_not_reload_a_second_time(self, monkeypatch):
        monkeypatch.setattr(builder_module, "logger", FakeLogger())
        playlist = MagicMock()
        items = self._items(2)
        builder = self._playlist_builder(self._library(move_side_effect=Failed("nope")), items, playlist)

        builder.sort_collection()

        assert playlist.reload.call_count == 1

    def test_does_not_reload_again_when_nothing_moved(self, monkeypatch):
        monkeypatch.setattr(builder_module, "logger", FakeLogger())
        playlist = MagicMock()
        items = self._items(2)
        builder = make_builder(playlist=True, Type="Playlist", obj=playlist, library=self._library(), custom_sort="custom.asc", found_items=items, items=items)

        builder.sort_collection()

        assert playlist.reload.call_count == 1

    def _sort_on_server(self, monkeypatch, wanted, server_order):
        """Run sort_collection against a simulated server list and return the moves it made."""
        monkeypatch.setattr(builder_module, "logger", FakeLogger())
        moves = []

        def move(_obj, item, after):
            moves.append(item.ratingKey)
            server_order.remove(item)
            server_order.insert(0 if after is None else server_order.index(after) + 1, item)

        library = self._library(move_side_effect=move)
        library.sort_collection_items = None  # Plex has no native sort, so Kometa moves items one by one
        builder = make_builder(obj=MagicMock(), library=library, custom_sort="custom.asc", found_items=wanted, items=list(server_order))
        builder.sort_collection()
        return moves

    def test_a_new_item_in_the_middle_of_a_long_list_is_moved_alone(self, monkeypatch):
        items = self._items(600)
        new_item = items[100]
        server_order = [item for item in items if item is not new_item] + [new_item]

        moves = self._sort_on_server(monkeypatch, items, server_order)

        assert server_order == items
        assert moves == [new_item.ratingKey], "every item after the new one used to be moved one by one"

    def test_random_orders_end_up_sorted_with_the_fewest_moves(self, monkeypatch):
        rng = random.Random(3984)
        for _ in range(200):
            items = self._items(rng.randint(0, 40))
            server_order = list(items)
            rng.shuffle(server_order)
            new_items = rng.sample(items, rng.randint(0, len(items)))
            server_order = [item for item in server_order if item not in new_items] + new_items
            unmoved = _longest_increasing_length([server_order.index(item) for item in items])

            moves = self._sort_on_server(monkeypatch, items, server_order)

            assert server_order == items
            assert len(moves) == len(items) - unmoved

    def test_repeated_items_or_unsorted_extras_fall_back_to_position_by_position(self):
        first, second = self._items(2)
        extra = SimpleNamespace(ratingKey=99, title="Extra")

        assert _items_to_move([first, second, first], [second, first, first]) is None
        assert _items_to_move([first, second], [first, extra, second]) is None
        assert _items_to_move([first, second], [second, first]) == {0}
        assert _items_to_move([first, second], []) == {0, 1}

    def test_items_not_in_the_sort_order_still_end_up_after_the_sorted_items(self, monkeypatch):
        items = self._items(4)
        extra = SimpleNamespace(ratingKey=99, title="Extra")
        server_order = [items[0], extra, items[1], items[2], items[3]]

        self._sort_on_server(monkeypatch, items, server_order)

        assert server_order == [*items, extra]

    def _chart_builder(self, library, order, items):
        # Found in the order the library returned them, ranked 3, 1, 2 on the chart.
        return make_builder(
            obj=MagicMock(),
            library=library,
            custom_sort=order,
            details={"collection_order": order},
            builders=[("spotify_chart", {})],
            spotify_chart_order={items[0].ratingKey: 3, items[1].ratingKey: 1, items[2].ratingKey: 2},
            found_items=items,
            items=list(items),
        )

    @pytest.mark.parametrize("order", ["custom", "custom.desc"])
    def test_chart_collections_reach_a_native_sort_in_chart_order(self, monkeypatch, order):
        monkeypatch.setattr(builder_module, "logger", FakeLogger())
        items = self._items(3)
        library = self._library()

        self._chart_builder(library, order, items).sort_collection()

        library.sort_collection_items.assert_called_once()
        _obj, sorted_items, passed_order = library.sort_collection_items.call_args.args
        assert [item.ratingKey for item in sorted_items] == [2, 3, 1]
        assert passed_order == order, "the native sort applies custom.desc itself"

    @pytest.mark.parametrize(("order", "expected"), [("custom", [2, 3, 1]), ("custom.desc", [1, 3, 2])])
    def test_chart_collections_on_plex_are_moved_into_chart_order(self, monkeypatch, order, expected):
        monkeypatch.setattr(builder_module, "logger", FakeLogger())
        items = self._items(3)
        server_order = list(items)

        def move(_obj, item, after):
            server_order.remove(item)
            server_order.insert(0 if after is None else server_order.index(after) + 1, item)

        library = self._library(move_side_effect=move)
        library.sort_collection_items = None

        self._chart_builder(library, order, items).sort_collection()

        assert [item.ratingKey for item in server_order] == expected

    def test_does_not_reload_a_collection(self, monkeypatch):
        monkeypatch.setattr(builder_module, "logger", FakeLogger())
        collection = MagicMock()
        items = self._items(2)
        builder = make_builder(obj=collection, library=self._library(), custom_sort="custom.asc", found_items=items, items=list(reversed(items)))

        builder.sort_collection()

        collection.reload.assert_not_called()


# ═══════════════════════════════════════════════════════════════════════
# delete
# ═══════════════════════════════════════════════════════════════════════


class TestDelete:
    def test_deletes_and_skips_notifications(self):
        class FakeLibrary:
            def __init__(self):
                self.deleted_items = []
                self.reloaded_items = []
                self.webhook_calls = 0

                class _Webhooks:
                    def __init__(self, outer):
                        self.outer = outer

                    def collection_hooks(self, *args, **kwargs):
                        self.outer.webhook_calls += 1

                self.Webhooks = _Webhooks(self)

            def delete_collection(self, item):
                self.deleted_items.append(item)

            def item_reload(self, item):
                self.reloaded_items.append(item)

        builder = make_builder(
            library=FakeLibrary(),
            obj=SimpleNamespace(title="Test Collection"),
            details={"changes_webhooks": True},
        )
        assert builder.delete() == "Collection Test Collection deleted"
        builder.send_notifications()
        assert builder.deleted is True
        assert builder.library.deleted_items == [builder.obj]
        assert builder.library.webhook_calls == 0

    def test_smart_label_collection_removes_labels_before_delete(self):
        items = [SimpleNamespace(title="First"), SimpleNamespace(title="Second")]
        library = MagicMock()
        library.search.return_value = items
        builder = make_builder(
            library=library,
            name="Smart",
            smart_label_collection=True,
            obj=SimpleNamespace(title="Smart"),
        )

        assert builder.delete() == "Collection Smart deleted"

        library.search.assert_called_once_with(label="Smart", libtype="movie")
        assert library.edit_tags.call_args_list == [
            (("label", items[0]), {"remove_tags": "Smart"}),
            (("label", items[1]), {"remove_tags": "Smart"}),
        ]
        library.delete_collection.assert_called_once_with(builder.obj)
        assert builder.deleted is True

    def test_no_obj_returns_empty_string(self):
        builder = make_builder(obj=None)
        assert builder.delete() == ""


# ═══════════════════════════════════════════════════════════════════════
# update_smart_filter
# ═══════════════════════════════════════════════════════════════════════


class TestUnsupportedPoster:
    @pytest.mark.parametrize("attribute", ["kometa_poster", "pmm_poster", "KOMETA_POSTER", "PMM_POSTER"])
    @pytest.mark.parametrize("value", [None, {"background_color": "#0B1F3A", "components": [{"text": "WEEK 7"}]}])
    def test_ignores_unsupported_poster_and_preserves_supported_poster(self, monkeypatch, attribute, value):
        logger = FakeLogger()
        monkeypatch.setattr(builder_module, "logger", logger)
        renderer = MagicMock(side_effect=AssertionError("Unsupported poster renderer must not run"))
        monkeypatch.setattr(builder_module, "KometaImage", renderer)
        library = MagicMock()
        library.is_movie = False
        library.is_show = True
        library.is_music = False
        library.type = "Show"
        library.mass_collection_mode = None
        library.minimum_items = 1
        library.collection_order = "release"
        library.sync_mode = "sync"
        library.split.side_effect = lambda key: (key, "", key)
        library.smart_label_check.return_value = True
        library.get_collection.return_value = SimpleNamespace(title="Week 7", smart=True)
        filter_url = "?type=2&sort=originallyAvailableAt:desc&label=123"
        library.smart_filter.return_value = filter_url
        library.fetchItems.return_value = []
        config = MagicMock()
        config.no_report = True
        config.no_missing = True
        monkeypatch.setattr(CollectionBuilder, "build_filter", lambda *args, **kwargs: (2, "Label filter", filter_url))
        poster_url = "https://example.com/poster.png"

        builder = CollectionBuilder(config, MagicMock(), "Week 7", {"smart_label": "release.desc", "library_all": True, attribute: value, "url_poster": poster_url}, library=library)

        assert logger.error_messages == [f"Collection Error: {attribute.lower()} is not supported and will be ignored. Use file_poster, url_poster, or an asset directory instead."]
        assert builder.posters == {"url_poster": poster_url}
        assert builder.builders == [("library_all", "show")]
        renderer.assert_not_called()


class TestUpdateSmartFilter:
    """Regression coverage for the "Metadata: Smart Collection updated to None" log line."""

    @pytest.mark.parametrize("member_count", [0, 10], ids=["empty", "populated"])
    def test_initialization_preserves_smart_label_filter_and_member_count(self, monkeypatch, member_count):
        monkeypatch.setattr(builder_module, "logger", FakeLogger())
        library = MagicMock()
        library.is_movie = False
        library.is_show = True
        library.is_music = False
        library.type = "Show"
        library.mass_collection_mode = None
        library.minimum_items = 1
        library.collection_order = "release"
        library.sync_mode = "sync"
        library.split.side_effect = lambda key: (key, "", key)
        library.smart_label_check.return_value = True
        library.get_collection.return_value = SimpleNamespace(title="Streaming Shows", smart=True)
        filter_url = "?type=2&sort=originallyAvailableAt:desc&label=123"
        library.smart_filter.return_value = filter_url
        library.fetchItems.return_value = [SimpleNamespace(ratingKey=i) for i in range(member_count)]
        config = MagicMock()
        config.no_report = True
        config.no_missing = True
        monkeypatch.setattr(CollectionBuilder, "build_filter", lambda *args, **kwargs: (2, "Label filter", filter_url))

        builder = CollectionBuilder(config, MagicMock(), "Streaming Shows", {"smart_label": "release.desc", "library_all": True}, library=library)

        assert builder.smart_label_url == filter_url
        assert builder.beginning_count == member_count
        library.fetchItems.assert_called_once_with(filter_url)
        library.update_smart_collection.assert_not_called()

    @staticmethod
    def _library(existing_filter):
        library = MagicMock()
        library.smart_filter.return_value = existing_filter
        return library

    def test_bug_smart_label_none_filter_does_not_overwrite_the_collection(self, monkeypatch):
        """Regression for the "Metadata: Smart Collection updated to None" log line — a smart_label
        collection resolves smart_label_url to None whenever its label isn't in Plex (e.g. the labelled
        items are gone), and __init__ sent that None as the collection's new filter:
        update_smart_collection(obj, None) -> build_smart_filter(None) -> `.../allNone`.
        See CollectionBuilder.update_smart_filter() in modules/builder.py.
        """
        monkeypatch.setattr(builder_module, "logger", FakeLogger())
        library = self._library("?label=Newly+Released&sort=random")
        builder = make_builder(library=library, obj=SimpleNamespace(title="Newly Released"), smart_label_collection=True, smart_url=None, smart_label_url=None)

        builder.update_smart_filter(None)

        library.smart_filter.assert_not_called()
        library.update_smart_collection.assert_not_called()

    def test_unchanged_filter_is_not_rewritten(self, monkeypatch):
        monkeypatch.setattr(builder_module, "logger", FakeLogger())
        library = self._library("?label=Newly+Released&sort=random")
        builder = make_builder(
            library=library,
            obj=SimpleNamespace(title="Newly Released"),
            smart_label_collection=True,
            smart_url=None,
            smart_label_url="?label=Newly+Released&sort=random",
        )

        builder.update_smart_filter(builder.smart_label_url)

        library.update_smart_collection.assert_not_called()

    def test_changed_filter_updates_the_existing_collection(self, monkeypatch):
        logger = FakeLogger()
        monkeypatch.setattr(builder_module, "logger", logger)
        library = self._library("?label=Newly+Released&sort=titleSort")
        obj = SimpleNamespace(title="Newly Released")
        builder = make_builder(
            library=library,
            obj=obj,
            smart_label_collection=True,
            smart_url=None,
            smart_label_url="?label=Newly+Released&sort=random",
        )

        builder.update_smart_filter(builder.smart_label_url)

        library.update_smart_collection.assert_called_once_with(obj, "?label=Newly+Released&sort=random")
        assert logger.info_messages == ["Metadata: Smart Collection updated to ?label=Newly+Released&sort=random"]

    def test_collection_that_does_not_exist_yet_is_skipped(self, monkeypatch):
        monkeypatch.setattr(builder_module, "logger", FakeLogger())
        library = self._library(None)
        builder = make_builder(library=library, obj=None, smart_url="?label=Newly+Released&sort=random")

        builder.update_smart_filter(builder.smart_url)

        library.smart_filter.assert_not_called()
        library.update_smart_collection.assert_not_called()


# ═══════════════════════════════════════════════════════════════════════
# gather_ids
# ═══════════════════════════════════════════════════════════════════════


class TestGatherIds:
    @pytest.mark.parametrize(("playlist", "is_movie"), [(False, True), (True, None)])
    def test_dispatches_inline_text_builder_with_library_context(self, playlist, is_movie):
        text_file = MagicMock()
        text_file.get_text_ids.return_value = [(12345, "tmdb")]
        library = SimpleNamespace(type="Movie", is_movie=True)
        builder = make_builder(
            config=SimpleNamespace(Cache=None, TextFile=text_file, get_service_lock=lambda key: contextlib.nullcontext()),
            library=library,
            playlist=playlist,
            details={"cache_builders": 0},
        )

        assert builder.gather_ids("text", [12345]) == [(12345, "tmdb")]
        text_file.get_text_ids.assert_called_once_with([12345], is_movie)

    def test_dispatches_music_text_builders_only_when_every_library_is_music(self):
        text_file = MagicMock()
        text_file.get_text_ids.return_value = [(12345, "ratingKey")]
        text_file.get_ids.return_value = [(12345, "ratingKey")]
        music_library = SimpleNamespace(type="Music", is_movie=False, is_music=True)
        movie_library = SimpleNamespace(type="Movie", is_movie=True, is_music=False)

        music_builder = make_builder(
            config=SimpleNamespace(Cache=None, TextFile=text_file, get_service_lock=lambda key: contextlib.nullcontext()),
            library=music_library,
            libraries=[music_library],
            playlist=True,
            details={"cache_builders": 0},
        )
        assert music_builder.gather_ids("text", [12345]) == [(12345, "ratingKey")]
        text_file.get_text_ids.assert_called_once_with([12345], None, is_music=True)
        assert music_builder.gather_ids("text_file", "tracks.txt") == [(12345, "ratingKey")]
        text_file.get_ids.assert_called_once_with("tracks.txt", None, is_music=True)

        text_file.reset_mock()
        text_file.get_text_ids.return_value = [(12345, "number")]
        mixed_builder = make_builder(
            config=SimpleNamespace(Cache=None, TextFile=text_file, get_service_lock=lambda key: contextlib.nullcontext()),
            library=music_library,
            libraries=[music_library, movie_library],
            playlist=True,
            details={"cache_builders": 0},
        )
        assert mixed_builder.gather_ids("text", [12345]) == [(12345, "number")]
        text_file.get_text_ids.assert_called_once_with([12345], None)

    def test_dispatches_tracearr_builder(self):
        tracearr = MagicMock()
        tracearr.get_rating_keys.return_value = [(101, "ratingKey")]
        library = SimpleNamespace(Tracearr=tracearr)
        builder = make_builder(
            config=SimpleNamespace(Cache=None, get_service_lock=lambda key: contextlib.nullcontext()),
            library=library,
            libraries=[library],
            playlist=False,
            details={"cache_builders": 0},
        )
        value = {"list_type": "history", "list_days": 30, "list_size": 10, "list_minimum": 0}

        assert builder.gather_ids("tracearr_history", value) == [(101, "ratingKey")]
        tracearr.get_rating_keys.assert_called_once_with(value)

    def test_playlist_queries_tracearr_server_once_for_movie_and_show_libraries(self):
        first_connector = MagicMock(api="http://tracearr/api/v1/public", server_id="tracearr-server-1")
        first_connector.get_rating_keys.return_value = [(101, "tmdb")]
        first_server = SimpleNamespace(machineIdentifier="plex-server-1")
        first_connector.library = SimpleNamespace(PlexServer=first_server)

        movie_library = SimpleNamespace(Tracearr=first_connector, PlexServer=first_server)
        show_library = SimpleNamespace(Tracearr=first_connector, PlexServer=first_server)
        libraries = [movie_library, show_library]
        builder = make_builder(
            config=SimpleNamespace(Cache=None, get_service_lock=lambda key: contextlib.nullcontext()),
            library=movie_library,
            libraries=libraries,
            playlist=True,
            details={"cache_builders": 0},
        )
        value = {"list_type": "history", "list_days": 30, "list_size": 10, "list_minimum": 0}

        assert builder.gather_ids("tracearr_history", value) == [(101, "tmdb")]
        first_connector.get_rating_keys.assert_called_once_with(value, is_playlist=True, libraries=[movie_library, show_library])

    def test_playlist_rejects_multiple_tracearr_servers(self):
        first_server = SimpleNamespace(machineIdentifier="plex-server-1")
        first_connector = MagicMock(api="http://tracearr/api/v1/public", server_id="tracearr-server-1")
        first_connector.library = SimpleNamespace(PlexServer=first_server)
        second_server = SimpleNamespace(machineIdentifier="plex-server-2")
        second_connector = MagicMock(api="http://tracearr/api/v1/public", server_id="tracearr-server-2")
        second_connector.library = SimpleNamespace(PlexServer=second_server)
        libraries = [
            SimpleNamespace(Tracearr=first_connector, PlexServer=first_server),
            SimpleNamespace(Tracearr=second_connector, PlexServer=second_server),
        ]
        builder = make_builder(
            config=SimpleNamespace(Cache=None, get_service_lock=lambda key: contextlib.nullcontext()),
            library=libraries[0],
            libraries=libraries,
            playlist=True,
            details={"cache_builders": 0},
        )

        with pytest.raises(Failed, match="only combine libraries from one Plex server"):
            builder.gather_ids(
                "tracearr_history",
                {"list_type": "history", "list_days": 30, "list_size": 10, "list_minimum": 0},
            )


class TestGatherIdsCache:
    """Real cache database and ID conversion; only the services and the library are stand-ins."""

    @pytest.fixture
    def config(self, tmp_path, monkeypatch):
        from modules import cache as cache_module
        from modules import convert as convert_module
        from modules.cache import Cache
        from modules.convert import Convert

        for module in (builder_module, cache_module, convert_module):
            monkeypatch.setattr(module, "logger", FakeLogger())
        convert = Convert.__new__(Convert)
        convert._anilist_to_anidb = {1: 10}
        convert._mal_to_anidb = {2: 10}
        convert._anidb_to_imdb = convert._anidb_to_tmdb_movie = {}
        convert._anidb_to_tvdb = {10: 12345}
        services = {name: MagicMock() for name in ("AniDB", "AniList", "MyAnimeList", "YamTrack", "Floppy", "TMDb")}
        services["AniDB"].get_anidb_ids.return_value = [10]
        services["AniList"].get_anilist_ids.return_value = [1]
        services["MyAnimeList"].get_mal_ids.return_value = [2]
        services["YamTrack"].get_tracked_ids.side_effect = lambda *args: ([], [2])
        services["Floppy"].get_tracked_ids.side_effect = lambda *args, **kwargs: ([], [2])
        services["TMDb"].get_tmdb_ids.return_value = [(550, "tmdb")]
        return SimpleNamespace(Cache=Cache(str(tmp_path / "config.yml"), 60), Convert=convert, get_service_lock=lambda key: contextlib.nullcontext(), **services)

    @staticmethod
    def library(name, server="plex-server-1", kind="plex", section=None, anime_key=None, **attrs):
        library = SimpleNamespace(
            name=name,
            original_mapping_name=name,
            type="Show",
            is_movie=False,
            server=SimpleNamespace(type_name=kind, url=f"http://{server}", token="server-token"),
            Plex=SimpleNamespace(key=section or f"section of {name}"),
            anidb_map={10: anime_key} if anime_key else {},
            mal_map={},
            has_schedule_scope=False,
        )
        # Only Plex libraries have a PlexServer.
        if kind == "plex":
            library.PlexServer = SimpleNamespace(machineIdentifier=server)
        for key, value in attrs.items():
            setattr(library, key, value)
        return library

    @staticmethod
    def gather(config, method, *libraries, value="value", playlist=False, target_keys=None):
        builder = make_builder(config=config, library=libraries[0], libraries=list(libraries), playlist=playlist, tmdb_region=None, spotify_chart_order={}, details={"cache_builders": 1})
        return builder.gather_ids(method, value, target_keys=target_keys)

    @pytest.mark.parametrize("method", ["anidb_id", "anilist_popular", "mal_popular", "yamtrack_tracked", "floppy_tracked"])
    @pytest.mark.parametrize(
        "second",
        [{"name": "Anime 2"}, {"name": "Anime", "server": "plex-server-2"}, {"name": "Anime 2", "server": "jellyfin", "kind": "jellyfin"}],
        ids=["same server", "same name on another server", "jellyfin"],
    )
    def test_anime_list_matches_the_items_of_each_library(self, config, method, second):
        first_library = self.library("Anime", anime_key="101")
        second_library = self.library(**second, anime_key="202")
        # The second round comes from the cache.
        for _ in range(2):
            assert self.gather(config, method, first_library) == [("101", "ratingKey")]
            assert self.gather(config, method, second_library) == [("202", "ratingKey")]
        # A library without its own match gets the ID it can look up, not the item of another library.
        assert self.gather(config, method, self.library("Shows")) == [(12345, "tvdb")]

    @pytest.mark.parametrize(
        "method, connector, function",
        [
            ("library_all", None, "get_rating_keys"),
            ("library_search", None, "get_rating_keys"),
            ("tautulli_popular", "Tautulli", "get_rating_keys"),
            ("tracearr_popular", "Tracearr", "get_rating_keys"),
            ("radarr_all", "Radarr", "get_tmdb_ids"),
            ("sonarr_all", "Sonarr", "get_tvdb_ids"),
            ("lidarr_all", "Lidarr", "get_mbid_ids"),
        ],
    )
    def test_library_connections_keep_their_own_results(self, config, method, connector, function):
        libraries = []
        for name, found in (("HD", "101"), ("4K", "202")):
            get_ids = MagicMock(return_value=[(found, "found")])
            libraries.append(self.library(name, **({connector: SimpleNamespace(**{function: get_ids})} if connector else {function: get_ids})))
        for _ in range(2):
            assert [self.gather(config, method, library) for library in libraries] == [[("101", "found")], [("202", "found")]]

    @pytest.mark.parametrize("method", ["spotify_chart", "apple_chart", "itunes_chart"])
    def test_charts_keep_the_items_of_each_library(self, config, method, monkeypatch):
        chart = MagicMock(chart_order={})
        chart.get_rating_keys.side_effect = lambda value, library: [(library.name, "ratingKey")]
        monkeypatch.setattr(builder_module.spotify_chart, "SpotifyChart", lambda: chart)
        monkeypatch.setattr(builder_module.apple_chart, "MusicChart", lambda method: chart)
        for name in ("Music", "Live Music"):
            assert self.gather(config, method, self.library(name)) == [(name, "ratingKey")]

    @pytest.mark.parametrize("changed", ["section", "server", "library token", "service url", "service token"])
    def test_result_is_loaded_again_when_its_source_changes(self, config, changed):
        def gather(found, **attrs):
            values = {"section": 1, "server": "plex-server-1", "library token": "a", "service url": "http://radarr", "service token": "b", **attrs}
            radarr = SimpleNamespace(url=values["service url"], token=values["service token"], get_tmdb_ids=lambda *args: [(found, "tmdb")])
            library = self.library("Movies", server=values["server"], section=values["section"], Radarr=radarr)
            library.server.token = values["library token"]
            return self.gather(config, "radarr_all", library)

        assert gather("101") == [("101", "tmdb")]
        assert gather("202") == [("101", "tmdb")]
        assert gather("202", **{changed: "changed"}) == [("202", "tmdb")]

    def test_renamed_library_keeps_its_result_and_no_credentials_are_stored(self, config, tmp_path):
        radarr = SimpleNamespace(url="http://radarr.local", token="radarr-secret", get_tmdb_ids=MagicMock(return_value=[("101", "tmdb")]))
        for name in ("Movies", "Films"):
            self.gather(config, "radarr_all", self.library(name, section=1, Radarr=radarr))
        radarr.get_tmdb_ids.assert_called_once()
        stored = b"".join(path.read_bytes() for path in tmp_path.iterdir())
        assert b"radarr_all" in stored
        assert not [secret for secret in (b"radarr.local", b"radarr-secret", b"server-token", b"plex-server-1") if secret in stored]

    def test_playlist_does_not_share_results_with_its_first_library(self, config):
        def tracearr(url):
            def get_rating_keys(value, is_playlist=False, libraries=()):
                return [(library.name, "ratingKey") for library in libraries] or [("collection", "ratingKey")]

            return SimpleNamespace(url=url, api=url, apikey="key", server_id="1", get_rating_keys=get_rating_keys)

        movies, shows, sports = [self.library(name, Tracearr=tracearr("http://tracearr")) for name in ("Movies", "Shows", "Sports")]
        for library in (movies, shows, sports):
            library.Tracearr.library = library
        assert self.gather(config, "tracearr_popular", movies) == [("collection", "ratingKey")]
        assert self.gather(config, "tracearr_popular", movies, playlist=True) == [("Movies", "ratingKey")]
        assert self.gather(config, "tracearr_popular", movies, shows, playlist=True) == [("Movies", "ratingKey"), ("Shows", "ratingKey")]
        assert self.gather(config, "tracearr_popular", movies, sports, playlist=True) == [("Movies", "ratingKey"), ("Sports", "ratingKey")]
        # A second Tracearr is refused, also when the result with one Tracearr is cached.
        shows.Tracearr = tracearr("http://other-tracearr")
        with pytest.raises(Failed, match="can only combine libraries from one Plex server"):
            self.gather(config, "tracearr_popular", movies, shows, playlist=True)

    def test_external_list_is_still_loaded_once_for_several_libraries(self, config):
        # An overlay run limited to some items filters the whole list afterwards, so it can use the saved one.
        for server, target_keys in (("plex-server-1", None), ("plex-server-2", None), ("plex-server-1", ["101"])):
            assert [str(tmdb_id) for tmdb_id, _ in self.gather(config, "tmdb_list", self.library("Movies", server=server), value=1, target_keys=target_keys)] == ["550"]
        config.TMDb.get_tmdb_ids.assert_called_once()

    @pytest.mark.parametrize("method", ["lastfm_user_top_artists", "ytmusic_top_artists"])
    def test_rows_from_older_versions_are_not_read(self, config, method):
        old_key = config.Cache.update_list_cache(f"plex-server-1:Music:Artist:{method}", "value", None, 1)
        config.Cache.update_list_ids(old_key, [("101", "ratingKey")])
        everything = [("101", "ratingKey"), ("102", "ratingKey")]
        config.LastFM = MagicMock(get_rating_keys=MagicMock(return_value=everything))
        config.YouTubeMusic = MagicMock(get_top_artists=MagicMock(return_value=everything))
        assert self.gather(config, method, self.library("Music", type="Artist")) == everything

    def test_scoped_run_does_not_shorten_the_list_of_a_later_full_run(self, config):
        everything = [("101", "ratingKey"), ("102", "ratingKey"), ("103", "ratingKey")]
        library = self.library("Movies")
        library.get_rating_keys = lambda *args, **kwargs: everything[:1] if library.has_schedule_scope else everything
        library.has_schedule_scope = True
        assert self.gather(config, "library_all", library) == everything[:1]
        library.has_schedule_scope = False
        assert self.gather(config, "library_all", library) == everything
        # The full result stays cached: a scoped run neither replaces nor removes it.
        library.has_schedule_scope = True
        assert self.gather(config, "library_all", library) == everything

    def test_target_keys_neither_read_nor_write_the_cache(self, config):
        everything = [("101", "ratingKey"), ("102", "ratingKey")]
        library = self.library("Movies")
        library.get_rating_keys = lambda *args, target_keys=None: everything[:1] if target_keys else everything
        assert self.gather(config, "library_all", library, target_keys=["101"]) == everything[:1]
        assert self.gather(config, "library_all", library) == everything
        assert self.gather(config, "library_all", library, target_keys=["101"]) == everything[:1]
        assert self.gather(config, "library_all", library) == everything

    @staticmethod
    def scoped_library(monkeypatch):
        """A real Plex library with two items that is limited to the first one; only its connection is a stand-in."""
        from plexapi.video import Show

        from modules import plex as plex_module

        monkeypatch.setattr(plex_module, "logger", FakeLogger())
        library = object.__new__(plex_module.Plex)
        library.name = library.original_mapping_name = "Library"
        library.is_music = library.is_show = True
        library.is_movie = False
        library.type = "Artist"
        library._all_items = [SimpleNamespace(ratingKey=key, title=title, guids=[]) for key, title in ((101, "Alpha"), (102, "Beta"))]
        library.schedule_mode = "diff"
        library.scheduled_item_keys = {101}
        library.server = SimpleNamespace(type_name="plex", token="token")
        library.PlexServer = SimpleNamespace(machineIdentifier="plex-server-1")
        library.Plex = MagicMock(key=1, TYPE="artist")
        library.Plex._server.query.return_value.attrib = {"totalSize": "2"}
        library.Plex.findItems.return_value = [SimpleNamespace(ratingKey=key, title="Album", parentTitle=title, guids=[]) for key, title in ((101, "Alpha"), (102, "Beta"))]
        shows = {}
        for item in library._all_items:
            shows[item.title] = MagicMock(spec=Show)
            shows[item.title].ratingKey = item.ratingKey
        library.Plex.search.side_effect = lambda libtype=None, **terms: [shows[terms.get("title=", terms.get("title"))]]
        return library

    @pytest.mark.parametrize(
        "method, value, complete",
        [
            ("lastfm_user_top_artists", {"username": "user", "period": "overall", "limit": 2}, False),
            ("lastfm_chart_top_artists", {"limit": 2}, False),
            ("lastfm_tag_charts", {"tag": "rock", "level": "artist", "limit": 2}, False),
            ("ytmusic_top_artists", "US", False),
            ("tracearr_popular", {"list_type": "popular", "list_days": 30, "list_size": 10, "list_minimum": 0}, False),
            ("lastfm_user_top_albums", {"username": "user", "period": "overall", "limit": 2}, True),
            ("lastfm_tag_charts", {"tag": "rock", "level": "album", "limit": 2}, True),
        ],
    )
    def test_scoped_run_only_saves_complete_results(self, config, monkeypatch, method, value, complete):
        from modules import lastfm, tracearr, ytmusic

        for module in (lastfm, tracearr, ytmusic):
            monkeypatch.setattr(module, "logger", FakeLogger())
        network, client = MagicMock(), MagicMock()

        def entries(album):
            # Last.fm returns an artist, or an album of that artist.
            return [SimpleNamespace(item=MagicMock(**{"get_name.return_value": "Album" if album else name, "get_artist.return_value.get_name.return_value": name, "get_mbid.return_value": None, "info": None})) for name in ("Alpha", "Beta")]

        network.get_top_artists.side_effect = network.get_user.return_value.get_top_artists.side_effect = network.get_tag.return_value.get_top_artists.side_effect = lambda **kwargs: entries(False)
        network.get_user.return_value.get_top_albums.side_effect = network.get_tag.return_value.get_top_albums.side_effect = lambda **kwargs: entries(True)
        client.get_charts.return_value = {"artists": [{"title": name, "browseId": f"UC{name}"} for name in ("Alpha", "Beta")]}
        config.LastFM = object.__new__(lastfm.LastFM)
        config.LastFM.network = network
        config.YouTubeMusic = object.__new__(ytmusic.YouTubeMusic)
        config.YouTubeMusic.client = client
        library = self.scoped_library(monkeypatch)
        library.Tracearr = object.__new__(tracearr.Tracearr)
        vars(library.Tracearr).update(library=library, url="http://tracearr", apikey="key", server_id="1", history_version=2)
        library.Tracearr._fetch_history = lambda params: [{"media_type": "episode", "show_title": name, "user": {"id": name}} for name in ("Alpha", "Beta")]

        def found():
            return sorted(str(item_id) for item_id, id_type in self.gather(config, method, library, value=value) if id_type == "ratingKey")

        assert found() == (["101", "102"] if complete else ["101"])
        library.schedule_mode = "full"
        requests = len(network.mock_calls)
        assert found() == ["101", "102"]
        if complete:
            assert len(network.mock_calls) == requests


class TestDolbyVisionNumberFilters:
    @pytest.mark.parametrize("attribute,valid_values", [("dovi_level", range(1, 14)), ("dovi_profile", [5, 7, 8, 9, 10, 20])])
    def test_accepts_current_dolby_values(self, attribute, valid_values):
        builder = make_builder()
        for value in valid_values:
            assert builder.validate_attribute(attribute, "", attribute, value, True) == value

    @pytest.mark.parametrize("attribute,invalid_values", [("dovi_level", [0, 14, 20, 1.5]), ("dovi_profile", [0, 1, 6, 11, 21, 7.5])])
    def test_rejects_values_outside_current_dolby_guidance(self, attribute, invalid_values):
        builder = make_builder()
        for value in invalid_values:
            with pytest.raises((builder_module.BuilderValidationError, Failed)):
                builder.validate_attribute(attribute, "", attribute, value, True)

    @pytest.mark.parametrize("level", ["movie", "show", "season", "episode"])
    @pytest.mark.parametrize("attribute", ["dovi_level", "dovi_profile"])
    def test_available_as_media_filter_at_each_video_level(self, level, attribute):
        assert attribute in builder_module.filters[level]
        assert f"{attribute}.gte" in builder_module.all_filters


def _split_search_modifier(value):
    for modifier in [".notlast", ".isnot", ".gte", ".gt", ".lte", ".lt", ".before", ".after", ".last", ".is", ".not"]:
        if value.endswith(modifier):
            return value[: -len(modifier)], modifier, value
    return value, "", value


def _watched_episode_library(*, movie=False):
    return SimpleNamespace(is_movie=movie, is_show=not movie, is_music=False, split=_split_search_modifier)


class TestBuildFilter:
    @pytest.mark.parametrize("method", ["library_search", "smart_filter"])
    @pytest.mark.parametrize("attribute", ["hdr10plus", "atmos"])
    @pytest.mark.parametrize("level,type_key,plex_field", [("movie", 1, "{attribute}"), ("show", 2, "episode.{attribute}"), ("season", 3, "episode.{attribute}"), ("episode", 4, "{attribute}")])
    def test_new_media_boolean_uses_plex_filter_for_selected_level(self, method, attribute, level, type_key, plex_field):
        field = plex_field.format(attribute=attribute)
        plex_section = MagicMock()
        plex_section.listFilters.return_value = [SimpleNamespace(filter=field)]
        library = SimpleNamespace(is_movie=level == "movie", is_show=level != "movie", is_music=False, split=lambda value: (value, "", value), Plex=plex_section)
        builder = make_builder(library=library, builder_level=level)

        _, _, url = builder.build_filter(method, {"all": {attribute: True}})

        assert url.startswith(f"?type={type_key}&")
        assert f"{field}=1" in url
        plex_section.listFilters.assert_called_once_with(level)

    @pytest.mark.parametrize("method", ["library_search", "smart_filter"])
    @pytest.mark.parametrize("attribute", ["hdr10plus", "atmos"])
    def test_new_media_boolean_rejects_level_without_plex_filter(self, method, attribute):
        plex_section = MagicMock()
        plex_section.listFilters.return_value = []
        library = SimpleNamespace(is_movie=False, is_show=True, is_music=False, split=lambda value: (value, "", value), Plex=plex_section)
        builder = make_builder(library=library, builder_level="season")

        with pytest.raises(builder_module.BuilderValidationError, match="not supported by Plex for season searches"):
            builder.build_filter(method, {"all": {attribute: True}})

    @pytest.mark.parametrize("method", ["library_search", "smart_filter"])
    def test_watched_episode_count_is_zero_filters_never_started_shows(self, method):
        builder = make_builder(library=_watched_episode_library(), builder_level="show")

        _, _, url = builder.build_filter(method, {"all": {"watched_episode_count.is": 0}})

        assert "type=2" in url
        assert "show.viewedLeafCount%3D=0" in url

    @pytest.mark.parametrize("method", ["library_search", "smart_filter"])
    def test_watched_episode_count_gte_filters_shows_with_watched_episodes(self, method):
        builder = make_builder(library=_watched_episode_library(), builder_level="show")

        _, _, url = builder.build_filter(method, {"all": {"watched_episode_count.gte": 1}})

        assert "show.viewedLeafCount%3E=1" in url

    @pytest.mark.parametrize("method", ["library_search", "smart_filter"])
    @pytest.mark.parametrize("value", ["nope", -1])
    def test_watched_episode_count_rejects_non_integer_and_negative(self, method, value):
        builder = make_builder(library=_watched_episode_library(), builder_level="show")

        with pytest.raises(Failed, match="must be an integer 0 or greater") as caught:
            builder.build_filter(method, {"all": {"watched_episode_count.is": value}})

        assert type(caught.value) is Failed

    @pytest.mark.parametrize("method", ["library_search", "smart_filter"])
    def test_watched_episode_count_rejects_movie_library(self, method):
        builder = make_builder(library=_watched_episode_library(movie=True), builder_level="movie")

        with pytest.raises(builder_module.BuilderValidationError, match="only works for show libraries"):
            builder.build_filter(method, {"all": {"watched_episode_count.is": 0}})

    @pytest.mark.parametrize("method", ["library_search", "smart_filter"])
    @pytest.mark.parametrize("level", ["season", "episode"])
    def test_watched_episode_count_rejects_non_show_builder_level(self, method, level):
        builder = make_builder(library=_watched_episode_library(), builder_level=level)

        with pytest.raises(builder_module.BuilderValidationError, match="only works for show level searches"):
            builder.build_filter(method, {"all": {"watched_episode_count.is": 0}})

    @pytest.mark.parametrize("method", ["library_search", "smart_filter"])
    def test_unplayed_on_movie_library_still_maps_to_unwatched(self, method):
        builder = make_builder(library=_watched_episode_library(movie=True), builder_level="movie")

        _, _, url = builder.build_filter(method, {"all": {"unplayed": True}})

        assert "unwatched=1" in url

    @pytest.mark.parametrize("method", ["library_search", "smart_filter"])
    def test_unplayed_episodes_on_show_library_still_maps_to_unwatched_leaves(self, method):
        builder = make_builder(library=_watched_episode_library(), builder_level="show")

        _, _, url = builder.build_filter(method, {"all": {"unplayed_episodes": True}})

        assert "show.unwatchedLeaves=1" in url

    def test_music_smart_artist_filter_returns_tracks(self):
        def split(value):
            for modifier in [".notlast", ".isnot", ".gte", ".gt", ".lte", ".lt", ".before", ".after", ".last", ".is", ".not"]:
                if value.endswith(modifier):
                    return value[: -len(modifier)], modifier, value
            return value, "", value

        library = SimpleNamespace(
            is_movie=False,
            is_show=False,
            is_music=True,
            split=split,
            get_search_choices=lambda *args, **kwargs: ({"Airy": "Airy"}, ["Airy"]),
        )
        builder = make_builder(
            library=library,
            builder_level="item",
            playlist=True,
            music_playlist=True,
            music_playlist_smart=True,
            details={"show_options": False},
        )

        _, details, url = builder.build_filter(
            "smart_filter",
            {"type": "artist", "all": {"artist_mood": "Airy"}},
            default_sort="random",
        )

        assert url.startswith("?type=10&")
        assert "artist.mood=Airy" in url
        assert "Smart Artist Filter" in details

        _, _, skips_url = builder.build_filter(
            "smart_filter",
            {"type": "track", "all": {"track_skips.is": 1}},
            default_sort="random",
        )
        assert "track.skipCount%3D=1" in skips_url

        _, _, not_skips_url = builder.build_filter(
            "smart_filter",
            {"type": "track", "all": {"track_skips.isnot": 1}},
            default_sort="random",
        )
        assert "track.skipCount!%3D=1" in not_skips_url

    def test_music_smart_filter_honors_type_for_artist_level_library(self):
        library = SimpleNamespace(
            is_movie=False,
            is_show=False,
            is_music=True,
            split=lambda value: (value, "", value),
            get_search_choices=lambda *args, **kwargs: ({"R&B": "R&B"}, ["R&B"]),
        )
        builder = make_builder(
            library=library,
            builder_level="artist",
            playlist=True,
            music_playlist=True,
            music_playlist_smart=True,
            details={"show_options": False},
        )

        _, details, url = builder.build_filter("smart_filter", {"type": "album", "all": {"album_genre": "R&B"}}, default_sort="random")

        assert "Smart Album Filter" in details
        assert url.startswith("?type=10&")
        assert builder.smart_filter_result_type == "album"

    def test_music_smart_album_filter_warns_that_tracks_are_used(self, monkeypatch):
        logger = FakeLogger()
        monkeypatch.setattr(builder_module, "logger", logger)
        library = SimpleNamespace(
            is_movie=False,
            is_show=False,
            is_music=True,
            split=lambda value: (value, "", value),
            get_search_choices=lambda *args, **kwargs: ({"R&B": "R&B"}, ["R&B"]),
        )
        builder = make_builder(
            library=library,
            builder_level="artist",
            playlist=True,
            music_playlist=True,
            music_playlist_smart=True,
            details={"show_options": False},
        )

        builder.build_filter("smart_filter", {"type": "album", "all": {"album_genre": "R&B"}}, display=True, default_sort="random")
        builder.build_filter("smart_filter", {"type": "album", "all": {"album_genre": "R&B"}}, display=True, default_sort="random")

        assert logger.warning_messages == ["Playlist Warning: Smart Playlists do not support albums; the underlying tracks have been added instead"]

    @pytest.mark.parametrize(
        ("attribute", "value", "plex_field"),
        [
            ("artist_title.is", "Artist", "artist.title"),
            ("artist_rating.is", 5, "artist.userRating"),
            ("artist_rating.gte", 5, "artist.userRating"),
            ("artist_genre", "Airy", "artist.genre"),
            ("artist_collection", "Airy", "artist.collection"),
            ("artist_country", "Airy", "artist.country"),
            ("artist_mood", "Airy", "artist.mood"),
            ("artist_style", "Airy", "artist.style"),
            ("date_artist_added", 30, "artist.addedAt"),
            ("date_album_added.last", "10h", "album.addedAt"),
            ("date_album_released.notlast", "3min", "album.originallyAvailableAt"),
            ("artist_last_played", 30, "artist.lastViewedAt"),
            ("unmatched", True, "artist.unmatched"),
            ("album_title.is", "Artist", "album.title"),
            ("year", 2020, "album.year"),
            ("album_decade", "1990s", "album.decade"),
            ("album_genre", "Airy", "album.genre"),
            ("album_plays", 1, "album.viewCount"),
            ("album_last_played", 30, "album.lastViewedAt"),
            ("album_rating.gte", 5, "album.userRating"),
            ("album_critic_rating.gte", 5, "album.rating"),
            ("record_label.is", "Airy", "album.studio"),
            ("track_last_skipped", 30, "track.lastSkippedAt"),
            ("track_rating.gte", 5, "track.userRating"),
            ("track_last_rated", 30, "track.lastRatedAt"),
            ("track_added_at", 30, "track.addedAt"),
            ("audio_codec.is", "mp3", "media.audioCodec"),
            ("trash", True, "track.trash"),
            ("folder_location", "/music", "source"),
            ("track_source", "Airy", "track.source"),
        ],
    )
    def test_music_smart_filter_api_fields(self, attribute, value, plex_field):
        def split(filter_name):
            for modifier in [".notlast", ".isnot", ".gte", ".gt", ".lte", ".lt", ".before", ".after", ".last", ".is", ".not"]:
                if filter_name.endswith(modifier):
                    return filter_name[: -len(modifier)], modifier, filter_name
            return filter_name, "", filter_name

        library = SimpleNamespace(
            is_movie=False,
            is_show=False,
            is_music=True,
            split=split,
            get_search_choices=lambda *args, **kwargs: ({"Airy": "Airy", "Artist": "Artist", "/music": 7}, ["Airy", "Artist", "/music"]),
            get_search_key=lambda attribute, libtype=None: "media.audioCodec" if attribute == "audio_codec" else "source",
        )
        builder = make_builder(
            library=library,
            builder_level="item",
            playlist=True,
            music_playlist=True,
            music_playlist_smart=True,
            details={"show_options": False},
        )

        _, _, url = builder.build_filter(
            "smart_filter",
            {"type": "track", "all": {attribute: value}},
            default_sort="random",
        )

        assert plex_field in url

        expected_result_type = "artist" if "artist." in plex_field else "album" if plex_field.startswith("album.") else "track"
        assert builder.smart_filter_result_type == expected_result_type

    @pytest.mark.parametrize(
        ("filter_url", "result_type", "expected_url", "result_count"),
        [
            ("?type=10&sort=titleSort&artist.title=Ariana", "artist", "?type=8&sort=titleSort&artist.title=Ariana", 1),
            ("?type=10&sort=titleSort&unmatched=1", None, "?type=8&sort=titleSort&unmatched=1", 2),
            ("?type=10&sort=titleSort&album.genre=Country", "album", "?type=9&sort=titleSort&album.genre=Country", 3),
            ("?type=10&sort=titleSort&track.skipCount%3D=1", "track", "?type=10&sort=titleSort&track.skipCount%3D=1", 4),
        ],
    )
    def test_music_playlist_result_count_uses_filter_item_type(self, filter_url, result_type, expected_url, result_count):
        library = SimpleNamespace(fetchItems=MagicMock(return_value=[object()] * result_count))
        builder = make_builder(library=library, smart_filter_result_type=result_type)

        assert builder._music_playlist_result_count(filter_url) == result_count
        library.fetchItems.assert_called_once_with(expected_url)

    @pytest.mark.parametrize(
        ("attribute", "value", "expected_filter"),
        [
            ("date_album_added", 10, "album.addedAt%3E%3E=-10d"),
            ("date_album_added.last", "10h", "album.addedAt%3E%3E=-10h"),
            ("date_album_added.last", "15min", "album.addedAt%3E%3E=-15m"),
            ("date_album_added.last", "2m", "album.addedAt%3E%3E=-2mon"),
            ("date_album_released.notlast", "3d", "album.originallyAvailableAt%3C%3C=-3d"),
            ("date_album_added.after", "2020-01-01", "album.addedAt%3E%3E=2020-01-01"),
            ("date_album_released.before", "2020-01-01", "album.originallyAvailableAt%3C%3C=2020-01-01"),
        ],
    )
    def test_music_album_date_filter_modifiers(self, attribute, value, expected_filter):
        def split(filter_name):
            for modifier in [".notlast", ".before", ".after", ".last", ".not"]:
                if filter_name.endswith(modifier):
                    return filter_name[: -len(modifier)], modifier, filter_name
            return filter_name, "", filter_name

        library = SimpleNamespace(
            is_movie=False,
            is_show=False,
            is_music=True,
            split=split,
            get_search_choices=lambda *args, **kwargs: ({}, []),
        )
        builder = make_builder(
            library=library,
            builder_level="artist",
            playlist=True,
            music_playlist=True,
            music_playlist_smart=True,
            details={"show_options": False},
        )

        _, _, url = builder.build_filter("smart_filter", {"type": "album", "all": {attribute: value}}, default_sort="random")

        assert expected_filter in url

    @pytest.mark.parametrize("modifier", [".before", ".after"])
    def test_date_modifiers_accept_relative_dates(self, modifier):
        from datetime import datetime, timedelta

        before = datetime.now()
        result = make_builder().validate_attribute("release", modifier, f"release{modifier}", "today-90", True)
        after = datetime.now()

        assert result in {(now - timedelta(days=90)).strftime("%Y-%m-%d") for now in (before, after)}

    def test_date_modifiers_reject_invalid_relative_dates(self):
        import modules.util as util

        with pytest.raises(util.Failed, match="release.after: today-abc must match pattern today-N"):
            make_builder().validate_attribute("release", ".after", "release.after", "today-abc", True)

    @pytest.mark.parametrize(
        ("parser", "method", "data", "key", "date_format"),
        [
            ("_imdb", "imdb_search", {"type": "movie", "release.after": "today-90"}, "release.after", "%Y-%m-%d"),
            ("_tmdb", "tmdb_discover", {"primary_release_date.gte": "today-90"}, "primary_release_date.gte", "%m/%d/%Y"),
            ("_anilist", "anilist_search", {"start.after": "today-90"}, "start.after", "%m/%d/%Y"),
        ],
    )
    def test_builders_accept_relative_dates(self, parser, method, data, key, date_format):
        from datetime import datetime, timedelta

        builder = make_builder(library=SimpleNamespace(is_movie=True, is_show=False), builders=[], current_time=datetime.now(), current_year=datetime.now().year)
        before = datetime.now()
        getattr(builder, parser)(method, data)
        after = datetime.now()

        assert builder.builders[0][1][key] in {(now - timedelta(days=90)).strftime(date_format) for now in (before, after)}

    def test_raises_on_none_filter(self):
        builder = make_builder()
        import modules.util as util

        with pytest.raises(util.BuilderValidationError, match="is blank"):
            builder.build_filter("tmdb", None)

    def test_raises_on_non_dict_filter(self):
        builder = make_builder()
        import modules.util as util

        with pytest.raises(util.BuilderValidationError, match="must be a dictionary"):
            builder.build_filter("tmdb", "not_a_dict")

    @pytest.mark.parametrize(
        ("attribute", "expected_filter"),
        [
            ("folder_location", "source=7"),
            ("folder_location.not", "source!=7"),
        ],
    )
    def test_builds_folder_location_smart_filter(self, attribute, expected_filter):
        import modules.plex as plex_module

        library = plex_module.Plex.__new__(plex_module.Plex)
        library.is_movie = True
        library.is_show = False
        library.is_music = False
        library.Plex = SimpleNamespace(
            TYPE="movie",
            listFilters=lambda libtype: [SimpleNamespace(filter="source", title="Folder Location")],
        )
        library.get_search_choices = MagicMock(return_value=({"/media/movies": 7}, ["/media/movies"]))
        builder = make_builder(
            library=library,
            details={"show_options": False},
        )

        _, details, url = builder.build_filter(
            "smart_filter",
            {"all": {attribute: "/media/movies"}},
            default_sort="random",
        )

        assert expected_filter in url
        assert "Folder Location" in details
        library.get_search_choices.assert_called_once_with("folder_location", title=False, libtype="movie")

    def test_builds_track_folder_location_smart_filter(self):
        import modules.plex as plex_module

        list_filters = MagicMock(return_value=[SimpleNamespace(filter="source", title="Folder Location")])
        library = plex_module.Plex.__new__(plex_module.Plex)
        library.is_movie = False
        library.is_show = False
        library.is_music = True
        library.Plex = SimpleNamespace(TYPE="artist", listFilters=list_filters)
        library.get_tags = MagicMock(return_value=[SimpleNamespace(title="/media/music", key="12")])
        builder = make_builder(
            library=library,
            builder_level="track",
            details={"show_options": False},
        )

        _, details, url = builder.build_filter(
            "smart_filter",
            {"all": {"folder_location": "/media/music"}},
            default_sort="random",
        )

        assert "source=12" in url
        assert "Folder Location" in details
        assert list_filters.call_count == 2
        list_filters.assert_called_with("track")
        library.get_tags.assert_called_once_with("track.source")

    def test_builds_track_audio_codec_smart_filter(self):
        import modules.plex as plex_module

        library = plex_module.Plex.__new__(plex_module.Plex)
        library.is_movie = False
        library.is_show = False
        library.is_music = True
        library.Plex = SimpleNamespace(TYPE="artist", listFilters=lambda libtype: [SimpleNamespace(filter="media.audioCodec", title="Audio Codec")])
        builder = make_builder(
            library=library,
            builder_level="track",
            details={"show_options": False},
        )

        _, details, url = builder.build_filter(
            "smart_filter",
            {"all": {"audio_codec.is": "mp3"}},
            default_sort="random",
        )

        assert "media.audioCodec=mp3" in url
        assert "media.audioCodec%3D=mp3" not in url
        assert "Audio Codec is mp3" in details

    @pytest.mark.parametrize("builder_level", ["artist", "album"])
    def test_rejects_folder_location_above_track_level_in_music_library(self, builder_level):
        library = SimpleNamespace(
            is_movie=False,
            is_show=False,
            is_music=True,
            split=lambda value: (value.removesuffix(".not"), ".not" if value.endswith(".not") else "", value),
        )
        builder = make_builder(
            library=library,
            builder_level=builder_level,
            details={"show_options": False},
        )

        with pytest.raises(builder_module.BuilderValidationError, match="does not work for music libraries"):
            builder.build_filter(
                "smart_filter",
                {"all": {"folder_location": "/media/music"}},
                default_sort="random",
            )

    @staticmethod
    def _year_library(*, music):
        import modules.plex as plex_module

        library = plex_module.Plex.__new__(plex_module.Plex)
        library.is_movie = not music
        library.is_show = False
        library.is_music = music
        library.fetchItems = MagicMock()
        return library

    @pytest.mark.parametrize(
        ("attribute", "value", "expected"),
        [
            ("year.gt", 2019, "album.year%3E%3E=2019"),
            ("year.gte", 2019, "album.year%3E=2019"),
            ("year.lt", 2019, "album.year%3C%3C=2019"),
            ("year.lte", 2019, "album.year%3C=2019"),
            ("year.is", 2019, "album.year%3D=2019"),
            ("year.isnot", 2019, "album.year!%3D=2019"),
            ("year.not", 2019, "album.year!=2019"),
            ("year.gt", "current_year-5", "current_year-5"),
        ],
    )
    def test_music_library_search_year_matches_album_year(self, attribute, value, expected):
        from datetime import datetime

        if expected == "current_year-5":
            expected = f"album.year%3E%3E={datetime.now().year - 5}"
        library = self._year_library(music=True)
        builder = make_builder(library=library, builder_level="album", details={"show_options": False})

        _, _, url = builder.build_filter("library_search", {"any": {attribute: value}})

        assert expected in url
        if attribute == "year.gt" and value == 2019:
            movie = make_builder(library=self._year_library(music=False), builder_level="movie", details={"show_options": False})
            _, _, movie_url = movie.build_filter("library_search", {"any": {"year.gt": 2019}})
            assert "year%3E%3E=2019" in movie_url
            assert "album.year%3E%3E=2019" in url

    def test_music_library_search_rejects_non_numeric_year(self):
        library = self._year_library(music=True)
        builder = make_builder(library=library, builder_level="album", builders=[], details={"show_options": False})

        with pytest.raises(Failed, match="year.gt attribute nope must be an integer 0 or greater"):
            builder._plex("library_search", {"any": {"year.gt": "nope"}})

        assert builder.builders == []
        library.fetchItems.assert_not_called()

    @staticmethod
    def _split(value):
        attribute = value.removesuffix(".not")
        modifier = ".not" if value.endswith(".not") else ""
        return attribute, modifier, value

    def test_language_variants_are_ored_not_anded_under_plex_search_all(self):
        """Regression: a base language code (e.g. "de") that expands to multiple Plex locale
        variants (e.g. "de", "de-DE") must be OR'd together, since an item can only ever carry
        one variant at a time. AND-ing them (the #3440 regression) produces a filter that can
        never match, silently dropping every item from the overlay/collection."""
        library = SimpleNamespace(
            is_movie=True,
            is_show=False,
            is_music=False,
            split=self._split,
            get_language_search_values=lambda attribute, code: {"de": ["de-DE", "de"]}.get(code, []),
        )
        builder = make_builder(library=library, details={"show_options": False})

        _, _details, url = builder.build_filter(
            "smart_filter",
            {"all": {"audio_language": "de"}},
            default_sort="random",
        )

        assert "push=1&audioLanguage=de-DE&or=1&audioLanguage=de&pop=1" in url
        assert "audioLanguage=de&and=1&audioLanguage=de-DE" not in url
        assert _details.count("Audio Language is de") == 1
        assert "Audio Language is de-DE" not in _details

    def test_negated_language_variants_are_anded_under_plex_search_all(self):
        """Excluding a language must exclude every one of its variants: audioLanguage!=de AND
        audioLanguage!=de-DE (De Morgan's), not an OR of negatives which would only require an
        item to fail to match one of the two variants."""
        library = SimpleNamespace(
            is_movie=True,
            is_show=False,
            is_music=False,
            split=self._split,
            get_language_search_values=lambda attribute, code: {"de": ["de", "de-DE"]}.get(code, []),
        )
        builder = make_builder(library=library, details={"show_options": False})

        _, _details, url = builder.build_filter(
            "smart_filter",
            {"all": {"audio_language.not": "de"}},
            default_sort="random",
        )

        assert "push=1&audioLanguage!=de&and=1&audioLanguage!=de-DE&pop=1" in url
        assert _details.count("Audio Language is not de") == 1

    def test_language_names_preserve_variant_boolean_logic(self):
        """Regression for the reported Dutch flag overlay: Plex-reported language names use OR
        across positive variants and AND across excluded variants without duplicate summary lines."""
        language_values = {
            "dutch": ["nl", "nld"],
            "english": ["en", "eng", "en-US"],
        }
        library = SimpleNamespace(
            is_movie=True,
            is_show=False,
            is_music=False,
            split=self._split,
            get_language_search_values=lambda attribute, code: language_values.get(code, []),
        )
        builder = make_builder(library=library, details={"show_options": False})

        _, details, url = builder.build_filter(
            "smart_filter",
            {"all": {"audio_language": "Dutch", "audio_language.not": "English"}},
            default_sort="random",
        )

        assert "push=1&audioLanguage=nl&or=1&audioLanguage=nld&pop=1" in url
        assert "push=1&audioLanguage!=en&and=1&audioLanguage!=eng&and=1&audioLanguage!=en-US&pop=1" in url
        assert details.count("Audio Language is Dutch") == 1
        assert details.count("Audio Language is not English") == 1


# ═══════════════════════════════════════════════════════════════════════
# Dispatch table sanity tests
# ═══════════════════════════════════════════════════════════════════════
#
# CollectionBuilder dispatches based on membership in module-level lists.
# A typo or duplicate in any of these lists is a silent routing bug:
# the builder will either ignore an attribute or double-process it.
#
# These tests are *only* about the data, no fixtures needed.
# ═══════════════════════════════════════════════════════════════════════


class TestDispatchTables:
    """Sanity checks on builder.py's module-level dispatch tables.

    Catches:
      - Typos that create duplicate entries (silent double-dispatch).
      - Cross-list contamination where a name belongs to mutually
        exclusive categories (e.g. movie_only AND show_only).
      - Non-string entries that would never match dictionary lookups.
    """

    @pytest.mark.parametrize(
        "table_name",
        [
            "advance_new_agent",
            "advance_show",
            "show_only_builders",
            "movie_only_builders",
            "music_only_builders",
            "summary_details",
            "poster_details",
            "background_details",
            "square_art_details",
            "boolean_details",
            "scheduled_boolean",
            "string_details",
            "ignored_details",
            "item_false_details",
            "item_bool_details",
            "none_details",
            "none_builders",
            "radarr_details",
            "sonarr_details",
            "lidarr_details",
        ],
    )
    def test_table_has_no_duplicates(self, table_name):
        """Duplicate entries cause silent double-processing in dispatch."""
        table = getattr(builder_module, table_name)
        dupes = [x for x in table if table.count(x) > 1]
        assert len(table) == len(set(table)), f"{table_name} has duplicate entries: {sorted(set(dupes))}"

    @pytest.mark.parametrize(
        "table_name",
        [
            "advance_new_agent",
            "advance_show",
            "show_only_builders",
            "movie_only_builders",
            "music_only_builders",
            "summary_details",
            "poster_details",
            "background_details",
            "square_art_details",
            "boolean_details",
            "scheduled_boolean",
            "string_details",
            "ignored_details",
            "item_false_details",
            "item_bool_details",
            "none_details",
            "none_builders",
            "radarr_details",
            "sonarr_details",
            "lidarr_details",
        ],
    )
    def test_table_entries_are_non_empty_strings(self, table_name):
        """A non-string or empty-string entry can never match an attribute name."""
        table = getattr(builder_module, table_name)
        for entry in table:
            assert isinstance(entry, str), f"{table_name} contains non-string: {entry!r}"
            assert entry, f"{table_name} contains empty string"

    def test_movie_only_and_show_only_are_disjoint(self):
        """A builder cannot be both movie-only and show-only at the same time."""
        movies = set(builder_module.movie_only_builders)
        shows = set(builder_module.show_only_builders)
        overlap = movies & shows
        assert not overlap, f"Builders claim to be both movie-only and show-only: {overlap}"

    def test_movie_only_and_music_only_are_disjoint(self):
        movies = set(builder_module.movie_only_builders)
        music = set(builder_module.music_only_builders)
        overlap = movies & music
        assert not overlap, f"Builders are both movie-only and music-only: {overlap}"

    def test_show_only_and_music_only_are_disjoint(self):
        shows = set(builder_module.show_only_builders)
        music = set(builder_module.music_only_builders)
        overlap = shows & music
        assert not overlap, f"Builders are both show-only and music-only: {overlap}"

    def test_poster_details_disjoint_from_background_details(self):
        """A field name is either a poster or a background, never both."""
        posters = set(builder_module.poster_details)
        backgrounds = set(builder_module.background_details)
        overlap = posters & backgrounds
        assert not overlap, f"Fields appear in both poster_details and background_details: {overlap}"

    def test_radarr_and_sonarr_details_disjoint(self):
        """A detail name belongs to radarr OR sonarr, not both."""
        radarr = set(builder_module.radarr_details)
        sonarr = set(builder_module.sonarr_details)
        overlap = radarr & sonarr
        assert not overlap, f"Field names overlap between radarr_details and sonarr_details: {overlap}"

    def test_all_builders_contains_known_data_sources(self):
        """Sanity: the master builder list mentions core supported sources."""
        all_builders = builder_module.all_builders
        # all_builders is a tuple of strings — at minimum some core sources
        text = " ".join(str(b) for b in all_builders)
        assert "tmdb" in text, "all_builders missing tmdb-related entries"
        assert "trakt" not in text, "all_builders still exposes retired Trakt builders"
        assert "imdb" in text, "all_builders missing imdb-related entries"
        assert "serializd_list" in all_builders
        assert "serializd_watchlist" in all_builders
        assert "serializd_trending" in all_builders
        assert "serializd_popular" in all_builders
        assert "serializd_featured" in all_builders
        assert "listrr_list" in all_builders
        assert "listrr_list_details" in all_builders
        assert "listrr_list" in custom_sort_builders


@pytest.mark.parametrize("method", ["listrr_list", "listrr_list_details"])
def test_missing_listrr_config_uses_the_service_configured_message(method, monkeypatch):
    monkeypatch.setattr(builder_module, "logger", FakeLogger())

    def get_collection(name, force_search=False):
        raise Failed("not found")

    def split(text):
        lowered = str(text).lower()
        return lowered, "", lowered

    library = SimpleNamespace(
        name="Movies",
        collections=[],
        is_show=False,
        is_music=False,
        is_movie=True,
        type="Movie",
        Plex=SimpleNamespace(language="en"),
        show_filtered=False,
        show_unfiltered=False,
        show_options=False,
        show_missing=False,
        save_report=False,
        missing_only_released=False,
        only_filter_missing=False,
        asset_folders=False,
        create_asset_folders=False,
        delete_below_minimum=False,
        delete_not_scheduled=False,
        changes_webhooks=None,
        mass_collection_mode=None,
        minimum_items=1,
        ignore_ids=[],
        ignore_imdb_ids=[],
        sync_mode="append",
        default_collection_order=None,
        asset_directory=[],
        collection_asset_directory=[],
        get_collection=get_collection,
        split=split,
    )
    metadata = SimpleNamespace(language="en", asset_directory=None, collection_asset_directory=None, asset_directory_is_mapping=False)
    config = SimpleNamespace(Listrr=None, FlickList=None)

    with pytest.raises(ServiceError, match=rf"Collection Error: '{method}' requires Listrr to be configured"):
        CollectionBuilder(config, metadata, "Listrr Movies", {method: "671527158e1c7df162d0fe69"}, library=library)


def test_listrr_lists_register_as_one_builder_and_keep_the_first_description():
    listrr = MagicMock()
    lists = [
        {"list_id": "671527158e1c7df162d0fe69", "sort_by": "name.asc", "limit": 0},
        {"list_id": "67fb123c6f5a448f92e7ee03", "sort_by": "release.desc", "limit": 10},
    ]
    listrr.validate_lists.return_value = lists
    listrr.list_description.return_value = "First list"
    builder = make_builder(config=SimpleNamespace(Listrr=listrr), summaries={})

    builder._listrr("listrr_list_details", ["671527158e1c7df162d0fe69", {"url": "https://listrr.pro/Lists/ShowShowList/67fb123c6f5a448f92e7ee03"}])

    assert builder.builders == [("listrr_list", lists)]
    assert builder.summaries["listrr_list_details"] == "First list"
    listrr.list_description.assert_called_once_with("671527158e1c7df162d0fe69")


def test_listrr_description_failure_keeps_the_single_builder(monkeypatch):
    from requests.exceptions import ConnectionError

    from modules.listrr import Listrr

    logger = FakeLogger()
    monkeypatch.setattr(builder_module, "logger", logger)

    class Down:
        def get(self, url, headers=None, **kwargs):
            raise ConnectionError("timed out")

        def get_once(self, url, headers=None, **kwargs):
            raise ConnectionError("timed out")

    builder = make_builder(config=SimpleNamespace(Listrr=Listrr(Down(), "test-key")), summaries={})
    builder._listrr("listrr_list_details", ["671527158e1c7df162d0fe69", "67fb123c6f5a448f92e7ee03"])

    assert len(builder.builders) == 1
    assert builder.builders[0][0] == "listrr_list"
    assert [entry["list_id"] for entry in builder.builders[0][1]] == ["671527158e1c7df162d0fe69", "67fb123c6f5a448f92e7ee03"]
    assert builder.summaries == {}
    assert any("List description not found" in message for message in logger.error_messages)


# ═══════════════════════════════════════════════════════════════════════
# _service_lock_key (Experiment C - per-service lock bucket classification)
# ═══════════════════════════════════════════════════════════════════════


class TestServiceLockKey:
    @pytest.mark.parametrize(
        "method, expected",
        [
            ("library_all", "plex"),
            ("library_search", "plex"),
            ("tautulli_popular", "tautulli"),
            ("tracearr_watched", "tracearr"),
            ("anidb_id", "anidb"),
            ("anilist_id", "anilist"),
            ("mal_id", "mal"),
            ("tvdb_list", "tvdb"),
            ("imdb_list", "imdb"),
            ("icheckmovies_list", "icheckmovies"),
            ("letterboxd_list", "letterboxd"),
            ("stevenlu_popular", "stevenlu"),
            ("mojo_yearly", "mojo"),
            ("mdblist_list", "mdblist"),
            ("simkl_list", "simkl"),
            ("tmdb_discover", "tmdb"),
            ("yamtrack_list", "yamtrack"),
            ("serializd_list", "serializd"),
            ("floppy_tracked", "floppy"),
            ("radarr_taglist", "radarr"),
            ("sonarr_taglist", "sonarr"),
            ("listrr_list", "listrr"),
        ],
    )
    def test_known_prefixes_map_to_expected_bucket(self, method, expected):
        assert builder_module._service_lock_key(method) == expected

    def test_textfile_builder_maps_to_textfile_bucket(self):
        textfile_method = next(iter(builder_module.textfile.builders))
        assert builder_module._service_lock_key(textfile_method) == "textfile"

    def test_unrecognized_method_falls_into_other_not_bypassed(self):
        """Unknown methods must still get a lock bucket ('other'), never bypass per-service locking entirely."""
        assert builder_module._service_lock_key("some_never_seen_method") == "other"


# ═══════════════════════════════════════════════════════════════════════
# _resolve_remove_item_map (prefetch_collection_children deferral)
# ═══════════════════════════════════════════════════════════════════════


class FakeThreadPool:
    def __init__(self):
        self.submitted = []

    def submit(self, fn, *args, **kwargs):
        from concurrent.futures import Future

        future = Future()
        future.set_result(fn(*args, **kwargs))
        self.submitted.append((fn, args, kwargs))
        return future


class TestResolveRemoveItemMap:
    def _make(self, playlist, thread_pool, prefetch_enabled, items):
        library = SimpleNamespace(get_collection_items=lambda obj, smart_label: items)
        config = SimpleNamespace(thread_pool=thread_pool, general={"threading": {"prefetch_collection_children": prefetch_enabled}})
        return make_builder(playlist=playlist, library=library, config=config, obj=SimpleNamespace(), smart_label_collection=False)

    def test_toggle_off_returns_dict_directly_not_a_future(self):
        """prefetch_collection_children:false must behave byte-identical to the pre-toggle code: eager dict, no Future."""
        item = SimpleNamespace(ratingKey=1)
        builder = self._make(playlist=False, thread_pool=FakeThreadPool(), prefetch_enabled=False, items=[item])
        result = builder._resolve_remove_item_map()
        assert result == {1: item}

    def test_thread_pool_none_returns_dict_directly_even_if_toggle_on(self):
        item = SimpleNamespace(ratingKey=1)
        builder = self._make(playlist=False, thread_pool=None, prefetch_enabled=True, items=[item])
        result = builder._resolve_remove_item_map()
        assert result == {1: item}

    def test_toggle_on_submits_to_thread_pool_for_sync_collections(self):
        from concurrent.futures import Future

        item = SimpleNamespace(ratingKey=1)
        pool = FakeThreadPool()
        builder = self._make(playlist=False, thread_pool=pool, prefetch_enabled=True, items=[item])
        result = builder._resolve_remove_item_map()
        assert isinstance(result, Future)
        assert result.result() == {1: item}
        assert len(pool.submitted) == 1

    def test_playlists_always_fetch_eagerly_regardless_of_toggle(self):
        """Playlists need len() immediately in __init__, so they must never be deferred to the thread_pool."""
        item = SimpleNamespace(ratingKey=1)
        pool = FakeThreadPool()
        builder = self._make(playlist=True, thread_pool=pool, prefetch_enabled=True, items=[item])
        result = builder._resolve_remove_item_map()
        assert result == {1: item}
        assert not pool.submitted


# ═══════════════════════════════════════════════════════════════════════
# Reads of an existing collection's items during one run
# ═══════════════════════════════════════════════════════════════════════


class FakeCollectionServer:
    """Answers PlexAPI's requests for one collection and counts how often its items are read."""

    _baseurl = "http://plex"
    _token = "token"

    def __init__(self, members, rating_key=50):
        self.members = list(members)
        self.rating_key = rating_key
        self.changed = threading.Event()
        self.order = 0
        self.reads = 0
        self.background_read = None

    def query(self, key, *args, **kwargs):
        if "/children" not in key:
            return ElementTree.fromstring(
                f'<MediaContainer size="1"><Directory ratingKey="{self.rating_key}" key="/library/collections/{self.rating_key}/children" type="collection" title="Picks" collectionSort="{self.order}" childCount="{len(self.members)}"/></MediaContainer>'
            )
        self.reads += 1
        if self.background_read is not None and threading.current_thread() is not threading.main_thread():
            self.background_read()
        videos = "".join(f'<Video ratingKey="{member}" key="/library/metadata/{member}" type="movie" title="Movie {member}" year="2000"/>' for member in self.members)
        return ElementTree.fromstring(f'<MediaContainer size="{len(self.members)}" totalSize="{len(self.members)}">{videos}</MediaContainer>')

    def collection(self):
        return Collection(self, self.query(f"/library/collections/{self.rating_key}")[0], "/library/sections/1/all")


class TestCollectionItemsAreReadOnce:
    @pytest.fixture(autouse=True)
    def _logger(self, monkeypatch):
        monkeypatch.setattr(builder_module, "logger", FakeLogger())

    def _run(self, server, found, sync=False, thread_pool=None, library_methods=None, **data):
        """Take an existing collection through the steps of a run that touch its items, up to the point where item details and sorting use them."""

        def alter(items, *_args, add=True, **_kwargs):
            keys = [item.ratingKey for item in items]
            server.members = server.members + keys if add else [key for key in server.members if key not in keys]
            server.changed.set()

        def reorder(_collection, order):
            server.order = {"release": 0, "alpha": 1}[order]
            server.members.sort()

        plex = make_plex()
        library = MagicMock(is_movie=True, is_show=False, is_music=False, type="Movie", mass_collection_mode=None, minimum_items=1, sync_mode="append", default_collection_order=None, collection_images={})
        library.split.side_effect = lambda key: (key, "", key)
        library.get_collection.side_effect = lambda *_args, **_kwargs: server.collection()
        library.get_collection_items = plex.get_collection_items
        library.get_collection_name_and_items = plex.get_collection_name_and_items
        library.item_reload = plex.item_reload
        library.alter_collection.side_effect = alter
        library.collection_order_query.side_effect = reorder
        library.edit_tags.return_value = ""
        library.find_item_assets.return_value = (None, None, None, None, None, None)
        library.pick_image.return_value = None
        del library.update_collection_details
        library.configure_mock(**(library_methods or {}))
        config = MagicMock(no_report=True, no_missing=True, thread_pool=thread_pool, general={"threading": {"prefetch_collection_children": True}})
        builder = CollectionBuilder(config, MagicMock(path="config/Movies.yml"), "Picks", {"library_all": True, "sync_mode": "sync" if sync else "append", **data}, library=library)

        builder.found_items = [SimpleNamespace(ratingKey=key, key=f"/library/metadata/{key}", title=f"Movie {key}") for key in found]
        if found:
            builder.add_to_collection()
            if sync:
                builder.sync_collection()
        else:
            assert builder.obj  # kometa.py asks this if nothing was found, and PlexAPI answers it by reading the items
        builder.load_collection()
        builder.update_details()
        builder.load_collection_items()
        return builder

    @staticmethod
    def _keys(builder):
        return [item.ratingKey for item in builder.items]

    @pytest.mark.parametrize("sync", [True, False])
    @pytest.mark.parametrize("found", [[1, 2, 3], []])
    def test_an_unchanged_collection_is_read_once(self, sync, found):
        server = FakeCollectionServer([3, 1, 2])

        builder = self._run(server, found, sync=sync, collection_order="release")

        assert self._keys(builder) == [3, 1, 2]
        assert server.reads == 1

    def test_a_background_read_that_is_still_running_is_waited_for(self):
        server = FakeCollectionServer([3, 1, 2])
        server.background_read = lambda: time.sleep(0.1)

        with ThreadPoolExecutor(1) as thread_pool:
            builder = self._run(server, found=[1, 2, 3], sync=True, thread_pool=thread_pool)

        assert self._keys(builder) == [3, 1, 2]
        assert server.reads == 1

    def test_items_added_during_a_slow_background_read_are_not_removed_again(self, monkeypatch):
        server = FakeCollectionServer([3, 1, 2])
        # The background read only goes on once the builder waits for it or has already changed the collection.
        server.background_read = lambda: server.changed.wait(10)
        monkeypatch.setattr(builder_module, "wait", lambda futures: (server.changed.set(), wait(futures)), raising=False)

        with ThreadPoolExecutor(1) as thread_pool:
            self._run(server, found=[4, 5], sync=True, thread_pool=thread_pool)

        assert server.members == [4, 5]

    def test_items_of_another_collection_with_the_same_name_are_not_used(self):
        server, other = FakeCollectionServer([3, 1, 2]), FakeCollectionServer([1, 2], rating_key=60)
        get_collection = MagicMock(side_effect=[server.collection(), other.collection()])

        builder = self._run(server, found=[1, 2, 3], library_methods={"get_collection": get_collection})

        assert builder.obj.ratingKey == 60
        assert self._keys(builder) == [1, 2]

    def test_a_failed_background_read_still_fails_the_collection(self):
        server = FakeCollectionServer([3, 1, 2])
        server.background_read = MagicMock(side_effect=BadRequest("background read"))

        with ThreadPoolExecutor(1) as thread_pool, pytest.raises(BadRequest, match="background read"):
            self._run(server, found=[1, 2, 3], sync=True, thread_pool=thread_pool)

        assert server.members == [3, 1, 2]

    @pytest.mark.parametrize(
        ("sync", "found", "expected"),
        [
            (False, [1, 2, 3, 4], [3, 1, 2, 4]),
            (True, [1, 2, 3, 4], [3, 1, 2, 4]),
            (True, [1, 2], [1, 2]),
            (True, [2, 3, 4], [3, 2, 4]),
        ],
    )
    def test_items_added_or_removed_by_this_run_are_seen(self, sync, found, expected):
        server = FakeCollectionServer([3, 1, 2])

        assert self._keys(self._run(server, found, sync=sync)) == expected

    @pytest.mark.parametrize("sync", [True, False])
    def test_a_changed_collection_order_is_seen(self, sync):
        server = FakeCollectionServer([3, 1, 2])

        assert self._keys(self._run(server, found=[1, 2, 3], sync=sync, collection_order="alpha")) == [1, 2, 3]

    def test_a_list_sync_sees_the_order_after_sorting(self):
        server = FakeCollectionServer([3, 1, 2])
        builder = self._run(server, found=[1, 2, 3])

        server.members = [1, 2, 3]
        builder.sync_flicklist_list()

        assert self._keys(builder) == [1, 2, 3]

    def test_other_media_servers_are_asked_with_the_current_collection(self):
        collections = [SimpleNamespace(title="Picks", ratingKey=str(number), smart=False, childCount=1, collectionSort=0, summary="", titleSort="Picks", contentRating=None, reload=lambda **_kwargs: None) for number in (1, 2)]
        lookups = iter(collections)
        members = {"1": [SimpleNamespace(ratingKey=1)], "2": [SimpleNamespace(ratingKey=1), SimpleNamespace(ratingKey=2)]}
        library_methods = {
            "get_collection": lambda *_args, **_kwargs: next(lookups),
            "get_collection_items": lambda collection, _smart_label: members[collection.ratingKey],
            "get_collection_name_and_items": lambda collection, _smart_label: (collection.title, members[collection.ratingKey]),
        }

        assert self._keys(self._run(FakeCollectionServer([]), found=[1], library_methods=library_methods)) == [1, 2]


# ═══════════════════════════════════════════════════════════════════════
# _collection_child_count (None childCount on blank/separator collections)
# ═══════════════════════════════════════════════════════════════════════


class TestCollectionChildCount:
    def test_none_childcount_treated_as_zero(self):
        """Plex returns None for childCount on genuinely-empty separator collections - must not raise/propagate None."""
        obj = SimpleNamespace(childCount=None)
        assert CollectionBuilder._collection_child_count(obj) == 0

    def test_real_childcount_passes_through_unchanged(self):
        obj = SimpleNamespace(childCount=7)
        assert CollectionBuilder._collection_child_count(obj) == 7

    def test_zero_childcount_stays_zero(self):
        obj = SimpleNamespace(childCount=0)
        assert CollectionBuilder._collection_child_count(obj) == 0


@pytest.mark.parametrize("sync_to_users", [None, False, "", []])
@pytest.mark.parametrize("exclude_users", [None, False, "", []])
def test_owner_only_playlist_skips_cloud_user_discovery(sync_to_users, exclude_users):
    library = MagicMock()
    account = PropertyMock(side_effect=AssertionError("Unexpected plex.tv account lookup"))
    users = PropertyMock(side_effect=AssertionError("Unexpected plex.tv user lookup"))
    type(library).account = account
    type(library).users = users
    builder = make_builder(playlist=True, library=library, sync_to_users=sync_to_users, exclude_users=exclude_users, valid_users=[])

    builder._resolve_playlist_users()
    builder.obj = SimpleNamespace(title="Owner Playlist")
    builder.sync_playlist()
    builder.exclude_admin_from_playlist()

    assert builder.valid_users == []
    assert builder.exclude_users == []
    account.assert_not_called()
    users.assert_not_called()


@pytest.mark.parametrize(
    ("sync_to_users", "exclude_users", "expected"),
    [("all", "Guest", ["Owner"]), (["Guest", "Owner"], ["Owner"], ["Guest"]), ("Guest", None, ["Guest"]), (False, "Guest", [])],
)
def test_playlist_user_resolution_preserves_sync_and_exclusions(sync_to_users, exclude_users, expected):
    library = SimpleNamespace(users=["Guest"], account=SimpleNamespace(username="Owner"))
    builder = make_builder(playlist=True, library=library, sync_to_users=sync_to_users, exclude_users=exclude_users, valid_users=[])

    builder._resolve_playlist_users()

    assert builder.valid_users == expected
    assert builder.exclude_users == ([exclude_users] if isinstance(exclude_users, str) else exclude_users or [])


@pytest.mark.parametrize(("sync_to_users", "exclude_users"), [("Missing", None), (False, "Missing")])
def test_playlist_user_resolution_still_rejects_unknown_users(sync_to_users, exclude_users):
    library = SimpleNamespace(users=["Guest"], account=SimpleNamespace(username="Owner"))
    builder = make_builder(playlist=True, library=library, sync_to_users=sync_to_users, exclude_users=exclude_users, valid_users=[])

    with pytest.raises(Failed, match="User: Missing not found in plex"):
        builder._resolve_playlist_users()


def test_playlist_owner_exclusion_still_deletes_owner_playlist(monkeypatch):
    monkeypatch.setattr(builder_module, "logger", FakeLogger())
    library = SimpleNamespace(users=["Guest"], account=SimpleNamespace(username="Owner"), delete=MagicMock())
    playlist = SimpleNamespace(title="Excluded Playlist")
    builder = make_builder(playlist=True, library=library, obj=playlist, sync_to_users="all", exclude_users="Owner", valid_users=[])

    builder._resolve_playlist_users()
    builder.exclude_admin_from_playlist()

    assert builder.valid_users == ["Guest"]
    library.delete.assert_called_once_with(playlist)


@pytest.mark.parametrize("level", ["legacy", "library", "file", "collection", "empty"])
def test_collection_asset_directory_precedence(tmp_path, level):
    paths = {}
    for name in ["legacy", "library", "file", "collection"]:
        directory = tmp_path / name
        directory.mkdir()
        paths[name] = str(directory)
    metadata = SimpleNamespace(asset_directory_is_mapping=False, asset_directory=[], collection_asset_directory=[paths["file"]] if level in ["file", "collection", "empty"] else [])
    library = SimpleNamespace(type="Movie", original_mapping_name="Movies", collection_asset_directory=[paths["library"]] if level != "legacy" else [])
    data = {"asset_directory": {"collections": [paths["collection"]]} if level == "collection" else None}
    builder = make_builder(asset_directory=[paths["legacy"]], library=library, data=data)
    methods = {"asset_directory": "asset_directory"} if level in ["collection", "empty"] else {}
    builder._resolve_collection_asset_directory(metadata, methods)
    expected = "file" if level == "empty" else level
    assert builder.collection_asset_directory == [paths[expected]]
    assert builder.asset_directory == [paths["legacy"]]
    assert builder.collection_assets_configured is (level != "legacy")


@pytest.mark.parametrize("kind", ["playlist", "overlay"])
def test_collection_asset_directory_does_not_redirect_other_builders(kind):
    builder = make_builder(asset_directory=["items"], **{kind: True})
    builder._resolve_collection_asset_directory(SimpleNamespace(), {})
    assert builder.collection_asset_directory == ["items"]
    assert builder.collection_assets_configured is False
    builder._resolve_collection_asset_directory(SimpleNamespace(), {"asset_directory": "asset_directory"})


@pytest.mark.parametrize("asset_folders", [True, False])
def test_collection_artwork_and_downloads_use_collection_root(tmp_path, asset_folders, monkeypatch):
    import modules.library as library_module
    from modules.request import Requests
    from tests.factories import make_plex

    monkeypatch.setattr(library_module, "logger", FakeLogger())

    item_root = tmp_path / "items"
    collection_root = tmp_path / "collections"
    item_root.mkdir()
    collection_root.mkdir()
    requests = Requests.__new__(Requests)
    requests.get_image = MagicMock(return_value=SimpleNamespace(headers={"Content-Type": "image/png"}, content=b"collection artwork"))
    library = make_plex(
        asset_directory=[str(item_root)],
        collection_asset_directory=[str(collection_root)],
        asset_folders=asset_folders,
        asset_depth=0,
        create_asset_folders=True,
        dimensional_asset_rename=False,
        show_missing_assets=True,
        prioritize_assets=False,
        download_url_assets=True,
        config=SimpleNamespace(Requests=requests),
    )
    builder = make_builder(
        library=library,
        asset_directory=[str(item_root)],
        collection_asset_directory=[str(collection_root)],
        collection_assets_configured=True,
        obj=SimpleNamespace(title="My Collection"),
        name="My Collection",
        details={},
        posters={"url_poster": "https://example.com/poster.png"},
        backgrounds={"url_background": "https://example.com/background.png"},
        logos={"url_logo": "https://example.com/logo.png"},
        square_arts={"url_square_art": "https://example.com/square.png"},
    )
    location, asset_name = builder._load_collection_assets()
    builder._pick_collection_artwork(location, asset_name)
    for image_type in ["poster", "background", "logo", "square_art"]:
        image = getattr(builder, f"collection_{image_type}")
        filename = image_type if asset_folders else (builder.name if image_type == "poster" else f"{builder.name}_{image_type}")
        expected = collection_root / builder.name / f"{filename}.png" if asset_folders else collection_root / f"{filename}.png"
        assert image.location == str(expected)
        assert expected.read_bytes() == b"collection artwork"
    assert list(item_root.iterdir()) == []
    # The saved files must be found again on a subsequent local asset lookup.
    found = library.find_item_assets(builder.name, asset_directory=builder.collection_asset_directory)
    assert all(image is not None for image in found[:4])


def test_collection_asset_downloads_still_respect_download_setting(tmp_path, monkeypatch):
    import modules.library as library_module
    from tests.factories import make_plex

    monkeypatch.setattr(library_module, "logger", FakeLogger())

    library = make_plex(prioritize_assets=False, download_url_assets=False)
    builder = make_builder(
        library=library,
        obj=SimpleNamespace(title="Collection"),
        collection_assets_configured=True,
        posters={"url_poster": "https://example.com/poster.png"},
        backgrounds={},
        logos={},
        square_arts={},
    )
    builder._pick_collection_artwork(str(tmp_path))
    assert builder.collection_poster.is_url
    assert list(tmp_path.iterdir()) == []


@pytest.mark.parametrize("source", ["tmdb_poster", "tvdb_poster", "tmdb_movie_details"])
def test_grouped_collection_assets_do_not_download_live_sources(tmp_path, source, monkeypatch):
    import modules.library as library_module
    from tests.factories import make_plex

    monkeypatch.setattr(library_module, "logger", FakeLogger())
    requests = SimpleNamespace(download_image=MagicMock())
    library = make_plex(prioritize_assets=False, download_url_assets=True, config=SimpleNamespace(Requests=requests))
    builder = make_builder(library=library, obj=SimpleNamespace(title="Collection"), collection_assets_configured=True, posters={source: "https://example.com/poster.png"}, backgrounds={}, logos={}, square_arts={})
    builder._pick_collection_artwork(str(tmp_path))
    assert builder.collection_poster.is_url
    requests.download_image.assert_not_called()
    assert list(tmp_path.iterdir()) == []


@pytest.mark.parametrize("value", ["plain", "list", "movies", "collections"])
def test_collection_artwork_override_preserves_item_roots(tmp_path, value):
    root = str(tmp_path)
    override = root if value == "plain" else [root] if value == "list" else {value: root}
    library = SimpleNamespace(type="Movie", collection_asset_directory=["inherited"])
    metadata = SimpleNamespace(asset_directory_is_mapping=False, asset_directory=[], collection_asset_directory=[])
    builder = make_builder(library=library, asset_directory=["items"], data={"asset_directory": override})
    builder._resolve_collection_asset_directory(metadata, {"asset_directory": "asset_directory"})
    assert builder.collection_asset_directory == [root]
    assert builder.collection_assets_configured
    assert builder.asset_directory == ["items"]


def test_plain_collection_file_roots_replace_inherited_collection_roots():
    library = SimpleNamespace(collection_asset_directory=["global collections"])
    metadata = SimpleNamespace(asset_directory_is_mapping=False, asset_directory=["file roots"], collection_asset_directory=[])
    builder = make_builder(library=library, asset_directory=["file roots"])
    builder._resolve_collection_asset_directory(metadata, {})
    assert builder.collection_asset_directory == ["file roots"]
    assert not builder.collection_assets_configured


@pytest.mark.parametrize("grouped", [False, True])
@pytest.mark.parametrize("inherited", [[], ["global collections"], ["library collections"]])
def test_collection_file_item_roots_preserve_mapping_inheritance(monkeypatch, grouped, inherited):
    from modules.meta import DataFile, MetadataFile

    monkeypatch.setattr("modules.meta.logger", FakeLogger())
    monkeypatch.setattr(DataFile, "load_file", lambda *args, **kwargs: {"collections": {"Test": {"library_all": True}}})
    library = SimpleNamespace(type="Movie", collections=[], collection_asset_directory=inherited)
    config = SimpleNamespace(GitHub=SimpleNamespace(configs_url=""), requested_files=[])
    roots = {"movies": ["file items"]} if grouped else ["file items"]
    metadata = MetadataFile(config, library, "File", "collections.yml", {}, roots, "collection")
    assert metadata.asset_directory == ["file items"]
    builder = make_builder(library=library, asset_directory=metadata.asset_directory)
    builder._resolve_collection_asset_directory(metadata, {})
    assert builder.collection_asset_directory == (inherited if grouped and inherited else ["file items"])
    assert builder.collection_assets_configured is bool(grouped and inherited)


@pytest.mark.parametrize("server", ["jellyfin", "emby", "silo"])
@pytest.mark.parametrize("level", ["movie", "show", "season", "episode"])
def test_native_all_builders_share_library_all_selection(server, level):
    builder = make_builder(library=SimpleNamespace(server=SimpleNamespace(type_name=server)), builder_level=level, builders=[])
    builder._plex(f"{server}_all", True)
    assert builder.builders == [("library_all", level)]


@pytest.mark.parametrize("method", ["jellyfin_all", "emby_all", "silo_all"])
def test_native_all_builder_rejects_wrong_server(method):
    builder = make_builder(library=SimpleNamespace(server=SimpleNamespace(type_name="plex")), builders=[])
    with pytest.raises(Failed, match="requires a"):
        builder._plex(method, True)
    assert builder.builders == []


def test_silo_item_metadata_skips_labels_without_reading_them(monkeypatch):
    logger = FakeLogger()
    monkeypatch.setattr(builder_module, "logger", logger)
    library = BatchLabelLibrary(1)
    library.server = SimpleNamespace(type_name="silo")
    library.item_labels = MagicMock(side_effect=AssertionError("Silo has no labels"))
    library.item_has_overlay = MagicMock(return_value=False)
    builder = make_builder(library=library, libraries=[library], items=[label_item(1)], item_details={"item_label": ["Favorite"], "non_item_remove_label": ["Old"]})
    builder.update_item_details()
    library.item_labels.assert_not_called()
    library.search.assert_not_called()
    assert len(logger.warning_messages) == 2
    assert not logger.error_messages


class TestOverlayCollectionLookup:
    def _library(self):
        library = MagicMock()
        library.is_movie = True
        library.is_show = False
        library.is_music = False
        library.type = "Movie"
        library.mass_collection_mode = None
        library.minimum_items = 1
        library.collection_order = "release"
        library.default_collection_order = "release"
        library.sync_mode = "sync"
        library.split.side_effect = lambda key: (key, "", key)
        library.get_collection.side_effect = Failed("Plex Error: Collection not found")
        return library

    def _config(self):
        config = MagicMock()
        config.no_report = True
        config.no_missing = True
        return config

    def test_overlay_does_not_look_up_a_collection_with_its_name(self, monkeypatch):
        monkeypatch.setattr(builder_module, "logger", FakeLogger())
        monkeypatch.setattr(builder_module, "Overlay", lambda *args, **kwargs: SimpleNamespace(name="Gallop"))
        library = self._library()

        builder = CollectionBuilder(self._config(), MagicMock(), "Gallop", {"overlay": {"name": "Gallop"}, "library_all": True}, library=library, overlay=True)

        assert builder.obj is None
        library.get_collection.assert_not_called()

    def test_collection_still_looks_up_its_existing_collection(self, monkeypatch):
        monkeypatch.setattr(builder_module, "logger", FakeLogger())
        library = self._library()

        CollectionBuilder(self._config(), MagicMock(), "Gallop", {"library_all": True}, library=library)

        library.get_collection.assert_called_once_with("Gallop", force_search=True)


class TestNativeItemProviderFilters:
    """TMDb, TVDb and IMDb filters on Jellyfin, Emby and Silo items, which aren't plexapi objects (#3931)."""

    @pytest.fixture(autouse=True)
    def fake_logger(self, monkeypatch):
        logger = FakeLogger()
        monkeypatch.setattr(builder_module, "logger", logger)
        return logger

    @staticmethod
    def _builder(item, filters, is_movie, movie_map=None, show_map=None, imdb_map=None, tmdb=None, tvdb=None, imdb=None, convert=None):
        library = SimpleNamespace(
            reload=lambda value: value,
            movie_rating_key_map=movie_map or {},
            show_rating_key_map=show_map or {},
            imdb_rating_key_map=imdb_map or {},
            is_movie=is_movie,
            check_filters=lambda *args: True,
        )
        config = SimpleNamespace(TMDb=tmdb or MagicMock(), TVDb=tvdb or MagicMock(), IMDb=imdb or MagicMock(), Convert=convert or MagicMock())
        builder = make_builder(library=library, config=config, filters=[filters], details={"only_filter_missing": False}, language="en")
        del builder.check_filters
        builder.check_tmdb_filters = MagicMock(return_value=True)
        builder.check_tvdb_filters = MagicMock(return_value=True)
        builder.check_imdb_filters = MagicMock(return_value=True)
        return builder

    @staticmethod
    def _emby(row):
        from modules.mediabrowser import MediaBrowserItem

        return MediaBrowserItem(row, MagicMock(server=SimpleNamespace(type_name="emby")))

    def test_emby_movie_gets_tmdb_data_for_original_language(self):
        item = self._emby({"Id": "m1", "Name": "Pan's Labyrinth", "Type": "Movie", "ProviderIds": {"Tmdb": "1417"}})
        tmdb = MagicMock()
        builder = self._builder(item, [("original_language", ["es"])], True, movie_map={"m1": 1417}, tmdb=tmdb)
        assert builder.check_filters(item, "1/1") is True
        tmdb.get_movie.assert_called_once_with(1417)
        builder.check_tmdb_filters.assert_called_once_with(tmdb.get_movie.return_value, [("original_language", ["es"])], True)

    def test_emby_series_uses_its_own_tmdb_id_for_origin_country(self):
        item = self._emby({"Id": "s1", "Name": "Money Heist", "Type": "Series", "ProviderIds": {"Tmdb": "71446"}})
        tmdb, convert = MagicMock(), MagicMock()
        builder = self._builder(item, [("origin_country", ["es"])], False, tmdb=tmdb, convert=convert)
        assert builder.check_filters(item, "1/1") is True
        tmdb.get_show.assert_called_once_with(71446)
        convert.tvdb_to_tmdb.assert_not_called()

    def test_silo_series_without_tmdb_id_converts_from_tvdb(self):
        from modules.silo import SiloItem

        item = SiloItem({"content_id": "s1", "title": "Dark", "type": "series", "tvdb_id": 334824}, MagicMock(server=SimpleNamespace(type_name="silo")))
        tmdb, convert = MagicMock(), MagicMock()
        convert.tvdb_to_tmdb.return_value = 70523
        builder = self._builder(item, [("origin_country", ["de"])], False, show_map={"s1": 334824}, tmdb=tmdb, convert=convert)
        assert builder.check_filters(item, "1/1") is True
        convert.tvdb_to_tmdb.assert_called_once_with(334824, fail=True)
        tmdb.get_show.assert_called_once_with(70523)

    def test_emby_series_gets_tvdb_and_imdb_data(self):
        item = self._emby({"Id": "s1", "Name": "Dark", "Type": "Series", "ProviderIds": {"Tvdb": "334824", "Imdb": "tt5753856"}})
        tvdb, imdb = MagicMock(), MagicMock()
        builder = self._builder(item, [("tvdb_status", "Ended"), ("imdb_keyword", ["time-travel"])], False, show_map={"s1": 334824}, imdb_map={"s1": "tt5753856"}, tvdb=tvdb, imdb=imdb)
        assert builder.check_filters(item, "1/1") is True
        tvdb.get_tvdb_obj.assert_called_once_with(334824)
        imdb.keywords.assert_called_once_with("tt5753856", "en")

    def test_emby_movie_without_ids_fails_the_filter_with_a_warning(self, fake_logger):
        logger = fake_logger
        item = self._emby({"Id": "m1", "Name": "Unknown", "Type": "Movie"})
        builder = self._builder(item, [("original_language", ["es"])], True)
        assert builder.check_filters(item, "1/1") is False
        assert logger.warning_messages == ["Filter Error: No TMDb ID found for Unknown"]

    def test_tracker_sync_ids_include_emby_movies_and_series(self):
        movie = self._emby({"Id": "m1", "Name": "Heat", "Type": "Movie"})
        series = self._emby({"Id": "s1", "Name": "Dark", "Type": "Series"})
        library = SimpleNamespace(movie_rating_key_map={"m1": 949}, show_rating_key_map={"s1": 334824})
        builder = make_builder(libraries=[library], missing_movies=[], missing_shows=[])
        assert builder._tracker_sync_ids("Trakt", False, items=[movie, series]) == [({"tmdb": 949}, "movie"), ({"tvdb": 334824}, "show")]


@pytest.mark.parametrize(
    ("title", "expected"),
    [
        ("The Mummy", "Mummy, The"),
        ("A Quiet Place", "Quiet Place, A"),
        ("An American Tail", "American Tail, An"),
        ("Theodore Rex", "Theodore Rex"),
        ("Anastasia", "Anastasia"),
        ("Iron Man", "Iron Man"),
        ("The", "The"),
        ("the Mummy", "the Mummy"),
    ],
)
def test_sort_title_moves_leading_article(title, expected):
    from modules.builder import _article_last

    assert _article_last(title) == expected


@pytest.mark.parametrize(("name", "expected"), [("The Mummy Collection", "!010_Mummy Collection, The"), ("Iron Man Collection", "!010_Iron Man Collection")])
def test_update_details_sort_title_moves_leading_article(monkeypatch, name, expected):
    from tests.factories import make_builder

    monkeypatch.setattr(builder_module, "logger", FakeLogger())
    collection = MagicMock(titleSort="old", summary=None)
    library = MagicMock()
    library.upload_images.return_value = (False, False, False, False)
    del library.update_collection_details
    builder = make_builder(
        library=library,
        obj=collection,
        name=name,
        mapping_name=name,
        summaries={},
        details={"sort_title": "!010_<<title>>"},
        hub_priority=None,
        collection_logo=None,
        collection_square_art=None,
        url_theme=None,
        file_theme=None,
        posters={},
        backgrounds={},
        logos={},
        square_arts={},
    )
    assert "Metadata" in builder.update_details()
    collection.editSortTitle.assert_called_once_with(expected)


class TestDeleteNotScheduled:
    def _builder(self, monkeypatch, lookup=None, delete=None):
        monkeypatch.setattr(builder_module, "logger", FakeLogger())
        library = MagicMock()
        library.get_collection.side_effect = lookup
        library.get_collection.return_value = SimpleNamespace(title="Christmas Movies")
        builder = make_builder(library=library, name="Christmas Movies", playlist=False, deleted=False)
        builder.delete = MagicMock(side_effect=delete, return_value="Collection Christmas Movies deleted")
        return builder

    def test_deleted(self, monkeypatch):
        builder = self._builder(monkeypatch)
        assert builder._delete_not_scheduled() == " and was deleted"
        assert builder.deleted is True

    def test_not_found(self, monkeypatch):
        builder = self._builder(monkeypatch, lookup=Failed("Silo Error: Collection Christmas Movies not found"))
        assert builder._delete_not_scheduled() == " and could not be found to delete"
        builder.delete.assert_not_called()
        assert builder.deleted is False

    def test_refused_delete_reports_the_server_error(self, monkeypatch):
        refusal = Failed("Silo Error: DELETE /admin/collections/1 returned 409: The collection is used by a section.")
        builder = self._builder(monkeypatch, delete=refusal)
        assert builder._delete_not_scheduled() == " but could not be deleted"
        assert str(refusal) in builder_module.logger.error_messages
        assert builder.deleted is False


@pytest.mark.parametrize("kind", ["silo", "jellyfin", "emby"])
@pytest.mark.parametrize("level", ["season", "episode"])
@pytest.mark.parametrize("wrapped", [False, True])
def test_native_overlay_resolution_search_uses_builder_level(kind, level, wrapped):
    from modules.mediabrowser import MediaBrowserClient, MediaBrowserItem
    from modules.silo import SiloClient, SiloItem
    from tests.server_fakes import browser_library, browser_server, silo_library, silo_server

    if kind == "silo":
        library = silo_library(SiloClient(silo_server()), is_movie=False, is_show=True, type="Show")
        library._country_names = lambda: {}
        child = SiloItem({"content_id": "child", "type": level, "title": "Example", "versions": [{"resolution": "720p"}]}, library)
    else:
        library = browser_library(MediaBrowserClient(browser_server(kind)), kind=kind)
        library.is_movie, library.is_show, library.type = False, True, "Show"
        child = MediaBrowserItem({"Id": "child", "Type": level.title(), "Name": "Example", "MediaSources": [{"MediaStreams": [{"Type": "Video", "Width": 1280, "Height": 720}]}]}, library)
    library.get_all = MagicMock(return_value=[child])
    builder = make_builder(library=library, builder_level=level)
    definition = {"all": {"any": {"resolution.regex": "(?i)720|hd"}}}
    builder._plex("library_search", {"local_collection_search": definition} if wrapped else definition)
    method, search = builder.builders[0]
    assert library.get_rating_keys(method, search) == [("child", "ratingKey")]
    assert library.get_all.call_args.kwargs["builder_level"] == level


# ═══════════════════════════════════════════════════════════════════════
# library_all / library_search and their deprecated names
# ═══════════════════════════════════════════════════════════════════════


class TestDeprecatedBuilderNames:
    build = staticmethod(make_library_builder)

    @pytest.mark.parametrize(
        "old, new, value, expected",
        [
            ("plex_all", "library_all", True, ("library_all", "movie")),
            ("Plex_All", "library_all", True, ("library_all", "movie")),
            ("plex_search", "library_search", {"any": {"genre": "Action"}}, ("library_search", (1, "Search", "?genre=1"))),
        ],
    )
    def test_deprecated_name_builds_the_same_builder_and_warns(self, monkeypatch, old, new, value, expected):
        logger = FakeLogger()
        monkeypatch.setattr(builder_module, "logger", logger)
        data = {old: value}

        old_builder = self.build(monkeypatch, data)
        assert old_builder.builders == [expected]
        assert data == {old: value}
        assert logger.warning_messages == [f"Collection Warning: {old.lower()} is deprecated; use {new} instead. Found in Picks in config/Movies.yml; later uses in the same file aren't reported."]

        logger.warning_messages.clear()
        assert self.build(monkeypatch, {new: value}).builders == [expected]
        assert logger.warning_messages == []

    def test_plex_pilots_is_a_deprecated_library_pilots_alias(self, monkeypatch):
        logger = FakeLogger()
        monkeypatch.setattr(builder_module, "logger", logger)
        data = {"plex_pilots": True, "builder_level": "episode"}

        builder = self.build(monkeypatch, data, is_show=True)

        assert builder.builders == [("library_pilots", "episode")]
        assert data == {"plex_pilots": True, "builder_level": "episode"}
        assert logger.warning_messages == ["Collection Warning: plex_pilots is deprecated; use library_pilots instead. Found in Picks in config/Movies.yml; later uses in the same file aren't reported."]

    def test_deprecated_name_is_reported_once_per_file(self, monkeypatch):
        logger = FakeLogger()
        monkeypatch.setattr(builder_module, "logger", logger)
        config = MagicMock()
        config.no_report = True
        config.no_missing = True
        config.deprecated_builder_warnings = set()

        self.build(monkeypatch, {"plex_all": True}, config=config)
        self.build(monkeypatch, {"plex_all": True}, config=config)
        self.build(monkeypatch, {"plex_all": True}, config=config, path="config/Other.yml")
        self.build(monkeypatch, {"plex_search": {"any": {"genre": "Action"}}}, config=config)

        assert [message.split(";")[0] for message in logger.warning_messages] == [
            "Collection Warning: plex_all is deprecated",
            "Collection Warning: plex_all is deprecated",
            "Collection Warning: plex_search is deprecated",
        ]
        assert "config/Other.yml" in logger.warning_messages[1]

    @pytest.mark.parametrize(
        "definition, template, expected, warned",
        [
            ({}, {"plex_all": True}, [("library_all", "movie")], ["plex_all"]),
            ({}, {"plex_search": {"any": {"genre": "Action"}}}, [("library_search", (1, "Search", "?genre=1"))], ["plex_search"]),
            ({"library_search": {"any": {"genre": "Action"}}}, {"plex_all": True}, [("library_search", (1, "Search", "?genre=1")), ("library_all", "movie")], ["plex_all"]),
            # The definition's own library_all wins, so the template's plex_all is skipped without a warning.
            ({"library_all": True}, {"plex_all": True}, [("library_all", "movie")], []),
            ({"plex_all": True}, {"plex_all": True}, [("library_all", "movie")], ["plex_all"]),
        ],
    )
    def test_deprecated_name_from_a_template_is_renamed(self, monkeypatch, definition, template, expected, warned):
        logger = FakeLogger()
        monkeypatch.setattr(builder_module, "logger", logger)

        builder = self.build(monkeypatch, {"template": {"name": "Shared"}, **definition}, template=template)

        assert builder.builders == expected
        assert [message.split(";")[0] for message in logger.warning_messages] == [f"Collection Warning: {name} is deprecated" for name in warned]

    @pytest.mark.parametrize("old, new", [("plex_all", "library_all"), ("plex_search", "LIBRARY_SEARCH"), ("plex_pilots", "library_pilots"), ("jellyfin_all", "library_all"), ("emby_all", "library_all"), ("silo_all", "library_all")])
    def test_deprecated_and_new_name_together_is_an_error(self, monkeypatch, old, new):
        with pytest.raises(builder_module.BuilderValidationError, match=f"{old} and {new.lower()} can't be used together"):
            self.build(monkeypatch, {old: True, new: True})

    @pytest.mark.parametrize("method", ["jellyfin_all", "emby_all", "silo_all"])
    def test_server_named_all_builders_keep_their_name_until_the_server_check(self, method):
        data = {method: True, "filters": {"year.gte": 2000}}
        renamed, deprecated = CollectionBuilder._rename_deprecated_builders(data, "Collection")
        assert renamed is data
        assert deprecated == [method]

    def test_definition_without_deprecated_names_is_not_copied(self):
        data = {"library_all": True}
        assert CollectionBuilder._rename_deprecated_builders(data, "Collection") == (data, [])
        assert CollectionBuilder._rename_deprecated_builders(data, "Collection")[0] is data

    @pytest.mark.parametrize("method", ["library_all", "library_search", "library_pilots", "plex_pilots"])
    def test_library_builders_run_on_the_library_server(self, method):
        assert builder_module.is_library_method(method)
        assert builder_module._service_lock_key(method) == "plex"


@pytest.mark.parametrize("alias", ["jellyfin_all", "emby_all", "silo_all"])
def test_definition_overrides_server_alias_from_template(monkeypatch, alias):
    monkeypatch.setattr(builder_module, "logger", FakeLogger())
    builder = TestDeprecatedBuilderNames.build(monkeypatch, {"template": {"name": "Shared"}, "library_all": True}, template={alias: True})
    assert builder.builders == [("library_all", "movie")]


def _collection_builder_library():
    def get_collection(_name, **_kwargs):
        raise Failed("not found")

    def split(text):
        lowered = str(text).lower()
        return lowered, "", lowered

    return SimpleNamespace(
        name="Movies",
        collections=[],
        is_show=False,
        is_music=False,
        is_movie=True,
        type="Movie",
        Plex=SimpleNamespace(language="en"),
        show_filtered=False,
        show_unfiltered=False,
        show_options=False,
        show_missing=False,
        save_report=False,
        missing_only_released=False,
        only_filter_missing=False,
        asset_folders=False,
        create_asset_folders=False,
        delete_below_minimum=False,
        delete_not_scheduled=False,
        changes_webhooks=None,
        mass_collection_mode=None,
        minimum_items=1,
        ignore_ids=[],
        ignore_imdb_ids=[],
        sync_mode="append",
        default_collection_order=None,
        asset_directory=[],
        collection_asset_directory=[],
        Seerr=None,
        Radarr=None,
        Sonarr=None,
        Lidarr=None,
        Tautulli=None,
        Tracearr=None,
        get_collection=get_collection,
        split=split,
    )


def _collection_builder_config(tmdb_client):
    return SimpleNamespace(
        TMDb=tmdb_client,
        Cache=None,
        FlickList=None,
        Listrr=None,
        WeTrakr=None,
        LastFM=None,
        YouTubeMusic=None,
        MyAnimeList=None,
    )


def test_builder_pops_cached_tmdb_collection_ids_and_skips_from_cache_not_found(monkeypatch):
    from modules.util import NonExisting

    monkeypatch.setattr(builder_module, "logger", FakeLogger())
    tmdb_client = SimpleNamespace(validate_tmdb_ids=MagicMock(side_effect=builder_module.tmdb.NotFound("TMDb Warning: Cached Collection ID(s) [999] are no longer on TMDb.", from_cache=True)))
    metadata = SimpleNamespace(type="File", language="en", asset_directory=None, collection_asset_directory=None, asset_directory_is_mapping=False)
    config = _collection_builder_config(tmdb_client)

    with pytest.raises(NonExisting):
        CollectionBuilder(config, metadata, "Stale Franchise", {"tmdb_collection": 999, "cached_tmdb_collection_ids": [999]}, library=_collection_builder_library())

    tmdb_client.validate_tmdb_ids.assert_called_once_with(999, "tmdb_collection", cached_collection_ids={999})


def test_builder_still_raises_not_found_for_configured_collection_in_file(monkeypatch):
    monkeypatch.setattr(builder_module, "logger", FakeLogger())
    tmdb_client = SimpleNamespace(validate_tmdb_ids=MagicMock(side_effect=builder_module.tmdb.NotFound("TMDb Error: No Collection found on TMDb for ID(s) [999].")))
    metadata = SimpleNamespace(type="File", language="en", asset_directory=None, collection_asset_directory=None, asset_directory_is_mapping=False)
    config = _collection_builder_config(tmdb_client)

    with pytest.raises(builder_module.tmdb.NotFound):
        CollectionBuilder(config, metadata, "Configured Franchise", {"tmdb_collection": 999}, library=_collection_builder_library())

    tmdb_client.validate_tmdb_ids.assert_called_once_with(999, "tmdb_collection")
