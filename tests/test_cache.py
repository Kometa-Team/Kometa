"""Tests for modules/cache.py — the SQLite caching layer.

The Cache class uses real SQLite databases (no mocking the DB layer).
Every test creates an isolated cache file via tmp_path so there's zero
cross-test contamination.
"""

from __future__ import annotations

import os
import sqlite3
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from datetime import datetime, timedelta
from types import SimpleNamespace

import pytest

from modules.cache import Cache
from tests.conftest import FakeLogger

# ═══════════════════════════════════════════════════════════════════════
# Helpers
# ═══════════════════════════════════════════════════════════════════════


def make_cache(tmp_path: pytest.TempPathFactory, expiration: int = 30) -> Cache:
    """Build a Cache backed by an isolated SQLite file in tmp_path."""
    import modules.util as util
    from modules import cache as cache_module

    cache_module.logger = FakeLogger()
    util.logger = FakeLogger()
    return Cache(config_path=str(tmp_path / "config.yml"), expiration=expiration)


def table_exists(cache: Cache, table_name: str) -> bool:
    with sqlite3.connect(cache.cache_path) as conn:
        with closing(conn.cursor()) as cur:
            cur.execute(
                "SELECT count(name) FROM sqlite_master WHERE type='table' AND name=?",
                (table_name,),
            )
            return cur.fetchone()[0] > 0


def make_tmdb_episode(show_id=209867, episode_id=6855841, season_number=1, episode_number=28, vote_average=9.5, imdb_id=None, tvdb_id=None):
    return SimpleNamespace(
        tmdb_id=show_id,
        episode_id=episode_id,
        season_number=season_number,
        episode_number=episode_number,
        title="The Measure of a Hero",
        air_date=None,
        overview="",
        still_url="https://image.tmdb.org/episode.jpg",
        vote_count=10,
        vote_average=vote_average,
        imdb_id=imdb_id,
        tvdb_id=tvdb_id,
    )


# ═══════════════════════════════════════════════════════════════════════
# Init
# ═══════════════════════════════════════════════════════════════════════


class TestInit:
    def test_creates_cache_file(self, tmp_path):
        cache = make_cache(tmp_path)
        assert os.path.exists(cache.cache_path)

    def test_drops_legacy_mdb_cache(self, tmp_path):
        with sqlite3.connect(tmp_path / "config.cache") as connection:
            connection.execute("CREATE TABLE mdb_data5 (key_id TEXT UNIQUE, letterboxd_rating REAL)")
            connection.execute("INSERT INTO mdb_data5 (key_id, letterboxd_rating) VALUES (?, ?)", ("legacy", 4.6))

        cache = make_cache(tmp_path)

        assert not table_exists(cache, "mdb_data5")
        assert table_exists(cache, "mdb_data6")
        assert cache.query_mdb("legacy", expiration=30) == ({}, None)

    def test_creates_expected_tables(self, tmp_path):
        cache = make_cache(tmp_path)
        for table in [
            "guids_map",
            "imdb_to_tmdb_map",
            "letterboxd_map",
            "mojo_map",
            "omdb_data3",
            "mdb_data6",
            "anidb_data4",
            "anime_map",
            "mal_data4",
            "tmdb_movie_data2",
            "tmdb_show_data4",
            "tmdb_content_rating",
            "image_maps",
            "radarr_adds",
            "sonarr_adds",
            "serializd_watched_sync",
            "list_cache",
            "list_ids",
            "imdb_keywords",
            "imdb_ratings",
            "imdb_genres",
            "imdb_parental",
            "ergast_race",
            "overlay_value_cache",
            "testing",
            "letterboxd_incremental_state",
        ]:
            assert table_exists(cache, table), f"Table {table} not created"


class TestSerializdWatchedSync:
    def test_records_and_queries_synced_episodes(self, tmp_path):
        cache = make_cache(tmp_path)

        cache.update_serializd_watched("account-a", 1429, 1, [3, 1, 3])

        assert sorted(cache.query_serializd_watched("account-a", 1429, 1)) == [1, 3]

    def test_records_are_scoped_to_account_show_and_season(self, tmp_path):
        cache = make_cache(tmp_path)
        cache.update_serializd_watched("account-a", 1429, 1, [1])

        assert cache.query_serializd_watched("account-b", 1429, 1) == []
        assert cache.query_serializd_watched("account-a", 9999, 1) == []
        assert cache.query_serializd_watched("account-a", 1429, 2) == []

    def test_drops_old_table_names(self, tmp_path):
        cache = make_cache(tmp_path)
        for old_table in ["imdb_map", "mdb_data", "omdb_data", "tvdb_data", "anidb_data", "mal_data", "tmdb_movie_data", "tmdb_show_data"]:
            assert not table_exists(cache, old_table), f"Old table {old_table} not dropped"

    def test_cache_path_derived_from_config(self, tmp_path):
        cache = make_cache(tmp_path)
        assert cache.cache_path == os.path.join(str(tmp_path), "config.cache")

    def test_expiration_stored(self, tmp_path):
        cache = make_cache(tmp_path, expiration=90)
        assert cache.expiration == 90


# ═══════════════════════════════════════════════════════════════════════
# TMDb episode cache
# ═══════════════════════════════════════════════════════════════════════


class TestTMDbEpisodeCache:
    @pytest.mark.parametrize(("show_id", "season", "episode"), [(209867, 1, 29), (209867, 2, 1), (999, 1, 1)])
    def test_episode_moves_to_current_position_without_affecting_other_entries(self, tmp_path, show_id, season, episode):
        cache = make_cache(tmp_path)
        original = make_tmdb_episode()
        cache.update_tmdb_episode(False, original, "en", 30)
        cache.update_tmdb_episode(False, original, "fr", 30)
        cache.update_tmdb_episode(False, make_tmdb_episode(episode_id=999, episode_number=30), "en", 30)

        moved = make_tmdb_episode(show_id=show_id, season_number=season, episode_number=episode)
        cache.update_tmdb_episode(False, moved, "en", 30)

        assert cache.query_tmdb_episode(209867, 1, 28, "en", 30) == ({}, None)
        positional, _ = cache.query_tmdb_episode(show_id, season, episode, "en", 30)
        direct, _ = cache.query_tmdb_episode_by_id(original.episode_id, "en", 30)
        assert positional == direct
        assert (direct["tmdb_id"], direct["season_number"], direct["episode_number"]) == (show_id, season, episode)
        french, _ = cache.query_tmdb_episode_by_id(original.episode_id, "fr", 30)
        assert (french["tmdb_id"], french["season_number"], french["episode_number"]) == (209867, 1, 28)
        assert cache.query_tmdb_episode_by_id(999, "en", 30)[0]["episode_number"] == 30

    def test_moved_episode_replaces_occupied_position_without_inheriting_external_ids(self, tmp_path):
        cache = make_cache(tmp_path)
        cache.update_tmdb_episode(False, make_tmdb_episode(), "en", 30)
        cache.update_tmdb_episode(False, make_tmdb_episode(episode_id=123, episode_number=29, imdb_id="tt123", tvdb_id=456), "en", 30)

        cache.update_tmdb_episode(False, make_tmdb_episode(episode_number=29), "en", 30)

        assert cache.query_tmdb_episode(209867, 1, 28, "en", 30) == ({}, None)
        assert cache.query_tmdb_episode_by_id(123, "en", 30) == ({}, None)
        current, _ = cache.query_tmdb_episode_by_id(6855841, "en", 30)
        assert current["episode_number"] == 29
        assert current["imdb_id"] == ""
        assert current["tvdb_id"] is None

    def test_failed_move_rolls_back_stale_entry_removal(self, tmp_path):
        cache = make_cache(tmp_path)
        cache.update_tmdb_episode(False, make_tmdb_episode(), "en", 30)
        with sqlite3.connect(cache.cache_path) as connection:
            connection.execute("CREATE TRIGGER fail_episode_update BEFORE UPDATE ON tmdb_episode_data2 BEGIN SELECT RAISE(ABORT, 'test write failure'); END")

        with pytest.raises(sqlite3.IntegrityError, match="test write failure"):
            cache.update_tmdb_episode(False, make_tmdb_episode(episode_number=29), "en", 30)

        original, _ = cache.query_tmdb_episode_by_id(6855841, "en", 30)
        assert original["episode_number"] == 28
        assert cache.query_tmdb_episode(209867, 1, 29, "en", 30) == ({}, None)

    def test_episode_is_queryable_by_position_and_direct_id(self, tmp_path):
        cache = make_cache(tmp_path)
        episode = make_tmdb_episode()

        cache.update_tmdb_episode(False, episode, "en", 30)

        positional, positional_expired = cache.query_tmdb_episode(209867, 1, 28, "en", 30)
        direct, direct_expired = cache.query_tmdb_episode_by_id(6855841, "en", 30)
        assert positional["episode_id"] == 6855841
        assert direct["tmdb_id"] == 209867
        assert direct["season_number"] == 1
        assert direct["episode_number"] == 28
        assert positional_expired is False
        assert direct_expired is False

    def test_direct_id_entry_expires_with_positional_entry(self, tmp_path):
        cache = make_cache(tmp_path)
        cache.update_tmdb_episode(False, make_tmdb_episode(), "en", 30)
        stale = (datetime.now() - timedelta(days=31)).strftime("%Y-%m-%d")
        with sqlite3.connect(cache.cache_path) as connection:
            connection.execute("UPDATE tmdb_episode_data2 SET expiration_date = ? WHERE episode_id = ?", (stale, 6855841))

        _, expired = cache.query_tmdb_episode_by_id(6855841, "en", 30)

        assert expired is True

    def test_repeated_writes_do_not_duplicate_episode(self, tmp_path):
        cache = make_cache(tmp_path)
        episode = make_tmdb_episode()
        cache.update_tmdb_episode(False, episode, "en", 30)
        cache.update_tmdb_episode(False, episode, "en", 30)
        with sqlite3.connect(cache.cache_path) as connection:
            count = connection.execute("SELECT COUNT(*) FROM tmdb_episode_data2 WHERE episode_id = ? AND language = ?", (6855841, "en")).fetchone()[0]

        assert count == 1

    @pytest.mark.parametrize("value", [-0.1, 10.1, float("nan"), float("inf"), "bad", True])
    def test_invalid_rating_is_not_written(self, tmp_path, value):
        from modules import cache as cache_module

        cache = make_cache(tmp_path)

        cache.update_tmdb_episode(False, make_tmdb_episode(vote_average=value), "en", 30)

        assert cache.query_tmdb_episode_by_id(6855841, "en", 30) == ({}, None)
        assert any(f"TMDb Warning: vote_average rating value {value}" in message for message in cache_module.logger.warning_messages)

    def test_partial_season_write_preserves_richer_external_ids(self, tmp_path):
        cache = make_cache(tmp_path)
        cache.update_tmdb_episode(False, make_tmdb_episode(imdb_id="tt1234567", tvdb_id=7654321), "en", 30)
        cache.update_tmdb_episode(False, make_tmdb_episode(imdb_id=None, tvdb_id=None), "en", 30)

        direct, _ = cache.query_tmdb_episode_by_id(6855841, "en", 30)

        assert direct["imdb_id"] == "tt1234567"
        assert direct["tvdb_id"] == 7654321

    def test_legacy_table_adds_nullable_episode_id(self, tmp_path):
        cache_path = tmp_path / "config.cache"
        with sqlite3.connect(cache_path) as connection:
            connection.execute("""CREATE TABLE tmdb_episode_data2 (
                    key INTEGER PRIMARY KEY,
                    tmdb_id INTEGER,
                    season_number INTEGER,
                    episode_number INTEGER,
                    language TEXT,
                    title TEXT,
                    air_date TEXT,
                    overview TEXT,
                    still_url TEXT,
                    vote_count INTEGER,
                    vote_average REAL,
                    imdb_id TEXT,
                    tvdb_id INTEGER,
                    expiration_date TEXT,
                    UNIQUE(tmdb_id, season_number, episode_number, language))""")
            connection.execute(
                "INSERT INTO tmdb_episode_data2(tmdb_id, season_number, episode_number, language, title, expiration_date) VALUES(?, ?, ?, ?, ?, ?)",
                (209867, 1, 28, "en", "Legacy Episode", datetime.now().strftime("%Y-%m-%d")),
            )

        cache = make_cache(tmp_path)
        with sqlite3.connect(cache.cache_path) as connection:
            columns = [row[1] for row in connection.execute("PRAGMA table_info(tmdb_episode_data2)").fetchall()]
            episode_id = connection.execute("SELECT episode_id FROM tmdb_episode_data2 WHERE tmdb_id = ?", (209867,)).fetchone()[0]

        assert "episode_id" in columns
        assert episode_id is None


