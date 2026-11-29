"""Tests for modules/mdblist.py — MDBList API integration."""

from __future__ import annotations

from unittest.mock import MagicMock

import pytest

import modules.builder  # noqa: F401
from modules.util import Failed, LimitReached
from tests.conftest import FakeLogger

# ═══════════════════════════════════════════════════════════════════════
# MDbObj — data parsing
# ═══════════════════════════════════════════════════════════════════════


class TestMDbObj:
    _BASE = {"title": "Test", "imdbid": "tt1", "released": None, "released_digital": None}

    def test_parses_basic_movie_data(self):
        from modules.mdblist import MDbObj

        data = {**self._BASE, "year": 2023, "score": 8}
        m = MDbObj(data)
        assert m.title == "Test"
        assert m.year == 2023
        assert m.imdbid == "tt1"
        assert m.score == 8

    def test_handles_release_year_alias(self):
        from modules.mdblist import MDbObj

        m = MDbObj({**self._BASE, "release_year": "2023"})
        assert m.year == 2023

    def test_handles_ratings_list(self):
        from modules.mdblist import MDbObj

        m = MDbObj(
            {
                **self._BASE,
                "ratings": [
                    {"source": "imdb", "value": "7.5"},
                    {"source": "metacritic", "value": "80"},
                    {"source": "tmdb", "value": "8"},
                ],
            }
        )
        assert m.imdb_rating == 7.5
        assert m.metacritic_rating == 80
        assert m.tmdb_rating == 8

    def test_preserves_single_item_letterboxd_native_scale(self):
        from modules.mdblist import MDbObj

        m = MDbObj({**self._BASE, "ratings": [{"source": "letterboxd", "value": 4.5}]})

        assert m.letterboxd_rating == 4.5

    def test_handles_none_release_date(self):
        from modules.mdblist import MDbObj

        m = MDbObj({**self._BASE})
        assert m.released is None

    def test_handles_omitted_release_fields_in_batch_response(self):
        from modules.mdblist import MDbObj

        m = MDbObj({"id": 101, "imdb_id": "tt101", "title": "Batch Item"})

        assert m.released is None
        assert m.released_digital is None
        assert m.tmdbid == 101
        assert m.imdbid == "tt101"

    def test_handles_invalid_release_date(self):
        from modules.mdblist import MDbObj

        m = MDbObj({**self._BASE, "released": "not-a-date"})
        assert m.released is None

    def test_handles_valid_release_date(self):
        from datetime import datetime

        from modules.mdblist import MDbObj

        m = MDbObj({**self._BASE, "released": "2023-06-15", "released_digital": None})
        assert m.released == datetime(2023, 6, 15)

    @pytest.mark.parametrize(
        ("source", "value"),
        [("letterboxd", 5.1), ("imdb", -0.1), ("metacritic", 101), ("myanimelist", "bad"), ("trakt", float("nan"))],
    )
    def test_marks_provider_native_rating_outside_its_scale_invalid(self, source, value, monkeypatch):
        from modules.mdblist import MDbObj

        logger = FakeLogger()
        monkeypatch.setattr("modules.mdblist.logger", logger)

        m = MDbObj({**self._BASE, "ratings": [{"source": source, "value": value}]})

        assert not m.ratings_valid
        assert any("response will not be cached" in message for message in logger.warning_messages)

    @pytest.mark.parametrize("unscored", [-1, "-1", -1.0])
    def test_unscored_minus_one_is_missing_not_invalid(self, unscored, monkeypatch):
        """MDBList returns -1 for a score it doesn't have yet (#3935)."""
        from modules.mdblist import MDbObj

        logger = FakeLogger()
        monkeypatch.setattr("modules.mdblist.logger", logger)

        m = MDbObj({**self._BASE, "score": unscored, "score_average": unscored, "ratings": [{"source": "imdb", "value": 7.5}, {"source": "tomatoes", "value": unscored}]})

        assert m.ratings_valid
        assert (m.score, m.average, m.tomatoes_rating) == (None, None, None)
        assert m.imdb_rating == 7.5
        assert logger.warning_messages == []

    def test_other_negative_scores_stay_invalid(self, monkeypatch):
        from modules.mdblist import MDbObj

        monkeypatch.setattr("modules.mdblist.logger", FakeLogger())
        assert not MDbObj({**self._BASE, "score": -2}).ratings_valid

    def test_missing_provider_ratings_are_not_treated_as_invalid(self):
        from modules.mdblist import MDbObj

        m = MDbObj({**self._BASE, "score": None, "ratings": [{"source": "imdb", "value": "N/A"}]})

        assert m.ratings_valid

    def test_non_dict_response_raises_failed_instead_of_attribute_error(self):
        # MDBList unexpectedly answering with a non-object body (e.g. a bare list) must not
        # raise AttributeError from calling .get() on it.
        from modules.mdblist import MDbObj

        with pytest.raises(Failed, match="Unexpected response format"):
            MDbObj(["unexpected", "list", "response"])

    def test_non_dict_ratings_entries_are_ignored(self):
        from modules.mdblist import MDbObj

        m = MDbObj({**self._BASE, "ratings": "not-a-list"})
        assert m.imdb_rating is None

        m = MDbObj({**self._BASE, "ratings": ["not-a-dict", {"source": "imdb", "value": "7.5"}]})
        assert m.imdb_rating == 7.5


