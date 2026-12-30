"""TMDb and IMDb lists that several libraries use are loaded once, and loaded again whenever they could have changed."""

import ast
import threading
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest
from tmdbapis import TMDbException

import modules.builder as builder_module
import modules.imdb as imdb_module
import modules.tmdb as tmdb_module
from modules.config import ConfigFile
from modules.imdb import IMDb
from modules.tmdb import TMDb
from modules.util import Failed
from tests.conftest import FakeLogger, FakeResponse
from tests.factories import make_builder


class TMDbLists:
    """TMDb API with one list. ``loads`` counts how often its entries were loaded."""

    _iso_3166_1 = {}

    def __init__(self):
        self.ids = [1, 2, 3]
        self.total = None
        self.last_total = None
        self.error = None
        self.loads = 0
        self.type = SimpleNamespace
        self.during_load = lambda: None

    def list(self, tmdb_id):
        def get_results():
            self.loads += 1
            loaded = list(self.ids)
            self.during_load()
            if self.error:
                raise self.error
            if self.last_total is not None:
                results.total_results = self.last_total
            return [self.type(id=i) for i in loaded]

        results = SimpleNamespace(name=f"List {tmdb_id}", total_results=len(self.ids) if self.total is None else self.total, get_results=get_results)
        return results


class IMDbLists:
    """IMDb GraphQL endpoint with pages of 100. ``loads`` holds the variables of every first page."""

    def __init__(self):
        self.ids = [f"tt{i:07d}" for i in range(250)]
        self.last_page = None
        self.last_total = None
        self.loads = []

    def get(self, url):
        return SimpleNamespace(text="hash")

    def post(self, url, headers, json):
        variables = dict(json["variables"])
        start = int(variables.get("after", 0))
        if not start:
            self.loads.append(variables)
        ids = self.ids if variables["sort"]["order"] == "ASC" else self.ids[::-1]
        page = ids[start : start + variables["first"]]
        if start == 200 and self.last_page is not None:
            if self.last_page == "error":
                return FakeResponse({}, status_code=500)
            page = self.last_page
        edges = [{"listItem": {"id": i}} for i in page]
        step = "list" if "lsConst" in variables else "predefinedList"
        return FakeResponse({"data": {step: {"titleListItemSearch": {"total": self.last_total if start and self.last_total else len(ids), "pageInfo": {"endCursor": str(start + variables["first"])}, "edges": edges}}}})


@pytest.fixture
def logger(monkeypatch):
    fake = FakeLogger()
    for module in (builder_module, imdb_module, tmdb_module):
        monkeypatch.setattr(module, "logger", fake)
    return fake


@pytest.fixture
def config(logger, monkeypatch):
    """The parts of a run that load lists, with stand-ins only for the two services."""
    tmdb_lists, imdb_lists = TMDbLists(), IMDbLists()
    monkeypatch.setattr(tmdb_module, "KometaTMDbAPIs", lambda *args, **kwargs: tmdb_lists)
    config = ConfigFile.__new__(ConfigFile)
    config.Requests = SimpleNamespace(session=None)
    config.Cache = None
    config.service_locks = {}
    config._service_locks_meta_lock = threading.Lock()
    config.TMDb = TMDb(config, {"apikey": "key", "language": "en", "expiration": 60})
    config.IMDb = IMDb(imdb_lists, None, "")
    config.Convert = MagicMock()
    config.tmdb_lists, config.imdb_lists = tmdb_lists, imdb_lists
    return config


def gather(config, method, value, is_movie=True):
    library = SimpleNamespace(type="Movie" if is_movie else "Show", is_movie=is_movie)
    builder = make_builder(config=config, library=library, language="en", tmdb_region=None)
    builder.details["cache_builders"] = 0
    return builder.gather_ids(method, value)


def imdb_list(limit=0, **options):
    return {"list_id": "ls005", "limit": limit, **options}


def test_libraries_share_one_load_of_a_tmdb_list(config, logger):
    first = gather(config, "tmdb_list", 5)
    expected = list(first)
    first.clear()

    assert gather(config, "tmdb_list", 5, is_movie=False) == expected == [(1, "tmdb_show"), (2, "tmdb_show"), (3, "tmdb_show")]
    assert config.tmdb_lists.loads == 1
    assert logger.info_messages == ["Processing TMDb List: (5) List 5 (3 Items)"] * 2

    gather(config, "tmdb_list", 6)
    assert config.tmdb_lists.loads == 2