# ═══════════════════════════════════════════════════════════════════════
# _query_map / _update_map (core internals)
# ═══════════════════════════════════════════════════════════════════════


class TestTVDbCache:
    @staticmethod
    def entry(is_movie, title=None):
        return SimpleNamespace(
            tvdb_id=81189,
            is_movie=is_movie,
            title=title or ("Scoutman" if is_movie else "Breaking Bad"),
            status="Ended",
            summary="Summary",
            poster_url="poster",
            background_url="background",
            logo_url="logo",
            icon_url="icon",
            release_date=datetime(2001, 10, 27),
            genres=["Drama"],
        )

    @pytest.mark.parametrize("first_is_movie", [False, True])
    def test_movie_and_show_with_same_id_are_cached_independently(self, tmp_path, first_is_movie):
        cache = make_cache(tmp_path)
        cache.update_tvdb(False, self.entry(first_is_movie), 30)
        cache.update_tvdb(False, self.entry(not first_is_movie), 30)
        cache.update_tvdb(False, self.entry(first_is_movie, title="Updated"), 30)

        first, expired = cache.query_tvdb(81189, first_is_movie, 30)
        other, other_expired = cache.query_tvdb(81189, not first_is_movie, 30)
        assert first["title"] == "Updated"
        assert other["title"] == self.entry(not first_is_movie).title
        assert first["type"] != other["type"]
        assert expired is False and other_expired is False

    @pytest.mark.parametrize("age", [0, 31])
    def test_migrates_legacy_rows_preserving_data_and_expiration(self, tmp_path, age):
        insertion_date = (datetime.now() - timedelta(days=age)).strftime("%Y-%m-%d")
        with sqlite3.connect(tmp_path / "config.cache") as connection:
            connection.execute("""CREATE TABLE tvdb_data5 (
                key INTEGER PRIMARY KEY, tvdb_id INTEGER UNIQUE, type TEXT, title TEXT,
                status TEXT, summary TEXT, poster_url TEXT, background_url TEXT, logo_url TEXT,
                icon_url TEXT, release_date TEXT, genres TEXT, expiration_date TEXT)""")
            connection.execute(
                "INSERT INTO tvdb_data5 (tvdb_id, type, title, status, summary, poster_url, background_url, logo_url, icon_url, release_date, genres, expiration_date) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (81189, "show", "Breaking Bad", "Ended", "Summary", "poster", "background", "logo", "icon", "2008-01-20", "Drama|Crime", insertion_date),
            )

        cache = make_cache(tmp_path)
        data, expired = cache.query_tvdb(81189, False, 30)
        assert data == {
            "tvdb_id": 81189,
            "type": "show",
            "title": "Breaking Bad",
            "status": "Ended",
            "summary": "Summary",
            "poster_url": "poster",
            "background_url": "background",
            "logo_url": "logo",
            "icon_url": "icon",
            "release_date": datetime(2008, 1, 20),
            "genres": "Drama|Crime",
        }
        assert expired is (age > 30)
        assert not table_exists(cache, "tvdb_data5")
        cache.update_tvdb(False, self.entry(True), 30)

        reopened = make_cache(tmp_path)
        assert reopened.query_tvdb(81189, False, 30) == (data, expired)
        assert reopened.query_tvdb(81189, True, 30)[0]["title"] == "Scoutman"


class TestQueryMap:
    def test_update_then_query_round_trip(self, tmp_path):
        cache = make_cache(tmp_path)
        cache._update_map("letterboxd_map", "letterboxd_id", "lb-1", "tmdb_id", "12345", expired=False)
        result, expired = cache._query_map("letterboxd_map", "lb-1", "letterboxd_id", "tmdb_id")
        assert result == 12345
        assert expired is False

    def test_query_missing_key_returns_none(self, tmp_path):
        cache = make_cache(tmp_path)
        result, expired = cache._query_map("letterboxd_map", "does-not-exist", "letterboxd_id", "tmdb_id")
        assert result is None
        assert expired is None

    def test_expired_entry(self, tmp_path):
        cache = make_cache(tmp_path, expiration=30)
        long_ago = (datetime.now() - timedelta(days=999)).strftime("%Y-%m-%d")
        with sqlite3.connect(cache.cache_path) as conn:
            conn.execute("INSERT OR IGNORE INTO letterboxd_map(letterboxd_id) VALUES(?)", ("stale-id",))
            conn.execute(
                "UPDATE letterboxd_map SET tmdb_id = ?, expiration_date = ? WHERE letterboxd_id = ?",
                ("99999", long_ago, "stale-id"),
            )
        result, expired = cache._query_map("letterboxd_map", "stale-id", "letterboxd_id", "tmdb_id")
        assert result == 99999
        assert expired is True

    def test_numeric_id_conversion(self, tmp_path):
        cache = make_cache(tmp_path)
        cache._update_map("letterboxd_map", "letterboxd_id", "lb-2", "tmdb_id", "42", expired=False)
        result, _ = cache._query_map("letterboxd_map", "lb-2", "letterboxd_id", "tmdb_id")
        assert result == 42
        assert isinstance(result, int)

    def test_string_id_preserved_when_contains_underscore(self, tmp_path):
        cache = make_cache(tmp_path)
        cache._update_map("letterboxd_map", "letterboxd_id", "lb-3", "tmdb_id", "tvdb_season:123_1", expired=False)
        result, _ = cache._query_map("letterboxd_map", "lb-3", "letterboxd_id", "tmdb_id")
        assert isinstance(result, str)
        assert "_" in result

    def test_query_with_media_type(self, tmp_path):
        cache = make_cache(tmp_path)
        cache._update_map("imdb_to_tmdb_map", "imdb_id", "imdb-1", "tmdb_id", "777", expired=False, media_type="movie")
        result, expired = cache._query_map("imdb_to_tmdb_map", "imdb-1", "imdb_id", "tmdb_id", media_type="movie")
        assert result == 777
        assert expired is False


# ═══════════════════════════════════════════════════════════════════════
# Public map methods
# ═══════════════════════════════════════════════════════════════════════


class TestLetterboxdMap:
    def test_round_trip(self, tmp_path):
        cache = make_cache(tmp_path)
        cache.update_letterboxd_map(False, "lb-film", 9001)
        result, expired = cache.query_letterboxd_map("lb-film")
        assert result == 9001
        assert expired is False

    def test_missing(self, tmp_path):
        cache = make_cache(tmp_path)
        result, expired = cache.query_letterboxd_map("does-not-exist")
        assert result is None
        assert expired is None


class TestImdbToTmdbMap:
    def test_round_trip(self, tmp_path):
        cache = make_cache(tmp_path)
        cache.update_imdb_to_tmdb_map("movie", False, "tt123", "456")
        result, expired = cache.query_imdb_to_tmdb_map("tt123", imdb=True)
        assert result == 456
        assert expired is False

    def test_missing(self, tmp_path):
        cache = make_cache(tmp_path)
        result, expired = cache.query_imdb_to_tmdb_map("tt999", imdb=True)
        assert result is None
        assert expired is None

    def test_reverse_lookup_tmdb_to_imdb(self, tmp_path):
        cache = make_cache(tmp_path)
        cache.update_imdb_to_tmdb_map("movie", False, "tt456", "789")
        result, expired = cache.query_imdb_to_tmdb_map("789", imdb=False)
        assert result == "tt456"
        assert expired is False


class TestGuidMap:
    def test_round_trip(self, tmp_path):
        cache = make_cache(tmp_path)
        cache.update_guid_map("plex://movie/abc123", "550", "tt999", False, "movie")
        t_id, imdb_id, media_type, expired = cache.query_guid_map("plex://movie/abc123")
        assert t_id == [550]
        assert imdb_id == ["tt999"]
        assert media_type == "movie"
        assert expired is False

    def test_missing(self, tmp_path):
        cache = make_cache(tmp_path)
        t_id, imdb_id, media_type, expired = cache.query_guid_map("plex://movie/does-not-exist")
        assert t_id is None
        assert imdb_id is None
        assert media_type is None
        assert expired is None

    def test_multiple_t_ids(self, tmp_path):
        cache = make_cache(tmp_path)
        cache.update_guid_map("plex://show/xyz", "101, 102", "tt001", False, "show")
        t_id, _, _, _ = cache.query_guid_map("plex://show/xyz")
        assert t_id == [101, 102]

    def test_update_overwrites(self, tmp_path):
        cache = make_cache(tmp_path)
        cache.update_guid_map("plex://movie/abc123", "550", "tt999", False, "movie")
        cache.update_guid_map("plex://movie/abc123", "551", "tt888", False, "movie")
        t_id, imdb_id, _, _ = cache.query_guid_map("plex://movie/abc123")
        assert t_id == [551]
        assert imdb_id == ["tt888"]


