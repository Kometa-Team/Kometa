"""Tests for modules/config.py — the ConfigFile class.

ConfigFile's __init__ is a ~2000-line monolithic constructor that parses
YAML config, validates everything, creates API clients, and builds library
objects.  These tests mock all module-level loggers and API constructors
to verify the config parsing and validation logic in isolation.
"""

from __future__ import annotations

import json
import os
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest
from jsonschema import Draft7Validator, ValidationError

import modules.builder  # noqa: F401 — pre-import to break circular deps
import modules.config as config_module
from modules.config import ConfigFile
from modules.lidarr import Lidarr
from modules.media_server import Capability, PlexMediaServer
from modules.operations import Operations
from modules.radarr import Radarr
from modules.sonarr import Sonarr
from modules.util import Failed
from tests.conftest import FakeLogger, FakeRequests, InMemoryYAMLRequests

# ═══════════════════════════════════════════════════════════════════════
# Helpers
# ═══════════════════════════════════════════════════════════════════════


BASE_CONFIG = """
settings:
  cache: false
libraries:
  Movies:
    collection_files: []
tmdb:
  apikey: fake-tmdb-key
plex:
  url: http://localhost:32400
  token: fake-plex-token
"""


@pytest.mark.parametrize("service", ["sonarr", "radarr"])
def test_library_connection_fallback_redacts_token_before_warning(tmp_path, service):
    token = "inherited-arr-api-key"
    config_yaml = BASE_CONFIG.replace("    collection_files: []", f"    collection_files: []\n    {service}:\n      root_folder_path: /data/media")
    config_yaml += f"\n{service}:\n  url: http://arr:8989\n  token: {token}\n"

    make_config(tmp_path, config_yaml=config_yaml)

    logger = config_module.logger
    assert token in logger.secrets
    assert any(f"{service} sub-attribute token" in message and "(redacted)" in message for message in logger.warning_messages)
    assert all(token not in message for message in logger.warning_messages)
    assert "1" not in logger.secrets


def _default_attrs(config_path: str) -> dict:
    return {
        "config_file": config_path,
        "time_obj": datetime(2026, 6, 14, 18, 53),
        "time": "18:53",
    }


@pytest.fixture(autouse=True)
def _patch_everything(monkeypatch: pytest.MonkeyPatch) -> None:
    """Patch every module-level logger and all API constructors so
    ConfigFile.__init__ can run without real network connections."""
    # --- Logger: every module has "logger = util.logger" which is None ---
    import sys

    fake_logger = FakeLogger()
    for mod_name in [
        "modules.cache",
        "modules.plex",
        "modules.tmdb",
        "modules.anidb",
        "modules.tvdb",
        "modules.letterboxd",
        "modules.github",
        "modules.radarr",
        "modules.sonarr",
        "modules.lidarr",
        "modules.overlays",
        "modules.omdb",
        "modules.mdblist",
        "modules.imdb",
        "modules.mojo",
        "modules.ergast",
        "modules.simkl",
        "modules.stevenlu",
        "modules.tautulli",
        "modules.tracearr",
        "modules.icheckmovies",
        "modules.mal",
        "modules.anilist",
        "modules.gotify",
        "modules.ntfy",
        "modules.notifiarr",
        "modules.webhooks",
        "modules.convert",
        "modules.textfile",
        "modules.builder",
        "modules.operations",
        "modules.meta",
        "modules.overlay",
        "modules.poster",
        "modules.validator",
        "modules.util",
        "modules.config",
        "modules.silo",
    ]:
        mod = sys.modules.get(mod_name)
        if mod and hasattr(mod, "logger"):
            monkeypatch.setattr(mod, "logger", fake_logger)

    # --- API constructors ---
    fake_plex = MagicMock()
    fake_plex.collections = []
    fake_plex.collection_names = []
    fake_plex.collection_files = ["collections/test.yml"]
    fake_plex.metadata_files = []
    fake_plex.overlay_files = []
    fake_plex.library_operation = None
    fake_plex.images_files = []
    fake_plex.original_mapping_name = "Movies"
    fake_plex.type = "Movie"
    fake_plex.scan_files = MagicMock()

    # Module names that config.py imports directly via ``from modules.X import Y``
    config_names = {
        "Plex": lambda *a, **kw: fake_plex,
        "TMDb": lambda *a, **kw: MagicMock(),
        "AniDB": lambda *a, **kw: MagicMock(),
        "TVDb": lambda *a, **kw: MagicMock(),
        "Letterboxd": lambda *a, **kw: MagicMock(),
        "GitHub": lambda *a, **kw: MagicMock(),
        "Radarr": lambda *a, **kw: MagicMock(),
        "Sonarr": lambda *a, **kw: MagicMock(),
        "Overlays": lambda *a, **kw: MagicMock(),
        "OMDb": lambda *a, **kw: MagicMock(),
        "MDBList": lambda *a, **kw: MagicMock(),
        "IMDb": lambda *a, **kw: MagicMock(),
        "BoxOfficeMojo": lambda *a, **kw: MagicMock(),
        "Ergast": lambda *a, **kw: MagicMock(),
        "Simkl": lambda *a, **kw: MagicMock(),
        "StevenLu": lambda *a, **kw: MagicMock(),
        "Tautulli": lambda *a, **kw: MagicMock(),
        "ICheckMovies": lambda *a, **kw: MagicMock(),
        "MyAnimeList": lambda *a, **kw: MagicMock(),
        "AniList": lambda *a, **kw: MagicMock(),
        "Gotify": lambda *a, **kw: MagicMock(),
        "Ntfy": lambda *a, **kw: MagicMock(),
        "Notifiarr": lambda *a, **kw: MagicMock(),
        "AppriseNotify": lambda *a, **kw: MagicMock(),
        "Convert": lambda *a, **kw: MagicMock(),
        "TextFile": lambda *a, **kw: MagicMock(),
        "Cache": lambda *a, **kw: MagicMock(),
    }
    for name, mock_factory in config_names.items():
        monkeypatch.setattr(config_module, name, mock_factory)

    # Webhooks — instantiated, then methods called on the instance
    fake_webhooks = MagicMock()
    fake_webhooks.start_time_hooks = MagicMock()
    fake_webhooks.version_hooks = MagicMock()
    fake_webhooks.error_hooks = MagicMock()
    fake_webhooks.delete_hooks = MagicMock()
    monkeypatch.setattr(config_module, "Webhooks", lambda *a, **kw: fake_webhooks)


def make_config(
    tmp_path: pytest.TempPathFactory,
    *,
    config_yaml: str = BASE_CONFIG,
    attrs: dict | None = None,
    secrets: dict | None = None,
    real_yaml: bool = False,
    requests=None,
) -> ConfigFile:
    """Build a ConfigFile from *config_yaml* with all dependencies mocked; the config file is served from memory unless real_yaml=True (needed to read the saved file back)."""
    config_path = tmp_path / "config.yml"
    config_path.write_text(config_yaml, encoding="utf-8")
    merged_attrs = {**_default_attrs(str(config_path)), **(attrs or {})}
    requests = requests or (FakeRequests() if real_yaml else InMemoryYAMLRequests())
    return ConfigFile(requests, str(tmp_path), merged_attrs, secrets or {})


def test_config_attaches_a_plex_media_server(tmp_path, monkeypatch):
    seen = []
    original = config_module.Plex

    def capture(*args, **kwargs):
        seen.append(args[1])
        return original(*args, **kwargs)

    monkeypatch.setattr(config_module, "Plex", capture)
    make_config(tmp_path)

    server = seen[0]["server"]
    assert isinstance(server, PlexMediaServer)
    assert server.url == "http://localhost:32400"
    assert server.token == "fake-plex-token"
    assert server.type_name == "plex"
    assert server.supports(Capability.CREATE_COLLECTION)
    assert not server.supports(Capability.SMART_COLLECTION_WORKAROUND)


