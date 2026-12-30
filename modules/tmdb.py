import re
import time

from requests.exceptions import ConnectionError as RequestsConnectionError
from requests.exceptions import ConnectTimeout, ReadTimeout, Timeout
from tenacity import RetryError, retry, retry_if_exception, stop_after_attempt, wait_fixed
from tmdbapis import Movie
from tmdbapis import NotFound as TMDbNotFound
from tmdbapis import TMDbAPIs, TMDbException
from tmdbapis.api4 import API4
from tmdbapis.objs.reload import Configuration

from modules import util
from modules.util import Failed, ServiceError

logger = util.logger


class NotFound(Failed):
    """Raised when a TMDb resource (e.g. a collection) is gone from TMDb (HTTP 4xx).

    Distinct from Failed so callers can downgrade noisy log lines / webhook
    failures for IDs the user did not control (e.g. collection IDs auto-discovered
    from the library by the franchise default that have since been deleted upstream
    — TMDb now only permits collections for true movie sequels).
    """

    def __init__(self, *args, from_cache=False):
        super().__init__(*args)
        self.from_cache = from_cache


class Unavailable(ServiceError):
    """Raised when transient TMDb failures exhaust their retry budget."""


class InvalidConfiguration(TMDbException):
    """TMDb returned incomplete or malformed language configuration."""


class KometaConfiguration(Configuration):
    """Validate configuration before tmdbapis normalizes missing fields away."""

    @retry(
        retry=retry_if_exception(lambda e: isinstance(e, InvalidConfiguration)),
        stop=stop_after_attempt(3),
        wait=wait_fixed(5),
        before_sleep=lambda state: logger.warning(f"TMDb returned incomplete or malformed language configuration (attempt {state.attempt_number}/3); retrying in 5 seconds."),
        reraise=True,
    )
    def _full_load(self, partial=None):
        try:
            data = super()._full_load(partial=partial)
        except (AttributeError, TypeError) as e:
            # tmdbapis now assembles configuration from several endpoints. A
            # malformed base response can fail within tmdbapis before it
            # reaches Kometa's validation below.
            raise InvalidConfiguration(f"TMDb returned a malformed configuration response: {e}; this is not a language setting error.") from e
        languages = data.get("languages") if isinstance(data, dict) else None
        translations = data.get("primary_translations") if isinstance(data, dict) else None
        valid_languages = (
            isinstance(languages, list)
            and bool(languages)
            and all(isinstance(entry, dict) and isinstance(entry.get("iso_639_1"), str) and re.fullmatch(r"[a-z]{2}", entry["iso_639_1"]) for entry in languages)
            and any(entry["iso_639_1"] == "en" for entry in languages)
        )
        valid_translations = isinstance(translations, list) and bool(translations) and all(isinstance(entry, str) and re.fullmatch(r"[a-z]{2}-[A-Z]{2}", entry) for entry in translations)
        if not valid_languages or not valid_translations:
            logger.trace(f"Rejected TMDb language configuration response: {data!r}")
            field = "languages" if not valid_languages else "primary_translations"
            raise InvalidConfiguration(f"TMDb returned incomplete or malformed {field} configuration after repeated requests. Try running Kometa again later; this is not a language setting error.")
        return data


class KometaTMDbAPIs(TMDbAPIs):
    """Defensively normalize response shapes before tmdbapis parses them.

    This overrides a private tmdbapis 1.2.30 method and must be reviewed when
    the pinned dependency version changes.
    """

    def configuration(self, reload=False):
        if reload or self._config is None:
            self._config = KometaConfiguration(self)
        return self._config

    def _parse(self, data=None, attrs=None, value_type="str", default_is_none=False, is_list=False, is_dict=False, extend=False, key=None):
        aggregate_key = "roles" if value_type == "agg_tv_cast" else "jobs" if value_type == "agg_tv_crew" else None
        if aggregate_key and isinstance(data, dict):
            entries = data.get(aggregate_key)
            valid_entries = [entry for entry in entries if isinstance(entry, dict)] if isinstance(entries, list) else []
            if not isinstance(entries, list) or len(valid_entries) != len(entries):
                data = {**data, aggregate_key: valid_entries}
        return super()._parse(data=data, attrs=attrs, value_type=value_type, default_is_none=default_is_none, is_list=is_list, is_dict=is_dict, extend=extend, key=key)  # pyright: ignore[reportAttributeAccessIssue]


