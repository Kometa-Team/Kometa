"""Factories and small fakes for isolated builder, Plex and Requests method tests.

These bypass initialization intentionally. Constructor and lifecycle tests should
instantiate the real class instead.
"""

import gzip
from pathlib import Path
from types import SimpleNamespace
from typing import cast
from unittest.mock import MagicMock
from xml.etree.ElementTree import Element, SubElement  # nosec B405

from plexapi.exceptions import NotFound

from modules.builder import CollectionBuilder
from modules.imdb import IMDb
from modules.media_server import PlexMediaServer
from modules.meta import DataFile
from modules.plex import Plex
from modules.request import Requests
from tests.conftest import FakeLogger


def make_builder(**attrs) -> CollectionBuilder:
    """Create a minimal CollectionBuilder with ``__new__``."""
    builder = CollectionBuilder.__new__(CollectionBuilder)
    defaults = {
        "Type": "Collection",
        "builder_level": "movie",
        "playlist": False,
        "music_playlist": False,
        "music_playlist_smart": False,
        "smart_filter_result_type": None,
        "libraries": [],
        "ignore_imdb_ids": [],
        "ignore_ids": [],
        "missing_movies": [],
        "missing_parts": [],
        "missing_shows": [],
        "do_missing": True,
        "filters": [],
        "details": {"show_filtered": False, "show_unfiltered": False, "only_filter_missing": False},
        "filtered_keys": {},
        "found_items": [],
        "found_item_keys": set(),
        "do_report": False,
        "obj": None,
        "name": "Test Collection",
        "builders": [],
        "items": [],
        "unchanged_obj": None,
        "_remove_item_map": {},
        "mdb_list_arr_ids": None,
        "item_details": {},
        "asset_directory": None,
        "collection_asset_directory": None,
        "collection_assets_configured": False,
        "overlay": False,
        "radarr_details": {"add_existing": False, "upgrade_existing": False, "monitor_existing": False},
        "sonarr_details": {"add_existing": False, "upgrade_existing": False, "monitor_existing": False},
        "run_again_movies": [],
        "run_again_shows": [],
        "notification_additions": [],
        "notification_removals": [],
        "added_to_radarr": [],
        "added_to_sonarr": [],
        "collection_poster": None,
        "collection_background": None,
        "deleted": False,
        "created": True,
        "smart_label_collection": False,
        "check_filters": lambda item, display: True,
        "value_filters": [],
    }
    defaults.update(attrs)
    for key, value in defaults.items():
        setattr(builder, key, value)
    return builder


def make_plex(**attrs) -> Plex:
    """Create a minimal Plex instance with ``Plex.__new__``.

    Defaults provide enough for basic method calls.  Override any
    attribute via keyword arguments.

    Sets ``Plex.logger`` and ``plex_module.logger`` to FakeLogger.
    """
    import modules.plex as plex_module

    plex = Plex.__new__(Plex)

    # Required by Library base class
    plex.name = attrs.pop("name", "Test Library")
    plex.is_movie = attrs.pop("is_movie", True)
    plex.is_show = attrs.pop("is_show", False)
    plex.type = attrs.pop("type", "Movie")
    plex.cached_items = attrs.pop("cached_items", {})
    plex.filter_attr_cache = attrs.pop("filter_attr_cache", {})
    plex.collection_names = attrs.pop("collection_names", [])
    plex.collection_files = attrs.pop("collection_files", [])
    plex.stats = attrs.pop("stats", {"deleted": 0})
    plex.config = attrs.pop("config", SimpleNamespace(notify=MagicMock(), notify_delete=MagicMock()))

    # Required by Plex class
    plex.collection_asset_directory = attrs.pop("collection_asset_directory", [])
    plex.plex = attrs.pop("plex", None)
    plex.url = attrs.pop("url", "http://localhost:32400")
    plex.token = attrs.pop("token", "fake-token")
    plex.PlexServer = attrs.pop("PlexServer", MagicMock())
    plex.Plex = attrs.pop("Plex", MagicMock())
    plex.session = attrs.pop("session", MagicMock())
    plex.timeout = attrs.pop("timeout", 30)
    plex._language_choice_cache = attrs.pop("_language_choice_cache", {})
    if "server" in attrs:
        plex.server = attrs.pop("server")
    else:
        plex.server = PlexMediaServer.from_config({"url": plex.url, "token": plex.token, "timeout": plex.timeout})

    # Apply any remaining overrides
    for key, value in attrs.items():
        setattr(plex, key, value)

    plex_module.logger = FakeLogger()
    return plex


def make_plex_item(
    rating_key: int = 1,
    title: str = "Test Item",
    year: int = 2023,
    **extras,
) -> MagicMock:
    """Return a MagicMock that looks like a Plex video object."""
    item = MagicMock()
    item.ratingKey = rating_key
    item.title = title
    item.year = year
    item.type = extras.pop("type", "movie")
    for key, value in extras.items():
        setattr(item, key, value)
    return item


