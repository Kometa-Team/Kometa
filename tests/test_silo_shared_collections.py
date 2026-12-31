"""Silo collections shared between libraries (collection_scope: shared), against an in-memory server."""

from copy import deepcopy
from types import SimpleNamespace

import pytest

import modules.builder  # noqa: F401 -- break circular imports
import modules.silo as silo_module
from modules.media_server import build_media_server
from modules.silo import SiloClient, SiloHTTPError, SiloItem
from modules.util import Failed
from tests.conftest import FakeLogger
from tests.server_fakes import SiloSession, silo_library, silo_server

CATALOG = {
    "1": ["movie-alien", "movie-aliens", "movie-heat"],
    "2": ["series-earth", "series-fargo"],
    "3": ["series-earth"],  # A second TV library holding a show that library 2 also has
}
TYPES = {"1": "movies", "2": "series", "3": "series"}


class SiloServer(SiloClient):
    """Answers the collection routes the way Silo does: an item must be in one of the collection's libraries, and writes check the revision."""

    def __init__(self, scope):
        super().__init__(silo_server(collection_scope=scope), session=SiloSession([]))
        self.collections = {}
        self.members = {}
        self.sections = []
        self.overrides = []
        self.revision = 0
        self.writes = []

    def list_libraries(self):
        return [{"id": key, "name": key, "type": value} for key, value in TYPES.items()]

    def browse(self, library_id, media_type=None, query=None, limit=200):
        return [{"content_id": key} for key in CATALOG[library_id]]

    def add(self, title, libraries, members=(), **fields):
        key = f"col-{len(self.collections) + 1}"
        if "query_definition" in fields:
            fields["query_definition"] = {"limit": 10_000_000, **fields["query_definition"]}  # Silo stores a limit even when none was sent
        self.collections[key] = {"id": key, "title": title, "library_id": libraries[0], "library_ids": list(libraries), "collection_type": "manual", **deepcopy(fields)}
        self.members[key] = {member: position for position, member in enumerate(members)}
        return key

    def names(self):
        return sorted((record["title"], record["library_ids"]) for record in self.collections.values())

    def order(self, key):
        return sorted(self.members[key], key=self.members[key].get)

    def _record(self, key):
        return {**deepcopy(self.collections[key]), "item_count": len(self.members[key])}

    def request(self, method, path, params=None, json_body=None, headers=None, files=None):
        params, body, etag = params or {}, deepcopy(json_body), {"ETag": f'"{self.revision}"'}
        if method != "GET" and path not in ("/admin/collections/preview", "/catalog/query"):
            self.revision += 1
            self.writes.append((method, path, body))
        parts = path.strip("/").split("/")
        if path == "/admin/collections/preview":
            return {"items": self._select(body["query_definition"])}, {}
        if path == "/catalog/query":
            return {"items": self._select({**body, "library_ids": [body["library_id"]]})}, {}
        if parts[:2] == ["catalog", "items"]:
            return {"content_id": parts[2], "series_id": {"episode-earth-1": "series-earth", "episode-fargo-1": "series-fargo"}.get(parts[2])}, {}
        if path == "/admin/collections" and method == "GET":
            return {"items": [self._record(key) for key, record in self.collections.items() if not params.get("library_id") or params["library_id"] in record["library_ids"]]}, {}
        if path == "/admin/collections":
            library_id = body.pop("library_id")
            return self._record(self.add(body.pop("title"), [library_id], **body)), etag
        if path == "/profile/sections":
            if method == "PUT":
                self.overrides = body["overrides"]
            return {"items": deepcopy(self.overrides)}, {}
        if path == "/admin/sections":
            if method == "POST":
                self.sections.append({"id": f"sec-{len(self.sections) + 1}", **body})
                return deepcopy(self.sections[-1]), {}
            return {"items": [deepcopy(row) for row in self.sections if row["scope"] == params["scope"] and row.get("library_id") == params.get("library_id")]}, {}
        if parts[:2] == ["admin", "sections"]:
            row = next(row for row in self.sections if row["id"] == parts[2])
            if method == "DELETE":
                self.sections.remove(row)
            return deepcopy(row), etag
        key = parts[2]
        if parts[3:] == ["sections"]:
            return {"items": [deepcopy(row) for row in self.sections if row["config"]["library_collection_id"] == key]}, {}
        if parts[3:] == ["items"]:
            return {"items": [{"media_item_id": member, "position": self.members[key][member]} for member in self.order(key)]}, {}
        if parts[3:4] == ["items"]:
            assert self.collections[key]["collection_type"] == "manual"
            if method == "DELETE":
                del self.members[key][parts[4]]
            else:
                held = {item for library_id in self.collections[key]["library_ids"] for item in CATALOG[library_id]}
                if parts[4] not in held and not parts[4].startswith("episode-"):
                    raise SiloHTTPError("Item not found in collection libraries", 404)
                self.members[key].setdefault(parts[4], body["position"])
            return None, {}
        if method == "GET":
            return self._record(key), etag
        if headers["If-Match"] not in ("*", f'"{self.revision - 1}"'):
            raise SiloHTTPError("Precondition failed", 412)
        if method == "DELETE":
            del self.collections[key]
            return None, {}
        assert body.get("library_ids", ["any"])
        if "query_definition" in body:
            body["query_definition"] = {"limit": 10_000_000, **body["query_definition"]}
        self.collections[key].update(body)
        return self._record(key), {"ETag": f'"{self.revision}"'}

    @staticmethod
    def _select(query):
        types = {"movie": ("movie",), "series": ("series",), "video": ("movie", "series")}[query.get("media_scope") or query.get("type")]
        found = [member for library_id in query["library_ids"] for member in CATALOG[str(library_id)] if member.startswith(types)]
        return [{"content_id": member} for member in dict.fromkeys(found)]


