"""Disabling fallback skips before any collection lookup or mutation."""

from copy import deepcopy
from unittest.mock import MagicMock

import pytest

import modules.builder as builder_module
from modules.builder import CollectionBuilder
from modules.media_server import PlexMediaServer
from modules.mediabrowser import EmbyMediaServer, JellyfinMediaServer
from modules.silo import SiloMediaServer
from modules.util import NonExisting
from tests.conftest import FakeLogger


@pytest.fixture(params=[JellyfinMediaServer, EmbyMediaServer, SiloMediaServer])
def library(request, monkeypatch):
    monkeypatch.setattr(builder_module, "logger", FakeLogger())
    lib = MagicMock()
    lib.server = request.param(url="http://server", token="token")
    lib.name, lib.type = "Movies", "Movie"
    lib.allow_smart_fallback = False
    lib.is_movie, lib.is_show, lib.is_music = True, False, False
    lib.can_use_native_filter.return_value = False
    lib.collection_order_options = {"title.asc": "SortName"}
    return lib


@pytest.mark.parametrize("method", ["smart_filter", "smart_label"])
@pytest.mark.parametrize("templated", [False, True])
def test_disabled_fallback_skips_without_touching_collection(library, method, templated):
    definition = {method: {"all": {"title": "Example"}} if method == "smart_filter" else "title.asc", "delete_not_scheduled": True}
    original = deepcopy(definition)
    metadata = MagicMock()
    metadata.apply_template.return_value = definition
    data = {"template": {"name": "test"}} if templated else definition
    with pytest.raises(NonExisting, match="Warning: Skipping collection Picks in Movies:.*allow_smart_fallback is false"):
        CollectionBuilder(MagicMock(), metadata, "Picks", data, library=library)
    assert definition == original
    library.get_collection.assert_not_called()
    library.validate_collection_search.assert_not_called()
    library.create_collection.assert_not_called()
    library.delete.assert_not_called()


def test_enabled_fallback_retains_conversion(library):
    library.allow_smart_fallback = True
    definition = {"all": {"title": "Example"}, "sort_by": "title.asc"}
    data, methods = {"smart_filter": definition}, {"smart_filter": "smart_filter"}
    CollectionBuilder._adapt_local_smart_filter(library, data, methods)
    assert "smart_filter" not in data
    assert data["library_search"] == {"local_collection_search": definition}


def test_native_silo_smart_filter_is_allowed(library):
    if library.server.type_name != "silo":
        return
    library.can_use_native_filter.return_value = True
    data = {"smart_filter": {"all": {"title": "Example"}}}
    original = deepcopy(data)
    CollectionBuilder._adapt_local_smart_filter(library, data, {"smart_filter": "smart_filter"})
    assert data == original
    library.validate_collection_search.assert_not_called()


def test_plex_native_smart_features_are_unaffected(library):
    library.server = PlexMediaServer(url="http://plex", token="token")
    data = {"smart_filter": {"all": {"title": "Example"}}, "smart_label": "title.asc"}
    original = deepcopy(data)
    methods = {key: key for key in data}
    CollectionBuilder._adapt_local_smart_filter(library, data, methods)
    CollectionBuilder._adapt_list_smart_label(library, data, methods)
    assert data == original


def test_explicit_library_search_is_unaffected(library):
    data = {"library_search": {"all": {"title": "Example"}}}
    original = deepcopy(data)
    CollectionBuilder._adapt_local_smart_filter(library, data, {"library_search": "library_search"})
    assert data == original
