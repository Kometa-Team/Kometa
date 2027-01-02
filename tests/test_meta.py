"""Tests for modules/meta.py — DataFile / MetadataFile / PlaylistFile.

Focuses on file-path parsing, template validation, and config-file
loading logic that can be tested without real Plex/GitHub connections.
"""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest
from plexapi.exceptions import BadRequest
from requests.exceptions import RequestException
from ruamel.yaml import YAML

import modules.builder  # noqa: F401 — pre-import to break circular deps
from modules import tmdb
from modules.meta import DataFile, MetadataFile
from modules.util import Failed
from tests.conftest import FakeLogger, FakeRequests
from tests.factories import make_datafile


@pytest.mark.parametrize("role", ["director", "writer", "producer"])
def test_people_discovery_ignores_other_servers_cached_credits(role, monkeypatch):
    from modules.mediabrowser import JellyfinMediaServer
    from modules.meta import _people_cache_key

    logger = FakeLogger()
    monkeypatch.setattr("modules.meta.logger", logger)
    monkeypatch.setattr(DataFile, "load_file", lambda *args, **kwargs: {"dynamic_collections": {"People": {"type": role, "data": {"minimum": 1}}}})
    native_person = SimpleNamespace(id="native-person", tag="Native Person")
    item = SimpleNamespace(title="Movie", ratingKey="native-movie", **{f"{role}s": [native_person]})
    library = SimpleNamespace(
        server=JellyfinMediaServer("http://jellyfin", "secret", user_id="user"),
        library_id="movies",
        original_mapping_name="Movies",
        type="Movie",
        is_movie=True,
        is_show=False,
        is_music=False,
        collections=[],
        metadatas=[],
        get_all=lambda ignore_schedule_scope=False: [item],
        get_ids=lambda item: (154, None, None),
        reload=MagicMock(return_value=item),
    )
    cache = MagicMock()
    cache.query_plex_people.side_effect = lambda key, role: ([{"id": "silo-person", "name": "Wrong Server Person"}], False) if key == "tmdb:154" else (None, None)
    config = SimpleNamespace(GitHub=SimpleNamespace(configs_url="", translation_keys=["en"]), requested_files=[], Cache=cache)

    metadata_file = MetadataFile(config, library, "File", "test.yml", {}, None, "collection")

    assert logger.error_messages == []
    assert "Native Person" in metadata_file.collections
    assert "Wrong Server Person" not in metadata_file.collections
    key = _people_cache_key(library, item, "tmdb:154")
    cache.query_plex_people.assert_called_once_with(key, role)
    cache.update_plex_people.assert_called_once_with(key, role, [{"id": "native-person", "name": "Native Person"}], False)


def test_people_cache_scope_includes_server_library_profile_user_and_item():
    from copy import copy

    from modules.meta import _people_cache_key
    from modules.silo import SiloMediaServer

    library = SimpleNamespace(server=SiloMediaServer("http://server", "secret", profile_id="profile"), library_id="movies")
    item = SimpleNamespace(ratingKey="movie")
    key = _people_cache_key(library, item, "tmdb:154")
    for owner, attribute, value in [(library.server, "url", "http://other"), (library.server, "type_name", "jellyfin"), (library, "library_id", "other"), (library.server, "profile_id", "other"), (item, "ratingKey", "other")]:
        original = getattr(owner, attribute)
        setattr(owner, attribute, value)
        assert _people_cache_key(library, item, "tmdb:154") != key
        setattr(owner, attribute, original)
    another_profile = copy(library)
    another_profile.server = copy(library.server)
    another_profile.server.user_id = "user"
    assert _people_cache_key(another_profile, item, "tmdb:154") != key
    assert "secret" not in key


def test_dynamic_collection_duplicate_check_uses_per_key_name(monkeypatch):
    logger = FakeLogger()
    monkeypatch.setattr("modules.meta.logger", logger)
    data = {
        "templates": {"named": {"name": "<<name_<<key>>>", "custom": "<<value>>"}},
        "dynamic_collections": {
            "Universes": {
                "type": "custom",
                "data": {"arrow": "Arrowverse"},
                "template": ["named"],
            }
        },
    }
    monkeypatch.setattr(DataFile, "load_file", lambda *args, **kwargs: data)
    library = SimpleNamespace(type="Show", name="Shows", collections=[], metadatas=[], is_music=False, is_movie=False, is_show=True, agent="tv.plex.agents.series")
    config = SimpleNamespace(GitHub=SimpleNamespace(configs_url="", translation_keys=["en"]), requested_files=[])

    metadata = MetadataFile(config, library, "File", "universe.yml", {"name_arrow": "Arrowverse Universe"}, None, "collection")

    assert list(metadata.collections) == ["Arrowverse Universe"]
    assert metadata.collections["Arrowverse Universe"]["name"] == "Arrowverse Universe"
    library.collections.extend(metadata.collections)
    franchise_data = {
        "templates": data["templates"],
        "dynamic_collections": {
            "Franchises": {
                "type": "custom",
                "data": {"1412": "Arrowverse"},
                "template": ["named"],
            }
        },
    }
    monkeypatch.setattr(DataFile, "load_file", lambda *args, **kwargs: franchise_data)

    franchise = MetadataFile(config, library, "File", "franchise.yml", {}, None, "collection")

    assert list(franchise.collections) == ["Arrowverse"]
    assert "Skipping duplicate collection" not in logger.warning_messages


# ═══════════════════════════════════════════════════════════════════════
# Helpers
# ═══════════════════════════════════════════════════════════════════════


def make_metadata_file(library):
    import modules.meta as meta_module

    test_logger = FakeLogger()
    meta_module.logger = test_logger
    metadata_file = MetadataFile.__new__(MetadataFile)
    metadata_file.library = library
    metadata_file.type_str = "Metadata File"
    return metadata_file, test_logger


# ═══════════════════════════════════════════════════════════════════════
# dynamic tmdb_collection discovery
# ═══════════════════════════════════════════════════════════════════════


def test_dynamic_tmdb_collection_skips_plex_discovered_notfound(monkeypatch):
    logger = FakeLogger()
    monkeypatch.setattr("modules.meta.logger", logger)
    monkeypatch.setattr(tmdb, "logger", logger)
    monkeypatch.setattr(
        DataFile,
        "load_file",
        lambda *args, **kwargs: {"dynamic_collections": {"Franchises": {"type": "tmdb_collection"}}},
    )
    stale_item = SimpleNamespace(title="Deleted Movie", guid="plex://movie/deleted")
    valid_item = SimpleNamespace(title="Valid Movie", guid="plex://movie/valid")
    library = SimpleNamespace(
        original_mapping_name="Movies",
        type="Movie",
        is_movie=True,
        is_show=False,
        is_music=False,
        agent="tv.plex.agents.movie",
        collections=[],
        metadatas=[],
        get_all=MagicMock(return_value=[stale_item, valid_item]),
        get_ids=MagicMock(side_effect=[(1450305, None, None), (550, None, None)]),
        get_all_collections=MagicMock(return_value=[]),
    )
    tmdb_client = tmdb.TMDb.__new__(tmdb.TMDb)
    tmdb_client.config = SimpleNamespace(Convert=MagicMock())
    tmdb_client.get_movie = MagicMock(
        side_effect=[
            tmdb.NotFound("TMDb Error: No Movie found for TMDb ID: 1450305"),
            SimpleNamespace(collection_id=10, collection_name="Valid Franchise"),
        ]
    )
    config = SimpleNamespace(
        GitHub=SimpleNamespace(configs_url="", translation_keys=["en"]),
        requested_files=[],
        TMDb=tmdb_client,
    )

    metadata_file = MetadataFile(config, library, "File", "test.yml", {}, None, "collection")

    assert "Valid Franchise" in metadata_file.collections
    assert logger.error_messages == []
    assert "TMDb Error: No Movie found for TMDb ID: 1450305" in logger.debug_messages


