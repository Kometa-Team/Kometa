"""Native watchlist dispatch, ordering, and unsupported servers."""

from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

import modules.builder as builder_module
import modules.plex as plex_module
from modules.builder import CollectionBuilder, custom_sort_builders, is_library_method
from modules.mediabrowser import MediaBrowser
from modules.plex import Plex
from modules.silo import SiloClient
from modules.util import Failed
from tests.conftest import FakeLogger
from tests.factories import make_library_builder
from tests.server_fakes import silo_library as _library
from tests.server_fakes import silo_server as _server


@pytest.mark.parametrize("sort", ["title.asc", "release.desc", "critic_rating.desc", "added.asc"])
def test_watchlist_builder_registered_and_dispatched(monkeypatch, sort):
    monkeypatch.setattr(builder_module, "logger", FakeLogger())
    builder = make_library_builder(monkeypatch, {"server_watchlist": sort, "collection_order": "custom"})
    assert builder.builders == [("server_watchlist", sort)]
    assert is_library_method("server_watchlist")
    assert "server_watchlist" in custom_sort_builders


def test_invalid_sort_preserves_watchlist_default(monkeypatch):
    logger = FakeLogger()
    monkeypatch.setattr(builder_module, "logger", logger)
    builder = CollectionBuilder.__new__(CollectionBuilder)
    builder.Type, builder.builders = "Collection", []
    builder._plex("server_watchlist", "invalid")
    assert builder.builders == [("server_watchlist", "added.asc")]
    assert logger.warning_messages


@pytest.mark.parametrize("method", ["plex_watchlist", "server_watchlist"])
@pytest.mark.parametrize("playlist", [False, True])
def test_plex_watchlist_preserves_account_resolution(monkeypatch, method, playlist):
    monkeypatch.setattr(plex_module, "logger", FakeLogger())
    library = Plex.__new__(Plex)
    library.get_watchlist = MagicMock(return_value=[(123, "tmdb"), (456, "tvdb")])
    assert library.get_rating_keys(method, "title.asc", is_playlist=playlist) == [(123, "tmdb"), (456, "tvdb")]
    library.get_watchlist.assert_called_once_with(sort="title.asc", is_playlist=playlist)


@pytest.mark.parametrize("kind", ["Jellyfin", "Emby"])
def test_mediabrowser_watchlist_explicitly_unsupported(kind):
    library = MediaBrowser.__new__(MediaBrowser)
    library.server = SimpleNamespace(type_name=kind.lower(), type_label=kind)
    with pytest.raises(Failed, match=f"{kind} Error: server_watchlist is unsupported"):
        library.get_rating_keys("server_watchlist", "title.asc")


@pytest.mark.parametrize("is_show", [False, True])
@pytest.mark.parametrize("sort,field,order", [("title.asc", "title", "asc"), ("release.desc", "release_date", "desc"), ("critic_rating.desc", "rating_rt_critic", "desc")])
def test_silo_native_watchlist_query_and_order(is_show, sort, field, order):
    client = SiloClient(_server())
    library = _library(client, is_movie=not is_show, is_show=is_show)
    library._country_names = lambda: {}
    client.query = MagicMock(return_value=[{"content_id": "second", "title": "B"}, {"content_id": "first", "title": "A"}])
    assert library.get_rating_keys("server_watchlist", sort) == [("second", "ratingKey"), ("first", "ratingKey")]
    library_id, query = client.query.call_args.args
    assert library_id == library.library_id
    assert query["library_ids"] == [library.library_id]
    assert query["media_scope"] == ("series" if is_show else "movie")
    assert query["groups"] == [{"match": "any", "rules": [{"field": "in_watchlist", "op": "is", "value": True}]}]
    assert query["sort"] == {"field": field, "order": order}
    assert library.get_rating_keys("server_watchlist", sort, target_keys={"first"}) == [("first", "ratingKey")]
    client.query.return_value = []
    assert library.get_rating_keys("server_watchlist", sort) == []


@pytest.mark.parametrize("sort", ["added.asc", "added.desc"])
def test_silo_does_not_substitute_library_added_date(sort):
    library = _library(SiloClient(_server()))
    with pytest.raises(Failed, match="watchlist-added dates are unavailable"):
        library.get_rating_keys("server_watchlist", sort)
