import socket
import sqlite3
from concurrent.futures import Future
from contextlib import closing, nullcontext
from types import SimpleNamespace

import pytest
import requests as requests_lib
from requests.exceptions import ConnectionError as RequestsConnectionError
from tenacity import RetryError, stop_after_attempt, wait_none

import modules.builder as builder_module
import modules.cache as cache_module
import modules.seerr as seerr_module
from modules.builder import CollectionBuilder
from modules.cache import Cache
from modules.request import Requests
from modules.seerr import DECLINED_STATUS, REQUEST_PAGE_SIZE, Seerr
from modules.util import BuilderValidationError, Failed, ServiceError
from tests.conftest import FakeLogger


class FakeRequests:
    def __init__(self, status_code=201, get_responses=None):
        self.status_code = status_code
        self.get_responses = list(get_responses or [])
        self.calls = []
        self.get_calls = []

    def post(self, url, json=None, headers=None):
        self.calls.append((url, json, headers))
        return SimpleNamespace(status_code=self.status_code, json=lambda: {"id": 25}, text="")

    def get(self, url, params=None, headers=None):
        self.get_calls.append((url, params, headers))
        response = self.get_responses.pop(0)
        if isinstance(response, Exception):
            raise response
        return response


def test_movie_request_includes_collection_overrides(monkeypatch):
    monkeypatch.setattr(seerr_module, "logger", FakeLogger())
    requests = FakeRequests()
    seerr = Seerr(requests, {"url": "http://seerr.local/", "apikey": "key"})

    result = seerr.request(
        "movie",
        123,
        is4k=True,
        overrides={"server_id": 2, "quality_profile": 4, "root_folder": "/movies-4k"},
    )

    assert result == {"id": 25}
    assert requests.calls == [
        (
            "http://seerr.local/api/v1/request",
            {"mediaType": "movie", "mediaId": 123, "is4k": True, "serverId": 2, "profileId": 4, "rootFolder": "/movies-4k"},
            {"X-Api-Key": "key"},
        )
    ]


def test_tv_request_maps_profile_name_and_tvdb_id(monkeypatch):
    monkeypatch.setattr(seerr_module, "logger", FakeLogger())
    requests = FakeRequests()
    seerr = Seerr(requests, {"url": "http://seerr.local", "apikey": "key"})

    seerr.request("tv", 456, tvdb_id=789, overrides={"quality_profile": "HD-1080p"})

    assert requests.calls[0][1] == {
        "mediaType": "tv",
        "mediaId": 456,
        "is4k": False,
        "seasons": "all",
        "tvdbId": 789,
        "profileName": "HD-1080p",
    }


def test_collection_seerr_overrides_are_parsed_per_tier(monkeypatch):
    builder = object.__new__(CollectionBuilder)
    builder.library = SimpleNamespace(is_music=False)
    builder.Type = "Movie"
    builder.seerr_details = {}

    builder._seerr(
        "seerr_overrides",
        {
            "standard": {"server_id": 1, "quality_profile": "HD-1080p"},
            "4k": {"server_id": 2, "quality_profile": 4, "root_folder": "/movies-4k"},
        },
    )

    assert builder.seerr_details["overrides"] == {
        "standard": {"server_id": 1, "quality_profile": "HD-1080p"},
        "4k": {"server_id": 2, "quality_profile": 4, "root_folder": "/movies-4k"},
    }
    with pytest.raises(BuilderValidationError, match="keys must be standard or 4k"):
        builder._seerr("seerr_overrides", {"uhd": {"server_id": 2}})


def test_existing_requests_use_each_tier_override(monkeypatch):
    monkeypatch.setattr(builder_module, "logger", FakeLogger())

    class FakeSeerr:
        def __init__(self):
            self.calls = []

        def request(self, *args, **kwargs):
            self.calls.append((args, kwargs))
            return {"id": len(self.calls)}

    seerr = FakeSeerr()
    builder = object.__new__(CollectionBuilder)
    builder.library = SimpleNamespace(Seerr=seerr)
    builder.config = SimpleNamespace(Convert=SimpleNamespace())
    builder.Type = "Movie"
    builder.seerr_details = {
        "instance": "both",
        "overrides": {"standard": {"server_id": 1}, "4k": {"server_id": 2}},
    }

    builder._send_seerr_requests([("Existing Movie", 123)], "movie")

    assert seerr.calls == [
        (("movie", 123), {"is4k": False, "tvdb_id": None, "overrides": {"server_id": 1}}),
        (("movie", 123), {"is4k": True, "tvdb_id": None, "overrides": {"server_id": 2}}),
    ]


