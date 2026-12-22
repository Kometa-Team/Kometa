from datetime import datetime
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest
from tenacity import RetryError, wait_none
from tmdbapis import NotFound as TMDbApiNotFound

from modules import tmdb
from modules.util import Failed, ServiceError


@pytest.fixture
def startup_configuration(monkeypatch):
    from tmdbapis.api3 import API3

    from tests.conftest import FakeLogger

    monkeypatch.setattr(tmdb, "logger", FakeLogger())
    monkeypatch.setattr(tmdb.logger, "trace", MagicMock())
    monkeypatch.setattr(tmdb.KometaConfiguration._full_load.retry, "wait", wait_none())
    data = {
        "languages": [{"iso_639_1": "en", "english_name": "English", "name": "English"}],
        "primary_translations": ["en-US"],
        "countries": [{"iso_3166_1": "US", "english_name": "United States"}],
        "images": {"secure_base_url": "https://image.tmdb.org/t/p/"},
        "jobs": {},
        "timezones": {},
    }
    requests = SimpleNamespace(
        configuration=MagicMock(return_value={"images": data["images"]}),
        countries=MagicMock(return_value=data["countries"]),
        jobs=MagicMock(return_value=data["jobs"]),
        languages=MagicMock(return_value=data["languages"]),
        primary_translations=MagicMock(return_value=data["primary_translations"]),
        timezones=MagicMock(return_value=data["timezones"]),
    )
    monkeypatch.setattr(API3, "configuration_get_api_configuration", requests.configuration)
    monkeypatch.setattr(API3, "configuration_get_countries", requests.countries)
    monkeypatch.setattr(API3, "configuration_get_jobs", requests.jobs)
    monkeypatch.setattr(API3, "configuration_get_languages", requests.languages)
    monkeypatch.setattr(API3, "configuration_get_primary_translations", requests.primary_translations)
    monkeypatch.setattr(API3, "configuration_get_timezones", requests.timezones)
    return data, requests


@pytest.mark.parametrize("language", ["en", "en-US"])
def test_startup_accepts_valid_language_configuration(startup_configuration, language):
    _, request = startup_configuration
    api = tmdb.KometaTMDbAPIs("test-key", language=language)
    assert api.language == language
    assert request.configuration.call_count == 1
    assert api.configuration() is api._config
    assert request.configuration.call_count == 1
    tmdb.logger.trace.assert_not_called()


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("languages", None),
        ("languages", []),
        ("languages", {}),
        ("languages", [None]),
        ("languages", [{}]),
        ("languages", [{"iso_639_1": 123}]),
        ("languages", [{"iso_639_1": "fr"}]),
        ("primary_translations", None),
        ("primary_translations", []),
        ("primary_translations", [None]),
        ("primary_translations", ["invalid"]),
    ],
)
def test_startup_refetches_malformed_configuration(startup_configuration, field, value):
    data, request = startup_configuration
    rejected = data[field]
    getattr(request, field).side_effect = [value, rejected]
    api = tmdb.KometaTMDbAPIs("test-key", language="en")
    assert api.language == "en"
    assert getattr(request, field).call_count == 2
    assert len(tmdb.logger.warning_messages) == 1
    message = tmdb.logger.trace.call_args.args[0]
    assert message.startswith("Rejected TMDb language configuration response: ")
    assert repr(value) in message


@pytest.mark.parametrize("response", [None, [], {}, {"languages": []}])
def test_startup_configuration_failure_has_bounded_retries(startup_configuration, response):
    _, request = startup_configuration
    request.languages.return_value = response
    config = SimpleNamespace(Requests=SimpleNamespace(session=None), Cache=None)
    with pytest.raises(Failed, match="not a language setting error"):
        tmdb.TMDb(config, {"apikey": "test-key", "language": "en", "expiration": 60})
    assert request.languages.call_count == 3
    assert len(tmdb.logger.warning_messages) == 2
    assert tmdb.logger.trace.call_count == 3
    assert repr(response) in tmdb.logger.trace.call_args.args[0]


def test_startup_does_not_retry_invalid_user_language(startup_configuration):
    from tmdbapis import Invalid

    _, request = startup_configuration
    with pytest.raises(Invalid, match="Language: invalid"):
        tmdb.KometaTMDbAPIs("test-key", language="invalid")
    assert request.configuration.call_count == 1
    assert tmdb.logger.warning_messages == []


def test_startup_does_not_retry_authentication_failure(startup_configuration):
    from tmdbapis import Unauthorized

    _, request = startup_configuration
    request.configuration.side_effect = Unauthorized("Invalid API key")
    with pytest.raises(Unauthorized):
        tmdb.KometaTMDbAPIs("test-key", language="en")
    assert request.configuration.call_count == 1
    assert tmdb.logger.warning_messages == []


def _bare_tmdb(monkeypatch):
    from tests.conftest import FakeLogger

    monkeypatch.setattr(tmdb, "logger", FakeLogger())
    return tmdb.TMDb.__new__(tmdb.TMDb)


def _episode(episode_id, season_number, episode_number, vote_average):
    return SimpleNamespace(
        id=episode_id,
        season_number=season_number,
        episode_number=episode_number,
        title=f"Episode {episode_number}",
        air_date=None,
        overview="",
        still_url="",
        vote_count=1,
        vote_average=vote_average,
        imdb_id=None,
        tvdb_id=None,
    )


