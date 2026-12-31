"""Playlist user sharing belongs to Plex; native playlists keep their configured user."""

from types import SimpleNamespace
from unittest.mock import MagicMock, PropertyMock

import pytest

from modules.builder import CollectionBuilder
from modules.media_server import PlexMediaServer
from modules.mediabrowser import MediaBrowserItem
from tests.conftest import FakeLogger
from tests.factories import make_builder
from tests.server_fakes import browser_library, browser_server


@pytest.fixture(params=["emby", "jellyfin"])
def native_library(request):
    library = browser_library(MagicMock(), kind=request.param)
    library.users = []
    assert not hasattr(library, "account")
    return library


@pytest.fixture
def logger(monkeypatch):
    logger = FakeLogger()
    monkeypatch.setattr("modules.builder.logger", logger)
    return logger


@pytest.mark.parametrize(
    "sync_to_users,exclude_users",
    [("all", None), ("Guest", None), (["Guest"], None), (None, "Owner"), (None, ["Owner"]), ("all", "Owner")],
)
def test_native_playlists_ignore_plex_user_settings(native_library, logger, sync_to_users, exclude_users):
    builder = make_builder(playlist=True, library=native_library, sync_to_users=sync_to_users, exclude_users=exclude_users, valid_users=[])

    builder._resolve_playlist_users()
    builder.obj = SimpleNamespace(title="Native Queue")  # Native playlists have no Plex copyToUser method.
    builder.sync_playlist()
    builder.exclude_admin_from_playlist()

    assert builder.valid_users == []
    assert builder.exclude_users == []
    assert builder.sync_to_users is None
    assert len(logger.warning_messages) == 1
    assert "sync_to_users" in logger.warning_messages[0]
    assert "exclude_users" in logger.warning_messages[0]
    assert native_library.server.type_label in logger.warning_messages[0]
    native_library.client.assert_not_called()
    assert native_library.client.mock_calls == []


@pytest.mark.parametrize("sync_to_users,exclude_users", [(None, None), (False, False), ("", ""), ([], [])])
def test_native_playlist_without_user_options_has_no_warning(native_library, logger, sync_to_users, exclude_users):
    builder = make_builder(playlist=True, library=native_library, sync_to_users=sync_to_users, exclude_users=exclude_users, valid_users=[])
    builder._resolve_playlist_users()
    assert builder.valid_users == []
    assert builder.exclude_users == []
    assert logger.warning_messages == []
    assert native_library.client.mock_calls == []


@pytest.mark.parametrize("kind", ["emby", "jellyfin"])
@pytest.mark.parametrize(
    "source,options",
    [(source, options) for source in ["global", "playlist"] for options in [{"sync_to_users": "all"}, {"exclude_users": "Owner"}, {"sync_to_users": ["Guest"], "exclude_users": ["Owner"]}]]
    + [("override_global", {"sync_to_users": None, "exclude_users": None})],
)
def test_native_playlist_constructor_handles_inherited_and_explicit_options(kind, source, options, logger):
    library = MagicMock()
    library.server = browser_server(kind)
    library.name = "Native Movies"
    library.type = "Movie"
    library.is_movie, library.is_show, library.is_music = True, False, False
    library.mass_collection_mode = None
    library.minimum_items = 1
    library.default_collection_order = None
    library.collection_order = "release"
    library.sync_mode = "sync"
    library.split.side_effect = lambda key: (key, "", key)
    library.get_playlist.return_value = None
    type(library).account = PropertyMock(side_effect=AssertionError("Plex account lookup on a native server"))
    type(library).users = PropertyMock(side_effect=AssertionError("Plex user lookup on a native server"))
    config = MagicMock()
    config.no_report = config.no_missing = True
    config.general = {"playlist_sync_to_users": None, "playlist_exclude_users": None}
    config.library_map = {library.name: library}
    config.TextFile.validate_text.side_effect = lambda value: value
    data = {"libraries": library.name, "text": "tmdb:123"}
    if source == "global":
        config.general.update({f"playlist_{key}": value for key, value in options.items()})
    else:
        data.update(options)
        if source == "override_global":
            config.general = {"playlist_sync_to_users": "all", "playlist_exclude_users": ["Owner"]}

    builder = CollectionBuilder(config, MagicMock(), "Native Queue", data)

    assert builder.playlist is True
    assert builder.library is library
    assert builder.valid_users == []
    assert builder.exclude_users == []
    assert builder.sync_to_users is None
    assert builder.builders  # Definition validation continues beyond user resolution.
    assert len(logger.warning_messages) == (0 if source == "override_global" else 1)


def test_native_playlist_still_creates_and_adds_items_for_configured_user(native_library, logger):
    first = MediaBrowserItem({"Id": "movie-1", "Name": "First Movie", "Type": "Movie"}, native_library)
    second = MediaBrowserItem({"Id": "movie-2", "Name": "Second Movie", "Type": "Movie"}, native_library)
    native_library.get_collection_name_and_items = MagicMock(return_value=("Native Queue", []))
    native_library.client.create_playlist.return_value = {"Id": "playlist-1"}
    native_library.client.get_item.return_value = {"Id": "playlist-1", "Name": "Native Queue", "Type": "Playlist"}
    builder = make_builder(
        playlist=True,
        library=native_library,
        name="Native Queue",
        sync_to_users="all",
        exclude_users="Owner",
        valid_users=[],
        found_items=[first],
        limit=0,
        beginning_count=0,
        details={"changes_webhooks": None},
    )
    builder._resolve_playlist_users()

    assert builder.add_to_collection() == (1, 0)
    native_library.client.create_playlist.assert_called_once_with("Native Queue", ["movie-1"])
    assert builder.obj.title == "Native Queue"
    builder.sync_playlist()
    builder.exclude_admin_from_playlist()

    native_library.get_collection_name_and_items.return_value = ("Native Queue", [first])
    builder.found_items = [first, second]
    assert builder.add_to_collection() == (1, 1)
    native_library.client.add_playlist_items.assert_called_once_with("playlist-1", ["movie-2"])
    builder.sync_playlist()
    builder.exclude_admin_from_playlist()
    native_library.client.delete_item.assert_not_called()
    assert builder.valid_users == []
    assert builder.exclude_users == []


def test_plex_still_copies_to_users_and_honors_owner_exclusion(logger):
    owner_playlist = MagicMock()
    copied_playlist = owner_playlist.copyToUser.return_value
    library = SimpleNamespace(
        server=PlexMediaServer(url="http://plex:32400", token="token"),
        users=["Guest"],
        account=SimpleNamespace(username="Owner"),
        delete_user_playlist=MagicMock(),
        delete=MagicMock(),
    )
    builder = make_builder(playlist=True, library=library, obj=owner_playlist, sync_to_users="all", exclude_users="Owner", valid_users=[])
    builder._resolve_playlist_users()
    builder.sync_playlist()
    builder.exclude_admin_from_playlist()
    assert builder.valid_users == ["Guest"]
    owner_playlist.copyToUser.assert_called_once_with("Guest")
    copied_playlist.editSummary.assert_called_once_with(summary=owner_playlist.summary)
    library.delete.assert_called_once_with(owner_playlist)
    assert logger.warning_messages == []