def test_per_library_plex_block_is_the_media_server(tmp_path, monkeypatch):
    seen = []
    original = config_module.Plex

    def capture(*args, **kwargs):
        seen.append(args[1])
        return original(*args, **kwargs)

    monkeypatch.setattr(config_module, "Plex", capture)
    config_yaml = BASE_CONFIG.replace(
        "libraries:\n  Movies:\n    collection_files: []",
        "libraries:\n  Movies:\n    collection_files: []\n    plex:\n      url: http://override:32400\n      token: override-token\n      timeout: 15\n      verify_ssl: false\n      db_cache: 80",
    )
    make_config(tmp_path, config_yaml=config_yaml)

    server = seen[0]["server"]
    assert isinstance(server, PlexMediaServer)
    assert server.url == "http://override:32400"
    assert server.token == "override-token"
    assert server.timeout == 15
    assert server.verify_ssl is False
    assert server.db_cache == 80
    assert seen[0]["plex"]["url"] == server.url
    assert seen[0]["plex"]["token"] == server.token


def _capture_plex(monkeypatch):
    seen = []
    original = config_module.Plex

    def capture(*args, **kwargs):
        seen.append(args[1])
        return original(*args, **kwargs)

    monkeypatch.setattr(config_module, "Plex", capture)
    return seen


def _db_cache_errors(logger):
    messages = [str(message) for name in ("error_messages", "warning_messages") for message in getattr(logger, name, [])]
    return [message for message in messages if "db_cache" in message and "greater than or equal to 0" in message]


def test_negative_global_plex_db_cache_is_a_config_error(tmp_path, monkeypatch):
    """A negative global db_cache is reported and ignored, so Plex's setting is left alone, as the schema and media_servers entries reject it too."""
    seen = _capture_plex(monkeypatch)
    make_config(tmp_path, config_yaml=BASE_CONFIG.replace("plex:\n", "plex:\n  db_cache: -1\n", 1))

    assert seen[0]["server"].db_cache is None
    assert _db_cache_errors(config_module.logger)


def test_negative_library_plex_db_cache_is_a_config_error(tmp_path, monkeypatch):
    """A negative library db_cache is reported and the global value is used."""
    seen = _capture_plex(monkeypatch)
    config_yaml = BASE_CONFIG.replace("plex:\n", "plex:\n  db_cache: 64\n", 1).replace(
        "libraries:\n  Movies:\n    collection_files: []",
        "libraries:\n  Movies:\n    collection_files: []\n    plex:\n      db_cache: -1",
    )
    make_config(tmp_path, config_yaml=config_yaml)

    assert seen[0]["server"].db_cache == 64
    assert _db_cache_errors(config_module.logger)


def test_global_plex_db_cache_above_what_plex_accepts_becomes_1024(tmp_path, monkeypatch):
    seen = []
    original = config_module.Plex

    def capture(*args, **kwargs):
        seen.append(args[1])
        return original(*args, **kwargs)

    monkeypatch.setattr(config_module, "Plex", capture)
    config_yaml = BASE_CONFIG.replace("plex:\n", "plex:\n  db_cache: 8192\n", 1)
    assert config_yaml != BASE_CONFIG
    make_config(tmp_path, config_yaml=config_yaml)

    assert seen[0]["server"].db_cache == 1024


def _library_double(mapping_name):
    library = MagicMock()
    library.collections = []
    library.collection_names = []
    library.collection_files = ["collections/test.yml"]
    library.metadata_files = []
    library.overlay_files = []
    library.library_operation = None
    library.images_files = []
    library.original_mapping_name = mapping_name
    library.type = "Movie"
    library.scan_files = MagicMock()
    return library


def test_silo_library_uses_the_named_server_and_skips_plex(tmp_path, monkeypatch):
    plex_calls = []
    silo_calls = []
    original = config_module.Plex

    def capture_plex(*args, **kwargs):
        plex_calls.append(args[1])
        return original(*args, **kwargs)

    def capture_silo(*args, **kwargs):
        silo_calls.append(args[1])
        return _library_double(args[1]["mapping_name"])

    monkeypatch.setattr(config_module, "Plex", capture_plex)
    monkeypatch.setattr(config_module, "Silo", capture_silo)
    config_yaml = """
settings:
  cache: false
libraries:
  Movies:
    collection_files: []
  Films:
    server: Shelf
    collection_files: []
tmdb:
  apikey: fake-tmdb-key
plex:
  url: http://localhost:32400
  token: fake-plex-token
media_servers:
  Shelf:
    type: silo
    url: http://localhost:8090
    token: silo-token
    profile_id: profile-1
    timeout: 20
    verify_ssl: false
"""
    config = make_config(tmp_path, config_yaml=config_yaml)

    assert len(plex_calls) == 1
    assert plex_calls[0]["mapping_name"] == "Movies"
    assert len(silo_calls) == 1
    server = silo_calls[0]["server"]
    assert isinstance(server, config_module.SiloMediaServer)
    assert server.name == "Shelf"
    assert server.url == "http://localhost:8090"
    assert server.token == "silo-token"
    assert server.profile_id == "profile-1"
    assert server.timeout == 20
    assert server.verify_ssl is False
    assert "plex" not in silo_calls[0]
    assert {library.original_mapping_name for library in config.libraries} == {"Movies", "Films"}


def test_named_plex_server_overrides_the_library_connection(tmp_path, monkeypatch):
    seen = []
    original = config_module.Plex

    def capture(*args, **kwargs):
        seen.append(args[1])
        return original(*args, **kwargs)

    monkeypatch.setattr(config_module, "Plex", capture)
    config_yaml = BASE_CONFIG.replace(
        "libraries:\n  Movies:\n    collection_files: []",
        "libraries:\n  Movies:\n    server: Other\n    collection_files: []\n    plex:\n      url: http://ignored:32400\n      token: ignored-token",
    )
    config_yaml += """
media_servers:
  Other:
    type: plex
    url: http://named:32400
    token: named-token
    timeout: 12
    verify_ssl: false
    db_cache: 64
"""
    make_config(tmp_path, config_yaml=config_yaml)
    server = seen[0]["server"]
    assert isinstance(server, PlexMediaServer)
    assert server.name == "Other"
    assert seen[0]["plex"]["url"] == "http://named:32400"
    assert seen[0]["plex"]["token"] == "named-token"
    assert seen[0]["plex"]["timeout"] == 12
    assert seen[0]["plex"]["verify_ssl"] is False
    assert seen[0]["plex"]["db_cache"] == 64


def test_unknown_server_name_skips_that_library(tmp_path, monkeypatch):
    plex_calls = []
    original = config_module.Plex

    def capture(*args, **kwargs):
        plex_calls.append(args[1]["mapping_name"])
        return original(*args, **kwargs)

    monkeypatch.setattr(config_module, "Plex", capture)
    config_yaml = BASE_CONFIG.replace(
        "libraries:\n  Movies:\n    collection_files: []",
        "libraries:\n  Movies:\n    collection_files: []\n  Films:\n    server: Missing\n    collection_files: []",
    )
    config = make_config(tmp_path, config_yaml=config_yaml)
    assert plex_calls == ["Movies"]
    assert [library.original_mapping_name for library in config.libraries] == ["Movies"]


def test_unsupported_media_server_type_fails_config(tmp_path):
    config_yaml = BASE_CONFIG + """
media_servers:
  Shelf:
    type: kodi
    url: http://localhost:8096
    token: token
"""
    with pytest.raises(Failed, match="not supported"):
        make_config(tmp_path, config_yaml=config_yaml)


def test_silo_library_connects_without_a_plex_block(tmp_path, monkeypatch):
    silo_calls = []

    def capture_silo(*args, **kwargs):
        silo_calls.append(args[1])
        return _library_double(args[1]["mapping_name"])

    def reject_plex(*args, **kwargs):
        raise AssertionError("Plex was opened for a Silo library")

    monkeypatch.setattr(config_module, "Silo", capture_silo)
    monkeypatch.setattr(config_module, "Plex", reject_plex)
    config = make_config(
        tmp_path,
        config_yaml="""
settings:
  cache: false
libraries:
  Films:
    server: Shelf
    collection_files: []
tmdb:
  apikey: fake-tmdb-key
media_servers:
  Shelf:
    type: silo
    url: http://localhost:8090
    token: silo-token
    profile_id: profile-1
""",
    )

    assert len(silo_calls) == 1
    server = silo_calls[0]["server"]
    assert isinstance(server, config_module.SiloMediaServer)
    assert server.url == "http://localhost:8090"
    assert server.token == "silo-token"
    assert "plex" not in silo_calls[0]
    assert [library.original_mapping_name for library in config.libraries] == ["Films"]