int_builders = ["tmdb_airing_today", "tmdb_popular", "tmdb_top_rated", "tmdb_now_playing", "tmdb_on_the_air", "tmdb_trending_daily", "tmdb_trending_weekly", "tmdb_upcoming"]
info_builders = ["tmdb_actor", "tmdb_collection", "tmdb_crew", "tmdb_director", "tmdb_list", "tmdb_movie", "tmdb_producer", "tmdb_show", "tmdb_writer"]
details_builders = [f"{d}_details" for d in info_builders]
builders = ["tmdb_company", "tmdb_discover", "tmdb_keyword", "tmdb_network"] + int_builders + info_builders + details_builders
type_map = {
    "tmdb_actor": "Person",
    "tmdb_actor_details": "Person",
    "tmdb_crew": "Person",
    "tmdb_crew_details": "Person",
    "tmdb_collection": "Collection",
    "tmdb_collection_details": "Collection",
    "tmdb_company": "Company",
    "tmdb_director": "Person",
    "tmdb_director_details": "Person",
    "tmdb_keyword": "Keyword",
    "tmdb_list": "List",
    "tmdb_list_details": "List",
    "tmdb_movie": "Movie",
    "tmdb_movie_details": "Movie",
    "tmdb_network": "Network",
    "tmdb_person": "Person",
    "tmdb_producer": "Person",
    "tmdb_producer_details": "Person",
    "tmdb_show": "Show",
    "tmdb_show_details": "Show",
    "tmdb_writer": "Person",
    "tmdb_writer_details": "Person",
}
discover_movie_only = [
    "region",
    "with_cast",
    "with_crew",
    "with_people",
    "certification_country",
    "certification",
    "include_video",
    "year",
    "primary_release_year",
    "primary_release_date",
    "release_date",
    "with_release_type",
    "with_title_translation",
    "with_origin_country",
]
discover_tv_only = ["timezone", "screened_theatrically", "include_null_first_air_dates", "air_date", "first_air_date", "first_air_date_year", "with_networks", "with_status", "with_type", "with_name_translation"]
discover_strings = [
    "with_cast",
    "with_crew",
    "with_people",
    "with_companies",
    "without_companies",
    "with_networks",
    "with_genres",
    "without_genres",
    "with_release_type",
    "with_keywords",
    "without_keywords",
    "with_origin_country",
    "timezone",
    "with_watch_providers",
    "without_watch_providers",
    "with_overview_translation",
    "with_original_language",
    "with_watch_monetization_types",
    "with_title_translation",
    "with_name_translation",
]
discover_ints = ["vote_count", "with_runtime"]
modifiers = [".gte", ".lte"]
discover_years = ["primary_release_year", "year", "first_air_date_year"]
discover_booleans = ["include_adult", "include_video", "include_null_first_air_dates", "screened_theatrically"]
discover_dates = ["primary_release_date", "release_date", "air_date", "first_air_date"]
date_methods = [f"{f}{m}" for f in discover_dates for m in modifiers]
discover_numbers = ["vote_average"]
discover_special = ["region", "sort_by", "certification_country", "certification", "certification.lte", "certification.gte", "watch_region", "with_watch_monetization_types", "with_status", "limit", "with_type"]
# TMDb release types (1 Premiere, 2 Theatrical (limited), 3 Theatrical, 4 Digital, 5 Physical, 6 TV),
# in the order a movie certification is taken from: theatrical releases first, then the earliest release of a type.
# Later physical releases are often rated higher because of their bonus material.
certification_release_types = [3, 2, 1, 4, 5, 6]
discover_all = discover_special + discover_strings + discover_years + discover_booleans + date_methods + [f"{f}{m}" for f in discover_ints for m in modifiers] + [f"{f}{m}" for f in discover_numbers for m in modifiers]
discover_monetization_types = ["flatrate", "free", "ads", "rent", "buy"]
discover_types = {"Documentary": "documentary", "News": "news", "Miniseries": "miniseries", "Reality": "reality", "Scripted": "scripted", "Talk Show": "talk_show", "Video": "video"}
discover_status = {"Returning Series": "returning", "Planned": "planned", "In Production": "production", "Ended": "ended", "Canceled": "canceled", "Pilot": "pilot"}
transient_http_status_codes = {408, 429}
transient_tmdb_status_codes = {9, 24, 25, 43, 46}


class TMDbCountry:
    def __init__(self, data):
        self.iso_3166_1 = data.split(":")[0] if isinstance(data, str) else data.iso_3166_1
        self.name = data.split(":")[1] if isinstance(data, str) else data.name

    def __repr__(self):
        return f"{self.iso_3166_1}:{self.name}"


class TMDbSeason:
    def __init__(self, data):
        self.season_number = int(data.split("%:%")[0]) if isinstance(data, str) else data.season_number
        self.name = data.split("%:%")[1] if isinstance(data, str) else data.name
        self.average = float(data.split("%:%")[2]) if isinstance(data, str) else data.vote_average

    def __repr__(self):
        return f"{self.season_number}%:%{self.name}%:%{self.average}"


def _certification_order(release):
    rank = certification_release_types.index(release.type) if release.type in certification_release_types else len(certification_release_types)
    return rank, release.release_date is None, str(release.release_date or "")


def _is_transient_tmdb_exception(exception):
    current = exception
    seen = set()
    while current is not None and id(current) not in seen:
        seen.add(id(current))
        if isinstance(current, (RequestsConnectionError, ConnectTimeout, ReadTimeout, Timeout)):
            return True
        message = str(current)
        response = getattr(current, "response", None)
        response_status = getattr(response, "status_code", None)
        exception_status = getattr(current, "status_code", None)
        structured_statuses = []
        for status in (response_status, exception_status):
            if status is None:
                continue
            try:
                structured_statuses.append(int(status))
            except (TypeError, ValueError):
                pass
        if structured_statuses:
            statuses = structured_statuses
        else:
            http_match = re.search(r"\((\d{3})\s+\[", message)
            tmdb_match = re.search(r"['\"]?status_code['\"]?\s*:\s*(\d+)\b", message)
            statuses = [int(match.group(1)) for match in (http_match, tmdb_match) if match]
        if any(status in transient_http_status_codes or status >= 500 or status in transient_tmdb_status_codes for status in statuses):
            return True
        if any(pattern in message for pattern in ("Connection reset by peer", "Connection aborted", "Failed to Connect", "Read timed out", "timed out")):
            return True
        current = getattr(current, "__cause__", None) or getattr(current, "__context__", None)
    return False


def _log_tmdb_exception(tmdb_id, exception):
    if not _is_transient_tmdb_exception(exception):
        logger.stacktrace()


def _tmdb_retry_warning(retry_state):
    exception = retry_state.outcome.exception()
    logger.warning(f"TMDb Warning: transient service error in {retry_state.fn.__name__}; retrying after attempt {retry_state.attempt_number}: {exception}")


def _tmdb_retry_exhausted(retry_state):
    exception = retry_state.outcome.exception()
    raise Unavailable(f"TMDb Error: Service unavailable after {retry_state.attempt_number} attempts: {exception}") from exception


TMDB_RETRY = retry(
    stop=stop_after_attempt(6),
    wait=wait_fixed(10),
    retry=retry_if_exception(_is_transient_tmdb_exception),
    before_sleep=_tmdb_retry_warning,
    retry_error_callback=_tmdb_retry_exhausted,
)