@pytest.mark.parametrize(
    ("auto_type", "library_type", "is_movie"),
    [("original_language", "Movie", True), ("origin_country", "Show", False)],
)
def test_dynamic_tmdb_attribute_discovery_ignores_notfound(auto_type, library_type, is_movie, monkeypatch):
    monkeypatch.setattr("modules.meta.logger", FakeLogger())
    monkeypatch.setattr(
        DataFile,
        "load_file",
        lambda *args, **kwargs: {"dynamic_collections": {"TMDb Attributes": {"type": auto_type}}},
    )
    item = SimpleNamespace(title="Deleted Movie", guid="plex://movie/deleted")
    library = SimpleNamespace(
        original_mapping_name="Movies",
        type=library_type,
        is_movie=is_movie,
        is_show=not is_movie,
        is_music=False,
        agent="tv.plex.agents.movie",
        collections=[],
        metadatas=[],
        get_all=MagicMock(return_value=[item]),
        get_ids=MagicMock(return_value=(1450305, None, None)),
        get_all_collections=MagicMock(return_value=[]),
    )
    tmdb_client = MagicMock()
    tmdb_client.get_item.return_value = SimpleNamespace(
        language_iso="en",
        language_name="English",
        countries=[SimpleNamespace(iso_3166_1="US", name="United States")],
    )
    config = SimpleNamespace(
        GitHub=SimpleNamespace(configs_url="", translation_keys=["en"]),
        requested_files=[],
        TMDb=tmdb_client,
    )

    MetadataFile(config, library, "File", "test.yml", {}, None, "collection")

    tmdb_client.get_item.assert_called_once_with(item, 1450305, None, None, is_movie=is_movie, ignore_not_found=True)


@pytest.mark.parametrize("auto_type", ["actor", "director", "writer", "producer", "decade", "tmdb_collection", "original_language", "origin_country"])
@pytest.mark.parametrize("scope", [None, set(), {1}])
@pytest.mark.parametrize("configured_names_only", [False, True])
def test_dynamic_discovery_uses_full_library(monkeypatch, auto_type, scope, configured_names_only):
    from modules.plex import Plex

    logger = FakeLogger()
    monkeypatch.setattr("modules.meta.logger", logger)
    dynamic = {"type": auto_type, "sync": True}
    if auto_type in ["actor", "director", "writer", "producer"]:
        dynamic["data"] = {"depth": 1, "minimum": 2, "limit": 1}
    monkeypatch.setattr(DataFile, "load_file", lambda *args, **kwargs: {"dynamic_collections": {"Discovery": dynamic}})
    person = SimpleNamespace(id=10, tag="Shared Person")
    items = [SimpleNamespace(ratingKey=key, title=f"Item {key}", year=1991, **{f"{auto_type}s": [person]}) for key in [1, 2]]
    is_show = auto_type in ["decade", "origin_country"]
    library = SimpleNamespace(
        original_mapping_name="Library",
        type="Show" if is_show else "Movie",
        is_movie=not is_show,
        is_show=is_show,
        is_music=False,
        agent="tv.plex.agents.series" if is_show else "tv.plex.agents.movie",
        collections=[],
        metadatas=[],
        _all_items=items,
        has_schedule_scope=scope is not None,
        scheduled_item_keys=scope or set(),
        reload=lambda item: item,
        get_ids=lambda item: (item.ratingKey, None, None),
        get_all_collections=MagicMock(return_value=[]),
        delete_collection=MagicMock(),
    )
    library.get_all = lambda **kwargs: Plex.get_all(library, **kwargs)
    tmdb_client = MagicMock()
    tmdb_client.get_item.return_value = SimpleNamespace(
        collection_id=10,
        collection_name="Shared Franchise",
        language_iso="en",
        language_name="English",
        countries=[SimpleNamespace(iso_3166_1="US", name="United States")],
    )
    config = SimpleNamespace(GitHub=SimpleNamespace(configs_url="", translation_keys=["en"]), requested_files=[], TMDb=tmdb_client, Cache=None)

    if configured_names_only:
        from modules.library import Library

        # The file is configured but scheduled out: only the protective name scan runs.
        library.config = config
        library.configured_collection_files = [("File", "test.yml", {}, None)]
        library.scanned_collection_files = []
        library.configured_collection_metadata_files = []
        library.collection_names = []
        library.scan_configured_collection_names = lambda: Library.scan_configured_collection_names(library)
        Library.scan_files(library, False, False, True, False)
        metadata = library.configured_collection_metadata_files[0]
    else:
        metadata = MetadataFile(config, library, "File", "test.yml", {}, None, "collection")

    expected = {
        "actor": "Shared Person",
        "director": "Shared Person",
        "writer": "Shared Person",
        "producer": "Shared Person",
        "decade": "Best shows of the 1990s",
        "tmdb_collection": "Shared Franchise",
        "original_language": "English movies",
        "origin_country": "United States shows",
    }
    assert list(metadata.collections) == [expected[auto_type]]
    assert logger.error_messages == []
    assert library.scheduled_item_keys == (scope or set())
    assert library.get_all() == (items if scope is None else [item for item in items if item.ratingKey in scope])
    library.delete_collection.assert_not_called()
    if configured_names_only:
        library.get_all_collections.assert_not_called()
        assert library.collection_names == [expected[auto_type]]


# ═══════════════════════════════════════════════════════════════════════
# update_theme
# ═══════════════════════════════════════════════════════════════════════


class TestUpdateTheme:
    @staticmethod
    def _library(is_movie=True, is_show=False):
        return SimpleNamespace(is_movie=is_movie, is_show=is_show, upload_theme=MagicMock())

    def test_uploads_url_theme_for_movie(self):
        library = self._library()
        metadata_file, test_logger = make_metadata_file(library)
        item = SimpleNamespace(ratingKey=101)

        updated = metadata_file.update_theme(item, {"url_theme": "https://example.com/theme.mp3"}, {"url_theme": "url_theme"})

        assert updated is True
        library.upload_theme.assert_called_once_with(item, url="https://example.com/theme.mp3")
        assert "Metadata: theme updated" in test_logger.info_messages

    def test_uploads_file_theme_for_show(self, tmp_path):
        library = self._library(is_movie=False, is_show=True)
        metadata_file, _ = make_metadata_file(library)
        item = SimpleNamespace(ratingKey=202)
        theme_path = tmp_path / "theme.mp3"
        theme_path.write_bytes(b"theme data")

        updated = metadata_file.update_theme(item, {"file_theme": str(theme_path)}, {"file_theme": "file_theme"})

        assert updated is True
        library.upload_theme.assert_called_once_with(item, filepath=str(theme_path.resolve()))

    def test_url_theme_takes_precedence_over_file_theme(self):
        library = self._library()
        metadata_file, _ = make_metadata_file(library)
        item = SimpleNamespace(ratingKey=303)
        group = {"url_theme": "https://example.com/theme.mp3", "file_theme": "/missing/theme.mp3"}

        updated = metadata_file.update_theme(item, group, {"url_theme": "url_theme", "file_theme": "file_theme"})

        assert updated is True
        library.upload_theme.assert_called_once_with(item, url="https://example.com/theme.mp3")

    def test_missing_file_theme_is_not_uploaded(self, tmp_path):
        library = self._library()
        metadata_file, test_logger = make_metadata_file(library)
        item = SimpleNamespace(ratingKey=404)
        theme_path = tmp_path / "missing.mp3"

        updated = metadata_file.update_theme(item, {"file_theme": str(theme_path)}, {"file_theme": "file_theme"})

        assert updated is False
        library.upload_theme.assert_not_called()
        assert f"Metadata File Error: Theme Path Does Not Exist: {theme_path}" in test_logger.error_messages

    def test_directory_theme_path_is_not_uploaded(self, tmp_path):
        library = self._library()
        metadata_file, test_logger = make_metadata_file(library)
        item = SimpleNamespace(ratingKey=405)

        updated = metadata_file.update_theme(item, {"file_theme": str(tmp_path)}, {"file_theme": "file_theme"})

        assert updated is False
        library.upload_theme.assert_not_called()
        assert f"Metadata File Error: Theme Path Is Not a File: {tmp_path}" in test_logger.error_messages

    @pytest.mark.parametrize("error", [BadRequest("Plex rejected theme"), OSError("Theme file read failed"), RequestException("Theme request failed")])
    def test_failed_upload_does_not_prevent_later_theme_updates(self, error):
        library = self._library()
        library.upload_theme.side_effect = [error, None]
        metadata_file, test_logger = make_metadata_file(library)
        group = {"url_theme": "https://example.com/theme.mp3"}
        methods = {"url_theme": "url_theme"}

        first_updated = metadata_file.update_theme(SimpleNamespace(ratingKey=406), group, methods)
        second_updated = metadata_file.update_theme(SimpleNamespace(ratingKey=407), group, methods)

        assert first_updated is False
        assert second_updated is True
        assert library.upload_theme.call_count == 2
        assert any(f"Theme failed to update: {error}" in message for message in test_logger.error_messages)

    def test_does_not_upload_theme_for_unsupported_item_type(self):
        library = self._library(is_movie=False, is_show=False)
        metadata_file, _ = make_metadata_file(library)
        item = SimpleNamespace(ratingKey=505)

        updated = metadata_file.update_theme(item, {"url_theme": "https://example.com/theme.mp3"}, {"url_theme": "url_theme"})

        assert updated is False
        library.upload_theme.assert_not_called()


