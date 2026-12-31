"""Server filtering skips complete playlists while keeping missing names as errors."""

import ast
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from modules import util
from modules.builder import CollectionBuilder
from modules.library_config import expand_libraries
from modules.util import BuilderValidationError, Deleted, Failed, NotScheduled, ServiceError
from tests.conftest import FakeLogger

ROOT = Path(__file__).resolve().parents[1]


@pytest.fixture
def logger(monkeypatch):
    logger = FakeLogger()
    logger.stacktrace = MagicMock()
    monkeypatch.setattr("modules.builder.logger", logger)
    return logger


def playlist_config(selected=("Movies",), filtered=("Emby Movies", "Emby TV Shows")):
    config = MagicMock()
    config.no_report = config.no_missing = True
    config.general = {"playlist_sync_to_users": None, "playlist_exclude_users": None}
    config.server_filtered_libraries = set(filtered)
    config.library_map = {}
    plex_server = SimpleNamespace(machineIdentifier="same-server", friendlyName="Test Plex")
    for name in selected:
        library = MagicMock()
        library.name = library.original_mapping_name = name
        library.PlexServer = plex_server
        library.type = "Movie"
        library.is_movie, library.is_show, library.is_music = True, False, False
        library.mass_collection_mode = None
        library.minimum_items = 1
        library.default_collection_order = None
        library.collection_order = "release"
        library.sync_mode = "sync"
        library.split.side_effect = lambda key: (key, "", key)
        library.get_playlist.return_value = None
        config.library_map[name] = library
    config.libraries = config.run_libraries = list(config.library_map.values())
    config.TextFile.validate_text.side_effect = lambda value: value
    return config


@pytest.mark.parametrize("kind", ["plex", "emby", "jellyfin", "silo"])
def test_backend_filters_record_excluded_target_identities(kind):
    servers = {name: SimpleNamespace(type_name=name) for name in ["plex", "emby", "jellyfin", "silo"]}
    libraries = {"Movies": {"servers": {name: {} for name in servers}}, "Legacy": {}}
    excluded = set()
    selected = expand_libraries(libraries, servers, server_types=[kind], server_filtered_libraries=excluded)
    expected_selected = {f"Movies@{kind}"} | ({"Legacy"} if kind == "plex" else set())
    assert {name for name, _ in selected} == expected_selected
    assert excluded == ({f"Movies@{name}" for name in servers} | {"Legacy"}) - expected_selected


@pytest.mark.parametrize("requested", [None, ["Movies"], ["Movies@second"]])
def test_named_server_filters_intersect_with_library_selection(requested):
    servers = {name: SimpleNamespace(type_name="plex") for name in ["first", "second"]}
    libraries = {"Movies": {"servers": {"first": {}, "second": {}}}, "Other": {"server": "first"}}
    excluded = set()
    result = expand_libraries(libraries, servers, requested=requested, requested_servers=["second"], server_filtered_libraries=excluded)
    assert [name for name, _ in result] == ["Movies@second"]
    assert excluded == ({"Movies@first", "Other"} if requested is None else {"Movies@first"} if requested == ["Movies"] else set())


def test_library_selection_alone_does_not_record_server_exclusions():
    excluded = set()
    assert expand_libraries({"Movies": {}, "TV Shows": {}}, {}, requested=["Movies"], server_filtered_libraries=excluded) == [("Movies", {})]
    assert excluded == set()


@pytest.mark.parametrize("libraries", ["Emby Movies", "Emby Movies, Emby TV Shows", ["Emby Movies", "Emby TV Shows"], ["Movies", "Emby Movies"], ["Emby Movies", "Movies"]])
def test_playlist_requiring_filtered_library_is_skipped_before_lookup(logger, libraries):
    config = playlist_config()
    with pytest.raises(NotScheduled, match="excluded by server filters"):
        CollectionBuilder(config, MagicMock(), "Native Queue", {"libraries": libraries, "text": "tmdb:123"})
    config.library_map["Movies"].get_playlist.assert_not_called()
    config.library_map["Movies"].create_playlist.assert_not_called()
    config.library_map["Movies"].delete.assert_not_called()