class TestMojoMap:
    def test_round_trip(self, tmp_path):
        cache = make_cache(tmp_path)
        cache.update_mojo_map(False, "https://mojo.com/film/123", "tt99999")
        result, expired = cache.query_mojo_map("https://mojo.com/film/123")
        assert result == "tt99999"
        assert expired is False


# ═══════════════════════════════════════════════════════════════════════
# Data caching (uses SimpleNamespace for structured objects)
# ═══════════════════════════════════════════════════════════════════════


def _make_mdb_obj(**overrides):
    defaults = {
        "title": "Test Movie",
        "year": 2023,
        "released": datetime(2023, 6, 1),
        "released_digital": None,
        "type": "movie",
        "imdbid": "tt123",
        "traktid": "1",
        "tmdbid": "550",
        "score": 8,
        "average": 7.5,
        "imdb_rating": 8.0,
        "metacritic_rating": 75,
        "metacriticuser_rating": None,
        "trakt_rating": None,
        "tomatoes_rating": None,
        "tomatoesaudience_rating": None,
        "tmdb_rating": None,
        "letterboxd_rating": None,
        "myanimelist_rating": None,
        "content_rating": "PG-13",
        "commonsense": None,
        "age_rating": None,
    }
    defaults.update(overrides)
    return SimpleNamespace(**defaults)


class TestMdbCache:
    def test_round_trip(self, tmp_path):
        cache = make_cache(tmp_path)
        mdb_obj = _make_mdb_obj()
        cache.update_mdb(False, "mdb-key-1", mdb_obj, expiration=30)
        result, expired = cache.query_mdb("mdb-key-1", expiration=30)
        assert result["title"] == "Test Movie"
        assert result["year"] == 2023
        assert expired is False

    def test_migrates_existing_mdb_cache_without_discarding_rows(self, tmp_path):
        cache = make_cache(tmp_path)
        cache.update_mdb(False, "legacy", _make_mdb_obj(), expiration=30)
        cache._connection.close()
        with sqlite3.connect(cache.cache_path) as connection:
            connection.execute("ALTER TABLE mdb_data6 DROP COLUMN digital_release_checked")
        migrated = make_cache(tmp_path)
        data, expired = migrated.query_mdb("legacy", expiration=30)
        assert expired is False
        assert data["title"] == "Test Movie"
        assert data["digital_release_checked"] is False

    def test_existing_digital_date_is_complete_without_new_marker(self, tmp_path):
        cache = make_cache(tmp_path)
        cache.update_mdb(False, "legacy", _make_mdb_obj(released_digital=datetime(2020, 8, 12)), expiration=30)
        data, _ = cache.query_mdb("legacy", expiration=30)
        assert data["digital_release_checked"] is True

    def test_missing(self, tmp_path):
        cache = make_cache(tmp_path)
        result, expired = cache.query_mdb("no-such-key", expiration=30)
        assert result == {}
        assert expired is None

    def test_cached_myanimelist_rating_is_parsed(self, tmp_path):
        from modules.mdblist import MDbObj

        cache = make_cache(tmp_path)
        cache.update_mdb(False, "mal", _make_mdb_obj(myanimelist_rating=8.45), expiration=30)
        result, expired = cache.query_mdb("mal", expiration=30)

        assert expired is False
        assert {"source": "myanimelist", "value": 8.45} in result["ratings"]
        assert MDbObj(result).myanimelist_rating == 8.45

    @pytest.mark.parametrize("commonsense", [True, False])
    def test_cached_commonsense_flag_matches_what_was_stored(self, tmp_path, commonsense):
        from modules.mdblist import MDbObj

        cache = make_cache(tmp_path)
        cache.update_mdb(False, "cs", _make_mdb_obj(commonsense=commonsense, age_rating=11), expiration=30)
        result, _ = cache.query_mdb("cs", expiration=30)

        assert MDbObj(result).commonsense is commonsense

    def test_invalid_rating_is_not_written(self, tmp_path):
        cache = make_cache(tmp_path)

        cache.update_mdb(False, "invalid", _make_mdb_obj(letterboxd_rating=5.1), expiration=30)

        assert cache.query_mdb("invalid", expiration=30) == ({}, None)

    def test_stale_invalid_rating_is_evicted(self, tmp_path):
        from modules import cache as cache_module

        cache = make_cache(tmp_path)
        cache.update_mdb(False, "stale", _make_mdb_obj(), expiration=30)
        with sqlite3.connect(cache.cache_path) as connection:
            connection.execute("UPDATE mdb_data6 SET letterboxd_rating = ? WHERE key_id = ?", (5.1, "stale"))

        assert cache.query_mdb("stale", expiration=30) == ({}, None)
        with sqlite3.connect(cache.cache_path) as connection:
            count = connection.execute("SELECT COUNT(*) FROM mdb_data6 WHERE key_id = ?", ("stale",)).fetchone()[0]
        assert count == 0
        assert any("MDBList Warning: letterboxd rating value 5.1" in message and "cached value will be evicted" in message for message in cache_module.logger.warning_messages)


def _make_anidb_obj(**overrides):
    defaults = {
        "main_title": "Fullmetal Alchemist",
        "titles": ["FMA", "Hagane no"],
        "studio": "Bones",
        "rating": 8.5,
        "average": 8.0,
        "score": 9,
        "released": datetime(2003, 10, 4),
        "tags": ["action", "fantasy"],
        "mal_id": "123",
        "imdb_id": "tt1355642",
        "tmdb_id": "46298",
        "tmdb_type": "tv",
    }
    defaults.update(overrides)
    return SimpleNamespace(**defaults)


class TestAnidbCache:
    def test_round_trip(self, tmp_path):
        cache = make_cache(tmp_path)
        anidb_obj = _make_anidb_obj()
        cache.update_anidb(False, 12345, anidb_obj, expiration=30)
        result, expired = cache.query_anidb(12345, expiration=30)
        assert result["main_title"] == "Fullmetal Alchemist"
        assert expired is False

    def test_missing(self, tmp_path):
        cache = make_cache(tmp_path)
        result, expired = cache.query_anidb(99999, expiration=30)
        assert result == {}
        assert expired is None


def _make_mal_obj(**overrides):
    defaults = {
        "title": "Attack on Titan",
        "title_english": None,
        "title_japanese": None,
        "status": "finished_airing",
        "airing": False,
        "aired": datetime(2013, 4, 7),
        "rating": "R",
        "score": 8.5,
        "rank": 1,
        "popularity": 1,
        "genres": ["Action"],
        "explicit_genres": [],
        "themes": [],
        "demographics": [],
        "studio": "WIT Studio",
    }
    defaults.update(overrides)
    return SimpleNamespace(**defaults)


class TestMalCache:
    def test_round_trip(self, tmp_path):
        cache = make_cache(tmp_path)
        mal_obj = _make_mal_obj()
        cache.update_mal(False, 54321, mal_obj, expiration=30)
        result, expired = cache.query_mal(54321, expiration=30)
        assert result["title"] == "Attack on Titan"
        assert expired is False


class TestImdbKeywords:
    def test_round_trip(self, tmp_path):
        cache = make_cache(tmp_path)
        keywords = {"violence": (100, 200), "gore": (50, 150)}
        cache.update_imdb_keywords(False, "tt999", keywords, expiration=30)
        result, expired = cache.query_imdb_keywords("tt999", expiration=30)
        assert result == {"violence": (100, 200), "gore": (50, 150)}
        assert expired is False

    def test_missing(self, tmp_path):
        cache = make_cache(tmp_path)
        result, expired = cache.query_imdb_keywords("tt000", expiration=30)
        assert result == {}
        assert expired is None

    def test_round_trip_empty_keywords(self, tmp_path):
        cache = make_cache(tmp_path)
        cache.update_imdb_keywords(None, "tt0000001", {}, expiration=30)
        result, expired = cache.query_imdb_keywords("tt0000001", expiration=30)
        assert result == {}
        assert expired is False

    def test_round_trip_keyword_with_colon(self, tmp_path):
        cache = make_cache(tmp_path)
        keywords = {"9:11": (3, 5), "time 12:00": (1, 2), "title: subtitle": (4, 6)}
        cache.update_imdb_keywords(None, "tt0000002", keywords, expiration=30)
        result, expired = cache.query_imdb_keywords("tt0000002", expiration=30)
        assert result == keywords
        assert expired is False

    def test_malformed_and_null_cached_keywords_are_skipped(self, tmp_path):
        cache = make_cache(tmp_path)
        with cache.connection as connection:
            connection.execute("INSERT INTO imdb_keywords(imdb_id, keywords, expiration_date) VALUES(?, ?, ?)", ("tt0000003", "valid:2:4|bad:notint:5|truncated", datetime.now().strftime("%Y-%m-%d")))
            connection.execute("INSERT INTO imdb_keywords(imdb_id, keywords, expiration_date) VALUES(?, ?, ?)", ("tt0000004", None, datetime.now().strftime("%Y-%m-%d")))

        result, expired = cache.query_imdb_keywords("tt0000003", expiration=30)
        assert result == {"valid": (2, 4)}
        assert expired is False

        null_result, null_expired = cache.query_imdb_keywords("tt0000004", expiration=30)
        assert null_result == {}
        assert null_expired is False