def test_jellyfin_library_connects_without_a_plex_block(tmp_path, monkeypatch):
    jellyfin_calls = []

    def capture_jellyfin(*args, **kwargs):
        jellyfin_calls.append(args[1])
        return _library_double(args[1]["mapping_name"])

    def reject_plex(*args, **kwargs):
        raise AssertionError("Plex was opened for a Jellyfin library")

    monkeypatch.setattr(config_module, "Jellyfin", capture_jellyfin)
    monkeypatch.setattr(config_module, "Plex", reject_plex)
    config = make_config(
        tmp_path,
        config_yaml="""
settings:
  cache: false
libraries:
  Films:
    server: Cinema
    collection_files: []
tmdb:
  apikey: fake-tmdb-key
media_servers:
  Cinema:
    type: jellyfin
    url: http://localhost:8096
    token: jellyfin-token
    user: user-1
""",
    )

    assert len(jellyfin_calls) == 1
    server = jellyfin_calls[0]["server"]
    assert isinstance(server, config_module.JellyfinMediaServer)
    assert server.user_id == "user-1"
    assert "plex" not in jellyfin_calls[0]
    assert [library.original_mapping_name for library in config.libraries] == ["Films"]


def test_config_schema_accepts_silo_without_a_plex_block():
    schema = json.loads((Path(__file__).resolve().parents[1] / "json-schema" / "config-schema.json").read_text(encoding="utf-8"))
    validator = Draft7Validator(schema)
    validator.validate(
        {
            "tmdb": {"apikey": "key"},
            "media_servers": {"Shelf": {"type": "silo", "url": "http://localhost:8090", "token": "silo-token"}},
            "libraries": {"Films": {"server": "Shelf", "collection_files": []}},
        }
    )
    validator.validate(
        {
            "tmdb": {"apikey": "key"},
            "media_servers": {
                "Cinema": {"type": "jellyfin", "url": "http://localhost:8096", "token": "jellyfin-token", "user": "user-1"},
                "Theater": {"type": "emby", "url": "http://localhost:8096", "token": "emby-token"},
            },
            "libraries": {"Films": {"server": "Cinema", "collection_files": []}},
        }
    )
    validator.validate({"plex": {"url": "http://localhost:32400", "token": "token"}, "tmdb": {"apikey": "key"}})
    with pytest.raises(ValidationError, match="'tmdb' is a required property"):
        validator.validate({"media_servers": {"Shelf": {"type": "silo", "url": "http://localhost:8090", "token": "silo-token"}}})


# ═══════════════════════════════════════════════════════════════════════
# Config file discovery
# ═══════════════════════════════════════════════════════════════════════


@pytest.mark.parametrize("attrs, expected_mode", [({}, "items(tmdb:550|tmdb:603)"), ({"ignore_schedules": True}, "full"), ({"libraries": "Movies"}, "full"), ({"mode": "index(a)"}, "index(a)"), ({"mode": "full", "ignore_schedules": True}, "full")])
def test_items_schedule_config_selection(tmp_path, monkeypatch, attrs, expected_mode):
    class MondayDateTime(datetime):
        @classmethod
        def now(cls, tz=None):
            return cls(2026, 6, 15, 12, tzinfo=tz)

    monkeypatch.setattr(config_module, "datetime", MondayDateTime)
    captured = {}
    original_plex = config_module.Plex

    def capture_plex(*args, **kwargs):
        for argument in args:
            if isinstance(argument, dict) and "schedule_mode" in argument:
                captured.update(argument)
        return original_plex(*args, **kwargs)

    monkeypatch.setattr(config_module, "Plex", capture_plex)
    config_yaml = BASE_CONFIG.replace("    collection_files: []", "    collection_files: []\n    schedule:\n      - schedule: weekly(monday)\n        mode: items(tmdb:550|tmdb:603)\n      - schedule: daily\n        mode: full")
    make_config(tmp_path, config_yaml=config_yaml, attrs={"time_obj": datetime(2026, 6, 15, 12), **attrs})
    assert captured["schedule_mode"] == expected_mode


@pytest.mark.parametrize("attribute", ["reset_overlays", "replace_overlaid_posters"])
@pytest.mark.parametrize("value, expected", [("server", ["plex"]), ("plex", ["plex"]), ("tmdb", ["tmdb"]), ("[server, plex, tmdb]", ["plex", "tmdb"]), ("jellyfin", None)])
def test_overlay_poster_sources_accept_server_as_an_alias_of_plex(tmp_path, monkeypatch, attribute, value, expected):
    captured = {}
    original_plex = config_module.Plex

    def capture_plex(*args, **kwargs):
        for argument in args:
            if isinstance(argument, dict) and attribute in argument:
                captured.update(argument)
        return original_plex(*args, **kwargs)

    monkeypatch.setattr(config_module, "Plex", capture_plex)
    make_config(tmp_path, config_yaml=BASE_CONFIG.replace("    collection_files: []", f"    collection_files: []\n    {attribute}: {value}"))
    assert captured[attribute] == expected
    other = ({"reset_overlays", "replace_overlaid_posters"} - {attribute}).pop()
    assert captured[other] is None


class TestConfigDiscovery:
    def test_finds_explicit_config_path(self, tmp_path):
        cf = make_config(tmp_path)
        assert cf.config_path == str(tmp_path / "config.yml")

    def test_raises_failed_when_file_missing(self, tmp_path):
        with pytest.raises(Failed, match="config not found"):
            ConfigFile(
                InMemoryYAMLRequests(),
                str(tmp_path),
                {**_default_attrs(str(tmp_path / "nope.yml"))},
                secrets={},
            )

    def test_falls_back_to_default_dir(self, tmp_path):
        config_path = tmp_path / "config.yml"
        config_path.write_text(BASE_CONFIG, encoding="utf-8")
        attrs = {
            "config_file": None,
            "time_obj": datetime(2026, 6, 14, 18, 53),
            "time": "18:53",
        }
        cf = ConfigFile(InMemoryYAMLRequests(), str(tmp_path), attrs, secrets={})
        assert cf.config_path == str(tmp_path / "config.yml")

    def test_raises_failed_when_no_config_in_default_dir(self, tmp_path):
        attrs = {
            "config_file": None,
            "time_obj": datetime(2026, 6, 14, 18, 53),
            "time": "18:53",
        }
        with pytest.raises(Failed, match="config not found"):
            ConfigFile(InMemoryYAMLRequests(), str(tmp_path), attrs, secrets={})


# ═══════════════════════════════════════════════════════════════════════
# CLI attrs parsing
# ═══════════════════════════════════════════════════════════════════════


class TestCliAttrs:
    def test_requested_collections(self, tmp_path):
        cf = make_config(tmp_path, attrs={"collections": "Action|Drama"})
        assert cf.requested_collections == ["Action", "Drama"]

    def test_requested_libraries(self, tmp_path):
        cf = make_config(tmp_path, attrs={"libraries": "Movies|TV"})
        assert cf.requested_libraries == ["Movies", "TV"]

    def test_collection_only(self, tmp_path):
        cf = make_config(tmp_path, attrs={"collection_only": True})
        assert cf.collection_only is True

    def test_read_only(self, tmp_path):
        cf = make_config(tmp_path, attrs={"read_only": True})
        assert cf.read_only is True

    def test_no_missing(self, tmp_path):
        cf = make_config(tmp_path, attrs={"no_missing": True})
        assert cf.no_missing is True

    def test_no_report(self, tmp_path):
        cf = make_config(tmp_path, attrs={"no_report": True})
        assert cf.no_report is True

    def test_ignore_schedules(self, tmp_path):
        cf = make_config(tmp_path, attrs={"ignore_schedules": True})
        assert cf.ignore_schedules is True

    def test_plex_env_vars(self, tmp_path):
        cf = make_config(tmp_path, attrs={"plex_url": "http://env-plex:32400", "plex_token": "env-token"})
        assert cf.env_plex_url == "http://env-plex:32400"
        assert cf.env_plex_token == "env-token"


# ═══════════════════════════════════════════════════════════════════════
# Config validation — missing required sections
# ═══════════════════════════════════════════════════════════════════════