class TMDBObj:
    def __init__(self, tmdb, tmdb_id, ignore_cache=False):
        self._tmdb = tmdb
        self.tmdb_id = tmdb_id
        self.ignore_cache = ignore_cache

    def _load(self, data):
        self.title = data["title"] if isinstance(data, dict) else data.title
        self.tagline = data["tagline"] if isinstance(data, dict) else data.tagline
        self.overview = data["overview"] if isinstance(data, dict) else data.overview
        self.imdb_id = data["imdb_id"] if isinstance(data, dict) else data.imdb_id
        self.poster_url = data["poster_url"] if isinstance(data, dict) else data.poster_url
        self.backdrop_url = data["backdrop_url"] if isinstance(data, dict) else data.backdrop_url
        self.logos = [] if isinstance(data, dict) else data.logos
        self.vote_count = data["vote_count"] if isinstance(data, dict) else data.vote_count
        self.vote_average = data["vote_average"] if isinstance(data, dict) else data.vote_average
        self.language_iso = data["language_iso"] if isinstance(data, dict) else data.original_language.iso_639_1 if data.original_language else None
        self.language_name = data["language_name"] if isinstance(data, dict) else data.original_language.english_name if data.original_language else None
        self.genres = [g for g in data["genres"].split("|") if g] if isinstance(data, dict) else [g.name for g in data.genres if g]
        self.keywords = [k for k in data["keywords"].split("|") if k] if isinstance(data, dict) else [k.name for k in data.keywords if k]


class TMDbMovie(TMDBObj):
    def __init__(self, tmdb, tmdb_id, ignore_cache=False):
        super().__init__(tmdb, tmdb_id, ignore_cache=ignore_cache)
        expired = None
        data = None
        if self._tmdb.cache and not ignore_cache:
            data, expired = self._tmdb.cache.query_tmdb_movie(tmdb_id, self._tmdb.language, self._tmdb.expiration)
        if expired or not data:
            data = self.load_movie()
        self._load_data(data)

        if self._tmdb.cache and not ignore_cache:
            self._tmdb.cache.update_tmdb_movie(expired, self, self._tmdb.language, self._tmdb.expiration)

    @TMDB_RETRY
    def _load_data(self, data):
        try:
            super()._load(data)
            self.original_title = data["original_title"] if isinstance(data, dict) else data.original_title
            self.release_date = data["release_date"] if isinstance(data, dict) else data.release_date
            self.studio = data["studio"] if isinstance(data, dict) else data.companies[0].name if data.companies else None
            self.collection_id = data["collection_id"] if isinstance(data, dict) else data.collection.id if data.collection else None
            self.collection_name = data["collection_name"] if isinstance(data, dict) else data.collection.name if data.collection else None
            self.collection_id_from_cache = isinstance(data, dict) and self.collection_id is not None
            # tvdb_id is only meaningful for shows; set None here so the attribute
            # exists on the class and pyright doesn't flag it in convert_from().
            self.tvdb_id: None = None
        except TMDbException as e:
            _log_tmdb_exception(self.tmdb_id, e)
            raise
        except Failed:
            raise
        except Exception as e:
            logger.stacktrace()
            raise Failed(f"TMDb Error: Failed to parse Movie with TMDb ID {self.tmdb_id}: {e}") from e

    @TMDB_RETRY
    def load_movie(self):
        try:
            return self._tmdb.TMDb.movie(self.tmdb_id, partial="external_ids,keywords,images")
        except TMDbNotFound:
            raise NotFound(f"TMDb Error: No Movie found for TMDb ID: {self.tmdb_id}")
        except TMDbException as e:
            _log_tmdb_exception(self.tmdb_id, e)
            raise TMDbException(f"TMDb Error: Unexpected Error with TMDb ID: {self.tmdb_id}: {e}")


class TMDbShow(TMDBObj):
    def __init__(self, tmdb, tmdb_id, ignore_cache=False):
        super().__init__(tmdb, tmdb_id, ignore_cache=ignore_cache)
        expired = None
        data = None
        if self._tmdb.cache and not ignore_cache:
            data, expired = self._tmdb.cache.query_tmdb_show(tmdb_id, self._tmdb.language, self._tmdb.expiration)
        if expired or not data:
            data = self.load_show()
        self._load_data(data)

        if self._tmdb.cache and not ignore_cache:
            self._tmdb.cache.update_tmdb_show(expired, self, self._tmdb.language, self._tmdb.expiration)

    @TMDB_RETRY
    def _load_data(self, data):
        try:
            super()._load(data)
            self.original_title = data["original_title"] if isinstance(data, dict) else data.original_name
            self.first_air_date = data["first_air_date"] if isinstance(data, dict) else data.first_air_date
            self.last_air_date = data["last_air_date"] if isinstance(data, dict) else data.last_air_date
            self.status = data["status"] if isinstance(data, dict) else data.status
            self.type = data["type"] if isinstance(data, dict) else data.type
            self.studio = data["studio"] if isinstance(data, dict) else data.networks[0].name if data.networks else None
            self.tvdb_id = data["tvdb_id"] if isinstance(data, dict) else data.tvdb_id
            loop = data.origin_countries if not isinstance(data, dict) else data["countries"].split("|") if data["countries"] else []  # noqa
            self.countries = [TMDbCountry(c) for c in loop]
            loop = data.seasons if not isinstance(data, dict) else data["seasons"].split("%|%") if data["seasons"] else []  # noqa
            self.seasons = []
            for season in loop:
                try:
                    self.seasons.append(TMDbSeason(season))
                except TMDbNotFound as e:
                    raise Failed(f"TMDb Error: Season {season.season_number} not found (404) for {self.title} (TMDb ID: {self.tmdb_id}); unable to load show metadata") from e
        except TMDbException as e:
            _log_tmdb_exception(self.tmdb_id, e)
            raise
        except Failed:
            raise
        except Exception as e:
            logger.stacktrace()
            raise Failed(f"TMDb Error: Failed to parse Show with TMDb ID {self.tmdb_id}: {e}") from e

    @TMDB_RETRY
    def load_show(self):
        try:
            return self._tmdb.TMDb.tv_show(self.tmdb_id, partial="external_ids,keywords,images")
        except TMDbNotFound:
            raise NotFound(f"TMDb Error: No Show found for TMDb ID: {self.tmdb_id}")
        except TMDbException as e:
            _log_tmdb_exception(self.tmdb_id, e)
            raise TMDbException(f"TMDb Error: Unexpected Error with TMDb ID: {self.tmdb_id}: {e}")