def test_notfound_is_failed_subclass():
    # Callers that keep catching every TMDb failure as Failed must still work.
    assert issubclass(tmdb.NotFound, Failed)


def test_get_item_treats_notfound_as_debug_miss_when_requested(monkeypatch):
    from tests.conftest import FakeLogger

    logger = FakeLogger()
    monkeypatch.setattr(tmdb, "logger", logger)
    t = tmdb.TMDb.__new__(tmdb.TMDb)
    t.config = SimpleNamespace(Convert=MagicMock())
    t.get_movie = MagicMock(side_effect=tmdb.NotFound("TMDb movie is gone"))
    item = SimpleNamespace(title="Deleted Movie", guid="plex://movie/deleted")

    assert t.get_item(item, 1450305, None, None, ignore_not_found=True) is None
    assert logger.debug_messages == ["TMDb movie is gone"]
    assert logger.error_messages == []


def test_get_item_keeps_notfound_as_error_by_default(monkeypatch):
    from tests.conftest import FakeLogger

    logger = FakeLogger()
    monkeypatch.setattr(tmdb, "logger", logger)
    t = tmdb.TMDb.__new__(tmdb.TMDb)
    t.config = SimpleNamespace(Convert=MagicMock())
    t.get_movie = MagicMock(side_effect=tmdb.NotFound("TMDb movie is gone"))
    item = SimpleNamespace(title="Deleted Movie", guid="plex://movie/deleted")

    assert t.get_item(item, 1450305, None, None) is None
    assert logger.debug_messages == []
    assert logger.error_messages == ["TMDb movie is gone"]


def test_get_item_keeps_other_plex_discovered_failures_as_errors(monkeypatch):
    from tests.conftest import FakeLogger

    logger = FakeLogger()
    monkeypatch.setattr(tmdb, "logger", logger)
    t = tmdb.TMDb.__new__(tmdb.TMDb)
    t.config = SimpleNamespace(Convert=MagicMock())
    t.get_movie = MagicMock(side_effect=Failed("TMDb service failed"))
    item = SimpleNamespace(title="Unavailable Movie", guid="plex://movie/unavailable")

    assert t.get_item(item, 550, None, None) is None
    assert logger.debug_messages == []
    assert logger.error_messages == ["TMDb service failed"]


def test_unavailable_is_service_error_subclass():
    assert issubclass(tmdb.Unavailable, ServiceError)


@pytest.mark.parametrize(
    "message",
    [
        "(502 [Bad Gateway]) {'status_code': 43, 'status_message': \"Couldn't connect to the backend server.\"}",
        "(408 [Request Timeout]) {'status_code': 24}",
        "(429 [Too Many Requests]) {'status_code': 25}",
        "(503 [Service Unavailable]) {'status_code': 9}",
        "{'status_code': 46, 'status_message': 'The API is undergoing maintenance.'}",
    ],
)
def test_tmdb_service_failures_are_transient(message):
    assert tmdb._is_transient_tmdb_exception(tmdb.TMDbException(message))


def test_tmdb_404_is_not_transient():
    assert not tmdb._is_transient_tmdb_exception(tmdb.TMDbException("(404 [Not Found]) {'status_code': 34}"))


def test_structured_status_takes_precedence_over_message_status():
    response_error = Exception("(502 [Bad Gateway]) {'status_code': 43}")
    response_error.response = SimpleNamespace(status_code=404)
    exception_error = Exception("(502 [Bad Gateway]) {'status_code': 43}")
    exception_error.status_code = 404
    transient_error = Exception("(404 [Not Found]) {'status_code': 34}")
    transient_error.response = SimpleNamespace(status_code=502)

    assert not tmdb._is_transient_tmdb_exception(response_error)
    assert not tmdb._is_transient_tmdb_exception(exception_error)
    assert tmdb._is_transient_tmdb_exception(transient_error)


@pytest.mark.parametrize(
    "error",
    [
        tmdb.TMDbException("(502 [Bad Gateway]) {'status_code': 43}"),
        tmdb.TMDbException("(429 [Too Many Requests]) {'status_code': 25}"),
        tmdb.ReadTimeout("TMDb request timed out"),
    ],
)
def test_discover_retries_transient_service_errors_without_traceback(monkeypatch, error):
    t = _bare_tmdb(monkeypatch)
    logger = tmdb.logger
    results = SimpleNamespace(total_results=2, get_results=MagicMock(side_effect=[error, [SimpleNamespace(id=10), SimpleNamespace(id=20)]]))
    discover = MagicMock(return_value=results)
    t.TMDb = SimpleNamespace(discover_tv_shows=discover)
    monkeypatch.setattr(tmdb.TMDb._get_discover_results.retry, "wait", wait_none())

    ids, amount = t._get_discover_ids({"watch_region": "US"}, False, "tmdb_show", 0)

    assert ids == [(10, "tmdb_show"), (20, "tmdb_show")]
    assert amount == 2
    discover.assert_called_once_with(watch_region="US")
    assert results.get_results.call_count == 2
    assert len(logger.warning_messages) == 1
    assert "transient service error" in logger.warning_messages[0]