@pytest.fixture(autouse=True)
def log(monkeypatch):
    logger = FakeLogger()
    monkeypatch.setattr(silo_module, "logger", logger)
    return logger


def _open(server, library_id):
    library = silo_library(server, server=server.server)
    library.library_id, library.name = library_id, {"1": "Movies", "2": "Series", "3": "Kids"}[library_id]
    library.is_movie, library.is_show, library.type = library_id == "1", library_id != "1", "Movie" if library_id == "1" else "Show"
    library._all_items = [SiloItem({"content_id": key, "title": key}, library) for key in CATALOG[library_id]]
    library.config = SimpleNamespace(notify_delete=lambda *args, **kwargs: None)
    return library


def _libraries(scope="shared"):
    server = SiloServer(scope)
    return server, _open(server, "1"), _open(server, "2")


def _items(library, *keys):
    return [SiloItem({"content_id": key, "title": key}, library) for key in keys]


def _keys(library, title="Alien"):
    return [item.content_id for item in library.get_collection_items(library.get_collection(title), False)]


def _smart(library, title="New", **options):
    query = library.build_native_filter({"all": {"added": 30}, "sort_by": "added.desc", **options})[2]
    return query, library.create_smart_collection(title, None, query, True)


@pytest.mark.parametrize("value,expected", [(None, "library"), ("shared", "shared"), ("Library", "library")])
def test_collection_scope_setting_defaults_to_library(value, expected):
    assert build_media_server("Shelf", {"type": "silo", "url": "http://silo", "token": "t", "collection_scope": value}).collection_scope == expected


def test_collection_scope_setting_rejects_other_values():
    with pytest.raises(Failed, match="Silo collection_scope must be one of shared, library"):
        build_media_server("Shelf", {"type": "silo", "url": "http://silo", "token": "t", "collection_scope": "server"})


@pytest.mark.parametrize("scope,expected", [("shared", [("Alien", ["1", "2"])]), ("library", [("Alien", ["1"]), ("Alien", ["2"])])])
def test_second_library_joins_the_collection_only_when_shared(scope, expected):
    server, movies, series = _libraries(scope)
    movies.alter_collection(_items(movies, "movie-alien", "movie-aliens"), "Alien")
    series.alter_collection(_items(series, "series-earth"), "Alien")
    assert server.names() == expected
    if scope == "shared":
        # New items follow the other library's.
        assert server.order("col-1") == ["movie-alien", "movie-aliens", "series-earth"]


@pytest.mark.parametrize("scope", ["shared", "library"])
def test_each_library_sees_and_counts_only_its_own_items(scope):
    # Also with collection_scope: library, because a second library can be attached in Silo itself.
    server, movies, series = _libraries(scope)
    server.add("Alien", ["1", "2"], ["movie-alien", "series-earth", "movie-aliens"])
    assert _keys(movies) == ["movie-alien", "movie-aliens"]
    assert _keys(series) == ["series-earth"]
    assert movies.get_collection("Alien").childCount == 2
    assert series.get_collection("Alien").childCount == 1