class TMDbEpisode:
    def __init__(self, tmdb, tmdb_id, season_number, episode_number, ignore_cache=False, data=None, expired=None):
        self._tmdb = tmdb
        self.tmdb_id = tmdb_id
        self.season_number = season_number
        self.episode_number = episode_number
        self.ignore_cache = ignore_cache
        if data is None and self._tmdb.cache and not ignore_cache:
            data, expired = self._tmdb.cache.query_tmdb_episode(self.tmdb_id, self.season_number, self.episode_number, self._tmdb.language, self._tmdb.expiration)
        if expired or not data:
            data = self.load_episode()
        self._load_data(data)

        if self._tmdb.cache and not ignore_cache:
            self._tmdb.cache.update_tmdb_episode(expired, self, self._tmdb.language, self._tmdb.expiration)

    @TMDB_RETRY
    def _load_data(self, data):
        try:
            self.episode_id = data["episode_id"] if isinstance(data, dict) else data.id
            self.title = data["title"] if isinstance(data, dict) else data.title
            self.air_date = data["air_date"] if isinstance(data, dict) else data.air_date
            self.overview = data["overview"] if isinstance(data, dict) else data.overview
            self.still_url = data["still_url"] if isinstance(data, dict) else data.still_url
            self.vote_count = data["vote_count"] if isinstance(data, dict) else data.vote_count
            self.vote_average = data["vote_average"] if isinstance(data, dict) else data.vote_average
            self.imdb_id = data["imdb_id"] if isinstance(data, dict) else data.imdb_id
            self.tvdb_id = data["tvdb_id"] if isinstance(data, dict) else data.tvdb_id
        except TMDbException as e:
            _log_tmdb_exception(self.tmdb_id, e)
            raise
        except Failed:
            raise
        except Exception as e:
            logger.stacktrace()
            raise Failed(f"TMDb Error: Failed to parse Episode with TMDb ID {self.tmdb_id} Season {self.season_number} Episode {self.episode_number}: {e}") from e

    @TMDB_RETRY
    def load_episode(self):
        try:
            return self._tmdb.TMDb.tv_episode(self.tmdb_id, self.season_number, self.episode_number)
        except TMDbNotFound as e:
            raise Failed(f"TMDb Error: No Episode found for TMDb ID {self.tmdb_id} Season {self.season_number} Episode {self.episode_number}: {e}")
        except TMDbException as e:
            _log_tmdb_exception(self.tmdb_id, e)
            raise TMDbException(f"TMDb Error: Unexpected Error with TMDb ID: {self.tmdb_id}: {e}")