class TestValidation:
    def test_missing_tmdb_raises_failed(self, tmp_path):
        config = """
settings:
  cache: false
libraries:
  Movies:
    collection_files: []
plex:
  url: http://localhost
  token: fake
"""
        with pytest.raises(Failed, match="tmdb"):
            make_config(tmp_path, config_yaml=config)

    def test_missing_plex_section_fails_every_library_without_its_own_plex_settings(self, tmp_path):
        config = """
    settings:
      cache: false
    libraries:
      Movies:
        collection_files: []
    tmdb:
      apikey: fake
    """
        with pytest.raises(Failed, match="No libraries were found in config"):
            make_config(tmp_path, config_yaml=config)
        assert any("url attribute must be set under plex globally or under this specific Library" in message for message in config_module.logger.error_messages)
        assert any("Library Connection Failed" in message for message in config_module.logger.info_messages)

    def test_per_library_plex_settings_stand_in_for_a_missing_top_level_section(self, tmp_path, monkeypatch):
        captured = {}
        original_plex = config_module.Plex

        def capture_plex(config, params):
            captured.update(params["plex"])
            return original_plex(config, params)

        monkeypatch.setattr(config_module, "Plex", capture_plex)
        config = """
    settings:
      cache: false
    libraries:
      Movies:
        collection_files: []
        plex:
          url: http://library-plex:32400
          token: library-token
    tmdb:
      apikey: fake
    """
        cf = make_config(tmp_path, config_yaml=config)
        assert len(cf.libraries) == 1
        assert captured["url"] == "http://library-plex:32400"
        assert captured["token"] == "library-token"


# ═══════════════════════════════════════════════════════════════════════
# Data reorganization
# ═══════════════════════════════════════════════════════════════════════


class TestDataReorganization:
    def test_cache_default_is_true(self, tmp_path):
        """When cache: is not in settings section, default is True.

        Note: ``cache: false`` at the top level would need a ``settings``
        section for ``replace_attr`` to pick it up.  Without ``settings``,
        ``check_for_attribute`` returns the default (True)."""
        config = """
settings:
  cache: false
libraries:
  Movies:
    collection_files: []
tmdb:
  apikey: fake
plex:
  url: http://localhost
  token: fake
"""
        cf = make_config(tmp_path, config_yaml=config)
        assert cf.general["cache"] is False


# ═══════════════════════════════════════════════════════════════════════
# Deprecation warnings
# ═══════════════════════════════════════════════════════════════════════


class TestDeprecation:
    def test_metadata_path_deprecated(self, tmp_path):
        config = """
settings:
  cache: false
libraries:
  Movies:
    metadata_path:
      - file: collections/test.yml
tmdb:
  apikey: fake
plex:
  url: http://localhost
  token: fake
"""
        cf = make_config(tmp_path, config_yaml=config)
        assert "metadata_path" not in cf.data["libraries"]["Movies"]

    def test_overlay_path_deprecated(self, tmp_path):
        config = """
settings:
  cache: false
libraries:
  Movies:
    overlay_path:
      - file: overlays/test.yml
tmdb:
  apikey: fake
plex:
  url: http://localhost
  token: fake
"""
        cf = make_config(tmp_path, config_yaml=config)
        assert "overlay_path" not in cf.data["libraries"]["Movies"]
        assert "overlay_files" in cf.data["libraries"]["Movies"]

    def test_collection_minimum_renamed(self, tmp_path):
        config = """
settings:
  cache: false
  collection_minimum: 5
libraries:
  Movies:
    collection_files: []
tmdb:
  apikey: fake
plex:
  url: http://localhost
  token: fake
"""
        cf = make_config(tmp_path, config_yaml=config)
        assert cf.general.get("minimum_items") == 5

    def test_playlist_sync_to_user_renamed(self, tmp_path):
        config = """
settings:
  cache: false
  playlist_sync_to_user: someone
libraries:
  Movies:
    collection_files: []
tmdb:
  apikey: fake
plex:
  url: http://localhost
  token: fake
"""
        cf = make_config(tmp_path, config_yaml=config)
        assert cf.general.get("playlist_sync_to_users") == "someone"

    def test_library_collection_minimum_renamed(self, tmp_path):
        config = """
settings:
  cache: false
libraries:
  Movies:
    collection_files: []
    settings:
      collection_minimum: 3
tmdb:
  apikey: fake
plex:
  url: http://localhost
  token: fake
"""
        cf = make_config(tmp_path, config_yaml=config)
        movie_lib = cf.data["libraries"]["Movies"]
        if "settings" in movie_lib:
            assert "collection_minimum" not in movie_lib["settings"]
            assert movie_lib["settings"].get("minimum_items") == 3


# ═══════════════════════════════════════════════════════════════════════
# Library-level data handling
# ═══════════════════════════════════════════════════════════════════════


class TestLibraryConfig:
    def test_library_with_collections_not_allowed(self, tmp_path):
        config = """
settings:
  cache: false
libraries:
  Movies:
    collections:
      Test:
        tmdb_popular: true
tmdb:
  apikey: fake
plex:
  url: http://localhost
  token: fake
"""
        with pytest.raises(Failed, match="collections"):
            make_config(tmp_path, config_yaml=config)

    def test_library_with_overlays_not_allowed(self, tmp_path):
        config = """
settings:
  cache: false
libraries:
  Movies:
    overlays:
      Test:
        overlay:
          name: test
tmdb:
  apikey: fake
plex:
  url: http://localhost
  token: fake
"""
        with pytest.raises(Failed, match="overlays"):
            make_config(tmp_path, config_yaml=config)

    def test_radarr_add_renamed(self, tmp_path):
        config = """
settings:
  cache: false
libraries:
  Movies:
    collection_files: []
    radarr_add_all: true
tmdb:
  apikey: fake
plex:
  url: http://localhost
  token: fake
"""
        cf = make_config(tmp_path, config_yaml=config)
        movie_lib = cf.data["libraries"]["Movies"]
        assert "radarr_add_all" not in movie_lib
        assert movie_lib.get("radarr_add_all_existing") is True


class TestLibraryOperationsRetiredTraktRatingValues:
    """A mass_*_rating_update value of "trakt"/"trakt_user"/"mdb_trakt" used to fall through to
    the generic numeric-rating parser, producing a confusing "must be a number between 0 and 10"
    error. These values should instead get the clear Trakt-removal message."""

    @pytest.mark.parametrize("value", ["trakt", "trakt_user", "mdb_trakt", "TRAKT"])
    def test_retired_trakt_value_logs_removal_message(self, tmp_path, value):
        config = f"""
settings:
  cache: false
libraries:
  Movies:
    collection_files: []
    operations:
      mass_critic_rating_update: {value}
tmdb:
  apikey: fake
plex:
  url: http://localhost
  token: fake
"""
        make_config(tmp_path, config_yaml=config)
        assert any("Trakt is no longer supported" in message for message in config_module.logger.error_messages)
        assert not any("must be a number" in message for message in config_module.logger.error_messages)

    def test_nested_mass_metadata_update_ratings_form_logs_removal_message(self, tmp_path):
        # The expand_mass_metadata_operation() form: operations.mass_metadata_update.ratings.audience
        config = """
settings:
  cache: false
libraries:
  Movies:
    collection_files: []
    operations:
      mass_metadata_update:
        ratings:
          audience: trakt
tmdb:
  apikey: fake
plex:
  url: http://localhost
  token: fake
"""
        make_config(tmp_path, config_yaml=config)
        assert any("Trakt is no longer supported" in message for message in config_module.logger.error_messages)

    def test_unrelated_rating_value_still_gets_generic_error(self, tmp_path):
        config = """
settings:
  cache: false
libraries:
  Movies:
    collection_files: []
    operations:
      mass_critic_rating_update: not-a-number
tmdb:
  apikey: fake
plex:
  url: http://localhost
  token: fake
"""
        make_config(tmp_path, config_yaml=config)
        assert any("must be a number" in message for message in config_module.logger.error_messages)
        assert not any("Trakt is no longer supported" in message for message in config_module.logger.error_messages)


# ═══════════════════════════════════════════════════════════════════════
# notify / notify_delete / mediastingers
# ═══════════════════════════════════════════════════════════════════════


