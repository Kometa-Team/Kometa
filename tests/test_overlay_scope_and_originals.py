"""Overlay runs on servers other than Plex: scoped runs, asset posters and clean originals."""

import os
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest
from PIL import Image

import modules.builder  # noqa: F401 — pre-import to break circular deps
import modules.library as library_module
from modules import cache as cache_module
from modules import overlays as overlays_module
from modules.cache import Cache
from modules.mediabrowser import MediaBrowserClient, MediaBrowserItem
from modules.overlays import Overlays
from modules.silo import SiloClient, SiloItem
from modules.util import Failed, PosterHasOverlay
from tests import factories, server_fakes
from tests.conftest import FakeLogger, FakeResponse

KINDS = ["jellyfin", "emby", "silo"]
SHOW_ID = "f27caa37e5142225cceded48f6553502"


def _library(kind, session=None):
    if kind == "silo":
        return server_fakes.silo_library(SiloClient(server_fakes.silo_server(), session=session or server_fakes.SiloSession([])))
    return server_fakes.browser_library(MediaBrowserClient(server_fakes.browser_server(kind)), kind=kind)


def _item(library, kind, identity, item_type="movie", show=None, **data):
    if kind == "silo":
        return SiloItem({"content_id": identity, "title": identity, "type": {"show": "series"}.get(item_type, item_type), "series_id": show, "season_number": 1, "episode_number": 1, **data}, library)
    native = {"movie": "Movie", "show": "Series", "season": "Season", "episode": "Episode"}[item_type]
    index = {"IndexNumber": 1, "ParentIndexNumber": 1} if item_type in ("season", "episode") else {}
    return MediaBrowserItem({"Id": identity, "Name": identity, "Type": native, "SeriesId": show, **index, **data}, library)


@pytest.fixture(autouse=True)
def logger(monkeypatch):
    fake = FakeLogger()
    for module in (library_module, overlays_module, cache_module):
        monkeypatch.setattr(module, "logger", fake)
    return fake


def _engine(library, cache=None, backups=None):
    engine = Overlays.__new__(Overlays)
    engine.library = library
    engine.cache = cache
    engine._overlay_backup_extensions = backups or {}
    return engine


@pytest.mark.parametrize("kind", KINDS)
@pytest.mark.parametrize("mode", ["diff", "added(1)", "items(tmdb:1)", "index(a)"])
def test_scoped_run_only_removes_overlays_from_items_in_scope(kind, mode):
    library = _library(kind)
    items = [_item(library, kind, name) for name in ("in-scope", "other", "another")]
    library.get_all = lambda **kwargs: items
    library.schedule_mode = mode
    library.scheduled_item_keys = {"in-scope"}
    engine = _engine(library, backups={item.ratingKey: {".png"} for item in items})
    # No target keys: how these servers run every mode but diff, and diff above the target limit.
    assert engine.get_overlay_items() == [items[0]]
    assert engine.get_overlay_items(ignore=["in-scope"]) == []
    library.schedule_mode = "full"
    assert engine.get_overlay_items() == items


@pytest.mark.parametrize("kind", KINDS)
def test_seasons_and_episodes_follow_their_show_into_scope(kind):
    library = _library(kind)
    library.scheduled_item_keys = {SHOW_ID}
    for item_type in ("season", "episode"):
        assert library.is_scheduled_item(_item(library, kind, "child", item_type, show=SHOW_ID))
        assert not library.is_scheduled_item(_item(library, kind, "child", item_type, show="another-show"))
        assert not library.is_scheduled_item(_item(library, kind, "child", item_type))
    assert _item(library, kind, "movie").parentRatingKey is None