class TestImdbRatings:
    def test_round_trip_including_missing_rating(self, tmp_path):
        cache = make_cache(tmp_path)
        cache.update_imdb_ratings({"tt0111161": 9.3, "tt0000000": None}, expiration=30)
        fresh, missing = cache.query_imdb_ratings(["tt0111161", "tt0000000", "tt9999999"], expiration=30)
        assert fresh == {"tt0111161": 9.3, "tt0000000": None}
        assert missing == ["tt9999999"]

    def test_expired_row_is_missing_and_refresh_resets_ttl(self, tmp_path):
        cache = make_cache(tmp_path, expiration=10)
        cache.update_imdb_ratings({"tt0111161": 7.5}, expiration=10)
        old = (datetime.now() - timedelta(days=11)).strftime("%Y-%m-%d")
        with sqlite3.connect(cache.cache_path) as conn:
            conn.execute("UPDATE imdb_ratings SET expiration_date = ?", (old,))
        fresh, missing = cache.query_imdb_ratings(["tt0111161"], expiration=10)
        assert fresh == {}
        assert missing == ["tt0111161"]

        cache.update_imdb_ratings({"tt0111161": 8.1}, expiration=10)
        with sqlite3.connect(cache.cache_path) as conn:
            conn.row_factory = sqlite3.Row
            stored = conn.execute("SELECT average_rating, expiration_date FROM imdb_ratings WHERE imdb_id = ?", ("tt0111161",)).fetchone()
        assert stored["average_rating"] == 8.1
        assert stored["expiration_date"] == datetime.now().strftime("%Y-%m-%d")
        fresh, missing = cache.query_imdb_ratings(["tt0111161"], expiration=10)
        assert fresh == {"tt0111161": 8.1}
        assert missing == []

    def test_new_rows_are_staggered_inside_the_expiration_window(self, tmp_path):
        cache = make_cache(tmp_path, expiration=10)
        cache.update_imdb_ratings({"tt0111161": 7.5}, expiration=10)
        with sqlite3.connect(cache.cache_path) as conn:
            conn.row_factory = sqlite3.Row
            stored = conn.execute("SELECT expiration_date FROM imdb_ratings WHERE imdb_id = ?", ("tt0111161",)).fetchone()
        age_days = (datetime.now() - datetime.strptime(stored["expiration_date"], "%Y-%m-%d")).days
        assert 1 <= age_days <= 10
        fresh, missing = cache.query_imdb_ratings(["tt0111161"], expiration=10)
        assert missing == []
        assert fresh["tt0111161"] == 7.5

    def test_query_and_update_chunk_past_sqlite_variable_limit(self, tmp_path):
        cache = make_cache(tmp_path)
        ratings = {f"tt{i:07d}": float(i % 10) for i in range(600)}
        cache.update_imdb_ratings(ratings, expiration=30)
        fresh, missing = cache.query_imdb_ratings(list(ratings), expiration=30)
        assert missing == []
        assert fresh == ratings


class TestImdbGenres:
    def test_round_trip_including_missing_genres(self, tmp_path):
        cache = make_cache(tmp_path)
        cache.update_imdb_genres({"tt0111161": ["Drama", "Crime"], "tt0000000": []}, expiration=30)
        fresh, missing = cache.query_imdb_genres(["tt0111161", "tt0000000", "tt9999999"], expiration=30)
        assert fresh == {"tt0111161": ["Drama", "Crime"], "tt0000000": []}
        assert missing == ["tt9999999"]

    def test_expired_row_is_missing_and_refresh_resets_ttl(self, tmp_path):
        cache = make_cache(tmp_path, expiration=10)
        cache.update_imdb_genres({"tt0111161": ["Drama"]}, expiration=10)
        old = (datetime.now() - timedelta(days=11)).strftime("%Y-%m-%d")
        with sqlite3.connect(cache.cache_path) as conn:
            conn.execute("UPDATE imdb_genres SET expiration_date = ?", (old,))
        fresh, missing = cache.query_imdb_genres(["tt0111161"], expiration=10)
        assert fresh == {}
        assert missing == ["tt0111161"]

        cache.update_imdb_genres({"tt0111161": ["Crime", "Drama"]}, expiration=10)
        with sqlite3.connect(cache.cache_path) as conn:
            conn.row_factory = sqlite3.Row
            stored = conn.execute("SELECT genres, expiration_date FROM imdb_genres WHERE imdb_id = ?", ("tt0111161",)).fetchone()
        assert stored["genres"] == "Crime|Drama"
        assert stored["expiration_date"] == datetime.now().strftime("%Y-%m-%d")
        fresh, missing = cache.query_imdb_genres(["tt0111161"], expiration=10)
        assert fresh == {"tt0111161": ["Crime", "Drama"]}
        assert missing == []

    def test_new_rows_are_staggered_inside_the_expiration_window(self, tmp_path):
        cache = make_cache(tmp_path, expiration=10)
        cache.update_imdb_genres({"tt0111161": ["Drama"]}, expiration=10)
        with sqlite3.connect(cache.cache_path) as conn:
            conn.row_factory = sqlite3.Row
            stored = conn.execute("SELECT expiration_date FROM imdb_genres WHERE imdb_id = ?", ("tt0111161",)).fetchone()
        age_days = (datetime.now() - datetime.strptime(stored["expiration_date"], "%Y-%m-%d")).days
        assert 1 <= age_days <= 10
        fresh, missing = cache.query_imdb_genres(["tt0111161"], expiration=10)
        assert missing == []
        assert fresh["tt0111161"] == ["Drama"]

    def test_query_and_update_chunk_past_sqlite_variable_limit(self, tmp_path):
        cache = make_cache(tmp_path)
        genres = {f"tt{i:07d}": ["Drama"] if i % 2 else [] for i in range(600)}
        cache.update_imdb_genres(genres, expiration=30)
        fresh, missing = cache.query_imdb_genres(list(genres), expiration=30)
        assert missing == []
        assert fresh == genres


class TestImdbParental:
    def test_round_trip(self, tmp_path):
        cache = make_cache(tmp_path)
        parental = {"Nudity": "None", "Violence": "Moderate", "Profanity": "Mild", "Alcohol": "None", "Frightening": "Mild"}
        cache.update_imdb_parental(False, "tt888", parental, expiration=30)
        result, expired = cache.query_imdb_parental("tt888", expiration=30)
        assert result["Violence"] == "Moderate"
        assert result["Profanity"] == "Mild"
        assert expired is False


# ═══════════════════════════════════════════════════════════════════════
# List cache / list IDs
# ═══════════════════════════════════════════════════════════════════════


class TestListCache:
    def test_round_trip(self, tmp_path):
        cache = make_cache(tmp_path)
        key = cache.update_list_cache("trakt_list", "https://trakt.tv/list/1", False, expiration=30)
        assert key is not None
        result_key, expired = cache.query_list_cache("trakt_list", "https://trakt.tv/list/1", expiration=30)
        assert result_key == key
        assert expired is False

    def test_missing(self, tmp_path):
        cache = make_cache(tmp_path)
        result_key, expired = cache.query_list_cache("nonexistent", "data", 30)
        assert result_key is None
        assert expired is None


class TestListIds:
    def test_round_trip(self, tmp_path):
        cache = make_cache(tmp_path)
        key = cache.update_list_cache("test", "data", False, 30)
        cache.update_list_ids(key, [("101", "tmdb"), ("102", "tmdb")])
        result = cache.query_list_ids(key)
        assert result == [("101", "tmdb"), ("102", "tmdb")]

    def test_missing(self, tmp_path):
        cache = make_cache(tmp_path)
        assert cache.query_list_ids(999) == []

    def test_delete(self, tmp_path):
        cache = make_cache(tmp_path)
        key = cache.update_list_cache("test", "data2", False, 30)
        cache.update_list_ids(key, [(201, "tvdb")])
        cache.delete_list_ids(key)
        assert cache.query_list_ids(key) == []


# ═══════════════════════════════════════════════════════════════════════
# Image map methods
# ═══════════════════════════════════════════════════════════════════════


class TestImageMap:
    def test_get_table_name(self, tmp_path):
        cache = make_cache(tmp_path)
        table_name = cache.get_image_table_name("Movies")
        assert table_name is not None
        assert table_name.startswith("image_map_")
        assert table_exists(cache, table_name)

    def test_round_trip(self, tmp_path):
        cache = make_cache(tmp_path)
        table = cache.get_image_table_name("Movies")
        cache.update_image_map("rk-101", table, "/path/to/poster.jpg", "abc123")
        location, compare, overlay = cache.query_image_map("rk-101", table)
        assert location == "/path/to/poster.jpg"
        assert compare == "abc123"
        assert overlay == ""

    def test_missing(self, tmp_path):
        cache = make_cache(tmp_path)
        table = cache.get_image_table_name("Movies")
        location, compare, overlay = cache.query_image_map("rk-999", table)
        assert location is None
        assert compare is None
        assert overlay is None

    def test_multiple_libraries_different_tables(self, tmp_path):
        cache = make_cache(tmp_path)
        movies_table = cache.get_image_table_name("Movies")
        shows_table = cache.get_image_table_name("TV Shows")
        assert movies_table != shows_table

    def test_update_overwrite(self, tmp_path):
        cache = make_cache(tmp_path)
        table = cache.get_image_table_name("Movies")
        cache.update_image_map("rk-201", table, "/old/path.jpg", "old-hash")
        cache.update_image_map("rk-201", table, "/new/path.jpg", "new-hash")
        location, compare, _ = cache.query_image_map("rk-201", table)
        assert location == "/new/path.jpg"
        assert compare == "new-hash"


# ═══════════════════════════════════════════════════════════════════════
# Arr add-tracking methods
# ═══════════════════════════════════════════════════════════════════════


class TestArrAdds:
    def test_radarr_add_then_query(self, tmp_path):
        cache = make_cache(tmp_path)
        cache.update_radarr_adds(550, "Movies")
        assert cache.query_radarr_adds(550, "Movies") == 550

    def test_radarr_missing(self, tmp_path):
        cache = make_cache(tmp_path)
        assert cache.query_radarr_adds(999, "Movies") is None

    def test_sonarr_add_then_query(self, tmp_path):
        cache = make_cache(tmp_path)
        cache.update_sonarr_adds(368207, "TV")
        assert cache.query_sonarr_adds(368207, "TV") == 368207

    def test_radarr_library_scoped(self, tmp_path):
        cache = make_cache(tmp_path)
        cache.update_radarr_adds(550, "Movies")
        assert cache.query_radarr_adds(550, "Movies") == 550
        assert cache.query_radarr_adds(550, "Different Library") is None


# ═══════════════════════════════════════════════════════════════════════
# Letterboxd incremental state
# ═══════════════════════════════════════════════════════════════════════