def _make_response(status_code=200, payload=None, text="", json_error=False):
    def _json():
        if json_error:
            raise ValueError("invalid json")
        return payload

    return SimpleNamespace(status_code=status_code, json=_json, text=text)


def test_list_requests_pages_movies_filters_declined_mismatched_and_dedupes(monkeypatch):
    monkeypatch.setattr(seerr_module, "logger", FakeLogger())
    page_one_rows = [
        {"status": 1, "type": "movie", "media": {"tmdbId": 101, "mediaType": "movie"}},
        {"status": 2, "type": "movie", "media": {"tmdbId": 102, "mediaType": "movie"}},
        {"status": DECLINED_STATUS, "type": "movie", "media": {"tmdbId": 999, "mediaType": "movie"}},
        {"status": 2, "type": "tv", "media": {"tmdbId": 888, "mediaType": "tv"}},
        {"status": 4, "type": "movie", "media": {"tmdbId": 101, "mediaType": "movie"}},
    ]
    filler_count = REQUEST_PAGE_SIZE - len(page_one_rows)
    for idx in range(filler_count):
        page_one_rows.append({"status": 5, "type": "movie", "media": {"tmdbId": 1000 + idx, "mediaType": "movie"}})

    page_two_rows = [
        {"status": 5, "type": "movie", "media": {"tmdbId": 102, "mediaType": "movie"}},
        {"status": 2, "type": "movie", "media": {"tmdbId": 205, "mediaType": "movie"}},
    ]
    total_results = REQUEST_PAGE_SIZE + len(page_two_rows)
    requests = FakeRequests(
        get_responses=[
            _make_response(200, {"pageInfo": {"results": total_results}, "results": page_one_rows}),
            _make_response(200, {"pageInfo": {"results": total_results}, "results": page_two_rows}),
        ]
    )
    seerr = Seerr(requests, {"url": "http://seerr.local/", "apikey": "key"})

    ids = seerr.list_requests("movie")

    assert requests.get_calls == [
        ("http://seerr.local/api/v1/request", {"take": REQUEST_PAGE_SIZE, "skip": 0, "mediaType": "movie"}, {"X-Api-Key": "key"}),
        ("http://seerr.local/api/v1/request", {"take": REQUEST_PAGE_SIZE, "skip": REQUEST_PAGE_SIZE, "mediaType": "movie"}, {"X-Api-Key": "key"}),
    ]
    assert (101, "tmdb") in ids
    assert (102, "tmdb") in ids
    assert (205, "tmdb") in ids
    assert (999, "tmdb") not in ids
    assert (888, "tmdb") not in ids
    assert ids.count((101, "tmdb")) == 1
    assert ids.count((102, "tmdb")) == 1
    assert len(ids) == 2 + filler_count + 1


def test_list_requests_shows_uses_tvdb_and_skips_missing_ids(monkeypatch):
    monkeypatch.setattr(seerr_module, "logger", FakeLogger())
    requests = FakeRequests(
        get_responses=[
            _make_response(
                200,
                {
                    "pageInfo": {"results": 5},
                    "results": [
                        {"status": 2, "type": "tv", "media": {"tvdbId": 789, "tmdbId": 456, "mediaType": "tv"}},
                        {"status": 5, "type": "tv", "media": {"tvdbId": None, "tmdbId": 457, "mediaType": "tv"}},
                        {"status": 1, "type": "tv", "media": {"tmdbId": 458, "mediaType": "tv"}},
                        {"status": DECLINED_STATUS, "type": "tv", "media": {"tvdbId": 790, "mediaType": "tv"}},
                        {"status": 2, "type": "movie", "media": {"tvdbId": 791, "mediaType": "movie"}},
                    ],
                },
            )
        ]
    )
    seerr = Seerr(requests, {"url": "http://seerr.local", "apikey": "key"})

    assert seerr.list_requests("tv") == [(789, "tvdb")]