@pytest.mark.parametrize("kind", KINDS)
@pytest.mark.parametrize("show_id", [SHOW_ID, "558"])
def test_show_scopes_keep_native_ids(kind, show_id):
    library = _library(kind)
    library.is_show = True
    now = datetime.now(timezone.utc)
    show = _item(library, kind, show_id, "show", **{"added_at" if kind == "silo" else "DateCreated": (now - timedelta(days=30)).isoformat()})
    library.xml_library_id = None
    library.xml_updates = []
    library.cached_item_subitems = lambda item, method: [_item(library, kind, "season", "season", show=show_id)]
    library.schedule_mode = "diff"
    assert library._schedule_item_keys([show]) == {show_id}
    library.get_items_added_since = lambda level, cutoff: [_item(library, kind, "episode", "episode", show=show_id)]
    library.schedule_mode = "added(1)"
    assert library._schedule_item_keys([show]) == {show_id}


@pytest.mark.parametrize("kind", KINDS)
@pytest.mark.parametrize("level", ["show", "season", "episode"])
def test_targeted_overlays_match_only_their_own_level(kind, level):
    library = _library(kind)
    library.is_show, library.is_movie = True, False
    items = {name: _item(library, kind, name, name, show=SHOW_ID) for name in ("show", "season", "episode")}
    library.fetch_item = items.__getitem__
    assert library.get_rating_keys("library_all", level, target_keys=set(items)) == [(level, "ratingKey")]


def _silo_run(tmp_path, session):
    library = _library("silo", session)
    cache = Cache(str(tmp_path / "config.yml"), 30)
    library.config.Cache = cache
    library.image_table_name = cache.get_image_table_name("Originals")
    library.session = session
    library.overlay_backup = str(tmp_path / "backup")
    library.overlay_folder = str(tmp_path)
    library.remove_overlays = library.reapply_overlays = library.assets_for_all = library.is_music = False
    library.reset_overlays = None
    library.asset_directory = library.collection_asset_directory = []
    library.asset_folders = library.create_asset_folders = False
    library.asset_depth = library.plex_bulk_edit_batch_size = 0
    library.overlay_artwork_filetype = "png"
    library.overlay_artwork_quality = None
    item = SiloItem({"content_id": "one", "type": "movie", "title": "One"}, library)
    library.get_all = lambda **kwargs: [item]
    definition = SimpleNamespace(name="blur(2)", mapping_name="Blur", variables=[], updated=False, image=None, get_overlay_compare=lambda: "hash")
    engine = _engine(library, cache)
    engine.compile_overlays = lambda target_keys=None: ({item.ratingKey: (item, ["Blur"])}, {"Blur": definition})
    return engine, library, item


def _uploads(session):
    return [call for call in session.calls if call["method"] == "POST"]


@pytest.mark.parametrize("extension,backup", [("png", "one.png"), ("jpeg", "one.jpg")])
def test_silo_asset_poster_is_uploaded_once_and_can_be_removed(tmp_path, logger, extension, backup):
    session = server_fakes.SiloSession([])
    engine, library, item = _silo_run(tmp_path, session)
    asset = tmp_path / f"asset.{extension}"
    Image.new("RGB", (10, 15), "green").save(asset)
    compare = ["first"]
    library.find_item_assets = lambda _: (SimpleNamespace(location=str(asset), compare=compare[0]), None, None, None, None, "One")

    def run():
        session.responses[:] = [FakeResponse({"poster_url": "https://example.com/a.png"}), FakeResponse({"image_url": "https://example.com/a.png"})]
        engine.run_overlays()

    run()
    run()
    assert len(_uploads(session)) == 1
    assert os.listdir(library.overlay_backup) == [backup]
    assert (tmp_path / "backup" / backup).read_bytes() == asset.read_bytes()

    Image.new("RGB", (10, 15), "red").save(asset)
    compare[0] = "second"
    run()
    assert len(_uploads(session)) == 2
    assert (tmp_path / "backup" / backup).read_bytes() == asset.read_bytes()

    library.remove_overlays = True
    session.responses[:] = [FakeResponse({"image_url": "https://example.com/restored.png"})]
    engine.run_overlays()
    assert len(_uploads(session)) == 3
    assert _uploads(session)[-1]["files"]["image"][1] == asset.read_bytes()
    assert os.listdir(library.overlay_backup) == []
    assert logger.error_messages == []
    engine.cache.connection.close()