class TestLetterboxdIncrementalState:
    def test_set_and_query(self, tmp_path):
        cache = make_cache(tmp_path)
        cache.update_letterboxd_incremental_state("user1", "reviews", "2026-06-01", [101, 102])
        timestamp, ids = cache.query_letterboxd_incremental_state("user1", "reviews")
        assert timestamp == "2026-06-01"
        assert ids == [101, 102]

    def test_missing_returns_defaults(self, tmp_path):
        cache = make_cache(tmp_path)
        timestamp, ids = cache.query_letterboxd_incremental_state("nobody", "reviews")
        assert timestamp is None
        assert ids == []

    def test_update_overwrites(self, tmp_path):
        cache = make_cache(tmp_path)
        cache.update_letterboxd_incremental_state("user2", "films", "2026-01-01", [1])
        cache.update_letterboxd_incremental_state("user2", "films", "2026-06-15", [2, 3])
        timestamp, ids = cache.query_letterboxd_incremental_state("user2", "films")
        assert timestamp == "2026-06-15"
        assert ids == [2, 3]


# ═══════════════════════════════════════════════════════════════════════
# Ergast (F1 race data)
# ═══════════════════════════════════════════════════════════════════════


def _make_race(season: int, round_num: int, name: str, date: datetime | None = None):
    return SimpleNamespace(season=season, round=round_num, name=name, date=date or datetime(season, 3, 1))


class TestErgast:
    def test_round_trip(self, tmp_path):
        cache = make_cache(tmp_path)
        races = [_make_race(2025, 1, "Bahrain"), _make_race(2025, 2, "Jeddah")]
        cache.update_ergast(False, 2025, races, expiration=30)
        result, expired = cache.query_ergast(2025, expiration=30)
        assert len(result) == 2
        assert result[0]["raceName"] == "Bahrain"
        assert expired is False

    def test_missing(self, tmp_path):
        cache = make_cache(tmp_path)
        result, expired = cache.query_ergast(1999, expiration=30)
        assert result == []
        assert expired is None


# ═══════════════════════════════════════════════════════════════════════
# Testing data (used by the --test CLI)
# ═══════════════════════════════════════════════════════════════════════


class TestTesting:
    def test_round_trip(self, tmp_path):
        cache = make_cache(tmp_path)
        cache.update_testing("test-1", "value_a", "value_b", "True")
        val1, val2, success = cache.query_testing("test-1")
        assert val1 == "value_a"
        assert val2 == "value_b"
        assert success is True

    def test_missing(self, tmp_path):
        cache = make_cache(tmp_path)
        val1, val2, success = cache.query_testing("no-such-test")
        assert val1 is None
        assert val2 is None
        assert success is None


# ═══════════════════════════════════════════════════════════════════════
# Edge cases
# ═══════════════════════════════════════════════════════════════════════


class TestEdgeCases:
    def test_empty_cache_operations_dont_crash(self, tmp_path):
        cache = make_cache(tmp_path)
        assert cache.query_letterboxd_map("x") == (None, None)
        assert cache.query_omdb("tt000", 30) == ({}, None)
        assert cache.query_list_ids(999) == []
        assert cache.query_radarr_adds(999, "Movies") is None

    def test_update_same_key_twice(self, tmp_path):
        cache = make_cache(tmp_path)
        cache.update_letterboxd_map(False, "dup", 1)
        cache.update_letterboxd_map(False, "dup", 1)
        result, _ = cache.query_letterboxd_map("dup")
        assert result == 1

    def test_long_plex_guid(self, tmp_path):
        cache = make_cache(tmp_path)
        long_guid = "plex://movie/5d7768244de0ee001fcc7ff05d7768244de0ee001fcc7ff0"
        cache.update_guid_map(long_guid, "550", "tt999", False, "movie")
        t_id, imdb_id, _, _ = cache.query_guid_map(long_guid)
        assert t_id == [550]
        assert imdb_id == ["tt999"]

    def test_special_chars_in_ids(self, tmp_path):
        cache = make_cache(tmp_path)
        for special_id in ["tvdb:123_45", "anilist-6789", "mal:9999"]:
            cache.update_letterboxd_map(False, special_id, 42)
            result, _ = cache.query_letterboxd_map(special_id)
            assert result == 42, f"Failed for ID: {special_id}"

    def test_omdb_cache(self, tmp_path):
        """OMDb methods use column-based storage, not JSON."""
        omdb_obj = SimpleNamespace(
            imdb_id="tt123",
            title="Test",
            year=2023,
            released=datetime(2023, 6, 15),
            content_rating="R",
            genres_str="Drama",
            imdb_rating=7.5,
            imdb_votes="10000",
            metacritic_rating=80,
            type="movie",
            series_id=None,
            season_num=None,
            episode_num=None,
        )
        cache = make_cache(tmp_path)
        cache.update_omdb(False, omdb_obj, expiration=30)
        result, expired = cache.query_omdb("tt123", expiration=30)
        assert result["Title"] == "Test"
        assert result["Year"] == 2023
        assert expired is False

    def test_anime_map_round_trip(self, tmp_path):
        cache = make_cache(tmp_path)
        cache.update_anime_map(False, {"anidb": 123, "anilist": 1, "myanimelist": 2, "kitsu": 3})
        result, expired = cache.query_anime_map(123, "anidb")
        assert result is not None
        assert result["anilist"] == 1
        assert result["myanimelist"] == 2
        assert expired is False

    def test_anime_map_missing(self, tmp_path):
        cache = make_cache(tmp_path)
        result, expired = cache.query_anime_map(999, "anidb")
        assert result is None
        assert expired is None


# ═══════════════════════════════════════════════════════════════════════
# Regression tests — see tests/README.md for naming convention
# ═══════════════════════════════════════════════════════════════════════


class TestRegressions:
    """Regression tests for fixed bugs in the cache layer.

    Each test docstring documents the bug it guards against. If a test in
    this class fails after your change, you have likely re-introduced a
    previously-fixed bug — check the docstring before "fixing" the test.
    """

    def test_bug_anime_map_update_writes_anidb_into_anilist_column(self, tmp_path):
        """The anime_map UPDATE was passing anime_ids['anidb'] for the
        anilist column instead of anime_ids['anilist'].

        Discovered: 2026-06-19 during the test-infra-phase-0 expansion.
        Fixed in: same branch, commit 60cbca0a (modules/cache.py:989).

        Symptom for users: every anime they cached had its anilist ID
        silently replaced by its anidb ID. Subsequent queries by anilist
        ID would miss; queries by anidb ID would return wrong cross-source
        IDs (anilist showed the anidb value).

        Why this test uses values that don't collide: in the original
        round-trip test, anidb=123 and anilist=1 are distinct, so the
        bug was caught. We use four widely-spaced values here so any
        column swap of ANY pair would be obvious in the failure output.
        """
        cache = make_cache(tmp_path)

        # Use values that are distinct AND far apart so a column swap is
        # unmistakable in the assertion failure.
        anime_ids = {
            "anidb": 1000,
            "anilist": 2000,
            "myanimelist": 3000,
            "kitsu": 4000,
        }
        cache.update_anime_map(expired=False, anime_ids=anime_ids)

        # Query by each source ID; every column must return its own value.
        for query_key in ("anidb", "anilist", "myanimelist", "kitsu"):
            row, expired = cache.query_anime_map(anime_ids[query_key], query_key)
            assert row is not None, f"row lookup by {query_key}={anime_ids[query_key]} returned None"

            for column in ("anidb", "anilist", "myanimelist", "kitsu"):
                assert row[column] == anime_ids[column], f"anime_map column swap: looked up by {query_key}, expected " f"{column}={anime_ids[column]} but got {row[column]} " f"(would equal anidb={anime_ids['anidb']} if the bug is back)"

    def test_bug_anime_map_update_is_idempotent(self, tmp_path):
        """Sister test to the bug above: calling update_anime_map twice
        with the same anidb but different anilist must REPLACE, not
        accumulate or corrupt.

        Guards against a future regression where someone "fixes" the
        INSERT/UPDATE flow and accidentally makes the second call a no-op.
        """
        cache = make_cache(tmp_path)

        cache.update_anime_map(False, {"anidb": 555, "anilist": 100, "myanimelist": 200, "kitsu": 300})
        cache.update_anime_map(False, {"anidb": 555, "anilist": 999, "myanimelist": 200, "kitsu": 300})

        row, _ = cache.query_anime_map(555, "anidb")
        assert row["anilist"] == 999, "second update did not overwrite anilist"


# ═══════════════════════════════════════════════════════════════════════
# Overlay value cache
# ═══════════════════════════════════════════════════════════════════════


def _ovc_row_count(cache: Cache, rating_key: int, data_type: str) -> int:
    with sqlite3.connect(cache.cache_path) as connection:
        return connection.execute(
            "SELECT COUNT(*) FROM overlay_value_cache WHERE rating_key = ? AND type = ?",
            (str(rating_key), data_type),
        ).fetchone()[0]


