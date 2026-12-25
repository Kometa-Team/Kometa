"""Tests for modules/imdb.py -- focused on parental_guide edge cases."""

import gzip
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest
from requests.exceptions import JSONDecodeError

from modules.imdb import IMDb, graphql_url, service_url
from modules.util import DatasetUnavailable, Failed
from tests.factories import make_offline_imdb


def make_imdb(graph_response, service_response=None):
    """Return a minimal IMDb instance with _graph_request mocked to return graph_response.

    By default the service response is empty so existing tests exercise the GraphQL fallback.
    """
    imdb = IMDb(requests=MagicMock(), cache=None, default_dir="/tmp")
    imdb._graph_request = MagicMock(return_value=graph_response)
    imdb._service_request = MagicMock(return_value=service_response)
    return imdb


# ---------------------------------------------------------------------------
# IMDb GraphQL request handling
# ---------------------------------------------------------------------------


class TestGraphRequest:

    def test_sends_imdb_web_client_header(self):
        requests = MagicMock()
        response = MagicMock(status_code=200)
        response.json.return_value = {"data": {"result": "ok"}}
        requests.post.return_value = response
        imdb = IMDb(requests=requests, cache=None, default_dir="/tmp")
        payload = {"query": "{ result }"}

        assert imdb._graph_request(payload) == {"data": {"result": "ok"}}
        requests.post.assert_called_once_with(
            graphql_url,
            headers={
                "content-type": "application/json",
                "x-imdb-client-name": "imdb-web-next",
            },
            json=payload,
        )

    def test_http_error_raises_contextual_imdb_error(self):
        requests = MagicMock()
        response = MagicMock(status_code=403)
        requests.post.return_value = response
        imdb = IMDb(requests=requests, cache=None, default_dir="/tmp")

        with pytest.raises(Failed, match="IMDb Error: GraphQL request failed with HTTP 403"):
            imdb._graph_request({"query": "{ result }"})

        response.json.assert_not_called()

    def test_non_json_response_raises_contextual_imdb_error(self):
        requests = MagicMock()
        response = MagicMock(status_code=200)
        response.json.side_effect = JSONDecodeError("Expecting value", "<html>", 0)
        requests.post.return_value = response
        imdb = IMDb(requests=requests, cache=None, default_dir="/tmp")

        with pytest.raises(Failed, match="IMDb Error: GraphQL request returned a non-JSON response"):
            imdb._graph_request({"query": "{ result }"})


# ---------------------------------------------------------------------------
# Regression: demonstrate the bugs that existed before the fix
# ---------------------------------------------------------------------------


def test_parental_guide_none_response_pre_fix_raises_attribute_error():
    """Phase 1 regression: .get() on None raised AttributeError before the fix.

    The original broken line was:
        (self._graph_request(...).get("data") or {})...
    which explodes when _graph_request returns None.
    """
    result = None
    with pytest.raises(AttributeError):
        (result.get("data") or {}).get("title", {})


def test_parental_guide_null_title_pre_fix_raises_attribute_error():
    """Phase 2 regression: .get("title", {}) returns None when title key exists
    but its value is null -- causing AttributeError on the next .get() call.

    IMDb returns {"data": {"title": null}} for IDs that do not exist in their DB
    (e.g. an item whose only Plex GUIDs are tmdb:// or tvdb://).
    """
    response = {"data": {"title": None}}
    with pytest.raises(AttributeError):
        (response.get("data") or {}).get("title", {}).get("parentsGuide", {})


# ---------------------------------------------------------------------------
# Fix: _graph_request returns None (network/auth failure or empty response)
# ---------------------------------------------------------------------------


def test_parental_guide_none_response_raises_failed():
    """When _graph_request returns None, parental_guide raises Failed (not AttributeError)
    so operations.py can catch it and skip the item gracefully."""
    imdb = make_imdb(graph_response=None)
    with pytest.raises(Failed, match="No Parental Guide Found"):
        imdb.parental_guide("tt9999999")


def test_parental_guide_none_response_does_not_raise_attribute_error():
    """The fix must not let AttributeError escape when _graph_request returns None."""
    imdb = make_imdb(graph_response=None)
    with pytest.raises(Exception) as exc_info:
        imdb.parental_guide("tt9999999")
    assert not isinstance(exc_info.value, AttributeError), "AttributeError escaped -- the None guard is missing"


# ---------------------------------------------------------------------------
# Fix: IMDb returns {"data": {"title": null}} for unknown IDs
# ---------------------------------------------------------------------------


def test_parental_guide_null_title_raises_failed():
    """When IMDb returns null for the title (ID not in their DB), parental_guide
    raises Failed so operations.py skips the item gracefully."""
    imdb = make_imdb(graph_response={"data": {"title": None}})
    with pytest.raises(Failed, match="No Parental Guide Found"):
        imdb.parental_guide("tt9999999")


def test_parental_guide_null_title_does_not_raise_attribute_error():
    """The fix must not let AttributeError escape for a null title response."""
    imdb = make_imdb(graph_response={"data": {"title": None}})
    with pytest.raises(Exception) as exc_info:
        imdb.parental_guide("tt9999999")
    assert not isinstance(exc_info.value, AttributeError), "AttributeError escaped -- the null title guard is missing"


# ---------------------------------------------------------------------------
# Fix: IMDb returns {"data": {"title": {"parentsGuide": null}}}
# ---------------------------------------------------------------------------


def test_parental_guide_null_parents_guide_raises_failed():
    """When the title exists but parentsGuide is null, parental_guide raises Failed."""
    imdb = make_imdb(graph_response={"data": {"title": {"parentsGuide": None}}})
    with pytest.raises(Failed, match="No Parental Guide Found"):
        imdb.parental_guide("tt9999999")


def test_parental_guide_null_parents_guide_does_not_raise_attribute_error():
    """The fix must not let AttributeError escape for a null parentsGuide response."""
    imdb = make_imdb(graph_response={"data": {"title": {"parentsGuide": None}}})
    with pytest.raises(Exception) as exc_info:
        imdb.parental_guide("tt9999999")
    assert not isinstance(exc_info.value, AttributeError), "AttributeError escaped -- the null parentsGuide guard is missing"


# ---------------------------------------------------------------------------
# Happy path: valid response with parental guide data
# ---------------------------------------------------------------------------


def test_parental_guide_valid_response():
    """A well-formed GraphQL response returns the expected parental dict."""
    graph_response = {
        "data": {
            "title": {
                "parentsGuide": {
                    "categories": [
                        {"category": {"text": "Violence & Gore"}, "severity": {"text": "Moderate"}},
                        {"category": {"text": "Profanity"}, "severity": {"text": "Mild"}},
                    ]
                }
            }
        }
    }
    imdb = make_imdb(graph_response=graph_response)
    result = imdb.parental_guide("tt1234567")
    assert result.get("Violence") == "Moderate"
    assert result.get("Profanity") == "Mild"


# ---------------------------------------------------------------------------
# Edge case: empty categories list
# ---------------------------------------------------------------------------


def test_parental_guide_empty_categories_raises_failed():
    """An empty categories list (title exists but no guide data) raises Failed."""
    graph_response = {"data": {"title": {"parentsGuide": {"categories": []}}}}
    imdb = make_imdb(graph_response=graph_response)
    with pytest.raises(Failed, match="No Parental Guide Found"):
        imdb.parental_guide("tt0000000")


# ---------------------------------------------------------------------------
# Service-backed parental guide
# ---------------------------------------------------------------------------