def test_silo_reset_overlays_never_downloads_the_current_poster(tmp_path, logger):
    session = server_fakes.SiloSession([])
    engine, library, item = _silo_run(tmp_path, session)
    downloads = []

    def download(title, url, path, **kwargs):
        downloads.append(url)
        path += ".png"
        Image.new("RGB", (10, 15), "red").save(path)
        return SimpleNamespace(location=path)

    library.config.Requests = SimpleNamespace(download_image=download)
    library.config.TMDb = SimpleNamespace(get_movie=lambda tmdb_id: SimpleNamespace(poster_url=f"https://image.tmdb.org/{tmdb_id}.png"))
    library.movie_rating_key_map = {"one": 603}
    for reset, current in [(None, "https://example.com/original.png"), (["tmdb"], "https://example.com/overlaid.png")]:
        library.reset_overlays = reset
        session.responses[:] = [FakeResponse({"poster_url": current}), FakeResponse({"image_url": "https://example.com/overlaid.png"})]
        engine.run_overlays()
    assert downloads == ["https://example.com/original.png", "https://image.tmdb.org/603.png"]
    assert logger.error_messages == []
    engine.cache.connection.close()


def test_reset_overlays_leaves_asset_posters_alone(tmp_path, logger):
    session = server_fakes.SiloSession([])
    engine, library, item = _silo_run(tmp_path, session)
    asset = tmp_path / "asset.png"
    Image.new("RGB", (10, 15), "green").save(asset)
    library.find_item_assets = lambda _: (SimpleNamespace(location=str(asset), compare="asset"), None, None, None, None, "One")
    library.item_posters = MagicMock()
    for reset in (None, ["plex"]):
        library.reset_overlays = reset
        session.responses[:] = [FakeResponse({"poster_url": "https://example.com/a.png"}), FakeResponse({"image_url": "https://example.com/a.png"})]
        engine.run_overlays()
    library.item_posters.assert_not_called()
    assert len(_uploads(session)) == 1
    assert logger.error_messages == []
    engine.cache.connection.close()


@pytest.mark.parametrize("kind", KINDS)
@pytest.mark.parametrize("mode", ["items(tvdb:81189)", "items(tmdb:1396)", "items(imdb:tt0903747)", "items(tvdb:1|imdb:tt0903747)"])
def test_items_scope_uses_the_ids_native_items_carry(kind, mode):
    library = _library(kind)
    library.is_show, library.is_movie = True, False
    library.config.Convert = SimpleNamespace(tmdb_to_tvdb=lambda _: None)
    ids = [("one", 1396, 81189, "tt0903747"), ("two", 1399, 121361, "tt0944947")]
    shows = [_item(library, kind, key, "show", **({"tmdb_id": tmdb, "tvdb_id": tvdb, "imdb_id": imdb} if kind == "silo" else {"ProviderIds": {"Tmdb": str(tmdb), "Tvdb": str(tvdb), "Imdb": imdb}})) for key, tmdb, tvdb, imdb in ids]
    library.schedule_mode = mode
    assert library._schedule_item_keys(shows) == {"one"}


@pytest.mark.parametrize("kind", KINDS)
def test_items_scope_ignores_missing_ids_and_movie_tvdb_ids(kind):
    library = _library(kind)
    library._item_detail = lambda *_args, **_kwargs: {}
    movies = [_item(library, kind, "one", **({"tmdb_id": 603, "tvdb_id": 7} if kind == "silo" else {"ProviderIds": {"Tmdb": "603", "Tvdb": "7"}})), _item(library, kind, "none")]
    for mode, expected in (("items(tmdb:603)", {"one"}), ("items(tvdb:7)", set())):
        library.schedule_mode = mode
        assert library._schedule_item_keys(movies) == expected