# ═══════════════════════════════════════════════════════════════════════
# MDBList
# ═══════════════════════════════════════════════════════════════════════


class TestMDBList:
    @pytest.fixture
    def adapter(self):
        from modules.mdblist import MDBList

        m = MDBList.__new__(MDBList)
        m.requests = MagicMock()
        m.cache = MagicMock()
        m.apikey = None
        m.expiration = 60
        m.limit = False
        m.supporter = False
        m.patron = False
        m.api_requests = 0
        m.api_request_count = 0
        m.rating_id_limit = 10
        m._run_cache = {}
        return m

    def test_has_key_false_initially(self, adapter):
        assert adapter.has_key is False

    def test_validate_list_rejects_invalid_url(self, adapter):
        with pytest.raises(Failed, match="must start with"):
            adapter.validate_mdblist_lists("Collection", "not-a-url")

    def test_validate_list_accepts_valid_url(self, adapter):
        result = adapter.validate_mdblist_lists(
            "Collection",
            "https://mdblist.com/lists/username/list-name/",
        )
        assert len(result) == 1
        assert result[0]["url"] == "https://mdblist.com/lists/username/list-name"

    def test_validate_list_with_limit(self, adapter):
        result = adapter.validate_mdblist_lists(
            "Collection",
            {"url": "https://mdblist.com/lists/u/l/", "limit": 50},
        )
        assert result[0]["limit"] == 50

    def test_validate_list_with_sort(self, adapter):
        result = adapter.validate_mdblist_lists(
            "Collection",
            {"url": "https://mdblist.com/lists/u/l/", "sort_by": "score"},
        )
        assert result[0]["sort_by"] == "score"

    def test_validate_watchlist_requires_true(self, adapter):
        assert adapter.validate_mdblist_watchlist("Collection", True) is True
        with pytest.raises(Failed, match="must be true"):
            adapter.validate_mdblist_watchlist("Collection", "linaspurinis")

    def test_get_tmdb_ids_for_watchlist_uses_library_media_type(self, adapter):
        adapter._request = MagicMock(return_value=({"movies": [{"id": 101}, {"tmdb_id": 202}]}, {"X-Has-More": "false"}))

        result = adapter.get_tmdb_ids("mdblist_watchlist", True, is_movie=True)

        assert result == [(101, "tmdb"), (202, "tmdb")]
        adapter._request.assert_called_once_with("https://api.mdblist.com/watchlist/items/movie", params={"limit": 1000})

    def test_validate_streaming_normalizes_options(self, adapter):
        result = adapter.validate_mdblist_streaming(
            "Collection",
            {"country": "United Kingdom", "period": "7d", "provider": "Netflix", "genre": "Science Fiction"},
        )

        assert result == {"country": "GB", "period": "weekly", "provider": "nfx", "genre": "scf"}

    def test_get_tmdb_ids_for_streaming_chart(self, adapter):
        adapter._request = MagicMock(
            return_value=(
                {"results": [{"ids": {"tmdb": 101}}, {"tmdb_id": 202}, {"id": "invalid"}]},
                {},
            )
        )

        result = adapter.get_tmdb_ids("mdblist_streaming", {"country": "GB", "period": "weekly"}, is_movie=False)

        assert result == [(101, "tmdb_show"), (202, "tmdb_show")]
        adapter._request.assert_called_once_with(
            "https://api.mdblist.com/justwatch/streaming-charts/show",
            params={"country": "GB", "period": "weekly"},
        )

    def test_get_tmdb_ids_returns_episode_ids(self, adapter, monkeypatch):
        monkeypatch.setattr("modules.mdblist.logger", FakeLogger())
        adapter._request = MagicMock(
            side_effect=[
                ({"items": 1}, {}),
                (
                    {
                        "episodes": [
                            {"show_id": 456, "season_number": 2, "episode_number": 3},
                        ]
                    },
                    {"X-Has-More": "false"},
                ),
            ]
        )

        result = adapter.get_tmdb_ids("mdblist_list", {"url": "https://mdblist.com/lists/user/list"}, is_movie=False, is_episode=True)

        assert result == [("456_2_3", "tmdb_episode")]
        assert adapter._request.call_args_list[1].args[0].endswith("/items/episode")

    def test_get_tmdb_ids_preserves_mixed_playlist_item_types(self, adapter, monkeypatch):
        monkeypatch.setattr("modules.mdblist.logger", FakeLogger())
        adapter._request = MagicMock(
            side_effect=[
                ({"items": 5}, {}),
                (
                    [
                        {"id": 1771, "mediatype": "movie"},
                        {"id": 63213, "mediatype": "season", "show_id": 61550, "season_number": 1},
                        {"id": 972992, "mediatype": "episode", "show_id": 1403, "season_number": 1, "episode_number": 1},
                        {"id": 1403, "mediatype": "show"},
                        {"id": 123, "mediatype": "season"},
                    ],
                    {"X-Has-More": "false"},
                ),
            ]
        )

        result = adapter.get_tmdb_ids("mdblist_list", {"url": "https://mdblist.com/lists/user/list"}, is_movie=None)

        assert result == [(1771, "tmdb"), ("61550_1", "tmdb_season"), ("1403_1_1", "tmdb_episode"), (1403, "tmdb_show")]

    def test_get_tmdb_ids_uses_official_list_endpoint(self, adapter, monkeypatch):
        monkeypatch.setattr("modules.mdblist.logger", FakeLogger())
        adapter._request = MagicMock(
            side_effect=[
                ({"items": 1}, {}),
                ({"movies": [{"id": 123, "mediatype": "movie"}]}, {"X-Has-More": "false"}),
            ]
        )

        result = adapter.get_tmdb_ids("mdblist_list", {"url": "https://mdblist.com/lists/official/movies/most-watched"}, is_movie=True)

        assert result == [(123, "tmdb")]
        assert adapter._request.call_args_list[0].args[0] == "https://api.mdblist.com/lists/official/most-watched"
        assert adapter._request.call_args_list[1].args[0] == "https://api.mdblist.com/lists/official/most-watched/items"
        assert adapter._request.call_args_list[1].kwargs["params"]["mediatype"] == "movie"

    def test_add_key_raises_on_bad_api(self, adapter, monkeypatch):
        monkeypatch.setattr("modules.mdblist.logger", FakeLogger())
        adapter._request = MagicMock(side_effect=Failed("Invalid API key"))
        with pytest.raises(Failed, match="Invalid"):
            adapter.add_key("bad-key", 30)

    def test_get_items_returns_fresh_cache_entries_without_request(self, adapter):
        adapter.cache.query_mdb.return_value = ({"title": "Cached", "released": None, "released_digital": None}, False)
        adapter._request = MagicMock()

        result = adapter.get_items("tmdb", "movie", [101])

        assert result[101].title == "Cached"
        adapter._request.assert_not_called()
        adapter.cache.update_mdb.assert_not_called()

    def test_unscored_response_is_cached(self, adapter, monkeypatch):
        """A -1 score means MDBList has no score yet; the response is cached so it isn't requested again every run (#3935)."""
        logger = FakeLogger()
        monkeypatch.setattr("modules.mdblist.logger", logger)
        adapter.cache.query_mdb.return_value = ({}, None)
        adapter._request = MagicMock(return_value=([{"id": 101, "imdb_id": "tt101", "title": "Tony Awards", "score": -1, "ratings": [{"source": "imdb", "value": 7.1}]}], {}))

        result = adapter.get_items("tmdb", "movie", [101])

        assert result[101].score is None and result[101].imdb_rating == 7.1
        adapter.cache.update_mdb.assert_called_once()
        assert logger.warning_messages == []
        adapter._request.reset_mock()
        assert adapter.get_items("tmdb", "movie", [101])[101].imdb_rating == 7.1
        adapter._request.assert_not_called()

    def test_invalid_response_is_returned_but_not_cached_in_memory_or_sqlite(self, adapter, monkeypatch):
        monkeypatch.setattr("modules.mdblist.logger", FakeLogger())
        adapter.cache.query_mdb.return_value = ({}, None)
        adapter._request = MagicMock(
            return_value=(
                {"id": 101, "title": "Invalid", "released": None, "released_digital": None, "ratings": [{"source": "letterboxd", "value": 5.1}]},
                {},
            )
        )

        result = adapter.get_movie(101)

        assert result.letterboxd_rating == 5.1
        assert "tm101" not in adapter._run_cache
        adapter.cache.update_mdb.assert_not_called()

    def test_get_items_fetches_only_missing_and_expired_entries(self, adapter):
        adapter.cache.query_mdb.side_effect = [
            ({"title": "Cached", "released": None, "released_digital": None}, False),
            ({"title": "Expired", "released": None, "released_digital": None}, True),
            ({}, None),
        ]
        adapter._request = MagicMock(
            return_value=(
                [
                    {"id": 202, "title": "Refreshed", "released": None, "released_digital": None},
                    {"id": 303, "title": "Fetched", "released": None, "released_digital": None},
                ],
                {},
            )
        )

        result = adapter.get_items("tmdb", "movie", [101, 202, 303])

        assert {media_id: item.title for media_id, item in result.items()} == {101: "Cached", 202: "Refreshed", 303: "Fetched"}
        adapter._request.assert_called_once_with("https://api.mdblist.com/tmdb/movie/", json_data={"ids": [202, 303]})
        assert [call.args[:2] for call in adapter.cache.update_mdb.call_args_list] == [(True, "tm202"), (None, "tm303")]

    @pytest.mark.parametrize(("batch_value", "expected"), [(9, 4.5), (4.6, 2.3)])
    def test_get_items_normalizes_letterboxd_batch_rating_to_native_scale(self, adapter, batch_value, expected):
        adapter.cache.query_mdb.return_value = ({}, None)
        adapter._request = MagicMock(
            return_value=(
                [{"id": 101, "title": "Batch Item", "ratings": [{"source": "letterboxd", "value": batch_value}]}],
                {},
            )
        )

        result = adapter.get_items("tmdb", "movie", [101])

        assert result[101].letterboxd_rating == expected
        assert result[101].ratings_valid
        assert adapter._run_cache["tm101"].letterboxd_rating == expected
        assert adapter.cache.update_mdb.call_args.args[2].letterboxd_rating == expected

    def test_get_items_chunks_requests_at_one_hundred_ids(self, adapter):
        adapter.cache = None
        adapter._request = MagicMock(side_effect=[([], {}), ([], {}), ([], {})])

        adapter.get_items("tvdb", "show", range(205))

        assert [len(call.kwargs["json_data"]["ids"]) for call in adapter._request.call_args_list] == [100, 100, 5]

    def test_get_items_deduplicates_ids(self, adapter):
        adapter.cache = None
        adapter._request = MagicMock(return_value=([{"imdbid": "tt1", "title": "One", "released": None, "released_digital": None}], {}))

        result = adapter.get_items("imdb", "movie", ["tt1", "tt1"])

        assert list(result) == ["tt1"]
        adapter._request.assert_called_once_with("https://api.mdblist.com/imdb/movie/", json_data={"ids": ["tt1"]})

    @pytest.mark.parametrize(
        ("provider", "media_id", "response"),
        [
            ("imdb", "tt1", {"imdb_id": "tt1"}),
            ("tmdb", 101, {"ids": {"tmdb": 101}}),
            ("tvdb", 202, {"tvdb_id": 202}),
        ],
    )
    def test_get_items_matches_provider_id_response_variants(self, adapter, provider, media_id, response):
        adapter.cache = None
        response.update({"title": "Matched", "released": None, "released_digital": None})
        adapter._request = MagicMock(return_value=([response], {}))

        result = adapter.get_items(provider, "show" if provider == "tvdb" else "movie", [media_id])

        assert result[media_id].title == "Matched"

    def test_get_items_returns_only_items_present_in_partial_response(self, adapter, monkeypatch):
        logger = FakeLogger()
        monkeypatch.setattr("modules.mdblist.logger", logger)
        adapter.cache = None
        adapter._request = MagicMock(return_value=([{"id": 101, "title": "Found", "released": None, "released_digital": None}], {}))

        result = adapter.get_items("tmdb", "movie", [101, 202])

        assert list(result) == [101]
        assert any("1 of 2 requested tmdb IDs" in message for message in logger.warning_messages)

    def test_get_items_propagates_limit_reached_without_requesting_later_batches(self, adapter):
        adapter.cache = None
        adapter._request = MagicMock(side_effect=[([], {}), LimitReached("limit reached")])

        with pytest.raises(LimitReached, match="limit reached"):
            adapter.get_items("tmdb", "movie", range(250))

        assert adapter._request.call_count == 2

    def test_get_items_rejects_non_list_batch_response(self, adapter):
        adapter.cache = None
        adapter._request = MagicMock(return_value=({"items": []}, {}))

        with pytest.raises(Failed, match="Batch response must be a list"):
            adapter.get_items("tmdb", "movie", [101])

    def test_get_items_skips_non_dict_batch_entries(self, adapter, monkeypatch):
        # A batch response list with a malformed (non-object) entry should be skipped with a
        # warning rather than crashing the whole batch.
        logger = FakeLogger()
        monkeypatch.setattr("modules.mdblist.logger", logger)
        adapter.cache = None
        adapter._request = MagicMock(return_value=(["not-a-dict", {"id": 101, "title": "Found", "released": None, "released_digital": None}], {}))

        result = adapter.get_items("tmdb", "movie", [101])

        assert list(result) == [101]
        assert any("non-object entry" in message for message in logger.warning_messages)

    def test_bulk_results_feed_single_lookups_without_persistent_cache(self, adapter):
        adapter.cache = None
        adapter._request = MagicMock(
            return_value=(
                [
                    {"id": 101, "title": "One", "released": None, "released_digital": None},
                    {"id": 202, "title": "Two", "released": None, "released_digital": None},
                ],
                {},
            )
        )

        adapter.get_items("tmdb", "movie", [101, 202])
        first = adapter.get_movie(101)
        second = adapter.get_movie(202)

        assert first.title == "One"
        assert second.title == "Two"
        adapter._request.assert_called_once_with("https://api.mdblist.com/tmdb/movie/", json_data={"ids": [101, 202]})

    def test_bulk_lookup_reuses_run_cache_without_persistent_cache(self, adapter):
        adapter.cache = None
        adapter._request = MagicMock(return_value=([{"id": 101, "title": "One", "released": None, "released_digital": None}], {}))

        adapter.get_items("tmdb", "movie", [101])
        result = adapter.get_items("tmdb", "movie", [101])

        assert result[101].title == "One"
        assert adapter._request.call_count == 1

    def test_item_alias_is_reused_from_persistent_cache_on_next_run(self, adapter, tmp_path, monkeypatch):
        from modules.cache import Cache
        from modules.mdblist import MDbObj

        monkeypatch.setattr("modules.cache.logger", FakeLogger())
        cache = Cache(config_path=str(tmp_path / "config.yml"), expiration=60)
        fallback = MDbObj({"id": "tt2", "title": "Fallback", "released": None, "released_digital": None})
        adapter.cache = cache

        adapter.cache_item_alias("tmdb", "movie", 202, fallback)

        next_run = type(adapter).__new__(type(adapter))
        next_run.cache = cache
        next_run.expiration = 60
        next_run._run_cache = {}
        next_run._request = MagicMock()
        result = next_run.get_movie(202)

        assert result.title == "Fallback"
        next_run._request.assert_not_called()

    @pytest.mark.parametrize("digital_date", ["2020-08-12", None])
    def test_digital_lookup_enriches_batch_and_caches_result_across_runs(self, adapter, tmp_path, monkeypatch, digital_date):
        from datetime import datetime

        from modules.cache import Cache

        monkeypatch.setattr("modules.cache.logger", FakeLogger())
        monkeypatch.setattr("modules.mdblist.logger", FakeLogger())
        adapter.cache = Cache(config_path=str(tmp_path / "config.yml"), expiration=60)
        adapter._request = MagicMock(
            side_effect=[
                ([{"id": 524047, "title": "Greenland", "released": "2020-07-29"}], {}),
                ({"id": 524047, "title": "Greenland", "released_digital": digital_date}, {}),
            ]
        )
        adapter.get_items("tmdb", "movie", [524047])
        assert adapter.get_movie(524047).released_digital is None
        assert adapter._request.call_count == 1

        result = adapter.get_movie(524047, require_digital=True)
        expected = datetime(2020, 8, 12) if digital_date else None
        assert result.released_digital == expected
        assert result.digital_release_checked
        adapter._request.assert_called_with("https://api.mdblist.com/tmdb/movie/524047/", params={})
        assert adapter.get_movie(524047, require_digital=True) is result
        adapter._run_cache.clear()
        assert adapter.get_movie(524047, require_digital=True).released_digital == expected
        assert adapter._request.call_count == 2

    def test_digital_lookup_refreshes_legacy_cache_without_date(self, adapter, monkeypatch):
        monkeypatch.setattr("modules.mdblist.logger", FakeLogger())
        adapter.cache.query_mdb.return_value = ({"title": "Legacy", "released_digital": None, "digital_release_checked": False}, False)
        adapter._request = MagicMock(return_value=({"title": "Complete", "released_digital": "2020-08-12"}, {}))

        assert adapter.get_movie(524047).title == "Legacy"
        assert adapter.get_movie(524047, require_digital=True).title == "Complete"
        adapter._request.assert_called_once()
        adapter.cache.update_mdb.assert_called_once()

    def test_digital_lookup_after_batch_without_persistent_cache(self, adapter, monkeypatch):
        monkeypatch.setattr("modules.mdblist.logger", FakeLogger())
        adapter.cache = None
        adapter._request = MagicMock(side_effect=[([{"id": 101}], {}), ({"id": 101, "released_digital": None}, {})])
        adapter.get_items("tmdb", "movie", [101])
        result = adapter.get_movie(101, require_digital=True)
        assert result.digital_release_checked
        assert adapter.get_movie(101, require_digital=True) is result
        assert adapter._request.call_count == 2

    def test_digital_lookup_propagates_limit_without_marking_batch_complete(self, adapter, monkeypatch):
        from modules.mdblist import MDbObj

        monkeypatch.setattr("modules.mdblist.logger", FakeLogger())
        adapter.cache = None
        adapter._run_cache["tm101"] = MDbObj({"id": 101}, batch=True)
        adapter._request = MagicMock(side_effect=LimitReached("quota"))
        with pytest.raises(LimitReached, match="quota"):
            adapter.get_movie(101, require_digital=True)
        assert not adapter._run_cache["tm101"].digital_release_checked

    def test_ignore_cache_bypasses_and_does_not_replace_run_cache(self, adapter, monkeypatch):
        monkeypatch.setattr("modules.mdblist.logger", FakeLogger())
        adapter.cache = None
        adapter._run_cache["tm101"] = MagicMock(title="Cached")
        adapter._request = MagicMock(return_value=({"id": 101, "title": "Fresh", "released": None, "released_digital": None}, {}))

        result = adapter.get_item("tmdb", "movie", 101, ignore_cache=True)

        assert result.title == "Fresh"
        assert adapter._run_cache["tm101"].title == "Cached"

    @pytest.mark.parametrize("batch_size", [0, 101])
    def test_get_items_rejects_invalid_batch_size(self, adapter, batch_size):
        with pytest.raises(Failed, match=f"batch_size.*{batch_size}"):
            adapter.get_items("tmdb", "movie", [1], batch_size=batch_size)

    def test_sync_list_rejects_ambiguous_names(self, adapter):
        adapter._request = MagicMock(return_value=([{"id": 1, "name": "Favourites"}, {"id": 2, "name": "Favourites"}], {}))
        with pytest.raises(Failed, match="Multiple lists"):
            adapter.sync_list("Favourites", [])

    def test_sync_list_accepts_owned_numeric_id(self, adapter, monkeypatch):
        monkeypatch.setattr("modules.mdblist.logger", FakeLogger())
        adapter._request = MagicMock(return_value=([{"id": 123, "name": "Favourites"}], {}))
        adapter.get_tmdb_ids = MagicMock(return_value=[])

        adapter.sync_list(123, [], mode="sync")

        adapter.get_tmdb_ids.assert_called_once_with("mdblist_list", {"id": 123}, is_movie=None)

    def test_sync_list_rejects_unknown_numeric_id(self, adapter):
        adapter._request = MagicMock(return_value=([{"id": 123, "name": "Favourites"}], {}))

        with pytest.raises(Failed, match="list id 456 was not found"):
            adapter.sync_list(456, [])

        assert not any(call.args[0].endswith("/add") for call in adapter._request.call_args_list)

    def test_sync_list_uses_list_id_when_syncing(self, adapter, monkeypatch):
        monkeypatch.setattr("modules.mdblist.logger", FakeLogger())
        adapter._request = MagicMock(return_value=([{"id": 1, "name": "Favourites"}], {}))
        adapter.get_tmdb_ids = MagicMock(return_value=[])

        adapter.sync_list("Favourites", [])

        adapter.get_tmdb_ids.assert_called_once_with("mdblist_list", {"id": 1}, is_movie=None)

    def test_sync_list_logs_link_after_creating_list(self, adapter, monkeypatch):
        logs = FakeLogger()
        monkeypatch.setattr("modules.mdblist.logger", logs)
        adapter._request = MagicMock(side_effect=[([], {}), ({"id": 1}, {}), ([{"id": 1, "name": "New List", "user_name": "user", "slug": "new-list"}], {})])

        adapter.sync_list("New List", [], mode="append")

        assert logs.info_messages[-2:] == ["MDBList list New List updated (append)", "List: https://mdblist.com/lists/user/new-list"]

    def test_sync_list_only_removes_stale_and_adds_missing_items(self, adapter, monkeypatch):
        monkeypatch.setattr("modules.mdblist.logger", FakeLogger())
        adapter._request = MagicMock(return_value=([{"id": 1, "name": "Favourites"}], {}))
        adapter.get_tmdb_ids = MagicMock(return_value=[(1, "tmdb"), (3, "tmdb")])

        adapter.sync_list("Favourites", [(1, "tmdb"), (2, "tmdb")])

        remove_call = next(call for call in adapter._request.call_args_list if call.args[0].endswith("/items/remove"))
        add_call = next(call for call in adapter._request.call_args_list if call.args[0].endswith("/items/add"))
        assert remove_call.kwargs["json_data"] == {"movies": [{"tmdb": 3}]}
        assert add_call.kwargs["json_data"] == {"movies": [{"tmdb": 2}]}
        assert adapter._request.call_args_list.index(remove_call) < adapter._request.call_args_list.index(add_call)

    def test_sync_list_unchanged_items_make_no_write_requests(self, adapter, monkeypatch):
        logs = FakeLogger()
        monkeypatch.setattr("modules.mdblist.logger", logs)
        adapter._request = MagicMock(return_value=([{"id": 1, "name": "Favourites", "user_name": "user", "slug": "favourites"}], {}))
        adapter.get_tmdb_ids = MagicMock(return_value=[(10, "tmdb_show"), (20, "tmdb_show")])

        adapter.sync_list("Favourites", [(10, "tmdb_show"), (20, "tmdb_show"), (20, "tmdb_show")])

        assert not any("/items/add" in call.args[0] or "/items/remove" in call.args[0] for call in adapter._request.call_args_list)
        assert logs.info_messages[-2:] == ["MDBList list Favourites already up to date (sync)", "List: https://mdblist.com/lists/user/favourites"]

    def test_sync_list_limits_removals_to_requested_media_types(self, adapter, monkeypatch):
        logs = FakeLogger()
        monkeypatch.setattr("modules.mdblist.logger", logs)
        adapter._request = MagicMock(return_value=([{"id": 1, "name": "Favourites", "user_name": "user", "slug": "favourites"}], {}))
        adapter.get_tmdb_ids = MagicMock(return_value=[(1, "tmdb"), (2, "tmdb_show")])

        adapter.sync_list("Favourites", [], removal_types={"tmdb"})

        remove_call = next(call for call in adapter._request.call_args_list if call.args[0].endswith("/items/remove"))
        assert remove_call.kwargs["json_data"] == {"movies": [{"tmdb": 1}]}
        assert sum(call.args[0].endswith("/lists/user") for call in adapter._request.call_args_list) == 1
        assert logs.info_messages[-2:] == ["MDBList list Favourites updated (sync)", "List: https://mdblist.com/lists/user/favourites"]

    @pytest.mark.parametrize("mode, removes", [("sync", True), ("append", False)])
    def test_sync_list_empty_results_respect_mode(self, adapter, monkeypatch, mode, removes):
        monkeypatch.setattr("modules.mdblist.logger", FakeLogger())
        adapter._request = MagicMock(return_value=([{"id": 1, "name": "Favourites"}], {}))
        adapter.get_tmdb_ids = MagicMock(return_value=[(1, "tmdb")])

        adapter.sync_list("Favourites", [], mode=mode)

        assert any(call.args[0].endswith("/items/remove") for call in adapter._request.call_args_list) is removes