def test_parental_guide_prefers_service():
    """When the Kometa IMDb Service returns parental guide data, use it."""
    service_response = {
        "imdb_id": "tt1234567",
        "parental_guide": {
            "Nudity": "Mild",
            "Violence": "Moderate",
            "Profanity": "Severe",
            "Alcohol": "Mild",
            "Frightening": "Moderate",
        },
    }
    imdb = make_imdb(graph_response={"data": {"title": {"parentsGuide": {"categories": []}}}}, service_response=service_response)
    result = imdb.parental_guide("tt1234567")
    assert result.get("Nudity") == "Mild"
    assert result.get("Violence") == "Moderate"
    assert result.get("Profanity") == "Severe"
    assert result.get("Alcohol") == "Mild"
    assert result.get("Frightening") == "Moderate"
    imdb._graph_request.assert_not_called()


def test_parental_guide_fills_missing_service_categories_with_none():
    """The service only returns categories that have values; missing ones are filled with None."""
    service_response = {"imdb_id": "tt1234567", "parental_guide": {"Violence": "Severe"}}
    imdb = make_imdb(graph_response=None, service_response=service_response)
    result = imdb.parental_guide("tt1234567")
    assert result.get("Violence") == "Severe"
    assert result.get("Nudity") is None
    assert result.get("Profanity") is None
    assert result.get("Alcohol") is None
    assert result.get("Frightening") is None


def test_parental_guide_falls_back_to_graphql_when_service_empty():
    """When the service returns no parental guide data, fall back to GraphQL."""
    graph_response = {"data": {"title": {"parentsGuide": {"categories": [{"category": {"text": "Violence & Gore"}, "severity": {"text": "Moderate"}}]}}}}
    imdb = make_imdb(graph_response=graph_response, service_response={"imdb_id": "tt1234567", "parental_guide": {}})
    result = imdb.parental_guide("tt1234567")
    assert result.get("Violence") == "Moderate"
    imdb._graph_request.assert_called_once()


def test_parental_guide_falls_back_to_graphql_when_service_unavailable():
    """When the service raises Failed, fall back to GraphQL."""
    graph_response = {"data": {"title": {"parentsGuide": {"categories": [{"category": {"text": "Profanity"}, "severity": {"text": "Mild"}}]}}}}
    imdb = make_imdb(graph_response=graph_response)
    imdb._service_request = MagicMock(side_effect=Failed("IMDb Service Error: 503"))
    result = imdb.parental_guide("tt1234567")
    assert result.get("Profanity") == "Mild"
    assert imdb._service_available is False


# ---------------------------------------------------------------------------
# validate_imdb: imdb_watchlist user ID format support (#3091)
#
# IMDb stopped showing ur######## IDs in their UI. Users now see p.xxxxxxx
# in watchlist URLs. These tests cover both formats as bare IDs and full URLs.
# ---------------------------------------------------------------------------


class TestValidateImdbWatchlist:

    def _imdb(self):
        return make_imdb(graph_response={})

    # --- ur######## (classic numeric format) ---

    def test_ur_bare_id_accepted(self):
        """Classic ur######## bare ID is still valid."""
        result = self._imdb().validate_imdb("Test", "imdb_watchlist", "ur64054558")
        assert result[0]["user_id"] == "ur64054558"

    def test_ur_full_url_extracted(self):
        """Full watchlist URL containing a ur######## ID is parsed correctly."""
        result = self._imdb().validate_imdb("Test", "imdb_watchlist", "https://www.imdb.com/user/ur64054558/watchlist")
        assert result[0]["user_id"] == "ur64054558"

    # --- p.xxxxxxx (new format) ---

    def test_p_hashed_bare_id_accepted(self):
        """Hashed p.xxxxxxx ID (most accounts) is accepted."""
        result = self._imdb().validate_imdb("Test", "imdb_watchlist", "p.fl6ssgsolkgcctcuxapgh6chsa")
        assert result[0]["user_id"] == "p.fl6ssgsolkgcctcuxapgh6chsa"

    def test_p_readable_bare_id_accepted(self):
        """Human-readable p.<name> ID (older accounts) is accepted."""
        result = self._imdb().validate_imdb("Test", "imdb_watchlist", "p.colneedham")
        assert result[0]["user_id"] == "p.colneedham"

    def test_p_hashed_full_url_extracted(self):
        """Full watchlist URL with hashed p.xxxxxxx ID is parsed correctly."""
        result = self._imdb().validate_imdb("Test", "imdb_watchlist", "https://www.imdb.com/user/p.fl6ssgsolkgcctcuxapgh6chsa/watchlist")
        assert result[0]["user_id"] == "p.fl6ssgsolkgcctcuxapgh6chsa"

    def test_p_readable_full_url_extracted(self):
        """Full watchlist URL with readable p.<name> ID is parsed correctly."""
        result = self._imdb().validate_imdb("Test", "imdb_watchlist", "https://www.imdb.com/user/p.colneedham/watchlist")
        assert result[0]["user_id"] == "p.colneedham"

    # --- invalid input ---

    def test_invalid_format_raises_failed(self):
        """Unrecognised format raises Failed mentioning both valid formats."""
        with pytest.raises(Failed, match="ur########"):
            self._imdb().validate_imdb("Test", "imdb_watchlist", "abc12345")

    def test_ur_non_numeric_suffix_raises_failed(self):
        """ur prefix without a numeric suffix is rejected."""
        with pytest.raises(Failed, match="ur########"):
            self._imdb().validate_imdb("Test", "imdb_watchlist", "urnothex")

    # --- non-string inputs (regression: str-coercion on .strip()) ---

    def test_numeric_user_id_in_dict_doesnt_crash_with_attribute_error(self):
        """YAML can deserialize a bare numeric id as int. The validator used to crash with
        `AttributeError: 'int' object has no attribute 'strip'` before main_data was
        wrapped in `str(...)`. The numeric id is invalid (no ur/p. prefix) so a clean
        Failed is the expected outcome — the point is that we don't `AttributeError`.
        """
        with pytest.raises(Failed, match="ur########"):
            self._imdb().validate_imdb("Test", "imdb_watchlist", [{"user_id": 64054558}])

    def test_numeric_id_wrapped_in_ur_string_via_stringification(self):
        """When the user provides a dict with a string ur######## id, the str() coercion
        is a no-op and the value passes through unchanged.
        """
        result = self._imdb().validate_imdb("Test", "imdb_watchlist", [{"user_id": "ur64054558"}])
        assert result[0]["user_id"] == "ur64054558"


# ---------------------------------------------------------------------------
# Service-backed rating / genre / episode-rating lookups
# ---------------------------------------------------------------------------


def make_imdb_service(service_responses, raise_failed=None, graph_response=None, post_responses=None, post_raise=None):
    """Return an IMDb instance with service calls mocked by endpoint path.

    Args:
        service_responses: dict mapping GET endpoint path to JSON response.
        raise_failed: optional GET endpoint path that will raise Failed when requested.
        graph_response: optional response for _graph_request.
        post_responses: dict mapping POST endpoint path to JSON response.
        post_raise: optional POST endpoint path that will raise Failed when requested.
    """
    imdb = IMDb(requests=MagicMock(), cache=None, default_dir="/tmp")

    def _fake_service_request(endpoint, not_found_ok=False):
        if raise_failed and endpoint == raise_failed:
            raise Failed("IMDb Service Error: 503")
        return service_responses.get(endpoint, {})

    def _fake_service_post(endpoint, body, not_found_ok=False):
        if post_raise and endpoint == post_raise:
            raise Failed("IMDb Service Error: 503")
        if post_responses and endpoint in post_responses:
            payload = post_responses[endpoint]
            return payload(body) if callable(payload) else payload
        return {}

    imdb._service_request = MagicMock(side_effect=_fake_service_request)
    imdb._service_post = MagicMock(side_effect=_fake_service_post)
    imdb._graph_request = MagicMock(return_value=graph_response)
    return imdb