# ═══════════════════════════════════════════════════════════════════════
# get_file_name
# ═══════════════════════════════════════════════════════════════════════


class TestGetFileName:
    def test_local_file_with_yml(self):
        df = make_datafile(path="/config/collections/action.yml", type="File")
        assert df.get_file_name() == "action"

    def test_local_file_with_yaml(self):
        df = make_datafile(path="/config/collections/action.yaml", type="File")
        assert df.get_file_name() == "action"

    def test_local_file_no_extension(self):
        df = make_datafile(path="/config/collections/action", type="File")
        assert df.get_file_name() == "action"

    def test_windows_path(self):
        df = make_datafile(path="C:\\config\\collections\\action.yml", type="File")
        assert df.get_file_name() == "action"

    def test_relative_path(self):
        df = make_datafile(path="config/collections/action.yml", type="File")
        assert df.get_file_name() == "action"

    def test_git_type_extracts_filename(self):
        """GIT type builds a URL internally but extracts the filename from it."""
        config = MagicMock()
        config.GitHub.configs_url = "https://raw.githubusercontent.com/Kometa-Team/Default-Collection/master/"
        df = make_datafile(path="action", config=config)
        df.type = "GIT"
        name = df.get_file_name()
        assert name == "action"

    def test_just_filename_preserves_extension(self):
        """When there's no directory separator, the full name is returned as-is."""
        df = make_datafile(path="action.yml")
        assert df.get_file_name() == "action.yml"


# ═══════════════════════════════════════════════════════════════════════
# apply_template — validation paths
# ═══════════════════════════════════════════════════════════════════════


class TestApplyTemplate:
    def test_raises_when_no_templates(self):
        df = make_datafile(templates={})
        from modules.util import Failed

        with pytest.raises(Failed, match="No templates found"):
            df.apply_template("test", "test", {}, None, {})

    def test_raises_when_template_call_is_none(self):
        df = make_datafile(templates={"test": [{"name": "test"}, {}]})
        from modules.util import Failed

        with pytest.raises(Failed, match="is blank"):
            df.apply_template("test", "test", {}, None, {})

    def test_raises_when_template_not_found(self):
        df = make_datafile(templates={"exists": [{"name": "exists"}, {}]})
        from modules.util import Failed

        with pytest.raises(Failed, match="not found"):
            df.apply_template("test", "test", {}, [{"name": "missing"}], {})


# ═══════════════════════════════════════════════════════════════════════
# apply_template — nested <<var>> resolution (check_for_var early-exit fix)
#
# check_for_var resolves nested "<<var>>" chains over a handful of passes,
# now stopping early once a pass makes no changes instead of always running
# a fixed 8. These tests exercise multi-level chains to confirm the early
# exit doesn't cut resolution off before it's actually done - correctness
# here matters more than measuring the iteration count directly, since
# check_for_var/scan_text are closures with no seam to hook a counter into.
# Iteration-count behavior itself is covered separately by a standalone
# before/after harness (see perf-results-log.md 2026-07-10 entry).
# ═══════════════════════════════════════════════════════════════════════


class TestApplyTemplateNestedVarResolution:
    def test_two_level_chain_fully_resolves(self):
        """var1 references var2, which is a plain value - needs 2 passes to fully resolve."""
        df = make_datafile(templates={"tpl": ({"summary": "<<var1>>"}, {})})
        template_call = [{"name": "tpl", "var1": "<<var2>>-suffix", "var2": "final"}]

        result = df.apply_template("Test Name", "test_mapping", {}, template_call, {})

        assert result["summary"] == "final-suffix"

    def test_three_level_chain_fully_resolves(self):
        """var1 -> var2 -> var3 -> literal, needs 3 passes - well within the early-exit budget."""
        df = make_datafile(templates={"tpl": ({"summary": "<<var1>>"}, {})})
        template_call = [{"name": "tpl", "var1": "<<var2>>", "var2": "<<var3>>", "var3": "literal"}]

        result = df.apply_template("Test Name", "test_mapping", {}, template_call, {})

        assert result["summary"] == "literal"

    def test_single_pass_value_unaffected(self):
        """A plain value with no nested vars must still resolve correctly in one pass."""
        df = make_datafile(templates={"tpl": ({"summary": "<<var1>>"}, {})})
        template_call = [{"name": "tpl", "var1": "plain value"}]

        result = df.apply_template("Test Name", "test_mapping", {}, template_call, {})

        assert result["summary"] == "plain value"

    def test_unresolvable_var_left_as_literal_placeholder(self):
        """A variable that never resolves must stop (not error) and keep the literal placeholder,
        same as the old always-8-passes behavior - proves early exit doesn't mistake 'no progress'
        for a crash or an infinite loop."""
        df = make_datafile(templates={"tpl": ({"summary": "<<never_defined>>"}, {})})
        template_call = [{"name": "tpl", "var1": "irrelevant"}]

        result = df.apply_template("Test Name", "test_mapping", {}, template_call, {})

        assert result["summary"] == "<<never_defined>>"

    def test_arithmetic_suffix_var_plus_n_still_resolves(self):
        """<<var+N>> arithmetic relies on the loop's second=True pass - must still work post-fix."""
        df = make_datafile(templates={"tpl": ({"summary": "<<var1+3>>"}, {})})
        template_call = [{"name": "tpl", "var1": "5"}]

        result = df.apply_template("Test Name", "test_mapping", {}, template_call, {})

        assert result["summary"] == "8"


class TestApplyTemplateCollectionName:
    """<<collection_name>> when the template's own name can't be resolved (#3955)."""

    TEMPLATE = {"optional": ["name_<<key>>"], "name": "<<name_<<key>>>>", "sort_title": "090 Franchise - <<collection_name>>", "summary": "<<collection_sort>>|<<collection_name_encoded>>"}

    def _apply(self, template, mapping_name, **variables):
        df = make_datafile(library=SimpleNamespace(type="Movie", name="Movies"), templates={"tpl": (template, {})})
        return df.apply_template(None, mapping_name, {}, [{"name": "tpl", "key": "8091", **variables}], {})

    def test_missing_optional_name_falls_back_to_mapping_name(self):
        result = self._apply(self.TEMPLATE, "Alien")
        assert "name" not in result
        assert result["sort_title"] == "090 Franchise - Alien"
        assert result["summary"] == "Alien|Alien"

    def test_fallback_keeps_move_prefix_sort(self):
        result = self._apply({**self.TEMPLATE, "move_prefix": "The"}, "The Matrix")
        assert result["summary"] == "Matrix, The|The%20Matrix"

    def test_supplied_name_variable_still_wins(self):
        result = self._apply(self.TEMPLATE, "Alien", name_8091="Alien Anthology")
        assert result["name"] == "Alien Anthology"
        assert result["sort_title"] == "090 Franchise - Alien Anthology"

    def test_resolvable_template_name_is_unchanged(self):
        result = self._apply({**self.TEMPLATE, "name": "<<key>> Saga"}, "Alien")
        assert result["name"] == "8091 Saga"
        assert result["sort_title"] == "090 Franchise - 8091 Saga"

    def test_franchise_default_sort_title_variable(self):
        with (Path(__file__).resolve().parents[1] / "defaults" / "movie" / "franchise.yml").open(encoding="utf-8") as handle:
            template = YAML(typ="safe").load(handle)["templates"]["collection"]
        df = make_datafile(library=SimpleNamespace(type="Movie", name="Movies"), templates={"collection": (template, {})})
        call = {"name": "collection", "key": "8091", "value": ["8091"], "key_name": "Alien", "sort_title": "090 Franchise - <<collection_name>>"}
        result = df.apply_template(None, "Alien", {}, [call], {})
        assert result["sort_title"] == "090 Franchise - Alien"