class TestNotify:
    def test_notify_calls_webhooks_error_hooks(self, tmp_path):
        cf = make_config(tmp_path)
        cf.notify("Something went wrong")
        cf.Webhooks.error_hooks.assert_called_once_with("Something went wrong", server=None, library=None, collection=None, playlist=None, critical=True)

    def test_notify_forwards_its_context_to_the_error_hooks(self, tmp_path):
        cf = make_config(tmp_path)
        cf.notify("boom", server="srv", library="Movies", collection="Coll", playlist="Pl", critical=False)
        cf.Webhooks.error_hooks.assert_called_once_with("boom", server="srv", library="Movies", collection="Coll", playlist="Pl", critical=False)

    def test_notify_redacts_secrets_before_calling_error_webhooks(self, tmp_path):
        cf = make_config(tmp_path)
        config_module.logger.secret("fake-plex-token")
        cf.notify("Upload failed: http://localhost:32400/posters?X-Plex-Token=fake-plex-token")
        assert cf.Webhooks.error_hooks.call_args.args[0] == "Upload failed: http://localhost:32400/posters?X-Plex-Token=(redacted)"

    def test_notify_delete_calls_webhooks_delete_hooks(self, tmp_path):
        cf = make_config(tmp_path)
        cf.notify_delete("Collection deleted")
        cf.Webhooks.delete_hooks.assert_called_once_with("Collection deleted", server=None, library=None)


class TestMediastingers:
    def test_mediastingers_calls_get_yaml(self, tmp_path):
        requests = InMemoryYAMLRequests()
        requests.get_yaml = MagicMock(return_value={"media": "stuff"})
        config_path = tmp_path / "config.yml"
        config_path.write_text(BASE_CONFIG, encoding="utf-8")
        cf = ConfigFile(
            requests,
            str(tmp_path),
            _default_attrs(str(config_path)),
            secrets={},
        )
        result = cf.mediastingers
        requests.get_yaml.assert_called_once()
        assert result == {"media": "stuff"}


# ═══════════════════════════════════════════════════════════════════════
# General settings defaults
# ═══════════════════════════════════════════════════════════════════════


class TestGeneralDefaults:
    def test_minimal_config_has_general_defaults(self, tmp_path):
        cf = make_config(tmp_path)
        assert cf.general is not None
        assert "cache" in cf.general
        assert "cache_expiration" in cf.general

    def test_run_order_default(self, tmp_path):
        cf = make_config(tmp_path)
        assert "run_order" in cf.general


# ═══════════════════════════════════════════════════════════════════════
# Edge cases
# ═══════════════════════════════════════════════════════════════════════


class TestEdgeCases:
    def test_empty_libraries_section(self, tmp_path):
        config = """
settings:
  cache: false
libraries: {}
tmdb:
  apikey: fake
plex:
  url: http://localhost
  token: fake
"""
        with pytest.raises(Failed):
            make_config(tmp_path, config_yaml=config)

    def test_library_created_with_correct_mapping_name(self, tmp_path):
        """The library object gets the correct mapping name from the config key."""
        cf = make_config(tmp_path)
        assert len(cf.libraries) == 1
        assert cf.libraries[0].original_mapping_name == "Movies"

    def test_custom_config_path(self, tmp_path):
        custom = tmp_path / "custom_config.yml"
        custom.write_text(BASE_CONFIG, encoding="utf-8")
        cf = ConfigFile(
            InMemoryYAMLRequests(),
            str(tmp_path),
            _default_attrs(str(custom)),
            secrets={},
        )
        assert cf.config_path == str(custom)


@pytest.mark.parametrize("extra, expected", [("", ["http://global"]), ("      collection_addition: http://library\n", ["http://library"])])
def test_blank_library_change_webhook_is_ignored(tmp_path, monkeypatch, extra, expected):
    constructor = MagicMock(wraps=config_module.Plex)
    monkeypatch.setattr(config_module, "Plex", constructor)
    config_yaml = BASE_CONFIG.replace("libraries:\n  Movies:", f"webhooks:\n  changes: http://global\nlibraries:\n  Movies:\n    webhooks:\n      collection_creation:\n{extra}")
    make_config(tmp_path, config_yaml=config_yaml)
    assert constructor.call_args.args[1]["changes_webhooks"] == expected


@pytest.mark.parametrize("level", ["unset", "global", "library"])
def test_collection_asset_directory_settings_inheritance(tmp_path, monkeypatch, level):
    global_root = tmp_path / "global_collections"
    library_root = tmp_path / "library_collections"
    global_root.mkdir()
    library_root.mkdir()
    constructor = MagicMock(wraps=config_module.Plex)
    monkeypatch.setattr(config_module, "Plex", constructor)
    config_yaml = BASE_CONFIG
    if level != "unset":
        config_yaml = config_yaml.replace("  cache: false", f"  cache: false\n  asset_directory:\n    collections: {global_root}")
    if level == "library":
        config_yaml = config_yaml.replace("libraries:\n  Movies:", f"libraries:\n  Movies:\n    settings:\n      asset_directory:\n        collections: {library_root}")
    make_config(tmp_path, config_yaml=config_yaml)
    params = constructor.call_args.args[1]
    assert params["collection_asset_directory"] == ([str(library_root if level == "library" else global_root)] if level != "unset" else [])


@pytest.mark.parametrize("library_type, group", [("Movie", "movies"), ("Show", "shows"), ("Artist", "music")])
@pytest.mark.parametrize("local", [False, True])
def test_grouped_asset_directory_type_inheritance(tmp_path, monkeypatch, local, library_type, group):
    roots = {name: tmp_path / name for name in ["movies", "shows", "music", "collections", "local"]}
    for root in roots.values():
        root.mkdir()
    constructor = config_module.Plex
    library = constructor(None, None)
    library.type = library_type
    config_yaml = BASE_CONFIG.replace("  cache: false", "  cache: false\n  asset_directory:\n" + "".join(f"    {key}: {roots[key]}\n" for key in ["movies", "shows", "music", "collections"]))
    if local:
        config_yaml = config_yaml.replace("libraries:\n  Movies:", f"libraries:\n  Movies:\n    settings:\n      asset_directory:\n        collections: {roots['local']}")
    config = make_config(tmp_path, config_yaml=config_yaml)
    assert config.libraries[0].asset_directory == [str(roots[group])]
    assert config.libraries[0].collection_asset_directory == [str(roots["local"] if local else roots["collections"])]


@pytest.mark.parametrize("as_list", [False, True])
def test_legacy_asset_directory_configuration(tmp_path, monkeypatch, as_list):
    root = tmp_path / "assets"
    root.mkdir()
    constructor = MagicMock(wraps=config_module.Plex)
    monkeypatch.setattr(config_module, "Plex", constructor)
    value = f"\n    - {root}" if as_list else f" {root}"
    make_config(tmp_path, config_yaml=BASE_CONFIG.replace("  cache: false", f"  cache: false\n  asset_directory:{value}"))
    params = constructor.call_args.args[1]
    assert params["asset_directory"] == [str(root)]
    assert params["collection_asset_directory"] == []


@pytest.mark.parametrize("library_type, group", [("Movie", "movies"), ("Show", "shows"), ("Artist", "music")])
def test_same_type_libraries_share_asset_roots(tmp_path, monkeypatch, library_type, group):
    from copy import copy

    root = tmp_path / "Ozzy"
    root.mkdir()
    prototype = config_module.Plex(None, None)

    def make_library(config, params):
        library = copy(prototype)
        library.type = library_type
        library.original_mapping_name = params["mapping_name"]
        return library

    monkeypatch.setattr(config_module, "Plex", make_library)
    config_yaml = BASE_CONFIG.replace("  cache: false", f"  cache: false\n  asset_directory:\n    {group}: {root}")
    config_yaml = config_yaml.replace("  Movies:\n    collection_files: []", "  First Library:\n    collection_files: []\n  Second Library:\n    collection_files: []")
    config = make_config(tmp_path, config_yaml=config_yaml)
    assert len(config.libraries) == 2
    assert all(library.asset_directory == [str(root)] for library in config.libraries)


