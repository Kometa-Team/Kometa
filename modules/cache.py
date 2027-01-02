import json
import os
import random
import re
import sqlite3
import threading
from contextlib import closing
from datetime import datetime, timedelta

from modules import timings, util

logger = util.logger

SQL_IDENTIFIER_RE = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")


def _ratings_valid(provider, values, cached=False):
    invalid = [(field, value, maximum) for field, value, maximum in values if value is not None and not util.is_valid_rating(value, maximum=maximum)]
    if logger:
        action = "cached value will be evicted" if cached else "response will not be cached"
        for field, value, maximum in invalid:
            logger.warning(f"{provider} Warning: {field} rating value {value} is invalid; expected a finite value from 0 to {maximum}; {action}")
    return not invalid


def _object_ratings_valid(provider, obj, fields):
    if not getattr(obj, "ratings_valid", True):
        return False
    return _ratings_valid(provider, [(field.removesuffix("_rating"), getattr(obj, field, None), maximum) for field, maximum in fields])


def sql_identifier(name):
    """Guard for table/column names interpolated into SQL, where ? placeholders can't be used."""
    if not SQL_IDENTIFIER_RE.fullmatch(str(name)):
        raise ValueError(f"Cache Error: invalid SQL identifier: {name!r}")
    return str(name)


class _LockedConnection:
    """Experiment A1 - wraps the shared connection so `with self.connection:` holds an RLock per transaction; reused for Cache's life; __getattr__ proxies direct calls (.execute() etc) through unlocked."""

    def __init__(self, connection, lock):
        self._connection, self._lock = connection, lock

    def __enter__(self):
        self._lock.acquire()
        return self._connection.__enter__()

    def __exit__(self, *args):
        try:
            return self._connection.__exit__(*args)
        finally:
            self._lock.release()

    def __getattr__(self, name):
        return getattr(self._connection, name)