@pytest.mark.parametrize("source", ["silo_tomatoesaudience", "silo_imdb", "plex_tomatoes", "mdb_tomatoesaudience"])
def test_top_rating_badge_requires_available_rating(source):
    with (Path(__file__).resolve().parents[1] / "defaults" / "overlays" / "ratings.yml").open(encoding="utf-8") as handle:
        ratings = YAML(typ="safe").load(handle)
    df = make_datafile(library=SimpleNamespace(type="Movie", name="Movies"), templates={"Rating": (ratings["templates"]["Rating"], {})})
    variables = {**ratings["overlays"]["Rating3Top"]["template"], "rating3": source}
    result = df.apply_template("Rating3Top", "Rating3Top", {}, [variables], {})
    assert result["value_filter"] == {f"{source}_rating.gte": 0.0}


@pytest.mark.parametrize("library_type", ["movie", "show"])
def test_geographic_other_collections_use_distinct_translation_keys(library_type):
    root = Path(__file__).resolve().parents[1] / "defaults"
    with (root / "templates.yml").open(encoding="utf-8") as handle:
        shared = YAML(typ="safe").load(handle)["templates"]["shared"]
    df = make_datafile(library=SimpleNamespace(type=library_type.capitalize(), name="Library"), templates={"shared": (shared, {})})
    keys = []
    for category in ["country", "region", "continent"]:
        with (root / library_type / f"{category}.yml").open(encoding="utf-8") as handle:
            definition = next(iter(YAML(typ="safe").load(handle)["dynamic_collections"].values()))
        variables = definition["template_variables"]
        translation = variables["translation_key"]["other"]
        result = df.apply_template(
            definition["other_name"],
            definition["other_name"],
            {},
            [{"name": "shared", "key": "other", "key_name": definition["other_name"], "translation_key": translation, "dynamic": True, "image": f"country/color/{definition['other_name'].replace(' ', '%20')}"}],
            {},
        )
        assert result["translation_key"] == f"{category}_other"
        assert definition["other_name"].replace(" ", "%20") in result["url_poster"]
        keys.append(result["translation_key"])
    assert len(set(keys)) == 3


# Poster file names in Kometa-Team/Default-Images/playlist; add a new playlist's poster here (#3995).
DEFAULT_IMAGES_PLAYLIST_POSTERS = {
    "Alien & Predator (Timeline Order).jpg",
    "Arrowverse (Timeline Order).jpg",
    "Babylon 5 (Timeline Order).jpg",
    "Battlestar Galactica (Proper Viewing Order).jpg",
    "Battlestar Galactica (Timeline Order).jpg",
    "DC Animated Universe (Timeline Order).jpg",
    "Dragon Ball (Timeline Order).jpg",
    "Marvel Cinematic Universe (Timeline Order).jpg",
    "Middle-earth (Timeline Order).jpg",
    "Mobile Suit Gundam (Timeline Order).jpg",
    "Pok\u00e9mon (Timeline Order).jpg",
    "Star Trek (Timeline Order).jpg",
    "Star Wars (Timeline Order).jpg",
    "Star Wars The Clone Wars (Timeline Order).jpg",
    "Stargate (Timeline Order).jpg",
    "Sword Art Online (Timeline Order).jpg",
    "The Walking Dead Universe (Timeline Order).jpg",
    "X-Men (Timeline Order).jpg",
}


def test_default_playlist_posters_are_files_in_default_images():
    from urllib.parse import unquote

    with (Path(__file__).resolve().parents[1] / "defaults" / "playlist.yml").open(encoding="utf-8") as handle:
        data = YAML(typ="safe").load(handle)
    df = make_datafile(data_type="Playlist", templates={"playlist": (data["templates"]["playlist"], {})})
    missing = {}
    for name, definition in data["playlists"].items():
        call = {**definition["template"][0], **definition["variables"]}
        result = df.apply_template(name, name, {}, [call], {})
        poster = unquote(result["url_poster"].rsplit("/", 1)[1])
        if poster not in DEFAULT_IMAGES_PLAYLIST_POSTERS:
            missing[name] = poster
    assert not missing


@pytest.mark.parametrize("server_type", ["silo", "jellyfin", "emby", "plex"])
@pytest.mark.parametrize("limit", [None, 25])
def test_seasonal_template_uses_list_driven_collections_on_silo(server_type, limit, monkeypatch):
    from modules.builder import CollectionBuilder
    from modules.media_server import PlexMediaServer
    from modules.mediabrowser import EmbyMediaServer, JellyfinMediaServer
    from modules.silo import SiloMediaServer

    with (Path(__file__).resolve().parents[1] / "defaults" / "movie" / "seasonal.yml").open(encoding="utf-8") as handle:
        seasonal = YAML(typ="safe").load(handle)
    server = {"silo": SiloMediaServer, "plex": PlexMediaServer, "jellyfin": JellyfinMediaServer, "emby": EmbyMediaServer}[server_type](url="http://server", token="token")
    df = make_datafile(library=SimpleNamespace(type="Movie", name="Movies", server=server), templates={"holiday": (seasonal["templates"]["holiday"], {})})
    variables = {"name": "holiday", "key": "years", "schedule": "daily", "sort_by": "title.asc", "tmdb_movie": 152}
    if limit is not None:
        variables["limit"] = limit
    result = df.apply_template("New Year's Day Movies", "years", {}, [variables], {})
    monkeypatch.setattr("modules.builder.logger", FakeLogger())
    CollectionBuilder._adapt_list_smart_label(df.library, result, {key.lower(): key for key in result})
    assert result["tmdb_movie"] == 152
    assert result["schedule"] == "daily"
    assert result["delete_not_scheduled"] is True
    assert result["sync_mode"] == "sync"
    if limit is not None:
        assert result["limit"] == limit
    if server_type != "plex":
        assert "smart_label" not in result
        assert result["collection_order"] == "title.asc"
    else:
        assert result["smart_label"]["all"] == {"label": "<<smart_label>>"}
        assert result["smart_label"]["sort_by"] == "title.asc"
        assert "collection_order" not in result


def test_disabled_actor_separator_does_not_block_later_enabled_default(monkeypatch):
    import copy

    from modules.meta import get_dict

    root = Path(__file__).resolve().parents[1] / "defaults"
    with (root / "templates.yml").open(encoding="utf-8") as handle:
        separator = YAML(typ="safe").load(handle)["templates"]["separator"]
    data = {"templates": {"separator": separator}, "collections": {"Actors Collections": {"template": {"name": "separator", "separator": "actor", "key_name": "Actors"}}}}
    logger = FakeLogger()
    monkeypatch.setattr("modules.meta.logger", logger)
    monkeypatch.setattr(DataFile, "load_file", lambda *args, **kwargs: copy.deepcopy(data))
    library = SimpleNamespace(type="Movie", name="Movies", collections=[], is_music=False, is_movie=True, is_show=False)
    config = SimpleNamespace(requested_files=[], GitHub=SimpleNamespace(configs_url="", translation_keys=["en"]))
    first = MetadataFile(config, library, "File", "actor.yml", {"use_separator": False}, None, "collection")
    assert first.collections == {}
    assert not logger.error_messages
    library.collections.extend(first.collections)
    second = MetadataFile(config, library, "File", "actor.yml", {}, None, "collection")
    assert list(second.collections) == ["Actors Collections"]
    library.collections.extend(second.collections)
    assert get_dict("collections", data, library.collections) == {}
    assert any("Skipping duplicate" in message for message in logger.warning_messages)
    configured = MetadataFile(config, SimpleNamespace(**{**vars(library), "collections": []}), "File", "actor.yml", {"use_separator": False}, None, "collection", configured_names_only=True)
    assert "Actors Collections" in configured.collections


@pytest.mark.parametrize("enabled", [False, "false", "False"])
def test_filtering_all_disabled_collections_preserves_dynamic_definitions_without_blank_error(monkeypatch, enabled):
    from modules.meta import get_dict

    logger = FakeLogger()
    monkeypatch.setattr("modules.meta.logger", logger)
    metadata = MetadataFile.__new__(MetadataFile)
    data = {"collections": {"Disabled": {"run_definition": enabled}}, "dynamic_collections": {"Seasonal": {"type": "custom"}}}
    filtered = metadata._active_collection_definitions(data)
    assert get_dict("collections", filtered) == {}
    assert filtered["dynamic_collections"] == data["dynamic_collections"]
    assert "Disabled" in data["collections"]
    assert metadata._disabled_collection_definitions == {"Disabled"}
    assert not logger.error_messages