@pytest.mark.parametrize(
    "error",
    [
        tmdb.TMDbException("(401 [Unauthorized]) {'status_code': 7}"),
        tmdb.TMDbException("(404 [Not Found]) {'status_code': 34}"),
        Failed("terminal Kometa failure"),
        TypeError("programming error"),
    ],
)
def test_discover_does_not_retry_terminal_errors(monkeypatch, error):
    t = _bare_tmdb(monkeypatch)
    results = SimpleNamespace(total_results=2, get_results=MagicMock(side_effect=error))
    discover = MagicMock(return_value=results)
    t.TMDb = SimpleNamespace(discover_tv_shows=discover)
    monkeypatch.setattr(tmdb.TMDb._get_discover_results.retry, "wait", wait_none())

    with pytest.raises(type(error)) as excinfo:
        t._get_discover_ids({}, False, "tmdb_show", 0)

    assert str(excinfo.value) == str(error)
    discover.assert_called_once_with()
    results.get_results.assert_called_once_with(2)


def test_discover_exhaustion_becomes_service_unavailable(monkeypatch):
    t = _bare_tmdb(monkeypatch)
    results = SimpleNamespace(total_results=2, get_results=MagicMock(side_effect=tmdb.TMDbException("(502 [Bad Gateway]) {'status_code': 43}")))
    discover = MagicMock(return_value=results)
    t.TMDb = SimpleNamespace(discover_tv_shows=discover)
    monkeypatch.setattr(tmdb.TMDb._get_discover_results.retry, "wait", wait_none())

    with pytest.raises(tmdb.Unavailable, match="Service unavailable after 6 attempts"):
        t._get_discover_ids({}, False, "tmdb_show", 0)

    discover.assert_called_once_with()
    assert results.get_results.call_count == 6


def test_show_hydration_retries_lazy_transient_502(monkeypatch):
    t = _bare_tmdb(monkeypatch)
    logger = MagicMock()
    monkeypatch.setattr(tmdb, "logger", logger)
    t.cache = None
    t.language = "en"
    t.expiration = 30

    class FlakyShow:
        title = "Test Show"
        tagline = ""
        overview = ""
        imdb_id = "tt123"
        poster_url = None
        backdrop_url = None
        logos = []
        vote_average = 8.0
        original_language = SimpleNamespace(iso_639_1="en", english_name="English")
        genres = []
        keywords = []
        original_name = "Test Show"
        first_air_date = None
        last_air_date = None
        status = "Returning Series"
        type = "Scripted"
        networks = []
        tvdb_id = 123
        origin_countries = []
        seasons = []

        def __init__(self):
            self.vote_count_calls = 0

        @property
        def vote_count(self):
            self.vote_count_calls += 1
            if self.vote_count_calls == 1:
                raise tmdb.TMDbException("(502 [Bad Gateway]) {'status_code': 43}")
            return 10

    data = FlakyShow()
    t.TMDb = SimpleNamespace(tv_show=MagicMock(return_value=data))
    monkeypatch.setattr(tmdb.TMDbShow._load_data.retry, "wait", wait_none())

    show = tmdb.TMDbShow(t, 500)

    assert show.vote_count == 10
    assert data.vote_count_calls == 2
    logger.warning.assert_called_once()
    logger.stacktrace.assert_not_called()


@pytest.mark.parametrize(
    ("value_type", "aggregate_key"),
    [
        ("agg_tv_cast", "roles"),
        ("agg_tv_crew", "jobs"),
    ],
)
def test_aggregate_credits_silently_skip_malformed_entries(monkeypatch, value_type, aggregate_key):
    logger = MagicMock()
    monkeypatch.setattr(tmdb, "logger", logger)
    captured = {}

    def parent_parse(self, **kwargs):
        captured.update(kwargs)
        return "parsed"

    monkeypatch.setattr(tmdb.TMDbAPIs, "_parse", parent_parse)
    api = tmdb.KometaTMDbAPIs.__new__(tmdb.KometaTMDbAPIs)
    valid_entry = {"character" if aggregate_key == "roles" else "job": "Presenter"}
    original = {"id": 10, "name": "Example Person", aggregate_key: [valid_entry, ["malformed"], None]}

    assert api._parse(data=original, value_type=value_type) == "parsed"
    assert captured["data"][aggregate_key] == [valid_entry]
    assert original[aggregate_key] == [valid_entry, ["malformed"], None]
    assert logger.mock_calls == []


def test_show_hydration_wraps_unexpected_parser_errors(monkeypatch):
    logger = MagicMock()
    monkeypatch.setattr(tmdb, "logger", logger)
    show = tmdb.TMDbShow.__new__(tmdb.TMDbShow)
    show.tmdb_id = 500

    class MalformedShow:
        @property
        def title(self):
            raise AttributeError("'list' object has no attribute 'items'")

    with pytest.raises(Failed, match=r"Failed to parse Show with TMDb ID 500.*list.*items"):
        show._load_data(MalformedShow())

    logger.stacktrace.assert_called_once_with()


def test_episode_hydration_wraps_unexpected_parser_errors(monkeypatch):
    logger = MagicMock()
    monkeypatch.setattr(tmdb, "logger", logger)
    episode = tmdb.TMDbEpisode.__new__(tmdb.TMDbEpisode)
    episode.tmdb_id = 500
    episode.season_number = 2
    episode.episode_number = 3

    class MalformedEpisode:
        @property
        def id(self):
            raise AttributeError("'list' object has no attribute 'items'")

    with pytest.raises(Failed, match=r"Failed to parse Episode with TMDb ID 500 Season 2 Episode 3.*list.*items"):
        episode._load_data(MalformedEpisode())

    logger.stacktrace.assert_called_once_with()