class TMDb:
    def __init__(self, config, params):
        self.config = config
        self.requests = self.config.Requests
        self.cache = self.config.Cache
        self.apikey = params["apikey"]
        self.language = params["language"]
        self.region = None
        self.expiration = params["expiration"]
        self._episode_id_maps = {}
        self._complete_episode_id_maps = set()
        self.loaded_lists = {}
        logger.secret(self.apikey)
        try:
            self.TMDb = KometaTMDbAPIs(self.apikey, language=self.language, session=self.requests.session)
        except TMDbException as e:
            raise Failed(f"TMDb Error: {e}")
        self.iso_3166_1 = {iso: i.name for iso, i in self.TMDb._iso_3166_1.items()}  # noqa

    def _export_api(self):
        """Authorize list writes only when a TMDb list export is requested."""
        settings = self.config.data.get("tmdb", {})
        authorization = settings.get("authorization") or {}
        if authorization.get("access_token") and authorization.get("account_id"):
            logger.secret(authorization["access_token"])
            return API4(authorization["access_token"], session=self.requests.session, validate=False), authorization["account_id"]

        if self.config.read_only:
            raise Failed("TMDb Error: list_export requires writable config.yml to save user authorization")
        read_token = settings.get("access_token")
        if not read_token:
            raise Failed("TMDb Error: list_export requires tmdb.access_token in config.yml. Copy the API Read Access Token from https://www.themoviedb.org/settings/api into the tmdb block, then rerun Kometa")
        logger.secret(read_token)
        try:
            api = API4(read_token, session=self.requests.session, validate=False)
            request_token = api.auth_create_request_token()["request_token"]
            approval_url = f"https://www.themoviedb.org/auth/access?request_token={request_token}"
            logger.info(f"Approve TMDb list access at: {approval_url}")
            logger.info("Waiting for TMDb approval (up to 5 minutes)...")
            for attempt in range(60):
                try:
                    result = api.auth_create_access_token(request_token)
                    break
                except TMDbException as e:
                    if not any(code in str(e) for code in ("(41)", "'status_code': 41", '"status_code": 41')):
                        raise
                    if attempt == 59:
                        raise Failed("TMDb Error: approval timed out. Rerun Kometa and approve access at the new link")
                    time.sleep(5)
        except TMDbException as e:
            raise Failed(f"TMDb Error: list authorization failed: {e}")
        account_id = result["account_id"]
        access_token = result["access_token"]
        logger.secret(access_token)
        yaml = self.requests.file_yaml(self.config.config_path)
        if not isinstance(yaml.data.get("tmdb"), dict):
            yaml.data["tmdb"] = {}
        yaml.data["tmdb"]["access_token"] = read_token
        yaml.data["tmdb"]["authorization"] = {"access_token": access_token, "account_id": account_id}
        yaml.save()
        settings["access_token"] = read_token
        settings["authorization"] = {"access_token": access_token, "account_id": account_id}
        logger.info(f"Saved TMDb list authorization to {self.config.config_path}")
        return api, account_id

    @staticmethod
    def _export_pages(fetch):
        page = 1
        while True:
            response = fetch(page)
            yield from response.get("results", [])
            if page >= response.get("total_pages", 1):
                break
            page += 1

    def sync_list(self, name, ids, mode="sync"):
        try:
            api, account_id = self._export_api()
            lists = list(self._export_pages(lambda page: api.account_get_lists(account_id, page=page)))
            matches = [entry for entry in lists if str(entry["id"]) == str(name)] if str(name).isdigit() else [entry for entry in lists if entry["name"] == str(name)]
            if len(matches) > 1:
                raise Failed(f"TMDb Error: multiple lists named {name}; use a numeric list ID")
            if matches:
                list_id = matches[0]["id"]
                list_name = matches[0]["name"]
            elif str(name).isdigit():
                raise Failed(f"TMDb Error: list ID {name} does not belong to the authorized account")
            else:
                created = api.list_create_list(str(name), self.language.split("-")[0], public=False)
                list_id = created["id"]
                list_name = str(name)
            current = {(entry["media_type"], int(entry["id"])) for entry in self._export_pages(lambda page: api.list_get_list(list_id, page=page)) if entry.get("media_type") in ("movie", "tv")}
            desired = {("movie" if kind == "tmdb" else "tv", int(item_id)) for item_id, kind in ids if kind in ("tmdb", "tmdb_show")}
            removed = sorted(current - desired) if mode == "sync" else []
            added = sorted(desired - current)
            for action, entries in ((api.list_remove_items, removed), (api.list_add_items, added)):
                for start in range(0, len(entries), 100):
                    batch = [{"media_type": kind, "media_id": item_id} for kind, item_id in entries[start : start + 100]]
                    result = action(list_id, batch)
                    if any(not item.get("success", False) for item in result.get("results", [])):
                        raise Failed(f"TMDb Error: some items in list {list_name} could not be updated")
            logger.info(f"TMDb list {list_name} {'updated' if added or removed else 'already up to date'} ({mode})")
            logger.info(f"List: https://www.themoviedb.org/list/{list_id}")
        except TMDbException as e:
            raise Failed(f"TMDb Error: list export failed: {e}")

    def convert_from(self, tmdb_id, convert_to, is_movie):
        item = self.get_movie(tmdb_id) if is_movie else self.get_show(tmdb_id)
        check_id = item.tvdb_id if convert_to == "tvdb_id" and not is_movie else item.imdb_id
        if not check_id:
            raise Failed(f"TMDb Error: No {convert_to.upper().replace('B_', 'b ')} found for TMDb ID {tmdb_id}")
        return check_id

    @TMDB_RETRY
    def convert_tvdb_to(self, tvdb_id):
        try:
            results = self.TMDb.find_by_id(tvdb_id=tvdb_id)
            if results.tv_results:
                return results.tv_results[0].id
        except TMDbNotFound:
            pass
        raise Failed(f"TMDb Error: No TMDb ID found for TVDb ID {tvdb_id}")

    @TMDB_RETRY
    def convert_imdb_to(self, imdb_id):
        try:
            results = self.TMDb.find_by_id(imdb_id=imdb_id)
            if results.movie_results:
                return results.movie_results[0].id, "movie"
            elif results.tv_results:
                return results.tv_results[0].id, "show"
            elif results.tv_episode_results:
                item = results.tv_episode_results[0]
                return f"{item.tv_id}_{item.season_number}_{item.episode_number}", "episode"
        except TMDbNotFound:
            pass
        raise Failed(f"TMDb Error: No TMDb ID found for IMDb ID {imdb_id}")

    def get_movie_show_or_collection(self, tmdb_id, is_movie):
        if is_movie:
            try:
                return self.get_collection(tmdb_id)
            except Failed:
                try:
                    return self.get_movie(tmdb_id)
                except Failed:
                    raise Failed(f"TMDb Error: No Movie or Collection found for TMDb ID {tmdb_id}")
        else:
            return self.get_show(tmdb_id)

    def get_movie(self, tmdb_id, ignore_cache=False):
        return TMDbMovie(self, tmdb_id, ignore_cache=ignore_cache)

    @TMDB_RETRY
    def get_movie_release_dates(self, tmdb_id):
        try:
            return self.TMDb.movie(tmdb_id, partial="release_dates").release_dates
        except TMDbNotFound as e:
            raise Failed(f"TMDb Error: No Movie found for TMDb ID {tmdb_id}: {e}")
        except TMDbException as e:
            _log_tmdb_exception(tmdb_id, e)
            raise TMDbException(f"TMDb Error: Unexpected Error with TMDb ID: {tmdb_id}: {e}")

    @TMDB_RETRY
    def get_show_content_ratings(self, tmdb_id):
        """Returns the show's content ratings as ``(country, rating)`` pairs in TMDb's order.

        A show can have several ratings for one country, which ``TVShow.content_ratings`` would collapse to the last one."""
        try:
            # tmdbapis has no public call that keeps every rating, so this uses its raw API wrapper (tmdbapis 1.3).
            return [(r.get("iso_3166_1"), r.get("rating")) for r in self.TMDb._api.tv_get_content_ratings(tmdb_id).get("results", [])]
        except TMDbNotFound as e:
            raise Failed(f"TMDb Error: No Show found for TMDb ID {tmdb_id}: {e}")
        except TMDbException as e:
            _log_tmdb_exception(tmdb_id, e)
            raise TMDbException(f"TMDb Error: Unexpected Error with TMDb ID: {tmdb_id}: {e}")

    def _load_certification(self, tmdb_id, is_movie, region):
        if is_movie:
            certified = [r for r in self.get_movie_release_dates(tmdb_id).get(region, []) if r.certification and r.certification.strip()]
            certified.sort(key=_certification_order)
            return certified[0].certification.strip() if certified else None
        # TMDb can list several ratings for one country without saying what each is for. The first is the one added first.
        return next((rating.strip() for country, rating in self.get_show_content_ratings(tmdb_id) if country == region and rating and rating.strip()), None)

    def get_content_rating(self, tmdb_id, is_movie):
        """Return the certification for ``region`` (US if not set) as Plex stores it, or ``None``.

        Plex stores US ratings as is (``PG-13``) and other countries with a country prefix (``de/12``).
        Results, including "no certification", are cached for the TMDb cache expiration.
        If TMDb is unavailable, an expired cached certification is used until it can be reloaded."""
        region = self.region or "US"
        certification, expired = self.cache.query_tmdb_content_rating(tmdb_id, is_movie, region, self.expiration) if self.cache else (None, None)
        if certification is None or expired:
            try:
                loaded = self._load_certification(tmdb_id, is_movie, region)
            except ServiceError:
                if certification is None:
                    raise
            else:
                certification = loaded
                if self.cache:
                    self.cache.update_tmdb_content_rating(expired, tmdb_id, is_movie, region, certification, self.expiration)
        if not certification:
            return None
        return certification if region == "US" else f"{region.lower()}/{certification}"

    def get_show(self, tmdb_id, ignore_cache=False):
        return TMDbShow(self, tmdb_id, ignore_cache=ignore_cache)

    @TMDB_RETRY
    def get_season(self, tmdb_id, season_number, partial=None):
        try:
            return self.TMDb.tv_season(tmdb_id, season_number, partial=partial)
        except TMDbNotFound as e:
            raise Failed(f"TMDb Error: No Season found for TMDb ID {tmdb_id} Season {season_number}: {e}")

    def get_episode(self, tmdb_id, season_number, episode_number, ignore_cache=False):
        return TMDbEpisode(self, tmdb_id, season_number, episode_number, ignore_cache=ignore_cache)

    def get_episode_by_id(self, tmdb_id, episode_id):
        cache_key = (int(tmdb_id), self.language)
        episode_map = self._episode_id_maps.setdefault(cache_key, {})
        episode_id = int(episode_id)
        if self.cache:
            data, expired = self.cache.query_tmdb_episode_by_id(episode_id, self.language, self.expiration)
            if data and not expired and int(data["tmdb_id"]) == int(tmdb_id):
                episode = TMDbEpisode(self, data["tmdb_id"], data["season_number"], data["episode_number"], data=data, expired=expired)
                episode_map[episode_id] = episode
                return episode
            episode_map = {}
            self._episode_id_maps[cache_key] = episode_map
        elif episode_id in episode_map:
            return episode_map[episode_id]
        if self.cache or cache_key not in self._complete_episode_id_maps:
            try:
                show = self.get_show(tmdb_id)
            except (TMDbException, RetryError) as e:
                raise Failed(f"TMDb Error: Failed to build Episode ID map for TMDb ID {tmdb_id}: {e}") from e
            for season in show.seasons:
                try:
                    tmdb_season = self.get_season(tmdb_id, season.season_number)
                except Failed:
                    continue
                except (TMDbException, RetryError) as e:
                    raise Failed(f"TMDb Error: Failed to build Episode ID map for TMDb ID {tmdb_id} Season {season.season_number}: {e}") from e
                for episode in tmdb_season.episodes:
                    cached_episode = TMDbEpisode(self, tmdb_id, episode.season_number, episode.episode_number, data=episode)
                    episode_map[cached_episode.episode_id] = cached_episode
            self._complete_episode_id_maps.add(cache_key)
        if episode_id not in episode_map:
            raise Failed(f"TMDb Error: No Episode found for TMDb Episode ID {episode_id}")
        return episode_map[episode_id]

    @TMDB_RETRY
    def get_collection(self, tmdb_id, partial=None):
        try:
            return self.TMDb.collection(tmdb_id, partial=partial)
        except TMDbNotFound as e:
            raise NotFound(f"TMDb Error: No Collection found for TMDb ID {tmdb_id}: {e}")

    @TMDB_RETRY
    def get_person(self, tmdb_id, partial=None):
        try:
            return self.TMDb.person(tmdb_id, partial=partial)
        except TMDbNotFound as e:
            raise Failed(f"TMDb Error: No Person found for TMDb ID {tmdb_id}: {e}")

    @TMDB_RETRY
    def _company(self, tmdb_id, partial=None):
        try:
            return self.TMDb.company(tmdb_id, partial=partial)
        except TMDbNotFound as e:
            raise Failed(f"TMDb Error: No Company found for TMDb ID {tmdb_id}: {e}")

    @TMDB_RETRY
    def _network(self, tmdb_id, partial=None):
        try:
            return self.TMDb.network(tmdb_id, partial=partial)
        except TMDbNotFound as e:
            raise Failed(f"TMDb Error: No Network found for TMDb ID {tmdb_id}: {e}")

    @TMDB_RETRY
    def _keyword(self, tmdb_id):
        try:
            return self.TMDb.keyword(tmdb_id)
        except TMDbNotFound as e:
            raise Failed(f"TMDb Error: No Keyword found for TMDb ID {tmdb_id}: {e}")

    @TMDB_RETRY
    def get_list(self, tmdb_id):
        try:
            return self.TMDb.list(tmdb_id)
        except TMDbNotFound as e:
            raise Failed(f"TMDb Error: No List found for TMDb ID {tmdb_id}: {e}")

    def _get_list_ids(self, tmdb_id):
        """Return a list's name and ids. A complete list is reused until ``ConfigFile.forget_lists`` replaces ``loaded_lists``."""
        loaded_lists = self.loaded_lists
        if tmdb_id not in loaded_lists:
            results = self.get_list(tmdb_id)
            name, total = results.name, results.total_results
            ids = tuple((i.id, "tmdb" if isinstance(i, Movie) else "tmdb_show") for i in results.get_results())
            # A page without entries makes tmdbapis return page 1 again, so only distinct ids show that nothing is missing.
            if not ids or not len(set(ids)) == total == results.total_results:
                return name, list(ids)
            loaded_lists[tmdb_id] = (name, ids)
        name, ids = loaded_lists[tmdb_id]
        return name, list(ids)

    @TMDB_RETRY
    def get_popular_people(self, limit):
        return {str(p.id): p.name for p in self.TMDb.popular_people().get_results(limit)}

    @TMDB_RETRY
    def search_people(self, name):
        try:
            return self.TMDb.people_search(name)
        except TMDbNotFound:
            raise Failed(f"TMDb Error: Actor {name} Not Found")

    def validate_tmdb_ids(self, tmdb_ids, tmdb_method, cached_collection_ids=None):
        tmdb_list = util.get_int_list(tmdb_ids, f"TMDb {type_map[tmdb_method]} ID")
        cached_ids = {int(cid) for cid in cached_collection_ids if str(cid).isdigit()} if cached_collection_ids else set()
        tmdb_values = []
        all_not_found = True
        all_from_cache = True
        for tmdb_id in tmdb_list:
            try:
                tmdb_values.append(self.validate_tmdb(tmdb_id, tmdb_method))
            except NotFound as e:
                if type_map[tmdb_method] == "Collection" and tmdb_id in cached_ids:
                    if getattr(self, "cache", None):
                        self.cache.delete_tmdb_movies_by_collection_id(tmdb_id)
                    logger.warning(f"TMDb Warning: Collection ID {tmdb_id} from the movie cache is no longer on TMDb. Removed the cached movie rows so the next run can refresh them.")
                else:
                    all_from_cache = False
                    # Keep the raw TMDb exception trace-only; the caller logs the user-facing summary.
                    if logger.is_trace:
                        logger.error(e)
                    if type_map[tmdb_method] == "Collection":
                        logger.error(f"TMDb Error: Collection ID {tmdb_id} missing on TMDb; add '{tmdb_id}' to the franchise exclude list if this is auto-built.")
                    else:
                        logger.error(f"TMDb Error: {type_map[tmdb_method]} ID {tmdb_id} missing on TMDb. Verify it still exists and update your config.")
            except Failed as e:
                all_not_found = False
                all_from_cache = False
                logger.error(e)
        if len(tmdb_values) == 0:
            if all_not_found:
                if all_from_cache and tmdb_list:
                    raise NotFound(
                        f"TMDb Warning: Cached Collection ID(s) {tmdb_list} are no longer on TMDb and were removed from the movie cache.",
                        from_cache=True,
                    )
                raise NotFound(f"TMDb Error: No {type_map[tmdb_method]} found on TMDb for ID(s) {tmdb_list}. Verify the ID(s) still exist and update your config.")
            raise Failed(f"TMDb Error: No valid TMDb IDs in {tmdb_list}")
        return tmdb_values

    def validate_tmdb(self, tmdb_id, tmdb_method):
        tmdb_type = type_map[tmdb_method]
        if tmdb_type == "Movie":
            self.get_movie(tmdb_id)
        elif tmdb_type == "Show":
            self.get_show(tmdb_id)
        elif tmdb_type == "Collection":
            self.get_collection(tmdb_id)
        elif tmdb_type == "Person":
            self.get_person(tmdb_id)
        elif tmdb_type == "Company":
            self._company(tmdb_id)
        elif tmdb_type == "Network":
            self._network(tmdb_id)
        elif tmdb_type == "Keyword":
            self._keyword(tmdb_id)
        elif tmdb_type == "List":
            self.get_list(tmdb_id)
        return tmdb_id

    @TMDB_RETRY
    def get_items(self, method, data, region, is_movie, result_type):
        if method == "tmdb_popular":
            results = self.TMDb.popular_movies(region=region) if is_movie else self.TMDb.popular_tv()
        elif method == "tmdb_top_rated":
            results = self.TMDb.top_rated_movies(region=region) if is_movie else self.TMDb.top_rated_tv()
        elif method == "tmdb_now_playing":
            results = self.TMDb.now_playing_movies(region=region)
        elif method == "tmdb_upcoming":
            results = self.TMDb.upcoming_movies(region=region)
        elif method == "tmdb_airing_today":
            results = self.TMDb.tv_airing_today()
        elif method == "tmdb_on_the_air":
            results = self.TMDb.tv_on_the_air()
        else:
            results = self.TMDb.trending("movie" if is_movie else "tv", "day" if method == "tmdb_trending_daily" else "week")
        return [(i.id, result_type) for i in results.get_results(data)]

    def _get_discover_ids(self, attrs, is_movie, result_type, limit):
        results = self.TMDb.discover_movies(**attrs) if is_movie else self.TMDb.discover_tv_shows(**attrs)
        amount = results.total_results if limit == 0 or results.total_results < limit else limit
        return self._get_discover_results(results, amount, result_type), amount

    @TMDB_RETRY
    def _get_discover_results(self, results, amount, result_type):
        return [(i.id, result_type) for i in results.get_results(amount)]

    def get_tmdb_ids(self, method, data, is_movie, region):
        if not region and self.region:
            region = self.region
        pretty = method.replace("_", " ").title().replace("Tmdb", "TMDb")
        media_type = "Movie" if is_movie else "Show"
        result_type = "tmdb" if is_movie else "tmdb_show"
        ids = []
        if method in ["tmdb_network", "tmdb_company", "tmdb_keyword"]:
            if method == "tmdb_company":
                item = self._company(int(data))
            elif method == "tmdb_network":
                item = self._network(int(data))
            else:
                item = self._keyword(int(data))
            results = item.movies if is_movie else item.tv_shows
            ids = [(i.id, result_type) for i in results.get_results(results.total_results)]
            logger.info(f"Processing {pretty}: ({data}) {item.name} ({len(results)} {media_type}{'' if len(results) == 1 else 's'})")
        elif method == "tmdb_discover":
            attrs = data.copy()
            limit = int(attrs.pop("limit"))
            for date_attr in date_methods:
                if date_attr in attrs:
                    try:
                        attrs[date_attr] = util.validate_date(attrs[date_attr], return_as="%Y-%m-%d")
                    except Failed as e:
                        raise Failed(f"Collection Error: tmdb_discover attribute {date_attr}: {e}")
            if is_movie and region and "region" not in attrs:
                attrs["region"] = region
            logger.trace(f"Params: {attrs}")
            ids, amount = self._get_discover_ids(attrs, is_movie, result_type, limit)
            logger.info(f"Processing {pretty}: {amount} {media_type}{'' if amount == 1 else 's'}")
            for attr, value in attrs.items():
                logger.info(f"           {attr}: {value}")
        elif method in int_builders:
            ids = self.get_items(method, data, region, is_movie, result_type)
            logger.info(f"Processing {pretty}: {data} {media_type}{'' if data == 1 else 's'}")
        else:
            tmdb_id = int(data)
            if method == "tmdb_list":
                tmdb_name, ids = self._get_list_ids(tmdb_id)
            elif method == "tmdb_movie":
                tmdb_name = self.get_movie(tmdb_id).title
                ids.append((tmdb_id, "tmdb"))
            elif method == "tmdb_collection":
                collection = self.get_collection(tmdb_id)
                tmdb_name = collection.name
                ids = [(t.id, "tmdb") for t in collection.movies]
            elif method == "tmdb_show":
                tmdb_name = self.get_show(tmdb_id).title
                ids.append((tmdb_id, "tmdb_show"))
            else:
                person = self.get_person(tmdb_id, partial="movie_credits,tv_credits")
                tmdb_name = person.name
                if method == "tmdb_actor":
                    ids = [(i.movie.id, "tmdb") for i in person.movie_cast]
                    ids.extend([(i.tv_show.id, "tmdb_show") for i in person.tv_cast])
                elif method == "tmdb_crew":
                    ids = [(i.movie.id, "tmdb") for i in person.movie_crew]
                    ids.extend([(i.tv_show.id, "tmdb_show") for i in person.tv_crew])
                elif method == "tmdb_director":
                    ids = [(i.movie.id, "tmdb") for i in person.movie_crew if i.department == "Directing"]
                    ids.extend([(i.tv_show.id, "tmdb_show") for i in person.tv_crew if i.department == "Directing"])
                elif method == "tmdb_writer":
                    ids = [(i.movie.id, "tmdb") for i in person.movie_crew if i.department == "Writing"]
                    ids.extend([(i.tv_show.id, "tmdb_show") for i in person.tv_crew if i.department == "Writing"])
                elif method == "tmdb_producer":
                    ids = [(i.movie.id, "tmdb") for i in person.movie_crew if i.department == "Production"]
                    ids.extend([(i.tv_show.id, "tmdb_show") for i in person.tv_crew if i.department == "Production"])
                else:
                    raise Failed(f"TMDb Error: Method {method} not supported")
            if len(ids) > 0:
                logger.info(f"Processing {pretty}: ({tmdb_id}) {tmdb_name} ({len(ids)} Item{'' if len(ids) == 1 else 's'})")
        return ids

    def get_item(self, item, tmdb_id, tvdb_id, imdb_id, is_movie=True, ignore_not_found=False):
        tmdb_item = None
        if tvdb_id and not tmdb_id and not is_movie:
            tmdb_id = self.config.Convert.tvdb_to_tmdb(tvdb_id)
        if imdb_id and not tmdb_id:
            _id, _type = self.config.Convert.imdb_to_tmdb(imdb_id)
            if _id and ((_type == "movie" and is_movie) or (_type == "show" and not is_movie)):
                tmdb_id = _id
        if tmdb_id:
            try:
                tmdb_item = self.get_movie(tmdb_id) if is_movie else self.get_show(tmdb_id)
            except NotFound as e:
                if ignore_not_found:
                    logger.debug(str(e))
                else:
                    logger.error(str(e))
            except Failed as e:
                logger.error(str(e))
        elif tvdb_id and not is_movie:
            logger.info(f"{item.title[:25]:<25} | No TMDb ID for TVDb ID: {tvdb_id}")
        elif imdb_id:
            logger.info(f"{item.title[:25]:<25} | No TMDb ID for IMDb ID: {imdb_id}")
        else:
            logger.info(f"{item.title[:25]:<25} | No TMDb ID for Guid: {item.guid}")
        return tmdb_item

    def item_filter(self, item, filter_attr, modifier, filter_final, filter_data, is_movie, current_time):
        if filter_attr in ["tmdb_status", "tmdb_type", "original_language"]:
            if filter_attr == "tmdb_status":
                check_value = discover_status[item.status]
            elif filter_attr == "tmdb_type":
                check_value = discover_types[item.type]
            elif filter_attr == "original_language":
                check_value = item.language_iso
            else:
                raise Failed
            if (modifier == ".not" and check_value in filter_data) or (modifier == "" and check_value not in filter_data):
                return False
        elif filter_attr in ["first_episode_aired", "last_episode_aired", "last_episode_aired_or_never"]:
            tmdb_date = None
            if filter_attr == "first_episode_aired":
                tmdb_date = item.first_air_date
            elif filter_attr in ["last_episode_aired", "last_episode_aired_or_never"]:
                tmdb_date = item.last_air_date

                # tmdb_date is empty if never aired yet
                if tmdb_date is None and filter_attr == "last_episode_aired_or_never":
                    return True
            if util.is_date_filter(tmdb_date, modifier, filter_data, filter_final, current_time):
                return False
        elif filter_attr in ["tmdb_vote_count", "tmdb_vote_average", "tmdb_year"]:
            if filter_attr == "tmdb_vote_count":
                attr = item.vote_count
            elif filter_attr == "tmdb_vote_average":
                attr = item.vote_average
            else:
                item_date = item.release_date if is_movie else item.first_air_date
                attr = item_date.year if item_date else None
            if filter_attr == "tmdb_year" and modifier in ["", ".not"]:
                if attr is None or (attr in filter_data) is (modifier == ".not"):
                    return False
            elif util.is_number_filter(attr, modifier, filter_data):
                return False
        elif filter_attr in ["tmdb_genre", "tmdb_keyword", "origin_country"]:
            if filter_attr == "tmdb_genre":
                attrs = item.genres
            elif filter_attr == "tmdb_keyword":
                attrs = item.keywords
            elif filter_attr == "origin_country":
                attrs = [c.iso_3166_1 for c in item.countries]
            else:
                raise Failed
            if modifier == ".regex":
                has_match = False
                for reg in filter_data:
                    for name in attrs:
                        if re.compile(reg).search(name):
                            has_match = True
                if has_match is False:
                    return False
            elif modifier in [".count_gt", ".count_gte", ".count_lt", ".count_lte"]:
                test_number = len(attrs) if attrs else 0
                modifier = f".{modifier[7:]}"
                if test_number is None or util.is_number_filter(test_number, modifier, filter_data):
                    return False
            elif (not list(set(filter_data) & set(attrs)) and modifier == "") or (list(set(filter_data) & set(attrs)) and modifier == ".not"):
                return False
        elif filter_attr == "tmdb_title":
            if util.is_string_filter([item.title], modifier, filter_data):
                return False
        return True