@pytest.mark.parametrize("blank", [None, {}])
def test_explicitly_blank_collections_still_report_error_after_filtering(monkeypatch, blank):
    from modules.meta import get_dict

    logger = FakeLogger()
    monkeypatch.setattr("modules.meta.logger", logger)
    metadata = MetadataFile.__new__(MetadataFile)
    assert get_dict("collections", metadata._active_collection_definitions({"collections": blank})) == {}
    assert logger.error_messages == ["Config Error: collections attribute is blank"]


class TestStreamingTemplate:
    @pytest.mark.parametrize("library_type", ["Movie", "Show"])
    @pytest.mark.parametrize("region, provider", [(None, 9), ("US", 9), ("AT", 9), ("DE", 9), ("GB", 9), ("JP", 9), ("FR", 119), ("CA", 119)])
    def test_prime_video_provider_matches_effective_region(self, library_type, region, provider):
        streaming_path = Path(__file__).resolve().parents[1] / "defaults" / "both" / "streaming.yml"
        with streaming_path.open(encoding="utf-8") as handle:
            streaming = YAML(typ="safe").load(handle)

        df = make_datafile(
            library=SimpleNamespace(type=library_type, name="Streaming"),
            templates={"streaming": (streaming["templates"]["streaming"], {})},
        )
        variables = {
            "name": "streaming",
            "key": "amazon",
            "tmdb_key": streaming["dynamic_collections"]["Streaming"]["template_variables"]["tmdb_key"]["amazon"],
            "originals_only": False,
        }
        if region is not None:
            variables["region"] = region

        result = df.apply_template("Prime Video", "amazon", {}, [variables], {})

        assert result["tmdb_discover"]["watch_region"] == (region or "US")
        assert str(result["tmdb_discover"]["with_watch_providers"]) == str(provider)

    @pytest.mark.parametrize(
        ("template_variables", "expected"),
        [
            ({"limit": 50}, 50),
            ({"limit": 50, "limit_amazon": 100}, 100),
            ({"limit_amazon": 100}, 100),
        ],
    )
    def test_keyed_limit_overrides_global_limit(self, template_variables, expected):
        streaming_path = Path(__file__).resolve().parents[1] / "defaults" / "both" / "streaming.yml"
        with streaming_path.open(encoding="utf-8") as handle:
            streaming = YAML(typ="safe").load(handle)

        df = make_datafile(
            library=SimpleNamespace(type="Movie", name="Streaming"),
            temp_vars=template_variables,
            templates={"streaming": (streaming["templates"]["streaming"], {})},
        )
        variables = {
            "name": "streaming",
            "key": "amazon",
            "tmdb_key": streaming["dynamic_collections"]["Streaming"]["template_variables"]["tmdb_key"]["amazon"],
            "originals_only": False,
        }

        result = df.apply_template("Prime Video", "amazon", {}, [variables], {})

        assert result["limit"] == expected

    @pytest.mark.parametrize(
        ("key", "library_type", "us_provider", "other_provider"),
        [("discovery", "Show", 520, 510), ("paramount", "Show", "2303|2616", "531|1770"), ("paramount", "Movie", "2303|2616", "531|1770")],
    )
    @pytest.mark.parametrize("region", [None, "us", "GB"])
    def test_discovery_and_paramount_providers_match_effective_region(self, key, library_type, us_provider, other_provider, region):
        streaming_path = Path(__file__).resolve().parents[1] / "defaults" / "both" / "streaming.yml"
        with streaming_path.open(encoding="utf-8") as handle:
            streaming = YAML(typ="safe").load(handle)

        df = make_datafile(library=SimpleNamespace(type=library_type, name="Streaming"), templates={"streaming": (streaming["templates"]["streaming"], {})})
        variables = {
            "name": "streaming",
            "key": key,
            "tmdb_key": streaming["dynamic_collections"]["Streaming"]["template_variables"]["tmdb_key"][key],
            "originals_only": False,
        }
        if region is not None:
            variables["region"] = region

        result = df.apply_template(key, key, {}, [variables], {})["tmdb_discover"]

        assert result["watch_region"] == (region or "US")
        assert str(result["with_watch_providers"]) == str(other_provider if region == "GB" else us_provider)

    def test_explicit_provider_override_takes_precedence_over_us_default(self):
        streaming_path = Path(__file__).resolve().parents[1] / "defaults" / "both" / "streaming.yml"
        with streaming_path.open(encoding="utf-8") as handle:
            streaming = YAML(typ="safe").load(handle)

        df = make_datafile(
            library=SimpleNamespace(type="Show", name="Streaming"),
            templates={"streaming": (streaming["templates"]["streaming"], {})},
            temp_vars={"discover_with_discovery": 584},
        )
        variables = {"name": "streaming", "key": "discovery", "tmdb_key": 510, "originals_only": False}

        result = df.apply_template("discovery+", "discovery", {}, [variables], {})["tmdb_discover"]

        assert str(result["with_watch_providers"]) == "584"


class TestNetworkDefault:
    def test_starz_network_variants_use_canonical_collection(self):
        network_path = Path(__file__).resolve().parents[1] / "defaults" / "show" / "network.yml"
        with network_path.open(encoding="utf-8") as handle:
            network = YAML(typ="safe").load(handle)

        dynamic = network["dynamic_collections"]["Network"]

        assert "Starz" in dynamic["include"]
        assert dynamic["addons"]["Starz"] == ["STARZ", "Starz Encore", "STARZ Encore"]


class TestBasedTemplateLimit:
    @pytest.mark.parametrize(
        ("template_variables", "expected"),
        [
            ({"limit": 50}, 50),
            ({"limit": 50, "limit_books": 300}, 300),
            ({"limit_books": 300}, 300),
        ],
    )
    def test_keyed_limit_overrides_global_and_source_limit(self, template_variables, expected):
        templates_path = Path(__file__).resolve().parents[1] / "defaults" / "templates.yml"
        with templates_path.open(encoding="utf-8") as handle:
            templates = YAML(typ="safe").load(handle)["templates"]

        df = make_datafile(
            library=SimpleNamespace(type="Movie", name="Movies"),
            temp_vars=template_variables,
            templates={name: (templates[name], {}) for name in ["based", "shared"]},
        )
        template_call = [
            {"name": "based", "key": "books", "keywords": "based on book, based on novel"},
            {"name": "shared", "key": "books"},
        ]

        result = df.apply_template("Based on a Book", "books", {}, template_call, {})

        assert result["imdb_search"]["limit"] == expected
        assert result["limit"] == expected


class TestSharedTemplateLimit:
    @staticmethod
    def _apply_letterboxd_template(collection_name, template_variables):
        root = Path(__file__).resolve().parents[1]
        with (root / "defaults" / "chart" / "letterboxd.yml").open(encoding="utf-8") as handle:
            letterboxd = YAML(typ="safe").load(handle)
        with (root / "defaults" / "templates.yml").open(encoding="utf-8") as handle:
            shared = YAML(typ="safe").load(handle)

        collection = letterboxd["collections"][collection_name]
        df = make_datafile(
            library=SimpleNamespace(type="Movie", name="Movies"),
            temp_vars=template_variables,
            templates={
                "letterboxd_list": (letterboxd["templates"]["letterboxd_list"], {}),
                "shared": (shared["templates"]["shared"], {}),
            },
        )

        return df.apply_template(collection_name, collection["variables"]["key"], {}, collection["template"][:2], collection["variables"])

    @pytest.mark.parametrize(
        ("collection_name", "template_variables", "expected"),
        [
            ("Letterboxd Top 500", {"limit": 50}, 50),
            ("Letterboxd Top 500", {"limit": 50, "limit_top_500": 100}, 100),
            ("Top 250 Horror", {"limit": 50, "limit_horror": 20}, 20),
        ],
    )
    def test_keyed_limit_overrides_global_limit(self, collection_name, template_variables, expected):
        result = self._apply_letterboxd_template(collection_name, template_variables)

        assert result["limit"] == expected

    def test_limit_remains_optional(self):
        result = self._apply_letterboxd_template("Letterboxd Top 500", {})

        assert "limit" not in result