@pytest.mark.parametrize("kind", KINDS)
def test_original_poster_uses_the_requested_source(kind):
    library = _library(kind)
    library.config.TMDb = MagicMock()
    library.config.TMDb.get_movie.return_value.poster_url = "https://image.tmdb.org/movie.png"
    item = _item(library, kind, "one", **({"tmdb_id": 603} if kind == "silo" else {"ProviderIds": {"Tmdb": "603"}}))
    native = "https://provider.example/poster.png"
    library.get_server_image = lambda _: {"original_url": native} if kind == "silo" else native
    assert library.item_posters(item, providers=["plex"]) == native
    assert library.item_posters(item, providers=["tmdb"]) == "https://image.tmdb.org/movie.png"
    assert library.item_posters(item) == native
    library.get_server_image = MagicMock(side_effect=Failed("unavailable"))
    assert library.item_posters(item) == "https://image.tmdb.org/movie.png"


@pytest.mark.parametrize(
    "original_url, url, expected",
    [
        ("tmdb://poster/abc.jpg", "https://image.tmdb.org/t/p/w300/abc.jpg", "https://image.tmdb.org/t/p/original/abc.jpg"),
        ("tvdb://banners/v4/series/1/posters/abc.jpg", "https://artworks.thetvdb.com/banners/v4/series/1/posters/abc_t.jpg", "https://artworks.thetvdb.com/banners/v4/series/1/posters/abc.jpg"),
        ("https://provider.example/poster.png", "https://provider.example/preview.png", "https://provider.example/poster.png"),
        ("file:///media/poster.png", "/api/v2/artwork/poster.webp?sig=1", f"{server_fakes.silo_server().url.rstrip('/')}/api/v2/artwork/poster.webp?sig=1"),
    ],
)
def test_silo_image_references_become_downloadable_addresses(original_url, url, expected):
    # Reference formats as returned by a live Silo server.
    choices = [
        {"type": "poster", "original_url": "upload://sha256:overlaid", "url": "/api/v2/artwork/local.webp", "provider_id": "local"},
        {"type": "poster", "original_url": original_url, "url": url},
    ]
    library = _library("silo", server_fakes.SiloSession([FakeResponse({"items": choices})]))
    assert library.item_posters(_item(library, "silo", "one"), providers=["plex"]) == expected


@pytest.mark.parametrize("kind", KINDS)
def test_season_and_episode_originals_use_the_shows_tmdb_id(kind):
    library = _library(kind)
    library.config.TMDb = MagicMock()
    library.config.TMDb.get_season.return_value.poster_url = "https://image.tmdb.org/season.png"
    library.config.TMDb.get_episode.return_value.still_url = "https://image.tmdb.org/still.png"
    library.config.Convert = SimpleNamespace(tvdb_to_tmdb=lambda tvdb_id: {81189: 1396}[tvdb_id])
    library.show_rating_key_map = {SHOW_ID: 81189}
    library.fetch_item = lambda key: _item(library, kind, key, "show")
    assert library.item_posters(_item(library, kind, "s", "season", show=SHOW_ID), providers=["tmdb"]).endswith("season.png")
    assert library.item_posters(_item(library, kind, "e", "episode", show=SHOW_ID), providers=["tmdb"]).endswith("still.png")
    library.config.TMDb.get_season.assert_called_once_with(1396, 1)
    library.config.TMDb.get_episode.assert_called_once_with(1396, 1, 1)