def _ratings_batch(results, not_found=None):
    return {"field": "ratings", "results": results, "not_found": not_found or []}


def _genre_batch(results, not_found=None):
    return {"field": "genres", "results": results, "not_found": not_found or []}


def test_get_rating_returns_average_rating():
    imdb = make_imdb_service({}, post_responses={"ratings": _ratings_batch({"tt0111161": {"tconst": "tt0111161", "averageRating": 9.3, "numVotes": 100}})})
    imdb.cache_library_ratings(["tt0111161"])
    assert imdb.get_rating("tt0111161") == 9.3
    imdb._service_post.assert_called_once_with("ratings", {"imdb_ids": ["tt0111161"]})
    imdb._service_request.assert_not_called()


def test_get_rating_blank_id_returns_none():
    imdb = make_imdb_service({})
    assert imdb.get_rating("") is None
    assert imdb.get_rating(None) is None
    imdb._service_post.assert_not_called()


def test_get_rating_falls_back_to_tsv_on_service_failure():
    imdb = make_imdb_service({}, post_raise="ratings")
    imdb._ratings = {"tt0111161": "8.7"}
    imdb.cache_library_ratings(["tt0111161"])
    assert imdb.get_rating("tt0111161") == "8.7"
    assert imdb._service_available is False


def test_get_rating_service_failure_uses_tsv_for_later_calls():
    imdb = make_imdb_service({}, post_raise="ratings")
    imdb._ratings = {"tt0111161": "8.7", "tt0068646": "9.2"}
    imdb.cache_library_ratings(["tt0111161"])
    # After the batch failure, service flag is False; a later lookup skips the service.
    assert imdb.get_rating("tt0068646") == "9.2"
    assert imdb._service_post.call_count == 1


def test_get_genres_returns_genre_list():
    imdb = make_imdb_service({}, post_responses={"genre": _genre_batch({"tt0111161": {"tconst": "tt0111161", "genres": ["Drama", "Crime"]}})})
    imdb.cache_library_genres(["tt0111161"])
    assert imdb.get_genres("tt0111161") == ["Drama", "Crime"]
    imdb._service_post.assert_called_once_with("genre", {"imdb_ids": ["tt0111161"]})
    imdb._service_request.assert_not_called()
    imdb.requests.get_stream.assert_not_called()


def test_get_genres_splits_comma_string():
    imdb = make_imdb_service({}, post_responses={"genre": _genre_batch({"tt0111161": {"genres": "Drama,Crime"}})})
    imdb.cache_library_genres(["tt0111161"])
    assert imdb.get_genres("tt0111161") == ["Drama", "Crime"]
    imdb._service_post.assert_called_once_with("genre", {"imdb_ids": ["tt0111161"]})


def test_get_genres_blank_id_returns_empty_list():
    imdb = make_imdb_service({})
    assert imdb.get_genres("") == []
    assert imdb.get_genres(None) == []
    imdb._service_post.assert_not_called()


def test_get_genres_missing_genres_returns_empty_list():
    imdb = make_imdb_service({}, post_responses={"genre": _genre_batch({"tt0111161": {"tconst": "tt0111161"}}, not_found=["tt0000000"])})
    imdb.cache_library_genres(["tt0111161", "tt0000000"])
    assert imdb.get_genres("tt0111161") == []
    assert imdb.get_genres("tt0000000") == []
    imdb._service_post.assert_called_once_with("genre", {"imdb_ids": ["tt0111161", "tt0000000"]})


def test_get_genres_falls_back_to_tsv_on_service_failure():
    imdb = make_imdb_service({}, post_raise="genre")
    imdb._genres = {"tt0111161": ["Drama", "Crime"]}
    imdb.cache_library_genres(["tt0111161"])
    assert imdb.get_genres("tt0111161") == ["Drama", "Crime"]
    assert imdb._service_available is False


def test_get_genres_service_failure_uses_tsv_for_later_calls():
    imdb = make_imdb_service({}, post_raise="genre")
    imdb._genres = {"tt0111161": ["Drama", "Crime"], "tt0068646": ["Crime", "Drama"]}
    imdb.cache_library_genres(["tt0111161"])
    # After the batch failure, service flag is False; a later lookup skips the service.
    assert imdb.get_genres("tt0068646") == ["Crime", "Drama"]
    assert imdb._service_post.call_count == 1


def test_get_episode_rating_returns_rating():
    imdb = make_imdb_service(
        {
            "episode-ratings/tt0096697": {
                "parentTconst": "tt0096697",
                "total_episodes": 760,
                "seasons": {"5": {"12": {"tconst": "tt0701055", "averageRating": 8.1, "numVotes": 3826}}},
            }
        }
    )
    assert imdb.get_episode_rating("tt0096697", 5, 12) == 8.1


def test_get_episode_rating_caches_batch_result():
    imdb = make_imdb_service(
        {
            "episode-ratings/tt0096697": {
                "parentTconst": "tt0096697",
                "total_episodes": 760,
                "seasons": {
                    "5": {
                        "12": {"tconst": "tt0701055", "averageRating": 8.1, "numVotes": 3826},
                        "13": {"tconst": "tt0701173", "averageRating": 9.1, "numVotes": 6598},
                    }
                },
            }
        }
    )
    imdb.get_episode_rating("tt0096697", 5, 12)
    imdb.get_episode_rating("tt0096697", 5, 13)
    imdb._service_request.assert_called_once_with("episode-ratings/tt0096697", not_found_ok=True)


def test_get_episode_rating_missing_show_returns_none():
    imdb = make_imdb_service({"episode-ratings/tt0000000": None})
    assert imdb.get_episode_rating("tt0000000", 1, 1) is None


def test_get_episode_rating_missing_episode_returns_none():
    imdb = make_imdb_service(
        {
            "episode-ratings/tt0096697": {
                "parentTconst": "tt0096697",
                "total_episodes": 760,
                "seasons": {"5": {"12": {"tconst": "tt0701055", "averageRating": 8.1, "numVotes": 3826}}},
            }
        }
    )
    assert imdb.get_episode_rating("tt0096697", 99, 99) is None


def test_get_episode_rating_blank_id_returns_none():
    imdb = make_imdb_service({})
    assert imdb.get_episode_rating("", 1, 1) is None
    assert imdb.get_episode_rating(None, 1, 1) is None


def test_get_episode_rating_falls_back_to_tsv_on_service_failure():
    imdb = make_imdb_service({}, raise_failed="episode-ratings/tt0096697")
    imdb._episode_ratings = {"tt0096697": {"5": {"12": "8.1"}}}
    assert imdb.get_episode_rating("tt0096697", 5, 12) == "8.1"
    assert imdb._service_available is False


def test_get_rating_non_dict_response_returns_none_without_crash():
    # The IMDb service unexpectedly answering with a non-object body (e.g. a bare list)
    # must not raise AttributeError from calling .get() on it.
    imdb = make_imdb_service({}, post_responses={"ratings": ["unexpected", "list", "response"]})
    imdb.cache_library_ratings(["tt0111161"])
    assert imdb.get_rating("tt0111161") is None
    assert imdb._service_available is True


def test_get_genres_non_dict_response_returns_empty_list():
    # The IMDb service unexpectedly answering with a non-object body (e.g. a bare list)
    # must not raise AttributeError from calling .get() on it.
    imdb = make_imdb_service({}, post_responses={"genre": ["unexpected", "list", "response"]})
    imdb.cache_library_genres(["tt0111161"])
    assert imdb.get_genres("tt0111161") == []
    assert imdb._service_available is True