class FakePlexMetadata:
    """Serves show and artist metadata to real PlexAPI items and records the rating key of every request."""

    _baseurl = "http://localhost:32400"
    _token = None

    def __init__(self, parents):
        self.parents = parents
        self.requests = []

    def url(self, key, includeToken=None):
        return f"{self._baseurl}{key}"

    def query(self, key, **kwargs):
        rating_key = int(key.split("?")[0].rsplit("/", 1)[1])
        self.requests.append(rating_key)
        if rating_key not in self.parents:
            raise NotFound(f"(404) not_found; {key}")
        attributes = dict(self.parents[rating_key])
        locations = attributes.pop("locations", [])
        container = Element("MediaContainer")
        parent = SubElement(container, "Directory", {"ratingKey": str(rating_key), "key": f"/library/metadata/{rating_key}/children", "type": "show", **attributes})
        for location in locations:
            SubElement(parent, "Location", path=location)
        return container

    def item(self, item_class, rating_key, parent_key, **attributes):
        """Build an episode, season or album as a library listing returns it."""
        level = "grandparent" if item_class.TYPE == "episode" else "parent"
        data = {"ratingKey": str(rating_key), "key": f"/library/metadata/{rating_key}", "type": item_class.TYPE, "title": "Child", f"{level}Key": f"/library/metadata/{parent_key}", f"{level}RatingKey": str(parent_key), f"{level}Title": "Parent"}
        item = item_class(self, Element(item_class.TAG, {**data, **attributes}))
        item._autoReload = False
        return item


class FakeImageResponse:
    """Minimal image HTTP response for get_image() tests."""

    def __init__(self, status_code=200, content_type="image/png", content=b"fake-png-bytes"):
        self.status_code = status_code
        self.headers = {"Content-Type": content_type}
        self.content = content


def make_requests() -> Requests:
    """Bare Requests instance without hitting the network or cloudscraper."""
    return Requests.__new__(Requests)


def make_image_requests():
    """Bare Requests instance with just the attributes get_image() touches, plus its get()/head() cast to MagicMock for mock-attribute access."""
    req = make_requests()
    req._image_url_cache = {}
    req.image_content_types = ["image/png", "image/jpeg", "image/webp"]
    req.get = MagicMock()
    req.head = MagicMock()
    return req, cast(MagicMock, req.get), cast(MagicMock, req.head)


def make_offline_imdb(tmp_path, failing=()):
    """Return a real IMDb whose service is down, its dataset downloads, and the datasets that fail.

    Only the network is faked. Remove a name from the returned ``failing`` set to let
    that dataset download work again.
    """
    datasets = {
        "episode": [
            "tconst\tparentTconst\tseasonNumber\tepisodeNumber",
            "tt0000011\ttt0096697\t5\t12",
            "tt0000012\ttt0096697\t5\t13",
            "tt0000021\ttt0944947\t1\t1",
            "tt0000031\ttt9999999\t1\t1",
        ],
        "ratings": [
            "tconst\taverageRating\tnumVotes",
            "tt0000011\t8.1\t100",
            "tt0000021\t9.0\t200",
            "tt0000031\t3.0\t300",
        ],
    }
    failing = set(failing)
    downloads = []

    def get_stream(url, location, info="Item"):
        name = url.rsplit("/", 1)[1].split(".")[1]
        downloads.append(name)
        if name in failing:
            Path(location).write_bytes(b"partial")
            raise OSError("network")
        Path(location).write_bytes(gzip.compress("\n".join(datasets[name]).encode("utf-8") + b"\n"))

    requests = MagicMock()
    requests.get.side_effect = OSError("service down")
    requests.get_stream.side_effect = get_stream
    return IMDb(requests=requests, cache=None, default_dir=str(tmp_path)), downloads, failing


def make_library_builder(monkeypatch, data, config=None, path="config/Movies.yml", template=None, is_show=False):
    """Build a real CollectionBuilder for *data* against a mocked library."""
    library = MagicMock()
    library.is_movie, library.is_show, library.is_music = not is_show, is_show, False
    library.type = "Show" if is_show else "Movie"
    library.mass_collection_mode = None
    library.minimum_items = 1
    library.collection_order = "release"
    library.sync_mode = "sync"
    library.default_collection_order = None
    library.split.side_effect = lambda key: (key, "", key)
    if config is None:
        config = MagicMock()
        config.no_report = True
        config.no_missing = True
        config.deprecated_builder_warnings = set()
    monkeypatch.setattr(CollectionBuilder, "build_filter", lambda *args, **kwargs: (1, "Search", "?genre=1"))
    metadata = MagicMock()
    metadata.path = path
    metadata.apply_template.return_value = template or {}
    return CollectionBuilder(config, metadata, "Picks", data, library=library)


