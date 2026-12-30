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