class TestOverlayValueCache:
    def test_no_duplicate_rows(self, tmp_path):
        # The old overlay_special_text2 table had no UNIQUE(rating_key, type), so repeated
        # writes accumulated duplicate rows. overlay_value_cache must keep exactly one.
        cache = make_cache(tmp_path)
        for _ in range(3):
            cache.update_overlay_value_cache(False, 5173, "plex_imdb_rating", "7.3")
        value, _ = cache.query_overlay_value_cache(5173, "plex_imdb_rating")
        assert value == "7.3"
        assert _ovc_row_count(cache, 5173, "plex_imdb_rating") == 1

    def test_updates_in_place(self, tmp_path):
        cache = make_cache(tmp_path)
        cache.update_overlay_value_cache(False, 5173, "plex_imdb_rating", "7.3")
        cache.update_overlay_value_cache(False, 5173, "plex_imdb_rating", "7.5")
        value, _ = cache.query_overlay_value_cache(5173, "plex_imdb_rating")
        assert value == "7.5"
        assert _ovc_row_count(cache, 5173, "plex_imdb_rating") == 1

    def test_distinct_types_coexist(self, tmp_path):
        cache = make_cache(tmp_path)
        cache.update_overlay_value_cache(False, 5173, "plex_imdb_rating", "7.3")
        cache.update_overlay_value_cache(False, 5173, "mdb_tomatoes_rating", "8.1")
        assert cache.query_overlay_value_cache(5173, "plex_imdb_rating")[0] == "7.3"
        assert cache.query_overlay_value_cache(5173, "mdb_tomatoes_rating")[0] == "8.1"

    @pytest.mark.parametrize("value", [-0.1, 10.1, "bad", "nan", "inf"])
    def test_invalid_rating_is_not_written(self, tmp_path, value):
        from modules import cache as cache_module

        cache = make_cache(tmp_path)

        cache.update_overlay_value_cache(False, 5173, "mdb_letterboxd_rating", value)

        assert cache.query_overlay_value_cache(5173, "mdb_letterboxd_rating") == (None, None)
        assert any("value will not be cached" in message for message in cache_module.logger.warning_messages)

    def test_legacy_invalid_rating_is_reported_and_evicted(self, tmp_path):
        from modules import cache as cache_module

        cache = make_cache(tmp_path)
        cache.update_overlay_value_cache(False, 5173, "title", "placeholder")
        with sqlite3.connect(cache.cache_path) as connection:
            connection.execute("UPDATE overlay_value_cache SET type = ?, value = ? WHERE rating_key = ?", ("mdb_letterboxd_rating", "10.2", "5173"))

        assert cache.query_overlay_value_cache(5173, "mdb_letterboxd_rating") == (None, None)
        assert _ovc_row_count(cache, 5173, "mdb_letterboxd_rating") == 0
        assert any("cached value will be evicted" in message for message in cache_module.logger.warning_messages)

    def test_miss_returns_none(self, tmp_path):
        cache = make_cache(tmp_path)
        assert cache.query_overlay_value_cache(123, "missing") == (None, None)

    def test_fresh_write_not_expired(self, tmp_path):
        cache = make_cache(tmp_path)
        cache.update_overlay_value_cache(False, 5173, "plex_imdb_rating", "7.3")
        _, expired = cache.query_overlay_value_cache(5173, "plex_imdb_rating")
        assert expired is False

    def test_aged_entry_expires(self, tmp_path):
        cache = make_cache(tmp_path)
        cache.update_overlay_value_cache(False, 5173, "plex_imdb_rating", "7.3")
        stale = (datetime.now() - timedelta(days=65)).strftime("%Y-%m-%d")
        with sqlite3.connect(cache.cache_path) as connection:
            connection.execute(
                "UPDATE overlay_value_cache SET expiration_date = ? WHERE rating_key = ? AND type = ?",
                (stale, "5173", "plex_imdb_rating"),
            )
        _, expired = cache.query_overlay_value_cache(5173, "plex_imdb_rating")
        assert expired is True

    def test_force_expire_stores_today(self, tmp_path):
        # expired=True resets the clock to today (no jitter), giving the entry the maximum freshness window.
        cache = make_cache(tmp_path)
        cache.update_overlay_value_cache(True, 5173, "plex_imdb_rating", "7.3")
        value, expired = cache.query_overlay_value_cache(5173, "plex_imdb_rating")
        assert value == "7.3"
        assert expired is False
        with sqlite3.connect(cache.cache_path) as connection:
            row = connection.execute("SELECT expiration_date FROM overlay_value_cache WHERE rating_key='5173' AND type='plex_imdb_rating'").fetchone()
        assert row[0] == datetime.now().strftime("%Y-%m-%d")

    def test_query_all(self, tmp_path):
        cache = make_cache(tmp_path)
        cache.update_overlay_value_cache(False, 5173, "plex_imdb_rating", "7.3")
        cache.update_overlay_value_cache(False, 5173, "mdb_tomatoes_rating", "8.1")
        cache.update_overlay_value_cache(False, 9999, "plex_imdb_rating", "5.0")
        assert cache.query_overlay_value_cache_all(5173) == {"plex_imdb_rating": "7.3", "mdb_tomatoes_rating": "8.1"}
        assert cache.query_overlay_value_cache_all(123) == {}


# ═══════════════════════════════════════════════════════════════════════
# Overlay state / overlay images
# ═══════════════════════════════════════════════════════════════════════


def _columns(cache: Cache, table: str) -> list:
    with sqlite3.connect(cache.cache_path) as connection:
        return [row[1] for row in connection.execute(f"PRAGMA table_info({table})").fetchall()]


class TestOverlayState:
    def test_get_image_table_name_creates_overlay_state_and_image_tables(self, tmp_path):
        cache = make_cache(tmp_path)
        table_name = cache.get_image_table_name("TestLib")
        assert table_exists(cache, f"{table_name}_overlay_state")
        assert table_exists(cache, f"{table_name}_overlay_images")
        # _overlays is slim (no overlay column); _square_arts stays a poster cache (keeps overlay column).
        assert "overlay" not in _columns(cache, f"{table_name}_overlays")
        assert "overlay" in _columns(cache, f"{table_name}_square_arts")

    def test_slims_legacy_overlays_table(self, tmp_path):
        cache = make_cache(tmp_path)
        table_name = cache.get_image_table_name("TestLib")
        # Simulate a pre-redesign _overlays table that still has the overlay column.
        with sqlite3.connect(cache.cache_path) as connection:
            connection.execute(f"DROP TABLE {table_name}_overlays")
            connection.execute(f"CREATE TABLE {table_name}_overlays (key INTEGER PRIMARY KEY, rating_key TEXT UNIQUE, overlay TEXT, compare TEXT, location TEXT)")
            connection.commit()
        # Re-resolving the table should drop+recreate it slim.
        cache.get_image_table_name("TestLib")
        assert "overlay" not in _columns(cache, f"{table_name}_overlays")

    def test_insert_update_and_unique(self, tmp_path):
        cache = make_cache(tmp_path)
        table_name = cache.get_image_table_name("TestLib")
        state_table = f"{table_name}_overlay_state"
        # Repeated writes for the same (rating_key, overlay_key) must update in place, not duplicate.
        for value in ["7.3", "7.5"]:
            cache.update_overlay_state(5173, "Overlay File (0) Rating1Fresh", state_table, "hashA", value)
        states = cache.query_overlay_state(5173, state_table)
        assert states["Overlay File (0) Rating1Fresh"] == ("hashA", "7.5")
        with sqlite3.connect(cache.cache_path) as connection:
            count = connection.execute(f"SELECT COUNT(*) FROM {state_table} WHERE rating_key='5173'").fetchone()[0]
        assert count == 1

    def test_multiple_keys_and_null_value(self, tmp_path):
        cache = make_cache(tmp_path)
        table_name = cache.get_image_table_name("TestLib")
        state_table = f"{table_name}_overlay_state"
        cache.update_overlay_state(5173, "Overlay File (0) Rating1Fresh", state_table, "hashA", "7.3")
        cache.update_overlay_state(5173, "Overlay File (0) 4K", state_table, "hashB")  # image-only, NULL value
        states = cache.query_overlay_state(5173, state_table)
        assert states["Overlay File (0) Rating1Fresh"] == ("hashA", "7.3")
        assert states["Overlay File (0) 4K"] == ("hashB", None)

    def test_delete(self, tmp_path):
        cache = make_cache(tmp_path)
        table_name = cache.get_image_table_name("TestLib")
        state_table = f"{table_name}_overlay_state"
        cache.update_overlay_state(5173, "Overlay File (0) 4K", state_table, "hashB")
        cache.delete_overlay_state(5173, state_table)
        assert cache.query_overlay_state(5173, state_table) == {}


class TestOverlayImages:
    def test_insert_update_query(self, tmp_path):
        cache = make_cache(tmp_path)
        table_name = cache.get_image_table_name("TestLib")
        image_table = f"{table_name}_overlay_images"
        assert cache.query_overlay_image("Overlay File (0) 4K", image_table) is None
        cache.update_overlay_image("Overlay File (0) 4K", image_table, "12345")
        assert cache.query_overlay_image("Overlay File (0) 4K", image_table) == "12345"
        cache.update_overlay_image("Overlay File (0) 4K", image_table, "67890")
        assert cache.query_overlay_image("Overlay File (0) 4K", image_table) == "67890"
        with sqlite3.connect(cache.cache_path) as connection:
            count = connection.execute(f"SELECT COUNT(*) FROM {image_table}").fetchone()[0]
        assert count == 1


# ═══════════════════════════════════════════════════════════════════════
# Overlay poster
# ═══════════════════════════════════════════════════════════════════════


class TestOverlayPoster:
    def test_query_update(self, tmp_path):
        cache = make_cache(tmp_path)
        table_name = cache.get_image_table_name("TestLib")
        poster_table = f"{table_name}_overlays"
        assert cache.query_overlay_poster(5173, poster_table) == (None, None)
        cache.update_overlay_poster(5173, poster_table, "http://thumb/1", "compareA")
        assert cache.query_overlay_poster(5173, poster_table) == ("http://thumb/1", "compareA")
        cache.update_overlay_poster(5173, poster_table, "http://thumb/2", "compareB")
        assert cache.query_overlay_poster(5173, poster_table) == ("http://thumb/2", "compareB")


# ═══════════════════════════════════════════════════════════════════════
# Overlay cache migration
# ═══════════════════════════════════════════════════════════════════════