def make_title_test_library(items):
    """Return a MagicMock library that only exercises remove_title_parentheses inside
    run_operations() - every other items_library_operation feature is stubbed off,
    since a bare MagicMock returns truthy MagicMocks for anything not set explicitly
    and would otherwise fire unrelated code paths (Radarr/Sonarr, mass rating/genre
    updates, IMDb parental labels, delete_collections, etc.)."""
    library = MagicMock()
    items_by_key = {item.ratingKey: item for item in items}

    library.items_library_operation = True
    library.remove_title_parentheses = True
    library.is_movie = True
    library.is_show = False
    library.plex_bulk_edit_batch_size = None
    library.Radarr = None
    library.Sonarr = None
    library.delete_collections = None
    library.mass_collection_mode = None
    # These three are checked with "is not None", not truthiness, so False won't skip them.
    library.mass_episode_audience_rating_update = None
    library.mass_episode_critic_rating_update = None
    library.mass_episode_user_rating_update = None

    for flag in [
        "split_duplicates",
        "sync_watchlist_to_serializd",
        "update_blank_track_titles",
        "assets_for_all",
        "respect_ignore_ids",
        "mass_imdb_parental_labels",
        "mass_audience_rating_update",
        "mass_critic_rating_update",
        "mass_user_rating_update",
        "radarr_add_all_existing",
        "sonarr_add_all_existing",
        "mass_genre_update",
        "genre_mapper",
        "mass_content_rating_update",
        "content_rating_mapper",
        "mass_original_title_update",
        "mass_studio_update",
        "mass_poster_update",
        "mass_background_update",
        "mass_logo_update",
        "mass_square_art_update",
        "mass_originally_available_update",
        "mass_added_at_update",
        "radarr_remove_by_tag",
        "sonarr_remove_by_tag",
        "show_unmanaged",
        "show_unconfigured",
        "metadata_backup",
        "unused_assets_report",
        "label_operations",
    ]:
        setattr(library, flag, False)

    library.get_all.return_value = items
    library.reload.side_effect = lambda item, **_: item
    library.item_has_ignore_label.return_value = False
    library.collection_belongs_to_other_libraries.return_value = False
    library.get_ids.return_value = (None, None, None)
    library.load_list_from_cache.side_effect = lambda keys: [items_by_key[k] for k in keys]
    return library


def make_mass_edit_library(items, **mass_update_overrides):
    """Return a MagicMock library exercising only the mass_*_update branches of
    run_operations() - everything else stubbed off, same convention as
    make_title_test_library(). mass_*_update options are set to literal values
    (e.g. "7.5") rather than provider names ("tmdb") so no TMDb/IMDb/etc. mocking
    is needed - operations.py falls through to using the option itself as the
    value when it doesn't match a known provider keyword."""
    library = MagicMock()
    library.collection_belongs_to_other_libraries.return_value = False
    items_by_key = {item.ratingKey: item for item in items}

    library.items_library_operation = True
    library.remove_title_parentheses = False
    library.is_movie = True
    library.is_show = False
    library.plex_bulk_edit_batch_size = None
    library.Radarr = None
    library.Sonarr = None
    library.delete_collections = None
    library.mass_collection_mode = None
    library.mass_episode_audience_rating_update = None
    library.mass_episode_critic_rating_update = None
    library.mass_episode_user_rating_update = None

    for flag in [
        "split_duplicates",
        "sync_watchlist_to_serializd",
        "update_blank_track_titles",
        "assets_for_all",
        "respect_ignore_ids",
        "mass_imdb_parental_labels",
        "mass_audience_rating_update",
        "mass_critic_rating_update",
        "mass_user_rating_update",
        "radarr_add_all_existing",
        "sonarr_add_all_existing",
        "mass_genre_update",
        "genre_mapper",
        "mass_content_rating_update",
        "content_rating_mapper",
        "mass_original_title_update",
        "mass_studio_update",
        "mass_poster_update",
        "mass_background_update",
        "mass_logo_update",
        "mass_square_art_update",
        "mass_originally_available_update",
        "mass_added_at_update",
        "radarr_remove_by_tag",
        "sonarr_remove_by_tag",
        "show_unmanaged",
        "show_unconfigured",
        "metadata_backup",
        "unused_assets_report",
        "label_operations",
    ]:
        setattr(library, flag, False)

    for key, value in mass_update_overrides.items():
        setattr(library, key, value)

    library.get_all.return_value = items
    library.reload.side_effect = lambda item, **_: item
    library.item_has_ignore_label.return_value = False
    library.get_ids.return_value = (None, None, None)
    library.load_list_from_cache.side_effect = lambda keys: [items_by_key[k] for k in keys if k in items_by_key]
    library._group_items_by_type.side_effect = lambda items_: [items_]
    return library


def make_datafile(**attrs) -> DataFile:
    """Create a minimal DataFile via ``DataFile.__new__``.

    Also patches ``modules.meta.logger`` to a ``FakeLogger`` - meta.py captures
    ``logger = util.logger`` at import time, so the autouse ``patch_util_logger``
    fixture (which only patches ``modules.util.logger``) doesn't reach it.
    """
    import modules.meta as meta_module

    meta_module.logger = FakeLogger()
    df = DataFile.__new__(DataFile)
    defaults = {
        "config": MagicMock(),
        "library": None,
        "type": "File",
        "path": "/config/collections/test.yml",
        "temp_vars": {},
        "language": "en",
        "asset_directory": None,
        "data_type": "Collection",
        "templates": {},
    }
    defaults.update(attrs)
    for key, value in defaults.items():
        setattr(df, key, value)
    return df
