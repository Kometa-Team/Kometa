import time
from datetime import datetime
from urllib.parse import quote, urlencode

import requests

from modules import util
from modules.util import Failed, LimitReached, ServiceError

logger = util.logger

max_attempts = 3
max_retry_after_seconds = 60


class MDBListLimitReached(LimitReached, ServiceError):
    """An expected MDBList quota failure, handled by both builders and rating callers."""


# --- REQUIRED MODULE ATTRIBUTES ---
builders = ["mdblist_list", "mdblist_list_details", "mdblist_watchlist", "mdblist_userlist", "mdblist_streaming"]
sort_names = [
    "rank",
    "score",
    "score_average",
    "released",
    "releasedigital",
    "imdbrating",
    "imdbvotes",
    "imdbpopular",
    "tmdbpopular",
    "rogerebert",
    "rtomatoes",
    "rtaudience",
    "metacritic",
    "myanimelist",
    "letterrating",
    "lettervotes",
    "last_air_date",
    "budget",
    "revenue",
    "runtime",
    "title",
    "sort_title",
    "random",
    "usort",
    "added",
]

list_sorts = [f"{s}.asc" for s in sort_names] + [f"{s}.desc" for s in sort_names]

base_url = "https://mdblist.com/lists/"
api_url = "https://api.mdblist.com/"

headers = {"User-Agent": "Kometa"}

streaming_countries = {
    "all": None,
    "allcountries": None,
    "us": "US",
    "enus": "US",
    "unitedstates": "US",
    "gb": "GB",
    "uk": "GB",
    "engb": "GB",
    "unitedkingdom": "GB",
    "ca": "CA",
    "enca": "CA",
    "canada": "CA",
    "au": "AU",
    "enau": "AU",
    "australia": "AU",
    "de": "DE",
    "dede": "DE",
    "germany": "DE",
}
# userlist -> (sync endpoint, timestamp field); the watchlist has its own endpoint.
userlists = {
    "watchlist": (None, None),
    "watched": ("watched", "last_watched_at"),
    "collection": ("collection", "collected_at"),
    "rated": ("ratings", "rated_at"),
    "dropped": ("dropped", "dropped_at"),
}
userlist_sorts = ["added", "released", "title", "rating"]
# Server-side watchlist sort for each userlist sort_by.
watchlist_sorts = {"added": ("added", "desc"), "released": ("released", "desc"), "title": ("title", "asc")}

streaming_periods = {"1": "daily", "1d": "daily", "daily": "daily", "7": "weekly", "7d": "weekly", "weekly": "weekly", "30": "monthly", "30d": "monthly", "monthly": "monthly"}
streaming_providers = {
    "all": None,
    "allproviders": None,
    "nfx": "nfx",
    "netflix": "nfx",
    "amp": "amp",
    "amazonprimevideo": "amp",
    "atp": "atp",
    "appletv": "atp",
    "dnp": "dnp",
    "disney": "dnp",
    "mxx": "mxx",
    "max": "mxx",
    "hlu": "hlu",
    "hulu": "hlu",
    "pct": "pct",
    "peacockpremium": "pct",
    "pcp": "pcp",
    "peacockpremiumplus": "pcp",
    "ppp": "ppp",
    "paramountpremium": "ppp",
    "ppe": "ppe",
    "paramountessential": "ppe",
    "cru": "cru",
    "crunchyroll": "cru",
    "fuv": "fuv",
    "fubotv": "fuv",
    "acp": "acp",
    "amc": "acp",
    "shd": "shd",
    "shudder": "shd",
    "stz": "stz",
    "starz": "stz",
    "epx": "epx",
    "mgm": "epx",
    "dpu": "dpu",
    "discovery": "dpu",
    "mbi": "mbi",
    "mubi": "mbi",
    "crc": "crc",
    "criterionchannel": "crc",
    "act": "act",
    "acorntv": "act",
    "bbo": "bbo",
    "britbox": "bbo",
    "knp": "knp",
    "kanopy": "knp",
    "rkc": "rkc",
    "therokuchannel": "rkc",
    "ptv": "ptv",
    "plutotv": "ptv",
    "tbv": "tbv",
    "tubi": "tbv",
    "plx": "plx",
    "plex": "plx",
    "vuf": "vuf",
    "fandangoathomefree": "vuf",
}
streaming_genres = {
    "all": None,
    "allgenres": None,
    "act": "act",
    "action": "act",
    "ani": "ani",
    "animation": "ani",
    "cmy": "cmy",
    "comedy": "cmy",
    "crm": "crm",
    "crime": "crm",
    "doc": "doc",
    "documentary": "doc",
    "drm": "drm",
    "drama": "drm",
    "fnt": "fnt",
    "fantasy": "fnt",
    "hst": "hst",
    "history": "hst",
    "hrr": "hrr",
    "horror": "hrr",
    "rma": "rma",
    "romance": "rma",
    "scf": "scf",
    "sciencefiction": "scf",
    "trl": "trl",
    "thriller": "trl",
}