class TestOverlayMigration:
    def test_upgrades_and_resets(self, tmp_path):
        cache = make_cache(tmp_path)
        table_name = cache.get_image_table_name("TestLib")
        # Simulate a legacy cache: overlay_special_text2 with a duplicate row (the legacy bug)
        # and a stale overlay application row that the migration must clear.
        with sqlite3.connect(cache.cache_path) as connection:
            connection.execute("CREATE TABLE IF NOT EXISTS overlay_special_text2 (key INTEGER PRIMARY KEY, rating_key TEXT, type TEXT, text TEXT)")
            connection.executemany(
                "INSERT INTO overlay_special_text2(rating_key, type, text) VALUES(?, ?, ?)",
                [
                    ("5173", "plex_imdb_rating", "7.3"),
                    ("5173", "plex_imdb_rating", "7.3"),
                    ("5173", "mdb_tomatoes_rating", "8.1"),
                ],
            )
            connection.execute(f"INSERT INTO {table_name}_overlays(rating_key, compare, location) VALUES('5173', 'c', 'loc')")
            connection.commit()

        cache.migrate_overlay_value_cache()

        assert cache.query_overlay_value_cache(5173, "plex_imdb_rating")[0] == "7.3"
        assert cache.query_overlay_value_cache(5173, "mdb_tomatoes_rating")[0] == "8.1"
        with sqlite3.connect(cache.cache_path) as connection:
            # legacy table dropped
            assert connection.execute("SELECT count(name) FROM sqlite_master WHERE type='table' AND name='overlay_special_text2'").fetchone()[0] == 0
            # duplicate collapsed to a single row
            assert connection.execute("SELECT COUNT(*) FROM overlay_value_cache WHERE rating_key='5173' AND type='plex_imdb_rating'").fetchone()[0] == 1
            # overlay application state reset
            assert connection.execute(f"SELECT COUNT(*) FROM {table_name}_overlays").fetchone()[0] == 0

    def test_noop_without_legacy_table(self, tmp_path):
        # No legacy table present (fresh install): migration must be a silent no-op and not raise.
        cache = make_cache(tmp_path)
        cache.migrate_overlay_value_cache()
        with sqlite3.connect(cache.cache_path) as connection:
            assert connection.execute("SELECT count(name) FROM sqlite_master WHERE type='table' AND name='overlay_special_text2'").fetchone()[0] == 0

    def test_multiple_libraries(self, tmp_path):
        # Migration must reset _overlays rows for ALL libraries in image_maps, not only the first.
        cache = make_cache(tmp_path)
        table_a = cache.get_image_table_name("LibA")
        table_b = cache.get_image_table_name("LibB")
        with sqlite3.connect(cache.cache_path) as connection:
            connection.execute("CREATE TABLE IF NOT EXISTS overlay_special_text2 (key INTEGER PRIMARY KEY, rating_key TEXT, type TEXT, text TEXT)")
            connection.execute("INSERT INTO overlay_special_text2(rating_key, type, text) VALUES('1', 'plex_imdb_rating', '7.0')")
            connection.execute(f"INSERT INTO {table_a}_overlays(rating_key, compare, location) VALUES('1', 'c', 'loc')")
            connection.execute(f"INSERT INTO {table_b}_overlays(rating_key, compare, location) VALUES('2', 'c', 'loc')")
            connection.commit()
        cache.migrate_overlay_value_cache()
        with sqlite3.connect(cache.cache_path) as connection:
            assert connection.execute(f"SELECT COUNT(*) FROM {table_a}_overlays").fetchone()[0] == 0, "LibA overlays not reset"
            assert connection.execute(f"SELECT COUNT(*) FROM {table_b}_overlays").fetchone()[0] == 0, "LibB overlays not reset"

    def test_idempotent(self, tmp_path):
        # Second call is a silent no-op: legacy table was dropped by the first call.
        cache = make_cache(tmp_path)
        with sqlite3.connect(cache.cache_path) as connection:
            connection.execute("CREATE TABLE IF NOT EXISTS overlay_special_text2 (key INTEGER PRIMARY KEY, rating_key TEXT, type TEXT, text TEXT)")
            connection.execute("INSERT INTO overlay_special_text2(rating_key, type, text) VALUES('5173', 'plex_imdb_rating', '7.3')")
            connection.commit()
        cache.migrate_overlay_value_cache()
        cache.migrate_overlay_value_cache()  # must not raise or corrupt data
        assert cache.query_overlay_value_cache(5173, "plex_imdb_rating")[0] == "7.3"
        with sqlite3.connect(cache.cache_path) as connection:
            assert connection.execute("SELECT count(name) FROM sqlite_master WHERE type='table' AND name='overlay_special_text2'").fetchone()[0] == 0


# ═══════════════════════════════════════════════════════════════════════
# Connection reuse
# ═══════════════════════════════════════════════════════════════════════


class TestConnectionReuse:
    """Cache methods share one SQLite connection instead of opening one per call."""

    def test_connection_object_is_reused(self, tmp_path):
        cache = make_cache(tmp_path)
        assert cache.connection is cache.connection

    def test_wal_journal_mode_enabled(self, tmp_path):
        cache = make_cache(tmp_path)
        assert cache.connection.execute("PRAGMA journal_mode").fetchone()[0] == "wal"

    def test_round_trip_still_works_across_calls(self, tmp_path):
        cache = make_cache(tmp_path)
        cache.update_letterboxd_map(False, 123, 456)
        assert cache.query_letterboxd_map(123)[0] == 456


# ═══════════════════════════════════════════════════════════════════════
# SQL identifier validation
# ═══════════════════════════════════════════════════════════════════════


class TestLockedConnection:
    """Experiment A1 - the RLock wrapper around the shared connection."""

    @staticmethod
    def _other_thread_can_acquire(cache) -> bool:
        # RLock has no public .locked() - probe from a different thread instead, since RLock is only reentrant for its owning thread.
        def try_acquire():
            got = cache._lock.acquire(blocking=False)
            if got:
                cache._lock.release()
            return got

        with ThreadPoolExecutor(max_workers=1) as pool:
            return pool.submit(try_acquire).result()

    def test_lock_is_held_for_the_duration_of_a_transaction(self, tmp_path):
        cache = make_cache(tmp_path)
        assert self._other_thread_can_acquire(cache) is True
        with cache.connection:
            assert self._other_thread_can_acquire(cache) is False
        assert self._other_thread_can_acquire(cache) is True

    def test_nested_entry_from_same_thread_does_not_deadlock(self, tmp_path):
        """RLock, not Lock - migrate_overlay_value_cache-style nesting must re-enter cleanly from the owning thread."""
        cache = make_cache(tmp_path)
        with cache.connection as outer:
            with closing(outer.cursor()) as cursor:
                cursor.execute("SELECT 1")
                with cache.connection as inner:
                    with closing(inner.cursor()) as inner_cursor:
                        inner_cursor.execute("SELECT 2")
        # Reaching here without a hang/exception is the assertion - a plain Lock would deadlock on the inner `with`.
        assert self._other_thread_can_acquire(cache) is True

    def test_underlying_connection_object_identity_is_stable(self, tmp_path):
        """Same real sqlite3 connection every access, not a fresh wrapper - callers like set_trace_callback need this."""
        cache = make_cache(tmp_path)
        first = cache.connection
        second = cache.connection
        assert first is second
        assert first._connection is second._connection


class TestSqlIdentifierValidation:
    """Dynamic table/column names interpolated into SQL must be plain identifiers."""

    def test_query_map_rejects_injected_map_name(self, tmp_path):
        cache = make_cache(tmp_path)
        with pytest.raises(ValueError):
            cache._query_map("guids_map; DROP TABLE guids_map", "some-id", "plex_guid", "t_id")

    def test_update_map_rejects_injected_column_name(self, tmp_path):
        cache = make_cache(tmp_path)
        with pytest.raises(ValueError):
            cache._update_map("letterboxd_map", "letterboxd_id = 1; --", 1, "tmdb_id", 2, False)

    def test_query_image_map_rejects_injected_table_name(self, tmp_path):
        cache = make_cache(tmp_path)
        with pytest.raises(ValueError):
            cache.query_image_map("1", 'image_map_1" OR "1"="1')

    def test_query_anime_map_rejects_injected_id_type(self, tmp_path):
        cache = make_cache(tmp_path)
        with pytest.raises(ValueError):
            cache.query_anime_map(1, "anidb OR 1=1")

    def test_query_arr_adds_rejects_injected_arr(self, tmp_path):
        cache = make_cache(tmp_path)
        with pytest.raises(ValueError):
            cache.query_arr_adds(1, "Movies", "radarr; --", "tmdb_id")

    def test_valid_identifiers_still_work(self, tmp_path):
        cache = make_cache(tmp_path)
        cache._update_map("letterboxd_map", "letterboxd_id", 9, "tmdb_id", 99, False)
        assert cache._query_map("letterboxd_map", 9, "letterboxd_id", "tmdb_id")[0] == 99


# ═══════════════════════════════════════════════════════════════════════
# _query_map / _update_map in-process memoization
#
# query_tmdb_to_tvdb_map and its siblings hit SQLite fresh on every call with no
# in-process memoization, despite a high hit rate against the same handful of IDs
# in a typical run. These tests cover the memoization layer added to
# _query_map/_update_map: repeat reads must skip SQLite, and writes must
# invalidate anything memoized that the write makes stale.
# ═══════════════════════════════════════════════════════════════════════


def _select_count(cache, fn):
    """Runs fn() and counts real SELECTs via set_trace_callback, since sqlite3.Connection can't be mocked directly."""
    statements = []
    cache.connection.set_trace_callback(lambda stmt: statements.append(stmt))
    try:
        result = fn()
    finally:
        cache.connection.set_trace_callback(None)
    return result, sum(1 for s in statements if s.strip().upper().startswith("SELECT"))