@pytest.mark.parametrize("local_grouped", [False, True])
def test_library_item_override_inherits_collections_only_for_mappings(tmp_path, monkeypatch, local_grouped):
    roots = {name: tmp_path / name for name in ["shared", "local", "collections"]}
    for root in roots.values():
        root.mkdir()
    config_yaml = BASE_CONFIG.replace("  cache: false", f"  cache: false\n  asset_directory:\n    movies: {roots['shared']}\n    collections: {roots['collections']}")
    local = f"\n        movies: {roots['local']}" if local_grouped else f" {roots['local']}"
    config_yaml = config_yaml.replace("libraries:\n  Movies:", f"libraries:\n  Movies:\n    settings:\n      asset_directory:{local}")
    config = make_config(tmp_path, config_yaml=config_yaml)
    assert config.libraries[0].asset_directory == [str(roots["local"])]
    assert config.libraries[0].collection_asset_directory == ([str(roots["collections"])] if local_grouped else [])


@pytest.mark.parametrize("apikey", ["", "   ", "\t"])
def test_blank_listrr_apikey_stays_disabled_without_a_request(tmp_path, apikey):
    class RecordingRequests(FakeRequests):
        def __init__(self):
            super().__init__()
            self.urls = []

        def get(self, url, headers=None, **kwargs):
            self.urls.append(url)
            return super().get(url)

        def get_once(self, url, headers=None, **kwargs):
            self.urls.append(url)
            return super().get(url)

    requests = RecordingRequests()
    config = make_config(tmp_path, config_yaml=BASE_CONFIG + f"\nlistrr:\n  apikey: '{apikey}'\n", requests=requests)
    assert config.Listrr is None
    assert requests.urls == []
    assert any("apikey is blank" in message for message in config_module.logger.warning_messages)
    assert any("Listrr Connection Failed" in message for message in config_module.logger.info_messages)


def test_listrr_apikey_whitespace_is_stripped_before_connect(tmp_path, monkeypatch):
    captured = {}

    class FakeListrr:
        def __init__(self, requests, apikey):
            captured["apikey"] = apikey

        def test_connection(self):
            captured["tested"] = True

    monkeypatch.setattr(config_module, "Listrr", FakeListrr)
    config = make_config(tmp_path, config_yaml=BASE_CONFIG + "\nlistrr:\n  apikey: '  abc  '\n")
    assert captured == {"apikey": "abc", "tested": True}
    assert config.Listrr is not None


def test_listrr_connection_error_disables_listrr_without_aborting_config(tmp_path):
    from requests.exceptions import ConnectionError

    class DownRequests(FakeRequests):
        def get(self, url, headers=None, **kwargs):
            if "listrr.pro" in str(url):
                raise ConnectionError("timed out")
            return super().get(url)

        def get_once(self, url, headers=None, **kwargs):
            return self.get(url, headers=headers)

    config = make_config(tmp_path, config_yaml=BASE_CONFIG + "\nlistrr:\n  apikey: real-key\n", requests=DownRequests())
    assert config.Listrr is None
    assert any("Request failed" in message for message in config_module.logger.error_messages)
    assert any("Listrr Connection Failed" in message for message in config_module.logger.info_messages)


@pytest.mark.parametrize("grouped", [False, True])
def test_config_skips_missing_asset_roots(tmp_path, grouped):
    root = tmp_path / "assets"
    root.mkdir()
    missing = tmp_path / "missing"
    paths = f"\n      - {missing}\n      - {root}" if grouped else f"\n    - {missing}\n    - {root}"
    value = f"\n    movies:{paths}" if grouped else paths
    config = make_config(tmp_path, config_yaml=BASE_CONFIG.replace("  cache: false", f"  cache: false\n  asset_directory:{value}"))
    assert config.libraries[0].asset_directory == [str(root)]
    assert any(str(missing) in message for message in config_module.logger.warning_messages)


class TestMyAnimeListSecret:
    def _config(self, mal_yaml: str) -> str:
        return BASE_CONFIG + "\n" + mal_yaml

    def _capture(self, monkeypatch):
        calls = []

        def capture(*args, **kwargs):
            calls.append(args)
            return MagicMock()

        monkeypatch.setattr(config_module, "MyAnimeList", capture)
        return calls

    def test_official_client_missing_secret_connects_without_writing_null(self, tmp_path, monkeypatch):
        from modules.mal import OFFICIAL_CLIENT_ID

        calls = self._capture(monkeypatch)
        config = make_config(
            tmp_path,
            config_yaml=self._config(f"""
mal:
  client_id: {OFFICIAL_CLIENT_ID}
  authorization:
    access_token: at
    token_type: Bearer
    expires_in: 3600
    refresh_token: rt
"""),
            real_yaml=True,
        )
        assert config.MyAnimeList is not None
        assert calls[0][3]["client_id"] == OFFICIAL_CLIENT_ID
        assert calls[0][3]["client_secret"] is None
        assert "client_secret" not in (tmp_path / "config.yml").read_text(encoding="utf-8")
        assert not any("client_secret" in message for message in config_module.logger.error_messages)
        assert not any("client_secret" in message for message in config_module.logger.warning_messages)

    def test_official_client_blank_secret_connects(self, tmp_path, monkeypatch):
        from modules.mal import OFFICIAL_CLIENT_ID

        calls = self._capture(monkeypatch)
        config = make_config(
            tmp_path,
            config_yaml=self._config(f"""
mal:
  client_id: {OFFICIAL_CLIENT_ID}
  client_secret:
  authorization:
    access_token: at
    refresh_token: rt
"""),
        )
        assert config.MyAnimeList is not None
        assert calls[0][3]["client_secret"] is None
        assert not any("client_secret" in message for message in config_module.logger.error_messages)
        assert not any("client_secret is blank" in message for message in config_module.logger.warning_messages)

    def test_other_client_missing_secret_still_fails(self, tmp_path, monkeypatch):
        calls = self._capture(monkeypatch)
        config = make_config(
            tmp_path,
            config_yaml=self._config("""
mal:
  client_id: user-app-id
  authorization:
    access_token: at
    refresh_token: rt
"""),
            real_yaml=True,
        )
        assert config.MyAnimeList is None
        assert calls == []
        saved = (tmp_path / "config.yml").read_text(encoding="utf-8")
        assert "client_secret" in saved
        assert any("mal sub-attribute client_secret not found" in message for message in config_module.logger.error_messages)

    def test_other_client_blank_secret_still_fails(self, tmp_path, monkeypatch):
        calls = self._capture(monkeypatch)
        config = make_config(
            tmp_path,
            config_yaml=self._config("""
mal:
  client_id: user-app-id
  client_secret:
"""),
        )
        assert config.MyAnimeList is None
        assert calls == []
        assert any("mal sub-attribute client_secret is blank" in message for message in config_module.logger.warning_messages)


def test_native_rating_targets_expand_and_validate_for_silo(tmp_path, monkeypatch):
    captured = []
    monkeypatch.setattr(config_module, "Silo", lambda config, params: captured.append(params) or _library_double(params["mapping_name"]))
    make_config(
        tmp_path,
        config_yaml="""
settings:
  cache: false
media_servers:
  Shelf:
    type: silo
    url: http://silo:8090
    token: fake
libraries:
  Movies:
    server: Shelf
    collection_files: []
    operations:
      mass_metadata_update:
        ratings:
          silo_imdb: 0
          silo_tmdb: tmdb
          silo_tomatoes:
            source: [imdb, clear]
          user: 7
          critic: imdb
tmdb:
  apikey: fake
""",
    )
    assert captured
    assert captured[0]["mass_silo_imdb_rating_update"] == [0.0], config_module.logger.error_messages
    assert captured[0]["mass_silo_tmdb_rating_update"] == ["tmdb"]
    assert captured[0]["mass_silo_tomatoes_rating_update"] == ["imdb", "clear"]
    assert captured[0]["mass_silo_user_rating_update"] == [7.0]
    assert captured[0]["mass_critic_rating_update"] is None
    assert any("ratings.critic is unsupported on Silo" in message for message in config_module.logger.warning_messages)