@pytest.mark.parametrize("libraries", [["Emby Movies", "Typo"], ["Typo", "Emby Movies"], ["Movies", "Typo"], ["Typo"]])
def test_undefined_library_still_errors_even_with_filtered_library(logger, libraries):
    config = playlist_config()
    with pytest.raises(BuilderValidationError, match="Library 'Typo' not defined"):
        CollectionBuilder(config, MagicMock(), "Invalid Queue", {"libraries": libraries, "text": "tmdb:123"})


@pytest.mark.parametrize("missing", ["Failed Connection", "Unselected Library", "Shared Movies"])
def test_other_missing_names_are_not_treated_as_server_exclusions(logger, missing):
    config = playlist_config(filtered={"Shared Movies@emby"})
    with pytest.raises(BuilderValidationError, match=f"Library '{missing}' not defined"):
        CollectionBuilder(config, MagicMock(), "Invalid Queue", {"libraries": missing, "text": "tmdb:123"})


def test_template_supplied_libraries_use_the_same_filter_check(logger):
    config = playlist_config()
    metadata = MagicMock()
    metadata.apply_template.return_value = {"libraries": "Emby Movies, Emby TV Shows", "text": "tmdb:123"}
    with pytest.raises(NotScheduled, match="Emby Movies, Emby TV Shows"):
        CollectionBuilder(config, metadata, "Template Queue", {"template": {"name": "native"}})
    metadata.apply_template.assert_called_once()


@pytest.mark.parametrize("explicit", [True, False])
def test_selected_and_default_playlist_libraries_continue_building(logger, explicit):
    config = playlist_config(selected=["Movies", "TV Shows"])
    data = {"text": "tmdb:123", **({"libraries": "Movies, TV Shows"} if explicit else {})}
    builder = CollectionBuilder(config, MagicMock(), "Selected Queue", data)
    assert [library.name for library in builder.libraries] == ["Movies", "TV Shows"]
    assert builder.builders
    assert logger.error_messages == []


@pytest.mark.parametrize("references,expected", [("Emby Movies", "Not Scheduled"), ("Emby Movies, Typo", "Kometa Failure")])
def test_runner_logs_server_exclusion_without_traceback_or_notification(logger, references, expected):
    source = ast.parse((ROOT / "kometa.py").read_text(encoding="utf-8"))
    function = next(node for node in source.body if isinstance(node, ast.FunctionDef) and node.name == "run_playlists")
    namespace = {"CollectionBuilder": CollectionBuilder, "datetime": datetime, "logger": logger, "util": util, "run_args": {"tests": False}, "Deleted": Deleted, "NotScheduled": NotScheduled, "Failed": Failed, "ServiceError": ServiceError}
    exec(compile(ast.Module(body=[function], type_ignores=[]), "kometa-playlists", "exec"), namespace)
    config = playlist_config()
    config.playlist_files = [MagicMock(language="en", playlists={"Native Queue": {"libraries": references, "text": "tmdb:123"}}, music_playlists={})]

    status, stats = namespace["run_playlists"](config)

    assert status["Native Queue"]["status"] == expected, logger.error_messages
    assert stats["created"] == stats["modified"] == stats["deleted"] == 0
    if expected == "Not Scheduled":
        assert any("excluded by server filters" in line for line in logger.info_messages)
        assert status["Native Queue"]["errors"] == []
        assert logger.error_messages == []
        logger.stacktrace.assert_not_called()
        config.notify.assert_not_called()
    else:
        assert "Library 'Typo' not defined" in logger.error_messages[0]
        logger.stacktrace.assert_called_once()
        config.notify.assert_called_once()