@pytest.mark.parametrize("kind", ["jellyfin", "emby"])
@pytest.mark.parametrize("episode_id", [None, "62085"])
@pytest.mark.parametrize("id_lookup_fails", [False, True])
def test_episode_original_prefers_provider_id_with_positional_fallback(kind, episode_id, id_lookup_fails):
    library = _library(kind)
    library.config.TMDb = MagicMock()
    library.config.TMDb.get_episode_by_id.return_value.still_url = "https://image.tmdb.org/by-id.png"
    library.config.TMDb.get_episode.return_value.still_url = "https://image.tmdb.org/by-position.png"
    if id_lookup_fails:
        library.config.TMDb.get_episode_by_id.side_effect = Failed("Episode ID not found")
    library.fetch_item = lambda key: _item(library, kind, key, "show", ProviderIds={"Tmdb": "1396"})
    # The server's numbering can differ from TMDb's; the episode ID identifies the correct still.
    episode = _item(library, kind, "episode", "episode", show=SHOW_ID, ProviderIds={"Tmdb": episode_id}, ParentIndexNumber=2, IndexNumber=3)

    poster = library.item_posters(episode, providers=["tmdb"])

    if episode_id:
        library.config.TMDb.get_episode_by_id.assert_called_once_with(1396, int(episode_id))
    else:
        library.config.TMDb.get_episode_by_id.assert_not_called()
    if episode_id and not id_lookup_fails:
        assert poster == "https://image.tmdb.org/by-id.png"
        library.config.TMDb.get_episode.assert_not_called()
    else:
        assert poster == "https://image.tmdb.org/by-position.png"
        library.config.TMDb.get_episode.assert_called_once_with(1396, 2, 3)


@pytest.mark.parametrize("kind", ["jellyfin", "emby"])
@pytest.mark.parametrize("overlaid", [False, True])
def test_current_poster_is_an_original_only_without_the_overlay_marker(tmp_path, kind, overlaid):
    library = _library(kind)
    library.overlay_backup = str(tmp_path)
    library.session = library.client.session
    library.get_server_image = lambda _: None

    def download(title, url, path, **kwargs):
        exif = Image.Exif()
        if overlaid:
            exif[0x04BC] = "overlay"
        path += ".png"
        Image.new("RGB", (10, 15)).save(path, exif=exif)
        return SimpleNamespace(location=path)

    library.config.Requests = SimpleNamespace(download_image=download)
    item = _item(library, kind, "one", ImageTags={"Primary": "tag"})
    library.config.TMDb = None
    if overlaid:
        with pytest.raises(Failed, match="No poster without overlays"):
            library.item_posters(item)
    else:
        assert library.item_posters(item) == library.find_poster_url(item)
    assert os.listdir(tmp_path) == []


def _overlaid_library(kind, tmp_path, sources, marked):
    """A library whose downloads carry the overlay marker for every URL in ``marked``."""
    library = _library(kind) if kind != "plex" else factories.make_plex()
    library.overlay_backup = str(tmp_path)
    library.replace_overlaid_posters = sources
    library.session = None

    def download(title, url, path, **kwargs):
        exif = Image.Exif()
        if url in marked:
            exif[0x04BC] = "overlay"
        path += ".png"
        Image.new("RGB", (10, 15), "red" if url == "tmdb" else "blue").save(path, exif=exif)
        return SimpleNamespace(location=path)

    library.config.Requests = SimpleNamespace(download_image=download)
    offered = {"plex": "server", "tmdb": "tmdb"}
    library.item_posters = MagicMock(side_effect=lambda item, providers: offered[providers[0]])
    engine = Overlays.__new__(Overlays)
    engine.library = library
    return engine, library


@pytest.mark.parametrize("kind", ["plex", "jellyfin", "emby"])
@pytest.mark.parametrize("sources, marked, used", [(["tmdb"], {"current"}, "tmdb"), (["plex"], {"current"}, "server"), (["plex", "tmdb"], {"current", "server"}, "tmdb")])
def test_replace_overlaid_posters_gets_a_clean_original(tmp_path, logger, kind, sources, marked, used):
    engine, library = _overlaid_library(kind, tmp_path, sources, marked)
    path = engine._save_original(SimpleNamespace(ratingKey="1"), "current")
    assert path == str(tmp_path / "1.png")
    with Image.open(path) as image:
        assert image.getpixel((0, 0)) == ((255, 0, 0) if used == "tmdb" else (0, 0, 255))
        assert 0x04BC not in image.getexif()


def test_overlaid_poster_without_a_clean_replacement_is_an_error(tmp_path, logger):
    engine, library = _overlaid_library("plex", tmp_path, ["plex", "tmdb"], {"current", "server", "tmdb"})
    with pytest.raises(PosterHasOverlay, match="found no poster without one"):
        engine._save_original(SimpleNamespace(ratingKey="1"), "current")
    assert library.item_posters.call_count == 2
    assert os.listdir(tmp_path) == []