def test_get_episode_rating_non_dict_response_returns_none():
    imdb = make_imdb_service({"episode-ratings/tt0096697": ["unexpected", "list", "response"]})
    assert imdb.get_episode_rating("tt0096697", 5, 12) is None


def test_get_episode_rating_non_dict_seasons_returns_none():
    imdb = make_imdb_service({"episode-ratings/tt0096697": {"seasons": "unexpected-string"}})
    assert imdb.get_episode_rating("tt0096697", 5, 12) is None


def test_get_rating_falls_back_on_non_http_failure():
    """Non-HTTP failures (connection errors, timeouts) should also trigger TSV fallback."""
    imdb = IMDb(requests=MagicMock(), cache=None, default_dir="/tmp")
    imdb.requests.post.side_effect = ConnectionError("Connection refused")
    imdb._ratings = {"tt0111161": "8.7"}
    imdb.cache_library_ratings(["tt0111161"])
    assert imdb.get_rating("tt0111161") == "8.7"
    assert imdb._service_available is False


def test_get_rating_reads_fresh_cache_without_calling_the_service(tmp_path):
    import modules.cache as cache_module
    from modules.cache import Cache
    from tests.conftest import FakeLogger

    cache_module.logger = FakeLogger()
    cache = Cache(str(tmp_path / "config.yml"), expiration=60)
    cache.update_imdb_ratings({"tt0111161": 9.3, "tt0000000": None}, expiration=60)
    imdb = IMDb(requests=MagicMock(), cache=cache, default_dir=str(tmp_path))
    imdb._service_post = MagicMock(side_effect=AssertionError("fresh ratings must not be fetched"))

    assert imdb.get_rating("tt0111161") == 9.3
    assert imdb.get_rating("tt0000000") is None
    assert imdb.get_rating("tt0111161") == 9.3
    imdb._service_post.assert_not_called()


def test_library_ratings_batch_misses_and_reuse_until_expired(tmp_path):
    import sqlite3
    from datetime import datetime, timedelta

    import modules.cache as cache_module
    from modules.cache import Cache
    from modules.imdb import ratings_batch_max
    from tests.conftest import FakeLogger

    cache_module.logger = FakeLogger()
    cache = Cache(str(tmp_path / "config.yml"), expiration=60)
    imdb = IMDb(requests=MagicMock(), cache=cache, default_dir=str(tmp_path))
    calls = []

    def post(endpoint, body, not_found_ok=False):
        assert endpoint == "ratings"
        calls.append(list(body["imdb_ids"]))
        return _ratings_batch(
            {imdb_id: {"averageRating": 8.0, "numVotes": 10} for imdb_id in body["imdb_ids"] if not imdb_id.endswith("0000000")},
            not_found=[imdb_id for imdb_id in body["imdb_ids"] if imdb_id.endswith("0000000")],
        )

    imdb._service_post = post
    ids = [f"tt{i:07d}" for i in range(ratings_batch_max + 1)]
    ids.append(ids[0])
    imdb.cache_library_ratings(ids)

    assert [len(chunk) for chunk in calls] == [ratings_batch_max, 1]
    assert imdb.get_rating("tt0000001") == 8.0
    assert imdb.get_rating("tt0000000") is None
    assert len(calls) == 2

    imdb._direct_ratings.clear()
    imdb.cache_library_ratings(["tt0000001", "tt0000000"])
    assert len(calls) == 2

    old = (datetime.now() - timedelta(days=61)).strftime("%Y-%m-%d")
    with sqlite3.connect(cache.cache_path) as conn:
        conn.execute("UPDATE imdb_ratings SET expiration_date = ?", (old,))
    imdb._direct_ratings.clear()
    imdb.cache_library_ratings(["tt0000001", "tt0000000"])
    assert len(calls) == 3
    assert calls[2] == ["tt0000001", "tt0000000"]


def test_rating_miss_outside_the_bulk_pass_does_not_post_one_id():
    imdb = make_imdb_service(
        {},
        post_responses={"ratings": _ratings_batch({"tt0068646": {"averageRating": 9.2}, "tt0133093": {"averageRating": 8.7}})},
    )
    imdb.cache_library_ratings(["tt0111161"])
    assert imdb.get_rating("tt0068646") is None
    assert imdb.get_rating("tt0133093") is None
    assert imdb._service_post.call_count == 1
    imdb.cache_library_ratings(["tt0068646", "tt0133093"])
    assert imdb.get_rating("tt0068646") == 9.2
    assert imdb.get_rating("tt0133093") == 8.7
    assert imdb._service_post.call_count == 2
    imdb._service_post.assert_called_with("ratings", {"imdb_ids": ["tt0068646", "tt0133093"]})
    imdb._service_request.assert_not_called()


def test_get_genres_falls_back_on_invalid_json():
    """An invalid JSON response should be treated as a service outage and fall back."""
    imdb = IMDb(requests=MagicMock(), cache=None, default_dir="/tmp")
    response = MagicMock()
    response.status_code = 200
    response.content = b"not json"
    response.json.side_effect = ValueError("No JSON")
    imdb.requests.post.return_value = response
    imdb._genres = {"tt0111161": ["Drama"]}
    imdb.cache_library_genres(["tt0111161"])
    assert imdb.get_genres("tt0111161") == ["Drama"]
    assert imdb._service_available is False


def test_get_genres_falls_back_on_non_http_failure():
    """Non-HTTP failures (connection errors, timeouts) should also trigger TSV fallback."""
    imdb = IMDb(requests=MagicMock(), cache=None, default_dir="/tmp")
    imdb.requests.post.side_effect = ConnectionError("Connection refused")
    imdb._genres = {"tt0111161": ["Drama"]}
    imdb.cache_library_genres(["tt0111161"])
    assert imdb.get_genres("tt0111161") == ["Drama"]
    assert imdb._service_available is False


def test_get_genres_reads_fresh_cache_without_calling_the_service(tmp_path):
    import modules.cache as cache_module
    from modules.cache import Cache
    from tests.conftest import FakeLogger

    cache_module.logger = FakeLogger()
    cache = Cache(str(tmp_path / "config.yml"), expiration=60)
    cache.update_imdb_genres({"tt0111161": ["Drama", "Crime"], "tt0000000": []}, expiration=60)
    imdb = IMDb(requests=MagicMock(), cache=cache, default_dir=str(tmp_path))
    imdb._service_post = MagicMock(side_effect=AssertionError("fresh genres must not be fetched"))

    assert imdb.get_genres("tt0111161") == ["Drama", "Crime"]
    assert imdb.get_genres("tt0000000") == []
    assert imdb.get_genres("tt0111161") == ["Drama", "Crime"]
    imdb._service_post.assert_not_called()


def test_library_genres_batch_misses_and_reuse_until_expired(tmp_path):
    import sqlite3
    from datetime import datetime, timedelta

    import modules.cache as cache_module
    from modules.cache import Cache
    from modules.imdb import genres_batch_max
    from tests.conftest import FakeLogger

    cache_module.logger = FakeLogger()
    cache = Cache(str(tmp_path / "config.yml"), expiration=60)
    imdb = IMDb(requests=MagicMock(), cache=cache, default_dir=str(tmp_path))
    calls = []

    def post(endpoint, body, not_found_ok=False):
        assert endpoint == "genre"
        calls.append(list(body["imdb_ids"]))
        return _genre_batch(
            {imdb_id: {"genres": ["Drama", "Crime"]} for imdb_id in body["imdb_ids"] if not imdb_id.endswith("0000000")},
            not_found=[imdb_id for imdb_id in body["imdb_ids"] if imdb_id.endswith("0000000")],
        )

    imdb._service_post = post
    ids = [f"tt{i:07d}" for i in range(genres_batch_max + 1)]
    ids.append(ids[0])
    imdb.cache_library_genres(ids)

    assert [len(chunk) for chunk in calls] == [genres_batch_max, 1]
    assert imdb.get_genres("tt0000001") == ["Drama", "Crime"]
    assert imdb.get_genres("tt0000000") == []
    assert len(calls) == 2

    imdb._direct_genres.clear()
    imdb.cache_library_genres(["tt0000001", "tt0000000"])
    assert len(calls) == 2

    old = (datetime.now() - timedelta(days=61)).strftime("%Y-%m-%d")
    with sqlite3.connect(cache.cache_path) as conn:
        conn.execute("UPDATE imdb_genres SET expiration_date = ?", (old,))
    imdb._direct_genres.clear()
    imdb.cache_library_genres(["tt0000001", "tt0000000"])
    assert len(calls) == 3
    assert calls[2] == ["tt0000001", "tt0000000"]