def test_get_collection_raises_notfound_for_deleted_collection(monkeypatch):
    t = _bare_tmdb(monkeypatch)

    def deleted(tmdb_id, partial=None):
        raise TMDbApiNotFound("(404) Requested Item Not Found")

    t.TMDb = SimpleNamespace(collection=deleted)
    with pytest.raises(tmdb.NotFound) as excinfo:
        t.get_collection(1664873)
    assert "1664873" in str(excinfo.value)
    assert "No Collection found" in str(excinfo.value)


def test_validate_tmdb_ids_all_deleted_raises_notfound(monkeypatch):
    t = _bare_tmdb(monkeypatch)

    def all_gone(tmdb_id, tmdb_method):
        raise tmdb.NotFound(f"TMDb Error: No Collection found for TMDb ID {tmdb_id}")

    t.validate_tmdb = all_gone
    # Every ID is gone from TMDb -> NotFound (not a plain Failed) so the caller
    # can downgrade it instead of treating it as a hard collection failure.
    with pytest.raises(tmdb.NotFound):
        t.validate_tmdb_ids("1664873, 1664903", "tmdb_collection")


def test_validate_tmdb_ids_partial_failure_raises_failed(monkeypatch):
    t = _bare_tmdb(monkeypatch)

    def mixed(tmdb_id, tmdb_method):
        if tmdb_id == 1664873:
            raise tmdb.NotFound("gone from TMDb")
        raise Failed("transient TMDb error")

    t.validate_tmdb = mixed
    # A non-NotFound failure in the mix means we must NOT downgrade: a plain
    # Failed is raised so the collection still surfaces as an error.
    with pytest.raises(Failed) as excinfo:
        t.validate_tmdb_ids("1664873, 99999", "tmdb_collection")
    assert not isinstance(excinfo.value, tmdb.NotFound)


def test_validate_tmdb_ids_returns_valid_ids(monkeypatch):
    t = _bare_tmdb(monkeypatch)
    t.validate_tmdb = lambda tmdb_id, tmdb_method: tmdb_id
    assert t.validate_tmdb_ids("391, 938, 429", "tmdb_movie") == [391, 938, 429]


def test_get_episode_by_id_builds_and_reuses_show_map(monkeypatch):
    t = _bare_tmdb(monkeypatch)
    t.language = "en"
    t.cache = None
    t._episode_id_maps = {}
    t._complete_episode_id_maps = set()
    t.get_show = MagicMock(return_value=SimpleNamespace(seasons=[SimpleNamespace(season_number=1), SimpleNamespace(season_number=2)]))
    episodes = {
        1: [_episode(101, 1, 1, 7.1), _episode(102, 1, 2, 7.2)],
        2: [_episode(201, 2, 1, 8.1)],
    }
    t.get_season = MagicMock(side_effect=lambda _, season_number: SimpleNamespace(episodes=episodes[season_number]))

    assert t.get_episode_by_id(500, 201).vote_average == 8.1
    assert t.get_episode_by_id(500, 101).vote_average == 7.1
    assert t.get_show.call_count == 1
    assert t.get_season.call_count == 2


def test_get_episode_by_id_bulk_writes_season_map_to_cache(monkeypatch):
    t = _bare_tmdb(monkeypatch)
    t.language = "en"
    t.expiration = 30
    t._episode_id_maps = {}
    t._complete_episode_id_maps = set()
    t.cache = MagicMock()
    t.cache.query_tmdb_episode_by_id.return_value = ({}, None)
    t.get_show = MagicMock(return_value=SimpleNamespace(seasons=[SimpleNamespace(season_number=1)]))
    t.get_season = MagicMock(return_value=SimpleNamespace(episodes=[_episode(101, 1, 1, 7.1), _episode(102, 1, 2, 7.2)]))

    assert t.get_episode_by_id(500, 102).vote_average == 7.2
    assert t.cache.update_tmdb_episode.call_count == 2


def test_get_episode_by_id_uses_warm_persistent_cache(monkeypatch):
    t = _bare_tmdb(monkeypatch)
    t.language = "en"
    t.expiration = 30
    t._episode_id_maps = {}
    t._complete_episode_id_maps = set()
    t.cache = MagicMock()
    t.cache.query_tmdb_episode_by_id.return_value = (
        {
            "tmdb_id": 500,
            "season_number": 1,
            "episode_number": 28,
            "episode_id": 201,
            "title": "Cached Episode",
            "air_date": None,
            "overview": "",
            "still_url": "",
            "vote_count": 10,
            "vote_average": 8.1,
            "imdb_id": "",
            "tvdb_id": None,
        },
        False,
    )
    t.get_show = MagicMock()
    t.get_season = MagicMock()

    assert t.get_episode_by_id(500, 201).vote_average == 8.1
    t.get_show.assert_not_called()
    t.get_season.assert_not_called()