def _unscored(value):
    """MDBList reports a score it doesn't have yet, typically for new or niche titles, as -1 (#3935).

    That is a missing value, not an invalid one: it must not mark the response invalid, which would stop it being cached and log a warning on every run.
    """
    if isinstance(value, bool):
        return False
    try:
        return float(value) == -1
    except (TypeError, ValueError, OverflowError):
        return False


class MDbObj:
    def __init__(self, data, batch=False):
        if not isinstance(data, dict):
            raise Failed(f"MDBList Error: Unexpected response format: {data}")
        self._data = data
        self._invalid_rating_values = []

        def _rating(source, value, maximum, is_int=True):
            if _unscored(value):
                return None
            parsed = util.check_num(value, is_int=is_int)
            if not util.is_missing_rating(value) and not util.is_valid_rating(value, maximum=maximum):
                self._invalid_rating_values.append((source, value))
            return parsed

        self.title = data.get("title")
        self.year = util.check_num(data.get("release_year") or data.get("year"))
        self.type = data.get("mediatype") or data.get("type")
        self.tmdbid = util.check_num(data.get("tmdbid") or data.get("tmdb_id") or data.get("id"))
        self.imdbid = data.get("imdbid") or data.get("imdb_id")

        released = data.get("released")
        try:
            self.released = datetime.strptime(released, "%Y-%m-%d") if isinstance(released, str) else None
        except ValueError:
            self.released = None
        released_digital = data.get("released_digital")
        try:
            self.released_digital = datetime.strptime(released_digital, "%Y-%m-%d") if isinstance(released_digital, str) else None
        except ValueError:
            self.released_digital = None

        # Batch responses can omit this field; only a single-item lookup can confirm a missing date.
        self.digital_release_checked = bool(data.get("digital_release_checked", not batch or self.released_digital is not None))

        self.traktid = util.check_num(data.get("traktid"))
        self.score = _rating("score", data.get("score"), 100)
        self.average = _rating("average", data.get("score_average"), 100)

        self.imdb_rating = None
        self.metacritic_rating = None
        self.metacriticuser_rating = None
        self.trakt_rating = None
        self.tomatoes_rating = None
        self.tomatoesaudience_rating = None
        self.tmdb_rating = None
        self.letterboxd_rating = None
        self.myanimelist_rating = None
        ratings_list = data.get("ratings", [])
        for rating in ratings_list if isinstance(ratings_list, list) else []:
            if not isinstance(rating, dict):
                continue
            if rating.get("source") == "imdb":
                self.imdb_rating = _rating("imdb", rating.get("value"), 10, is_int=False)
            elif rating.get("source") == "metacritic":
                self.metacritic_rating = _rating("metacritic", rating.get("value"), 100)
            elif rating.get("source") == "metacriticuser":
                self.metacriticuser_rating = _rating("metacriticuser", rating.get("value"), 10, is_int=False)
            elif rating.get("source") == "trakt":
                self.trakt_rating = _rating("trakt", rating.get("value"), 100)
            elif rating.get("source") == "tomatoes":
                self.tomatoes_rating = _rating("tomatoes", rating.get("value"), 100)
            elif rating.get("source") in ("tomatoesaudience", "popcorn"):
                self.tomatoesaudience_rating = _rating("tomatoesaudience", rating.get("value"), 100)
            elif rating.get("source") == "tmdb":
                self.tmdb_rating = _rating("tmdb", rating.get("value"), 100)
            elif rating.get("source") == "letterboxd":
                letterboxd_value = rating.get("value")
                if batch and util.is_valid_rating(letterboxd_value, maximum=10):
                    letterboxd_value = float(str(letterboxd_value)) / 2
                self.letterboxd_rating = _rating("letterboxd", letterboxd_value, 5, is_int=False)
            elif rating.get("source") == "myanimelist":
                self.myanimelist_rating = _rating("myanimelist", rating.get("value"), 10, is_int=False)
        self.content_rating = data.get("certification")
        self.commonsense = bool(data.get("commonsense"))
        self.age_rating = data.get("age_rating")
        if logger:
            identity = f"IMDb: {self.imdbid}" if self.imdbid else f"TMDb: {self.tmdbid}" if self.tmdbid else "ID unavailable"
            for source, value in self._invalid_rating_values:
                logger.warning(f"MDBList Warning: {self.title or 'Unknown title'} ({identity}): {source} rating value {value} is invalid; expected a finite value in the provider's supported range; response will not be cached")

    @property
    def ratings_valid(self):
        return not self._invalid_rating_values