def test_genre_miss_outside_the_bulk_pass_does_not_post_one_id():
    imdb = make_imdb_service(
        {},
        post_responses={"genre": _genre_batch({"tt0068646": {"genres": ["Crime", "Drama"]}, "tt0133093": {"genres": ["Action", "Sci-Fi"]}})},
    )
    imdb.cache_library_genres(["tt0111161"])
    assert imdb.get_genres("tt0068646") == []
    assert imdb.get_genres("tt0133093") == []
    assert imdb._service_post.call_count == 1
    imdb.cache_library_genres(["tt0068646", "tt0133093"])
    assert imdb.get_genres("tt0068646") == ["Crime", "Drama"]
    assert imdb.get_genres("tt0133093") == ["Action", "Sci-Fi"]
    assert imdb._service_post.call_count == 2
    imdb._service_post.assert_called_with("genre", {"imdb_ids": ["tt0068646", "tt0133093"]})
    imdb._service_request.assert_not_called()


# ---------------------------------------------------------------------------
# Service-backed chart lookups
# ---------------------------------------------------------------------------


def test_ids_from_chart_prefers_service():
    """When the service returns chart data, use it and skip GraphQL/scraping."""
    imdb = make_imdb_service(
        {
            "chart/top_movies": {
                "chart": "top_movies",
                "results": [
                    {"tconst": "tt0111161", "rank": 1},
                    {"tconst": "tt0068646", "rank": 2},
                ],
            }
        }
    )
    ids = imdb._ids_from_chart("top_movies", "en")
    assert ids == ["tt0111161", "tt0068646"]
    imdb._graph_request.assert_not_called()


def test_ids_from_chart_falls_back_to_graphql_on_service_failure():
    """When the service fails, fall back to the GraphQL chart query."""
    graph_response = {
        "data": {
            "chartTitles": {
                "edges": [
                    {"node": {"id": "tt0111161"}},
                    {"node": {"id": "tt0068646"}},
                ]
            }
        }
    }
    imdb = make_imdb_service({}, raise_failed="chart/top_movies", graph_response=graph_response)
    ids = imdb._ids_from_chart("top_movies", "en")
    assert ids == ["tt0111161", "tt0068646"]
    assert imdb._service_available is False


def test_service_chart_sends_configured_limit():
    """A configured chart limit is a query parameter on the chart request."""
    imdb = IMDb(requests=MagicMock(), cache=None, default_dir="/tmp")
    response = MagicMock(status_code=200)
    response.json.return_value = {
        "chart": "top_movies",
        "results": [
            {"tconst": "tt0111161", "rank": 1},
            {"tconst": "tt0068646", "rank": 2},
        ],
    }
    imdb.requests.get.return_value = response

    assert imdb._service_chart("top_movies", limit=10) == ["tt0111161", "tt0068646"]
    imdb.requests.get.assert_called_once_with(f"{service_url}/chart/top_movies", params={"limit": 10})


def test_service_chart_omits_limit_when_unset():
    """No limit, or 0 (Kometa's 'no limit'), is omitted so the service uses its default size."""
    imdb = IMDb(requests=MagicMock(), cache=None, default_dir="/tmp")
    response = MagicMock(status_code=200)
    response.json.return_value = {"chart": "top_movies", "results": [{"tconst": "tt0111161"}]}
    imdb.requests.get.return_value = response

    assert imdb._service_chart("top_movies") == ["tt0111161"]
    imdb.requests.get.assert_called_once_with(f"{service_url}/chart/top_movies", params=None)

    imdb.requests.get.reset_mock()
    assert imdb._service_chart("top_movies", limit=0) == ["tt0111161"]
    imdb.requests.get.assert_called_once_with(f"{service_url}/chart/top_movies", params=None)


def test_ids_from_chart_falls_back_to_scraping_when_service_and_graphql_fail():
    """When both service and GraphQL fail, fall back to HTML scraping."""
    imdb = make_imdb_service({}, raise_failed="chart/top_movies")
    html_response = MagicMock()
    html_response.xpath.return_value = ['{"props":{"pageProps":{"chartModel":{"chartItems":[{"titleItemId":"tt0111161"},{"titleItemId":"tt0068646"}]}}}}']
    imdb.requests.get_cloudscrape_html.return_value = html_response
    ids = imdb._ids_from_chart("top_movies", "en")
    assert "tt0111161" in ids
    assert "tt0068646" in ids


# ---------------------------------------------------------------------------
# Service-backed keyword lookups
# ---------------------------------------------------------------------------


def test_keywords_prefers_service():
    """When the service returns keywords, use them and skip scraping."""
    imdb = make_imdb_service(
        {
            "keywords/tt0111161": {
                "imdb_id": "tt0111161",
                "keywords": {
                    "prison": [31, 32],
                    "escape from prison": [22, 23],
                },
            }
        }
    )
    imdb._scrape_keywords = MagicMock(return_value={"should": (0, 0), "not": (0, 0), "call": (0, 0)})
    result = imdb.keywords("tt0111161", "en")
    assert result.get("prison") == (31, 32)
    assert result.get("escape from prison") == (22, 23)
    imdb._scrape_keywords.assert_not_called()


def test_keywords_falls_back_to_scraping_when_service_empty():
    """When the service returns no keywords, fall back to scraping."""
    imdb = make_imdb_service({"keywords/tt0111161": {"imdb_id": "tt0111161", "keywords": {}}})
    imdb._scrape_keywords = MagicMock(return_value={"scraped": (5, 10)})
    result = imdb.keywords("tt0111161", "en")
    assert result.get("scraped") == (5, 10)
    imdb._scrape_keywords.assert_called_once_with("tt0111161", "en")


def test_keywords_falls_back_to_scraping_when_service_fails():
    """When the service fails, fall back to scraping and mark service unavailable."""
    imdb = make_imdb_service({}, raise_failed="keywords/tt0111161")
    imdb._scrape_keywords = MagicMock(return_value={"scraped": (3, 7)})
    result = imdb.keywords("tt0111161", "en")
    assert result.get("scraped") == (3, 7)
    assert imdb._service_available is False
    imdb._scrape_keywords.assert_called_once_with("tt0111161", "en")