def test_get_episode_by_id_rejects_warm_cache_entry_from_another_show(monkeypatch):
    t = _bare_tmdb(monkeypatch)
    t.language = "en"
    t.expiration = 30
    t._episode_id_maps = {}
    t._complete_episode_id_maps = set()
    t.cache = MagicMock()
    t.cache.query_tmdb_episode_by_id.return_value = (
        {
            "tmdb_id": 999,
            "season_number": 1,
            "episode_number": 1,
            "episode_id": 201,
            "title": "Wrong Show",
            "air_date": None,
            "overview": "",
            "still_url": "",
            "vote_count": 10,
            "vote_average": 9.9,
            "imdb_id": "",
            "tvdb_id": None,
        },
        False,
    )
    t.get_show = MagicMock(return_value=SimpleNamespace(seasons=[SimpleNamespace(season_number=1)]))
    t.get_season = MagicMock(return_value=SimpleNamespace(episodes=[_episode(101, 1, 1, 7.1)]))

    with pytest.raises(Failed, match="TMDb Episode ID 201"):
        t.get_episode_by_id(500, 201)
    t.get_show.assert_called_once_with(500)


def test_get_episode_by_id_reports_unmatched_guid(monkeypatch):
    t = _bare_tmdb(monkeypatch)
    t.language = "en"
    t.cache = None
    t._episode_id_maps = {}
    t._complete_episode_id_maps = set()
    t.get_show = MagicMock(return_value=SimpleNamespace(seasons=[SimpleNamespace(season_number=1)]))
    t.get_season = MagicMock(return_value=SimpleNamespace(episodes=[_episode(101, 1, 1, 7.1)]))

    with pytest.raises(Failed, match="TMDb Episode ID 999"):
        t.get_episode_by_id(500, 999)


def test_get_episode_by_id_normalizes_show_retry_error(monkeypatch):
    t = _bare_tmdb(monkeypatch)
    t.language = "en"
    t.cache = None
    t._episode_id_maps = {}
    t._complete_episode_id_maps = set()
    t.get_show = MagicMock(side_effect=RetryError(MagicMock()))

    with pytest.raises(Failed, match="Failed to build Episode ID map for TMDb ID 500"):
        t.get_episode_by_id(500, 101)


def test_get_episode_by_id_normalizes_season_tmdb_exception(monkeypatch):
    t = _bare_tmdb(monkeypatch)
    t.language = "en"
    t.cache = None
    t._episode_id_maps = {}
    t._complete_episode_id_maps = set()
    t.get_show = MagicMock(return_value=SimpleNamespace(seasons=[SimpleNamespace(season_number=1)]))
    t.get_season = MagicMock(side_effect=tmdb.TMDbException("network failure"))

    with pytest.raises(Failed, match="TMDb ID 500 Season 1"):
        t.get_episode_by_id(500, 101)


# ═══════════════════════════════════════════════════════════════════════
# Data classes
# ═══════════════════════════════════════════════════════════════════════


class TestTMDbCountry:
    def test_from_string(self):
        c = tmdb.TMDbCountry("US:United States")
        assert c.iso_3166_1 == "US"
        assert c.name == "United States"

    def test_from_object(self):
        obj = SimpleNamespace(iso_3166_1="GB", name="United Kingdom")
        c = tmdb.TMDbCountry(obj)
        assert c.iso_3166_1 == "GB"
        assert c.name == "United Kingdom"

    def test_repr(self):
        assert repr(tmdb.TMDbCountry("FR:France")) == "FR:France"


class TestTMDbSeason:
    def test_from_string(self):
        s = tmdb.TMDbSeason("1%:%Season 1%:%7.5")
        assert s.season_number == 1
        assert s.name == "Season 1"
        assert s.average == 7.5

    def test_from_object(self):
        obj = SimpleNamespace(season_number=2, name="Season 2", vote_average=8.0)
        s = tmdb.TMDbSeason(obj)
        assert s.season_number == 2
        assert s.name == "Season 2"
        assert s.average == 8.0

    def test_repr(self):
        assert repr(tmdb.TMDbSeason("1%:%S1%:%9.0")) == "1%:%S1%:%9.0"


class TestTMDBObj:
    def test_load_from_dict(self):
        obj = tmdb.TMDBObj.__new__(tmdb.TMDBObj)
        obj._load(
            {
                "title": "Test",
                "tagline": "Tag",
                "overview": "Desc",
                "imdb_id": "tt123",
                "release_date": "2023-06-15",
                "vote_average": 7.5,
                "vote_count": 100,
                "poster_url": "/p.jpg",
                "backdrop_url": "/b.jpg",
                "language_iso": "en",
                "language_name": "English",
                "genres": "Action|Drama",
                "keywords": "violence|crime",
            }
        )
        assert obj.title == "Test"
        assert obj.genres == ["Action", "Drama"]
        assert obj.keywords == ["violence", "crime"]

    def test_validate_tmdb_returns_id(self, monkeypatch):
        t = _bare_tmdb(monkeypatch)
        t.get_movie = MagicMock(return_value=SimpleNamespace(id=550))
        assert t.validate_tmdb(550, "tmdb_movie") == 550

    def test_validate_tmdb_ids_raises_notfound_when_all_missing(self, monkeypatch):
        t = _bare_tmdb(monkeypatch)
        t.validate_tmdb = MagicMock(side_effect=tmdb.NotFound("gone"))
        with pytest.raises(tmdb.NotFound):
            t.validate_tmdb_ids("99999", "tmdb_movie")