@pytest.mark.parametrize("method,value", [("tmdb_list", 5), ("imdb_list", {"list_id": "ls005", "limit": 0})])
def test_each_library_gets_its_own_items_from_a_shared_list(config, monkeypatch, method, value):
    """Two movie libraries hold different movies of one list. Only what the service sent may be shared, not rating keys."""

    class LibraryMovie(SimpleNamespace):
        pass

    monkeypatch.setattr(builder_module, "Movie", LibraryMovie)
    config.tmdb_lists.type = LibraryMovie
    monkeypatch.setattr(tmdb_module, "Movie", LibraryMovie)
    config.imdb_lists.ids = ["tt1", "tt2", "tt3"]
    found = []
    # Movie 2 is in both libraries, under different rating keys.
    for keys in ({1: 11, 2: 12}, {2: 22, 3: 23}):
        library = SimpleNamespace(
            type="Movie",
            is_movie=True,
            is_music=False,
            movie_map={i: [key] for i, key in keys.items()},
            show_map={},
            imdb_map={i: [keys[int(i[2:])]] for i in ("tt1", "tt2", "tt3") if int(i[2:]) in keys},
            fetch_item=lambda key: LibraryMovie(ratingKey=key, key=key, guid=str(key), title=str(key)),
        )
        config.Convert.imdb_to_tmdb.return_value = (None, None)
        builder = make_builder(config=config, library=library, libraries=[library], language="en", tmdb_region=None, parts_collection=False, limit=0)
        builder.details["cache_builders"] = 0
        builder.filter_and_save_items(builder.gather_ids(method, value))
        found.append([item.ratingKey for item in builder.found_items])

    assert found == [[11, 12], [22, 23]]
    assert config.tmdb_lists.loads + len(config.imdb_lists.loads) == 1


def test_libraries_share_one_load_of_an_imdb_list(config, logger):
    first = gather(config, "imdb_list", imdb_list())
    first.clear()

    assert gather(config, "imdb_list", imdb_list(), is_movie=False) == [(i, "imdb") for i in config.imdb_lists.ids]
    assert len(config.imdb_lists.loads) == 1
    assert logger.info_messages == ["Processing IMDb List: ls005"] * 2


def test_imdb_lists_with_other_limits_or_sorting_stay_apart(config):
    ids = config.imdb_lists.ids
    # Limits from 100 on send the same first request.
    for options, expected in [({}, ids), ({"limit": 5}, ids[:5]), ({"limit": 130}, ids[:130]), ({"limit": 230}, ids[:230]), ({"sort_by": "custom.desc"}, ids[::-1])]:
        assert gather(config, "imdb_list", imdb_list(**options)) == [(i, "imdb") for i in expected]


@pytest.mark.parametrize(
    "broken",
    [
        {"ids": []},
        {"ids": [1, 2], "total": 3},
        # tmdbapis takes over the total of every page it loads, but only reads as many entries as the first page announced.
        {"ids": [1, 2], "total": 3, "last_total": 2},
        {"ids": [1, 2], "total": 2, "last_total": 3},
        # tmdbapis returns page 1 again for a page without entries, so the number of entries is right.
        {"ids": [1, 2, 1]},
        {"error": TMDbException("page 2 failed")},
    ],
    ids=["empty", "incomplete", "shrinks while loading", "grows while loading", "repeated page", "failed"],
)
def test_broken_tmdb_list_is_loaded_again(config, broken):
    working = {name: getattr(config.tmdb_lists, name) for name in broken}
    vars(config.tmdb_lists).update(broken)
    try:
        gather(config, "tmdb_list", 5)
    except TMDbException:
        pass
    vars(config.tmdb_lists).update(working)

    assert [i for i, _ in gather(config, "tmdb_list", 5)] == [1, 2, 3]


@pytest.mark.parametrize("last_page", ["error", [], [f"tt{i:07d}" for i in range(50)]], ids=["failed", "incomplete", "repeated page"])
def test_broken_imdb_list_is_loaded_again(config, last_page):
    config.imdb_lists.last_page = last_page
    try:
        gather(config, "imdb_list", imdb_list())
    except Failed:
        pass
    config.imdb_lists.last_page = None

    assert len(set(gather(config, "imdb_list", imdb_list()))) == 250


def test_imdb_list_that_grows_while_loading_is_loaded_again(config):
    config.imdb_lists.last_total = 251
    assert len(gather(config, "imdb_list", imdb_list())) == 250
    config.imdb_lists.last_total = None
    config.imdb_lists.ids = [*config.imdb_lists.ids, "tt9"]

    assert len(gather(config, "imdb_list", imdb_list())) == 251


def test_watchlists_are_always_loaded(config):
    for _ in range(2):
        gather(config, "imdb_watchlist", {"user_id": "ur1", "limit": 0})

    assert len(config.imdb_lists.loads) == 2