class TestQueryMapMemoization:
    @pytest.mark.parametrize("query_id", [101, "101"])
    def test_remapping_invalidates_previous_reverse_lookup(self, tmp_path, query_id):
        cache = make_cache(tmp_path)
        cache.update_imdb_to_tmdb_map("movie", False, "tt1", 101)
        assert cache.query_imdb_to_tmdb_map(query_id, imdb=False, media_type="movie")[0] == "tt1"
        assert cache.query_imdb_to_tmdb_map(query_id, imdb=False)[0] == "tt1"

        cache.update_imdb_to_tmdb_map("show", False, "tt1", 202)

        assert cache.query_imdb_to_tmdb_map(query_id, imdb=False, media_type="movie") == (None, None)
        assert cache.query_imdb_to_tmdb_map(query_id, imdb=False) == (None, None)
        assert cache.query_imdb_to_tmdb_map(202, imdb=False, media_type="show")[0] == "tt1"
        assert cache.query_imdb_to_tmdb_map("tt1", media_type="show")[0] == 202

    @pytest.mark.parametrize(("cached_id", "written_id"), [(101, "101"), ("101", 101)])
    def test_write_invalidates_reverse_miss_across_numeric_id_representations(self, tmp_path, cached_id, written_id):
        cache = make_cache(tmp_path)
        assert cache.query_imdb_to_tmdb_map(cached_id, imdb=False) == (None, None)

        cache.update_imdb_to_tmdb_map("movie", False, "tt1", written_id)

        assert cache.query_imdb_to_tmdb_map(cached_id, imdb=False)[0] == "tt1"

    def test_remapping_preserves_unrelated_memoized_lookups(self, tmp_path):
        cache = make_cache(tmp_path)
        cache.update_imdb_to_tmdb_map("movie", False, "tt1", 101)
        cache.update_imdb_to_tmdb_map("movie", False, "tt2", 202)
        cache.query_imdb_to_tmdb_map(101, imdb=False)
        cache.query_imdb_to_tmdb_map(202, imdb=False)
        cache.update_imdb_to_tmdb_map("movie", False, "tt1", 303)

        result, selects = _select_count(cache, lambda: cache.query_imdb_to_tmdb_map(202, imdb=False))

        assert result[0] == "tt2"
        assert selects == 0

    def test_repeat_lookup_does_not_hit_sqlite_again(self, tmp_path):
        cache = make_cache(tmp_path)
        cache._update_map("tmdb_to_tvdb_map2", "tmdb_id", "100", "tvdb_id", "200", False)
        first, selects_1 = _select_count(cache, lambda: cache._query_map("tmdb_to_tvdb_map2", "100", "tmdb_id", "tvdb_id"))
        second, selects_2 = _select_count(cache, lambda: cache._query_map("tmdb_to_tvdb_map2", "100", "tmdb_id", "tvdb_id"))
        assert first == second == (200, False)  # expired=False - the write above was just made, so it's fresh
        assert selects_1 == 1, "first lookup of an uncached ID must hit SQLite"
        assert selects_2 == 0, "second lookup of the same ID must be served from the in-process memo, not a second SQLite query"

    def test_first_lookup_of_new_map_still_hits_sqlite(self, tmp_path):
        cache = make_cache(tmp_path)
        _, selects = _select_count(cache, lambda: cache._query_map("tmdb_to_tvdb_map2", "999", "tmdb_id", "tvdb_id"))
        assert selects == 1

    def test_write_invalidates_stale_cached_miss(self, tmp_path):
        # A write after a cached miss must be visible on the next query, not masked by the stale miss.
        cache = make_cache(tmp_path)
        first, _ = cache._query_map("tmdb_to_tvdb_map2", "300", "tmdb_id", "tvdb_id")  # pyright: ignore[reportAssignmentType]
        assert first is None
        cache._update_map("tmdb_to_tvdb_map2", "tmdb_id", "300", "tvdb_id", "400", False)
        second, _ = cache._query_map("tmdb_to_tvdb_map2", "300", "tmdb_id", "tvdb_id")  # pyright: ignore[reportAssignmentType]
        assert second == 400

    def test_write_invalidates_reverse_direction_lookup_too(self, tmp_path):
        # A cached miss in the reverse lookup direction must also be invalidated by the write.
        cache = make_cache(tmp_path)
        first, _ = cache._query_map("tmdb_to_tvdb_map2", "500", "tvdb_id", "tmdb_id")  # pyright: ignore[reportAssignmentType]
        assert first is None
        cache._update_map("tmdb_to_tvdb_map2", "tmdb_id", "600", "tvdb_id", "500", False)
        second, _ = cache._query_map("tmdb_to_tvdb_map2", "500", "tvdb_id", "tmdb_id")  # pyright: ignore[reportAssignmentType]
        assert second == 600

    def test_media_type_filter_produces_distinct_cache_entries(self, tmp_path):
        cache = make_cache(tmp_path)
        cache._update_map("imdb_to_tmdb_map", "imdb_id", "tt1", "tmdb_id", "111", False, media_type="movie")
        with_type = cache._query_map("imdb_to_tmdb_map", "tt1", "imdb_id", "tmdb_id", media_type="movie")
        without_type = cache._query_map("imdb_to_tmdb_map", "tt1", "imdb_id", "tmdb_id", media_type=None)
        assert with_type[0] == without_type[0] == 111
        table_cache = cache._map_cache["imdb_to_tmdb_map"]
        assert ("imdb_id", "tmdb_id", "tt1", "movie") in table_cache
        assert ("imdb_id", "tmdb_id", "tt1", None) in table_cache

    def test_different_maps_do_not_share_cache_entries(self, tmp_path):
        cache = make_cache(tmp_path)
        cache._update_map("tmdb_to_tvdb_map2", "tmdb_id", "1", "tvdb_id", "2", False)
        cache._update_map("imdb_to_tvdb_map2", "imdb_id", "1", "tvdb_id", "9", False)
        tmdb_result = cache._query_map("tmdb_to_tvdb_map2", "1", "tmdb_id", "tvdb_id")
        imdb_result = cache._query_map("imdb_to_tvdb_map2", "1", "imdb_id", "tvdb_id")
        assert tmdb_result[0] == 2
        assert imdb_result[0] == 9
        assert "tmdb_to_tvdb_map2" in cache._map_cache
        assert "imdb_to_tvdb_map2" in cache._map_cache

    def test_public_wrapper_methods_still_return_correct_values_through_the_memo(self, tmp_path):
        # End-to-end through the public query_*/update_* wrappers, not just the internal helpers.
        cache = make_cache(tmp_path)
        cache.update_tmdb_to_tvdb_map(False, "50", "60")
        first, expired1 = cache.query_tmdb_to_tvdb_map("50", tmdb=True)  # pyright: ignore[reportAssignmentType]
        second, expired2 = cache.query_tmdb_to_tvdb_map("50", tmdb=True)  # pyright: ignore[reportAssignmentType]
        assert first == second == 60
        assert expired1 is expired2 is False


# ═══════════════════════════════════════════════════════════════════════
# query_guid_map / update_guid_map in-process memoization
#
# query_guid_map uses its own hand-written SQL (not _query_map/_update_map), and was explicitly
# left out of the fix above. A real Discord user's steady-run timings JSON showed it as the
# single highest-volume cache method (6,684 hits in one run) - these tests cover the same
# memoization idea applied to it directly.
# ═══════════════════════════════════════════════════════════════════════


class TestQueryGuidMapMemoization:
    def test_repeat_lookup_does_not_hit_sqlite_again(self, tmp_path):
        cache = make_cache(tmp_path)
        cache.update_guid_map("plex://movie/abc", "123", "tt0000123", False, "movie")
        first, selects_1 = _select_count(cache, lambda: cache.query_guid_map("plex://movie/abc"))
        second, selects_2 = _select_count(cache, lambda: cache.query_guid_map("plex://movie/abc"))
        assert first == second
        assert first[0] == [123]
        assert first[1] == ["tt0000123"]
        assert first[2] == "movie"
        assert first[3] is False
        assert selects_1 == 1, "first lookup of an uncached guid must hit SQLite"
        assert selects_2 == 0, "second lookup of the same guid must be served from the in-process memo"

    def test_first_lookup_of_new_guid_still_hits_sqlite(self, tmp_path):
        cache = make_cache(tmp_path)
        _, selects = _select_count(cache, lambda: cache.query_guid_map("plex://movie/never-seen"))
        assert selects == 1

    def test_cache_miss_is_also_memoized(self, tmp_path):
        # A confirmed miss (guid not in the table at all) should also skip SQLite on a repeat call.
        cache = make_cache(tmp_path)
        first, selects_1 = _select_count(cache, lambda: cache.query_guid_map("plex://movie/missing"))
        second, selects_2 = _select_count(cache, lambda: cache.query_guid_map("plex://movie/missing"))
        assert first == second == (None, None, None, None)
        assert selects_1 == 1
        assert selects_2 == 0

    def test_write_invalidates_stale_cached_miss(self, tmp_path):
        cache = make_cache(tmp_path)
        first, _, _, _ = cache.query_guid_map("plex://movie/xyz")
        assert first is None
        cache.update_guid_map("plex://movie/xyz", "456", "tt0000456", False, "movie")
        second, imdb, media_type, expired = cache.query_guid_map("plex://movie/xyz")
        assert second == [456]
        assert imdb == ["tt0000456"]
        assert media_type == "movie"
        assert expired is False

    def test_different_guids_do_not_share_cache_entries(self, tmp_path):
        cache = make_cache(tmp_path)
        cache.update_guid_map("plex://movie/one", "1", "tt0000001", False, "movie")
        cache.update_guid_map("plex://movie/two", "2", "tt0000002", False, "movie")
        one, _, _, _ = cache.query_guid_map("plex://movie/one")
        two, _, _, _ = cache.query_guid_map("plex://movie/two")
        assert one == [1]
        assert two == [2]


@pytest.mark.parametrize("old_table", ["mal_data3", "overlay_special_text"])
def test_init_drops_retired_tables(tmp_path, old_table):
    # A missing comma once joined these two names into one, so neither table was dropped.
    with sqlite3.connect(tmp_path / "config.cache") as conn:
        conn.execute(f"CREATE TABLE {old_table} (key INTEGER PRIMARY KEY)")
    conn.close()

    cache = make_cache(tmp_path)

    assert not table_exists(cache, old_table)


def _tmdb_movie_obj(tmdb_id, collection_id, collection_name):
    return SimpleNamespace(
        tmdb_id=tmdb_id,
        title=f"Movie {tmdb_id}",
        original_title=f"Movie {tmdb_id}",
        studio="Studio",
        overview="Overview",
        tagline="",
        imdb_id=f"tt{tmdb_id:07d}",
        poster_url="",
        backdrop_url="",
        vote_count=10,
        vote_average=7.5,
        language_iso="en",
        language_name="English",
        genres=["Action"],
        keywords=[],
        release_date=None,
        collection_id=collection_id,
        collection_name=collection_name,
    )


def test_delete_tmdb_movies_by_collection_id_removes_only_matching_rows(tmp_path):
    cache = make_cache(tmp_path)
    cache.update_tmdb_movie(True, _tmdb_movie_obj(100, 999, "Deleted Franchise"), "en", 60)
    cache.update_tmdb_movie(True, _tmdb_movie_obj(100, 999, "Deleted Franchise"), "de", 60)
    cache.update_tmdb_movie(True, _tmdb_movie_obj(101, 999, "Deleted Franchise"), "en", 60)
    cache.update_tmdb_movie(True, _tmdb_movie_obj(200, 555, "Live Franchise"), "en", 60)
    cache.update_tmdb_movie(True, _tmdb_movie_obj(300, None, None), "en", 60)

    assert cache.delete_tmdb_movies_by_collection_id(999) == 3
    assert cache.delete_tmdb_movies_by_collection_id(999) == 0

    assert cache.query_tmdb_movie(100, "en", 60) == ({}, None)
    assert cache.query_tmdb_movie(100, "de", 60) == ({}, None)
    assert cache.query_tmdb_movie(101, "en", 60) == ({}, None)

    kept_franchise, _ = cache.query_tmdb_movie(200, "en", 60)
    assert kept_franchise["collection_id"] == 555
    kept_standalone, _ = cache.query_tmdb_movie(300, "en", 60)
    assert kept_standalone["title"] == "Movie 300"
    assert kept_standalone["collection_id"] is None