def test_overlaid_poster_without_the_setting_is_an_error_and_keeps_the_backup(tmp_path, logger):
    engine, library = _overlaid_library("plex", tmp_path, None, {"current"})
    Image.new("RGB", (10, 15), "green").save(tmp_path / "1.png")
    before = (tmp_path / "1.png").read_bytes()
    with pytest.raises(PosterHasOverlay, match="already has an Overlay"):
        engine._save_original(SimpleNamespace(ratingKey="1"), "current")
    library.item_posters.assert_not_called()
    assert (tmp_path / "1.png").read_bytes() == before
    assert os.listdir(tmp_path) == ["1.png"]


@pytest.mark.parametrize("kind", ["plex", "jellyfin", "emby"])
@pytest.mark.parametrize("sources", [["tmdb"], ["plex"], ["plex", "tmdb"]])
@pytest.mark.parametrize("extension", ["png", "jpg", "webp"])
def test_replace_overlaid_posters_uses_an_existing_backup_instead(tmp_path, logger, kind, sources, extension):
    engine, library = _overlaid_library(kind, tmp_path, sources, {"current"})
    backup = tmp_path / f"1.{extension}"
    Image.new("RGB", (10, 15), "green").save(backup)
    before = backup.read_bytes()
    assert engine._save_original(SimpleNamespace(ratingKey="1"), "current") == str(backup)
    library.item_posters.assert_not_called()
    assert backup.read_bytes() == before
    assert os.listdir(tmp_path) == [backup.name]


def test_replace_overlaid_posters_replaces_a_backup_that_has_overlays(tmp_path, logger):
    engine, _ = _overlaid_library("plex", tmp_path, ["tmdb"], {"current"})
    exif = Image.Exif()
    exif[0x04BC] = "overlay"
    Image.new("RGB", (10, 15), "green").save(tmp_path / "1.jpg", exif=exif)
    assert engine._save_original(SimpleNamespace(ratingKey="1"), "current") == str(tmp_path / "1.png")
    assert os.listdir(tmp_path) == ["1.png"]


def test_replace_overlaid_posters_keeps_a_backup_it_cannot_read(tmp_path, logger):
    engine, library = _overlaid_library("plex", tmp_path, ["tmdb"], {"current"})
    (tmp_path / "1.png").write_bytes(b"not an image")
    with pytest.raises(Failed, match="Could not read the original-poster backup"):
        engine._save_original(SimpleNamespace(ratingKey="1"), "current")
    library.item_posters.assert_not_called()
    assert (tmp_path / "1.png").read_bytes() == b"not an image"


def test_replace_overlaid_posters_leaves_clean_posters_and_other_failures_alone(tmp_path, logger):
    engine, library = _overlaid_library("plex", tmp_path, ["tmdb"], set())
    engine._save_original(SimpleNamespace(ratingKey="1"), "current")
    library.check_image_for_overlay = MagicMock(side_effect=Failed("download failed"))
    with pytest.raises(Failed, match="download failed"):
        engine._save_original(SimpleNamespace(ratingKey="1"), "current")
    library.item_posters.assert_not_called()


@pytest.mark.parametrize("tmdb", ["https://image.tmdb.org/poster.png", None])
def test_plex_does_not_offer_an_overlaid_upload_as_an_original(tmp_path, tmdb):
    library = factories.make_plex()
    library.overlay_backup = str(tmp_path)
    library.check_image_for_overlay = MagicMock(side_effect=PosterHasOverlay("overlaid"))
    library.find_poster_url = lambda _: tmdb
    item = SimpleNamespace(posters=lambda: [SimpleNamespace(key="/library/upload?url=1", ratingKey="upload://posters/1")])
    if tmdb:
        assert library.item_posters(item) == tmdb
    else:
        with pytest.raises(Failed, match="No Poster found"):
            library.item_posters(item)