@pytest.mark.parametrize("metadata_succeeds", [False, True])
def test_daily_quota_preserved_during_list_loading(monkeypatch, metadata_succeeds):
    from modules.mdblist import MDBList, MDBListLimitReached
    from modules.util import ServiceError

    monkeypatch.setattr("modules.mdblist.time.sleep", lambda _: None)
    adapter = MDBList.__new__(MDBList)
    adapter.apikey = "private-key"
    adapter.supporter = False
    adapter.limit = False
    adapter.requests = MagicMock()
    quota = MagicMock(status_code=429)
    quota.json.return_value = {"error": "Daily API limit exceeded!"}
    metadata = MagicMock(status_code=200)
    metadata.json.return_value = {"items": 1}
    adapter.requests.get.side_effect = [metadata, quota] if metadata_succeeds else [quota]

    with pytest.raises(MDBListLimitReached) as caught:
        adapter.get_tmdb_ids("mdblist_list", {"id": 123}, is_movie=True)

    assert isinstance(caught.value, ServiceError)
    assert isinstance(caught.value, LimitReached)
    assert adapter.limit is True
    assert "Wait for the daily quota to reset" in str(caught.value)
    assert str(caught.value).count("MDBList Error:") == 1
    assert adapter.requests.get.call_count == (2 if metadata_succeeds else 1)


@pytest.mark.parametrize(("data", "identity"), [({"title": "Example Movie", "imdbid": "tt123"}, "IMDb: tt123"), ({"title": "Example Movie", "tmdbid": 42}, "TMDb: 42")])
def test_invalid_score_warning_identifies_movie(monkeypatch, data, identity):
    from modules.mdblist import MDbObj

    logger = FakeLogger()
    monkeypatch.setattr("modules.mdblist.logger", logger)
    MDbObj({**data, "score": -2})
    assert len(logger.warning_messages) == 1
    assert f"Example Movie ({identity}): score rating value -2" in logger.warning_messages[0]