class TestResolutionEditionDovetailTemplate:
    @staticmethod
    def _apply_edition_template(*, overlay_type, use_resolution=None):
        resolution_path = Path(__file__).resolve().parents[1] / "defaults" / "overlays" / "resolution.yml"
        with resolution_path.open(encoding="utf-8") as handle:
            edition_template = YAML(typ="safe").load(handle)["templates"]["edition"]

        df = make_datafile(
            data_type="Overlay",
            library=SimpleNamespace(type="Movie", name="Movies"),
            templates={"edition": (edition_template, {})},
        )
        variables = {
            "name": "edition",
            "key": "imax",
            "search": "IMAX",
            "type": overlay_type,
            "allowed_libraries": "movie",
        }
        if use_resolution is not None:
            variables["use_resolution"] = use_resolution

        return df.apply_template("IMAX", "IMAX", {}, [variables], {})

    @pytest.mark.parametrize(
        ("use_resolution", "expected"),
        [(None, ["movie"]), (True, ["movie", True]), (False, ["movie", False])],
    )
    def test_dovetail_follows_use_resolution(self, use_resolution, expected):
        result = self._apply_edition_template(overlay_type="edition_dovetail", use_resolution=use_resolution)

        assert result["run_definition"] == expected

    def test_plain_edition_is_not_disabled_with_resolution(self):
        result = self._apply_edition_template(overlay_type="edition", use_resolution=False)

        assert result["run_definition"] == ["movie"]


# ═══════════════════════════════════════════════════════════════════════
# load_file — file existence and type validation
# ═══════════════════════════════════════════════════════════════════════


class TestLoadFile:
    def test_adds_yml_extension_when_missing(self, monkeypatch):
        monkeypatch.setattr("modules.meta.logger", FakeLogger())
        df = make_datafile()
        # Simulate the file not being found by making config.Requests.file_yaml raise
        df.config.Requests = FakeRequests()
        import modules.util as util

        with pytest.raises(util.Failed):
            df.load_file("File", "/nonexistent/path")

    def test_preserves_yml_extension(self, monkeypatch):
        monkeypatch.setattr("modules.meta.logger", FakeLogger())
        df = make_datafile()
        df.config.Requests = FakeRequests()
        import modules.util as util

        with pytest.raises(util.Failed):
            df.load_file("File", "/nonexistent/path.yml")


# ═══════════════════════════════════════════════════════════════════════
# get_dict — module-level pure function for parsing YAML attribute blocks
# ═══════════════════════════════════════════════════════════════════════


class TestGetDict:
    """Tests for meta.get_dict — extracts a nested dict from YAML attr data.

    Used pervasively for parsing 'collections:', 'templates:', 'queues:',
    'overlays:' blocks out of metadata YAML files. Every branch matters
    because a silent skip here means a user's YAML is partially ignored.
    """

    @pytest.fixture(autouse=True)
    def _logger(self, monkeypatch):
        monkeypatch.setattr("modules.meta.logger", FakeLogger())

    def test_missing_attribute_returns_empty(self):
        from modules.meta import get_dict

        assert get_dict("collections", {"other_key": {}}) == {}

    def test_blank_attribute_returns_empty(self):
        from modules.meta import get_dict

        assert get_dict("collections", {"collections": None}) == {}

    def test_non_dict_attribute_returns_empty(self):
        """If 'collections' is a list/string/int, ignore it and return {}."""
        from modules.meta import get_dict

        assert get_dict("collections", {"collections": ["a", "b"]}) == {}
        assert get_dict("collections", {"collections": "string"}) == {}

    def test_simple_dict_passthrough(self):
        from modules.meta import get_dict

        data = {"collections": {"My Collection": {"smart": True}}}
        result = get_dict("collections", data)
        assert result == {"My Collection": {"smart": True}}

    def test_none_value_skipped(self):
        """Entries with None data are dropped silently (YAML null)."""
        from modules.meta import get_dict

        data = {
            "collections": {
                "Good": {"smart": True},
                "Blank": None,
            }
        }
        result = get_dict("collections", data)
        assert "Good" in result
        assert "Blank" not in result

    def test_non_dict_value_skipped_with_warning(self):
        """A collection definition must be a dict; strings/ints are skipped."""
        from modules.meta import get_dict

        data = {
            "collections": {
                "Good": {"smart": True},
                "Bad": "this is a string, not a dict",
            }
        }
        result = get_dict("collections", data)
        assert "Good" in result
        assert "Bad" not in result

    def test_duplicate_in_check_list_skipped(self):
        """If a name is already in check_list, it's a duplicate; skip it."""
        from modules.meta import get_dict

        data = {"collections": {"Existing": {"a": 1}, "New": {"b": 2}}}
        result = get_dict("collections", data, check_list=["Existing"])
        assert "Existing" not in result
        assert "New" in result

    def test_templates_special_case_wraps_in_tuple(self):
        """For 'templates' attribute, value becomes (data, {}) tuple."""
        from modules.meta import get_dict

        data = {"templates": {"my_template": {"key": "value"}}}
        result = get_dict("templates", data)
        assert result == {"my_template": ({"key": "value"}, {})}

    def test_queues_special_case_allows_non_dict(self):
        """For 'queues', non-dict values are kept (unlike collections)."""
        from modules.meta import get_dict

        data = {"queues": {"my_queue": "some string"}}
        result = get_dict("queues", data)
        assert "my_queue" in result

    def test_make_str_converts_keys_to_string(self):
        from modules.meta import get_dict

        data = {"collections": {123: {"key": "value"}}}
        result = get_dict("collections", data, make_str=True)
        assert "123" in result
        assert 123 not in result

    def test_check_list_with_make_str_compares_string_form(self):
        from modules.meta import get_dict

        data = {"collections": {123: {"key": "value"}, 456: {"key": "value2"}}}
        # check_list contains "123" (string); int 123 should be detected as duplicate
        result = get_dict("collections", data, check_list=["123"], make_str=True)
        assert "123" not in result
        assert "456" in result

    def test_empty_dict_input_returns_empty(self):
        from modules.meta import get_dict

        assert get_dict("collections", {}) == {}

    def test_none_input_returns_empty(self):
        from modules.meta import get_dict

        assert get_dict("collections", None) == {}


@pytest.mark.parametrize("server_type", ["silo", "jellyfin", "plex"])
def test_network_dynamic_collections_allow_silo_and_keep_plex_agent_guard(monkeypatch, server_type):
    logger = FakeLogger()
    monkeypatch.setattr("modules.meta.logger", logger)
    monkeypatch.setattr(DataFile, "load_file", lambda *args, **kwargs: {"dynamic_collections": {"Networks": {"type": "network"}}})
    library = SimpleNamespace(
        server=SimpleNamespace(type_name=server_type),
        agent=server_type,
        type="Show",
        is_movie=False,
        is_show=True,
        is_music=False,
        collections=[],
        metadatas=[],
        get_tags=MagicMock(return_value=[SimpleNamespace(key="HBO", title="HBO")]),
    )
    config = SimpleNamespace(GitHub=SimpleNamespace(configs_url="", translation_keys=["en"]), requested_files=[], Cache=None)
    if server_type in ("silo", "jellyfin"):
        metadata_file = MetadataFile(config, library, "File", "networks.yml", {}, None, "collection")
        assert logger.error_messages == []
        library.get_tags.assert_called_once_with("network")
        assert metadata_file.collections
    else:
        from modules.util import Failed

        with pytest.raises(Failed):
            MetadataFile(config, library, "File", "networks.yml", {}, None, "collection")
        assert any("network only works with the New Plex TV Agent" in message for message in logger.error_messages)
        library.get_tags.assert_not_called()


@pytest.mark.parametrize("agent", ["tv.plex.agents.series", "tv.plex.agents.custom.tvdbcustomagent", "tv.plex.agents.custom.tvdbcustomagent.dvd"])
def test_network_dynamic_collections_allow_new_plex_tv_agent_and_custom_providers(monkeypatch, agent):
    """Plex custom metadata providers (PMS 1.43+) can supply networks, which Plex lists and searches like the New Plex TV Agent's."""
    logger = FakeLogger()
    monkeypatch.setattr("modules.meta.logger", logger)
    monkeypatch.setattr(DataFile, "load_file", lambda *args, **kwargs: {"dynamic_collections": {"Networks": {"type": "network"}}})
    library = SimpleNamespace(
        server=SimpleNamespace(type_name="plex"),
        agent=agent,
        type="Show",
        is_movie=False,
        is_show=True,
        is_music=False,
        collections=[],
        metadatas=[],
        get_tags=MagicMock(return_value=[SimpleNamespace(key="13", title="SpaceNet")]),
    )
    config = SimpleNamespace(GitHub=SimpleNamespace(configs_url="", translation_keys=["en"]), requested_files=[], Cache=None)
    metadata_file = MetadataFile(config, library, "File", "networks.yml", {}, None, "collection")
    assert logger.error_messages == []
    library.get_tags.assert_called_once_with("network")
    assert metadata_file.collections