def test_list_requests_connection_error_warns_and_raises_failed(monkeypatch):
    fake_logger = FakeLogger()
    monkeypatch.setattr(seerr_module, "logger", fake_logger)
    requests = FakeRequests(get_responses=[RequestsConnectionError("seerr unreachable")])
    seerr = Seerr(requests, {"url": "http://seerr.local", "apikey": "key"})

    with pytest.raises(Failed, match="Seerr Warning: Failed to read requests: seerr unreachable"):
        seerr.list_requests("movie")

    assert fake_logger.warning_messages == ["Seerr Warning: Failed to read requests: seerr unreachable"]


def test_list_requests_retry_error_unwraps_cause_warns_and_raises_failed(monkeypatch):
    fake_logger = FakeLogger()
    monkeypatch.setattr(seerr_module, "logger", fake_logger)
    future = Future()
    future.set_exception(RequestsConnectionError("seerr unreachable"))
    retry_error = RetryError(future)
    requests = FakeRequests(get_responses=[retry_error])
    seerr = Seerr(requests, {"url": "http://seerr.local", "apikey": "key"})

    with pytest.raises(Failed, match="Seerr Warning: Failed to read requests: seerr unreachable") as exc_info:
        seerr.list_requests("movie")

    assert exc_info.value.__cause__ is retry_error
    assert fake_logger.warning_messages == ["Seerr Warning: Failed to read requests: seerr unreachable"]


def test_list_requests_closed_port_with_real_requests_warns_and_raises_failed(monkeypatch):
    fake_logger = FakeLogger()
    monkeypatch.setattr(seerr_module, "logger", fake_logger)
    monkeypatch.setattr(Requests.get.retry, "wait", wait_none())
    monkeypatch.setattr(Requests.get.retry, "stop", stop_after_attempt(2))

    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]

    req = Requests.__new__(Requests)
    req.session = requests_lib.Session()
    try:
        seerr = Seerr(req, {"url": f"http://127.0.0.1:{port}", "apikey": "key"})
        with pytest.raises(Failed, match="Seerr Warning: Failed to read requests:") as exc_info:
            seerr.list_requests("movie")
    finally:
        req.session.close()

    assert isinstance(exc_info.value.__cause__, RetryError)
    assert len(fake_logger.warning_messages) == 1
    assert fake_logger.warning_messages[0].startswith("Seerr Warning: Failed to read requests:")
    assert "RetryError" not in fake_logger.warning_messages[0]


def test_list_requests_non_2xx_and_invalid_body_warn_and_raise_failed(monkeypatch):
    fake_logger = FakeLogger()
    monkeypatch.setattr(seerr_module, "logger", fake_logger)
    requests = FakeRequests(
        get_responses=[
            _make_response(503, {"message": "Service Unavailable"}),
            _make_response(200, {"pageInfo": {"results": 1}, "results": "not-a-list"}),
            _make_response(200, json_error=True, text="not json"),
        ]
    )
    seerr = Seerr(requests, {"url": "http://seerr.local", "apikey": "key"})

    with pytest.raises(Failed, match="Seerr Warning"):
        seerr.list_requests("movie")
    with pytest.raises(Failed, match="Seerr Warning"):
        seerr.list_requests("movie")
    with pytest.raises(Failed, match="Seerr Warning"):
        seerr.list_requests("movie")

    assert len(fake_logger.warning_messages) == 3
    assert all("Seerr Warning" in msg for msg in fake_logger.warning_messages)


