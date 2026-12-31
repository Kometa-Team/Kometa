"""Build a ConfigFile without network access, for tests/test_config.py and the server validation tests."""

from datetime import datetime
from unittest.mock import MagicMock

import pytest

import modules.builder  # noqa: F401
import modules.config as config_module
from modules.config import ConfigFile
from tests.conftest import FakeLogger, FakeRequests, InMemoryYAMLRequests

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