def test_network_dynamic_collections_on_emby_point_to_studio(monkeypatch):
    """Emby keeps networks in Studios, so network is refused with a message that points to studio instead of the Plex TV Agent (#3933)."""
    from modules.util import Failed

    logger = FakeLogger()
    monkeypatch.setattr("modules.meta.logger", logger)
    monkeypatch.setattr(DataFile, "load_file", lambda *args, **kwargs: {"dynamic_collections": {"Networks": {"type": "network"}}})
    library = SimpleNamespace(server=SimpleNamespace(type_name="emby"), agent="emby", type="Show", is_movie=False, is_show=True, is_music=False, collections=[], metadatas=[], get_tags=MagicMock())
    config = SimpleNamespace(GitHub=SimpleNamespace(configs_url="", translation_keys=["en"]), requested_files=[], Cache=None)
    with pytest.raises(Failed):
        MetadataFile(config, library, "File", "networks.yml", {}, None, "collection")
    assert any("network is not supported on Emby, which has no separate network field; use the studio default or type: studio" in message for message in logger.error_messages)
    assert not any("Plex TV Agent" in message for message in logger.error_messages)
    library.get_tags.assert_not_called()


def test_jellyfin_tv_studio_dynamic_is_skipped_with_warning(monkeypatch):
    logger = FakeLogger()
    monkeypatch.setattr("modules.meta.logger", logger)
    monkeypatch.setattr(DataFile, "load_file", lambda *args, **kwargs: {"dynamic_collections": {"Studios": {"type": "studio"}}})
    library = SimpleNamespace(server=SimpleNamespace(type_name="jellyfin"), agent="jellyfin", type="Show", is_movie=False, is_show=True, is_music=False, collections=[], metadatas=[], get_tags=MagicMock())
    config = SimpleNamespace(GitHub=SimpleNamespace(configs_url="", translation_keys=["en"]), requested_files=[], Cache=None)
    metadata_file = MetadataFile(config, library, "File", "studios.yml", {}, None, "collection")
    library.get_tags.assert_not_called()
    assert not metadata_file.collections
    assert not logger.error_messages
    assert any("use type: network" in message for message in logger.warning_messages)


@pytest.mark.parametrize("image_level", ["Fresh", "Rotten"])
def test_silo_personal_rating_badges_have_an_all_items_builder(image_level):
    with (Path(__file__).resolve().parents[1] / "defaults" / "overlays" / "ratings.yml").open(encoding="utf-8") as handle:
        ratings = YAML(typ="safe").load(handle)
    df = make_datafile(library=SimpleNamespace(type="Movie", name="Movies"), templates={"Rating": (ratings["templates"]["Rating"], {})})
    name = f"Rating1{image_level}"
    variables = {**ratings["overlays"][name]["template"], "rating1": "silo_user"}
    result = df.apply_template(name, name, {}, [variables], {})
    assert result["library_all"] is True
    assert any(key.startswith("silo_user_rating.") for key in result["value_filter"])


@pytest.mark.parametrize(
    "key_name, expected",
    [("Tom Hanks", "T"), ("tom hanks", "T"), ("50 Cent", "5"), ("'Weird Al' Yankovic", "'"), ("Émile Hirsch", "É"), ("E\u0301mile Hirsch", "É"), ("İlker Kaleli", "İ")],
)
def test_key_name_first_letter_matches_people_images_folders(key_name, expected):
    from modules.meta import key_name_first_letter

    assert key_name_first_letter(key_name) == expected


# ═══════════════════════════════════════════════════════════════════════
# dynamic mdblist_user_lists discovery
# ═══════════════════════════════════════════════════════════════════════


def _mdblist_dynamic_file(monkeypatch, definition, mdblist, is_movie=True, logger=None):
    logger = logger or FakeLogger()
    monkeypatch.setattr("modules.meta.logger", logger)
    monkeypatch.setattr(DataFile, "load_file", lambda *args, **kwargs: {"dynamic_collections": {"My Lists": definition}})
    library = SimpleNamespace(
        original_mapping_name="Movies" if is_movie else "Shows",
        type="Movie" if is_movie else "Show",
        is_movie=is_movie,
        is_show=not is_movie,
        is_music=False,
        agent="tv.plex.agents.movie",
        collections=[],
        metadatas=[],
        get_all_collections=MagicMock(return_value=[]),
    )
    config = SimpleNamespace(GitHub=SimpleNamespace(configs_url="", translation_keys=["en"]), requested_files=[], MDBList=mdblist)
    return MetadataFile(config, library, "File", "test.yml", {}, None, "collection"), logger


def test_dynamic_mdblist_user_lists_creates_a_collection_per_list(monkeypatch):
    lists = {
        "me": {"https://mdblist.com/lists/owner/private-picks": "Private Picks"},
        "bob": {"https://mdblist.com/lists/bob/horror": "Bob's Horror"},
    }
    mdblist = SimpleNamespace(has_key=True, get_user_lists=MagicMock(side_effect=lambda user, is_movie=None: lists[user]))

    metadata_file, logger = _mdblist_dynamic_file(monkeypatch, {"type": "mdblist_user_lists", "data": ["me", "bob"]}, mdblist, is_movie=False)

    assert {"Private Picks", "Bob's Horror"} <= set(metadata_file.collections)
    assert [call.args for call in mdblist.get_user_lists.call_args_list] == [("me",), ("bob",)]
    assert all(call.kwargs == {"is_movie": False} for call in mdblist.get_user_lists.call_args_list)
    assert metadata_file.templates["My Lists"][0] == {"mdblist_list": "<<value>>"}
    assert logger.error_messages == []


def test_dynamic_mdblist_user_lists_defaults_to_api_key_owner(monkeypatch):
    mdblist = SimpleNamespace(has_key=True, get_user_lists=MagicMock(return_value={"https://mdblist.com/lists/owner/a": "List A"}))

    metadata_file, _ = _mdblist_dynamic_file(monkeypatch, {"type": "mdblist_user_lists"}, mdblist)

    assert "List A" in metadata_file.collections
    mdblist.get_user_lists.assert_called_once_with("me", is_movie=True)


def test_dynamic_mdblist_user_lists_requires_mdblist(monkeypatch):
    mdblist = SimpleNamespace(has_key=False, get_user_lists=MagicMock())

    logger = FakeLogger()
    # With no collections generated, the file itself is rejected.
    with pytest.raises(Failed, match="attribute is required"):
        _mdblist_dynamic_file(monkeypatch, {"type": "mdblist_user_lists"}, mdblist, logger=logger)

    assert any("requires mdblist to be configured" in message for message in logger.error_messages)
    mdblist.get_user_lists.assert_not_called()


@pytest.mark.parametrize("delete_result", [None, False])
def test_dynamic_sync_leaves_collections_holding_only_other_libraries_items(monkeypatch, delete_result):
    """On Jellyfin and Emby every library lists every collection, so sync: true removes only this library's stale collections (#3985)."""
    from modules.plex import Plex

    logger = FakeLogger()
    monkeypatch.setattr("modules.meta.logger", logger)
    monkeypatch.setattr(DataFile, "load_file", lambda *args, **kwargs: {"dynamic_collections": {"Decades": {"type": "decade", "sync": True}}})
    items = [SimpleNamespace(ratingKey=1, title="Item 1", year=1991)]
    own_stale, other_library = SimpleNamespace(title="Best shows of the 1970s"), SimpleNamespace(title="Best movies of the 1980s")
    library = SimpleNamespace(
        original_mapping_name="Library",
        type="Show",
        is_movie=False,
        is_show=True,
        is_music=False,
        agent="tv.plex.agents.series",
        collections=[],
        metadatas=[],
        _all_items=items,
        has_schedule_scope=False,
        scheduled_item_keys=set(),
        reload=lambda item: item,
        get_ids=lambda item: (item.ratingKey, None, None),
        get_all_collections=MagicMock(return_value=[own_stale, other_library]),
        collection_belongs_to_other_libraries=lambda collection: collection is other_library,
        delete_collection=MagicMock(return_value=delete_result),
    )
    library.get_all = lambda **kwargs: Plex.get_all(library, **kwargs)
    config = SimpleNamespace(GitHub=SimpleNamespace(configs_url="", translation_keys=["en"]), requested_files=[], TMDb=MagicMock(), Cache=None)

    MetadataFile(config, library, "File", "test.yml", {}, None, "collection")

    library.delete_collection.assert_called_once_with(own_stale)
    # False: the collection was kept for another library's items, which delete_collection logs.
    assert ("Decades Dynamic Collection: Best shows of the 1970s Deleted" in logger.info_messages) is (delete_result is None)