def test_gather_ids_seerr_requests_filters_to_library_maps_without_missing(monkeypatch):
    monkeypatch.setattr(builder_module, "logger", FakeLogger())

    class FakeSeerr:
        def __init__(self, responses):
            self.responses = responses
            self.calls = []

        def list_requests(self, media_type):
            self.calls.append(media_type)
            return self.responses[media_type]

    fake_seerr = FakeSeerr(
        {
            "movie": [(101, "tmdb"), (202, "tmdb"), (303, "tmdb")],
            "tv": [(701, "tvdb"), (702, "tvdb")],
        }
    )

    movie_builder = object.__new__(CollectionBuilder)
    movie_builder.library = SimpleNamespace(Seerr=fake_seerr, is_movie=True, is_show=False, movie_map={101: [1], 303: [3]}, show_map={}, type="Movie")
    movie_builder.config = SimpleNamespace(Cache=None, get_service_lock=lambda _key: nullcontext())
    movie_builder.details = {"cache_builders": 0}
    movie_builder.Type = "Collection"
    movie_builder.missing_movies = []
    movie_builder.missing_shows = []

    assert movie_builder.gather_ids("seerr_requests", True) == [(101, "tmdb"), (303, "tmdb")]
    assert movie_builder.missing_movies == []
    assert movie_builder.missing_shows == []

    show_builder = object.__new__(CollectionBuilder)
    show_builder.library = SimpleNamespace(Seerr=fake_seerr, is_movie=False, is_show=True, movie_map={}, show_map={702: [7]}, type="Show")
    show_builder.config = SimpleNamespace(Cache=None, get_service_lock=lambda _key: nullcontext())
    show_builder.details = {"cache_builders": 0}
    show_builder.Type = "Collection"
    show_builder.missing_movies = []
    show_builder.missing_shows = []

    assert show_builder.gather_ids("seerr_requests", True) == [(702, "tvdb")]
    assert show_builder.missing_movies == []
    assert show_builder.missing_shows == []
    assert fake_seerr.calls == ["movie", "tv"]


def test_seerr_requests_builder_validation_and_registration():
    movie_builder = object.__new__(CollectionBuilder)
    movie_builder.library = SimpleNamespace(is_music=False)
    movie_builder.Type = "Collection"
    movie_builder.builders = []

    movie_builder._seerr("seerr_requests", True)
    assert movie_builder.builders == [("seerr_requests", True)]

    movie_builder.builders = []
    movie_builder._seerr("seerr_requests", False)
    assert movie_builder.builders == []

    music_builder = object.__new__(CollectionBuilder)
    music_builder.library = SimpleNamespace(is_music=True)
    music_builder.Type = "Collection"
    music_builder.builders = []

    with pytest.raises(BuilderValidationError, match="only supported for movie and show collections"):
        music_builder._seerr("seerr_requests", True)

    assert builder_module._service_lock_key("seerr_requests") == "seerr"
    assert "seerr_requests" in builder_module.all_builders
    assert "seerr_requests" in builder_module.overlay_attributes
    assert "seerr_requests" not in builder_module.music_attributes
    assert "seerr_requests" not in builder_module.playlist_attributes
    assert "seerr_requests" not in builder_module.parts_collection_valid


def _make_cached_seerr_builder(seerr_client, cache, *, is_movie, library_map):
    builder = object.__new__(CollectionBuilder)
    builder.library = SimpleNamespace(
        Seerr=seerr_client,
        is_movie=is_movie,
        is_show=not is_movie,
        movie_map=library_map if is_movie else {},
        show_map=library_map if not is_movie else {},
        type="Movie" if is_movie else "Show",
    )
    builder.config = SimpleNamespace(Cache=cache, get_service_lock=lambda _key: nullcontext())
    builder.details = {"cache_builders": 1}
    builder.Type = "Collection"
    builder.missing_movies = []
    builder.missing_shows = []
    return builder


