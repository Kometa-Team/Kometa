from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest
from tenacity import wait_none

from modules import tvdb
from modules.util import Failed


def _make_tvdb(response_status, content=b"<html></html>"):
    """Build a TVDb instance whose underlying requests.get returns the chosen status."""
    fake_response = SimpleNamespace(
        status_code=response_status,
        reason="Mocked",
        content=content,
    )
    fake_requests = SimpleNamespace(get=MagicMock(return_value=fake_response))
    return tvdb.TVDb(requests=fake_requests, cache=None, tvdb_language="eng", expiration=60)


def test_notfound_is_failed_subclass():
    # Callers that want to keep catching every TVDb failure as Failed should still work.
    assert issubclass(tvdb.NotFound, Failed)


@pytest.mark.parametrize(("exception", "attempt_number", "expected_wait"), [(tvdb.TVDbEmptyResponse("https://example.com", 202), 1, 1), (tvdb.TVDbEmptyResponse("https://example.com", 202), 2, 2), (tvdb.TVDbServerError("(503) Mocked"), 1, 10)])
def test_tvdb_wait_depends_on_failure_type(exception, attempt_number, expected_wait):
    retry_state = SimpleNamespace(outcome=SimpleNamespace(exception=lambda: exception), attempt_number=attempt_number)

    assert tvdb._tvdb_wait(retry_state) == expected_wait


def test_get_request_raises_notfound_on_4xx():
    t = _make_tvdb(404)
    with pytest.raises(tvdb.NotFound):
        t.get_request("https://www.thetvdb.com/dereferrer/series/463160")


def test_get_request_raises_failed_on_5xx(monkeypatch):
    # Suppress tenacity's wait so the 6-retry loop finishes instantly.
    monkeypatch.setattr("time.sleep", lambda _: None)
    t = _make_tvdb(503)
    with pytest.raises(Failed) as excinfo:
        t.get_request("https://www.thetvdb.com/dereferrer/series/81189")
    # Must not be the NotFound subclass — 5xx is treated as transient.
    assert not isinstance(excinfo.value, tvdb.NotFound)
    assert t.requests.get.call_count == 6


def test_tvdbobj_init_propagates_notfound_for_stale_id():
    t = _make_tvdb(404)
    with pytest.raises(tvdb.NotFound) as excinfo:
        tvdb.TVDbObj(t, 463160, is_movie=False, ignore_cache=True)
    assert "463160" in str(excinfo.value)
    assert "No Series found" in str(excinfo.value)


def test_empty_response_exhaustion_includes_url_and_status(monkeypatch):
    url = "https://www.thetvdb.com/dereferrer/series/81189"
    t = _make_tvdb(202, content=b"")
    monkeypatch.setattr(tvdb.TVDb.get_request.retry, "wait", wait_none())

    with pytest.raises(tvdb.Unavailable) as excinfo:
        t.get_request(url)

    assert url in str(excinfo.value)
    assert "HTTP 202" in str(excinfo.value)
    assert "after 3 attempt(s)" in str(excinfo.value)
    assert t.requests.get.call_count == 3
    assert t._empty_response_failures == 1
    assert t._empty_response_circuit_open is False


def test_two_distinct_exhausted_empty_responses_open_circuit(monkeypatch):
    t = _make_tvdb(200, content=b"")
    monkeypatch.setattr(tvdb.TVDb.get_request.retry, "wait", wait_none())

    with pytest.raises(tvdb.Unavailable, match="empty document"):
        t.get_request("https://www.thetvdb.com/dereferrer/series/1")

    with pytest.raises(tvdb.Unavailable, match="circuit opened after 2 distinct URLs"):
        t.get_request("https://www.thetvdb.com/dereferrer/series/2")

    assert t.requests.get.call_count == 6
    assert t._empty_response_circuit_open is True

    with pytest.raises(tvdb.CircuitOpen, match="remainder of this run"):
        t.get_request("https://www.thetvdb.com/dereferrer/series/3")

    assert t.requests.get.call_count == 6


def test_exhausted_empty_url_fails_fast_when_repeated(monkeypatch):
    url = "https://www.thetvdb.com/dereferrer/series/1"
    t = _make_tvdb(200, content=b"")
    monkeypatch.setattr(tvdb.TVDb.get_request.retry, "wait", wait_none())

    with pytest.raises(tvdb.Unavailable, match="empty document"):
        t.get_request(url)
    with pytest.raises(tvdb.Unavailable, match="already exhausted"):
        t.get_request(url)

    assert t.requests.get.call_count == 3
    assert t._empty_response_failures == 1
    assert t._empty_response_circuit_open is False


def test_usable_response_resets_empty_response_streak(monkeypatch):
    t = _make_tvdb(202, content=b"")
    usable_response = SimpleNamespace(status_code=200, reason="OK", content=b"<html></html>")
    t.requests.get.side_effect = [t.requests.get.return_value] * 3 + [usable_response]
    monkeypatch.setattr(tvdb.TVDb.get_request.retry, "wait", wait_none())

    with pytest.raises(tvdb.Unavailable):
        t.get_request("https://www.thetvdb.com/dereferrer/series/1")

    t.get_request("https://www.thetvdb.com/dereferrer/series/2")

    assert t._empty_response_failures == 0
    assert t._empty_response_circuit_open is False


def test_circuit_open_propagates_from_url_lookup(monkeypatch):
    monkeypatch.setattr(tvdb, "logger", MagicMock())
    t = _make_tvdb(200)
    t._empty_response_failures = tvdb.empty_response_circuit_threshold
    t._empty_response_circuit_open = True

    with pytest.raises(tvdb.CircuitOpen):
        t.get_id_from_url("https://www.thetvdb.com/series/example")

    t.requests.get.assert_not_called()


_MOVIE_HTML = b"<html><body><li><strong>TheTVDB.com Movie ID</strong><span>107</span></li><a href='https://www.themoviedb.org/movie/120'>TheMovieDB.com</a><a href='https://www.imdb.com/title/tt0120737/'>IMDB</a></body></html>"


@pytest.mark.parametrize("movie_id", ["107", 107])
def test_get_tvdb_ids_movie_numeric_id_fetches_dereferrer_page(monkeypatch, movie_id):
    monkeypatch.setattr(tvdb, "logger", MagicMock())
    t = _make_tvdb(200, content=_MOVIE_HTML)

    ids = t.get_tvdb_ids("tvdb_movie", movie_id)

    assert ids == [(120, "tmdb")]
    t.requests.get.assert_called_once()
    assert t.requests.get.call_args.args[0] == "https://www.thetvdb.com/dereferrer/movie/107"


def test_get_tvdb_ids_movie_url_survives_repeated_runs_with_cache(monkeypatch):
    monkeypatch.setattr(tvdb, "logger", MagicMock())
    stored = {}

    class FakeTvdbMapCache:
        def query_tvdb_map(self, tvdb_url, expiration):
            return (stored[tvdb_url], False) if tvdb_url in stored else (None, None)

        def update_tvdb_map(self, expired, tvdb_url, tvdb_id, expiration):
            stored[tvdb_url] = tvdb_id

    t = _make_tvdb(200, content=_MOVIE_HTML)
    t.cache = FakeTvdbMapCache()
    movie_url = "https://www.thetvdb.com/movies/the-lord-of-the-rings-the-fellowship-of-the-ring"

    first_ids = t.get_tvdb_ids("tvdb_movie", movie_url)
    second_ids = t.get_tvdb_ids("tvdb_movie", movie_url)

    assert first_ids == [(120, "tmdb")]
    assert second_ids == [(120, "tmdb")]
    assert stored == {}