def test_show_missing_lazy_season_is_handled_without_traceback_or_cache_write(monkeypatch):
    t = _bare_tmdb(monkeypatch)
    logger = MagicMock()
    monkeypatch.setattr(tmdb, "logger", logger)
    t.cache = MagicMock()
    t.cache.query_tmdb_show.return_value = (None, True)
    t.language = "en"
    t.expiration = 30

    class MissingSeason:
        season_number = 2
        name = "Season 2"

        @property
        def vote_average(self):
            raise TMDbApiNotFound("(404 [Not Found]) Requested Item Not Found")

    data = MagicMock()
    data.title = "Example Show"
    data.origin_countries = []
    data.seasons = [MissingSeason()]
    t.TMDb = SimpleNamespace(tv_show=MagicMock(return_value=data))

    with pytest.raises(Failed, match=r"Season 2 not found \(404\) for Example Show \(TMDb ID: 500\)"):
        tmdb.TMDbShow(t, 500)

    t.TMDb.tv_show.assert_called_once()
    t.cache.update_tmdb_show.assert_not_called()
    logger.stacktrace.assert_not_called()
    logger.warning.assert_not_called()


def test_movie_tvdb_id_never_uses_series_conversion():
    t = tmdb.TMDb.__new__(tmdb.TMDb)
    t.config = SimpleNamespace(Convert=MagicMock())
    t.config.Convert.imdb_to_tmdb.return_value = (56, "movie")
    t.get_movie = MagicMock()
    item = SimpleNamespace(title="Example", guid="jellyfin://movie")
    assert t.get_item(item, None, 34, "tt56", is_movie=True) is t.get_movie.return_value
    t.config.Convert.tvdb_to_tmdb.assert_not_called()
    t.get_movie.assert_called_once_with(56)


def _release(release_type, certification, release_date=None):
    return SimpleNamespace(type=release_type, certification=certification, release_date=datetime.fromisoformat(release_date) if release_date else None)


@pytest.mark.parametrize(
    "region, releases, expected",
    [
        # The theatrical certification wins over digital and premiere ones.
        ("DE", {"DE": [_release(4, "16"), _release(1, "12"), _release(3, "12")]}, "de/12"),
        # Without a theatrical certification the next release type in order is used.
        ("DE", {"DE": [_release(6, "6"), _release(4, "16")]}, "de/16"),
        # Blank certifications are skipped.
        ("DE", {"DE": [_release(3, ""), _release(5, " 18 ")]}, "de/18"),
        # A later physical release does not replace the theatrical certification.
        ("DE", {"DE": [_release(5, "12", "2006-04-11"), _release(3, "18", "1960-10-07")]}, "de/18"),
        # Within a release type the earliest release wins.
        ("DE", {"DE": [_release(3, "16", "1974-07-05"), _release(3, "18", "1966-03-25"), _release(3, "16")]}, "de/18"),
        # US ratings are stored without a country prefix.
        ("US", {"US": [_release(3, "PG-13")], "DE": [_release(3, "12")]}, "PG-13"),
        (None, {"US": [_release(3, "R")]}, "R"),
        # No certification for the region.
        ("DE", {"US": [_release(3, "R")]}, None),
        ("DE", {"DE": [_release(3, "")]}, None),
    ],
)
def test_get_content_rating_for_movies(monkeypatch, region, releases, expected):
    t = _bare_tmdb(monkeypatch)
    t.region = region
    t.cache = None
    t.TMDb = MagicMock()
    t.TMDb.movie.return_value = SimpleNamespace(release_dates=releases)

    assert t.get_content_rating(603, True) == expected
    t.TMDb.movie.assert_called_once_with(603, partial="release_dates")


def _ratings(*pairs):
    return {"results": [{"descriptors": [], "iso_3166_1": country, "rating": rating} for country, rating in pairs]}


@pytest.mark.parametrize(
    "region, ratings, expected",
    [
        ("DE", [("US", "TV-MA"), ("DE", "16")], "de/16"),
        ("US", [("DE", "16"), ("US", "TV-MA")], "TV-MA"),
        ("GB", [("GB", "15")], "gb/15"),
        ("DE", [("US", "TV-MA")], None),
        ("DE", [("DE", "")], None),
        # Several ratings for one country (Archer on TMDb): the first one is used, not the last.
        ("DE", [("US", "TV-MA"), ("DE", "16"), ("GB", "18"), ("DE", "18")], "de/16"),
        ("DE", [("DE", " "), ("DE", "12")], "de/12"),
    ],
)
def test_get_content_rating_for_shows(monkeypatch, region, ratings, expected):
    t = _bare_tmdb(monkeypatch)
    t.region = region
    t.cache = None
    t.TMDb = MagicMock()
    t.TMDb._api.tv_get_content_ratings.return_value = _ratings(*ratings)

    assert t.get_content_rating(1399, False) == expected
    t.TMDb._api.tv_get_content_ratings.assert_called_once_with(1399)


def test_get_show_content_ratings_raises_failed_when_show_is_missing(monkeypatch):
    t = _bare_tmdb(monkeypatch)
    t.TMDb = MagicMock()
    t.TMDb._api.tv_get_content_ratings.side_effect = TMDbApiNotFound("not found")

    with pytest.raises(Failed, match="No Show found for TMDb ID 1399"):
        t.get_show_content_ratings(1399)