def test_gather_ids_seerr_cache_builders_filters_per_library_and_picks_up_new_items(monkeypatch, tmp_path):
    monkeypatch.setattr(builder_module, "logger", FakeLogger())
    monkeypatch.setattr(seerr_module, "logger", FakeLogger())
    monkeypatch.setattr(cache_module, "logger", FakeLogger())

    cache = Cache(config_path=str(tmp_path / "config.yml"), expiration=30)
    try:
        movie_requests = FakeRequests(
            get_responses=[
                _make_response(
                    200,
                    {
                        "pageInfo": {"results": 3},
                        "results": [
                            {"status": 2, "type": "movie", "media": {"tmdbId": 1, "mediaType": "movie"}},
                            {"status": 2, "type": "movie", "media": {"tmdbId": 2, "mediaType": "movie"}},
                            {"status": 2, "type": "movie", "media": {"tmdbId": 3, "mediaType": "movie"}},
                        ],
                    },
                ),
                _make_response(
                    200,
                    {
                        "pageInfo": {"results": 2},
                        "results": [
                            {"status": 2, "type": "tv", "media": {"tvdbId": 701, "mediaType": "tv"}},
                            {"status": 2, "type": "tv", "media": {"tvdbId": 702, "mediaType": "tv"}},
                        ],
                    },
                ),
            ]
        )
        seerr_client = Seerr(movie_requests, {"url": "http://seerr-secret.local/", "apikey": "super-secret-api-key"})

        movies_map = {1: [10]}
        movies_builder = _make_cached_seerr_builder(seerr_client, cache, is_movie=True, library_map=movies_map)
        uhd_builder = _make_cached_seerr_builder(seerr_client, cache, is_movie=True, library_map={2: [20], 3: [30]})

        assert movies_builder.gather_ids("seerr_requests", True) == [(1, "tmdb")]
        assert uhd_builder.gather_ids("seerr_requests", True) == [(2, "tmdb"), (3, "tmdb")]
        assert movies_builder.missing_movies == []
        assert uhd_builder.missing_movies == []

        movies_map[2] = [12]
        assert movies_builder.gather_ids("seerr_requests", True) == [(1, "tmdb"), (2, "tmdb")]

        shows_builder = _make_cached_seerr_builder(seerr_client, cache, is_movie=False, library_map={701: [1]})
        anime_builder = _make_cached_seerr_builder(seerr_client, cache, is_movie=False, library_map={702: [2]})

        assert shows_builder.gather_ids("seerr_requests", True) == [(701, "tvdb")]
        assert anime_builder.gather_ids("seerr_requests", True) == [(702, "tvdb")]
        assert shows_builder.missing_shows == []
        assert anime_builder.missing_shows == []

        assert len(movie_requests.get_calls) == 2

        with sqlite3.connect(cache.cache_path) as conn:
            with closing(conn.cursor()) as cur:
                cached_types = [row[0] for row in cur.execute("SELECT list_type FROM list_cache").fetchall()]
        assert cached_types
        assert all("seerr-secret.local" not in entry and "super-secret-api-key" not in entry for entry in cached_types)
    finally:
        cache.close()


def test_gather_ids_seerr_cache_builders_isolates_servers_and_api_keys(monkeypatch, tmp_path):
    monkeypatch.setattr(builder_module, "logger", FakeLogger())
    monkeypatch.setattr(seerr_module, "logger", FakeLogger())
    monkeypatch.setattr(cache_module, "logger", FakeLogger())

    cache = Cache(config_path=str(tmp_path / "config.yml"), expiration=30)
    try:
        requests_a = FakeRequests(
            get_responses=[
                _make_response(200, {"pageInfo": {"results": 1}, "results": [{"status": 2, "type": "movie", "media": {"tmdbId": 10, "mediaType": "movie"}}]}),
            ]
        )
        requests_b = FakeRequests(
            get_responses=[
                _make_response(200, {"pageInfo": {"results": 1}, "results": [{"status": 2, "type": "movie", "media": {"tmdbId": 20, "mediaType": "movie"}}]}),
            ]
        )
        requests_c = FakeRequests(
            get_responses=[
                _make_response(200, {"pageInfo": {"results": 1}, "results": [{"status": 2, "type": "movie", "media": {"tmdbId": 30, "mediaType": "movie"}}]}),
            ]
        )

        seerr_a = Seerr(requests_a, {"url": "http://seerr-a.local", "apikey": "key-1"})
        seerr_b = Seerr(requests_b, {"url": "http://seerr-b.local", "apikey": "key-1"})
        seerr_c = Seerr(requests_c, {"url": "http://seerr-a.local", "apikey": "key-2"})

        shared_map = {10: [1], 20: [2], 30: [3]}
        builder_a = _make_cached_seerr_builder(seerr_a, cache, is_movie=True, library_map=shared_map)
        builder_b = _make_cached_seerr_builder(seerr_b, cache, is_movie=True, library_map=shared_map)
        builder_c = _make_cached_seerr_builder(seerr_c, cache, is_movie=True, library_map=shared_map)
        missing_seerr_builder = _make_cached_seerr_builder(None, cache, is_movie=True, library_map=shared_map)

        assert builder_a.gather_ids("seerr_requests", True) == [(10, "tmdb")]
        assert builder_b.gather_ids("seerr_requests", True) == [(20, "tmdb")]
        assert builder_c.gather_ids("seerr_requests", True) == [(30, "tmdb")]
        assert len(requests_a.get_calls) == 1
        assert len(requests_b.get_calls) == 1
        assert len(requests_c.get_calls) == 1

        with pytest.raises(ServiceError, match="requires Seerr to be configured"):
            missing_seerr_builder.gather_ids("seerr_requests", True)
    finally:
        cache.close()