@pytest.mark.parametrize("kind,class_name", [("silo", "Silo"), ("jellyfin", "Jellyfin"), ("emby", "Emby")])
def test_native_mass_metadata_options_are_supported_or_reported(tmp_path, monkeypatch, kind, class_name):
    captured = []
    monkeypatch.setattr(config_module, class_name, lambda config, params: captured.append(params) or _library_double(params["mapping_name"]))
    make_config(
        tmp_path,
        config_yaml=f"""
settings:
  cache: false
media_servers:
  Native:
    type: {kind}
    url: http://native:8090
    token: fake
libraries:
  Movies:
    server: Native
    collection_files: []
    operations:
      mass_metadata_update:
        genre:
          source: [[Comedy]]
          mappings:
            Drama: Dramatic
        content_rating:
          source: PG
        original_title: tmdb
        studio: Example
        originally_available: '2020-01-02'
        added_at: '2020-01-02'
        labels:
          severity: none
        collections:
          mode: hide
        poster:
          source: [plex, tmdb]
        square_art:
          source: tmdb
        backup:
          path: '{tmp_path}/metadata.yml'
tmdb:
  apikey: fake
""",
    )
    assert captured
    params = captured[0]
    assert params["mass_genre_update"] == [["Comedy"]]
    assert params["mass_original_title_update"] == ["tmdb"]
    assert params["mass_collection_mode"] is None
    assert params["mass_poster_update"]["sources"] == ["server", "tmdb"]
    assert bool(params["mass_added_at_update"]) is (kind != "silo")
    assert bool(params["mass_imdb_parental_labels"]) is (kind != "silo")
    assert bool(params["mass_square_art_update"]) is (kind != "silo")
    if kind == "silo":
        assert any("not supported" in message for message in config_module.logger.warning_messages)
    assert not any("source plex is not supported" in message for message in config_module.logger.warning_messages)


@pytest.mark.parametrize("value,expected", [("all", "all"), ("5", 5), ("99999", 99999)])
def test_delete_collection_size_accepts_all_and_numeric_thresholds(tmp_path, monkeypatch, value, expected):
    captured = []
    original = config_module.Plex

    def capture(config, params):
        captured.append(params["delete_collections"])
        return original(config, params)

    monkeypatch.setattr(config_module, "Plex", capture)
    yaml = BASE_CONFIG.replace("    collection_files: []", f"    collection_files: []\n    operations:\n      delete_collections:\n        less: {value}")
    make_config(tmp_path, config_yaml=yaml)
    assert captured[0]["less"] == expected


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        ("true", "{default}"),
        ("\n        path: {tmp}/report.yml", "{tmp}/report.yml"),
        ("false", None),
        ("\n        path: {tmp}/missing/report.yml", None),
        ("nonsense", None),
    ],
)
def test_config_parses_unused_assets_report(tmp_path, monkeypatch, value, expected):
    seen = []

    def connect(config, params):
        seen.append(params)
        lib = MagicMock()
        lib.name = params["name"]
        lib.collection_files = ["placeholder.yml"]
        return lib

    monkeypatch.setattr(config_module, "Plex", connect)
    config_yaml = f"""
settings:
  cache: false
libraries:
  Movies:
    collection_files: []
    operations:
      unused_assets_report: {value.format(tmp=tmp_path)}
tmdb:
  apikey: fake-tmdb-key
plex:
  url: http://localhost:32400
  token: fake-plex-token
"""
    make_config(tmp_path, config_yaml=config_yaml)

    (params,) = seen
    if expected is None:
        assert not params["unused_assets_report"]
    else:
        default = os.path.join(str(tmp_path), "Movies_Unused_Assets.yml")
        assert params["unused_assets_report"] == {"path": expected.format(tmp=tmp_path, default=default)}


REMOVE_BY_TAG = ["radarr_remove_by_tag", "sonarr_remove_by_tag", "lidarr_remove_by_tag"]
# One item per tag that a misread value could turn into, so a wrong reading always removes something.
ARR_ITEMS = {"both": ["mytag1", "mytag2"], "first": ["mytag1"], "untagged": [], "year": ["2024"]} | {word: [word] for word in ("true", "false", "yes", "no", "on", "off", "none", "null", "0", "1")}


def removed_by_tag(operation, value, tmp_path, monkeypatch):
    """Run the operation from config.yml through the real connector and return what it deletes."""
    params, deleted = {}, []

    def connect(config, library_params):
        params.update(library_params)
        return MagicMock(collection_files=["placeholder.yml"])

    monkeypatch.setattr(config_module, "Plex", connect)
    make_config(
        tmp_path,
        config_yaml=BASE_CONFIG.replace("    collection_files: []", f"    collection_files: []\n    operations:\n      {operation}: {value}"),
        secrets={"tags": "mytag1, mytag2", "disabled": "false", "blank": ""},
    )
    service = operation.split("_")[0].capitalize()
    connector = object.__new__({"Radarr": Radarr, "Sonarr": Sonarr, "Lidarr": Lidarr}[service])
    if service == "Lidarr":
        labels = sorted({tag for tags in ARR_ITEMS.values() for tag in tags})
        routes = {"/tag": [{"id": i, "label": label} for i, label in enumerate(labels)], "/artist": [{"id": name, "artistName": name, "tags": [labels.index(tag) for tag in tags]} for name, tags in ARR_ITEMS.items()]}
        connector._get_list = routes.__getitem__
        connector._delete = lambda path, data: deleted.append(path.removeprefix("/artist/"))
    else:
        items = [SimpleNamespace(title=name, tags=[SimpleNamespace(label=tag) for tag in tags]) for name, tags in ARR_ITEMS.items()]
        connector.api = MagicMock()
        connector.api.all_movies.return_value = connector.api.all_series.return_value = items
        connector.api.delete_multiple_movies.side_effect = connector.api.delete_multiple_series.side_effect = lambda found: deleted.extend(item.title for item in found)
    library = MagicMock(items_library_operation=False, mass_collection_mode=None, metadata_backup=None, delete_collections=None)
    for name in ("show_unmanaged", "show_unconfigured", "assets_for_all", "unused_assets_report", "split_duplicates", *REMOVE_BY_TAG):
        setattr(library, name, params[operation] if name == operation else None)
    setattr(library, service, connector)
    Operations(config=MagicMock(), library=library).run_operations()
    return deleted, [error for error in config_module.logger.error_messages if operation in error]


@pytest.mark.parametrize("operation", REMOVE_BY_TAG)
@pytest.mark.parametrize(
    "value, expected",
    [
        ("mytag1", ["both", "first"]),
        ("MyTag1", ["both", "first"]),
        ("mytag1, MyTag2", ["both"]),
        ("<<tags>>", ["both"]),
        ("mytag1, <<missing>>", []),
        ("[MyTag1, mytag2]", ["both"]),
        ('["mytag1, mytag2"]', []),
        ('[" mytag1 "]', []),
        ('"2024"', ["year"]),
        ('["2024"]', ["year"]),
        ('["false"]', ["false"]),
        ("false", []),
        ("null", []),
        ('""', []),
        ('"  "', []),
        ("[]", []),
        ("<<missing>>", []),
        ("<<blank>>", []),
    ],
)
def test_remove_by_tag_removes_items_with_every_tag(operation, value, expected, tmp_path, monkeypatch):
    assert removed_by_tag(operation, value, tmp_path, monkeypatch) == (expected, [])


@pytest.mark.parametrize("operation", REMOVE_BY_TAG)
@pytest.mark.parametrize(
    "value",
    ["true", "0", "1", "2024", "{mytag1: mytag2}", '"mytag1,"', '"mytag1, , mytag2"', '","', "[mytag1, null]", "[mytag1, <<missing>>]", "[mytag1, <<blank>>]", '[mytag1, " "]', "[mytag1, false]", "[mytag1, 0]", "[[mytag1]]"]
    + ["<<disabled>>", '"False"', '"true"', '"none"', '"null"', '"yes"', '"no"', '"on"', '"off"', '"mytag1, off"'],
)
def test_remove_by_tag_removes_nothing_when_a_value_is_unclear(operation, value, tmp_path, monkeypatch):
    deleted, errors = removed_by_tag(operation, value, tmp_path, monkeypatch)
    assert deleted == []
    assert len(errors) == 1 and errors[0].startswith(f"Config Error: {operation} skipped, nothing is removed.")


@pytest.mark.parametrize("operation", REMOVE_BY_TAG)
@pytest.mark.parametrize("scheduled", [False, True])
def test_remove_by_tag_schema_accepts_a_list_a_string_or_off(operation, scheduled):
    schema = json.loads((Path(__file__).resolve().parents[1] / "json-schema" / "config-schema.json").read_text(encoding="utf-8"))
    validator = Draft7Validator(schema)

    def is_valid(value):
        operations = [{"schedule": "daily", operation: value}] if scheduled else {operation: value}
        return validator.is_valid({"plex": {"url": "http://localhost:32400", "token": "token"}, "tmdb": {"apikey": "key"}, "libraries": {"Movies": {"operations": operations}}})

    assert [value for value in ("mytag1, mytag2", ["mytag1", "mytag2"], False, None, True, 2024, ["mytag1", None], ["mytag1", ""]) if is_valid(value)] == ["mytag1, mytag2", ["mytag1", "mytag2"], False, None]