class TestIdsFromChart:

    @pytest.fixture(autouse=True)
    def _mock_logger(self, monkeypatch):
        monkeypatch.setattr("modules.imdb.logger", MagicMock())

    def _imdb(self):
        return IMDb(requests=MagicMock(), cache=None, default_dir="/tmp")

    def test_graphql_success_does_not_use_html_fallback(self):
        imdb = self._imdb()
        imdb._chart_graphql = MagicMock(return_value=["tt0111161", "tt0068646"])
        imdb._request = MagicMock()

        assert imdb._ids_from_chart("top_movies", "en") == ["tt0111161", "tt0068646"]
        imdb._request.assert_not_called()

    def test_html_fallback_returns_ids_after_graphql_failure(self):
        imdb = self._imdb()
        imdb._chart_graphql = MagicMock(side_effect=Failed("GraphQL unavailable"))
        imdb._request = MagicMock(return_value=['{"id":"tt0111161"},{"id":"tt0068646"}'])

        assert imdb._ids_from_chart("top_movies", "en") == ["tt0111161", "tt0068646"]

    def test_empty_html_fallback_preserves_graphql_failure(self):
        imdb = self._imdb()
        imdb._chart_graphql = MagicMock(side_effect=Failed("GraphQL unavailable"))
        imdb._request = MagicMock(return_value=[])

        with pytest.raises(Failed) as exc_info:
            imdb._ids_from_chart("top_movies", "en")

        error = str(exc_info.value)
        assert "HTML fallback returned no chart data for Top 250 Movies" in error
        assert "GraphQL request failed: GraphQL unavailable" in error

    def test_html_fallback_without_ids_raises_failed(self):
        imdb = self._imdb()
        imdb._chart_graphql = MagicMock(return_value=[])
        imdb._request = MagicMock(return_value=['{"props":{"pageProps":{}}}'])

        with pytest.raises(Failed, match="No IMDb IDs found in HTML fallback for Top 250 Movies"):
            imdb._ids_from_chart("top_movies", "en")


# interest_options: runtime fetch with static-map fallback
# ---------------------------------------------------------------------------


def test_interest_options_uses_fetched_catalog():
    """When the remote catalog fetches cleanly, interest_options uses it (not the fallback)."""
    imdb = IMDb(requests=MagicMock(), cache=None, default_dir="/tmp")
    imdb.requests.get_json = MagicMock(return_value={"hindi": "in0000222", "dc": "in0000244"})
    options = imdb.interest_options
    assert options["hindi"] == "in0000222"
    assert options["dc"] == "in0000244"
    imdb.requests.get_json.assert_called_once()


def test_interest_options_is_cached_after_first_fetch():
    """The catalog is fetched once and memoized on the instance."""
    imdb = IMDb(requests=MagicMock(), cache=None, default_dir="/tmp")
    imdb.requests.get_json = MagicMock(return_value={"action": "in0000001"})
    imdb.interest_options  # noqa: B018 - trigger fetch
    imdb.interest_options  # noqa: B018 - should hit the cache
    imdb.requests.get_json.assert_called_once()


def test_interest_options_falls_back_on_fetch_failure():
    """A network/HTTP failure falls back to the bundled snapshot instead of raising."""
    from modules.imdb import interest_options_fallback

    imdb = IMDb(requests=MagicMock(), cache=None, default_dir="/tmp")
    imdb.requests.get_json = MagicMock(side_effect=ConnectionError("boom"))
    options = imdb.interest_options
    assert options == interest_options_fallback
    assert options["action"] == "in0000001"


def test_interest_options_falls_back_on_empty_response():
    """An empty or malformed response also triggers the fallback."""
    from modules.imdb import interest_options_fallback

    imdb = IMDb(requests=MagicMock(), cache=None, default_dir="/tmp")
    imdb.requests.get_json = MagicMock(return_value={})
    assert imdb.interest_options == interest_options_fallback


# ---------------------------------------------------------------------------
# Service-backed advanced search (imdb_search)
# ---------------------------------------------------------------------------


def make_imdb_search(post_response=None, post_side_effect=None):
    """Return an IMDb instance with _service_post mocked for advanced search."""
    imdb = IMDb(requests=MagicMock(), cache=None, default_dir="/tmp")
    if post_side_effect is not None:
        imdb._service_post = MagicMock(side_effect=post_side_effect)
    else:
        imdb._service_post = MagicMock(return_value=post_response)
    imdb._graph_request = MagicMock()
    return imdb


@pytest.fixture(autouse=True)
def _silence_logger(monkeypatch):
    """Provide a logger for existing unguarded constraint-building traces."""
    monkeypatch.setattr("modules.imdb.logger", MagicMock())


def test_search_posts_constraints_sort_and_limit():
    """The search path splits _graphql_variables into constraints/sort and posts them."""
    imdb = make_imdb_search(post_response={"results": ["tt0111161", "tt0068646"], "total": 2, "cached": True})
    data = {"limit": 10, "type": ["movie"], "genre": ["drama"], "sort_by": "rating.desc"}
    result = imdb._pagination(data, "search")
    assert result == ["tt0111161", "tt0068646"]

    endpoint, body = imdb._service_post.call_args[0]
    assert endpoint == "search/advanced"
    # locale/first/sortBy/sortOrder must NOT be inside constraints
    for key in ("locale", "first", "sortBy", "sortOrder"):
        assert key not in body["constraints"]
    # constraint keys are present
    assert "titleTypeConstraint" in body["constraints"]
    assert "genreConstraint" in body["constraints"]
    # sort is split out correctly
    assert body["sort"] == {"sortBy": "USER_RATING", "sortOrder": "DESC"}
    # limit passed through
    assert body["limit"] == 10


def test_search_allows_missing_logger(monkeypatch):
    """The service request's progress logging is optional."""
    monkeypatch.setattr("modules.imdb.logger", None)
    imdb = make_imdb_search(post_response={"results": ["tt0111161"], "total": 1, "cached": False})
    imdb._graphql_variables = MagicMock(return_value={"locale": "en-US", "first": 250, "sortBy": "POPULARITY", "sortOrder": "ASC"})

    assert imdb._pagination({"limit": 1}, "search") == ["tt0111161"]


def test_search_omits_limit_when_zero():
    """A limit of 0 (Kometa's 'no limit') is omitted so the service uses its default."""
    imdb = make_imdb_search(post_response={"results": ["tt0111161"], "total": 1, "cached": False})
    data = {"limit": 0, "type": ["movie"]}
    imdb._pagination(data, "search")
    _, body = imdb._service_post.call_args[0]
    assert "limit" not in body


def test_search_returns_results_list():
    imdb = make_imdb_search(post_response={"results": ["tt0111161", "tt0068646", "tt0071562"], "total": 3, "cached": True})
    result = imdb._pagination({"limit": 250}, "search")
    assert result == ["tt0111161", "tt0068646", "tt0071562"]


def test_search_empty_results_raises_failed():
    imdb = make_imdb_search(post_response={"results": [], "total": 0, "cached": False})
    with pytest.raises(Failed, match="No IMDb IDs Found"):
        imdb._pagination({"limit": 250}, "search")


def test_search_none_response_raises_failed():
    """A None from _service_post (e.g. 404) is coalesced to {} and raises No IMDb IDs Found."""
    imdb = make_imdb_search(post_response=None)
    with pytest.raises(Failed, match="No IMDb IDs Found"):
        imdb._pagination({"limit": 250}, "search")


def test_search_propagates_service_failure():
    """A service Failed on the search path propagates (no fallback dataset exists)."""
    imdb = make_imdb_search(post_side_effect=Failed("IMDb Service Error: 502 - Bad Gateway"))
    with pytest.raises(Failed, match="502"):
        imdb._pagination({"limit": 250}, "search")


# ---------------------------------------------------------------------------
# _service_post error handling (mirrors _service_request)
# ---------------------------------------------------------------------------


def _post_imdb(status_code=200, json_return=None, json_side_effect=None, content=b"", raise_exc=None):
    imdb = IMDb(requests=MagicMock(), cache=None, default_dir="/tmp")
    if raise_exc is not None:
        imdb.requests.post.side_effect = raise_exc
        return imdb
    response = MagicMock()
    response.status_code = status_code
    response.content = content
    response.text = content.decode() if isinstance(content, bytes) else str(content)
    if json_side_effect is not None:
        response.json.side_effect = json_side_effect
    else:
        response.json.return_value = json_return
    imdb.requests.post.return_value = response
    return imdb