@timings.wrap_cache_methods
class Cache:
    def __init__(self, config_path, expiration):
        self.cache_path = f"{os.path.splitext(config_path)[0]}.cache"
        self.expiration = expiration
        self._connection = None
        self._locked_connection = None
        # feat/threading Experiment A1 (won the bake-off 2026-07-26 - see perf-results-log.md): RLock guards each `with self.connection:` transaction.
        self._lock = threading.RLock()
        # In-process memoization for _query_map/_update_map's ID lookups, keyed per map_name - avoids repeat SQLite round-trips for the same ID within one run.
        self._map_cache = {}
        # Same idea for query_guid_map/update_guid_map, which use their own SQL, not _query_map - keyed by plex_guid, caches the raw row so expiration still recomputes fresh each call.
        self._guid_map_cache = {}
        with self.connection as connection:
            with closing(connection.cursor()) as cursor:
                cursor.execute("CREATE TABLE IF NOT EXISTS silo_response_cache (scope TEXT NOT NULL, resource TEXT NOT NULL, payload TEXT NOT NULL, saved_at REAL NOT NULL, PRIMARY KEY(scope, resource))")
                cursor.execute("SELECT count(name) FROM sqlite_master WHERE type='table' AND name='guid_map'")
                if cursor.fetchone()[0] == 0:
                    logger.info(f"Initializing cache database at {self.cache_path}")
                else:
                    logger.info(f"Using cache database at {self.cache_path}")
                for old_table in [
                    "guids",
                    "guid_map",
                    "imdb_to_tvdb_map",
                    "tmdb_to_tvdb_map",
                    "imdb_map",
                    "mdb_data",
                    "mdb_data2",
                    "mdb_data3",
                    "mdb_data4",
                    "mdb_data5",
                    "omdb_data",
                    "omdb_data2",
                    "tvdb_data",
                    "tvdb_data2",
                    "tvdb_data3",
                    "tmdb_show_data",
                    "tmdb_show_data2",
                    "overlay_ratings",
                    "anidb_data",
                    "anidb_data2",
                    "anidb_data3",
                    "mal_data",
                    "mal_data2",
                    "mal_data3",
                    "overlay_special_text",
                    "tmdb_movie_data",
                    "tmdb_show_data3",
                    "tmdb_episode_data",
                ]:
                    cursor.execute(f"DROP TABLE IF EXISTS {old_table}")
                cursor.execute("""CREATE TABLE IF NOT EXISTS guids_map (
                    key INTEGER PRIMARY KEY,
                    plex_guid TEXT UNIQUE,
                    t_id TEXT,
                    imdb_id TEXT,
                    media_type TEXT,
                    expiration_date TEXT)""")
                cursor.execute("""CREATE TABLE IF NOT EXISTS xml_map (
                    key INTEGER PRIMARY KEY,
                    library_id INTEGER NOT NULL,
                    parent_rating_key TEXT NOT NULL,
                    season_rating_key TEXT NOT NULL,
                    updated_at TEXT NOT NULL,
                    UNIQUE(library_id, parent_rating_key, season_rating_key))""")
                cursor.execute("""CREATE TABLE IF NOT EXISTS imdb_to_tmdb_map (
                    key INTEGER PRIMARY KEY,
                    imdb_id TEXT UNIQUE,
                    tmdb_id TEXT,
                    media_type TEXT,
                    expiration_date TEXT)""")
                cursor.execute("""CREATE TABLE IF NOT EXISTS imdb_to_tvdb_map2 (
                    key INTEGER PRIMARY KEY,
                    imdb_id TEXT UNIQUE,
                    tvdb_id TEXT,
                    expiration_date TEXT)""")
                cursor.execute("""CREATE TABLE IF NOT EXISTS tmdb_to_tvdb_map2 (
                    key INTEGER PRIMARY KEY,
                    tmdb_id TEXT UNIQUE,
                    tvdb_id TEXT,
                    expiration_date TEXT)""")
                cursor.execute("""CREATE TABLE IF NOT EXISTS letterboxd_map (
                    key INTEGER PRIMARY KEY,
                    letterboxd_id TEXT UNIQUE,
                    tmdb_id TEXT,
                    expiration_date TEXT)""")
                cursor.execute("""CREATE TABLE IF NOT EXISTS mojo_map (
                    key INTEGER PRIMARY KEY,
                    mojo_url TEXT UNIQUE,
                    imdb_id TEXT,
                    expiration_date TEXT)""")
                cursor.execute("""CREATE TABLE IF NOT EXISTS omdb_data3 (
                    key INTEGER PRIMARY KEY,
                    imdb_id TEXT UNIQUE,
                    title TEXT,
                    year INTEGER,
                    released TEXT,
                    content_rating TEXT,
                    genres TEXT,
                    imdb_rating REAL,
                    imdb_votes INTEGER,
                    metacritic_rating INTEGER,
                    type TEXT,
                    series_id TEXT,
                    season_num INTEGER,
                    episode_num INTEGER,
                    expiration_date TEXT)""")
                cursor.execute("""CREATE TABLE IF NOT EXISTS mdb_data6 (
                    key INTEGER PRIMARY KEY,
                    key_id TEXT UNIQUE,
                    title TEXT,
                    year INTEGER,
                    released TEXT,
                    released_digital TEXT,
                    digital_release_checked INTEGER NOT NULL DEFAULT 0,
                    type TEXT,
                    imdbid TEXT,
                    traktid INTEGER,
                    tmdbid INTEGER,
                    score INTEGER,
                    average INTEGER,
                    imdb_rating REAL,
                    metacritic_rating INTEGER,
                    metacriticuser_rating REAL,
                    trakt_rating INTEGER,
                    tomatoes_rating INTEGER,
                    tomatoesaudience_rating INTEGER,
                    tmdb_rating INTEGER,
                    letterboxd_rating REAL,
                    myanimelist_rating REAL,
                    certification TEXT,
                    commonsense TEXT,
                    age_rating TEXT,
                    expiration_date TEXT)""")
                cursor.execute("PRAGMA table_info(mdb_data6)")
                if "digital_release_checked" not in [row["name"] for row in cursor.fetchall()]:
                    cursor.execute("ALTER TABLE mdb_data6 ADD COLUMN digital_release_checked INTEGER NOT NULL DEFAULT 0")
                cursor.execute("""CREATE TABLE IF NOT EXISTS anidb_data4 (
                    key INTEGER PRIMARY KEY,
                    anidb_id INTEGER UNIQUE,
                    main_title TEXT,
                    titles TEXT,
                    studio TEXT,
                    rating REAL,
                    average REAL,
                    score REAL,
                    released TEXT,
                    tags TEXT,
                    mal_id INTEGER,
                    imdb_id TEXT,
                    tmdb_id INTEGER,
                    tmdb_type TEXT,
                    expiration_date TEXT)""")
                cursor.execute("""CREATE TABLE IF NOT EXISTS mal_data4 (
                    key INTEGER PRIMARY KEY,
                    mal_id INTEGER UNIQUE,
                    title TEXT,
                    title_english TEXT,
                    title_japanese TEXT,
                    status TEXT,
                    airing TEXT,
                    aired TEXT,
                    rating TEXT,
                    score REAL,
                    rank INTEGER,
                    popularity TEXT,
                    genres TEXT,
                    studio TEXT,
                    expiration_date TEXT,
                    explicit_genres TEXT,
                    themes TEXT,
                    demographics TEXT)""")
                cursor.execute("""CREATE TABLE IF NOT EXISTS tmdb_movie_data2 (
                    key INTEGER PRIMARY KEY,
                    tmdb_id INTEGER,
                    language TEXT,
                    title TEXT,
                    original_title TEXT,
                    studio TEXT,
                    overview TEXT,
                    tagline TEXT,
                    imdb_id TEXT,
                    poster_url TEXT,
                    backdrop_url TEXT,
                    vote_count INTEGER,
                    vote_average REAL,
                    language_iso TEXT,
                    language_name TEXT,
                    genres TEXT,
                    keywords TEXT,
                    release_date TEXT,
                    collection_id INTEGER,
                    collection_name TEXT,
                    expiration_date TEXT,
                    UNIQUE(tmdb_id, language))""")
                cursor.execute("""CREATE TABLE IF NOT EXISTS tmdb_show_data4 (
                    key INTEGER PRIMARY KEY,
                    tmdb_id INTEGER,
                    language TEXT,
                    title TEXT,
                    original_title TEXT,
                    studio TEXT,
                    overview TEXT,
                    tagline TEXT,
                    imdb_id TEXT,
                    poster_url TEXT,
                    backdrop_url TEXT,
                    vote_count INTEGER,
                    vote_average REAL,
                    language_iso TEXT,
                    language_name TEXT,
                    genres TEXT,
                    keywords TEXT,
                    first_air_date TEXT,
                    last_air_date TEXT,
                    status TEXT,
                    type TEXT,
                    tvdb_id INTEGER,
                    countries TEXT,
                    seasons TEXT,
                    expiration_date TEXT,
                    UNIQUE(tmdb_id, language))""")
                cursor.execute("""CREATE TABLE IF NOT EXISTS tmdb_episode_data2 (
                    key INTEGER PRIMARY KEY,
                    tmdb_id INTEGER,
                    season_number INTEGER,
                    episode_number INTEGER,
                    episode_id INTEGER,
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
                cursor.execute("PRAGMA table_info(tmdb_episode_data2)")
                if "episode_id" not in [row[1] for row in cursor.fetchall()]:
                    cursor.execute("ALTER TABLE tmdb_episode_data2 ADD COLUMN episode_id INTEGER")
                cursor.execute("CREATE UNIQUE INDEX IF NOT EXISTS tmdb_episode_data2_episode_id_language ON tmdb_episode_data2(episode_id, language) WHERE episode_id IS NOT NULL")
                cursor.execute("""CREATE TABLE IF NOT EXISTS tvdb_data6 (
                    key INTEGER PRIMARY KEY,
                    tvdb_id INTEGER,
                    type TEXT,
                    title TEXT,
                    status TEXT,
                    summary TEXT,
                    poster_url TEXT,
                    background_url TEXT,
                    logo_url TEXT,
                    icon_url TEXT,
                    release_date TEXT,
                    genres TEXT,
                    expiration_date TEXT,
                    UNIQUE(tvdb_id, type))""")
                cursor.execute("SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'tvdb_data5'")
                if cursor.fetchone():
                    cursor.execute(
                        "INSERT OR IGNORE INTO tvdb_data6 (tvdb_id, type, title, status, summary, poster_url, background_url, logo_url, icon_url, release_date, genres, expiration_date) "
                        "SELECT tvdb_id, type, title, status, summary, poster_url, background_url, logo_url, icon_url, release_date, genres, expiration_date FROM tvdb_data5"
                    )
                    cursor.execute("DROP TABLE tvdb_data5")
                cursor.execute("""CREATE TABLE IF NOT EXISTS tvdb_map (
                    key INTEGER PRIMARY KEY,
                    tvdb_url TEXT UNIQUE,
                    tvdb_id INTEGER,
                    expiration_date TEXT)""")
                cursor.execute("""CREATE TABLE IF NOT EXISTS anime_map (
                    key INTEGER PRIMARY KEY,
                    anidb TEXT UNIQUE,
                    anilist TEXT,
                    myanimelist TEXT,
                    kitsu TEXT,
                    expiration_date TEXT)""")
                cursor.execute("""CREATE TABLE IF NOT EXISTS image_maps (
                    key INTEGER PRIMARY KEY,
                    library TEXT UNIQUE)""")
                cursor.execute("""CREATE TABLE IF NOT EXISTS radarr_adds (
                    key INTEGER PRIMARY KEY,
                    tmdb_id TEXT,
                    library TEXT)""")
                cursor.execute("""CREATE TABLE IF NOT EXISTS sonarr_adds (
                    key INTEGER PRIMARY KEY,
                    tvdb_id TEXT,
                    library TEXT)""")
                cursor.execute("""CREATE TABLE IF NOT EXISTS lidarr_adds (
                    key INTEGER PRIMARY KEY,
                    mbid TEXT,
                    library TEXT)""")
                cursor.execute("""CREATE TABLE IF NOT EXISTS serializd_watched_sync (
                    key INTEGER PRIMARY KEY,
                    account TEXT,
                    tmdb_id INTEGER,
                    season_number INTEGER,
                    episode_number INTEGER,
                    synced_at TEXT,
                    UNIQUE(account, tmdb_id, season_number, episode_number))""")
                cursor.execute("""CREATE TABLE IF NOT EXISTS tmdb_content_rating (
                    key INTEGER PRIMARY KEY,
                    tmdb_id INTEGER,
                    is_movie INTEGER,
                    region TEXT,
                    certification TEXT,
                    expiration_date TEXT,
                    UNIQUE(tmdb_id, is_movie, region))""")
                cursor.execute("""CREATE TABLE IF NOT EXISTS list_cache (
                    key INTEGER PRIMARY KEY,
                    list_type TEXT,
                    list_data TEXT,
                    expiration_date TEXT)""")
                cursor.execute("""CREATE TABLE IF NOT EXISTS list_ids (
                    key INTEGER PRIMARY KEY,
                    list_key TEXT,
                    media_id TEXT,
                    media_type TEXT)""")
                cursor.execute("""CREATE TABLE IF NOT EXISTS letterboxd_incremental_state (
                    key INTEGER PRIMARY KEY,
                    username TEXT,
                    page_type TEXT,
                    last_timestamp TEXT,
                    last_item_ids TEXT,
                    last_updated TEXT,
                    UNIQUE(username, page_type))""")
                cursor.execute("""CREATE TABLE IF NOT EXISTS imdb_keywords (
                    key INTEGER PRIMARY KEY,
                    imdb_id TEXT,
                    keywords TEXT,
                    expiration_date TEXT)""")
                cursor.execute("""CREATE TABLE IF NOT EXISTS imdb_ratings (
                    key INTEGER PRIMARY KEY,
                    imdb_id TEXT UNIQUE,
                    average_rating REAL,
                    expiration_date TEXT)""")
                cursor.execute("""CREATE TABLE IF NOT EXISTS imdb_genres (
                    key INTEGER PRIMARY KEY,
                    imdb_id TEXT UNIQUE,
                    genres TEXT,
                    expiration_date TEXT)""")
                cursor.execute("""CREATE TABLE IF NOT EXISTS imdb_parental (
                    key INTEGER PRIMARY KEY,
                    imdb_id TEXT,
                    nudity TEXT,
                    violence TEXT,
                    profanity TEXT,
                    alcohol TEXT,
                    frightening TEXT,
                    expiration_date TEXT)""")
                cursor.execute("""CREATE TABLE IF NOT EXISTS ergast_race (
                    key INTEGER PRIMARY KEY,
                    season INTEGER,
                    round INTEGER,
                    name TEXT,
                    date TEXT,
                    expiration_date TEXT)""")
                cursor.execute("""CREATE TABLE IF NOT EXISTS overlay_value_cache (
                    key INTEGER PRIMARY KEY,
                    rating_key TEXT,
                    type TEXT,
                    value TEXT,
                    expiration_date TEXT,
                    UNIQUE(rating_key, type))""")
                cursor.execute("""CREATE TABLE IF NOT EXISTS testing (
                    key INTEGER PRIMARY KEY,
                    name TEXT,
                    value1 TEXT,
                    value2 TEXT,
                    success TEXT)""")
                cursor.execute("""CREATE TABLE IF NOT EXISTS plex_people_cache (
                    key INTEGER PRIMARY KEY,
                    item_id TEXT,
                    people_type TEXT,
                    people_data TEXT,
                    expiration_date TEXT,
                    UNIQUE(item_id, people_type))""")
                cursor.execute("PRAGMA table_info(plex_people_cache)")
                plex_people_columns = [row[1] for row in cursor.fetchall()]
                if "item_id" not in plex_people_columns:
                    cursor.execute("DROP TABLE IF EXISTS plex_people_cache")
                    cursor.execute("""CREATE TABLE IF NOT EXISTS plex_people_cache (
                        key INTEGER PRIMARY KEY,
                        item_id TEXT,
                        people_type TEXT,
                        people_data TEXT,
                        expiration_date TEXT,
                        UNIQUE(item_id, people_type))""")
                cursor.execute("""CREATE TABLE IF NOT EXISTS people_posters (
                    key TEXT PRIMARY KEY,
                    style TEXT,
                    name TEXT,
                    path TEXT,
                    source_sha TEXT,
                    renderer_fp TEXT,
                    created TEXT,
                    last_used TEXT)""")
                cursor.execute("""CREATE TABLE IF NOT EXISTS people_poster_trees (
                    repo TEXT PRIMARY KEY,
                    etag TEXT,
                    fetched TEXT)""")
                cursor.execute("SELECT count(name) FROM sqlite_master WHERE type='table' AND name='image_map'")
                if cursor.fetchone()[0] > 0:
                    cursor.execute("SELECT DISTINCT library FROM image_map")
                    for library in cursor.fetchall():
                        table_name = self.get_image_table_name(library["library"])
                        cursor.execute("SELECT DISTINCT * FROM image_map WHERE library=?", (library["library"],))
                        for row in cursor.fetchall():
                            if row["type"] == "poster":
                                final_table = table_name if row["type"] == "poster" else f"{table_name}_backgrounds"
                                self.update_image_map(row["rating_key"], final_table, row["location"], row["compare"], overlay=row["overlay"])
                    cursor.execute("DROP TABLE IF EXISTS image_map")
        self.migrate_overlay_value_cache()

    @property
    def connection(self) -> "_LockedConnection":
        # One shared connection for the life of the run; opening a fresh one per
        # query costs a file open + schema parse and previously was never closed.
        # `with self.connection:` still commits per block exactly as before.
        if self._connection is None:
            connection = sqlite3.connect(self.cache_path, check_same_thread=False)
            connection.row_factory = sqlite3.Row
            try:
                connection.execute("PRAGMA journal_mode=WAL")
            except sqlite3.Error:
                pass
            self._connection = connection
            # Built once and reused - callers doing `cache.connection is cache.connection` (or holding onto it across calls, e.g. set_trace_callback) need a stable object, not a fresh wrapper every access.
            self._locked_connection = _LockedConnection(self._connection, self._lock)
        assert self._locked_connection is not None
        return self._locked_connection

    def close(self):
        """Close database connection and clean up WAL/SHM files."""
        if self._connection is not None:
            try:
                # Disable WAL mode to trigger cleanup of .wal and .shm files
                self._connection.execute("PRAGMA journal_mode=DELETE")
                self._connection.close()
            except sqlite3.Error:
                pass
            finally:
                self._connection = None
                self._locked_connection = None

    def _jittered_age(self, max_days):
        return timedelta(days=random.randint(1, max_days))  # nosec B311  # spreads cache expiry, not security

    def migrate_overlay_value_cache(self):
        # Upgrade legacy overlay_special_text2 to overlay_value_cache; its presence is the one-time upgrade signal (not created on fresh installs, dropped once migrated), and runs regardless of cache_expiration.
        with self.connection as connection:
            with closing(connection.cursor()) as cursor:
                cursor.execute("SELECT count(name) FROM sqlite_master WHERE type='table' AND name='overlay_special_text2'")
                if cursor.fetchone()[0] == 0:
                    return
                # 1. Migrate values, deduplicating on (rating_key, type) via the UNIQUE constraint.
                expiration_date = (datetime.now() - self._jittered_age(self.expiration)).strftime("%Y-%m-%d")
                cursor.execute("SELECT rating_key, type, text FROM overlay_special_text2")
                for row in cursor.fetchall():
                    cursor.execute("INSERT OR IGNORE INTO overlay_value_cache(rating_key, type) VALUES(?, ?)", (str(row["rating_key"]), row["type"]))
                    cursor.execute("UPDATE overlay_value_cache SET value = ?, expiration_date = ? WHERE rating_key = ? AND type = ?", (row["text"], expiration_date, str(row["rating_key"]), row["type"]))
                # 2. Drop the legacy table.
                cursor.execute("DROP TABLE IF EXISTS overlay_special_text2")
                # 3. Reset overlay application state for every library so all overlays reapply once.
                cursor.execute("SELECT library, key FROM image_maps")
                for lib in cursor.fetchall():
                    for suffix in ["_overlays", "_square_arts"]:
                        table = sql_identifier(f"image_map_{lib['key']}{suffix}")
                        cursor.execute("SELECT count(name) FROM sqlite_master WHERE type='table' AND name=?", (table,))
                        if cursor.fetchone()[0] > 0:
                            cursor.execute(f"DELETE FROM {table}")  # nosec B608 - identifiers validated by sql_identifier()
        logger.separator("Overlay Cache Upgraded\n" "The overlay cache format has been updated.\n" "All overlay states have been reset.\n" "This run will reapply all overlays and may take longer than usual.\n" "This will only happen once.")

    def query_guid_map(self, plex_guid):
        id_to_return = None
        imdb_id = None
        media_type = None
        expired = None
        if plex_guid in self._guid_map_cache:
            row = self._guid_map_cache[plex_guid]
        else:
            with self.connection as connection:
                with closing(connection.cursor()) as cursor:
                    cursor.execute("SELECT * FROM guids_map WHERE plex_guid = ?", (plex_guid,))
                    fetched = cursor.fetchone()
                    # Copy to a plain dict so it survives after the cursor/connection context closes.
                    row = dict(fetched) if fetched else None
            self._guid_map_cache[plex_guid] = row
        if row:
            time_between_insertion = datetime.now() - datetime.strptime(row["expiration_date"], "%Y-%m-%d")
            id_to_return = util.get_list(row["t_id"], int_list=True)
            imdb_id = util.get_list(row["imdb_id"])
            media_type = row["media_type"]
            expired = time_between_insertion.days > self.expiration
        return id_to_return, imdb_id, media_type, expired

    def update_guid_map(self, plex_guid, t_id, imdb_id, expired, media_type):
        expiration_date = datetime.now() if expired is True else (datetime.now() - self._jittered_age(self.expiration))
        with self.connection as connection:
            with closing(connection.cursor()) as cursor:
                cursor.execute("INSERT OR IGNORE INTO guids_map(plex_guid) VALUES(?)", (plex_guid,))
                if media_type is None:
                    sql = "UPDATE guids_map SET t_id = ?, imdb_id = ?, expiration_date = ? WHERE plex_guid = ?"
                    cursor.execute(sql, (t_id, imdb_id, expiration_date.strftime("%Y-%m-%d"), plex_guid))
                else:
                    sql = "UPDATE guids_map SET t_id = ?, imdb_id = ?, expiration_date = ?, media_type = ? WHERE plex_guid = ?"
                    cursor.execute(sql, (t_id, imdb_id, expiration_date.strftime("%Y-%m-%d"), media_type, plex_guid))
        # Invalidate any memoized query_guid_map read this write could have made stale.
        self._guid_map_cache.pop(plex_guid, None)

    def query_imdb_to_tmdb_map(self, _id, imdb=True, media_type=None, return_type=False):
        from_id = "imdb_id" if imdb else "tmdb_id"
        to_id = "tmdb_id" if imdb else "imdb_id"
        return self._query_map("imdb_to_tmdb_map", _id, from_id, to_id, media_type=media_type, return_type=return_type)

    def update_imdb_to_tmdb_map(self, media_type, expired, imdb_id, tmdb_id):
        self._update_map("imdb_to_tmdb_map", "imdb_id", imdb_id, "tmdb_id", tmdb_id, expired, media_type=media_type)

    def query_imdb_to_tvdb_map(self, _id, imdb=True):
        from_id = "imdb_id" if imdb else "tvdb_id"
        to_id = "tvdb_id" if imdb else "imdb_id"
        return self._query_map("imdb_to_tvdb_map2", _id, from_id, to_id)

    def update_imdb_to_tvdb_map(self, expired, imdb_id, tvdb_id):
        self._update_map("imdb_to_tvdb_map2", "imdb_id", imdb_id, "tvdb_id", tvdb_id, expired)

    def query_tmdb_to_tvdb_map(self, _id, tmdb=True):
        from_id = "tmdb_id" if tmdb else "tvdb_id"
        to_id = "tvdb_id" if tmdb else "tmdb_id"
        return self._query_map("tmdb_to_tvdb_map2", _id, from_id, to_id)

    def update_tmdb_to_tvdb_map(self, expired, tmdb_id, tvdb_id):
        self._update_map("tmdb_to_tvdb_map2", "tmdb_id", tmdb_id, "tvdb_id", tvdb_id, expired)

    def query_letterboxd_map(self, letterboxd_id):
        return self._query_map("letterboxd_map", letterboxd_id, "letterboxd_id", "tmdb_id")

    def update_letterboxd_map(self, expired, letterboxd_id, tmdb_id):
        self._update_map("letterboxd_map", "letterboxd_id", letterboxd_id, "tmdb_id", tmdb_id, expired)

    def query_mojo_map(self, mojo_url):
        return self._query_map("mojo_map", mojo_url, "mojo_url", "imdb_id")

    def update_mojo_map(self, expired, mojo_url, imdb_id):
        self._update_map("mojo_map", "mojo_url", mojo_url, "imdb_id", imdb_id, expired)

    def _query_map(self, map_name, _id, from_id, to_id, media_type=None, return_type=False):
        map_name_sql, from_id_sql = sql_identifier(map_name), sql_identifier(from_id)
        id_to_return = None
        expired = None
        out_type = None
        cache_key = (from_id, to_id, _id, media_type)
        table_cache = self._map_cache.setdefault(map_name, {})
        if cache_key in table_cache:
            row = table_cache[cache_key]
        else:
            with self.connection as connection:
                with closing(connection.cursor()) as cursor:
                    if media_type is None:
                        cursor.execute(f"SELECT * FROM {map_name_sql} WHERE {from_id_sql} = ?", (_id,))  # nosec B608 - identifiers validated by sql_identifier()
                    else:
                        cursor.execute(f"SELECT * FROM {map_name_sql} WHERE {from_id_sql} = ? AND media_type = ?", (_id, media_type))  # nosec B608 - identifiers validated by sql_identifier()
                    fetched = cursor.fetchone()
                    # Copy to a plain dict so it survives after the cursor/connection context closes.
                    row = dict(fetched) if fetched else None
            table_cache[cache_key] = row
        if row and row[to_id]:
            datetime_object = datetime.strptime(row["expiration_date"], "%Y-%m-%d")
            time_between_insertion = datetime.now() - datetime_object
            if "_" in row[to_id]:
                id_to_return = row[to_id]
            else:
                try:
                    id_to_return = int(row[to_id])
                except ValueError:
                    id_to_return = row[to_id]
            expired = time_between_insertion.days > self.expiration
            out_type = row["media_type"] if return_type else None
        if return_type:
            return id_to_return, out_type, expired
        else:
            return id_to_return, expired

    def _update_map(self, map_name, val1_name, val1, val2_name, val2, expired, media_type=None):
        map_name_sql, val1_name_sql, val2_name_sql = sql_identifier(map_name), sql_identifier(val1_name), sql_identifier(val2_name)
        expiration_date = datetime.now() if expired is True else (datetime.now() - self._jittered_age(self.expiration))
        with self.connection as connection:
            with closing(connection.cursor()) as cursor:
                cursor.execute(f"INSERT OR IGNORE INTO {map_name_sql}({val1_name_sql}) VALUES(?)", (val1,))
                if media_type is None:
                    sql = f"UPDATE {map_name_sql} SET {val2_name_sql} = ?, expiration_date = ? WHERE {val1_name_sql} = ?"  # nosec B608 - identifiers validated by sql_identifier()
                    cursor.execute(sql, (val2, expiration_date.strftime("%Y-%m-%d"), val1))
                else:
                    sql = f"UPDATE {map_name_sql} SET {val2_name_sql} = ?, expiration_date = ?, media_type = ? WHERE {val1_name_sql} = ?"  # nosec B608 - identifiers validated by sql_identifier()
                    cursor.execute(sql, (val2, expiration_date.strftime("%Y-%m-%d"), media_type, val1))
        # Invalidate any memoized _query_map reads this write could have made stale, in either lookup direction.
        table_cache = self._map_cache.get(map_name)
        if table_cache:
            for key, row in list(table_cache.items()):
                source_lookup = key[0] == val1_name and str(key[2]) == str(val1)
                destination_lookup = key[0] == val2_name and str(key[2]) == str(val2)
                overwritten_row = row is not None and str(row[val1_name]) == str(val1)
                if not (source_lookup or destination_lookup or overwritten_row):
                    continue
                del table_cache[key]

    def query_omdb(self, imdb_id, expiration):
        omdb_dict = {}
        expired = None
        with self.connection as connection:
            with closing(connection.cursor()) as cursor:
                cursor.execute("SELECT * FROM omdb_data3 WHERE imdb_id = ?", (imdb_id,))
                row = cursor.fetchone()
                if row:
                    if not _ratings_valid("OMDb", [("imdb", row["imdb_rating"], 10), ("metacritic", row["metacritic_rating"], 100)], cached=True):
                        cursor.execute("DELETE FROM omdb_data3 WHERE imdb_id = ?", (imdb_id,))
                        return {}, None
                    omdb_dict["imdbID"] = row["imdb_id"] if row["imdb_id"] else None
                    omdb_dict["Title"] = row["title"] if row["title"] else None
                    omdb_dict["Year"] = row["year"] if row["year"] else None
                    omdb_dict["Released"] = row["released"] if row["released"] else None
                    omdb_dict["Rated"] = row["content_rating"] if row["content_rating"] else None
                    omdb_dict["Genre"] = row["genres"] if row["genres"] else None
                    omdb_dict["imdbRating"] = row["imdb_rating"] if row["imdb_rating"] else None
                    omdb_dict["imdbVotes"] = row["imdb_votes"] if row["imdb_votes"] else None
                    omdb_dict["Metascore"] = row["metacritic_rating"] if row["metacritic_rating"] else None
                    omdb_dict["Type"] = row["type"] if row["type"] else None
                    omdb_dict["seriesID"] = row["series_id"] if row["series_id"] else None
                    omdb_dict["Season"] = row["season_num"] if row["season_num"] else None
                    omdb_dict["Episode"] = row["episode_num"] if row["episode_num"] else None
                    omdb_dict["Response"] = "True"
                    datetime_object = datetime.strptime(row["expiration_date"], "%Y-%m-%d")
                    time_between_insertion = datetime.now() - datetime_object
                    expired = time_between_insertion.days > expiration
        return omdb_dict, expired

    def update_omdb(self, expired, omdb, expiration):
        if not _object_ratings_valid("OMDb", omdb, [("imdb_rating", 10), ("metacritic_rating", 100), ("rotten_tomatoes", 100)]):
            return
        expiration_date = datetime.now() if expired is True else (datetime.now() - self._jittered_age(expiration))
        with self.connection as connection:
            with closing(connection.cursor()) as cursor:
                cursor.execute("INSERT OR IGNORE INTO omdb_data3(imdb_id) VALUES(?)", (omdb.imdb_id,))
                update_sql = (
                    "UPDATE omdb_data3 SET title = ?, year = ?, released = ?, content_rating = ?, genres = ?, "
                    "imdb_rating = ?, imdb_votes = ?, metacritic_rating = ?, type = ?, series_id = ?, "
                    "season_num = ?, episode_num = ?, expiration_date = ? WHERE imdb_id = ?"
                )
                cursor.execute(
                    update_sql,
                    (
                        omdb.title,
                        omdb.year,
                        omdb.released.strftime("%d %b %Y") if omdb.released else None,
                        omdb.content_rating,
                        omdb.genres_str,
                        omdb.imdb_rating,
                        omdb.imdb_votes,
                        omdb.metacritic_rating,
                        omdb.type,
                        omdb.series_id,
                        omdb.season_num,
                        omdb.episode_num,
                        expiration_date.strftime("%Y-%m-%d"),
                        omdb.imdb_id,
                    ),
                )

    def query_mdb(self, key_id, expiration):
        mdb_dict = {}
        expired = None
        with self.connection as connection:
            with closing(connection.cursor()) as cursor:
                cursor.execute("SELECT * FROM mdb_data6 WHERE key_id = ?", (key_id,))
                row = cursor.fetchone()
                if row:
                    if not _ratings_valid(
                        "MDBList",
                        [
                            ("score", row["score"], 100),
                            ("average", row["average"], 100),
                            ("imdb", row["imdb_rating"], 10),
                            ("metacritic", row["metacritic_rating"], 100),
                            ("metacriticuser", row["metacriticuser_rating"], 10),
                            ("trakt", row["trakt_rating"], 100),
                            ("tomatoes", row["tomatoes_rating"], 100),
                            ("tomatoesaudience", row["tomatoesaudience_rating"], 100),
                            ("tmdb", row["tmdb_rating"], 100),
                            ("letterboxd", row["letterboxd_rating"], 5),
                            ("myanimelist", row["myanimelist_rating"], 10),
                        ],
                        cached=True,
                    ):
                        cursor.execute("DELETE FROM mdb_data6 WHERE key_id = ?", (key_id,))
                        return {}, None
                    mdb_dict["title"] = row["title"] if row["title"] else None
                    mdb_dict["year"] = row["year"] if row["year"] else None
                    mdb_dict["released"] = row["released"] if row["released"] else None
                    mdb_dict["released_digital"] = row["released_digital"] if row["released_digital"] else None
                    mdb_dict["digital_release_checked"] = bool(row["digital_release_checked"] or row["released_digital"])
                    mdb_dict["type"] = row["type"] if row["type"] else None
                    mdb_dict["imdbid"] = row["imdbid"] if row["imdbid"] else None
                    mdb_dict["traktid"] = row["traktid"] if row["traktid"] else None
                    mdb_dict["tmdbid"] = row["tmdbid"] if row["tmdbid"] else None
                    mdb_dict["score"] = row["score"] if row["score"] else None
                    mdb_dict["score_average"] = row["average"] if row["average"] else None
                    mdb_dict["certification"] = row["certification"] if row["certification"] else None
                    mdb_dict["commonsense"] = row["commonsense"] == "1"  # TEXT column, so False is stored as "0"
                    mdb_dict["age_rating"] = row["age_rating"] if row["age_rating"] else None
                    mdb_dict["ratings"] = [
                        {"source": "imdb", "value": row["imdb_rating"] if row["imdb_rating"] else None},
                        {"source": "metacritic", "value": row["metacritic_rating"] if row["metacritic_rating"] else None},
                        {"source": "metacriticuser", "value": row["metacriticuser_rating"] if row["metacriticuser_rating"] else None},
                        {"source": "trakt", "value": row["trakt_rating"] if row["trakt_rating"] else None},
                        {"source": "tomatoes", "value": row["tomatoes_rating"] if row["tomatoes_rating"] else None},
                        {"source": "tomatoesaudience", "value": row["tomatoesaudience_rating"] if row["tomatoesaudience_rating"] else None},
                        {"source": "tmdb", "value": row["tmdb_rating"] if row["tmdb_rating"] else None},
                        {"source": "letterboxd", "value": row["letterboxd_rating"] if row["letterboxd_rating"] else None},
                        {"source": "myanimelist", "value": row["myanimelist_rating"] if row["myanimelist_rating"] else None},
                    ]
                    datetime_object = datetime.strptime(row["expiration_date"], "%Y-%m-%d")
                    time_between_insertion = datetime.now() - datetime_object
                    expired = time_between_insertion.days > expiration
        return mdb_dict, expired

    def update_mdb(self, expired, key_id, mdb, expiration):
        if not _object_ratings_valid(
            "MDBList",
            mdb,
            [
                ("score", 100),
                ("average", 100),
                ("imdb_rating", 10),
                ("metacritic_rating", 100),
                ("metacriticuser_rating", 10),
                ("trakt_rating", 100),
                ("tomatoes_rating", 100),
                ("tomatoesaudience_rating", 100),
                ("tmdb_rating", 100),
                ("letterboxd_rating", 5),
                ("myanimelist_rating", 10),
            ],
        ):
            return
        expiration_date = datetime.now() if expired is True else (datetime.now() - self._jittered_age(expiration))
        with self.connection as connection:
            with closing(connection.cursor()) as cursor:
                cursor.execute("INSERT OR IGNORE INTO mdb_data6(key_id) VALUES(?)", (key_id,))
                update_sql = (
                    "UPDATE mdb_data6 SET title = ?, year = ?, released = ?, released_digital = ?, digital_release_checked = ?, type = ?, imdbid = ?, traktid = ?, "
                    "tmdbid = ?, score = ?, average = ?, imdb_rating = ?, metacritic_rating = ?, metacriticuser_rating = ?, "
                    "trakt_rating = ?, tomatoes_rating = ?, tomatoesaudience_rating = ?, tmdb_rating = ?, "
                    "letterboxd_rating = ?, myanimelist_rating = ?, certification = ?, commonsense = ?, age_rating = ?, expiration_date = ? WHERE key_id = ?"
                )
                cursor.execute(
                    update_sql,
                    (
                        mdb.title,
                        mdb.year,
                        mdb.released.strftime("%Y-%m-%d") if mdb.released else None,
                        mdb.released_digital.strftime("%Y-%m-%d") if mdb.released_digital else None,
                        bool(getattr(mdb, "digital_release_checked", False)),
                        mdb.type,
                        mdb.imdbid,
                        mdb.traktid,
                        mdb.tmdbid,
                        mdb.score,
                        mdb.average,
                        mdb.imdb_rating,
                        mdb.metacritic_rating,
                        mdb.metacriticuser_rating,
                        mdb.trakt_rating,
                        mdb.tomatoes_rating,
                        mdb.tomatoesaudience_rating,
                        mdb.tmdb_rating,
                        mdb.letterboxd_rating,
                        mdb.myanimelist_rating,
                        mdb.content_rating,
                        mdb.commonsense,
                        mdb.age_rating,
                        expiration_date.strftime("%Y-%m-%d"),
                        key_id,
                    ),
                )

    def query_anidb(self, anidb_id, expiration):
        anidb_dict = {}
        expired = None
        with self.connection as connection:
            with closing(connection.cursor()) as cursor:
                cursor.execute("SELECT * FROM anidb_data4 WHERE anidb_id = ?", (anidb_id,))
                row = cursor.fetchone()
                if row:
                    if not _ratings_valid("AniDB", [("rating", row["rating"], 10), ("average", row["average"], 10), ("score", row["score"], 10)], cached=True):
                        cursor.execute("DELETE FROM anidb_data4 WHERE anidb_id = ?", (anidb_id,))
                        return {}, None
                    anidb_dict["main_title"] = row["main_title"]
                    anidb_dict["titles"] = row["titles"] if row["titles"] else None
                    anidb_dict["studio"] = row["studio"] if row["studio"] else None
                    anidb_dict["rating"] = row["rating"] if row["rating"] else None
                    anidb_dict["average"] = row["average"] if row["average"] else None
                    anidb_dict["score"] = row["score"] if row["score"] else None
                    anidb_dict["released"] = row["released"] if row["released"] else None
                    anidb_dict["tags"] = row["tags"] if row["tags"] else None
                    anidb_dict["mal_id"] = row["mal_id"] if row["mal_id"] else None
                    anidb_dict["imdb_id"] = row["imdb_id"] if row["imdb_id"] else None
                    anidb_dict["tmdb_id"] = row["tmdb_id"] if row["tmdb_id"] else None
                    anidb_dict["tmdb_type"] = row["tmdb_type"] if row["tmdb_type"] else None
                    datetime_object = datetime.strptime(row["expiration_date"], "%Y-%m-%d")
                    time_between_insertion = datetime.now() - datetime_object
                    expired = time_between_insertion.days > expiration
        return anidb_dict, expired

    def update_anidb(self, expired, anidb_id, anidb, expiration):
        if not _object_ratings_valid("AniDB", anidb, [("rating", 10), ("average", 10), ("score", 10)]):
            return
        expiration_date = datetime.now() if expired is True else (datetime.now() - self._jittered_age(expiration))
        with self.connection as connection:
            with closing(connection.cursor()) as cursor:
                cursor.execute("INSERT OR IGNORE INTO anidb_data4(anidb_id) VALUES(?)", (anidb_id,))
                update_sql = "UPDATE anidb_data4 SET main_title = ?, titles = ?, studio = ?, rating = ?, average = ?, score = ?, " "released = ?, tags = ?, mal_id = ?, imdb_id = ?, tmdb_id = ?, tmdb_type = ?, expiration_date = ? WHERE anidb_id = ?"
                cursor.execute(
                    update_sql,
                    (
                        anidb.main_title,
                        json.dumps(anidb.titles),
                        anidb.studio,
                        anidb.rating,
                        anidb.average,
                        anidb.score,
                        anidb.released.strftime("%Y-%m-%d") if anidb.released else None,
                        json.dumps(anidb.tags),
                        anidb.mal_id,
                        anidb.imdb_id,
                        anidb.tmdb_id,
                        anidb.tmdb_type,
                        expiration_date.strftime("%Y-%m-%d"),
                        anidb_id,
                    ),
                )

    def query_mal(self, mal_id, expiration):
        mal_dict = {}
        expired = None
        with self.connection as connection:
            with closing(connection.cursor()) as cursor:
                cursor.execute("SELECT * FROM mal_data4 WHERE mal_id = ?", (mal_id,))
                row = cursor.fetchone()
                if row:
                    if not _ratings_valid("MyAnimeList", [("score", row["score"], 10)], cached=True):
                        cursor.execute("DELETE FROM mal_data4 WHERE mal_id = ?", (mal_id,))
                        return {}, None
                    mal_dict["title"] = row["title"]
                    mal_dict["title_english"] = row["title_english"] if row["title_english"] else None
                    mal_dict["title_japanese"] = row["title_japanese"] if row["title_japanese"] else None
                    mal_dict["status"] = row["status"] if row["status"] else None
                    mal_dict["airing"] = row["airing"] if row["airing"] else None
                    mal_dict["aired"] = row["aired"] if row["aired"] else None
                    mal_dict["rating"] = row["rating"] if row["rating"] else None
                    mal_dict["score"] = row["score"] if row["score"] else None
                    mal_dict["rank"] = row["rank"] if row["rank"] else None
                    mal_dict["popularity"] = row["popularity"] if row["popularity"] else None
                    mal_dict["genres"] = row["genres"] if row["genres"] else None
                    mal_dict["explicit_genres"] = row["explicit_genres"] if row["explicit_genres"] else None
                    mal_dict["themes"] = row["themes"] if row["themes"] else None
                    mal_dict["demographics"] = row["demographics"] if row["demographics"] else None
                    mal_dict["studio"] = row["studio"] if row["studio"] else None
                    datetime_object = datetime.strptime(row["expiration_date"], "%Y-%m-%d")
                    time_between_insertion = datetime.now() - datetime_object
                    expired = time_between_insertion.days > expiration
        return mal_dict, expired

    def update_mal(self, expired, mal_id, mal, expiration):
        if not _object_ratings_valid("MyAnimeList", mal, [("score", 10)]):
            return
        expiration_date = datetime.now() if expired is True else (datetime.now() - self._jittered_age(expiration))
        with self.connection as connection:
            with closing(connection.cursor()) as cursor:
                cursor.execute("INSERT OR IGNORE INTO mal_data4(mal_id) VALUES(?)", (mal_id,))
                update_sql = (
                    "UPDATE mal_data4 SET title = ?, title_english = ?, title_japanese = ?, status = ?, airing = ?, "
                    "aired = ?, rating = ?, score = ?, rank = ?, popularity = ?, genres = ?, explicit_genres = ?, themes = ?, demographics = ?, studio = ?, expiration_date = ? WHERE mal_id = ?"
                )
                cursor.execute(
                    update_sql,
                    (
                        mal.title,
                        mal.title_english,
                        mal.title_japanese,
                        mal.status,
                        mal.airing,
                        mal.aired.strftime("%Y-%m-%d") if mal.aired else None,
                        mal.rating,
                        mal.score,
                        mal.rank,
                        mal.popularity,
                        "|".join(mal.genres),
                        "|".join(mal.explicit_genres),
                        "|".join(mal.themes),
                        "|".join(mal.demographics),
                        mal.studio,
                        expiration_date.strftime("%Y-%m-%d"),
                        mal_id,
                    ),
                )

    def query_tmdb_movie(self, tmdb_id, language, expiration):
        tmdb_dict = {}
        expired = None
        with self.connection as connection:
            with closing(connection.cursor()) as cursor:
                cursor.execute("SELECT * FROM tmdb_movie_data2 WHERE tmdb_id = ? AND language = ?", (tmdb_id, language))
                row = cursor.fetchone()
                if row:
                    if not _ratings_valid("TMDb", [("vote_average", row["vote_average"], 10)], cached=True):
                        cursor.execute("DELETE FROM tmdb_movie_data2 WHERE tmdb_id = ? AND language = ?", (tmdb_id, language))
                        return {}, None
                    tmdb_dict["title"] = row["title"] if row["title"] else ""
                    tmdb_dict["original_title"] = row["original_title"] if row["original_title"] else ""
                    tmdb_dict["studio"] = row["studio"] if row["studio"] else ""
                    tmdb_dict["overview"] = row["overview"] if row["overview"] else ""
                    tmdb_dict["tagline"] = row["tagline"] if row["tagline"] else ""
                    tmdb_dict["imdb_id"] = row["imdb_id"] if row["imdb_id"] else ""
                    tmdb_dict["poster_url"] = row["poster_url"] if row["poster_url"] else ""
                    tmdb_dict["backdrop_url"] = row["backdrop_url"] if row["backdrop_url"] else ""
                    tmdb_dict["vote_count"] = row["vote_count"] if row["vote_count"] else 0
                    tmdb_dict["vote_average"] = row["vote_average"] if row["vote_average"] else 0
                    tmdb_dict["language_iso"] = row["language_iso"] if row["language_iso"] else None
                    tmdb_dict["language_name"] = row["language_name"] if row["language_name"] else None
                    tmdb_dict["genres"] = row["genres"] if row["genres"] else ""
                    tmdb_dict["keywords"] = row["keywords"] if row["keywords"] else ""
                    tmdb_dict["release_date"] = datetime.strptime(row["release_date"], "%Y-%m-%d") if row["release_date"] else None
                    tmdb_dict["collection_id"] = row["collection_id"] if row["collection_id"] else None
                    tmdb_dict["collection_name"] = row["collection_name"] if row["collection_name"] else None
                    datetime_object = datetime.strptime(row["expiration_date"], "%Y-%m-%d")
                    time_between_insertion = datetime.now() - datetime_object
                    expired = time_between_insertion.days > expiration
        return tmdb_dict, expired

    def update_tmdb_movie(self, expired, obj, language, expiration):
        if not _object_ratings_valid("TMDb", obj, [("vote_average", 10)]):
            return
        expiration_date = datetime.now() if expired is True else (datetime.now() - self._jittered_age(expiration))
        with self.connection as connection:
            with closing(connection.cursor()) as cursor:
                cursor.execute("INSERT OR IGNORE INTO tmdb_movie_data2(tmdb_id, language) VALUES(?, ?)", (obj.tmdb_id, language))
                update_sql = (
                    "UPDATE tmdb_movie_data2 SET title = ?, original_title = ?, studio = ?, overview = ?, tagline = ?, imdb_id = ?, "
                    "poster_url = ?, backdrop_url = ?, vote_count = ?, vote_average = ?, language_iso = ?, "
                    "language_name = ?, genres = ?, keywords = ?, release_date = ?, collection_id = ?, "
                    "collection_name = ?, expiration_date = ? WHERE tmdb_id = ? AND language = ?"
                )
                cursor.execute(
                    update_sql,
                    (
                        obj.title,
                        obj.original_title,
                        obj.studio,
                        obj.overview,
                        obj.tagline,
                        obj.imdb_id,
                        obj.poster_url,
                        obj.backdrop_url,
                        obj.vote_count,
                        obj.vote_average,
                        obj.language_iso,
                        obj.language_name,
                        "|".join(obj.genres),
                        "|".join(obj.keywords),
                        obj.release_date.strftime("%Y-%m-%d") if obj.release_date else None,
                        obj.collection_id,
                        obj.collection_name,
                        expiration_date.strftime("%Y-%m-%d"),
                        obj.tmdb_id,
                        language,
                    ),
                )

    def delete_tmdb_movies_by_collection_id(self, collection_id):
        with self.connection as connection:
            with closing(connection.cursor()) as cursor:
                cursor.execute("DELETE FROM tmdb_movie_data2 WHERE collection_id = ?", (collection_id,))
                return cursor.rowcount

    def query_tmdb_show(self, tmdb_id, language, expiration):
        tmdb_dict = {}
        expired = None
        with self.connection as connection:
            with closing(connection.cursor()) as cursor:
                cursor.execute("SELECT * FROM tmdb_show_data4 WHERE tmdb_id = ? AND language = ?", (tmdb_id, language))
                row = cursor.fetchone()
                if row:
                    if not _ratings_valid("TMDb", [("vote_average", row["vote_average"], 10)], cached=True):
                        cursor.execute("DELETE FROM tmdb_show_data4 WHERE tmdb_id = ? AND language = ?", (tmdb_id, language))
                        return {}, None
                    tmdb_dict["title"] = row["title"] if row["title"] else ""
                    tmdb_dict["original_title"] = row["original_title"] if row["original_title"] else ""
                    tmdb_dict["studio"] = row["studio"] if row["studio"] else ""
                    tmdb_dict["overview"] = row["overview"] if row["overview"] else ""
                    tmdb_dict["tagline"] = row["tagline"] if row["tagline"] else ""
                    tmdb_dict["imdb_id"] = row["imdb_id"] if row["imdb_id"] else ""
                    tmdb_dict["poster_url"] = row["poster_url"] if row["poster_url"] else ""
                    tmdb_dict["backdrop_url"] = row["backdrop_url"] if row["backdrop_url"] else ""
                    tmdb_dict["vote_count"] = row["vote_count"] if row["vote_count"] else 0
                    tmdb_dict["vote_average"] = row["vote_average"] if row["vote_average"] else 0
                    tmdb_dict["language_iso"] = row["language_iso"] if row["language_iso"] else None
                    tmdb_dict["language_name"] = row["language_name"] if row["language_name"] else None
                    tmdb_dict["genres"] = row["genres"] if row["genres"] else ""
                    tmdb_dict["keywords"] = row["keywords"] if row["keywords"] else ""
                    tmdb_dict["first_air_date"] = datetime.strptime(row["first_air_date"], "%Y-%m-%d") if row["first_air_date"] else None
                    tmdb_dict["last_air_date"] = datetime.strptime(row["last_air_date"], "%Y-%m-%d") if row["last_air_date"] else None
                    tmdb_dict["status"] = row["status"] if row["status"] else None
                    tmdb_dict["type"] = row["type"] if row["type"] else None
                    tmdb_dict["tvdb_id"] = row["tvdb_id"] if row["tvdb_id"] else None
                    tmdb_dict["countries"] = row["countries"] if row["countries"] else ""
                    tmdb_dict["seasons"] = row["seasons"] if row["seasons"] else ""
                    datetime_object = datetime.strptime(row["expiration_date"], "%Y-%m-%d")
                    time_between_insertion = datetime.now() - datetime_object
                    expired = time_between_insertion.days > expiration
        return tmdb_dict, expired

    def update_tmdb_show(self, expired, obj, language, expiration):
        if not _object_ratings_valid("TMDb", obj, [("vote_average", 10)]):
            return
        expiration_date = datetime.now() if expired is True else (datetime.now() - self._jittered_age(expiration))
        with self.connection as connection:
            with closing(connection.cursor()) as cursor:
                cursor.execute("INSERT OR IGNORE INTO tmdb_show_data4(tmdb_id, language) VALUES(?, ?)", (obj.tmdb_id, language))
                update_sql = (
                    "UPDATE tmdb_show_data4 SET title = ?, original_title = ?, studio = ?, overview = ?, tagline = ?, imdb_id = ?, "
                    "poster_url = ?, backdrop_url = ?, vote_count = ?, vote_average = ?, language_iso = ?, "
                    "language_name = ?, genres = ?, keywords = ?, first_air_date = ?, last_air_date = ?, status = ?, "
                    "type = ?, tvdb_id = ?, countries = ?, seasons = ?, expiration_date = ? WHERE tmdb_id = ? AND language = ?"
                )
                cursor.execute(
                    update_sql,
                    (
                        obj.title,
                        obj.original_title,
                        obj.studio,
                        obj.overview,
                        obj.tagline,
                        obj.imdb_id,
                        obj.poster_url,
                        obj.backdrop_url,
                        obj.vote_count,
                        obj.vote_average,
                        obj.language_iso,
                        obj.language_name,
                        "|".join(obj.genres),
                        "|".join(obj.keywords),
                        obj.first_air_date.strftime("%Y-%m-%d") if obj.first_air_date else None,
                        obj.last_air_date.strftime("%Y-%m-%d") if obj.last_air_date else None,
                        obj.status,
                        obj.type,
                        obj.tvdb_id,
                        "|".join([str(c) for c in obj.countries]),
                        "%|%".join([str(s) for s in obj.seasons]),
                        expiration_date.strftime("%Y-%m-%d"),
                        obj.tmdb_id,
                        language,
                    ),
                )

    @staticmethod
    def _parse_tmdb_episode_row(row, expiration):
        tmdb_dict = {}
        expired = None
        if row:
            tmdb_dict["tmdb_id"] = row["tmdb_id"]
            tmdb_dict["season_number"] = row["season_number"]
            tmdb_dict["episode_number"] = row["episode_number"]
            tmdb_dict["episode_id"] = row["episode_id"]
            tmdb_dict["title"] = row["title"] if row["title"] else ""
            tmdb_dict["air_date"] = datetime.strptime(row["air_date"], "%Y-%m-%d") if row["air_date"] else None
            tmdb_dict["overview"] = row["overview"] if row["overview"] else ""
            tmdb_dict["still_url"] = row["still_url"] if row["still_url"] else ""
            tmdb_dict["vote_count"] = row["vote_count"] if row["vote_count"] else 0
            tmdb_dict["vote_average"] = row["vote_average"] if row["vote_average"] else 0
            tmdb_dict["imdb_id"] = row["imdb_id"] if row["imdb_id"] else ""
            tmdb_dict["tvdb_id"] = row["tvdb_id"] if row["tvdb_id"] else None
            datetime_object = datetime.strptime(row["expiration_date"], "%Y-%m-%d")
            time_between_insertion = datetime.now() - datetime_object
            expired = time_between_insertion.days > expiration
        return tmdb_dict, expired

    def query_tmdb_episode(self, tmdb_id, season_number, episode_number, language, expiration):
        with self.connection as connection:
            with closing(connection.cursor()) as cursor:
                cursor.execute("SELECT * FROM tmdb_episode_data2 WHERE tmdb_id = ? AND season_number = ? AND episode_number = ? AND language = ?", (tmdb_id, season_number, episode_number, language))
                row = cursor.fetchone()
                if row and not _ratings_valid("TMDb", [("vote_average", row["vote_average"], 10)], cached=True):
                    cursor.execute("DELETE FROM tmdb_episode_data2 WHERE tmdb_id = ? AND season_number = ? AND episode_number = ? AND language = ?", (tmdb_id, season_number, episode_number, language))
                    return {}, None
        return self._parse_tmdb_episode_row(row, expiration)

    def query_tmdb_episode_by_id(self, episode_id, language, expiration):
        with self.connection as connection:
            with closing(connection.cursor()) as cursor:
                cursor.execute("SELECT * FROM tmdb_episode_data2 WHERE episode_id = ? AND language = ?", (episode_id, language))
                row = cursor.fetchone()
                if row and not _ratings_valid("TMDb", [("vote_average", row["vote_average"], 10)], cached=True):
                    cursor.execute("DELETE FROM tmdb_episode_data2 WHERE episode_id = ? AND language = ?", (episode_id, language))
                    return {}, None
        return self._parse_tmdb_episode_row(row, expiration)

    def update_tmdb_episode(self, expired, obj, language, expiration):
        if not _object_ratings_valid("TMDb", obj, [("vote_average", 10)]):
            return
        expiration_date = datetime.now() if expired is True else (datetime.now() - self._jittered_age(expiration))
        with self.connection as connection:
            with closing(connection.cursor()) as cursor:
                # TMDb can move an episode to different coordinates after it was cached.
                cursor.execute(
                    "DELETE FROM tmdb_episode_data2 WHERE episode_id = ? AND language = ? AND NOT (tmdb_id = ? AND season_number = ? AND episode_number = ?)",
                    (obj.episode_id, language, obj.tmdb_id, obj.season_number, obj.episode_number),
                )
                # Do not retain external IDs belonging to a different episode at the new position.
                cursor.execute(
                    "DELETE FROM tmdb_episode_data2 WHERE tmdb_id = ? AND season_number = ? AND episode_number = ? AND language = ? AND episode_id != ?",
                    (obj.tmdb_id, obj.season_number, obj.episode_number, language, obj.episode_id),
                )
                cursor.execute("INSERT OR IGNORE INTO tmdb_episode_data2(tmdb_id, season_number, episode_number, language) VALUES(?, ?, ?, ?)", (obj.tmdb_id, obj.season_number, obj.episode_number, language))
                update_sql = (
                    "UPDATE tmdb_episode_data2 SET episode_id = ?, title = ?, air_date = ?, overview = ?, still_url = ?, "
                    "vote_count = ?, vote_average = ?, imdb_id = COALESCE(?, imdb_id), tvdb_id = COALESCE(?, tvdb_id), "
                    "expiration_date = ? WHERE tmdb_id = ? AND season_number = ? AND episode_number = ? AND language = ?"
                )
                cursor.execute(
                    update_sql,
                    (
                        obj.episode_id,
                        obj.title,
                        obj.air_date.strftime("%Y-%m-%d") if obj.air_date else None,
                        obj.overview,
                        obj.still_url,
                        obj.vote_count,
                        obj.vote_average,
                        obj.imdb_id,
                        obj.tvdb_id,
                        expiration_date.strftime("%Y-%m-%d"),
                        obj.tmdb_id,
                        obj.season_number,
                        obj.episode_number,
                        language,
                    ),
                )

    def query_tvdb(self, tvdb_id, is_movie, expiration):
        tvdb_dict = {}
        expired = None
        with self.connection as connection:
            with closing(connection.cursor()) as cursor:
                cursor.execute("SELECT * FROM tvdb_data6 WHERE tvdb_id = ? and type = ?", (tvdb_id, "movie" if is_movie else "show"))
                row = cursor.fetchone()
                if row:
                    tvdb_dict["tvdb_id"] = int(row["tvdb_id"]) if row["tvdb_id"] else 0
                    tvdb_dict["type"] = row["type"] if row["type"] else ""
                    tvdb_dict["title"] = row["title"] if row["title"] else ""
                    tvdb_dict["status"] = row["status"] if row["status"] else ""
                    tvdb_dict["summary"] = row["summary"] if row["summary"] else ""
                    tvdb_dict["poster_url"] = row["poster_url"] if row["poster_url"] else ""
                    tvdb_dict["background_url"] = row["background_url"] if row["background_url"] else ""
                    tvdb_dict["logo_url"] = row["logo_url"] if row["logo_url"] else ""
                    tvdb_dict["icon_url"] = row["icon_url"] if row["icon_url"] else ""
                    tvdb_dict["release_date"] = datetime.strptime(row["release_date"], "%Y-%m-%d") if row["release_date"] else None
                    tvdb_dict["genres"] = row["genres"] if row["genres"] else ""
                    datetime_object = datetime.strptime(row["expiration_date"], "%Y-%m-%d")
                    time_between_insertion = datetime.now() - datetime_object
                    expired = time_between_insertion.days > expiration
        return tvdb_dict, expired

    def update_tvdb(self, expired, obj, expiration):
        expiration_date = datetime.now() if expired is True else (datetime.now() - self._jittered_age(expiration))
        with self.connection as connection:
            with closing(connection.cursor()) as cursor:
                cursor.execute("INSERT OR IGNORE INTO tvdb_data6(tvdb_id, type) VALUES(?, ?)", (obj.tvdb_id, "movie" if obj.is_movie else "show"))
                update_sql = "UPDATE tvdb_data6 SET title = ?, status = ?, summary = ?, poster_url = ?, background_url = ?, logo_url = ?, icon_url = ?, " "release_date = ?, genres = ?, expiration_date = ? WHERE tvdb_id = ? AND type = ?"
                tvdb_date = f"{str(obj.release_date.year).zfill(4)}-{str(obj.release_date.month).zfill(2)}-{str(obj.release_date.day).zfill(2)}" if obj.release_date else None
                cursor.execute(
                    update_sql, (obj.title, obj.status, obj.summary, obj.poster_url, obj.background_url, obj.logo_url, obj.icon_url, tvdb_date, "|".join(obj.genres), expiration_date.strftime("%Y-%m-%d"), obj.tvdb_id, "movie" if obj.is_movie else "show")
                )

    def query_tvdb_map(self, tvdb_url, expiration):
        tvdb_id = None
        expired = None
        with self.connection as connection:
            with closing(connection.cursor()) as cursor:
                cursor.execute("SELECT * FROM tvdb_map WHERE tvdb_url = ?", (tvdb_url,))
                row = cursor.fetchone()
                if row:
                    tvdb_id = int(row["tvdb_id"]) if row["tvdb_id"] else None
                    datetime_object = datetime.strptime(row["expiration_date"], "%Y-%m-%d")
                    time_between_insertion = datetime.now() - datetime_object
                    expired = time_between_insertion.days > expiration
        return tvdb_id, expired

    def update_tvdb_map(self, expired, tvdb_url, tvdb_id, expiration):
        expiration_date = datetime.now() if expired is True else (datetime.now() - self._jittered_age(expiration))
        with self.connection as connection:
            with closing(connection.cursor()) as cursor:
                cursor.execute("INSERT OR IGNORE INTO tvdb_map(tvdb_url) VALUES(?)", (tvdb_url,))
                cursor.execute("UPDATE tvdb_map SET tvdb_id = ?, expiration_date = ? WHERE tvdb_url = ?", (tvdb_id, expiration_date.strftime("%Y-%m-%d"), tvdb_url))

    def query_anime_map(self, anime_id, id_type):
        id_type = sql_identifier(id_type)
        ids = None
        expired = None
        with self.connection as connection:
            with closing(connection.cursor()) as cursor:
                cursor.execute(f"SELECT * FROM anime_map WHERE {id_type} = ?", (anime_id,))  # nosec B608 - identifiers validated by sql_identifier()
                row = cursor.fetchone()
                if row and row["anidb"]:
                    datetime_object = datetime.strptime(row["expiration_date"], "%Y-%m-%d")
                    time_between_insertion = datetime.now() - datetime_object
                    ids = {
                        "anilist": int(row["anilist"]) if row["anilist"] else None,
                        "anidb": int(row["anidb"]) if row["anidb"] else None,
                        "myanimelist": int(row["myanimelist"]) if row["myanimelist"] else None,
                        "kitsu": int(row["kitsu"]) if row["kitsu"] else None,
                    }
                    expired = time_between_insertion.days > self.expiration
        return ids, expired

    def update_anime_map(self, expired, anime_ids):
        expiration_date = datetime.now() if expired is True else (datetime.now() - self._jittered_age(self.expiration))
        with self.connection as connection:
            with closing(connection.cursor()) as cursor:
                cursor.execute("INSERT OR IGNORE INTO anime_map(anidb) VALUES(?)", (anime_ids["anidb"],))
                cursor.execute(
                    "UPDATE anime_map SET anilist = ?, myanimelist = ?, kitsu = ?, expiration_date = ? WHERE anidb = ?", (anime_ids["anilist"], anime_ids["myanimelist"], anime_ids["kitsu"], expiration_date.strftime("%Y-%m-%d"), anime_ids["anidb"])
                )

    def get_image_table_name(self, library):
        table_name = None
        with self.connection as connection:
            with closing(connection.cursor()) as cursor:
                cursor.execute("SELECT * FROM image_maps WHERE library = ?", (library,))
                row = cursor.fetchone()
                if row and row["key"]:
                    table_name = sql_identifier(f"image_map_{row['key']}")
                else:
                    cursor.execute("INSERT OR IGNORE INTO image_maps(library) VALUES(?)", (library,))
                    cursor.execute("SELECT * FROM image_maps WHERE library = ?", (library,))
                    row = cursor.fetchone()
                    if row and row["key"]:
                        table_name = sql_identifier(f"image_map_{row['key']}")
                        cursor.execute(f"""CREATE TABLE IF NOT EXISTS {table_name} (
                            key INTEGER PRIMARY KEY,
                            rating_key TEXT UNIQUE,
                            overlay TEXT,
                            compare TEXT,
                            location TEXT)""")
                if table_name:
                    # Created unconditionally so caches predating these tables self-heal on next run
                    cursor.execute(f"""CREATE TABLE IF NOT EXISTS {table_name}_backgrounds (
                        key INTEGER PRIMARY KEY,
                        rating_key TEXT UNIQUE,
                        overlay TEXT,
                        compare TEXT,
                        location TEXT)""")
                    cursor.execute(f"""CREATE TABLE IF NOT EXISTS {table_name}_logos (
                        key INTEGER PRIMARY KEY,
                        rating_key TEXT UNIQUE,
                        overlay TEXT,
                        compare TEXT,
                        location TEXT)""")
                    cursor.execute("SELECT count(name) FROM sqlite_master WHERE type='table' AND name=?", (f"{table_name}_overlays",))
                    if cursor.fetchone()[0] > 0:
                        cursor.execute(f"PRAGMA table_info({table_name}_overlays)")
                        if "overlay" in [col[1] for col in cursor.fetchall()]:
                            cursor.execute(f"DROP TABLE {table_name}_overlays")
                    cursor.execute(f"""CREATE TABLE IF NOT EXISTS {table_name}_overlays (
                        key INTEGER PRIMARY KEY,
                        rating_key TEXT UNIQUE,
                        compare TEXT,
                        location TEXT)""")
                    cursor.execute(f"""CREATE TABLE IF NOT EXISTS {table_name}_square_arts (
                        key INTEGER PRIMARY KEY,
                        rating_key TEXT UNIQUE,
                        overlay TEXT,
                        compare TEXT,
                        location TEXT)""")
                    cursor.execute(f"""CREATE TABLE IF NOT EXISTS {table_name}_overlay_state (
                        key INTEGER PRIMARY KEY,
                        rating_key TEXT,
                        overlay_key TEXT,
                        definition_hash TEXT,
                        resolved_value TEXT,
                        UNIQUE(rating_key, overlay_key))""")
                    cursor.execute(f"""CREATE TABLE IF NOT EXISTS {table_name}_overlay_images (
                        key INTEGER PRIMARY KEY,
                        overlay_key TEXT UNIQUE,
                        compare TEXT)""")
        return table_name

    def query_image_map(self, rating_key, table_name):
        table_name = sql_identifier(table_name)
        with self.connection as connection:
            with closing(connection.cursor()) as cursor:
                cursor.execute(f"SELECT * FROM {table_name} WHERE rating_key = ?", (rating_key,))  # nosec B608 - identifiers validated by sql_identifier()
                row = cursor.fetchone()
                if row:
                    return row["location"], row["compare"], row["overlay"]
        return None, None, None

    def update_image_map(self, rating_key, table_name, location, compare, overlay=""):
        table_name = sql_identifier(table_name)
        with self.connection as connection:
            with closing(connection.cursor()) as cursor:
                cursor.execute(f"INSERT OR IGNORE INTO {table_name}(rating_key) VALUES(?)", (rating_key,))
                cursor.execute(f"UPDATE {table_name} SET location = ?, compare = ?, overlay = ? WHERE rating_key = ?", (location, compare, overlay, rating_key))  # nosec B608 - identifiers validated by sql_identifier()

    def query_people_poster(self, key):
        with self.connection as connection:
            with closing(connection.cursor()) as cursor:
                cursor.execute("SELECT * FROM people_posters WHERE key = ?", (key,))
                row = cursor.fetchone()
                return dict(row) if row else None

    def update_people_poster(self, key, style, name, path, source_sha, renderer_fp):
        now = datetime.now().isoformat(timespec="seconds")
        with self.connection as connection:
            with closing(connection.cursor()) as cursor:
                cursor.execute("INSERT OR IGNORE INTO people_posters(key, created) VALUES(?, ?)", (key, now))
                cursor.execute(
                    "UPDATE people_posters SET style = ?, name = ?, path = ?, source_sha = ?, renderer_fp = ?, last_used = ? WHERE key = ?",
                    (style, name, path, source_sha, renderer_fp, now, key),
                )

    def touch_people_poster(self, key):
        with self.connection as connection:
            with closing(connection.cursor()) as cursor:
                cursor.execute("UPDATE people_posters SET last_used = ? WHERE key = ?", (datetime.now().isoformat(timespec="seconds"), key))

    def query_unused_people_posters(self, days):
        cutoff = (datetime.now() - timedelta(days=days)).isoformat(timespec="seconds")
        with self.connection as connection:
            with closing(connection.cursor()) as cursor:
                cursor.execute("SELECT key, path FROM people_posters WHERE last_used < ?", (cutoff,))
                return [(row["key"], row["path"]) for row in cursor.fetchall()]

    def delete_people_posters(self, keys):
        with self.connection as connection:
            with closing(connection.cursor()) as cursor:
                cursor.executemany("DELETE FROM people_posters WHERE key = ?", [(k,) for k in keys])

    def query_people_poster_tree(self, repo):
        with self.connection as connection:
            with closing(connection.cursor()) as cursor:
                cursor.execute("SELECT etag FROM people_poster_trees WHERE repo = ?", (repo,))
                row = cursor.fetchone()
                return row["etag"] if row else None

    def update_people_poster_tree(self, repo, etag):
        with self.connection as connection:
            with closing(connection.cursor()) as cursor:
                cursor.execute("INSERT OR IGNORE INTO people_poster_trees(repo) VALUES(?)", (repo,))
                cursor.execute("UPDATE people_poster_trees SET etag = ?, fetched = ? WHERE repo = ?", (etag, datetime.now().isoformat(timespec="seconds"), repo))

    def query_overlay_poster(self, rating_key, table_name):
        table_name = sql_identifier(table_name)
        with self.connection as connection:
            with closing(connection.cursor()) as cursor:
                cursor.execute(f"SELECT * FROM {table_name} WHERE rating_key = ?", (rating_key,))  # nosec B608 - identifiers validated by sql_identifier()
                row = cursor.fetchone()
                if row:
                    return row["location"], row["compare"]
        return None, None

    def update_overlay_poster(self, rating_key, table_name, location, compare):
        table_name = sql_identifier(table_name)
        with self.connection as connection:
            with closing(connection.cursor()) as cursor:
                cursor.execute(f"INSERT OR IGNORE INTO {table_name}(rating_key) VALUES(?)", (rating_key,))
                cursor.execute(f"UPDATE {table_name} SET location = ?, compare = ? WHERE rating_key = ?", (location, compare, rating_key))  # nosec B608 - identifiers validated by sql_identifier()

    def query_overlay_state(self, rating_key, table_name):
        table_name = sql_identifier(table_name)
        states = {}
        with self.connection as connection:
            with closing(connection.cursor()) as cursor:
                cursor.execute(f"SELECT * FROM {table_name} WHERE rating_key = ?", (str(rating_key),))  # nosec B608 - identifiers validated by sql_identifier()
                for row in cursor.fetchall():
                    if row:
                        states[row["overlay_key"]] = (row["definition_hash"], row["resolved_value"])
        return states

    def update_overlay_state(self, rating_key, overlay_key, table_name, definition_hash, resolved_value=None):
        table_name = sql_identifier(table_name)
        with self.connection as connection:
            with closing(connection.cursor()) as cursor:
                cursor.execute(f"INSERT OR IGNORE INTO {table_name}(rating_key, overlay_key) VALUES(?, ?)", (str(rating_key), overlay_key))
                cursor.execute(
                    f"UPDATE {table_name} SET definition_hash = ?, resolved_value = ? WHERE rating_key = ? AND overlay_key = ?",  # nosec B608 - identifiers validated by sql_identifier()
                    (definition_hash, resolved_value, str(rating_key), overlay_key),
                )

    def delete_overlay_state(self, rating_key, table_name):
        table_name = sql_identifier(table_name)
        with self.connection as connection:
            with closing(connection.cursor()) as cursor:
                cursor.execute(f"DELETE FROM {table_name} WHERE rating_key = ?", (str(rating_key),))  # nosec B608 - identifiers validated by sql_identifier()

    def query_overlay_image(self, overlay_key, table_name):
        table_name = sql_identifier(table_name)
        compare = None
        with self.connection as connection:
            with closing(connection.cursor()) as cursor:
                cursor.execute(f"SELECT * FROM {table_name} WHERE overlay_key = ?", (overlay_key,))  # nosec B608 - identifiers validated by sql_identifier()
                row = cursor.fetchone()
                if row:
                    compare = row["compare"]
        return compare

    def update_overlay_image(self, overlay_key, table_name, compare):
        table_name = sql_identifier(table_name)
        with self.connection as connection:
            with closing(connection.cursor()) as cursor:
                cursor.execute(f"INSERT OR IGNORE INTO {table_name}(overlay_key) VALUES(?)", (overlay_key,))
                cursor.execute(f"UPDATE {table_name} SET compare = ? WHERE overlay_key = ?", (compare, overlay_key))  # nosec B608 - identifiers validated by sql_identifier()

    def query_radarr_adds(self, tmdb_id, library):
        return self.query_arr_adds(tmdb_id, library, "radarr", "tmdb_id")

    def query_sonarr_adds(self, tvdb_id, library):
        return self.query_arr_adds(tvdb_id, library, "sonarr", "tvdb_id")

    def query_lidarr_adds(self, mbid, library):
        return self.query_arr_adds(mbid, library, "lidarr", "mbid")

    def query_arr_adds(self, t_id, library, arr, id_type):
        arr, id_type = sql_identifier(arr), sql_identifier(id_type)
        with self.connection as connection:
            with closing(connection.cursor()) as cursor:
                cursor.execute(f"SELECT * FROM {arr}_adds WHERE {id_type} = ? AND library = ?", (t_id, library))  # nosec B608 - identifiers validated by sql_identifier()
                row = cursor.fetchone()
                if row and row[id_type]:
                    return row[id_type] if arr == "lidarr" else int(row[id_type])
        return None

    def update_radarr_adds(self, tmdb_id, library):
        return self.update_arr_adds(tmdb_id, library, "radarr", "tmdb_id")

    def update_sonarr_adds(self, tvdb_id, library):
        return self.update_arr_adds(tvdb_id, library, "sonarr", "tvdb_id")

    def update_lidarr_adds(self, mbid, library):
        return self.update_arr_adds(mbid, library, "lidarr", "mbid")

    def query_serializd_watched(self, account, tmdb_id, season_number):
        with self.connection as connection:
            with closing(connection.cursor()) as cursor:
                cursor.execute(
                    "SELECT episode_number FROM serializd_watched_sync WHERE account = ? AND tmdb_id = ? AND season_number = ?",
                    (account, tmdb_id, season_number),
                )
                return [int(row["episode_number"]) for row in cursor]

    def update_serializd_watched(self, account, tmdb_id, season_number, episode_numbers):
        synced_at = datetime.now().isoformat(timespec="seconds")
        rows = [(account, tmdb_id, season_number, episode_number, synced_at) for episode_number in set(episode_numbers)]
        with self.connection as connection:
            with closing(connection.cursor()) as cursor:
                cursor.executemany(
                    "INSERT OR IGNORE INTO serializd_watched_sync(account, tmdb_id, season_number, episode_number, synced_at) VALUES(?, ?, ?, ?, ?)",
                    rows,
                )

    def update_arr_adds(self, t_id, library, arr, id_type):
        arr, id_type = sql_identifier(arr), sql_identifier(id_type)
        with self.connection as connection:
            with closing(connection.cursor()) as cursor:
                cursor.execute(f"INSERT OR IGNORE INTO {arr}_adds({id_type}, library) VALUES(?, ?)", (t_id, library))

    def query_tmdb_content_rating(self, tmdb_id, is_movie, region, expiration):
        """Returns ``(certification, expired)``. ``certification`` is ``""`` when TMDb has none for the region and ``None`` when nothing is cached."""
        with self.connection as connection:
            with closing(connection.cursor()) as cursor:
                cursor.execute("SELECT certification, expiration_date FROM tmdb_content_rating WHERE tmdb_id = ? AND is_movie = ? AND region = ?", (tmdb_id, int(is_movie), region))
                row = cursor.fetchone()
                if not row:
                    return None, None
                expired = (datetime.now() - datetime.strptime(row["expiration_date"], "%Y-%m-%d")).days > expiration
                return row["certification"] or "", expired

    def update_tmdb_content_rating(self, expired, tmdb_id, is_movie, region, certification, expiration):
        expiration_date = datetime.now() if expired is True else (datetime.now() - self._jittered_age(expiration))
        with self.connection as connection:
            with closing(connection.cursor()) as cursor:
                cursor.execute(
                    """INSERT INTO tmdb_content_rating(tmdb_id, is_movie, region, certification, expiration_date) VALUES(?, ?, ?, ?, ?)
                    ON CONFLICT(tmdb_id, is_movie, region) DO UPDATE SET certification = excluded.certification, expiration_date = excluded.expiration_date""",
                    (tmdb_id, int(is_movie), region, certification or "", expiration_date.strftime("%Y-%m-%d")),
                )

    def update_list_cache(self, list_type, list_data, expired, expiration):
        list_key = None
        expiration_date = datetime.now() if expired is True else (datetime.now() - timedelta(days=expiration))
        with self.connection as connection:
            with closing(connection.cursor()) as cursor:
                cursor.execute("INSERT OR IGNORE INTO list_cache(list_type, list_data) VALUES(?, ?)", (list_type, list_data))
                cursor.execute("UPDATE list_cache SET expiration_date = ? WHERE list_type = ? AND list_data = ?", (expiration_date.strftime("%Y-%m-%d"), list_type, list_data))
                cursor.execute("SELECT * FROM list_cache WHERE list_type = ? AND list_data = ?", (list_type, list_data))
                row = cursor.fetchone()
                if row and row["key"]:
                    list_key = row["key"]
        return list_key

    def query_xml_updated_at(self, library_id):
        with self.connection as connection:
            with closing(connection.cursor()) as cursor:
                cursor.execute("SELECT parent_rating_key, season_rating_key, updated_at FROM xml_map WHERE library_id = ?", (library_id,))
                return {(row["parent_rating_key"], row["season_rating_key"]): row["updated_at"] for row in cursor}

    def update_xml_updated_at(self, library_id, updates):
        if not updates:
            return
        with self.connection as connection:
            with closing(connection.cursor()) as cursor:
                cursor.executemany(
                    """INSERT INTO xml_map(library_id, parent_rating_key, season_rating_key, updated_at) VALUES(?, ?, ?, ?)
                    ON CONFLICT(library_id, parent_rating_key, season_rating_key) DO UPDATE SET updated_at = excluded.updated_at""",
                    [(library_id, parent_key, season_key, updated_at) for parent_key, season_key, updated_at in updates],
                )

    def query_list_cache(self, list_type, list_data, expiration):
        list_key = None
        expired = None
        with self.connection as connection:
            with closing(connection.cursor()) as cursor:
                cursor.execute("SELECT * FROM list_cache WHERE list_type = ? AND list_data = ?", (list_type, list_data))
                row = cursor.fetchone()
                if row and row["key"]:
                    datetime_object = datetime.strptime(row["expiration_date"], "%Y-%m-%d")
                    time_between_insertion = datetime.now() - datetime_object
                    list_key = row["key"]
                    expired = time_between_insertion.days > expiration
        return list_key, expired

    def update_list_ids(self, list_key, media_ids):
        final_ids = []
        for media_id, media_type in media_ids:
            final_ids.append((list_key, media_id, media_type))
        with self.connection as connection:
            with closing(connection.cursor()) as cursor:
                cursor.executemany("INSERT OR IGNORE INTO list_ids(list_key, media_id, media_type) VALUES(?, ?, ?)", final_ids)

    def query_list_ids(self, list_key):
        ids = []
        with self.connection as connection:
            with closing(connection.cursor()) as cursor:
                cursor.execute("SELECT * FROM list_ids WHERE list_key = ? ORDER BY key", (list_key,))
                for row in cursor:
                    ids.append((row["media_id"], row["media_type"]))
        return ids

    def delete_list_ids(self, list_key):
        with self.connection as connection:
            with closing(connection.cursor()) as cursor:
                cursor.execute("DELETE FROM list_ids WHERE list_key = ?", (list_key,))

    def query_imdb_ratings(self, imdb_ids, expiration):
        """Return ``(fresh, missing)`` for a batch of IMDb ids.

        ``fresh`` maps ids whose row is still inside ``expiration`` days to the stored
        rating (``None`` when the title was cached as having no rating). ``missing``
        is every id with no row or an expired row, in request order.
        """
        fresh = {}
        missing = []
        if not imdb_ids:
            return fresh, missing
        found = {}
        with self.connection as connection:
            with closing(connection.cursor()) as cursor:
                for start in range(0, len(imdb_ids), 500):
                    chunk = list(imdb_ids[start : start + 500])
                    placeholders = ",".join("?" * len(chunk))
                    cursor.execute(
                        f"SELECT imdb_id, average_rating, expiration_date FROM imdb_ratings WHERE imdb_id IN ({placeholders})",  # nosec B608 - placeholders only
                        chunk,
                    )
                    for row in cursor:
                        found[row["imdb_id"]] = row
        now = datetime.now()
        for imdb_id in imdb_ids:
            row = found.get(imdb_id)
            if not row or not row["expiration_date"]:
                missing.append(imdb_id)
                continue
            try:
                stored_on = datetime.strptime(row["expiration_date"], "%Y-%m-%d")
            except (TypeError, ValueError):
                missing.append(imdb_id)
                continue
            if (now - stored_on).days > expiration:
                missing.append(imdb_id)
            else:
                fresh[imdb_id] = row["average_rating"]
        return fresh, missing

    def update_imdb_ratings(self, ratings, expiration):
        """Store ``{imdb_id: average_rating or None}``.

        New rows are staggered inside the expiration window, matching the other IMDb
        caches, so a library-sized insert does not expire on one day. Refreshing a
        row that is already stored starts a full ``expiration`` window from today.
        """
        if not ratings:
            return
        imdb_ids = list(ratings)
        with self.connection as connection:
            with closing(connection.cursor()) as cursor:
                existing = set()
                for start in range(0, len(imdb_ids), 500):
                    chunk = imdb_ids[start : start + 500]
                    placeholders = ",".join("?" * len(chunk))
                    cursor.execute(
                        f"SELECT imdb_id FROM imdb_ratings WHERE imdb_id IN ({placeholders})",  # nosec B608 - placeholders only
                        chunk,
                    )
                    existing.update(row["imdb_id"] for row in cursor)
                cursor.executemany("INSERT OR IGNORE INTO imdb_ratings(imdb_id) VALUES(?)", [(imdb_id,) for imdb_id in imdb_ids])
                now = datetime.now()
                updates = []
                for imdb_id in imdb_ids:
                    if imdb_id in existing:
                        expiration_date = now
                    else:
                        expiration_date = now - self._jittered_age(expiration)
                    updates.append((ratings[imdb_id], expiration_date.strftime("%Y-%m-%d"), imdb_id))
                cursor.executemany("UPDATE imdb_ratings SET average_rating = ?, expiration_date = ? WHERE imdb_id = ?", updates)

    def query_imdb_genres(self, imdb_ids, expiration):
        """Return ``(fresh, missing)`` for a batch of IMDb ids.

        ``fresh`` maps ids whose row is still inside ``expiration`` days to the stored
        genres (``[]`` when the title was cached as having no genres). ``missing``
        is every id with no row or an expired row, in request order.
        """
        fresh = {}
        missing = []
        if not imdb_ids:
            return fresh, missing
        found = {}
        with self.connection as connection:
            with closing(connection.cursor()) as cursor:
                for start in range(0, len(imdb_ids), 500):
                    chunk = list(imdb_ids[start : start + 500])
                    placeholders = ",".join("?" * len(chunk))
                    cursor.execute(
                        f"SELECT imdb_id, genres, expiration_date FROM imdb_genres WHERE imdb_id IN ({placeholders})",  # nosec B608 - placeholders only
                        chunk,
                    )
                    for row in cursor:
                        found[row["imdb_id"]] = row
        now = datetime.now()
        for imdb_id in imdb_ids:
            row = found.get(imdb_id)
            if not row or not row["expiration_date"]:
                missing.append(imdb_id)
                continue
            try:
                stored_on = datetime.strptime(row["expiration_date"], "%Y-%m-%d")
            except (TypeError, ValueError):
                missing.append(imdb_id)
                continue
            if (now - stored_on).days > expiration:
                missing.append(imdb_id)
            else:
                fresh[imdb_id] = row["genres"].split("|") if row["genres"] else []
        return fresh, missing

    def update_imdb_genres(self, genres, expiration):
        """Store ``{imdb_id: [genre, ...] or []}``.

        Genres are stored pipe-separated. New rows are staggered inside the expiration
        window, matching the other IMDb caches, so a library-sized insert does not expire
        on one day. Refreshing a row that is already stored starts a full ``expiration``
        window from today.
        """
        if not genres:
            return
        imdb_ids = list(genres)
        with self.connection as connection:
            with closing(connection.cursor()) as cursor:
                existing = set()
                for start in range(0, len(imdb_ids), 500):
                    chunk = imdb_ids[start : start + 500]
                    placeholders = ",".join("?" * len(chunk))
                    cursor.execute(
                        f"SELECT imdb_id FROM imdb_genres WHERE imdb_id IN ({placeholders})",  # nosec B608 - placeholders only
                        chunk,
                    )
                    existing.update(row["imdb_id"] for row in cursor)
                cursor.executemany("INSERT OR IGNORE INTO imdb_genres(imdb_id) VALUES(?)", [(imdb_id,) for imdb_id in imdb_ids])
                now = datetime.now()
                updates = []
                for imdb_id in imdb_ids:
                    names = genres[imdb_id] or []
                    stored = "|".join(str(name) for name in names if name)
                    if imdb_id in existing:
                        expiration_date = now
                    else:
                        expiration_date = now - self._jittered_age(expiration)
                    updates.append((stored or None, expiration_date.strftime("%Y-%m-%d"), imdb_id))
                cursor.executemany("UPDATE imdb_genres SET genres = ?, expiration_date = ? WHERE imdb_id = ?", updates)

    def query_imdb_keywords(self, imdb_id, expiration):
        imdb_dict = {}
        expired = None
        with self.connection as connection:
            with closing(connection.cursor()) as cursor:
                cursor.execute("SELECT * FROM imdb_keywords WHERE imdb_id = ?", (imdb_id,))
                row = cursor.fetchone()
                if row:
                    keywords = row["keywords"] if row["keywords"] else ""
                    for entry in keywords.split("|"):
                        if not entry:
                            continue
                        parts = entry.rsplit(":", 2)
                        if len(parts) == 3:
                            try:
                                imdb_dict[parts[0]] = (int(parts[1]), int(parts[2]))
                            except ValueError:
                                continue
                    datetime_object = datetime.strptime(row["expiration_date"], "%Y-%m-%d")
                    time_between_insertion = datetime.now() - datetime_object
                    expired = time_between_insertion.days > expiration
        return imdb_dict, expired

    def update_imdb_keywords(self, expired, imdb_id, keywords, expiration):
        expiration_date = datetime.now() if expired is True else (datetime.now() - self._jittered_age(expiration))
        with self.connection as connection:
            with closing(connection.cursor()) as cursor:
                cursor.execute("INSERT OR IGNORE INTO imdb_keywords(imdb_id) VALUES(?)", (imdb_id,))
                update_sql = "UPDATE imdb_keywords SET keywords = ?, expiration_date = ? WHERE imdb_id = ?"
                cursor.execute(update_sql, ("|".join([f"{k}:{u}:{v}" for k, (u, v) in keywords.items()]), expiration_date.strftime("%Y-%m-%d"), imdb_id))

    def query_imdb_parental(self, imdb_id, expiration):
        imdb_dict = {}
        expired = None
        with self.connection as connection:
            with closing(connection.cursor()) as cursor:
                cursor.execute("SELECT * FROM imdb_parental WHERE imdb_id = ?", (imdb_id,))
                row = cursor.fetchone()
                if row:
                    imdb_dict["Nudity"] = row["nudity"] if row["nudity"] else "None"
                    imdb_dict["Violence"] = row["violence"] if row["violence"] else "None"
                    imdb_dict["Profanity"] = row["profanity"] if row["profanity"] else "None"
                    imdb_dict["Alcohol"] = row["alcohol"] if row["alcohol"] else "None"
                    imdb_dict["Frightening"] = row["frightening"] if row["frightening"] else "None"
                    datetime_object = datetime.strptime(row["expiration_date"], "%Y-%m-%d")
                    time_between_insertion = datetime.now() - datetime_object
                    expired = time_between_insertion.days > expiration
        return imdb_dict, expired

    def update_imdb_parental(self, expired, imdb_id, parental, expiration):
        expiration_date = datetime.now() if expired is True else (datetime.now() - self._jittered_age(expiration))
        with self.connection as connection:
            with closing(connection.cursor()) as cursor:
                cursor.execute("INSERT OR IGNORE INTO imdb_parental(imdb_id) VALUES(?)", (imdb_id,))
                update_sql = "UPDATE imdb_parental SET nudity = ?, violence = ?, profanity = ?, alcohol = ?, " "frightening = ?, expiration_date = ? WHERE imdb_id = ?"
                cursor.execute(update_sql, (parental["Nudity"], parental["Violence"], parental["Profanity"], parental["Alcohol"], parental["Frightening"], expiration_date.strftime("%Y-%m-%d"), imdb_id))

    def query_ergast(self, year, expiration):
        ergast_list = []
        expired = None
        with self.connection as connection:
            with closing(connection.cursor()) as cursor:
                cursor.execute("SELECT * FROM ergast_race WHERE season = ?", (year,))
                for row in cursor.fetchall():
                    if row:
                        ergast_list.append({"season": row["season"] if row["season"] else None, "round": row["round"] if row["round"] else None, "raceName": row["name"] if row["name"] else None, "date": row["date"] if row["date"] else None})
                        if not expired:
                            datetime_object = datetime.strptime(row["expiration_date"], "%Y-%m-%d")
                            time_between_insertion = datetime.now() - datetime_object
                            expired = time_between_insertion.days > expiration
        return ergast_list, expired

    def update_ergast(self, expired, season, races, expiration):
        expiration_date = datetime.now() if expired is True else (datetime.now() - self._jittered_age(expiration))
        with self.connection as connection:
            with closing(connection.cursor()) as cursor:
                cursor.execute("DELETE FROM ergast_race WHERE season = ?", (season,))
                cursor.executemany("INSERT OR IGNORE INTO ergast_race(season, round) VALUES(?, ?)", [(r.season, r.round) for r in races])
                cursor.executemany(
                    "UPDATE ergast_race SET name = ?, date = ?, expiration_date = ? WHERE season = ? AND round = ?", [(r.name, r.date.strftime("%Y-%m-%d") if r.date else None, expiration_date.strftime("%Y-%m-%d"), r.season, r.round) for r in races]
                )

    def query_overlay_special_text(self, rating_key):
        attrs = {}
        with self.connection as connection:
            with closing(connection.cursor()) as cursor:
                cursor.execute("SELECT * FROM overlay_special_text2 WHERE rating_key = ?", (str(rating_key),))
                for row in cursor.fetchall():
                    if row:
                        attrs[row["type"]] = row["text"]
        return attrs

    def update_overlay_special_text(self, rating_key, data_type, text):
        with self.connection as connection:
            with closing(connection.cursor()) as cursor:
                cursor.execute("INSERT OR IGNORE INTO overlay_special_text2(rating_key, type) VALUES(?, ?)", (str(rating_key), data_type))
                cursor.execute("UPDATE overlay_special_text2 SET text = ? WHERE rating_key = ? AND type = ?", (text, str(rating_key), data_type))

    def query_overlay_value_cache(self, rating_key, data_type):
        value = None
        expired = None
        with self.connection as connection:
            with closing(connection.cursor()) as cursor:
                cursor.execute("SELECT * FROM overlay_value_cache WHERE rating_key = ? AND type = ?", (str(rating_key), data_type))
                row = cursor.fetchone()
                if row:
                    value = row["value"]
                    if data_type.endswith("_rating") and not util.is_valid_rating(value):
                        logger.warning(f"Overlay Cache Warning: {data_type} value {value} is invalid; expected a finite value from 0 to 10; cached value will be evicted")
                        cursor.execute("DELETE FROM overlay_value_cache WHERE rating_key = ? AND type = ?", (str(rating_key), data_type))
                        return None, None
                    if row["expiration_date"]:
                        datetime_object = datetime.strptime(row["expiration_date"], "%Y-%m-%d")
                        time_between_insertion = datetime.now() - datetime_object
                        expired = time_between_insertion.days > self.expiration
        return value, expired

    def query_overlay_value_cache_all(self, rating_key):
        values = {}
        with self.connection as connection:
            with closing(connection.cursor()) as cursor:
                cursor.execute("SELECT * FROM overlay_value_cache WHERE rating_key = ?", (str(rating_key),))
                for row in cursor.fetchall():
                    if row:
                        if row["type"].endswith("_rating") and not util.is_valid_rating(row["value"]):
                            logger.warning(f"Overlay Cache Warning: {row['type']} value {row['value']} is invalid; expected a finite value from 0 to 10; cached value will be evicted")
                            cursor.execute("DELETE FROM overlay_value_cache WHERE rating_key = ? AND type = ?", (str(rating_key), row["type"]))
                        else:
                            values[row["type"]] = row["value"]
        return values

    def update_overlay_value_cache(self, expired, rating_key, data_type, value):
        if data_type.endswith("_rating") and not util.is_valid_rating(value):
            logger.warning(f"Overlay Cache Warning: {data_type} value {value} is invalid; expected a finite value from 0 to 10; value will not be cached")
            return
        expiration_date = datetime.now() if expired is True else (datetime.now() - self._jittered_age(self.expiration))
        with self.connection as connection:
            with closing(connection.cursor()) as cursor:
                cursor.execute("INSERT OR IGNORE INTO overlay_value_cache(rating_key, type) VALUES(?, ?)", (str(rating_key), data_type))
                cursor.execute("UPDATE overlay_value_cache SET value = ?, expiration_date = ? WHERE rating_key = ? AND type = ?", (value, expiration_date.strftime("%Y-%m-%d"), str(rating_key), data_type))

    def query_testing(self, name):
        value1 = None
        value2 = None
        success = None
        with self.connection as connection:
            with closing(connection.cursor()) as cursor:
                cursor.execute("SELECT * FROM testing WHERE name = ?", (name,))
                row = cursor.fetchone()
                if row:
                    value1 = row["value1"]
                    value2 = row["value2"]
                    success = True if row["success"] == "True" else False
        return value1, value2, success

    def update_testing(self, name, value1, value2, success):
        with self.connection as connection:
            with closing(connection.cursor()) as cursor:
                cursor.execute("INSERT OR IGNORE INTO testing(name) VALUES(?)", (name,))
                sql = "UPDATE testing SET value1 = ?, value2 = ?, success = ? WHERE name = ?"
                cursor.execute(sql, (value1, value2, success, name))

    def query_letterboxd_incremental_state(self, username, page_type):
        last_timestamp = None
        last_item_ids = []
        with self.connection as connection:
            with closing(connection.cursor()) as cursor:
                cursor.execute("SELECT * FROM letterboxd_incremental_state WHERE username = ? AND page_type = ?", (username, page_type))
                row = cursor.fetchone()
                if row:
                    last_timestamp = row["last_timestamp"] if row["last_timestamp"] else None
                    if row["last_item_ids"]:
                        import json

                        last_item_ids = json.loads(row["last_item_ids"])
        return last_timestamp, last_item_ids

    def update_letterboxd_incremental_state(self, username, page_type, last_timestamp, last_item_ids):
        import json

        last_updated = datetime.now().isoformat()
        item_ids_json = json.dumps(last_item_ids) if last_item_ids else None
        with self.connection as connection:
            with closing(connection.cursor()) as cursor:
                cursor.execute("INSERT OR IGNORE INTO letterboxd_incremental_state(username, page_type) VALUES(?, ?)", (username, page_type))
                cursor.execute("UPDATE letterboxd_incremental_state SET last_timestamp = ?, last_item_ids = ?, last_updated = ? WHERE username = ? AND page_type = ?", (last_timestamp, item_ids_json, last_updated, username, page_type))

    def query_plex_people(self, item_id, people_type):
        people_list = None
        expired = None
        with self.connection as connection:
            with closing(connection.cursor()) as cursor:
                cursor.execute("SELECT * FROM plex_people_cache WHERE item_id = ? AND people_type = ?", (item_id, people_type))
                row = cursor.fetchone()
                if row:
                    time_between_insertion = datetime.now() - datetime.strptime(row["expiration_date"], "%Y-%m-%d")
                    people_list = json.loads(row["people_data"])
                    expired = time_between_insertion.days > self.expiration
        return people_list, expired

    def update_plex_people(self, item_id, people_type, people_list, expired):
        expiration_date = datetime.now() if expired is True else (datetime.now() - self._jittered_age(self.expiration))
        with self.connection as connection:
            with closing(connection.cursor()) as cursor:
                cursor.execute("INSERT OR IGNORE INTO plex_people_cache(item_id, people_type) VALUES(?, ?)", (item_id, people_type))
                cursor.execute("UPDATE plex_people_cache SET people_data = ?, expiration_date = ? WHERE item_id = ? AND people_type = ?", (json.dumps(people_list), expiration_date.strftime("%Y-%m-%d"), item_id, people_type))

    def query_silo_response(self, scope, resource):
        with self.connection as connection:
            row = connection.execute("SELECT payload, saved_at FROM silo_response_cache WHERE scope = ? AND resource = ?", (scope, resource)).fetchone()
        if row is None or datetime.now().timestamp() - row["saved_at"] > self.expiration * 86400:
            return None
        try:
            return json.loads(row["payload"])
        except (ValueError, TypeError):
            return None

    def update_silo_response(self, scope, resource, payload):
        with self.connection as connection:
            connection.execute("INSERT OR REPLACE INTO silo_response_cache(scope, resource, payload, saved_at) VALUES (?, ?, ?, ?)", (scope, resource, json.dumps(payload), datetime.now().timestamp()))

    def invalidate_silo_responses(self, scope):
        with self.connection as connection:
            connection.execute("DELETE FROM silo_response_cache WHERE scope = ?", (scope,))

    # Shared native-server response storage; retain the existing table and Silo API.
    query_native_response = query_silo_response
    update_native_response = update_silo_response
    invalidate_native_responses = invalidate_silo_responses

    def patch_native_item(self, scope, item_id, fields):
        self.patch_native_items(scope, {str(item_id): fields})

    def patch_native_items(self, scope, updates):
        """Patch a batch in one pass over each saved catalog, retaining expiry."""
        updates = {str(key): value for key, value in updates.items()}
        if not updates:
            return
        placeholders = ",".join("?" for _ in updates)
        item_types = {fields.get("Type") for fields in updates.values()}
        catalog_params = []
        if item_types <= {"Movie", "Series", "Season", "Episode"}:
            catalog_where = " OR ".join("resource = ? OR resource LIKE ?" for _ in item_types)
            for item_type in sorted(item_types):
                catalog_params.extend((f"catalog:{item_type}", f"catalog:{item_type}:%"))
        else:
            catalog_where = "resource LIKE 'catalog:%'"
        children_where = " OR resource LIKE 'episodes:%'" if None in item_types or "Episode" in item_types else ""
        with self.connection as connection:
            rows = connection.execute(
                f"SELECT resource, payload FROM silo_response_cache WHERE scope = ? AND (resource IN ({placeholders}) OR {catalog_where}{children_where})",  # nosec B608  # placeholders and fixed clauses only
                (scope, *(f"item:{key}" for key in updates), *catalog_params),
            ).fetchall()
            for row in rows:
                try:
                    payload = json.loads(row["payload"])
                except (ValueError, TypeError):
                    continue
                records = payload if isinstance(payload, list) else payload.get("Items", [payload]) if isinstance(payload, dict) else []
                changed = False
                for record in records:
                    fields = updates.get(str(record.get("Id"))) if isinstance(record, dict) else None
                    if fields is not None:
                        for key, value in fields.items():
                            record[key] = {**(record.get(key) or {}), **value} if key == "UserData" and isinstance(value, dict) else value
                        changed = True
                if changed:
                    connection.execute("UPDATE silo_response_cache SET payload = ? WHERE scope = ? AND resource = ?", (json.dumps(payload), scope, row["resource"]))

    def delete_native_response(self, scope, resource, descendants=False):
        with self.connection as connection:
            if descendants:
                connection.execute("DELETE FROM silo_response_cache WHERE scope = ? AND (resource = ? OR substr(resource, 1, length(?) + 1) = ? || ':')", (scope, resource, resource, resource))
            else:
                connection.execute("DELETE FROM silo_response_cache WHERE scope = ? AND resource = ?", (scope, resource))