def test_dynamic_tmdb_collection_marks_only_cached_ids(monkeypatch):
    monkeypatch.setattr("modules.meta.logger", FakeLogger())
    monkeypatch.setattr(
        DataFile,
        "load_file",
        lambda *args, **kwargs: {
            "dynamic_collections": {
                "TMDb Collections": {
                    "type": "tmdb_collection",
                    "addons": {"999": ["777"]},
                }
            }
        },
    )
    items = [
        SimpleNamespace(title="Cached Movie", guid="plex://movie/100"),
        SimpleNamespace(title="Fresh Movie", guid="plex://movie/200"),
        SimpleNamespace(title="Fresh Addon Movie", guid="plex://movie/300"),
    ]
    library = SimpleNamespace(
        original_mapping_name="Movies",
        type="Movie",
        is_movie=True,
        is_show=False,
        is_music=False,
        agent="tv.plex.agents.movie",
        collections=[],
        metadatas=[],
        get_all=MagicMock(return_value=items),
        get_ids=MagicMock(side_effect=[(100, None, None), (200, None, None), (300, None, None)]),
    )
    tmdb_client = SimpleNamespace(
        get_item=MagicMock(
            side_effect=[
                SimpleNamespace(collection_id=999, collection_name="Stale Franchise", collection_id_from_cache=True),
                SimpleNamespace(collection_id=555, collection_name="Fresh Franchise", collection_id_from_cache=False),
                SimpleNamespace(collection_id=777, collection_name="Addon Franchise", collection_id_from_cache=False),
            ]
        )
    )
    config = SimpleNamespace(
        GitHub=SimpleNamespace(configs_url="", translation_keys=["en"]),
        requested_files=[],
        TMDb=tmdb_client,
    )

    metadata_file = MetadataFile(config, library, "File", "test.yml", {}, None, "collection")

    assert metadata_file.collections["Stale Franchise"]["template"][0]["tmdb_collection"] == ["999", "777"]
    assert metadata_file.collections["Stale Franchise"]["cached_tmdb_collection_ids"] == [999]
    assert "cached_tmdb_collection_ids" not in metadata_file.collections["Fresh Franchise"]


class TestPerShowUpdateSeasonsAndEpisodes:
    def _make_show_meta_file(self, monkeypatch, *, update_seasons=True, update_episodes=True):
        logger = FakeLogger()
        monkeypatch.setattr("modules.meta.logger", logger)
        monkeypatch.setattr("modules.util.logger", logger)

        episode = SimpleNamespace(title="Pilot", index=1, seasonNumber=1, episodeNumber=1, seasonEpisode="s01e01", editTitle=MagicMock(), editField=MagicMock())
        season = SimpleNamespace(title="Season 1", index=1, seasonNumber=1, editTitle=MagicMock(), editField=MagicMock())
        show = SimpleNamespace(title="Example Show", editTitle=MagicMock(), editField=MagicMock())

        library = SimpleNamespace(
            type="Show",
            is_movie=False,
            is_show=True,
            is_music=False,
            server=None,
            find_item_assets=MagicMock(return_value=(None, None, None, None, None, None)),
            item_images=MagicMock(return_value=(None, None, False)),
            cached_item_subitems=MagicMock(side_effect=lambda obj, kind: [season] if kind == "seasons" else [episode]),
        )

        meta_file = MetadataFile.__new__(MetadataFile)
        meta_file.library = library
        meta_file.config = SimpleNamespace(TMDb=None)
        meta_file.type_str = "Metadata"
        meta_file.update_seasons = update_seasons
        meta_file.update_episodes = update_episodes
        meta_file.asset_directory = None
        meta_file.style_data = {}
        meta_file.edit_tags = MagicMock(return_value=False)
        meta_file.update_theme = MagicMock(return_value=False)
        return meta_file, show, season, episode, logger

    def test_update_seasons_false_skips_seasons_while_update_episodes_true_runs_episodes(self, monkeypatch):
        meta_file, show, season, episode, _ = self._make_show_meta_file(monkeypatch)
        meta = {
            "update_seasons": False,
            "update_episodes": True,
            "seasons": {1: {"title": "New Season Title", "episodes": {1: {"title": "New Episode Title"}}}},
        }
        methods = {k.lower(): k for k in meta}

        meta_file.update_metadata_item(show, "Example Show", meta, methods)

        season.editTitle.assert_not_called()
        episode.editTitle.assert_called_once_with("New Episode Title")

    def test_update_seasons_true_and_update_episodes_false_without_run_definition(self, monkeypatch):
        meta_file, show, season, episode, _ = self._make_show_meta_file(monkeypatch)
        meta = {
            "update_seasons": True,
            "update_episodes": False,
            "seasons": {1: {"title": "New Season Title", "episodes": {1: {"title": "New Episode Title"}}}},
        }
        methods = {k.lower(): k for k in meta}

        meta_file.update_metadata_item(show, "Example Show", meta, methods)

        season.editTitle.assert_called_once_with("New Season Title")
        episode.editTitle.assert_not_called()

    def test_per_show_true_overrides_file_level_false(self, monkeypatch):
        meta_file, show, season, episode, _ = self._make_show_meta_file(monkeypatch, update_seasons=False, update_episodes=False)
        meta = {
            "update_seasons": "true",
            "update_episodes": "true",
            "seasons": {1: {"title": "New Season Title", "episodes": {1: {"title": "New Episode Title"}}}},
        }
        methods = {k.lower(): k for k in meta}

        meta_file.update_metadata_item(show, "Example Show", meta, methods)

        season.editTitle.assert_called_once_with("New Season Title")
        episode.editTitle.assert_called_once_with("New Episode Title")

    def test_both_false_skips_seasons_and_episodes_without_warning(self, monkeypatch):
        meta_file, show, season, episode, logger = self._make_show_meta_file(monkeypatch)
        meta = {
            "update_seasons": False,
            "update_episodes": False,
            "seasons": {1: {"title": "New Season Title", "episodes": {1: {"title": "New Episode Title"}}}},
        }
        methods = {k.lower(): k for k in meta}

        meta_file.update_metadata_item(show, "Example Show", meta, methods)

        season.editTitle.assert_not_called()
        episode.editTitle.assert_not_called()
        assert logger.warning_messages == []

    @pytest.mark.parametrize("season_value,episode_value", [([True, False], "true, false"), (["true", "false"], ["false"])])
    def test_list_and_comma_separated_values_fail_on_any_false(self, monkeypatch, season_value, episode_value):
        meta_file, show, season, episode, _ = self._make_show_meta_file(monkeypatch)
        meta = {
            "update_seasons": season_value,
            "update_episodes": episode_value,
            "seasons": {1: {"title": "New Season Title", "episodes": {1: {"title": "New Episode Title"}}}},
        }
        methods = {k.lower(): k for k in meta}

        meta_file.update_metadata_item(show, "Example Show", meta, methods)

        season.editTitle.assert_not_called()
        episode.editTitle.assert_not_called()

    @pytest.mark.parametrize("blank_value", [None, "", "   ", []])
    def test_blank_value_preserves_file_level_false_with_accurate_warning(self, monkeypatch, blank_value):
        meta_file, show, season, episode, logger = self._make_show_meta_file(monkeypatch, update_seasons=False, update_episodes=False)
        meta = {
            "update_seasons": blank_value,
            "update_episodes": blank_value,
            "seasons": {1: {"title": "New Season Title", "episodes": {1: {"title": "New Episode Title"}}}},
        }
        methods = {k.lower(): k for k in meta}

        meta_file.update_metadata_item(show, "Example Show", meta, methods)

        season.editTitle.assert_not_called()
        episode.editTitle.assert_not_called()
        assert any("season updates will not be performed" in msg for msg in logger.warning_messages)
        assert any("episode updates will not be performed" in msg for msg in logger.warning_messages)

    def test_invalid_value_raises_failed(self, monkeypatch):
        meta_file, show, _, _, _ = self._make_show_meta_file(monkeypatch)
        meta = {"update_seasons": "maybe", "seasons": {1: {"title": "New Season Title"}}}
        methods = {k.lower(): k for k in meta}

        with pytest.raises(Failed, match="maybe is invalid"):
            meta_file.update_metadata_item(show, "Example Show", meta, methods)