def write_to_list(config, write, error=None):
    """Let a builder write to the user's list on a service that may feed the TMDb and IMDb lists."""

    def sync_list(*args, **kwargs):
        config.tmdb_lists.ids = [7]
        config.imdb_lists.ids = ["tt7"]
        if error:
            raise error

    for service in ("TMDb", "MDBList", "Floppy", "FlickList", "WeTrakr"):
        target = getattr(config, service, None) or SimpleNamespace()
        target.sync_list = sync_list
        setattr(config, service, target)
    builder = make_builder(config=config, load_collection_items=lambda: None, sync_to_mdb_list={"name": "Mine", "mode": "sync"}, sync_to_flicklist_list="Mine", sync_to_wetrakr_list="Mine")
    builder.sync_missing_to_flicklist_list = builder.sync_missing_to_wetrakr_list = False
    if write in ("sync_mdb_list", "sync_flicklist_list", "sync_wetrakr_list"):
        getattr(builder, write)()
    else:
        builder.list_export = {"source": write, "name": "Mine", "mode": "sync"}
        builder.export_list()


@pytest.mark.parametrize("error", [None, Failed("stopped halfway")], ids=["written", "partly written"])
@pytest.mark.parametrize("write", ["sync_mdb_list", "sync_flicklist_list", "sync_wetrakr_list", "tmdb", "mdblist", "floppy", "flicklist", "wetrakr"])
def test_lists_are_loaded_again_after_kometa_wrote_to_a_list(config, write, error):
    gather(config, "tmdb_list", 5)
    gather(config, "imdb_list", imdb_list())
    try:
        write_to_list(config, write, error)
    except Failed:
        assert error

    assert gather(config, "tmdb_list", 5) == [(7, "tmdb_show")]
    assert gather(config, "imdb_list", imdb_list()) == [("tt7", "imdb")]


def test_load_that_overlaps_a_write_is_not_reused(config):
    """With parallel_sources, a load can go on in the background after another builder of its collection failed."""
    loading, written = threading.Event(), threading.Event()

    def during_load():
        loading.set()
        assert written.wait(10)

    config.tmdb_lists.during_load = during_load
    with ThreadPoolExecutor(1) as pool:
        background = pool.submit(gather, config, "tmdb_list", 5)
        assert loading.wait(10)
        write_to_list(config, "tmdb")
        written.set()
        assert [i for i, _ in background.result()] == [1, 2, 3]

    assert gather(config, "tmdb_list", 5) == [(7, "tmdb_show")]


def test_parallel_builders_share_one_load(config):
    with ThreadPoolExecutor(4) as pool:
        results = list(pool.map(lambda _: gather(config, "tmdb_list", 5), range(4)))

    assert results == [[(1, "tmdb_show"), (2, "tmdb_show"), (3, "tmdb_show")]] * 4
    assert config.tmdb_lists.loads == 1


def test_lists_are_loaded_again_after_the_libraries(config, logger):
    source = Path(__file__).resolve().parent.parent / "kometa.py"
    function = next(node for node in ast.parse(source.read_text(encoding="utf-8")).body if isinstance(node, ast.FunctionDef) and node.name == "run_config")

    def run_libraries(config):
        gather(config, "tmdb_list", 5)
        gather(config, "imdb_list", imdb_list())
        config.tmdb_lists.ids = [7]
        config.imdb_lists.ids = ["tt7"]
        return {}, False

    def run_playlists(config):
        results.append(gather(config, "tmdb_list", 5))
        results.append(gather(config, "imdb_list", imdb_list()))
        return {}, {}

    results = []
    config.playlist_files = ["playlists.yml"]
    config.general = {"playlist_report": False}
    config.requested_files = []
    config.libraries = []
    run_args = dict.fromkeys(["overlays-only", "metadata-only", "operations-only", "collections-only", "playlists-only"], False)
    namespace = {"run_libraries": run_libraries, "run_playlists": run_playlists, "run_args": run_args, "logger": logger, "timings": MagicMock()}
    exec(compile(ast.Module(body=[function], type_ignores=[]), str(source), "exec"), namespace)
    namespace["run_config"](config, {"added": 0})

    assert results == [[(7, "tmdb_show")], [("tt7", "imdb")]]


def test_runs_do_not_share_lists(config):
    gather(config, "tmdb_list", 5)
    gather(config, "imdb_list", imdb_list())
    config.TMDb = TMDb(config, {"apikey": "key", "language": "en", "expiration": 60})
    config.IMDb = IMDb(config.imdb_lists, None, "")
    gather(config, "tmdb_list", 5)
    gather(config, "imdb_list", imdb_list())

    assert config.tmdb_lists.loads == 2
    assert len(config.imdb_lists.loads) == 2