class MDBList:
    def __init__(self, requests, cache):
        self.requests = requests
        self.cache = cache
        self.apikey = None
        self.expiration = 60
        self.limit = False
        self.supporter = False
        self.patron = False
        self.api_requests = 0
        self.api_request_count = 0
        self.supporter = False
        self.rating_id_limit = 10
        self._run_cache = {}

    def add_key(self, apikey, expiration):
        self.apikey = apikey
        logger.secret(self.apikey)
        self.expiration = expiration
        try:
            response, _ = self._request(f"{api_url}user")
            logger.trace(f"MDB response: {response}")

            self.supporter = response.get("is_supporter", False)
            logger.info(f"Supporter Key: {self.supporter}")

            self.patron = response.get("patron_status", False)
            self.api_requests = response.get("api_requests", 0)
            self.api_requests_count = response.get("api_requests_count", 0)

            logger.info(f"MDBList Connection Verified (Supporter: {self.supporter})")
            logger.info(f"Patron Status: {self.patron}")
            logger.info(f"Daily API Requests: {self.api_requests}")
            logger.info(f"API Requests Used Today: {self.api_requests_count}")

            # Skip get_item attempt below and force exception if API limit reached, otherwise may cause a startup stall
            if self.api_requests_count >= self.api_requests:
                raise LimitReached

            self.get_item(media_provider="imdb", media_type="movie", media_id="tt0080684", ignore_cache=True)
        except LimitReached:
            logger.info("MDBList API limit exhausted")
            self.limit = True
        except Failed as fe:
            logger.info(f"MDBList API connection failed: {fe}")
            self.apikey = None
            raise

    @property
    def has_key(self):
        return self.apikey is not None

    @staticmethod
    def _cache_key(media_provider, media_type, media_id):
        if media_provider == "imdb":
            return media_id
        if media_provider == "tmdb":
            return f"{'tm' if media_type == 'movie' else 'ts'}{media_id}"
        if media_provider == "tvdb":
            return f"{'tvm' if media_type == 'movie' else 'tvs'}{media_id}"
        raise Failed("MDBList Error: media_provider, media_type, media_id Required")

    @staticmethod
    def _response_id(data, media_provider):
        ids = data.get("ids") or {}
        aliases = {
            "imdb": ("imdbid", "imdb_id"),
            "tmdb": ("tmdbid", "tmdb_id"),
            "tvdb": ("tvdbid", "tvdb_id"),
        }
        for field in aliases[media_provider]:
            if data.get(field) is not None:
                return data[field]
        if ids.get(media_provider) is not None:
            return ids[media_provider]
        if media_provider == "tmdb" and data.get("id") is not None:
            return data["id"]
        return None

    def _request(self, url, params=None, json_data=None):
        final_params = {"apikey": self.apikey}
        if params:
            final_params.update(params)

        # Respect API Rate limits
        time.sleep(0.2 if self.supporter else 1.0)

        for attempt in range(1, max_attempts + 1):
            try:
                if json_data is not None:
                    separator = "&" if "?" in url else "?"
                    post_url = f"{url}{separator}{urlencode(final_params)}"
                    response = self.requests.post_once(post_url, json=json_data)
                else:
                    response = self.requests.get_once(url, params=final_params)
            except requests.exceptions.RequestException as e:
                if attempt == max_attempts:
                    raise Failed(f"MDBList Error: Request failed for {url}: {e}") from e
                logger.warning(f"MDBList Warning: Request failed for {url}: {e}; trying again")
                time.sleep(attempt * 2)
                continue
            if response.status_code != 429:
                break
            try:
                error = response.json().get("error", "")
            except (ValueError, AttributeError):
                error = ""
            daily = "daily" in str(error).lower()
            wait = None if daily else util.wait_for_retry_after_header.parse(response.headers.get("Retry-After"))
            if daily:
                self.limit = True
                raise MDBListLimitReached("MDBList Error: Daily API limit exceeded. Wait for the daily quota to reset or reduce API usage; check your MDBList account usage and plan limits.")
            if wait is not None and wait > max_retry_after_seconds:
                # Waiting that long would stall the run, so stop MDBList lookups for the rest of it
                self.limit = True
                raise MDBListLimitReached(f"MDBList Error: API rate limit reached (HTTP 429) with a Retry-After of {int(wait)} seconds.")
            if attempt == max_attempts:
                raise MDBListLimitReached("MDBList Error: API rate limit reached (HTTP 429). Wait before retrying and reduce request frequency.")
            wait = attempt * 2 if wait is None else wait
            logger.warning(f"MDBList Warning: Rate limited on {url}; waiting {wait} seconds")
            time.sleep(wait)

        if not 200 <= response.status_code < 300:
            raise Failed(f"MDBList Error: {response.status_code} - {response.text}")

        json_data = response.json()
        if isinstance(json_data, dict) and json_data.get("response") is False:
            if json_data.get("error") in ["API Limit Reached!", "API Rate Limit Reached!"]:
                self.limit = True
                raise LimitReached(f"MDBList Error: {json_data.get('error')}")
            raise Failed(f"MDBList Error: {json_data.get('error')}")

        return json_data, response.headers

    def get_item(self, media_provider=None, media_type=None, media_id=None, ignore_cache=False, require_digital=False):
        """Fetch a single item when a digital-date operation encounters incomplete cached data."""
        key = self._cache_key(media_provider, media_type, media_id)

        expired = None

        item_url = f"{api_url}{media_provider}/{media_type}/{media_id}/"

        if not ignore_cache and key in self._run_cache:
            cached = self._run_cache[key]
            if not require_digital or cached.digital_release_checked:
                return cached
        if self.cache and not ignore_cache:
            mdb_dict, expired = self.cache.query_mdb(key, self.expiration)
            if mdb_dict and expired is False:
                mdb = MDbObj(mdb_dict)
                if mdb.ratings_valid and (not require_digital or mdb.digital_release_checked):
                    self._run_cache[key] = mdb
                    return mdb
                expired = True
        logger.trace(f"ID: {key}")
        mdb_tuple = self._request(item_url, params={})
        mdb = MDbObj(mdb_tuple[0])
        if self.cache and not ignore_cache and mdb.ratings_valid:
            self.cache.update_mdb(expired, key, mdb, self.expiration)
        if not ignore_cache and mdb.ratings_valid:
            self._run_cache[key] = mdb
        return mdb

    def get_items(self, media_provider, media_type, media_ids, batch_size=100):
        """Return MDBList data for many provider IDs, fetching cache misses in bulk.

        LimitReached intentionally propagates after preserving completed batches in
        the run and persistent caches; callers stop further prefetch work when it does.
        """
        if media_provider not in ("imdb", "tmdb", "tvdb") or media_type not in ("movie", "show"):
            raise Failed("MDBList Error: media_provider and media_type Required")
        if batch_size < 1 or batch_size > 100:
            raise Failed(f"MDBList Error: batch_size must be between 1 and 100, not {batch_size}")

        unique_ids = list(dict.fromkeys(media_ids))
        results = {}
        pending = []
        expired_by_id = {}
        for media_id in unique_ids:
            key = self._cache_key(media_provider, media_type, media_id)
            if key in self._run_cache:
                results[media_id] = self._run_cache[key]
                continue
            expired = None
            if self.cache:
                mdb_dict, expired = self.cache.query_mdb(key, self.expiration)
                if mdb_dict and expired is False:
                    mdb = MDbObj(mdb_dict)
                    if mdb.ratings_valid:
                        self._run_cache[key] = mdb
                        results[media_id] = mdb
                        continue
                    expired = True
            pending.append(media_id)
            expired_by_id[media_id] = expired

        requested_ids = {str(media_id): media_id for media_id in pending}
        item_url = f"{api_url}{media_provider}/{media_type}/"
        for batch_start in range(0, len(pending), batch_size):
            batch = pending[batch_start : batch_start + batch_size]
            response, _ = self._request(item_url, json_data={"ids": batch})
            if not isinstance(response, list):
                raise Failed("MDBList Error: Batch response must be a list")
            for data in response:
                if not isinstance(data, dict):
                    logger.warning(f"MDBList Warning: Ignoring unexpected non-object entry in {media_provider} batch response: {data}")
                    continue
                response_id = self._response_id(data, media_provider)
                media_id = requested_ids.get(str(response_id))
                if media_id is None:
                    logger.warning(f"MDBList Warning: Ignoring unexpected {media_provider} ID in batch response: {response_id}")
                    continue
                mdb = MDbObj(data, batch=True)
                results[media_id] = mdb
                key = self._cache_key(media_provider, media_type, media_id)
                if mdb.ratings_valid:
                    self._run_cache[key] = mdb
                    if self.cache:
                        self.cache.update_mdb(expired_by_id[media_id], key, mdb, self.expiration)
        missing_ids = [media_id for media_id in pending if media_id not in results]
        if missing_ids and logger:
            sample = ", ".join(str(media_id) for media_id in missing_ids[:10])
            suffix = "..." if len(missing_ids) > 10 else ""
            logger.warning(f"MDBList Warning: Batch lookup returned no data for {len(missing_ids)} of {len(pending)} requested {media_provider} IDs: {sample}{suffix}")
        return results

    def cache_item_alias(self, media_provider, media_type, media_id, mdb):
        key = self._cache_key(media_provider, media_type, media_id)
        if not mdb.ratings_valid:
            return
        self._run_cache[key] = mdb
        if self.cache:
            _, expired = self.cache.query_mdb(key, self.expiration)
            self.cache.update_mdb(expired, key, mdb, self.expiration)

    def get_imdb(self, imdb_id, require_digital=False):
        return self.get_item(media_provider="imdb", media_type="movie", media_id=imdb_id, require_digital=require_digital)

    def get_series(self, tvdb_id, require_digital=False):
        return self.get_item(media_provider="tvdb", media_type="show", media_id=tvdb_id, require_digital=require_digital)

    def get_movie(self, tmdb_id, require_digital=False):
        return self.get_item(media_provider="tmdb", media_type="movie", media_id=tmdb_id, require_digital=require_digital)

    def sync_list(self, slug, ids, mode="sync", removal_types=None):
        """Update a user-owned static list using MDBList's list item API.

        ``slug`` is the exact list name or a numeric list id. MDBList resolves
        names to the user's numeric list id; write endpoints require the id and a payload
        containing ``tmdb`` identifiers grouped under movies and shows.
        ``removal_types`` optionally limits removals to the supplied media types.
        """
        if mode not in ("sync", "append"):
            raise Failed(f"MDBList Error: invalid sync mode: {mode}")
        lists, _ = self._request(f"{api_url}lists/user")
        lists = lists if isinstance(lists, list) else lists.get("lists", [])
        if isinstance(slug, bool) or not isinstance(slug, (str, int)):
            raise Failed(f"MDBList Error: invalid list name or id: {slug}")
        numeric_id = int(slug) if isinstance(slug, int) or (isinstance(slug, str) and slug.isdigit()) else None
        matches = [item for item in lists if isinstance(item, dict) and (str(item.get("id")) == str(numeric_id) if numeric_id is not None else item.get("name") == slug)]
        if len(matches) > 1:
            raise Failed(f"MDBList Error: Multiple lists named '{slug}' found")
        created_list = not matches
        if not matches:
            if numeric_id is not None:
                raise Failed(f"MDBList Error: list id {numeric_id} was not found among your lists")
            created, _ = self._request(f"{api_url}lists/user/add", json_data={"name": slug})
            if isinstance(created, dict):
                list_id = created.get("id") or (created.get("list") or {}).get("id")
            else:
                list_id = None
            if not list_id:
                lists, _ = self._request(f"{api_url}lists/user")
                lists = lists if isinstance(lists, list) else lists.get("lists", [])
                matches = [item for item in lists if isinstance(item, dict) and item.get("name") == slug]
                list_id = matches[0].get("id") if len(matches) == 1 else None
            if not list_id:
                raise Failed(f"MDBList Error: could not create list: {slug}")
            list_entry = created.get("list", created) if isinstance(created, dict) else {}
            if not isinstance(list_entry, dict):
                list_entry = {}
            if matches:
                list_entry = matches[0]
        else:
            list_entry = matches[0]
            list_id = list_entry.get("id")

        existing = []
        if mode == "sync":
            existing = self.get_tmdb_ids("mdblist_list", {"id": list_id}, is_movie=None)
        existing_ids = {(int(item_id), item_type) for item_id, item_type in existing}
        desired_ids = set()
        payload = {"movies": [], "shows": []}
        for item_id, item_type in ids:
            item = (int(item_id), item_type)
            if item in desired_ids:
                continue
            desired_ids.add(item)
            if mode == "sync" and item in existing_ids:
                continue
            key = "movies" if item_type == "tmdb" else "shows"
            payload[key].append({"tmdb": item[0]})
        payload = {key: value for key, value in payload.items() if value}

        def update_items(action, item_payload, processed, total):
            if not item_payload:
                return processed
            result, _ = self._request(f"{api_url}lists/{list_id}/items/{action}", json_data=item_payload)
            logger.trace(f"MDBList {action.capitalize()} Response: {result}")
            processed += sum(len(value) for value in item_payload.values())
            item_type = "movies" if "movies" in item_payload else "shows"
            action_name = "Added to" if action == "add" else "Removed from"
            logger.info(f"{action_name} MDBList ({item_type}): {processed}/{total}")
            return processed

        if mode == "sync":
            remove_payload = {"movies": [], "shows": []}
            for item_id, item_type in existing:
                if (int(item_id), item_type) not in desired_ids and (removal_types is None or item_type in removal_types):
                    key = "movies" if item_type == "tmdb" else "shows"
                    remove_payload[key].append({"tmdb": int(item_id)})
            remove_payload = {key: value for key, value in remove_payload.items() if value}
            if remove_payload:
                total = sum(len(value) for value in remove_payload.values())
                processed = 0
                for key, value in remove_payload.items():
                    for start in range(0, len(value), 100):
                        processed = update_items("remove", {key: value[start : start + 100]}, processed, total)
        if payload:
            total = sum(len(value) for value in payload.values())
            processed = 0
            for key, value in payload.items():
                for start in range(0, len(value), 100):
                    processed = update_items("add", {key: value[start : start + 100]}, processed, total)
        if not (list_entry.get("url") or ((list_entry.get("user_name") or list_entry.get("username")) and list_entry.get("slug"))):
            try:
                refreshed, _ = self._request(f"{api_url}lists/user")
                refreshed = refreshed if isinstance(refreshed, list) else refreshed.get("lists", [])
                list_entry = next((item for item in refreshed if isinstance(item, dict) and str(item.get("id")) == str(list_id)), list_entry)
            except Failed:
                pass
        list_url = list_entry.get("url")
        user_name = list_entry.get("user_name") or list_entry.get("username")
        if not list_url and user_name and list_entry.get("slug"):
            list_url = f"{base_url}{quote(str(user_name), safe='')}/{quote(str(list_entry['slug']), safe='')}"
        logger.info(f"MDBList list {slug} {'updated' if created_list or payload or (mode == 'sync' and remove_payload) else 'already up to date'} ({mode})")
        if list_url:
            logger.info(f"List: {list_url}")

    def validate_mdblist_lists(self, error_type, mdb_lists):
        valid_lists = []
        for mdb_dict in util.get_list(mdb_lists, split=False, return_none=False) or []:
            if not isinstance(mdb_dict, dict):
                mdb_dict = {"url": mdb_dict}

            url = str(mdb_dict.get("url", "")).strip("/")
            if not url.startswith(base_url.strip("/")):
                raise Failed(f"{error_type} Error: {url} must start with {base_url}")

            list_object = {"url": url, "limit": int(mdb_dict.get("limit", 0))}

            if "sort_by" in mdb_dict:
                sort_by = mdb_dict["sort_by"]
                list_object["sort_by"] = sort_by

            valid_lists.append(list_object)

        return valid_lists

    def get_user_lists(self, user, is_movie=None):
        """Return ``{list_url: list_name}`` for a user's lists: all of them for ``me``, otherwise only public ones.

        Lists holding only the other media type are skipped when ``is_movie`` is given.
        """
        user = str(user).strip()
        url = f"{api_url}lists/user" if user.lower() == "me" else f"{api_url}lists/user/{quote(user, safe='')}"
        response, _ = self._request(url)
        lists = response.get("lists") if isinstance(response, dict) else response
        if not isinstance(lists, list):
            raise Failed(f"MDBList Error: lists response for {user} must be a list")
        results = {}
        for entry in lists:
            if not isinstance(entry, dict) or not entry.get("slug") or not (entry.get("user_name") or entry.get("username")):
                continue
            if is_movie is not None and entry.get("mediatype") in ("movie", "show") and entry["mediatype"] != ("movie" if is_movie else "show"):
                continue
            list_url = f"{base_url}{quote(str(entry.get('user_name') or entry.get('username')), safe='')}/{quote(str(entry['slug']), safe='')}"
            results[list_url] = entry.get("name") or entry["slug"]
        return results

    def validate_mdblist_watchlist(self, error_type, watchlists):
        if watchlists is not True:
            raise Failed(f"{error_type} Error: mdblist_watchlist must be true")
        return True

    @staticmethod
    def validate_mdblist_userlist(error_type, data):
        valid = []
        for entry in util.get_list(data, split=False, return_none=False) or []:
            if not isinstance(entry, dict):
                entry = {"userlist": entry}
            entry = {str(key).lower(): value for key, value in entry.items()}
            invalid_attributes = set(entry) - {"userlist", "sort_by"}
            if invalid_attributes:
                raise Failed(f"{error_type} Error: mdblist_userlist has invalid attribute(s): {', '.join(sorted(invalid_attributes))}")
            userlist = str(entry.get("userlist") or "").lower()
            if userlist not in userlists:
                raise Failed(f"{error_type} Error: mdblist_userlist userlist must be one of: {', '.join(userlists)}")
            sort_by = str(entry.get("sort_by") or "added").lower()
            if sort_by not in userlist_sorts:
                raise Failed(f"{error_type} Error: mdblist_userlist sort_by must be one of: {', '.join(userlist_sorts)}")
            if sort_by == "rating" and userlist != "rated":
                raise Failed(f"{error_type} Error: mdblist_userlist sort_by: rating only works with userlist: rated")
            valid.append({"userlist": userlist, "sort_by": sort_by})
        if not valid:
            raise Failed(f"{error_type} Error: mdblist_userlist requires a userlist")
        return valid

    def _get_userlist(self, userlist, sort_by, is_movie):
        media_type = "movie" if is_movie else "show"
        id_type = "tmdb" if is_movie else "tmdb_show"
        endpoint, added_field = userlists[userlist]
        if endpoint == "dropped" and is_movie:
            raise Failed("MDBList Error: mdblist_userlist userlist: dropped only works with show libraries")

        items = []
        offset = 0
        while True:
            if endpoint is None:
                sort, order = watchlist_sorts[sort_by]
                response, headers = self._request(f"{api_url}watchlist/items/{media_type}", params={"limit": 1000, "offset": offset, "sort": sort, "order": order})
            else:
                response, headers = self._request(f"{api_url}sync/{endpoint}", params={"limit": 5000, "offset": offset})
            if not isinstance(response, dict):
                raise Failed(f"MDBList Error: {userlist} response must be an object")
            page = response.get(f"{media_type}s")
            if page is None and endpoint is None:
                page = response.get("items")
            page = page or []
            if not isinstance(page, list):
                raise Failed(f"MDBList Error: {userlist} response must contain a list of items")
            items.extend(item for item in page if isinstance(item, dict))
            pagination = response.get("pagination") or {}
            has_more = pagination.get("has_more", str(headers.get("X-Has-More", "false")).lower() == "true")
            if not page or not has_more:
                break
            offset += len(page)

        if endpoint is None:
            # The watchlist is sorted by MDBList and its items are flat.
            entries = [(item, item.get("id") or item.get("tmdb_id") or item.get("tmdbid") or (item.get("ids") or {}).get("tmdb")) for item in items]
        else:
            # Sync items wrap the media in a movie/show object and are sorted here.
            entries = [(item, ((item.get(media_type) or {}).get("ids") or {}).get("tmdb")) for item in items]
            entries.sort(key=lambda entry: entry[0].get(added_field) or "", reverse=True)
            if sort_by == "released":
                entries.sort(key=lambda entry: util.check_num((entry[0].get(media_type) or {}).get("year")) or 0, reverse=True)
            elif sort_by == "title":
                entries.sort(key=lambda entry: str((entry[0].get(media_type) or {}).get("title") or "").lower())
            elif sort_by == "rating":
                entries.sort(key=lambda entry: util.check_num(entry[0].get("rating")) or 0, reverse=True)

        results = []
        seen = set()
        for _, tmdb_id in entries:
            tmdb_id = util.check_num(tmdb_id)
            if tmdb_id and tmdb_id not in seen:
                seen.add(tmdb_id)
                results.append((tmdb_id, id_type))
        return results

    @staticmethod
    def validate_mdblist_streaming(error_type, data):
        if not isinstance(data, dict):
            raise Failed(f"{error_type} Error: mdblist_streaming must be a mapping")

        valid_attributes = {"country", "period", "provider", "genre"}
        invalid_attributes = set(data) - valid_attributes
        if invalid_attributes:
            attributes = ", ".join(sorted(invalid_attributes))
            raise Failed(f"{error_type} Error: mdblist_streaming has invalid attribute(s): {attributes}")

        def resolve(attribute, value, options):
            key = "".join(character for character in str(value).lower() if character.isalnum())
            if key not in options:
                raise Failed(f"{error_type} Error: mdblist_streaming {attribute} is invalid: {value}")
            return options[key]

        country = resolve("country", data.get("country", "US"), streaming_countries)
        period = resolve("period", data.get("period", "daily"), streaming_periods)

        streaming = {"period": period}
        if country:
            streaming["country"] = country
        for attribute, options in (("provider", streaming_providers), ("genre", streaming_genres)):
            if attribute in data:
                value = resolve(attribute, data[attribute], options)
                if value:
                    streaming[attribute] = value
        return streaming

    @staticmethod
    def _list_endpoints(data):
        """Return ``(items_url, meta_url, external_id, official_type)`` for a validated list dict."""
        list_id = data.get("id")
        if list_id:
            return f"{api_url}lists/{list_id}/items/", f"{api_url}lists/{list_id}", None, None
        list_path = data["url"].split("/lists/")[-1].strip("/")
        external_id = list_path.split("/external/")[-1] if "/external/" in list_path else None
        parts = list_path.split("/")
        if len(parts) == 3 and parts[0] == "official" and parts[1] in ("movies", "shows"):
            return f"{api_url}lists/official/{parts[2]}/items", f"{api_url}lists/official/{parts[2]}", None, "movie" if parts[1] == "movies" else "show"
        if external_id:
            return f"{api_url}external/lists/{external_id}/items/", f"{api_url}external/lists/{external_id}", external_id, None
        return f"{api_url}lists/{list_path}/items/", f"{api_url}lists/{list_path}", None, None

    def list_description(self, data):
        """Return the list's description, or None when it has none (external lists never do)."""
        _, meta_url, _, _ = self._list_endpoints(data)
        response, _ = self._request(meta_url)
        if isinstance(response, list):
            response = response[0] if response else {}
        description = response.get("description") if isinstance(response, dict) else None
        return (str(description).strip() or None) if description else None

    def get_tmdb_ids(self, method, data, is_movie=None, filters=None, is_episode=False):
        if method == "mdblist_watchlist":
            if is_movie is None:
                raise Failed("MDBList Error: mdblist_watchlist can only be used with movie or show libraries")
            media_type = "movie" if is_movie else "show"
            # A user's watchlist is exposed as the special `watchlist` list;
            # the media type is part of the list-items path.
            response, _ = self._request(f"{api_url}watchlist/items/{media_type}", params={"limit": 1000})
            items = response.get("movies" if is_movie else "shows", response.get("items", [])) if isinstance(response, dict) else response
            if not isinstance(items, list):
                raise Failed("MDBList Error: watchlist response must contain a list of items")
            results = []
            for item in items:
                if not isinstance(item, dict):
                    continue
                tmdb_id = util.check_num(item.get("id") or item.get("tmdb_id") or item.get("tmdbid") or (item.get("ids") or {}).get("tmdb"))
                if tmdb_id:
                    results.append((tmdb_id, "tmdb" if is_movie else "tmdb_show"))
            return results

        if method == "mdblist_userlist":
            if is_movie is None:
                raise Failed("MDBList Error: mdblist_userlist can only be used with movie or show libraries")
            return self._get_userlist(data["userlist"], data["sort_by"], is_movie)

        if method == "mdblist_streaming":
            if is_movie is None:
                raise Failed("MDBList Error: mdblist_streaming can only be used with movie or show libraries")

            media_type = "movie" if is_movie else "show"
            response, _ = self._request(f"{api_url}justwatch/streaming-charts/{media_type}", params=data)
            items = response.get("results", response.get("items", [])) if isinstance(response, dict) else response
            if not isinstance(items, list):
                raise Failed("MDBList Error: JustWatch streaming chart response must be a list")

            results = []
            for item in items:
                if not isinstance(item, dict):
                    continue
                ids = item.get("ids") or {}
                tmdb_id = util.check_num(item.get("tmdb_id") or item.get("tmdbid") or ids.get("tmdb") or item.get("id"))
                if tmdb_id:
                    results.append((tmdb_id, "tmdb" if is_movie else "tmdb_show"))
            return results

        items_url, meta_url, external_id, official_type = self._list_endpoints(data)

        sort, direction = data["sort_by"].split(".") if "sort_by" in data else (None, None)
        results = []
        offset = 0
        limit_config = data.get("limit", 0)
        has_more = True

        params: dict[str, int | str] = {
            "limit": 1000,
        }

        if official_type:
            params["mediatype"] = official_type
        elif not external_id and is_episode:
            items_url = f"{items_url}episode"
        elif not external_id and is_movie is not None:
            items_url = f"{items_url}movie" if is_movie else f"{items_url}show"
        else:
            params["unified"] = True

        # Fetch list total so progress percentage is accurate for lists over 1000 items.
        # X-Total-Items / X-Matched-Items headers return the per-page count, not the global total.
        total_count = 0
        try:
            meta_data, _ = self._request(meta_url)
            if isinstance(meta_data, list) and meta_data:
                meta_data = meta_data[0]
            if isinstance(meta_data, dict):
                total_count = int(meta_data.get("items", 0) or 0)
        except MDBListLimitReached:
            raise
        except Exception:  # nosec B110  # optional lookup, falls through
            pass

        items = []

        while has_more:
            params["offset"] = offset

            if sort and direction:
                params["sort"] = sort
                params["sortorder"] = direction

            items = []

            try:
                page_data, headers = self._request(items_url, params=params)
                has_more = headers.get("X-Has-More", "false").lower() == "true"

                items = []
                if isinstance(page_data, dict):
                    if is_episode:
                        items = page_data.get("episodes", [])
                    elif is_movie:
                        items = page_data.get("movies")
                    else:
                        items = page_data.get("shows")

                    if len(items) == 0 and "items" in page_data:  # type: ignore
                        items = page_data["items"]

                elif isinstance(page_data, list):
                    items = page_data
            except MDBListLimitReached:
                raise
            except Exception as e:
                raise Failed(f"MDBList Error: Could not fetch list items: {e}")

            for item in items:  # type: ignore
                if 0 < limit_config <= len(results):
                    return results

                if is_episode:
                    show_id = util.check_num(item.get("show_id"))
                    season_number = util.check_num(item.get("season_number"))
                    episode_number = util.check_num(item.get("episode_number"))
                    if show_id and season_number is not None and episode_number is not None:
                        results.append((f"{show_id}_{season_number}_{episode_number}", "tmdb_episode"))
                    continue

                m_type = (item.get("mediatype") or item.get("type") or "movie").lower()
                if m_type in ["season", "episode"]:
                    show_id = util.check_num(item.get("show_id"))
                    season_number = util.check_num(item.get("season_number"))
                    if show_id and season_number is not None:
                        if m_type == "season":
                            results.append((f"{show_id}_{season_number}", "tmdb_season"))
                        else:
                            episode_number = util.check_num(item.get("episode_number"))
                            if episode_number is not None:
                                results.append((f"{show_id}_{season_number}_{episode_number}", "tmdb_episode"))
                elif m_type in ["movie", "show"]:
                    tmdb_id = util.check_num(item.get("id") or item.get("tmdbid"))
                    if tmdb_id:
                        results.append((tmdb_id, "tmdb" if m_type == "movie" else "tmdb_show"))

            offset += len(items)  # type: ignore

            if total_count:
                percent = min(int((len(results) / total_count) * 100), 100)
                suffix = "..." if has_more else " - Complete"
                logger.info(f"Reading current MDBList items: {len(results)}/{total_count} ({percent}%){suffix}")
            else:
                suffix = "..." if has_more else ""
                logger.info(f"Reading current MDBList items: {len(results)} found{suffix}")

            if len(items) == 0:  # type: ignore
                break

        return results