def test_service_post_returns_json_on_success():
    imdb = _post_imdb(status_code=200, json_return={"results": ["tt0111161"]})
    assert imdb._service_post("search/advanced", {"constraints": {}}) == {"results": ["tt0111161"]}
    imdb.requests.post.assert_called_once()


def test_service_post_404_not_found_ok_returns_none():
    imdb = _post_imdb(status_code=404)
    assert imdb._service_post("search/advanced", {}, not_found_ok=True) is None


def test_service_post_error_status_raises_failed():
    imdb = _post_imdb(status_code=502, content=b"Bad Gateway")
    with pytest.raises(Failed, match="502"):
        imdb._service_post("search/advanced", {})


def test_service_post_invalid_json_raises_failed():
    imdb = _post_imdb(status_code=200, json_side_effect=ValueError("no json"), content=b"not json")
    with pytest.raises(Failed, match="invalid JSON"):
        imdb._service_post("search/advanced", {})


def test_service_post_connection_error_raises_failed():
    imdb = _post_imdb(raise_exc=ConnectionError("Connection refused"))
    with pytest.raises(Failed, match="IMDb Service Error"):
        imdb._service_post("search/advanced", {})


def test_chart_empty_document_is_contextual_service_error(monkeypatch):
    from lxml import html

    from modules.util import ServiceError

    logger = MagicMock()
    monkeypatch.setattr("modules.imdb.logger", logger)
    requests = MagicMock()
    requests.get_cloudscrape_html.side_effect = lambda *args, **kwargs: html.fromstring(b"")
    imdb = IMDb(requests=requests, cache=None, default_dir="/tmp")
    imdb._chart_graphql = MagicMock(side_effect=Failed("GraphQL unavailable"))

    with pytest.raises(ServiceError) as caught:
        imdb._ids_from_chart("popular_movies", "en")

    message = str(caught.value)
    assert "Most Popular Movies" in message
    assert "Empty or unreadable page" in message
    assert "Retry later" in message
    assert "Kometa host" in message
    logger.stacktrace.assert_not_called()


def _basics_gzip():
    rows = [
        "tconst\ttitleType\tprimaryTitle\toriginalTitle\tisAdult\tstartYear\tendYear\truntimeMinutes\tgenres",
        "tt0111161\tmovie\tThe Shawshank Redemption\tThe Shawshank Redemption\t0\t1994\t\\N\t142\tDrama,Crime",
        "tt0068646\tmovie\tThe Godfather\tThe Godfather\t0\t1972\t\\N\t175\tCrime,Drama",
        "tt0133093\tmovie\tThe Matrix\tThe Matrix\t0\t1999\t\\N\t136\tAction,Sci-Fi",
        "tt9999999\tmovie\tUnwanted\tUnwanted\t0\t2000\t\\N\t90\tHorror",
        "tt0000001\ttvEpisode\tPilot\tPilot\t0\t2001\t\\N\t20\tComedy",
        "tt0000002\tmovie\tBlank\tBlank\t0\t2002\t\\N\t80\t\\N",
        "tt0000003\tmovie",
    ]
    return gzip.compress("\n".join(rows).encode("utf-8") + b"\n")


def _imdb_with_basics_download(tmp_path):
    imdb = IMDb(requests=MagicMock(), cache=None, default_dir=str(tmp_path))
    payload = _basics_gzip()
    tsv = tmp_path / "title.basics.tsv"
    tsv.write_text("unpacked")
    seen = {}

    def get_stream(url, location, info="Item"):
        seen["url"] = url
        seen["tsv_during"] = tsv.exists()
        Path(location).write_bytes(payload)

    imdb.requests.get_stream.side_effect = get_stream
    imdb._service_available = False
    return imdb, seen


def _operations_cls():
    import modules.builder  # noqa: F401 -- pre-import to break plex<->builder circular import
    from modules.operations import Operations

    return Operations


def test_operations_scope_streams_wanted_basics_rows(tmp_path):
    imdb, seen = _imdb_with_basics_download(tmp_path)
    library = SimpleNamespace(imdb_map={"tt0111161": [1]}, imdb_rating_key_map={2: "tt0068646"})
    ops = _operations_cls()(config=SimpleNamespace(IMDb=imdb), library=library)

    def body(target_keys=None):
        imdb._fill_genres_from_tsv(["tt0133093", "tt0000001"])
        assert imdb._genres["tt0111161"] == ["Drama", "Crime"]
        assert imdb._genres["tt0068646"] == ["Crime", "Drama"]
        assert imdb._genres["tt0133093"] == ["Action", "Sci-Fi"]
        assert "tt0000001" not in imdb._genres
        assert "tt9999999" not in imdb._genres
        assert "tt0000002" not in imdb._genres
        assert "tconst" not in imdb._genres
        assert seen["tsv_during"] is False
        assert not (tmp_path / "title.basics.tsv").exists()
        assert not (tmp_path / "title.basics.tsv.gz").exists()
        return "ran"

    ops._run_operations = body
    assert ops.run_operations() == "ran"
    assert seen["url"] == "https://datasets.imdbws.com/title.basics.tsv.gz"
    assert imdb._genres is None
    assert imdb._basics_ids is None
    assert not (tmp_path / "title.basics.tsv").exists()
    assert not (tmp_path / "title.basics.tsv.gz").exists()


def test_operations_scope_clears_basics_genres_when_the_body_raises(tmp_path):
    imdb, seen = _imdb_with_basics_download(tmp_path)
    library = SimpleNamespace(imdb_map={"tt0111161": [1]}, imdb_rating_key_map={})
    ops = _operations_cls()(config=SimpleNamespace(IMDb=imdb), library=library)

    def body(target_keys=None):
        imdb._fill_genres_from_tsv(["tt0111161"])
        assert imdb._genres["tt0111161"] == ["Drama", "Crime"]
        raise RuntimeError("operations failed")

    ops._run_operations = body
    with pytest.raises(RuntimeError, match="operations failed"):
        ops.run_operations()
    assert seen["tsv_during"] is False
    assert imdb._genres is None
    assert not (tmp_path / "title.basics.tsv").exists()
    assert not (tmp_path / "title.basics.tsv.gz").exists()


def test_empty_library_basics_ids_do_not_keep_the_rest_of_the_catalog(tmp_path):
    imdb, _seen = _imdb_with_basics_download(tmp_path)
    library = SimpleNamespace(imdb_map={}, imdb_rating_key_map={})
    ops = _operations_cls()(config=SimpleNamespace(IMDb=imdb), library=library)

    def body(target_keys=None):
        imdb._fill_genres_from_tsv(["tt0111161"])
        assert imdb._genres == {"tt0111161": ["Drama", "Crime"]}
        return "ran"

    ops._run_operations = body
    assert ops.run_operations() == "ran"
    assert imdb._genres is None


def test_fill_outside_operations_streams_only_the_requested_id(tmp_path):
    imdb, seen = _imdb_with_basics_download(tmp_path)
    imdb._fill_genres_from_tsv(["tt0111161"])
    assert imdb.get_genres("tt0111161") == ["Drama", "Crime"]
    assert "tt0068646" not in imdb._direct_genres
    assert "tt0000001" not in imdb._direct_genres
    assert "tt9999999" not in imdb._direct_genres
    assert imdb._genres is None
    assert seen["url"] == "https://datasets.imdbws.com/title.basics.tsv.gz"
    assert seen["tsv_during"] is False
    assert not (tmp_path / "title.basics.tsv").exists()
    assert not (tmp_path / "title.basics.tsv.gz").exists()