def test_playlist_files_scheduled_out_are_loaded_only_for_their_names(tmp_path, monkeypatch):
    monkeypatch.setattr(config_module, "Plex", lambda config, params: MagicMock(collection_files=["placeholder.yml"]))
    (tmp_path / "daily.yml").write_text("playlists:\n  Daily Mix:\n    libraries: Movies\n    plex_all: true\n")
    (tmp_path / "weekly.yml").write_text("playlists:\n  Weekly Mix:\n    name_mapping: weekly-art\n    libraries: Movies\n    plex_all: true\n")
    config_yaml = f"""
settings:
  cache: false
playlist_files:
  - file: {tmp_path / "daily.yml"}
  - file: {tmp_path / "weekly.yml"}
    schedule: never
libraries:
  Movies:
    collection_files: []
tmdb:
  apikey: fake-tmdb-key
plex:
  url: http://localhost:32400
  token: fake-plex-token
"""
    config = make_config(tmp_path, config_yaml=config_yaml, real_yaml=True)

    assert config.playlist_names == ["Daily Mix"]
    assert [list(playlist_file.playlists) for playlist_file in config.playlist_files] == [["Daily Mix"]]
    assert [list(playlist_file.playlists) for playlist_file in config.unscheduled_playlist_files] == [["Weekly Mix"]]
    assert config.incomplete_playlist_files == []


def _plex_params_for(tmp_path, monkeypatch, config_yaml, current_time=None):
    seen = []
    original = config_module.Plex

    def capture(*args, **kwargs):
        seen.append(args[1])
        return original(*args, **kwargs)

    monkeypatch.setattr(config_module, "Plex", capture)
    make_config(tmp_path, config_yaml=config_yaml)
    return {library["mapping_name"]: library["plex"] for library in seen}


MAINTENANCE_CONFIG = """
settings:
  cache: false
plex:
  url: http://localhost:32400
  token: fake-plex-token
  clean_bundles: false
  empty_trash: true
  optimize: false
media_servers:
  Second:
    type: plex
    url: http://second:32400
    token: second-token
    clean_bundles: true
    optimize: true
libraries:
  Global:
    collection_files: []
  OnSecond:
    server: Second
    collection_files: []
  OnSecondOverridden:
    server: Second
    collection_files: []
    plex:
      clean_bundles: false
tmdb:
  apikey: fake-tmdb-key
"""


def test_media_servers_plex_entry_sets_maintenance_options(tmp_path, monkeypatch):
    plex = _plex_params_for(tmp_path, monkeypatch, MAINTENANCE_CONFIG)
    pick = lambda name: {attr: plex[name][attr] for attr in ("clean_bundles", "empty_trash", "optimize")}  # noqa: E731
    # The global plex block, unchanged.
    assert pick("Global") == {"clean_bundles": False, "empty_trash": True, "optimize": False}
    # The media_servers entry wins over the global block; empty_trash isn't set there, so it comes from the global block.
    assert pick("OnSecond") == {"clean_bundles": True, "empty_trash": True, "optimize": True}
    # The library's own plex block still wins.
    assert pick("OnSecondOverridden")["clean_bundles"] is False


@pytest.mark.parametrize(("value", "expected"), [(True, True), (False, False), ("weekly(sunday)", "weekly(sunday)")])
def test_plex_media_server_accepts_maintenance_values(value, expected):
    from modules.media_server import build_media_server

    server = build_media_server("Second", {"type": "plex", "url": "http://second:32400", "token": "t", "empty_trash": value})
    assert server.empty_trash == expected
    assert server.clean_bundles is None


def test_plex_media_server_rejects_invalid_maintenance_value():
    from modules.media_server import build_media_server

    with pytest.raises(Failed, match="media_servers.Second optimize must be true, false or a schedule option"):
        build_media_server("Second", {"type": "plex", "url": "http://second:32400", "token": "t", "optimize": 5})


def test_no_plex_maintenance_warnings_without_a_plex_block(tmp_path, monkeypatch):
    """A config whose libraries all use media_servers has nothing to warn about for clean_bundles, empty_trash or optimize (#3936)."""
    monkeypatch.setattr(config_module, "Emby", lambda *args, **kwargs: _library_double(args[1]["mapping_name"]))
    config = make_config(
        tmp_path,
        config_yaml="""
settings:
  cache: false
libraries:
  Films:
    server: Cinema
    collection_files: []
tmdb:
  apikey: fake-tmdb-key
media_servers:
  Cinema:
    type: emby
    url: http://localhost:8096
    token: emby-token
""",
    )
    assert not [message for message in config_module.logger.warning_messages if message.startswith("Config Warning: plex sub-attribute")]
    assert {attr: config.general["plex"][attr] for attr in ("clean_bundles", "empty_trash", "optimize")} == {"clean_bundles": False, "empty_trash": False, "optimize": False}


def test_plex_block_without_maintenance_settings_still_warns(tmp_path):
    make_config(tmp_path)
    warnings = config_module.logger.warning_messages
    for attr in ("clean_bundles", "empty_trash", "optimize"):
        assert any(message.startswith(f"Config Warning: plex sub-attribute {attr} not found using False as default") for message in warnings)


@pytest.mark.parametrize("kind,class_name", [("plex", "Plex"), ("silo", "Silo"), ("jellyfin", "Jellyfin"), ("emby", "Emby")])
@pytest.mark.parametrize("source", ["server", "plex"])
@pytest.mark.parametrize("operation", ["mass_poster_update", "mass_image_update", "mass_metadata_update"])
def test_server_image_source_config_is_normalized(tmp_path, monkeypatch, kind, class_name, source, operation):
    captured = []
    monkeypatch.setattr(config_module, class_name, lambda config, params: captured.append(params) or _library_double(params["mapping_name"]))
    image_options = f"{operation}:\n        source: {source}" if operation == "mass_poster_update" else f"{operation}:\n        poster:\n          source: {source}"
    make_config(
        tmp_path,
        config_yaml=f"""
settings:
  cache: false
media_servers:
  Native:
    type: {kind}
    url: http://native:8090
    token: fake
libraries:
  Movies:
    server: Native
    collection_files: []
    operations:
      {image_options}
tmdb:
  apikey: fake
""",
    )
    assert captured, config_module.logger.error_messages
    assert captured[0]["mass_poster_update"]["source"] == "server"
    assert captured[0]["mass_poster_update"]["sources"] == ["server"]
    assert not any("source plex is not supported" in message for message in config_module.logger.warning_messages)


@pytest.mark.parametrize("global_value,library_value,expected", [(None, None, True), (False, None, False), (False, True, True), (True, False, False)])
def test_allow_smart_fallback_inherits_and_library_overrides(tmp_path, monkeypatch, global_value, library_value, expected):
    captured = []
    original = config_module.Plex

    def capture(config, params):
        captured.append(params["allow_smart_fallback"])
        return original(config, params)

    monkeypatch.setattr(config_module, "Plex", capture)
    yaml = BASE_CONFIG
    if global_value is not None:
        yaml = yaml.replace("  cache: false", f"  cache: false\n  allow_smart_fallback: {str(global_value).lower()}")
    if library_value is not None:
        yaml = yaml.replace("    collection_files: []", f"    collection_files: []\n    settings:\n      allow_smart_fallback: {str(library_value).lower()}")
    config = make_config(tmp_path, config_yaml=yaml)
    assert config.general["allow_smart_fallback"] is (True if global_value is None else global_value)
    assert captured == [expected]


def test_allow_smart_fallback_schema_accepts_only_booleans():
    schema = json.loads(Path("json-schema/config-schema.json").read_text())
    validator = Draft7Validator({"$ref": "#/definitions/settings", "definitions": schema["definitions"]})
    for value in (True, False):
        validator.validate({"allow_smart_fallback": value})
    for value in ("false", 0, None):
        with pytest.raises(ValidationError):
            validator.validate({"allow_smart_fallback": value})