def test_episodes_belong_to_the_library_that_holds_their_show():
    server, movies, _series = _libraries()
    server.add("Alien", ["1", "2", "3"], ["movie-alien", "episode-earth-1", "episode-fargo-1"])
    assert _keys(_open(server, "3")) == ["episode-earth-1"]
    assert _keys(movies) == ["movie-alien"]


def test_a_collection_of_one_library_is_read_without_checking_its_items():
    server, movies, _series = _libraries()
    server.add("Alien", ["1"], ["movie-alien", "movie-gone"])
    assert _keys(movies) == ["movie-alien", "movie-gone"]


@pytest.mark.parametrize("existing", [2, 0])
def test_ambiguous_or_missing_match_creates_a_separate_collection(log, existing):
    server, movies, _series = _libraries()
    for library_id in ("2", "3")[:existing]:
        server.add("Alien", [library_id])
    movies.alter_collection(_items(movies, "movie-alien"), "Alien")
    assert server.collections[f"col-{existing + 1}"]["library_ids"] == ["1"]
    assert any("separate collection Alien for Movies" in message for message in log.warning_messages) == bool(existing)


@pytest.mark.parametrize("kind", ["smart", "mdblist"])
def test_ordinary_collection_does_not_join_another_kind(log, kind):
    server, movies, _series = _libraries()
    server.add("Alien", ["2"], collection_type=kind)
    movies.alter_collection(_items(movies, "movie-alien"), "Alien")
    assert server.names() == [("Alien", ["1"]), ("Alien", ["2"])]
    assert "not an ordinary collection" in log.warning_messages[0]


def test_delete_keeps_the_other_librarys_items_and_rows():
    server, movies, series = _libraries()
    key = server.add("Alien", ["1", "2"], ["movie-alien", "series-earth"])
    server.sections = [{"id": f"sec-{name}", "scope": scope, "library_id": library, "config": {"library_collection_id": key}} for name, scope, library in (("home", "home", None), ("movies", "library", "1"), ("series", "library", "2"))]
    assert movies.delete_collection(movies.get_collection("Alien")) is False
    assert server.names() == [("Alien", ["2"])]
    assert server.order(key) == ["series-earth"]
    assert [row["id"] for row in server.sections] == ["sec-home", "sec-series"]
    assert movies.stats["deleted"] == 0
    # The last library deletes the collection itself.
    assert series.delete_collection(series.get_collection("Alien"))
    assert server.collections == {} and server.sections == []


def test_delete_keeps_items_another_attached_library_also_holds():
    server, _movies, series = _libraries()
    key = server.add("Alien", ["2", "3"], ["series-earth", "series-fargo"])
    assert series.delete_collection(series.get_collection("Alien")) is False
    assert server.names() == [("Alien", ["3"])]
    assert server.order(key) == ["series-earth"]


def test_delete_removes_a_shared_collection_without_other_libraries_items():
    server, movies, _series = _libraries()
    server.add("Alien", ["1", "2"], ["movie-alien"])
    assert movies.delete_collection(movies.get_collection("Alien"))
    assert server.collections == {}


def test_delete_changes_nothing_when_the_other_library_cannot_be_read(monkeypatch):
    server, movies, _series = _libraries()
    server.add("Alien", ["1", "2"], ["movie-alien", "movie-heat"])

    def fail(*args, **kwargs):
        raise Failed("unreadable")

    monkeypatch.setattr(server, "browse", fail)
    with pytest.raises(Failed, match="unreadable"):
        movies.delete_collection(movies.get_collection("Alien"))
    assert server.writes == []


@pytest.mark.parametrize("order,expected", [("custom", ["movie-heat", "series-earth", "movie-alien"]), ("custom.desc", ["movie-alien", "series-earth", "movie-heat"])])
def test_custom_order_leaves_other_libraries_items_in_place(order, expected):
    server, movies, _series = _libraries()
    key = server.add("Alien", ["1", "2"], ["movie-alien", "series-earth", "movie-heat"])
    server.members[key] = {"movie-alien": 0, "series-earth": 4, "movie-heat": 7}
    collection = movies.get_collection("Alien")
    movies.sort_collection_items(collection, _items(movies, "movie-heat", "movie-alien"), order)
    assert server.order(key) == expected
    assert not any("series-earth" in path for _method, path, _body in server.writes)