def test_direct_genres_read_skips_tv_episodes(tmp_path):
    imdb, _seen = _imdb_with_basics_download(tmp_path)
    assert imdb.genres["tt0111161"] == ["Drama", "Crime"]
    assert imdb.genres["tt9999999"] == ["Horror"]
    assert "tt0000001" not in imdb.genres
    assert "tt0000002" not in imdb.genres
    assert imdb._genres is imdb.genres


def test_failed_basics_read_keeps_utilities_genres(tmp_path, monkeypatch):
    from modules.imdb import genres_batch_max

    logger = MagicMock()
    monkeypatch.setattr("modules.imdb.logger", logger)
    imdb = IMDb(requests=MagicMock(), cache=None, default_dir=str(tmp_path))
    calls = {"n": 0}

    def post(endpoint, body, not_found_ok=False):
        calls["n"] += 1
        if calls["n"] > 1:
            raise Failed("IMDb Service Error: 503")
        return _genre_batch({imdb_id: {"genres": ["Drama"]} for imdb_id in body["imdb_ids"]})

    imdb._service_post = post

    def get_stream(url, location, info="Item"):
        Path(location).write_bytes(b"partial")
        raise OSError("network")

    imdb.requests.get_stream.side_effect = get_stream
    leftover = tmp_path / "title.basics.tsv"
    leftover.write_text("unpacked")
    ids = ["tt0111161"] + [f"tt{i:07d}" for i in range(1, genres_batch_max + 1)]
    imdb.cache_library_genres(ids)
    assert imdb.get_genres("tt0111161") == ["Drama"]
    assert imdb._direct_genres["tt0111161"] == ["Drama"]
    assert not leftover.exists()
    assert not (tmp_path / "title.basics.tsv.gz").exists()
    logger.error.assert_called_once()
    assert str(logger.error.call_args[0][0]).startswith("IMDb Error:")


def test_episode_fallback_keeps_only_library_shows_and_reads_once(tmp_path):
    imdb, downloads, _ = make_offline_imdb(tmp_path)
    library = {"tt0096697": [1], "tt0944947": [2], "tt0000000": [3]}
    assert imdb.get_episode_rating("tt0096697", 5, 12, show_ids=library) == "8.1"
    assert imdb.get_episode_rating("tt0096697", 5, 13, show_ids=library) is None
    assert imdb.get_episode_rating("tt0944947", 1, 1, show_ids=library) == "9.0"
    assert imdb.get_episode_rating("tt0000000", 1, 1, show_ids=library) is None
    assert downloads == ["episode", "ratings"]
    assert list(tmp_path.iterdir()) == []
    # The other shows were not kept, so asking for one takes another read.
    assert imdb.get_episode_rating("tt9999999", 1, 1, show_ids=library) == "3.0"
    assert downloads.count("episode") == 2


def test_episode_fallback_full_read_settles_shows_that_failed_before(tmp_path):
    imdb, _, failing = make_offline_imdb(tmp_path, failing=["episode"])
    with pytest.raises(DatasetUnavailable):
        imdb.get_episode_rating("tt0000404", 1, 1, show_ids={"tt0000404": [1]})
    failing.clear()
    assert imdb.get_episode_rating("tt9999999", 1, 1) == "3.0"
    assert imdb.get_episode_rating("tt0000404", 1, 1, show_ids={"tt0000404": [1]}) is None


def test_episode_fallback_removes_unpacked_files_left_by_older_versions(tmp_path):
    imdb, _, _ = make_offline_imdb(tmp_path)
    (tmp_path / "title.episode.tsv").write_text("unpacked")
    assert imdb.get_episode_rating("tt0096697", 5, 12, show_ids={"tt0096697": [1]}) == "8.1"
    assert list(tmp_path.iterdir()) == []


def test_episode_fallback_reads_a_second_library_without_losing_the_first(tmp_path):
    imdb, downloads, _ = make_offline_imdb(tmp_path)
    assert imdb.get_episode_rating("tt0096697", 5, 12, show_ids={"tt0096697": [1]}) == "8.1"
    assert imdb.get_episode_rating("tt0944947", 1, 1, show_ids={"tt0944947": [2]}) == "9.0"
    assert imdb.get_episode_rating("tt0096697", 5, 12, show_ids={"tt0096697": [1]}) == "8.1"
    assert downloads.count("episode") == 2


def test_episode_fallback_does_not_walk_the_library_again_after_a_failed_read(tmp_path):
    # Every episode is looked up, so walking a large library each time adds up during an outage.
    class Library(dict):
        walks = 0

        def __iter__(self):
            self.walks += 1
            return super().__iter__()

    imdb, _, _ = make_offline_imdb(tmp_path, failing=["episode"])
    library = Library({"tt0096697": [1], "tt0944947": [2]})
    for show in ["tt0096697", "tt0096697", "tt0944947"]:
        with pytest.raises(DatasetUnavailable):
            imdb.get_episode_rating(show, 1, 1, show_ids=library)
    assert library.walks == 1


def test_episode_fallback_failed_full_read_does_not_block_library_reads(tmp_path):
    imdb, downloads, failing = make_offline_imdb(tmp_path, failing=["episode"])
    library = {"tt0096697": [1]}
    for _ in range(2):
        with pytest.raises(DatasetUnavailable):
            imdb.get_episode_rating("tt9999999", 1, 1, show_ids=library)
    with pytest.raises(DatasetUnavailable):
        imdb.get_episode_rating("tt0000404", 1, 1, show_ids=library)
    assert downloads == ["ratings", "episode"]
    failing.clear()
    assert imdb.get_episode_rating("tt0096697", 5, 12, show_ids=library) == "8.1"


def test_episode_fallback_successful_read_replaces_an_earlier_failure(tmp_path):
    imdb, _, failing = make_offline_imdb(tmp_path, failing=["episode"])
    with pytest.raises(DatasetUnavailable):
        imdb.get_episode_rating("tt0000404", 1, 1, show_ids={"tt0000404": [1]})
    failing.clear()
    assert imdb.get_episode_rating("tt0096697", 5, 12, show_ids={"tt0096697": [2], "tt0000404": [1]}) == "8.1"
    assert imdb.get_episode_rating("tt0000404", 1, 1, show_ids={"tt0000404": [1]}) is None


def test_episode_fallback_reads_everything_once_for_shows_outside_the_library(tmp_path):
    imdb, downloads, _ = make_offline_imdb(tmp_path)
    library = {"tt0096697": [1]}
    assert imdb.get_episode_rating("tt9999999", 1, 1, show_ids=library) == "3.0"
    assert imdb.get_episode_rating("tt0944947", 1, 1) == "9.0"
    assert imdb.get_episode_rating("tt0000404", 1, 1, show_ids=library) is None
    assert imdb.get_episode_rating("tt0096697", 5, 12, show_ids=library) == "8.1"
    assert downloads.count("episode") == 1


@pytest.mark.parametrize("failed", ["episode", "ratings"])
def test_episode_fallback_failed_read_is_reported_once_and_not_retried(tmp_path, monkeypatch, failed):
    logger = MagicMock()
    monkeypatch.setattr("modules.imdb.logger", logger)
    imdb, downloads, _ = make_offline_imdb(tmp_path, failing=[failed])
    library = {"tt0096697": [1], "tt0944947": [2]}
    for show, season, episode in [("tt0096697", 5, 12), ("tt0944947", 1, 1)]:
        with pytest.raises(DatasetUnavailable):
            imdb.get_episode_rating(show, season, episode, show_ids=library)
    assert downloads.count(failed) == 1
    logger.error.assert_called_once()
    assert list(tmp_path.iterdir()) == []