def _cached_tmdb(monkeypatch, tmp_path, region="DE"):
    from modules.cache import Cache
    from tests.conftest import FakeLogger

    monkeypatch.setattr("modules.cache.logger", FakeLogger())
    t = _bare_tmdb(monkeypatch)
    t.region = region
    t.expiration = 60
    t.cache = Cache(str(tmp_path / "config.yml"), expiration=60)
    t.TMDb = MagicMock()
    return t


def test_get_content_rating_is_cached(monkeypatch, tmp_path):
    t = _cached_tmdb(monkeypatch, tmp_path)
    t.TMDb.movie.return_value = SimpleNamespace(release_dates={"DE": [_release(3, "16")]})

    assert t.get_content_rating(603, True) == "de/16"
    assert t.get_content_rating(603, True) == "de/16"
    assert t.TMDb.movie.call_count == 1


def test_get_content_rating_caches_a_missing_certification(monkeypatch, tmp_path):
    t = _cached_tmdb(monkeypatch, tmp_path)
    t.TMDb._api.tv_get_content_ratings.return_value = _ratings(("US", "TV-MA"))

    assert t.get_content_rating(1399, False) is None
    assert t.get_content_rating(1399, False) is None
    assert t.TMDb._api.tv_get_content_ratings.call_count == 1


def test_get_content_rating_cache_is_per_region_and_type(monkeypatch, tmp_path):
    t = _cached_tmdb(monkeypatch, tmp_path)
    t.TMDb.movie.return_value = SimpleNamespace(release_dates={"DE": [_release(3, "16")], "US": [_release(3, "R")]})
    t.TMDb._api.tv_get_content_ratings.return_value = _ratings(("DE", "12"))

    assert t.get_content_rating(603, True) == "de/16"
    assert t.get_content_rating(603, False) == "de/12"
    t.region = "US"
    assert t.get_content_rating(603, True) == "R"
    assert t.TMDb.movie.call_count == 2
    assert t.TMDb._api.tv_get_content_ratings.call_count == 1


def test_get_content_rating_reloads_an_expired_entry(monkeypatch, tmp_path):
    t = _cached_tmdb(monkeypatch, tmp_path)
    t.cache.update_tmdb_content_rating(True, 603, True, "DE", "12", 60)
    with t.cache.connection as connection:
        connection.execute("UPDATE tmdb_content_rating SET expiration_date = '2000-01-01'")
    t.TMDb.movie.return_value = SimpleNamespace(release_dates={"DE": [_release(3, "16")]})

    assert t.get_content_rating(603, True) == "de/16"
    assert t.TMDb.movie.call_count == 1
    assert t.cache.query_tmdb_content_rating(603, True, "DE", 60) == ("16", False)


def _unavailable(*args):
    raise ServiceError("TMDb Error: Service unavailable after 6 attempts")


def test_get_content_rating_keeps_an_expired_entry_while_tmdb_is_unavailable(monkeypatch, tmp_path):
    t = _cached_tmdb(monkeypatch, tmp_path)
    t.cache.update_tmdb_content_rating(True, 603, True, "DE", "12", 60)
    with t.cache.connection as connection:
        connection.execute("UPDATE tmdb_content_rating SET expiration_date = '2000-01-01'")
    monkeypatch.setattr(t, "_load_certification", _unavailable)

    assert t.get_content_rating(603, True) == "de/12"
    assert t.cache.query_tmdb_content_rating(603, True, "DE", 60) == ("12", True)


def test_get_content_rating_raises_while_tmdb_is_unavailable_without_a_cached_entry(monkeypatch, tmp_path):
    t = _cached_tmdb(monkeypatch, tmp_path)
    monkeypatch.setattr(t, "_load_certification", _unavailable)

    with pytest.raises(ServiceError):
        t.get_content_rating(603, True)


def _fake_api_movie(title="Example Movie", collection_id=None, collection_name=None):
    collection = SimpleNamespace(id=collection_id, name=collection_name) if collection_id is not None else None
    return SimpleNamespace(
        title=title,
        original_title=title,
        tagline="",
        overview="Overview",
        imdb_id="tt0123456",
        poster_url="",
        backdrop_url="",
        logos=[],
        vote_count=100,
        vote_average=7.5,
        original_language=SimpleNamespace(iso_639_1="en", english_name="English"),
        genres=[SimpleNamespace(name="Action")],
        keywords=[],
        release_date=None,
        companies=[SimpleNamespace(name="Studio")],
        collection=collection,
    )


def test_tmdb_movie_tracks_collection_id_from_cache(monkeypatch, tmp_path):
    t = _cached_tmdb(monkeypatch, tmp_path)
    t.language = "en"
    t.TMDb.movie.side_effect = [
        _fake_api_movie("Cached Franchise Movie", collection_id=999, collection_name="Old Franchise"),
        _fake_api_movie("Standalone Movie", collection_id=None, collection_name=None),
    ]

    fresh = tmdb.TMDbMovie(t, 100)
    assert fresh.collection_id == 999
    assert fresh.collection_id_from_cache is False

    cached = tmdb.TMDbMovie(t, 100)
    assert cached.collection_id == 999
    assert cached.collection_id_from_cache is True
    assert t.TMDb.movie.call_count == 1

    standalone_fresh = tmdb.TMDbMovie(t, 200)
    assert standalone_fresh.collection_id is None
    assert standalone_fresh.collection_id_from_cache is False

    standalone_cached = tmdb.TMDbMovie(t, 200)
    assert standalone_cached.collection_id is None
    assert standalone_cached.collection_id_from_cache is False
    assert t.TMDb.movie.call_count == 2