def test_unchanged_smart_rules_without_a_limit_match_the_stored_ones():
    # Otherwise every run would rewrite every smart collection that has no limit.
    _server, movies, _series = _libraries("library")
    query, collection = _smart(movies)
    assert movies.smart_filter(collection) == query


def test_smart_collection_covers_both_libraries():
    server, movies, series = _libraries()
    movie_query, _ = _smart(movies)
    series_query, _ = _smart(series)
    assert server.names() == [("New", ["1", "2"])]
    stored = server.collections["col-1"]["query_definition"]
    assert stored == {**movie_query, "limit": 10_000_000, "library_ids": [1, 2], "media_scope": "video"}
    # Each library compares the rules with its own, so an unchanged run writes nothing.
    assert movies.smart_filter(movies.get_collection("New")) == movie_query
    assert series.smart_filter(series.get_collection("New")) == series_query
    assert _keys(series, "New") == CATALOG["2"]
    assert series.get_collection("New").childCount == 2


def test_smart_collection_of_two_tv_libraries_keeps_the_series_scope():
    server, _movies, series = _libraries()
    _smart(series)
    _smart(_open(server, "3"))
    stored = server.collections["col-1"]["query_definition"]
    assert (stored["library_ids"], stored["media_scope"]) == ([2, 3], "series")


def test_changed_smart_rules_keep_the_other_library():
    server, movies, series = _libraries()
    _smart(movies)
    _smart(series)
    changed = movies.build_native_filter({"all": {"added": 7}, "sort_by": "added.desc"})[2]
    movies.update_smart_collection(movies.get_collection("New"), changed)
    assert server.collections["col-1"]["query_definition"] == {**changed, "limit": 10_000_000, "library_ids": [2, 1], "media_scope": "video"}
    assert movies.smart_filter(movies.get_collection("New")) == changed


@pytest.mark.parametrize("options", [{"all": {"added": 7}}, {"limit": 5}, {"sort_by": "title.asc"}])
def test_different_smart_rules_stay_separate(log, options):
    server, movies, series = _libraries()
    _smart(movies)
    _smart(series, **options)
    assert server.names() == [("New", ["1"]), ("New", ["2"])]
    assert "its rules differ" in log.warning_messages[0]


def test_hand_written_query_is_shared_as_it_stands():
    server, movies, series = _libraries()
    query = {**movies.build_native_filter({"all": {"added": 30}})[2], "library_ids": [1, 2], "media_scope": "video"}
    for library in (movies, series):
        library.create_smart_collection("New", None, query, True)
    assert server.names() == [("New", ["1", "2"])]
    assert server.collections["col-1"]["query_definition"] == {**query, "limit": 10_000_000}


def test_leaving_a_smart_collection_takes_the_library_out_of_its_rules():
    server, movies, series = _libraries()
    _smart(movies)
    _smart(series)
    assert movies.delete_collection(movies.get_collection("New")) is False
    assert server.names() == [("New", ["2"])]
    assert server.collections["col-1"]["query_definition"]["library_ids"] == [2]
    assert _keys(series, "New") == CATALOG["2"]


def test_converting_a_collection_leaves_the_shared_one_to_the_other_library():
    # The builder deletes a collection through library.delete before it changes between ordinary and smart.
    server, movies, _series = _libraries()
    server.add("Alien", ["1", "2"], ["movie-alien", "series-earth"])
    assert movies.delete(movies.get_collection("Alien")) is False
    assert server.names() == [("Alien", ["2"])]


def test_libraries_use_one_personal_home_row_for_a_shared_collection():
    server, movies, series = _libraries()
    server.add("Alien", ["1", "2"], ["movie-alien", "series-earth"])
    mine = {"id": "added-by-hand", "is_user_added": True, "user_section_type": "collection", "user_config": {"library_collection_id": "col-1"}}
    server.overrides = [deepcopy(mine)]
    for library in (movies, series, movies):
        library.update_collection_details(library.get_collection("Alien"), None, {"visible_home": True})
        assert len(server.overrides) == 2
    series.update_collection_details(series.get_collection("Alien"), None, {"visible_home": False})
    assert server.overrides == [mine]