def test_validate_tmdb_ids_drops_cached_movie_rows_on_collection_404_and_refreshes(monkeypatch, tmp_path):
    t = _cached_tmdb(monkeypatch, tmp_path)
    t.language = "en"
    tmdb.logger.is_trace = False

    t.TMDb.movie.side_effect = [
        _fake_api_movie("Movie 100", collection_id=999, collection_name="Deleted Franchise"),
        _fake_api_movie("Movie 101", collection_id=999, collection_name="Deleted Franchise"),
        _fake_api_movie("Movie 200", collection_id=555, collection_name="Live Franchise"),
        _fake_api_movie("Movie 100 Refreshed", collection_id=None, collection_name=None),
    ]
    movie_100 = tmdb.TMDbMovie(t, 100)
    t.cache.update_tmdb_movie(True, movie_100, "de", 60)
    tmdb.TMDbMovie(t, 101)
    tmdb.TMDbMovie(t, 200)

    t.TMDb.collection.side_effect = TMDbApiNotFound("Requested resource not found")

    with pytest.raises(tmdb.NotFound) as excinfo:
        t.validate_tmdb_ids([999], "tmdb_collection", cached_collection_ids={999})

    assert excinfo.value.from_cache is True
    assert tmdb.logger.error_messages == []
    assert tmdb.logger.warning_messages == ["TMDb Warning: Collection ID 999 from the movie cache is no longer on TMDb. Removed the cached movie rows so the next run can refresh them."]
    assert t.cache.query_tmdb_movie(100, "en", 60) == ({}, None)
    assert t.cache.query_tmdb_movie(100, "de", 60) == ({}, None)
    assert t.cache.query_tmdb_movie(101, "en", 60) == ({}, None)
    kept, _ = t.cache.query_tmdb_movie(200, "en", 60)
    assert kept["collection_id"] == 555

    refreshed = tmdb.TMDbMovie(t, 100)
    assert refreshed.title == "Movie 100 Refreshed"
    assert refreshed.collection_id is None
    assert refreshed.collection_id_from_cache is False


def test_validate_tmdb_ids_keeps_error_and_cache_for_configured_collection_404(monkeypatch, tmp_path):
    t = _cached_tmdb(monkeypatch, tmp_path)
    t.language = "en"
    tmdb.logger.is_trace = False

    t.TMDb.movie.return_value = _fake_api_movie("Movie 100", collection_id=999, collection_name="Configured Franchise")
    tmdb.TMDbMovie(t, 100)

    t.TMDb.collection.side_effect = TMDbApiNotFound("Requested resource not found")

    with pytest.raises(tmdb.NotFound) as excinfo:
        t.validate_tmdb_ids([999], "tmdb_collection")

    assert excinfo.value.from_cache is False
    assert tmdb.logger.warning_messages == []
    assert len(tmdb.logger.error_messages) == 1
    assert "TMDb Error: Collection ID 999 missing on TMDb" in tmdb.logger.error_messages[0]
    kept, _ = t.cache.query_tmdb_movie(100, "en", 60)
    assert kept["collection_id"] == 999


def test_validate_tmdb_ids_handles_mixed_cached_404_and_valid_collection(monkeypatch, tmp_path):
    t = _cached_tmdb(monkeypatch, tmp_path)
    t.language = "en"
    tmdb.logger.is_trace = False

    t.TMDb.movie.return_value = _fake_api_movie("Movie 100", collection_id=999, collection_name="Deleted Franchise")
    tmdb.TMDbMovie(t, 100)

    def _collection_lookup(cid, **_kwargs):
        if cid == 999:
            raise TMDbApiNotFound("Requested resource not found")
        return SimpleNamespace(id=cid, name="Live Franchise")

    t.TMDb.collection.side_effect = _collection_lookup

    assert t.validate_tmdb_ids([999, 555], "tmdb_collection", cached_collection_ids={999}) == [555]
    assert t.cache.query_tmdb_movie(100, "en", 60) == ({}, None)
    assert tmdb.logger.error_messages == []
    assert len(tmdb.logger.warning_messages) == 1


def test_validate_tmdb_ids_keeps_from_cache_false_when_configured_id_also_404s(monkeypatch, tmp_path):
    t = _cached_tmdb(monkeypatch, tmp_path)
    t.language = "en"
    tmdb.logger.is_trace = False

    t.TMDb.movie.return_value = _fake_api_movie("Movie 100", collection_id=999, collection_name="Deleted Franchise")
    tmdb.TMDbMovie(t, 100)
    t.TMDb.collection.side_effect = TMDbApiNotFound("Requested resource not found")

    with pytest.raises(tmdb.NotFound) as excinfo:
        t.validate_tmdb_ids([999, 888], "tmdb_collection", cached_collection_ids={999})

    assert excinfo.value.from_cache is False
    assert t.cache.query_tmdb_movie(100, "en", 60) == ({}, None)
    assert len(tmdb.logger.warning_messages) == 1
    assert len(tmdb.logger.error_messages) == 1
    assert "Collection ID 888 missing on TMDb" in tmdb.logger.error_messages[0]
