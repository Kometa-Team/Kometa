"""Jellyfin and Emby media server client, capability matrix, and library operations."""

import base64
import tempfile
from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest
import requests

import modules.builder  # noqa: F401 — pre-import to break circular deps
import modules.library as library_module
import modules.mediabrowser as browser_module
from modules.media_server import Capability, Support, build_media_server, media_server_class
from modules.mediabrowser import EMBY_CAPABILITIES, JELLYFIN_CAPABILITIES, Emby, EmbyMediaServer, Jellyfin, JellyfinMediaServer, MediaBrowserClient, MediaBrowserCollection, MediaBrowserItem
from modules.request import Requests
from modules.util import Failed
from tests.conftest import FakeLogger, FakeResponse, recording_session

browser_module.logger = FakeLogger()


@pytest.mark.parametrize("kind", ["jellyfin", "emby"])
@pytest.mark.parametrize("os_name,display,expected", [("Linux", "Unix", "Linux"), ("Linux", "Debian GNU/Linux 12", "Debian GNU/Linux 12"), ("", "", "")])
def test_server_info_reads_remote_version_and_os(kind, os_name, display, expected):
    session = FakeSession([FakeResponse({"ServerName": "Remote", "Version": "1.2.3", "OperatingSystem": os_name, "OperatingSystemDisplayName": display})])
    info = MediaBrowserClient(_server(kind), session=session).server_info()
    assert info == {"name": "Remote", "version": "1.2.3", "os": expected, "os_version": None}
    assert session.calls[0]["url"].endswith("/System/Info")


@pytest.mark.parametrize("kind", ["jellyfin", "emby"])
def test_library_connection_logs_remote_server_information(monkeypatch, kind):
    server = _server(kind)
    monkeypatch.setattr(browser_module.Library, "__init__", lambda self, config, params: setattr(self, "server", server))
    logger = FakeLogger()
    monkeypatch.setattr(browser_module, "logger", logger)
    client = MagicMock()
    client.virtual_folders.return_value = [{"Name": "Movies", "ItemId": "lib-1", "CollectionType": "movies"}]
    client.server_info.return_value = {"name": "Remote", "version": "1.2.3", "os": "Linux"}
    (Jellyfin if kind == "jellyfin" else Emby)(None, {"name": "Movies"}, client=client)
    assert "Connected to server Remote version 1.2.3" in logger.info_messages
    assert "Running on Linux" in logger.info_messages


def test_people_search_uses_catalog_then_lazily_upgrades_for_track_search():
    detail = {"Id": "1", "Name": "Movie", "Type": "Movie", "MediaStreams": [{"Type": "Audio", "Language": "eng"}]}
    session = FakeSession([FakeResponse(detail)])
    library = _library(MediaBrowserClient(_server("emby"), session=session), kind="emby")
    library.get_all = lambda: [MediaBrowserItem({"Id": "1", "Name": "Movie", "Type": "Movie", "People": [{"Name": "Robert De Niro", "Type": "Actor"}]}, library)]
    people = library.build_local_search({"local_collection_search": {"sort_by": "release.desc", "any": {"actor": "Robert De Niro"}}})
    assert library.get_rating_keys("library_search", people) == [("1", "ratingKey")]
    assert session.calls == []
    tracks = library.build_local_search({"local_collection_search": {"sort_by": "title.asc", "all": [{"any": {"audio_language": "en"}}]}})
    assert library.get_rating_keys("library_search", tracks) == [("1", "ratingKey")]
    assert library.get_rating_keys("library_search", tracks) == [("1", "ratingKey")]
    assert len(session.calls) == 1


def test_local_search_reports_scan_progress_and_checkpoints(monkeypatch):
    logger = MagicMock()
    monkeypatch.setattr(browser_module, "logger", logger)
    monkeypatch.setattr(browser_module, "PAGE_SIZE", 2)
    library = _library(MediaBrowserClient(_server(), session=FakeSession([])))
    library.get_all = lambda: [MediaBrowserItem({"Id": str(i), "Name": f"Movie {i}", "Type": "Movie"}, library) for i in range(3)]
    assert len(list(library._local_search_items(require_media=False))) == 3
    assert [call.args[0] for call in logger.ghost.call_args_list] == ["Scanning: 1/3 Movie 0", "Scanning: 2/3 Movie 1", "Scanning: 3/3 Movie 2"]
    logger.info.assert_any_call("Scanned: 2/3")
    logger.info.assert_any_call("Scanned: 3/3")
    logger.exorcise.assert_called_once()


def test_local_search_clears_progress_on_detail_failure(monkeypatch):
    logger = MagicMock()
    monkeypatch.setattr(browser_module, "logger", logger)
    client = MediaBrowserClient(_server(), session=FakeSession([]))
    client.get_item = MagicMock(side_effect=Failed("Details failed"))
    library = _library(client)
    library.get_all = lambda: [MediaBrowserItem({"Id": "1", "Name": "Movie", "Type": "Movie"}, library)]
    with pytest.raises(Failed, match="Details failed"):
        list(library._local_search_items())
    logger.ghost.assert_called_once_with("Scanning: 1/1 Movie")
    logger.exorcise.assert_called_once()


def test_new_jellyfin_collection_is_locked_before_provider_refresh():
    session = FakeSession([FakeResponse({"Id": "collection"})])
    MediaBrowserClient(_server(), session=session).create_collection("Best of 2016")
    assert session.calls[0]["params"] == {"name": "Best of 2016", "isLocked": "true"}


@pytest.mark.parametrize("path", ["/collections/Best of 2016 [boxset]", r"C:\collections\Best of 2016 [boxset]"])
def test_recovers_provider_renamed_collection_using_original_folder(path):
    record = {"Id": "collection", "Name": "Best of the Best Collection", "Path": path, "ProviderIds": {"Tmdb": "wrong"}, "Overview": "Keep"}
    session = FakeSession([FakeResponse({"Items": [record], "TotalRecordCount": 1}), FakeResponse(None, status_code=204)])
    library = _library(MediaBrowserClient(_server(), session=session))
    collection = library._wrap_collection(record)
    library._collections = lambda: [collection]
    result = library.get_collection("Best of 2016")
    assert result.ratingKey == "collection"
    assert result.title == "Best of 2016"
    assert session.calls[-1]["json"] == {**record, "Name": "Best of 2016", "LockData": True, "ProviderIds": {}}
    assert library.get_collection("Best of 2016") is result
    assert len(session.calls) == 2


def test_renamed_collection_recovery_rejects_ambiguous_or_missing_folder_matches():
    library = _library(MediaBrowserClient(_server(), session=FakeSession([])))
    library._collections = lambda: [library._wrap_collection({"Id": str(i), "Name": "Wrong", "Path": f"/collections/{i}/Best of 2016 [boxset]"}) for i in range(2)]
    with pytest.raises(Failed, match="Multiple renamed collections"):
        library.get_collection("Best of 2016")
    with pytest.raises(Failed, match="not found"):
        library.get_collection("Best of 2017")


@pytest.mark.parametrize("kind", ["jellyfin", "emby"])
def test_dynamic_years_and_decades_match_native_production_years(kind):
    library = _library(MediaBrowserClient(_server(kind), session=FakeSession([])), kind=kind)
    years = [1989, 1990, 1999, 2000, None, 0, True, "unknown", 10000]
    library.get_all = lambda: [MediaBrowserItem({"Id": str(i), "Name": f"Movie {i}", "Type": "Movie", "ProductionYear": year, "MediaSources": [], "CriticRating": i}, library) for i, year in enumerate(years)]
    assert [(tag.key, tag.title) for tag in library.get_tags("decade")] == [("1980", "1980s"), ("1990", "1990s"), ("2000", "2000s")]
    assert [tag.key for tag in library.get_tags("year")] == ["1989", "1990", "1999", "2000"]
    search = library.build_local_search({"local_collection_search": {"sort_by": "critic_rating.desc", "limit": 100, "any": {"decade": "1990"}}})
    assert library.get_rating_keys("library_search", search) == [("2", "ratingKey"), ("1", "ratingKey")]
    search = library.build_local_search({"local_collection_search": {"sort_by": "title.asc", "any": {"year": "2000"}}})
    assert library.get_rating_keys("library_search", search) == [("3", "ratingKey")]


@pytest.mark.parametrize("kind", ["jellyfin", "emby"])
@pytest.mark.parametrize("prefix", ["", "episode."])
def test_resolution_dynamic_keys_match_default_selectors(kind, prefix):
    library = _library(MediaBrowserClient(_server(kind), session=FakeSession([])), kind=kind)
    resolutions = [("480", 720, 480), ("576", 720, 576), ("720", 1280, 720), ("1080", 1920, 800), ("2k", 2560, 1440), ("4k", 3840, 1600), ("8k", 7680, 4320)]
    items = [MediaBrowserItem({"Id": key, "Name": key, "Type": "Movie", "MediaSources": [{"MediaStreams": [{"Type": "Video", "Width": width, "Height": height}]}]}, library) for key, width, height in resolutions]
    items.append(MediaBrowserItem({"Id": "unknown", "Name": "Unknown", "Type": "Movie", "MediaSources": []}, library))
    library.get_all = MagicMock(return_value=items)
    assert {tag.key for tag in library.get_tags(prefix + "resolution")} == {key for key, _, _ in resolutions}
    if prefix:
        library.get_all.assert_called_with(builder_level="episode")
    for aliases, expected in [([480, 576, "sd"], {"480", "576"}), (["1080", "2k"], {"1080", "2k"}), (["4k", "8k"], {"4k", "8k"}), (["1080p"], {"1080"})]:
        search = library.build_local_search({"local_collection_search": {"sort_by": "title.asc", "any": {"resolution": aliases}}})
        assert {key for key, _ in library.get_rating_keys("library_search", search)} == expected


def test_resolution_discovery_includes_alternate_versions():
    library = _library(MediaBrowserClient(_server(), session=FakeSession([])))
    library.get_all = lambda: [
        MediaBrowserItem({"Id": "1", "Name": "Movie", "Type": "Movie", "MediaSources": [{"MediaStreams": [{"Type": "Video", "Width": 1920, "Height": 1080}]}, {"MediaStreams": [{"Type": "Video", "Width": 3840, "Height": 2160}]}]}, library)
    ]
    assert [tag.key for tag in library.get_tags("resolution")] == ["1080", "4k"]


@pytest.mark.parametrize("raw,expected", [("eng", "en"), ("fra", "fr"), ("fre", "fr"), ("deu", "de"), ("ger", "de"), ("ces", "cs"), ("cze", "cs"), ("zho", "zh"), ("chi", "zh"), (" EN ", "en"), ("fil", "fil"), ("und", "und")])
def test_language_defaults_use_canonical_codes_for_discovery_and_matching(raw, expected):
    from pathlib import Path

    from ruamel.yaml import YAML

    library = _library(MediaBrowserClient(_server(), session=FakeSession([])))
    library.get_all = lambda: [MediaBrowserItem({"Id": "1", "Name": "Movie", "Type": "Movie", "MediaStreams": [{"Type": "Audio", "Language": raw}]}, library)]
    assert [tag.key for tag in library.get_tags("audioLanguage")] == [expected]
    for code in (raw, expected):
        search = library.build_local_search({"local_collection_search": {"sort_by": "title.asc", "any": {"audio_language": code}}})
        assert library.get_rating_keys("library_search", search) == [("1", "ratingKey")]
    with Path("defaults/both/audio_language.yml").open() as handle:
        definition = next(iter(YAML(typ="safe").load(handle)["dynamic_collections"].values()))
    if expected != "und":
        assert expected in definition["include"]


@pytest.mark.parametrize("kind", ["jellyfin", "emby"])
@pytest.mark.parametrize("prefix", ["", "episode."])
def test_dynamic_track_languages_match_all_versions_and_external_subtitles(kind, prefix):
    library = _library(MediaBrowserClient(_server(kind), session=FakeSession([])), kind=kind)
    item = MediaBrowserItem(
        {
            "Id": "1",
            "Name": "Movie",
            "Type": "Movie",
            "MediaSources": [
                {"MediaStreams": [{"Type": "Audio", "Language": " ENG "}, {"Type": "Audio", "Language": "eng"}, {"Type": "Subtitle", "Language": "fra"}, {"Type": "Audio"}]},
                {"MediaStreams": [{"Type": "Audio", "Language": "deu"}, {"Type": "Subtitle", "Language": "jpn", "IsExternal": True}, {"Type": "Subtitle", "Language": " "}]},
            ],
        },
        library,
    )
    unknown = MediaBrowserItem({"Id": "2", "Name": "Unknown", "Type": "Movie", "MediaSources": []}, library)
    library.get_all = MagicMock(return_value=[item, unknown])
    for alias in ("audioLanguage", "audio_language"):
        assert [tag.key for tag in library.get_tags(prefix + alias)] == ["de", "en"]
    for alias in ("subtitleLanguage", "subtitle_language"):
        assert [(tag.key, tag.title) for tag in library.get_tags(prefix + alias)] == [("fr", "fr"), ("ja", "ja")]
    if prefix:
        library.get_all.assert_called_with(builder_level="episode")
    for selector in ({"audio_language": "eng"}, {"subtitle_language": "jpn"}, {"audio_language.not": "fra"}):
        search = library.build_local_search({"local_collection_search": {"sort_by": "title.asc", "all": selector}})
        assert library.get_rating_keys("library_search", search) == [("1", "ratingKey")]
    assert library.get_rating_keys("library_search", library.build_local_search({"all": {"audio_language": "zzz"}})) == []


def test_dynamic_languages_load_and_reuse_item_details():
    detail = {"Id": "1", "Name": "Movie", "Type": "Movie", "MediaStreams": [{"Type": "Audio", "Language": "eng"}, {"Type": "Subtitle", "Language": "fra", "IsExternal": True}]}
    session = FakeSession([FakeResponse(detail)])
    library = _library(MediaBrowserClient(_server(), session=session))
    library.get_all = lambda: [MediaBrowserItem({"Id": "1", "Name": "Movie", "Type": "Movie"}, library)]
    assert [tag.key for tag in library.get_tags("audioLanguage")] == ["en"]
    assert [tag.key for tag in library.get_tags("subtitleLanguage")] == ["fr"]
    assert len(session.calls) == 1


@pytest.mark.parametrize("kind", ["jellyfin", "emby"])
@pytest.mark.parametrize("tag", ["contentRating", "content_rating"])
def test_dynamic_content_ratings_discovery_and_collection_selection(kind, tag):
    library = _library(MediaBrowserClient(_server(kind), session=FakeSession([])), kind=kind)
    records = [{"Id": str(i), "Name": f"Movie {i}", "Type": "Movie", "OfficialRating": rating, "MediaSources": []} for i, rating in enumerate(["R", "PG", "PG-13", "R", None, ""])]
    library.get_all = lambda: [MediaBrowserItem(record, library) for record in records]
    assert [(tag.key, tag.title) for tag in library.get_tags(tag)] == [("PG", "PG"), ("PG-13", "PG-13"), ("R", "R")]
    definition = {"sort_by": "title.asc", "any": {"content_rating": ["PG"]}}
    search = library.build_local_search({"local_collection_search": definition})
    assert library.get_rating_keys("library_search", search) == [("1", "ratingKey")]
    other = library.build_local_search({"local_collection_search": {"sort_by": "title.asc", "all": {"content_rating.not": ["R", "PG"]}}})
    assert library.get_rating_keys("library_search", other) == [("2", "ratingKey")]


@pytest.mark.parametrize("kind", ["jellyfin", "emby"])
def test_dynamic_tags_use_native_library_values(kind):
    library = _library(MediaBrowserClient(_server(kind), session=FakeSession([])), kind=kind)
    library.get_all = lambda: [MediaBrowserItem({"Id": "1", "Name": "Movie", "Type": "Movie", "Genres": ["Drama", "Drama"], "Studios": [{"Name": "Studio"}], "ProductionLocations": ["Canada"]}, library)]
    for field, expected in [("genre", "Drama"), ("studio", "Studio"), ("country", "Canada")]:
        assert [(tag.key, tag.title) for tag in library.get_tags(field)] == [(expected, expected)]
    with pytest.raises(Failed, match="Dynamic collection tag 'unsupported' is not supported"):
        library.get_tags("unsupported")


class FakeSession:
    def __init__(self, responses):
        self.headers = {}
        self.verify = True
        self.calls = []
        self.responses = list(responses)

    def request(self, method, url, params=None, json=None, data=None, headers=None, timeout=None):
        self.calls.append({"method": method, "url": url, "params": params, "json": json, "data": data, "headers": headers, "timeout": timeout})
        response = self.responses.pop(0)
        if isinstance(response, Exception):
            raise response
        return response


@pytest.mark.parametrize("kind", ["jellyfin", "emby"])
@pytest.mark.parametrize("method", ["smart_filter", "smart_url", "smart_label"])
def test_builder_rejects_smart_options_before_server_requests(kind, method):
    from modules.builder import CollectionBuilder
    from modules.util import BuilderValidationError

    session = FakeSession([])
    library = _library(MediaBrowserClient(_server(kind), session=session), kind=kind)
    with pytest.raises(BuilderValidationError, match=f"{method} is not supported.*builder-based collection"):
        CollectionBuilder(None, None, "Newly Released", {method: {"any": {"unsupported_field": 90}}}, library=library)
    assert session.calls == []


@pytest.mark.parametrize("kind", ["jellyfin", "emby"])
@pytest.mark.parametrize("method", ["smart_filter", "smart_url", "smart_label"])
def test_builder_validates_smart_options_added_by_templates(monkeypatch, kind, method):
    from modules import builder as builder_module
    from modules.builder import CollectionBuilder
    from modules.util import BuilderValidationError

    monkeypatch.setattr(builder_module, "logger", FakeLogger())
    session = FakeSession([])
    library = _library(MediaBrowserClient(_server(kind), session=session), kind=kind)
    metadata = SimpleNamespace(apply_template=lambda *args: {method: {"any": {"unsupported_field": 90}}})
    with pytest.raises(BuilderValidationError, match=f"{method} is not supported.*builder-based collection"):
        CollectionBuilder(None, metadata, "Newly Released", {"template": {"name": "smart_filter"}}, library=library)
    assert session.calls == []


@pytest.mark.parametrize("kind", ["jellyfin", "emby"])
@pytest.mark.parametrize("error", [requests.ConnectionError("Connection reset by peer"), requests.Timeout("timed out"), requests.exceptions.ChunkedEncodingError("Connection broken: Connection reset by peer")])
def test_read_retries_transient_connection_errors(monkeypatch, kind, error):
    delays = []
    monkeypatch.setattr(browser_module.time, "sleep", delays.append)
    session = FakeSession([error, FakeResponse({"Items": [], "TotalRecordCount": 0})])
    client = MediaBrowserClient(_server(kind), session=session)
    assert client.items({"includeItemTypes": "BoxSet"}) == []
    assert delays == [1]
    assert session.calls[0] == session.calls[1]


@pytest.mark.parametrize("error", [requests.ConnectionError("reset"), requests.exceptions.ChunkedEncodingError("reset")])
def test_read_connection_retries_are_bounded(monkeypatch, error):
    delays = []
    monkeypatch.setattr(browser_module.time, "sleep", delays.append)
    session = FakeSession([error for _ in range(3)])
    client = MediaBrowserClient(_server("emby"), session=session)
    with pytest.raises(Failed, match="GET /Items failed: reset"):
        client.items({})
    assert len(session.calls) == 3
    assert delays == [1, 2]


@pytest.mark.parametrize("method", ["add_collection_items", "remove_collection_items"])
@pytest.mark.parametrize("error", [requests.ConnectionError("reset"), requests.Timeout("timeout")])
@pytest.mark.parametrize("kind", ["jellyfin", "emby"])
def test_native_membership_retries_only_failed_batch(monkeypatch, kind, method, error):
    delays = []
    monkeypatch.setattr(browser_module.time, "sleep", delays.append)
    session = FakeSession([FakeResponse(None, status_code=204), error, FakeResponse(None, status_code=204)])
    client = MediaBrowserClient(_server(kind), session=session)
    getattr(client, method)("collection", [str(i) for i in range(101)])
    assert len(session.calls) == 3
    assert session.calls[1] == session.calls[2]
    assert session.calls[1]["params"] == {"ids": "100"}
    assert delays == [1]


@pytest.mark.parametrize("kind", ["jellyfin", "emby"])
def test_native_membership_retry_limit_preserves_failure(monkeypatch, kind):
    delays = []
    monkeypatch.setattr(browser_module.time, "sleep", delays.append)
    session = FakeSession([requests.ConnectionError("reset") for _ in range(3)])
    with pytest.raises(Failed, match="POST /Collections/collection/Items failed: reset"):
        MediaBrowserClient(_server(kind), session=session).add_collection_items("collection", ["1"])
    assert len(session.calls) == 3
    assert delays == [1, 2]


@pytest.mark.parametrize("error", [requests.exceptions.SSLError("certificate"), requests.RequestException("invalid request"), FakeResponse({}, status_code=400)])
@pytest.mark.parametrize("kind", ["jellyfin", "emby"])
def test_native_membership_does_not_retry_nontransient_errors(monkeypatch, kind, error):
    delays = []
    monkeypatch.setattr(browser_module.time, "sleep", delays.append)
    session = FakeSession([error])
    with pytest.raises(Failed):
        MediaBrowserClient(_server(kind), session=session).add_collection_items("collection", ["1"])
    assert len(session.calls) == 1
    assert delays == []


@pytest.mark.parametrize("kind", ["jellyfin", "emby"])
def test_native_collection_creation_recovers_lost_response(monkeypatch, kind):
    delays = []
    monkeypatch.setattr(browser_module.time, "sleep", delays.append)
    session = FakeSession([requests.ConnectionError("reset"), FakeResponse({"Items": [{"Id": "saved", "Name": "Example"}], "TotalRecordCount": 1})])
    assert MediaBrowserClient(_server(kind), session=session).create_collection("Example") == {"Id": "saved"}
    assert [call["method"] for call in session.calls] == ["POST", "GET"]
    assert delays == [1]


@pytest.mark.parametrize("kind", ["jellyfin", "emby"])
def test_creation_retries_after_confirming_no_matching_collection(monkeypatch, kind):
    monkeypatch.setattr(browser_module.time, "sleep", lambda _: None)
    session = FakeSession([requests.ConnectionError("reset"), FakeResponse({"Items": [], "TotalRecordCount": 0}), FakeResponse({"Id": "new"})])
    assert MediaBrowserClient(_server(kind), session=session).create_collection("Example") == {"Id": "new"}
    assert session.calls[0] == session.calls[2]


def test_creation_recovery_refuses_ambiguous_matches(monkeypatch):
    monkeypatch.setattr(browser_module.time, "sleep", lambda _: None)
    session = FakeSession([requests.ConnectionError("reset"), FakeResponse({"Items": [{"Id": str(i), "Name": "Example"} for i in range(2)], "TotalRecordCount": 2})])
    with pytest.raises(Failed, match="multiple collections match"):
        MediaBrowserClient(_server("emby"), session=session).create_collection("Example")
    assert len(session.calls) == 2


@pytest.mark.parametrize("status", [204, 404])
def test_item_deletion_retries_and_accepts_already_deleted_item(monkeypatch, status):
    delays = []
    monkeypatch.setattr(browser_module.time, "sleep", delays.append)
    session = FakeSession([requests.ConnectionError("reset"), FakeResponse(None, status_code=status)])
    MediaBrowserClient(_server("emby"), session=session).delete_item("123")
    assert session.calls[0] == session.calls[1]
    assert delays == [1]


def test_item_deletion_does_not_hide_initial_not_found():
    session = FakeSession([FakeResponse({}, status_code=404)])
    with pytest.raises(Failed, match="returned 404"):
        MediaBrowserClient(_server("emby"), session=session).delete_item("123")


def test_creation_lookup_failure_does_not_replay_creation(monkeypatch):
    monkeypatch.setattr(browser_module.time, "sleep", lambda _: None)
    session = FakeSession([requests.ConnectionError("reset")])
    client = MediaBrowserClient(_server("emby"), session=session)
    client.items = MagicMock(side_effect=Failed("lookup unavailable"))
    with pytest.raises(Failed, match="lookup unavailable"):
        client.create_collection("Example")
    assert len(session.calls) == 1


def test_shared_request_policy_retries_item_metadata_without_opt_in(monkeypatch):
    monkeypatch.setattr(browser_module.time, "sleep", lambda _: None)
    session = FakeSession([requests.ConnectionError("reset"), FakeResponse(None, status_code=204)])
    client = MediaBrowserClient(_server("emby"), session=session)
    client.request("POST", "/Items/123", json_body={"Name": "Example"})
    assert session.calls[0] == session.calls[1]


def test_creation_retries_remain_bounded(monkeypatch):
    delays = []
    monkeypatch.setattr(browser_module.time, "sleep", delays.append)
    session = FakeSession([requests.ConnectionError("reset"), FakeResponse({"Items": [], "TotalRecordCount": 0}), requests.ConnectionError("reset"), FakeResponse({"Items": [], "TotalRecordCount": 0}), requests.ConnectionError("reset")])
    with pytest.raises(Failed, match="POST /Collections failed"):
        MediaBrowserClient(_server("emby"), session=session).create_collection("Example")
    assert [call["method"] for call in session.calls] == ["POST", "GET", "POST", "GET", "POST"]
    assert delays == [1, 2]


def test_emby_creation_continues_after_membership_retry(monkeypatch):
    delays = []
    monkeypatch.setattr(browser_module.time, "sleep", delays.append)
    session = FakeSession([FakeResponse({"Id": "collection"}), requests.ConnectionError("reset"), FakeResponse(None, status_code=204), FakeResponse(None, status_code=204)])
    client = MediaBrowserClient(_server("emby"), session=session)
    assert client.create_collection("480 Movies", item_ids=[str(i) for i in range(201)]) == {"Id": "collection"}
    assert session.calls[0]["url"].endswith("/Collections")
    assert session.calls[1] == session.calls[2]
    assert session.calls[3]["params"] == {"ids": "200"}
    assert delays == [1]


@pytest.mark.parametrize(
    "method,error",
    [
        ("POST", requests.ConnectionError("reset")),
        ("POST", requests.exceptions.ChunkedEncodingError("reset")),
        ("DELETE", requests.Timeout("timeout")),
        ("GET", requests.exceptions.SSLError("certificate")),
        ("GET", requests.RequestException("invalid request")),
    ],
)
def test_unsafe_or_nontransient_requests_are_not_retried(monkeypatch, method, error):
    delays = []
    monkeypatch.setattr(browser_module.time, "sleep", delays.append)
    session = FakeSession([error])
    with pytest.raises(Failed):
        MediaBrowserClient(_server("emby"), session=session).request(method, "/Items")
    assert len(session.calls) == 1
    assert delays == []


def _server(kind="jellyfin", **overrides):
    values = {"url": "http://media:8096", "token": "token", "name": "Cinema", "user_id": "user-1"}
    values.update(overrides)
    return JellyfinMediaServer(**values) if kind == "jellyfin" else EmbyMediaServer(**values)


def _library(client, kind="jellyfin", **overrides):
    library_class = Jellyfin if kind == "jellyfin" else Emby
    library = library_class.__new__(library_class)
    library.server = overrides.get("server") or _server(kind)
    library.client = client
    library.url = library.server.url
    library.library_id = "lib-1"
    library.is_movie = True
    library.is_show = False
    library.type = "Movie"
    library.name = "Films"
    library.timeout = library.server.timeout
    library.stats = {"deleted": 0}
    library.config = type("Config", (), {"notify": lambda *args, **kwargs: None, "notify_delete": lambda *args, **kwargs: None})()
    library.filter_attr_cache = {}
    library.movie_rating_key_map = {}
    library.show_rating_key_map = {}
    library.imdb_rating_key_map = {}
    library.movie_map = {}
    library.show_map = {}
    library.imdb_map = {}
    library.plex_map_levels = set()
    library._all_items = []
    return library


@pytest.mark.parametrize("kind", ["jellyfin", "emby"])
def test_library_pilots_selects_season_one_episode_one_and_skips_missing(kind):
    client = MagicMock()
    library = _library(client, kind=kind)
    library.is_movie, library.is_show, library.type = False, True, "Show"
    show = MediaBrowserItem({"Id": "show", "Name": "Show", "Type": "Series"}, library)
    show_without_season = MediaBrowserItem({"Id": "empty", "Name": "Empty", "Type": "Series"}, library)
    show_without_pilot = MediaBrowserItem({"Id": "no-pilot", "Name": "No Pilot", "Type": "Series"}, library)
    client.items.side_effect = [
        [
            {"Id": "season-2", "Name": "Season 2", "Type": "Season", "IndexNumber": 2},
            {"Id": "season-1", "Name": "Season 1", "Type": "Season", "IndexNumber": 1},
        ],
        [
            {"Id": "episode-2", "Name": "Episode 2", "Type": "Episode", "IndexNumber": 2},
            {"Id": "pilot", "Name": "Pilot", "Type": "Episode", "IndexNumber": 1},
        ],
        [],
        [{"Id": "no-pilot-season-1", "Name": "Season 1", "Type": "Season", "IndexNumber": 1}],
        [{"Id": "no-pilot-episode-2", "Name": "Episode 2", "Type": "Episode", "IndexNumber": 2}],
    ]
    library.get_all = MagicMock(return_value=[show, MediaBrowserItem({"Id": "child", "Type": "Episode"}, library), show_without_season, show_without_pilot])

    assert library.get_rating_keys("library_pilots", "episode") == [("pilot", "ratingKey")]
    assert [call.args[0]["parentId"] for call in client.items.call_args_list] == ["show", "season-1", "empty", "no-pilot", "no-pilot-season-1"]


def test_jellyfin_and_emby_are_registered_with_scored_capabilities():
    assert media_server_class("jellyfin") is JellyfinMediaServer
    assert media_server_class("emby") is EmbyMediaServer
    for matrix in (JELLYFIN_CAPABILITIES, EMBY_CAPABILITIES):
        assert {capability for capability, _status in matrix.items()} == set(Capability)
        assert matrix.support(Capability.UPLOAD_POSTER) is Support.FULL
        assert matrix.support(Capability.UPLOAD_OVERLAY) is Support.FULL
        assert matrix.support(Capability.CREATE_PLAYLIST) is Support.FULL
        assert matrix.support(Capability.GET_ITEM_LABELS) is Support.FULL
        assert matrix.support(Capability.NATIVE_SMART_COLLECTIONS) is Support.NONE
        assert matrix.support(Capability.PARSE_SMART_FILTER) is Support.NONE
        assert matrix.support(Capability.UPLOAD_THEME_SONG) is Support.NONE
    server = build_media_server("Cinema", {"type": "jellyfin", "url": "http://media:8096/", "token": "token", "user": "user-9"})
    assert isinstance(server, JellyfinMediaServer)
    assert server.url == "http://media:8096"
    assert server.user_id == "user-9"
    emby = build_media_server("Theater", {"type": "emby", "url": "http://emby:8096", "token": "token"})
    assert isinstance(emby, EmbyMediaServer)
    assert emby.user_id is None
    with pytest.raises(Failed, match="not supported"):
        build_media_server("Other", {"type": "kodi", "url": "http://media", "token": "token"})


def test_client_pages_items_and_picks_an_administrator():
    session = FakeSession(
        [
            FakeResponse([{"Id": "guest", "Policy": {"IsAdministrator": False}}, {"Id": "admin", "Policy": {"IsAdministrator": True}}]),
            FakeResponse({"Items": [{"Id": "movie-1"}], "TotalRecordCount": 2}),
            FakeResponse({"Items": [{"Id": "movie-2"}], "TotalRecordCount": 2}),
        ]
    )
    client = MediaBrowserClient(_server(user_id=None), session=session)
    rows = client.items({"includeItemTypes": "Movie"}, limit=None)
    assert client.user_id == "admin"
    assert [row["Id"] for row in rows] == ["movie-1", "movie-2"]
    assert session.calls[1]["params"]["startIndex"] == 0
    assert session.calls[2]["params"]["startIndex"] == 1
    assert session.calls[2]["params"]["userId"] == "admin"
    assert session.headers["X-Emby-Token"] == "token"


@pytest.mark.parametrize("kind,expected", [("jellyfin", 'MediaBrowser Token="token"'), ("emby", None)])
def test_client_sends_the_authorization_header_to_jellyfin_only(monkeypatch: pytest.MonkeyPatch, kind: str, expected: str | None) -> None:
    # Jellyfin 12 no longer reads X-Emby-Token by default, so a Jellyfin server also gets `Authorization: MediaBrowser Token="..."`. Emby requests are unchanged.
    sent: list[requests.PreparedRequest] = []

    def send(_session: requests.Session, request: requests.PreparedRequest, **_kwargs: object) -> FakeResponse:
        sent.append(request)
        return FakeResponse({})

    monkeypatch.setattr(requests.Session, "send", send)
    client = MediaBrowserClient(_server(kind))
    client.session.trust_env = False  # a matching netrc entry would replace the Authorization header under test
    client.request("GET", "/System/Info")
    client.upload_image("movie-1", "Primary", b"poster", "image/png")
    client.session.get("https://images.example.invalid/poster.png")
    assert [request.headers.get("Authorization") for request in sent[:2]] == [expected] * 2
    assert [request.headers["X-Emby-Token"] for request in sent[:2]] == ["token"] * 2
    assert sent[1].headers["Content-Type"] == "image/png"
    assert sent[2].headers.get("Authorization") is None
    assert sent[2].headers.get("X-Emby-Token") is None


@pytest.mark.parametrize("kind", ["jellyfin", "emby"])
@pytest.mark.parametrize("exists", [True, False])
def test_builder_adds_to_collection_by_title(monkeypatch, kind, exists):
    from modules import builder as builder_module
    from tests.factories import make_builder

    monkeypatch.setattr(builder_module, "logger", FakeLogger())
    record = {"Id": "col-trek", "Name": "Star Trek Stuff", "Type": "BoxSet"}
    responses = [FakeResponse({"Items": [record] if exists else [], "TotalRecordCount": int(exists)})]
    seeded_creation = kind == "emby" and not exists
    if seeded_creation:
        # The new collection is fetched once so it can join the loaded collection listing.
        responses.extend([FakeResponse({"Id": "col-trek"}), FakeResponse(record)])
    elif not exists:
        responses.extend([FakeResponse({"Id": "col-trek"}), FakeResponse(record)])
    if not seeded_creation:
        responses.append(FakeResponse(None, status_code=204))
    session = FakeSession(responses)
    library = _library(MediaBrowserClient(_server(kind), session=session), kind=kind)
    item = MediaBrowserItem({"Id": "movie-1", "Name": "The Wrath of Khan", "Type": "Movie"}, library)
    builder = make_builder(
        library=library,
        name="Star Trek Stuff",
        found_items=[item],
        limit=0,
        beginning_count=0,
        remove_item_map={},
        details={"changes_webhooks": False},
    )
    assert builder.add_to_collection() == (1, 0)
    write = session.calls[-2] if seeded_creation else session.calls[-1]
    assert write["method"] == "POST"
    assert write["url"].endswith("/Collections" if seeded_creation else "/Collections/col-trek/Items")
    assert write["params"]["ids"] == "movie-1"
    creations = [call for call in session.calls if call["url"].endswith("/Collections")]
    assert len(creations) == (0 if exists else 1)
    if creations:
        assert creations[0]["params"]["name"] == "Star Trek Stuff"
    if seeded_creation:
        assert creations[0]["params"] == {"name": "Star Trek Stuff", "ids": "movie-1"}
        assert len(session.calls) == 3
        assert library.get_collection("Star Trek Stuff").ratingKey == "col-trek"
    assert session.responses == []


def test_emby_collection_creation_includes_all_initial_members():
    session = FakeSession([FakeResponse({"Items": [], "TotalRecordCount": 0}), FakeResponse({"Id": "new"}), FakeResponse({"Id": "new", "Name": "Star Trek Stuff", "Type": "BoxSet"})])
    library = _library(MediaBrowserClient(_server("emby"), session=session), kind="emby")
    library.alter_collection(["558", "410", "348"], "Star Trek Stuff")
    assert session.calls[1]["params"] == {"name": "Star Trek Stuff", "ids": "558,410,348"}
    assert len(session.calls) == 3


def test_emby_blank_collection_reports_required_members():
    session = FakeSession([FakeResponse({"Items": [], "TotalRecordCount": 0})])
    library = _library(MediaBrowserClient(_server("emby"), session=session), kind="emby")
    with pytest.raises(Failed, match="requires initial members") as error:
        library.create_blank_collection("Empty")
    for text in ("separator collections", "placeholder_imdb_id", "placeholder_tmdb_movie", "placeholder_tvdb_show", "template_variables", "item present in this library"):
        assert text in str(error.value)
    assert len(session.calls) == 1


@pytest.mark.parametrize("kind", ["jellyfin", "emby"])
def test_collection_lookup_and_removal_accept_title_strings(kind):
    record = {"Id": "col-trek", "Name": "Star Trek Stuff", "Type": "BoxSet"}
    listing = {"Items": [record], "TotalRecordCount": 1}
    session = FakeSession([FakeResponse(listing), FakeResponse(listing), FakeResponse(None, status_code=204)])
    library = _library(MediaBrowserClient(_server(kind), session=session), kind=kind)
    assert library.get_collection("Star Trek Stuff").ratingKey == "col-trek"
    library.alter_collection(["movie-1"], "Star Trek Stuff", add=False)
    assert session.calls[-1]["method"] == "DELETE"
    assert session.calls[-1]["url"].endswith("/Collections/col-trek/Items")


@pytest.mark.parametrize("kind", ["jellyfin", "emby"])
@pytest.mark.parametrize("folders", [True, False])
@pytest.mark.parametrize("present", [True, False])
def test_collection_metadata_discovers_and_uploads_assets(tmp_path, monkeypatch, kind, folders, present):
    from modules import builder as builder_module
    from modules import library as library_module
    from modules import plex as plex_module
    from tests.factories import make_builder

    for module in (builder_module, library_module, plex_module):
        monkeypatch.setattr(module, "logger", FakeLogger())
    record = {"Id": "col-trek", "Name": "Star Trek Stuff", "Type": "BoxSet", "Tags": ["Kometa"]}
    reload_response = {"Items": [record], "TotalRecordCount": 1} if kind == "jellyfin" else record
    session = FakeSession(
        [FakeResponse(reload_response), FakeResponse(({"Items": [record], "TotalRecordCount": 1} if kind == "jellyfin" else record)), FakeResponse(None, status_code=204), FakeResponse(None, status_code=204), FakeResponse(None, status_code=204)]
    )
    library = _library(MediaBrowserClient(_server(kind), session=session), kind=kind)
    library.config.Cache = None
    library.collection_images = {}
    library.asset_folders = folders
    library.asset_depth = 1
    library.create_asset_folders = False
    library.show_missing_assets = True
    library.dimensional_asset_rename = False
    library.prioritize_assets = True
    library.download_url_assets = False
    library.asset_directory = [str(tmp_path)]
    library.collection_asset_directory = [str(tmp_path)]
    directory = tmp_path / "nested" / "Trek" if folders else tmp_path
    directory.mkdir(parents=True, exist_ok=True)
    if present:
        (directory / ("poster.jpg" if folders else "Trek.jpg")).write_bytes(b"poster")
        (directory / ("background.jpg" if folders else "Trek_background.jpg")).write_bytes(b"background")
    builder = make_builder(
        library=library,
        obj=library._wrap_collection(record),
        name="Star Trek Stuff",
        summaries={},
        details={"name_mapping": "Trek"},
        mapping_name="Star Trek Stuff",
        hub_priority=None,
        collection_asset_directory=[str(tmp_path)],
        collection_assets_configured=True,
        collection_logo=None,
        collection_square_art=None,
        url_theme=None,
        file_theme=None,
        posters={},
        backgrounds={},
        logos={},
        square_arts={},
    )
    updated = builder.update_details()
    assert ("Image" in updated) is present
    uploads = [call for call in session.calls if "/Images/" in call["url"]]
    assert len(uploads) == (2 if present else 0)
    if present:
        assert uploads[0]["url"].endswith("/Items/col-trek/Images/Primary")
        assert base64.b64decode(uploads[0]["data"], validate=True) == b"poster"
        assert uploads[1]["url"].endswith("/Items/col-trek/Images/Backdrop")
        assert base64.b64decode(uploads[1]["data"], validate=True) == b"background"


@pytest.mark.parametrize("kind", ["jellyfin", "emby"])
@pytest.mark.parametrize("image_type,content_type", [("Primary", "image/png"), ("Backdrop", "image/jpeg"), ("Logo", "image/webp")])
def test_image_upload_sends_base64_body(kind, image_type, content_type):
    content = bytes(range(256))
    session = FakeSession([FakeResponse(None, status_code=204)])
    client = MediaBrowserClient(_server(kind), session=session)
    client.upload_image("item-1", image_type, content, content_type)
    call = session.calls[0]
    assert call["method"] == "POST"
    assert call["url"].endswith(f"/Items/item-1/Images/{image_type}")
    assert call["headers"] == {"Content-Type": content_type}
    assert base64.b64decode(call["data"], validate=True) == content
    assert call["json"] is None


def test_emby_tmdb_builder_fetches_user_scoped_item_details(monkeypatch):
    from modules import builder as builder_module
    from tests.factories import make_builder

    monkeypatch.setattr(builder_module, "logger", FakeLogger())
    record = {"Id": "558", "Name": "Star Trek", "Type": "Movie", "ProviderIds": {"Tmdb": "152"}}
    session = FakeSession([FakeResponse(record)])
    library = _library(MediaBrowserClient(_server("emby"), session=session), kind="emby")
    library.movie_map = {152: ["558"]}
    builder = make_builder(library=library, libraries=[library], parts_collection=False, check_value_filter=lambda item: True)
    builder.filter_and_save_items([(152, "tmdb")])
    assert [item.ratingKey for item in builder.found_items] == ["558"]
    assert session.calls[0]["url"].endswith("/Users/user-1/Items/558")


def test_emby_item_read_discovers_user_when_unconfigured():
    session = FakeSession([FakeResponse([{"Id": "admin", "Policy": {"IsAdministrator": True}}]), FakeResponse({"Id": "558"})])
    client = MediaBrowserClient(_server("emby", user_id=None), session=session)
    assert client.get_item("558") == {"Id": "558"}
    assert session.calls[0]["url"].endswith("/Users")
    assert session.calls[1]["url"].endswith("/Users/admin/Items/558")


@pytest.mark.parametrize("kind", ["jellyfin", "emby"])
def test_metadata_update_uses_server_item_read_route(kind):
    session = FakeSession([FakeResponse({"Id": "558", "Name": "Star Trek", "Overview": "Old"}), FakeResponse(None, status_code=204)])
    client = MediaBrowserClient(_server(kind), session=session)
    client.update_item("558", {"Overview": "New"})
    read_path = "/Users/user-1/Items/558" if kind == "emby" else "/Items/558"
    assert session.calls[0]["url"].endswith(read_path)
    assert session.calls[1]["url"].endswith("/Items/558")
    assert session.calls[1]["method"] == "POST"
    assert session.calls[1]["json"] == {"Id": "558", "Name": "Star Trek", "Overview": "New"}


@pytest.mark.parametrize("kind,custom_sort", [("emby", "custom"), ("emby", "custom.desc"), ("emby", ["title.asc", "year.asc"]), ("jellyfin", ["title.asc", "year.asc"])])
def test_builder_skips_unsupported_collection_ordering(monkeypatch, kind, custom_sort):
    from modules import builder as builder_module
    from tests.factories import make_builder

    logger = FakeLogger()
    monkeypatch.setattr(builder_module, "logger", logger)
    monkeypatch.setattr(browser_module, "logger", logger)
    session = FakeSession([])
    library = _library(MediaBrowserClient(_server(kind), session=session), kind=kind)
    builder = make_builder(library=library, name="IMDb Lowest Rated", custom_sort=custom_sort)
    builder.sort_collection()
    assert session.calls == []
    assert len(logger.warning_messages) == 1
    assert "Custom item ordering is not supported" in logger.warning_messages[0]
    assert logger.error_messages == []


@pytest.mark.parametrize("kind", ["jellyfin", "emby"])
def test_overlay_plex_search_reports_unsupported_translation(monkeypatch, kind):
    from modules import builder as builder_module
    from tests.factories import make_builder

    monkeypatch.setattr(builder_module, "logger", FakeLogger())
    session = FakeSession([])
    library = _library(MediaBrowserClient(_server(kind), session=session), kind=kind)
    builder = make_builder(library=library, Type="Overlay", overlay=True)
    with pytest.raises(Failed, match="Unsupported local search field"):
        builder._plex("library_search", {"all": {"unsupported_field.regex": "Director.*Cut"}})
    assert session.calls == []


@pytest.mark.parametrize("kind", ["jellyfin", "emby"])
def test_local_overlay_resolution_selection_and_filters(monkeypatch, kind):
    from modules import builder as builder_module
    from tests.factories import make_builder

    monkeypatch.setattr(builder_module, "logger", FakeLogger())
    detail = {"Id": "558", "Name": "Example", "Type": "Movie", "MediaSources": [{"Path": "/Movies/Example.DV.HDR10+.mkv", "MediaStreams": [{"Type": "Video", "Width": 3840, "Height": 1600, "VideoRangeType": "DOVIWithHDR10", "DvProfile": 8}]}]}
    session = FakeSession([FakeResponse(detail)])
    library = _library(MediaBrowserClient(_server(kind), session=session), kind=kind)
    library.get_all = lambda: [MediaBrowserItem({"Id": "558", "Name": "Example", "Type": "Movie"}, library)]
    builder = make_builder(library=library, Type="Overlay", overlay=True, current_time=None, check_value_filter=lambda item: True, filters=[[("filepath.regex", [r"(?i)\bdv.HDR10\+"]), ("has_dolby_vision", True)]])
    del builder.check_filters
    builder._plex("library_search", {"all": {"any": {"resolution.regex": "(?i)2160|4k"}, "hdr": True}})
    method, search = builder.builders[0]
    ids = library.get_rating_keys(method, search)
    assert ids == [("558", "ratingKey")]
    builder.filter_and_save_items(ids)
    assert [item.ratingKey for item in builder.found_items] == ["558"]
    assert library.get_rating_keys(method, search) == ids
    assert len(session.calls) == 1


@pytest.mark.parametrize("kind", ["jellyfin", "emby"])
def test_local_overlay_search_does_not_guess_missing_metadata(kind):
    library = _library(MediaBrowserClient(_server(kind), session=FakeSession([])), kind=kind)
    item = MediaBrowserItem({"Id": "1", "Name": "Unknown", "Type": "Movie", "MediaSources": []}, library)
    assert library.check_filters(item, [("has_dolby_vision", False)], None) is False
    assert library.check_filters(item, [("filepath.not", "Director")], None) is False


@pytest.mark.parametrize("kind", ["jellyfin", "emby"])
@pytest.mark.parametrize("order,display_order", [("release", "PremiereDate"), ("alpha", "SortName"), ("title.asc", "SortName")])
def test_native_collection_display_order(kind, order, display_order):
    record = {"Id": "col-1", "Name": "Example", "Type": "BoxSet", "Overview": "Keep this"}
    session = FakeSession([FakeResponse(({"Items": [record], "TotalRecordCount": 1} if kind == "jellyfin" else record)), FakeResponse(None, status_code=204)])
    library = _library(MediaBrowserClient(_server(kind), session=session), kind=kind)
    collection = library._wrap_collection(record)
    assert library.collection_order_query(collection, order) is True
    assert session.calls[-1]["json"] == {**record, "DisplayOrder": display_order}
    assert collection.data["DisplayOrder"] == display_order
    assert library.collection_order_query(collection, order) is False
    assert len(session.calls) == 2
    assert collection.collectionSort == (0 if display_order == "PremiereDate" else 1)


@pytest.mark.parametrize("field,expected", [("added.asc", "DateCreated"), ("year.asc", "ProductionYear"), ("duration.asc", "Runtime"), ("content_rating.asc", "OfficialRating")])
def test_jellyfin_native_sort_runs_through_builder(monkeypatch, field, expected):
    from modules import builder as builder_module
    from tests.factories import make_builder

    monkeypatch.setattr(builder_module, "logger", FakeLogger())
    session = FakeSession([FakeResponse({"Items": [{"Id": "col-1", "Name": "Example"}], "TotalRecordCount": 1}), FakeResponse(None, status_code=204)])
    library = _library(MediaBrowserClient(_server(), session=session))
    collection = library._wrap_collection({"Id": "col-1", "Name": "Example"})
    make_builder(library=library, obj=collection, custom_sort=[field]).sort_collection()
    assert session.calls[-1]["json"]["DisplayOrder"] == expected


@pytest.mark.parametrize("kind,order", [("emby", "added.asc"), ("jellyfin", "unsupported.desc"), ("emby", "release.desc")])
def test_unsupported_display_order_does_not_mutate_members(kind, order):
    session = FakeSession([])
    library = _library(MediaBrowserClient(_server(kind), session=session), kind=kind)
    assert library.collection_order_query(library._wrap_collection({"Id": "col-1"}), order) is False
    assert session.calls == []


@pytest.mark.parametrize("kind", ["jellyfin", "emby"])
@pytest.mark.parametrize(
    "data,display,sort_title",
    [
        ({"Type": "Movie", "Name": "The Example", "SortName": "Example, The"}, "The Example", "Example, The"),
        ({"Type": "Series", "Name": "Example"}, "Example", "Example"),
        ({"Type": "Season", "Name": "Specials", "SeriesName": "Example", "IndexNumber": 0}, "Example Season 0", "Example Season 0"),
        ({"Type": "Episode", "Name": "Pilot", "SeriesName": "Example", "ParentIndexNumber": 1, "IndexNumber": 2}, "Example S01E02", "Example S01E02"),
        ({"Type": "Episode", "Name": "Unknown"}, "S00E00", "S00E00"),
    ],
)
def test_item_display_titles_do_not_query_server(kind, data, display, sort_title):
    session = FakeSession([])
    library = _library(MediaBrowserClient(_server(kind), session=session), kind=kind)
    item = MediaBrowserItem({"Id": "item-1", **data}, library)
    assert library.get_item_display_title(item) == display
    assert library.get_item_display_title(item, sort=True) == sort_title
    assert session.calls == []


@pytest.mark.parametrize("kind", ["jellyfin", "emby"])
def test_overlay_application_uses_native_tags_and_reuses_backup(tmp_path, monkeypatch, kind):
    from PIL import Image

    from modules import overlays as overlays_module
    from modules.overlays import Overlays

    logger = FakeLogger()
    monkeypatch.setattr(overlays_module, "logger", logger)
    record = {"Id": "558", "Name": "Example", "Type": "Movie", "ImageTags": {"Primary": "original"}, "Tags": []}
    applied = {**record, "ImageTags": {"Primary": "applied"}}
    tagged = {**applied, "Tags": ["Overlay"]}
    session = FakeSession([FakeResponse(record), FakeResponse(None, status_code=204), FakeResponse(applied), FakeResponse(applied), FakeResponse(None, status_code=204), FakeResponse(tagged), FakeResponse(None, status_code=204), FakeResponse(tagged)])
    library = _library(MediaBrowserClient(_server(kind), session=session), kind=kind)
    library.session = session
    library.overlay_backup = str(tmp_path / "backup")
    library.overlay_folder = str(tmp_path)
    library.remove_overlays = library.reapply_overlays = library.assets_for_all = False
    library.reset_overlays = None
    library.is_music = False
    library.asset_directory = library.collection_asset_directory = []
    library.asset_folders = False
    library.asset_depth = 0
    library.create_asset_folders = False
    library.plex_bulk_edit_batch_size = 0
    library.overlay_artwork_filetype = "png"
    library.overlay_artwork_quality = None
    downloads = []

    def download(title, url, path, **kwargs):
        downloads.append(url)
        path += ".png"
        Image.new("RGB", (10, 15), "red").save(path)
        return SimpleNamespace(location=path)

    library.config.Requests = SimpleNamespace(download_image=download)
    item = MediaBrowserItem(record, library)
    library._search_details = {item.ratingKey: item}
    library.get_all = lambda **kwargs: [item]
    library.search = lambda **kwargs: [item] if kwargs.get("label") in item.tags else []
    definition = SimpleNamespace(name="blur(2)", mapping_name="Blur", variables=[], updated=False, image=None, get_overlay_compare=lambda: "hash")
    engine = Overlays.__new__(Overlays)
    engine.library = library
    engine.cache = None
    engine.compile_overlays = lambda target_keys=None: ({item.ratingKey: (item, ["Blur"])}, {"Blur": definition})
    engine.run_overlays()
    engine.run_overlays()
    assert len(downloads) == 1
    assert item.tags == item.data["Tags"] == ["Overlay"]
    assert len(session.calls) == 8
    assert session.calls[4]["json"]["Tags"] == ["Overlay"]
    uploads = [call for call in session.calls if "/Images/Primary" in call["url"]]
    assert len(uploads) == 2
    for call in uploads:
        assert base64.b64decode(call["data"], validate=True).startswith(b"\x89PNG")
    assert logger.error_messages == []


@pytest.mark.parametrize("width,height,badge", [(428, 240, "480"), (720, 404, "480"), (640, 360, "480"), (720, 480, "480"), (720, 576, "576"), (1024, 432, "576"), (1280, 536, "720"), (1920, 800, "1080"), (3840, 1600, "2160")])
def test_resolution_overlay_categories_include_cropped_video(width, height, badge):
    library = _library(MediaBrowserClient(_server(), session=FakeSession([])))
    item = MediaBrowserItem({"Id": "1", "Name": "Cropped", "Type": "Movie", "MediaStreams": [{"Type": "Video", "Width": width, "Height": height}]}, library)
    assert library.check_filters(item, [("resolution.regex", [badge])], None)


def test_emby_removes_untagged_overlay_using_existing_backup(tmp_path, monkeypatch):
    from PIL import Image

    from modules import overlays as overlays_module
    from modules.overlays import Overlays

    logger = FakeLogger()
    monkeypatch.setattr(overlays_module, "logger", logger)
    record = {"Id": "558", "Name": "Example", "Type": "Movie", "Tags": [], "TagItems": []}
    session = FakeSession([FakeResponse(None, status_code=204), FakeResponse(record), FakeResponse(None, status_code=204)])
    library = _library(MediaBrowserClient(_server("emby"), session=session), kind="emby")
    library.overlay_backup = str(tmp_path / "backup")
    library.overlay_folder = str(tmp_path)
    library.remove_overlays = True
    library.is_music = False
    library.asset_directory = library.collection_asset_directory = []
    library.asset_folders = False
    library.asset_depth = 0
    library.create_asset_folders = False
    item = MediaBrowserItem(record, library)
    library.get_all = lambda **kwargs: [item]
    backup = tmp_path / "backup" / "558.jpg"
    backup.parent.mkdir()
    Image.new("RGB", (10, 15), "red").save(backup)
    original = backup.read_bytes()
    engine = Overlays.__new__(Overlays)
    engine.library = library
    engine.cache = None
    engine.run_overlays()
    assert base64.b64decode(session.calls[0]["data"], validate=True) == original
    assert len(session.calls) == 1
    assert not backup.exists()
    assert logger.error_messages == []


def test_emby_reads_and_preserves_native_tag_items():
    record = {"Id": "558", "Name": "Example", "Type": "Movie", "TagItems": [{"Name": "Keep", "Id": 1}, {"Name": "Overlay", "Id": 2}]}
    session = FakeSession([FakeResponse(record), FakeResponse(None, status_code=204)])
    library = _library(MediaBrowserClient(_server("emby"), session=session), kind="emby")
    item = MediaBrowserItem(record, library)
    assert item.tags == ["Keep", "Overlay"]
    library.edit_tags("label", item, remove_tags=["Overlay"], do_print=False)
    assert session.calls[-1]["json"]["TagItems"] == ["Keep"]
    assert session.calls[-1]["json"]["Tags"] == ["Keep"]


@pytest.mark.parametrize("kind", ["jellyfin", "emby"])
def test_forced_reload_does_not_queue_server_metadata_refresh(kind):
    session = FakeSession([FakeResponse({"Id": "558", "Name": "Fresh", "Type": "Movie"})])
    library = _library(MediaBrowserClient(_server(kind), session=session), kind=kind)
    item = MediaBrowserItem({"Id": "558", "Name": "Old", "Type": "Movie"}, library)
    library._search_details = {item.ratingKey: item}
    library.reload(item, force=True, exclude_elements=["Media", "Guids"])
    assert item.title == "Fresh"
    assert [call["method"] for call in session.calls] == ["GET"]
    assert library.reload(item).title == "Fresh"
    assert len(session.calls) == 1


@pytest.mark.parametrize("kind,field", [("jellyfin", "ForcedSortName"), ("emby", "SortName")])
def test_separator_sort_title_uses_server_write_field(kind, field):
    record = {"Id": "separator", "Name": "Award Collections", "Type": "BoxSet", "SortName": "award collections", "Overview": "Keep"}
    session = FakeSession([FakeResponse(record), FakeResponse(None, status_code=204)])
    if kind == "emby":
        session.responses.append(FakeResponse({**record, "ForcedSortName": "!100_!Award Collections", "SortName": "!100_!Award Collections", "LockedFields": ["SortName"]}))
    library = _library(MediaBrowserClient(_server(kind), session=session), kind=kind)
    item = MediaBrowserCollection(record, library)
    item.editSortTitle("!100_!Award Collections")
    assert session.calls[1]["json"][field] == "!100_!Award Collections"
    assert session.calls[1]["json"]["Overview"] == "Keep"
    item.apply({"Overview": "Updated"})
    assert item.titleSort == "!100_!Award Collections"


@pytest.mark.parametrize("role,prefix", [("Actor", "140"), ("Director", "150"), ("Producer", "160"), ("Writer", "170")])
@pytest.mark.parametrize("forced", [None, "", "Old sort title"])
def test_emby_people_sort_titles_replace_stale_forced_names(role, prefix, forced):
    record = {"Id": "people", "Name": f"Example ({role})", "Type": "BoxSet", "SortName": f"Example ({role})", "ForcedSortName": forced, "Overview": "Keep", "LockedFields": ["Overview"]}
    session = FakeSession([FakeResponse(record), FakeResponse(None, status_code=204)])
    library = _library(MediaBrowserClient(_server("emby"), session=session), kind="emby")
    item = MediaBrowserCollection(record, library)
    expected = f"!{prefix}_Example ({role})"
    session.responses.append(FakeResponse({**record, "ForcedSortName": expected, "SortName": expected, "LockedFields": ["Overview", "SortName"]}))
    item.editSortTitle(expected)
    payload = session.calls[1]["json"]
    assert payload["ForcedSortName"] == payload["SortName"] == expected
    assert payload["Name"] == record["Name"]
    assert payload["Overview"] == "Keep"
    assert payload["LockedFields"] == ["Overview", "SortName"]
    assert [call["method"] for call in session.calls] == ["GET", "POST", "GET"]
    item.apply({"Overview": "Later update"})
    assert item.titleSort == expected


def test_emby_sort_title_update_reports_server_reset_instead_of_success():
    record = {"Id": "people", "Name": "Christian Bale", "SortName": "Christian Bale", "ForcedSortName": "Christian Bale", "Type": "BoxSet", "LockedFields": ["Tags"]}
    session = FakeSession([FakeResponse(dict(record)), FakeResponse(None, status_code=204), FakeResponse(dict(record))])
    library = _library(MediaBrowserClient(_server("emby"), session=session), kind="emby")
    item = MediaBrowserCollection(record, library)
    with pytest.raises(Failed, match="Sort title.*was not retained"):
        item.editSortTitle("!140_Christian Bale")
    assert session.calls[1]["json"]["LockedFields"] == ["Tags", "SortName"]
    assert item.titleSort == "Christian Bale"


def test_emby_sort_lock_is_not_duplicated():
    record = {"Id": "people", "Name": "Person", "SortName": "Person", "Type": "BoxSet", "LockedFields": ["SortName", "Tags"]}
    expected = "!140_Person"
    saved = {**record, "SortName": expected, "ForcedSortName": expected}
    session = FakeSession([FakeResponse(record), FakeResponse(None, status_code=204), FakeResponse(saved)])
    library = _library(MediaBrowserClient(_server("emby"), session=session), kind="emby")
    MediaBrowserCollection(record, library).editSortTitle(expected)
    assert session.calls[1]["json"]["LockedFields"] == ["SortName", "Tags"]


@pytest.mark.parametrize("saved_title", ["!140_Toshiro Mifune", "!140_toshiro mifune", "!140_Toshiro\u0304 Mifune"])
def test_emby_sort_title_verification_accepts_accent_and_case_normalization(saved_title):
    record = {"Id": "people", "Name": "Toshirō Mifune", "SortName": "Toshiro Mifune", "Type": "BoxSet"}
    saved = {**record, "SortName": saved_title, "ForcedSortName": saved_title, "LockedFields": ["SortName"]}
    session = FakeSession([FakeResponse(dict(record)), FakeResponse(None, status_code=204), FakeResponse(saved)])
    library = _library(MediaBrowserClient(_server("emby"), session=session), kind="emby")
    item = MediaBrowserCollection(record, library)
    item.editSortTitle("!140_Toshirō Mifune")
    assert item.titleSort == saved_title


@pytest.mark.parametrize("saved_title", ["Toshiro Mifune", "!150_Toshiro Mifune", "!140_Other Person", None])
def test_emby_sort_title_verification_still_rejects_lost_prefix_or_wrong_name(saved_title):
    record = {"Id": "people", "Name": "Toshirō Mifune", "SortName": "Toshiro Mifune", "Type": "BoxSet"}
    saved = {**record, "SortName": saved_title, "ForcedSortName": saved_title}
    session = FakeSession([FakeResponse(dict(record)), FakeResponse(None, status_code=204), FakeResponse(saved)])
    library = _library(MediaBrowserClient(_server("emby"), session=session), kind="emby")
    with pytest.raises(Failed, match="was not retained"):
        MediaBrowserCollection(record, library).editSortTitle("!140_Toshirō Mifune")


@pytest.mark.parametrize("has_primary", [True, False])
def test_separator_missing_primary_overrides_matching_poster_cache(has_primary, monkeypatch):
    from modules import library as library_module
    from modules.poster import ImageData

    monkeypatch.setattr(library_module, "logger", FakeLogger())
    session = FakeSession([] if has_primary else [FakeResponse(None, status_code=204)])
    library = _library(MediaBrowserClient(_server(), session=session))
    library.config.Cache = MagicMock()
    library.image_table_name = "images_1"
    library.show_asset_not_needed = True
    image = ImageData("url_poster", "https://example.com/separator.jpg")
    library.config.Cache.query_image_map.return_value = ("", image.compare, "")
    item = MediaBrowserCollection({"Id": "separator", "Name": "Award Collections", "Type": "BoxSet", "ImageTags": {"Primary": "tag"} if has_primary else {}}, library)
    assert library.upload_images(item, poster=image)[0] is (not has_primary)
    assert len(session.calls) == (0 if has_primary else 1)
    if not has_primary:
        assert session.calls[0]["params"]["imageUrl"] == image.location


@pytest.mark.parametrize("kind", ["jellyfin", "emby"])
@pytest.mark.parametrize(
    "video,filter_key,expected",
    [
        ({"AspectRatio": "4:3"}, "aspect", True),
        ({"AspectRatio": "1.33:1"}, "aspect", True),
        ({"Width": 640, "Height": 480}, "aspect", True),
        ({"AspectRatio": "16:9"}, "aspect", False),
        ({"AspectRatio": "16:9"}, "aspect.gte", True),
        ({}, "aspect.not", False),
    ],
)
def test_aspect_collection_filters_use_native_video_metadata(kind, video, filter_key, expected):
    library = _library(MediaBrowserClient(_server(kind), session=FakeSession([])), kind=kind)
    item = MediaBrowserItem({"Id": "movie", "Type": "Movie", "MediaSources": [{"MediaStreams": [{"Type": "Video", **video}]}]}, library)
    assert library.check_filters(item, [(filter_key, 1.33)], None) is expected


@pytest.mark.parametrize("method", ["POST", "DELETE"])
def test_large_collection_membership_requests_are_batched(method):
    ids = [f"{index:032x}" for index in range(250)]
    session = FakeSession([FakeResponse(None, status_code=204) for _ in range(3)])
    client = MediaBrowserClient(_server(), session=session)
    change = client.add_collection_items if method == "POST" else client.remove_collection_items
    change("collection", iter(ids))
    batches = [call["params"]["ids"].split(",") for call in session.calls]
    assert [len(batch) for batch in batches] == [100, 100, 50]
    assert [item_id for batch in batches for item_id in batch] == ids
    assert all(call["method"] == method for call in session.calls)


def test_large_emby_collection_creation_batches_initial_members():
    ids = [f"{index:032x}" for index in range(250)]
    session = FakeSession([FakeResponse({"Id": "collection"}), FakeResponse(None, status_code=204), FakeResponse(None, status_code=204)])
    client = MediaBrowserClient(_server("emby"), session=session)
    assert client.create_collection("Aspect", item_ids=ids)["Id"] == "collection"
    batches = [call["params"]["ids"].split(",") for call in session.calls]
    assert [len(batch) for batch in batches] == [100, 100, 50]
    assert [item_id for batch in batches for item_id in batch] == ids


@pytest.mark.parametrize("kind", ["jellyfin", "emby"])
@pytest.mark.parametrize("field,date_field", [("release", "PremiereDate"), ("added", "DateCreated")])
def test_basic_released_smart_filter_becomes_local_collection(kind, field, date_field, monkeypatch):
    from datetime import timedelta

    from modules import builder as builder_module
    from modules.builder import CollectionBuilder

    monkeypatch.setattr(builder_module, "logger", FakeLogger())
    library = _library(MediaBrowserClient(_server(kind), session=FakeSession([])), kind=kind)
    now = datetime.now(timezone.utc)
    records = [
        {"Id": "older", date_field: (now - timedelta(days=40)).isoformat()},
        {"Id": "recent", date_field: (now - timedelta(days=2)).isoformat()},
        {"Id": "old", date_field: (now - timedelta(days=100)).isoformat()},
        {"Id": "future", date_field: (now + timedelta(days=3)).isoformat()},
        {"Id": "unknown"},
    ]
    items = [MediaBrowserItem({"Name": row["Id"], "Type": "Movie", "MediaSources": [], **row}, library) for row in records]
    library.get_all = lambda: items
    data = {"smart_filter": {"any": {field: 90}, "sort_by": f"{field}.desc", "limit": 1}}
    methods = {key: key for key in data}
    CollectionBuilder._adapt_local_smart_filter(library, data, methods)
    CollectionBuilder._validate_smart_server(library, methods)
    assert "smart_filter" not in data
    assert data["sync_mode"] == "sync"
    assert data["collection_order"] == "alpha"
    search = library.build_local_search(data["library_search"])
    assert library.get_rating_keys("library_search", search) == [("recent", "ratingKey")]


@pytest.mark.parametrize("kind", ["jellyfin", "emby"])
@pytest.mark.parametrize("sort_by,expected", [("title.asc", "title.asc"), ("release.asc", "release.asc"), ("added.asc", "added.asc"), ("release.desc", "alpha"), ("audience_rating.desc", "alpha")])
def test_rebuilt_smart_filter_uses_supported_display_order(kind, sort_by, expected, monkeypatch):
    from modules.builder import CollectionBuilder

    logger = FakeLogger()
    monkeypatch.setattr("modules.builder.logger", logger)
    monkeypatch.setattr(browser_module, "logger", logger)
    record = {"Id": "col-1", "Name": "Recent", "Type": "BoxSet", "DisplayOrder": "Other"}
    session = FakeSession([FakeResponse({"Items": [record], "TotalRecordCount": 1} if kind == "jellyfin" else record), FakeResponse(None, status_code=204)])
    library = _library(MediaBrowserClient(_server(kind), session=session), kind=kind)
    data = {"smart_filter": {"all": {"title": "Example"}, "sort_by": sort_by}}
    methods = {"smart_filter": "smart_filter"}
    CollectionBuilder._adapt_local_smart_filter(library, data, methods)
    expected = "alpha" if kind == "emby" and sort_by == "added.asc" else expected
    assert data["collection_order"] == expected
    assert library.collection_order_query(library._wrap_collection(record), data["collection_order"]) is True
    assert session.calls[-1]["json"]["DisplayOrder"] == {"alpha": "SortName", "title.asc": "SortName", "release.asc": "PremiereDate", "added.asc": "DateCreated"}[expected]
    assert not logger.warning_messages


@pytest.mark.parametrize("kind", ["jellyfin", "emby"])
def test_rebuilt_smart_filter_preserves_explicit_settings(kind, monkeypatch):
    from modules.builder import CollectionBuilder

    logger = FakeLogger()
    monkeypatch.setattr("modules.builder.logger", logger)
    monkeypatch.setattr(browser_module, "logger", logger)
    library = _library(MediaBrowserClient(_server(kind), session=FakeSession([])), kind=kind)
    data = {"Smart_Filter": {"all": {"title": "Example"}, "sort_by": "title.asc"}, "Sync_Mode": "append", "Collection_Order": "release.desc"}
    methods = {key.lower(): key for key in data}
    CollectionBuilder._adapt_local_smart_filter(library, data, methods)
    assert data[methods["sync_mode"]] == "append"
    assert data[methods["collection_order"]] == "release.desc"
    sort_items = MagicMock()
    monkeypatch.setattr(library, "sort_collection_items", sort_items)
    assert library.collection_order_query(library._wrap_collection({"Id": "col-1"}), data[methods["collection_order"]]) is False
    assert len(logger.warning_messages) == (0 if kind == "jellyfin" else 1)
    assert sort_items.call_count == (1 if kind == "jellyfin" else 0)
    assert library.client.session.calls == []


@pytest.mark.parametrize("kind", ["jellyfin", "emby"])
def test_rebuilt_smart_filter_preserves_settings_from_templates(kind, monkeypatch):
    from modules.builder import CollectionBuilder

    monkeypatch.setattr("modules.builder.logger", FakeLogger())
    library = _library(MediaBrowserClient(_server(kind), session=FakeSession([])), kind=kind)
    data = {"smart_filter": {"all": {"title": "Example"}}, "template": {"name": "settings"}}

    class Adapted(Exception):
        pass

    class Metadata:
        def apply_template(self, *args):
            return {"sync_mode": "append", "collection_order": "release.desc"}

        @property
        def language(self):
            # Stop after template expansion and adaptation, before unrelated validation.
            raise Adapted

    with pytest.raises(Adapted):
        CollectionBuilder(None, Metadata(), "Recent", data, library=library)
    assert data["sync_mode"] == "append"
    assert data["collection_order"] == "release.desc"
    assert library.client.session.calls == []


def test_new_episodes_is_skipped_on_movie_libraries_before_capability_validation():
    from modules.builder import CollectionBuilder
    from modules.util import NotScheduled

    library = _library(MediaBrowserClient(_server(), session=FakeSession([])))
    data = {"smart_filter": {"type": "episodes", "any": {"episode_air_date": 7}}, "run_definition": ["show"]}
    with pytest.raises(NotScheduled, match="run_definition"):
        CollectionBuilder._adapt_local_smart_filter(library, data, {key: key for key in data})


@pytest.mark.parametrize("kind", ["jellyfin", "emby"])
@pytest.mark.parametrize("role", ["actor", "director", "writer", "producer"])
def test_people_collections_resolve_tmdb_names_and_match_native_roles(kind, role, monkeypatch):
    from modules import builder as builder_module
    from modules.builder import CollectionBuilder
    from tests.factories import make_builder

    monkeypatch.setattr(builder_module, "logger", FakeLogger())
    library = _library(MediaBrowserClient(_server(kind), session=FakeSession([])), kind=kind)
    rows = [
        {"Id": "lower", "CommunityRating": 6.0, "People": [{"Id": "person", "Name": "Person One", "Type": role.capitalize()}]},
        {"Id": "higher", "CommunityRating": 9.0, "People": [{"Id": "person", "Name": "Person One", "Type": role.capitalize()}]},
        {"Id": "wrong-role", "CommunityRating": 10.0, "People": [{"Name": "Person One", "Type": "Actor" if role != "actor" else "Writer"}]},
        {"Id": "unknown", "CommunityRating": 10.0},
    ]
    items = [MediaBrowserItem({"Name": row["Id"], "Type": "Movie", "MediaSources": [], **row}, library) for row in rows]
    library.get_all = lambda: items
    assert [person.tag for person in getattr(items[0], f"{role}s")] == ["Person One"]
    data = {"smart_filter": {"any": {role: "tmdb"}, "sort_by": "audience_rating.desc", "limit": 1}}
    CollectionBuilder._adapt_local_smart_filter(library, data, {key: key for key in data})
    builder = make_builder(library=library, details={"tmdb_person": ["Person One"]})
    search = builder.build_filter("library_search", data["library_search"])
    assert library.get_rating_keys("library_search", search) == [("higher", "ratingKey")]
    assert data["library_search"]["local_collection_search"]["any"][role] == "tmdb"


def test_native_people_are_deduplicated_and_survive_partial_metadata_updates():
    library = _library(MediaBrowserClient(_server(), session=FakeSession([])))
    item = MediaBrowserItem(
        {
            "Id": "movie",
            "Type": "Movie",
            "People": [
                {"Id": "42", "Name": "Writer", "Type": "Writer"},
                {"Name": "Writer", "Type": "Writer"},
                {"Name": "", "Type": "Writer"},
                {"Name": "Producer", "Type": "Executive Producer"},
            ],
        },
        library,
    )
    assert [(person.id, person.tag) for person in item.writers] == [("42", "Writer")]
    assert [person.tag for person in item.producers] == ["Producer"]
    item.apply({"Overview": "Updated"})
    assert item.writers[0].tag == "Writer"


def test_library_builds_a_collection_and_uploads_images(tmp_path):
    poster = tmp_path / "poster.jpg"
    poster.write_bytes(b"jpeg")
    session = FakeSession(
        [
            FakeResponse({"Items": [], "TotalRecordCount": 0}),
            FakeResponse({"Id": "col-1"}),
            FakeResponse({"Id": "col-1", "Name": "Heat", "Type": "BoxSet"}),
            FakeResponse(None, status_code=204, content=b""),
            FakeResponse(None, status_code=204, content=b""),
            FakeResponse(None, status_code=204, content=b""),
        ]
    )
    library = _library(MediaBrowserClient(_server(), session=session))
    item = MediaBrowserItem({"Id": "movie-1", "Name": "Heat", "Type": "Movie", "ProviderIds": {"Tmdb": "550", "Imdb": "tt0113277"}}, library)

    created = library.create_blank_collection("Heat")
    assert isinstance(created, MediaBrowserCollection)
    assert created.ratingKey == "col-1"
    assert session.calls[1]["url"].endswith("/Collections")
    assert session.calls[1]["params"]["name"] == "Heat"
    assert session.calls[1]["params"]["parentId"] == "lib-1"

    library.alter_collection([item], created)
    assert session.calls[3]["method"] == "POST"
    assert session.calls[3]["url"].endswith("/Collections/col-1/Items")
    assert session.calls[3]["params"]["ids"] == "movie-1"

    library.upload_poster(item, str(poster))
    assert session.calls[4]["method"] == "POST"
    assert session.calls[4]["url"].endswith("/Items/movie-1/Images/Primary")
    assert base64.b64decode(session.calls[4]["data"], validate=True) == b"jpeg"
    assert session.calls[4]["headers"]["Content-Type"] == "image/jpeg"

    remote = "https://image.tmdb.org/poster.jpg"
    library.upload_poster(item, remote, url=True)
    assert session.calls[5]["url"].endswith("/Items/movie-1/RemoteImages/Download")
    assert session.calls[5]["params"] == {"type": "Primary", "imageUrl": remote}

    with pytest.raises(Failed, match="No dynamic collection filter"):
        library.create_smart_collection("Heat", "movie", "?type=1", False)


def test_provider_ids_playlist_entries_and_added_since(monkeypatch):
    monkeypatch.setattr(browser_module, "PAGE_SIZE", 1)
    session = FakeSession(
        [
            FakeResponse({"Items": [{"Id": "movie-1", "Name": "Heat", "Type": "Movie", "ProviderIds": {"Tmdb": "550", "Imdb": "tt0113277"}, "DateCreated": "2026-10-02T00:00:00Z"}], "TotalRecordCount": 1}),
            FakeResponse({"Id": "list-1"}),
            FakeResponse({"Id": "list-1", "Name": "Queue", "Type": "Playlist"}),
            FakeResponse({"Items": [{"Id": "movie-1", "PlaylistItemId": "entry-1", "Name": "Heat", "Type": "Movie"}]}),
            FakeResponse(None, status_code=204, content=b""),
            FakeResponse({"Items": [{"Id": "movie-1", "DateCreated": "2026-10-02T00:00:00Z"}], "TotalRecordCount": 2}),
            FakeResponse({"Items": [{"Id": "movie-old", "DateCreated": "2026-09-01T00:00:00Z"}], "TotalRecordCount": 2}),
        ]
    )
    library = _library(MediaBrowserClient(_server(), session=session))
    items = library.get_all()
    assert items[0].tmdb_id == 550
    assert items[0].imdb_id == "tt0113277"
    assert library.get_ids(items[0]) == (550, None, "tt0113277")
    library.map_guids(items)
    assert library.movie_map[550] == ["movie-1"]

    playlist = library.create_playlist("Queue", [items[0]])
    playlist.removeItems(items)
    assert session.calls[4]["method"] == "DELETE"
    assert session.calls[4]["params"]["entryIds"] == "entry-1"

    added = library.get_items_added_since(None, datetime(2026, 10, 1, tzinfo=timezone.utc))
    assert [item.ratingKey for item in added] == ["movie-1"]
    assert session.calls[5]["params"]["startIndex"] == 0
    assert session.calls[6]["params"]["startIndex"] == 1


def test_emby_library_edits_tags_and_refuses_a_music_library():
    session = FakeSession(
        [
            FakeResponse({"Id": "movie-1", "Name": "Heat", "Type": "Movie", "Tags": ["Old"], "LockedFields": []}),
            FakeResponse({"Id": "movie-1"}),
        ]
    )
    library = _library(MediaBrowserClient(_server("emby"), session=session), kind="emby")
    item = MediaBrowserItem({"Id": "movie-1", "Name": "Heat", "Type": "Movie", "Tags": ["Old"], "LockedFields": []}, library)
    assert library.edit_tags("label", item, add_tags=["Kometa"], do_print=False) == "Old, Kometa"
    assert session.calls[1]["json"]["Tags"] == ["Old", "Kometa"]
    assert "Tags" in session.calls[1]["json"]["LockedFields"]
    assert item.tags == ["Old", "Kometa"]
    with pytest.raises(Failed, match="Emby Error: Library type 'music'"):
        browser_module.kometa_library_type("music", "Emby")


def test_get_all_collections_returns_boxsets_and_can_filter_a_tag():
    session = FakeSession(
        [
            FakeResponse({"Items": [{"Id": "box-1", "Name": "Heat", "Type": "BoxSet", "Tags": ["Kometa"]}, {"Id": "box-2", "Name": "Other", "Type": "BoxSet", "Tags": []}], "TotalRecordCount": 2}),
            FakeResponse({"Items": [{"Id": "box-1", "Name": "Heat", "Type": "BoxSet", "Tags": ["Kometa"]}, {"Id": "box-2", "Name": "Other", "Type": "BoxSet", "Tags": []}], "TotalRecordCount": 2}),
        ]
    )
    library = _library(MediaBrowserClient(_server(), session=session))

    collections = library.get_all_collections()

    assert [collection.title for collection in collections] == ["Heat", "Other"]
    assert [collection.title for collection in library.get_all_collections(label="Kometa")] == ["Heat"]
    assert session.calls[0]["params"]["includeItemTypes"] == "BoxSet"


@pytest.mark.parametrize("kind", ["jellyfin", "emby"])
@pytest.mark.parametrize("sources,expected", [([], False), ([{}], False), ([{}, {}], True), (None, None)])
def test_duplicate_search_uses_known_media_sources(kind, sources, expected):
    library = _library(MediaBrowserClient(_server(kind), session=FakeSession([])), kind=kind)
    record = MediaBrowserItem({"Id": "1", "Name": "Movie", "Type": "Movie", "MediaSources": sources}, library)
    from modules.local_search import compile_selector

    metadata = library._search_metadata(record)
    for value in (True, False):
        assert compile_selector({"duplicate": value})(metadata) == (expected is value)


@pytest.mark.parametrize("kind", ["jellyfin", "emby"])
@pytest.mark.parametrize("condition", [{"duplicate": True}, {"versions.gt": 1}])
def test_duplicate_search_loads_sources_even_when_streams_are_present(kind, condition):
    detail = {"Id": "1", "Name": "Movie", "Type": "Movie", "MediaSources": [{"Id": "a"}, {"Id": "b"}]}
    session = FakeSession([FakeResponse(detail)])
    library = _library(MediaBrowserClient(_server(kind), session=session), kind=kind)
    library.get_all = lambda: [MediaBrowserItem({"Id": "1", "Name": "Movie", "Type": "Movie", "MediaStreams": []}, library)]
    search = library.build_local_search({"any": condition})
    assert library.get_rating_keys("library_search", search) == [("1", "ratingKey")]
    assert library.get_rating_keys("library_search", search) == [("1", "ratingKey")]
    assert len(session.calls) == 1


@pytest.mark.parametrize("kind", ["jellyfin", "emby"])
def test_typed_search_controls_sort_and_post_filters(kind):
    library = _library(MediaBrowserClient(_server(kind), session=FakeSession([])), kind=kind)
    library.get_all = lambda: [
        MediaBrowserItem(
            {"Id": str(i), "Name": f"Movie {i}", "Type": "Movie", "OfficialRating": "PG-13", "MediaSources": [{"MediaStreams": [{"Type": "Video", "Width": width, "Height": height, "Codec": "h264"}, {"Type": "Audio", "Channels": channels}]}]}, library
        )
        for i, width, height, channels in [(1, 1920, 1080, 2), (2, 3840, 2160, 6)]
    ]
    search = library.build_local_search({"validate": False, "sort_by": "channels.desc", "limit": 1, "any": {"video_codec": "h264", "content_rating": "R, PG-13"}})
    assert library.get_rating_keys("library_search", search) == [("2", "ratingKey")]
    candidate = library.get_all()[1]
    assert library.validate_local_filter("channels.gte", 6) == 6
    assert library.check_filters(candidate, [("channels.gte", 6), ("aspect.gt", 1.7)], datetime.now(timezone.utc))
    assert not library.check_filters(candidate, [("channels.gt", 6)], datetime.now(timezone.utc))


@pytest.mark.parametrize("kind", ["jellyfin", "emby"])
def test_validate_control_in_overlay_search(kind):
    library = _library(MediaBrowserClient(_server(kind), session=FakeSession([])), kind=kind)
    library.get_all = lambda: [MediaBrowserItem({"Id": "1", "Name": "Movie", "Type": "Movie", "OfficialRating": "PG-13"}, library)]
    search = library.build_local_search({"validate": False, "any": {"content_rating": "R, PG-13"}})
    assert library.get_rating_keys("library_search", search) == [("1", "ratingKey")]


@pytest.mark.parametrize("kind", ["jellyfin", "emby"])
def test_collection_selector_loads_membership_once(kind):
    library = _library(MediaBrowserClient(_server(kind), session=FakeSession([])), kind=kind)
    movie = MediaBrowserItem({"Id": "1", "Name": "Movie", "Type": "Movie"}, library)
    library.get_all = lambda: [movie]
    library.get_all_collections = MagicMock(return_value=[SimpleNamespace(title="Favorites")])
    library.get_collection_items = MagicMock(return_value=[movie])
    search = library.build_local_search({"any": {"collection": "Favorites"}})
    assert library.get_rating_keys("library_search", search) == [("1", "ratingKey")]
    assert library.get_rating_keys("library_search", search) == [("1", "ratingKey")]
    library.get_all_collections.assert_called_once()
    library.get_collection_items.assert_called_once()


@pytest.mark.parametrize("kind", ["jellyfin", "emby"])
@pytest.mark.parametrize("image_type", ["Primary", "Logo", "Banner", "Thumb"])
@pytest.mark.parametrize("error", [requests.ConnectionError("reset"), requests.Timeout("timeout")])
def test_fixed_image_upload_retries_identical_body(monkeypatch, kind, image_type, error):
    delays = []
    monkeypatch.setattr(browser_module.time, "sleep", delays.append)
    session = FakeSession([error, FakeResponse(None, status_code=204)])
    MediaBrowserClient(_server(kind), session=session).upload_image("49012", image_type, b"poster bytes", "image/png")
    assert session.calls[0] == session.calls[1]
    assert base64.b64decode(session.calls[1]["data"]) == b"poster bytes"
    assert delays == [1]


@pytest.mark.parametrize("kind", ["jellyfin", "emby"])
def test_poster_upload_retry_limit(monkeypatch, kind):
    delays = []
    monkeypatch.setattr(browser_module.time, "sleep", delays.append)
    session = FakeSession([requests.ConnectionError("reset") for _ in range(3)])
    with pytest.raises(Failed, match="POST /Items/49012/Images/Primary failed: reset"):
        MediaBrowserClient(_server(kind), session=session).upload_image("49012", "Primary", b"poster", "image/png")
    assert len(session.calls) == 3
    assert delays == [1, 2]


def test_backdrop_upload_is_not_replayed_after_lost_response(monkeypatch):
    monkeypatch.setattr(browser_module.time, "sleep", MagicMock())
    session = FakeSession([requests.ConnectionError("reset")])
    with pytest.raises(Failed):
        MediaBrowserClient(_server("emby"), session=session).upload_image("49012", "Backdrop", b"backdrop", "image/png")
    assert len(session.calls) == 1


@pytest.mark.parametrize("kind", ["jellyfin", "emby"])
def test_user_rating_write_preserves_fresh_playback_state(kind):
    state = {"Rating": 3, "IsFavorite": True, "Played": True, "PlayCount": 8, "PlaybackPositionTicks": 1234}
    session = FakeSession([FakeResponse({"Id": "1", "UserData": state}), FakeResponse(None, status_code=204)])
    client = MediaBrowserClient(_server(kind), session=session)
    result = client.update_user_data("1", {"Rating": 7.5})
    assert result == {**state, "Rating": 7.5}
    assert session.calls[1]["json"] == result
    assert session.calls[1]["url"].endswith("/Users/user-1/Items/1/UserData" if kind == "emby" else "/UserItems/1/UserData")


@pytest.mark.parametrize("kind", ["jellyfin", "emby"])
def test_split_versions_calls_native_endpoint_and_discards_stale_caches(kind):
    session = FakeSession([FakeResponse({"Id": "item-1", "Type": "Movie", "MediaSources": [{"Id": "a"}, {"Id": "b"}]}), FakeResponse(None, status_code=204)])
    library = _library(MediaBrowserClient(_server(kind), session=session), kind=kind)
    library._all_items = ["stale"]
    library._search_details = {"item-1": "stale"}
    library._media_details_loaded = {"item-1"}
    library._collection_search_memberships = {"item-1": ["Example"]}
    library.filter_attr_cache["stale"] = ["stale"]
    item = MediaBrowserItem({"Id": "item-1", "Type": "Movie", "Name": "Example"}, library)
    item.split()
    assert session.calls[-1]["method"] == "DELETE"
    assert session.calls[-1]["url"].endswith("/Videos/item-1/AlternateSources")
    assert library._all_items == []
    assert "_search_details" not in library.__dict__
    assert "_media_details_loaded" not in library.__dict__
    assert "_collection_search_memberships" not in library.__dict__
    assert library.filter_attr_cache == {}


def test_jellyfin_personal_rating_clear_never_sends_ignored_null():
    session = FakeSession([])
    with pytest.raises(Failed, match="Clearing numeric personal ratings"):
        MediaBrowserClient(_server("jellyfin"), session=session).update_user_data("item-1", {"Rating": None})
    assert session.calls == []


@pytest.mark.parametrize("kind", ["jellyfin", "emby"])
def test_native_rating_overlay_uses_stored_value_without_provider_calls(kind):
    session = FakeSession([])
    library = _library(MediaBrowserClient(_server(kind), session=session), kind=kind)
    item = MediaBrowserItem({"Id": "ep-1", "Type": "Episode", "CriticRating": 75}, library)
    assert library.fetch_overlay_value(item, f"{kind}_critic_rating") == 7.5
    assert session.calls == []


@pytest.mark.parametrize("kind", ["jellyfin", "emby"])
@pytest.mark.parametrize("episode_id", [None, "123"])
def test_tmdb_episode_metadata_uses_native_provider_id_with_position_fallback(kind, episode_id):
    library = _library(MediaBrowserClient(_server(kind), session=FakeSession([])), kind=kind)
    library.config = SimpleNamespace(TMDb=MagicMock())
    item = MediaBrowserItem({"Id": "episode", "Type": "Episode", "ProviderIds": {"Tmdb": episode_id}, "IndexNumber": 2, "ParentIndexNumber": 1}, library)
    if episode_id:
        library.config.TMDb.get_episode_by_id.side_effect = Failed("not found")
    assert library.get_tmdb_episode(item, 10) is library.config.TMDb.get_episode.return_value
    library.config.TMDb.get_episode.assert_called_once_with(10, 1, 2)
    if episode_id:
        library.config.TMDb.get_episode_by_id.assert_called_once_with(10, 123)


@pytest.mark.parametrize("kind", ["jellyfin", "emby"])
def test_item_critic_rating_facade_uses_kometa_scale_and_preserves_raw_api_value(kind):
    library = _library(MediaBrowserClient(_server(kind), session=FakeSession([])), kind=kind)
    item = MediaBrowserItem({"Id": "movie", "Type": "Movie", "CriticRating": 75}, library)
    assert item.rating == 7.5
    assert item.data["CriticRating"] == 75


@pytest.mark.parametrize("kind", ["jellyfin", "emby"])
def test_movie_provider_lookup_preserves_native_tvdb_id(kind):
    session = FakeSession([])
    library = _library(MediaBrowserClient(_server(kind), session=session), kind=kind)
    item = MediaBrowserItem({"Id": "movie", "Type": "Movie", "ProviderIds": {"Tmdb": "12", "Tvdb": "34", "Imdb": "tt56"}}, library)
    assert library.get_ids(item) == (12, 34, "tt56")
    assert session.calls == []


@pytest.mark.parametrize("kind", ["jellyfin", "emby"])
def test_prefetch_imdb_batches_provider_ids_for_jellyfin_and_emby(kind):
    session = FakeSession([])
    library = _library(MediaBrowserClient(_server(kind), session=session), kind=kind)
    library.config = SimpleNamespace(IMDb=MagicMock())
    movie = MediaBrowserItem({"Id": "movie", "Type": "Movie", "ProviderIds": {"Imdb": "tt1"}}, library)
    episode = MediaBrowserItem({"Id": "episode", "Type": "Episode", "ProviderIds": {"Imdb": "tt2"}}, library)
    library.prefetch_imdb([movie, episode], ratings=True, genres=True)
    library.config.IMDb.cache_library_ratings.assert_called_once_with(["tt1"])
    library.config.IMDb.cache_library_genres.assert_called_once_with(["tt1"])


@pytest.mark.parametrize("kind", ["jellyfin", "emby"])
@pytest.mark.parametrize("duplicate,expected", [(True, ["group"]), (False, ["single"])])
def test_duplicate_search_filters_actual_media_versions_before_split(kind, duplicate, expected):
    rows = [
        {"Id": "single", "Type": "Movie", "Name": "Single", "MediaSources": [{"Id": "single"}]},
        {"Id": "group", "Type": "Movie", "Name": "Grouped", "MediaSources": [{"Id": "group"}, {"Id": "alternate"}]},
        {"Id": "unknown", "Type": "Movie", "Name": "Unknown"},
    ]
    session = FakeSession([FakeResponse({"Items": rows, "TotalRecordCount": 3}), FakeResponse({"Id": "unknown", "Type": "Movie"})])
    library = _library(MediaBrowserClient(_server(kind), session=session), kind=kind)
    assert [item.ratingKey for item in library.search(duplicate=duplicate)] == expected
    assert all(call["method"] == "GET" for call in session.calls)


@pytest.mark.parametrize("kind", ["jellyfin", "emby"])
def test_split_rechecks_stale_group_and_never_deletes_single_version(kind):
    session = FakeSession([FakeResponse({"Id": "item-1", "Type": "Movie", "MediaSources": [{"Id": "item-1"}]})])
    library = _library(MediaBrowserClient(_server(kind), session=session), kind=kind)
    item = MediaBrowserItem({"Id": "item-1", "Type": "Movie", "MediaSources": [{"Id": "a"}, {"Id": "b"}]}, library)
    assert item.split() is False
    assert len(session.calls) == 1
    assert session.calls[0]["method"] == "GET"


@pytest.mark.parametrize("kind", ["jellyfin", "emby"])
def test_split_operation_only_sends_delete_for_a_verified_duplicate(kind, monkeypatch):
    from modules import operations as operations_module
    from modules.operations import Operations
    from tests.test_operations import make_title_test_library

    grouped = {"Id": "group", "Name": "Grouped", "Type": "Movie", "MediaSources": [{"Id": "group"}, {"Id": "alternate"}]}
    single = {"Id": "single", "Name": "Single", "Type": "Movie", "MediaSources": [{"Id": "single"}]}
    session = FakeSession([FakeResponse({"Items": [single, grouped], "TotalRecordCount": 2}), FakeResponse(grouped), FakeResponse(None, status_code=204)])
    native = _library(MediaBrowserClient(_server(kind), session=session), kind=kind)
    library = make_title_test_library([])
    library.server = native.server
    library.split_duplicates = True
    library.search.side_effect = native.search
    library.refresh_item_cache_and_mappings.return_value = []
    monkeypatch.setattr(operations_module, "logger", MagicMock())
    Operations(MagicMock(), library).run_operations()
    writes = [call for call in session.calls if call["method"] != "GET"]
    assert len(writes) == 1
    assert writes[0]["url"].endswith("/Videos/group/AlternateSources")
    assert "MediaSources" in session.calls[0]["params"]["fields"]
    library.refresh_item_cache_and_mappings.assert_called_once()


@pytest.mark.parametrize("kind", ["jellyfin", "emby"])
@pytest.mark.parametrize("status", [502, 503, 504, 520, 521, 522, 523, 524])
def test_read_retries_gateway_errors(monkeypatch, kind, status):
    delays = []
    monkeypatch.setattr(browser_module.time, "sleep", delays.append)
    session = FakeSession([FakeResponse(status_code=status), FakeResponse({"Id": "432"})])
    client = MediaBrowserClient(_server(kind), session=session)
    assert client.get_item("432") == {"Id": "432"}
    assert delays == [1]
    assert session.calls[0] == session.calls[1]


@pytest.mark.parametrize("kind", ["jellyfin", "emby"])
@pytest.mark.parametrize("status", [502, 520])
def test_gateway_retries_stop_after_three_attempts(monkeypatch, kind, status):
    delays = []
    monkeypatch.setattr(browser_module.time, "sleep", delays.append)
    session = FakeSession([FakeResponse(status_code=status) for _ in range(3)])
    with pytest.raises(Failed, match=f"returned {status}"):
        MediaBrowserClient(_server(kind), session=session).get_item("432")
    assert delays == [1, 2]
    assert len(session.calls) == 3


@pytest.mark.parametrize("method,status", [("POST", 502), ("GET", 400), ("GET", 401), ("GET", 404)])
def test_gateway_retry_does_not_repeat_writes_or_permanent_errors(monkeypatch, method, status):
    sleep = MagicMock()
    monkeypatch.setattr(browser_module.time, "sleep", sleep)
    session = FakeSession([FakeResponse(status_code=status)])
    with pytest.raises(Failed, match=f"returned {status}"):
        MediaBrowserClient(_server("emby"), session=session).request(method, "/Items/432")
    sleep.assert_not_called()
    assert len(session.calls) == 1


@pytest.mark.parametrize("kind", ["jellyfin", "emby"])
def test_child_catalog_reports_page_progress_and_is_reused(monkeypatch, kind):
    logger = FakeLogger()
    monkeypatch.setattr(browser_module, "logger", logger)
    session = FakeSession(
        [
            FakeResponse({"Items": [{"Id": "one", "Type": "Episode", "Name": "One"}], "TotalRecordCount": 2}),
            FakeResponse({"Items": [{"Id": "two", "Type": "Episode", "Name": "Two"}], "TotalRecordCount": 2}),
            FakeResponse({"Items": [], "TotalRecordCount": 0}),
        ]
    )
    library = _library(MediaBrowserClient(_server(kind), session=session), kind=kind)
    items = library.get_all(builder_level="episode")
    assert [item.ratingKey for item in items] == ["one", "two"]
    assert "Loaded: 1/2" in logger.info_messages
    assert "Loaded: 2/2" in logger.info_messages
    items.clear()
    assert len(library.get_all(builder_level="episode")) == 2
    assert len(session.calls) == 2
    assert library.get_all(builder_level="episode", load=True) == []
    assert len(session.calls) == 3
    assert library.get_all(builder_level="episode") == []
    assert len(session.calls) == 3


@pytest.mark.parametrize("kind", ["jellyfin", "emby"])
@pytest.mark.parametrize("level", [None, "episode"])
def test_show_without_media_sources_is_not_reloaded_for_each_aspect_filter(kind, level):
    from datetime import datetime, timezone

    session = FakeSession([FakeResponse({"Id": "show", "Type": "Series", "Name": "The 100"})])
    library = _library(MediaBrowserClient(_server(kind), session=session), kind=kind)
    item = MediaBrowserItem({"Id": "show", "Type": "Series", "Name": "The 100"}, library)
    library.get_all = lambda **kwargs: [item]
    assert list(library._local_search_items(builder_level=level)) == [item]
    for aspect in (1.33, 1.66, 1.78):
        library.reload(item)
        assert library.check_filters(item, [("aspect", aspect)], datetime.now(timezone.utc)) is False
    assert len(session.calls) == 1


@pytest.mark.parametrize("kind", ["jellyfin", "emby"])
def test_filter_detail_lookup_is_reused_when_media_fields_are_missing(kind):
    from datetime import datetime, timezone

    session = FakeSession([FakeResponse({"Id": "show", "Type": "Series", "Name": "Show"})])
    library = _library(MediaBrowserClient(_server(kind), session=session), kind=kind)
    item = MediaBrowserItem({"Id": "show", "Type": "Series", "Name": "Show"}, library)
    for aspect in (1.66, 1.78):
        assert library.check_filters(item, [("aspect", aspect)], datetime.now(timezone.utc)) is False
    assert len(session.calls) == 1


def test_direct_reload_seeds_detail_cache_before_local_search():
    detail = {"Id": "one", "Type": "Movie", "Name": "One", "MediaStreams": [{"Type": "Video", "Width": 1920, "Height": 1080}]}
    session = FakeSession([FakeResponse(detail)])
    library = _library(MediaBrowserClient(_server(), session=session))
    library.__dict__.pop("_search_details", None)
    first = MediaBrowserItem({"Id": "one", "Type": "Movie", "Name": "One"}, library)
    library.reload(first)
    summary = MediaBrowserItem({"Id": "one", "Type": "Movie", "Name": "One"}, library)
    library.get_all = lambda: [summary]
    found = list(library._local_search_items())
    assert found[0].data["MediaStreams"] == detail["MediaStreams"]
    assert len(session.calls) == 1


def _persistent_browser_library(tmp_path, monkeypatch, kind, responses, **server_options):
    from modules import cache as cache_module
    from modules.cache import Cache

    monkeypatch.setattr(cache_module, "logger", FakeLogger())
    server = _server(kind, **server_options)
    session = FakeSession(responses)
    library = _library(MediaBrowserClient(server, session=session), kind=kind, server=server)
    library.config.Cache = Cache(str(tmp_path / "native.yml"), 30)
    return library, session


@pytest.mark.parametrize("kind", ["jellyfin", "emby"])
def test_browser_catalog_and_details_survive_restart_and_share_fields(tmp_path, monkeypatch, kind):
    card = {"Id": "episode", "Type": "Episode", "Name": "One"}
    detail = {**card, "MediaStreams": [{"Type": "Audio", "Language": "eng"}, {"Type": "Subtitle", "Language": "fra"}]}
    library, session = _persistent_browser_library(tmp_path, monkeypatch, kind, [FakeResponse({"Items": [card], "TotalRecordCount": 1}), FakeResponse(detail)])
    assert [tag.key for tag in library.get_tags("episode.audioLanguage")] == ["en"]
    assert len(session.calls) == 2
    library.config.Cache.connection.close()

    other, session = _persistent_browser_library(tmp_path, monkeypatch, kind, [FakeResponse({"Items": [{"Id": "episode"}], "TotalRecordCount": 1})])
    assert [tag.key for tag in other.get_tags("episode.audioLanguage")] == ["en"]
    assert [tag.key for tag in other.get_tags("episode.subtitleLanguage")] == ["fr"]
    assert len(session.calls) == 1
    assert session.calls[0]["params"]["fields"] == ""
    assert session.calls[0]["params"]["enableUserData"] == "false"
    other.config.Cache.connection.close()


@pytest.mark.parametrize("kind", ["jellyfin", "emby"])
def test_persistent_browser_cache_expires_and_honors_forced_reads(tmp_path, monkeypatch, kind):
    library, session = _persistent_browser_library(tmp_path, monkeypatch, kind, [FakeResponse({"Items": [], "TotalRecordCount": 0}), FakeResponse({"Name": "Old"}), FakeResponse({"Name": "Fresh"}), FakeResponse({"Items": [], "TotalRecordCount": 0})])
    library.get_all(builder_level="episode")
    assert library._item_detail("one")["Name"] == "Old"
    assert library._item_detail("one")["Name"] == "Old"
    assert len(session.calls) == 2
    assert library._item_detail("one", force=True)["Name"] == "Fresh"
    library.get_all(builder_level="episode", load=True)
    assert len(session.calls) == 4
    with library.config.Cache.connection:
        library.config.Cache.connection.execute("UPDATE silo_response_cache SET saved_at = 0")
    library.config.Cache.connection.close()
    other, session = _persistent_browser_library(tmp_path, monkeypatch, kind, [FakeResponse({"Items": [], "TotalRecordCount": 0}), FakeResponse({"Name": "Expired"})])
    other.get_all(builder_level="episode")
    assert other._item_detail("one")["Name"] == "Expired"
    assert len(session.calls) == 2
    other.config.Cache.connection.close()


@pytest.mark.parametrize("kind", ["jellyfin", "emby"])
@pytest.mark.parametrize("changed", [{"user_id": "other"}, {"token": "other"}, {"url": "http://other"}, {"library_id": "other"}])
def test_persistent_browser_cache_is_scoped(tmp_path, monkeypatch, kind, changed):
    library, _ = _persistent_browser_library(tmp_path, monkeypatch, kind, [FakeResponse({"Items": [], "TotalRecordCount": 0})])
    library.get_all()
    library.config.Cache.connection.close()
    server_options = {key: value for key, value in changed.items() if key != "library_id"}
    other, session = _persistent_browser_library(tmp_path, monkeypatch, kind, [FakeResponse({"Items": [], "TotalRecordCount": 0})], **server_options)
    other.library_id = changed.get("library_id", other.library_id)
    other.get_all()
    assert len(session.calls) == 1
    other.config.Cache.connection.close()


@pytest.mark.parametrize("kind", ["jellyfin", "emby"])
@pytest.mark.parametrize("method,path", [("POST", "/Items/one"), ("DELETE", "/Videos/one/AlternateSources")])
def test_browser_writes_invalidate_persistent_catalogs_and_details(tmp_path, monkeypatch, kind, method, path):
    library, _ = _persistent_browser_library(tmp_path, monkeypatch, kind, [FakeResponse({"Items": [], "TotalRecordCount": 0}), FakeResponse({}, status_code=204)])
    library.get_all()
    cache, scope = library._persistent_catalog_cache()
    cache.update_native_response(scope, "item:one", {"Name": "Old"})
    library.client.request(method, path)
    assert cache.query_native_response(scope, "catalog:Movie") is None
    assert cache.query_native_response(scope, "item:one") is None
    cache.connection.close()


@pytest.mark.parametrize("kind", ["jellyfin", "emby"])
def test_collection_metadata_and_artwork_keep_persistent_media_cache(tmp_path, monkeypatch, kind):
    library, _ = _persistent_browser_library(
        tmp_path, monkeypatch, kind, [FakeResponse({"Items": [], "TotalRecordCount": 0}), FakeResponse({"Id": "box", "Type": "BoxSet", "Name": "Box"}), FakeResponse({}, status_code=204), FakeResponse({}, status_code=204)]
    )
    library.get_all()
    cache, scope = library._persistent_catalog_cache()
    cache.update_native_response(scope, "item:one", {"Name": "Media"})
    library.client.update_item("box", {"SortName": "Box"})
    library.client.request("POST", "/Items/box/Images/Primary")
    assert cache.query_native_response(scope, "catalog:Movie") == []
    assert cache.query_native_response(scope, "item:one") == {"Name": "Media"}
    cache.connection.close()


@pytest.mark.parametrize("kind", ["jellyfin", "emby"])
def test_nested_aspect_filters_reuse_episode_catalog_and_media_details(kind):
    from datetime import datetime, timezone

    rows = [
        {"Id": "one", "Type": "Episode", "SeriesId": "show", "SeasonId": "season", "MediaStreams": [{"Type": "Video", "AspectRatio": "4:3"}]},
        {"Id": "two", "Type": "Episode", "SeriesId": "show", "SeasonId": "season", "MediaStreams": [{"Type": "Video", "AspectRatio": "16:9"}]},
        {"Id": "other", "Type": "Episode", "SeriesId": "other-show", "SeasonId": "other-season", "MediaStreams": [{"Type": "Video", "AspectRatio": "16:9"}]},
    ]
    session = FakeSession([FakeResponse({"Items": rows, "TotalRecordCount": len(rows)})])
    library = _library(MediaBrowserClient(_server(kind), session=session), kind=kind)
    show = MediaBrowserItem({"Id": "show", "Type": "Series", "Name": "Andor"}, library)
    season = MediaBrowserItem({"Id": "season", "Type": "Season", "Name": "Season 1"}, library)
    for parent in (show, season):
        for aspect, expected in ((1.33, True), (1.78, True), (1.66, False)):
            assert library.check_filters(parent, [("episodes", {"aspect": aspect, "percentage": 50})], datetime.now(timezone.utc)) is expected
    assert len(session.calls) == 1


@pytest.mark.parametrize("kind", ["jellyfin", "emby"])
def test_nested_episode_parent_fallback_and_details_persist(tmp_path, monkeypatch, kind):
    from datetime import datetime, timezone

    row = {"Id": "one", "Type": "Episode", "Name": "One"}
    detail = {**row, "MediaStreams": [{"Type": "Video", "AspectRatio": "4:3"}]}
    library, session = _persistent_browser_library(tmp_path, monkeypatch, kind, [FakeResponse({"Items": [row], "TotalRecordCount": 1}), FakeResponse({"Items": [row], "TotalRecordCount": 1}), FakeResponse(detail)])
    parent = MediaBrowserItem({"Id": "show", "Type": "Series", "Name": "Show"}, library)
    for _ in range(2):
        assert library.check_filters(parent, [("episodes", {"aspect": 1.33})], datetime.now(timezone.utc)) is True
    assert len(session.calls) == 3
    library.config.Cache.connection.close()
    other, session = _persistent_browser_library(tmp_path, monkeypatch, kind, [FakeResponse({"Items": [{"Id": "one"}], "TotalRecordCount": 1})])
    parent = MediaBrowserItem({"Id": "show", "Type": "Series", "Name": "Show"}, other)
    assert other.check_filters(parent, [("episodes", {"aspect": 1.33})], datetime.now(timezone.utc)) is True
    assert len(session.calls) == 1
    other.config.Cache.connection.close()


@pytest.mark.parametrize("kind", ["jellyfin", "emby"])
def test_birthday_collection_misses_reuse_listing_even_with_force_search(kind):
    session = FakeSession([FakeResponse({"Items": [], "TotalRecordCount": 0}), FakeResponse({"Items": [{"Id": "new", "Name": "New", "Type": "BoxSet"}], "TotalRecordCount": 1})])
    library = _library(MediaBrowserClient(_server(kind), session=session), kind=kind)
    for name in ("Birthday", "Old Birthday", "Birthday", "Another Person"):
        with pytest.raises(Failed, match="not found"):
            library.get_collection(name, force_search=True)
    assert len(session.calls) == 1
    assert library.get_all_collections(load=True)[0].title == "New"
    assert library.get_collection("New").ratingKey == "new"
    assert len(session.calls) == 2


@pytest.mark.parametrize("kind", ["jellyfin", "emby"])
def test_collection_delete_invalidates_name_lookup_cache(kind):
    empty = {"Items": [], "TotalRecordCount": 0}
    session = FakeSession([FakeResponse({"Items": [{"Id": "one", "Name": "One", "Type": "BoxSet"}], "TotalRecordCount": 1}), FakeResponse(empty), FakeResponse({}, status_code=204), FakeResponse(empty)])
    library = _library(MediaBrowserClient(_server(kind), session=session), kind=kind)
    library.get_all = lambda: []
    collection = library.get_collection("One")
    library.delete(collection, notify=False)
    with pytest.raises(Failed, match="not found"):
        library.get_collection("One", force_search=True)
    assert len(session.calls) == 4


@pytest.mark.parametrize("request_logging", [True, False])
def test_native_request_logs_before_waiting_and_omits_credentials(monkeypatch, request_logging):
    logger = MagicMock()
    logger.log_requests = request_logging
    monkeypatch.setattr(browser_module, "logger", logger)
    clock = iter((10.0, 10.25))
    monkeypatch.setattr(browser_module.time, "monotonic", lambda: next(clock))
    log = logger.debug if request_logging else logger.trace
    session = FakeSession([])

    def request(*args, **kwargs):
        assert log.call_count == 1
        assert "Request: GET /Items" in log.call_args.args[0]
        return FakeResponse({}, status_code=204)

    session.request = request
    client = MediaBrowserClient(_server(), session=session)
    client.request("GET", "/Items", params={"limit": 200, "api_key": "private-value"}, headers={"Authorization": "private-value"}, json_body={"password": "private-value"})
    messages = "\n".join(call.args[0] for call in log.call_args_list)
    assert "HTTP 204 | 0.25s" in messages
    assert "limit" in messages
    assert "private-value" not in messages
    assert "Authorization" not in messages
    assert "password" not in messages


def test_native_request_logs_failure_type_and_elapsed_time(monkeypatch):
    logger = MagicMock()
    logger.log_requests = False
    monkeypatch.setattr(browser_module, "logger", logger)
    clock = iter((10.0, 70.0))
    monkeypatch.setattr(browser_module.time, "monotonic", lambda: next(clock))
    client = MediaBrowserClient(_server(), session=FakeSession([requests.exceptions.SSLError("TLS failure")]))
    with pytest.raises(Failed):
        client.request("GET", "/Items")
    assert "SSLError | 60.00s" in logger.trace.call_args.args[0]


@pytest.mark.parametrize("kind", ["jellyfin", "emby"])
def test_series_catalog_uses_small_pages_without_dropping_items(kind):
    rows = [{"Id": str(i), "Type": "Series", "Name": str(i)} for i in range(45)]
    session = FakeSession([FakeResponse({"Items": rows[start : start + 20], "TotalRecordCount": len(rows)}) for start in (0, 20, 40)])
    client = MediaBrowserClient(_server(kind), session=session)
    assert client.items({"includeItemTypes": "Series"}) == rows
    assert [call["params"]["limit"] for call in session.calls] == [20, 20, 20]
    assert [call["params"]["startIndex"] for call in session.calls] == [0, 20, 40]


@pytest.mark.parametrize("include,override,expected", [("Movie", None, 200), ("Episode", None, 200), ("Series", 50, 50)])
def test_series_page_size_preserves_other_defaults_and_explicit_limits(include, override, expected):
    session = FakeSession([FakeResponse({"Items": [], "TotalRecordCount": 0})])
    client = MediaBrowserClient(_server(), session=session)
    params = {"includeItemTypes": include}
    if override is not None:
        params["limit"] = override
    client.items(params)
    assert session.calls[0]["params"]["limit"] == expected


@pytest.mark.parametrize("kind", ["jellyfin", "emby"])
def test_interrupted_catalog_restarts_with_fresh_pages_after_restart(tmp_path, monkeypatch, kind):
    first_page = [{"Id": "one", "Type": "Episode"}]
    last_page = [{"Id": "two", "Type": "Episode"}]
    library, session = _persistent_browser_library(tmp_path, monkeypatch, kind, [FakeResponse({"Items": first_page, "TotalRecordCount": 2}), requests.exceptions.SSLError("interrupted")])
    with pytest.raises(Failed):
        library.get_all(builder_level="episode")
    cache, scope = library._persistent_catalog_cache()
    assert cache.query_native_response(scope, "catalog:Episode") is None
    assert "Episode" not in library._catalog_items_by_type
    cache.connection.close()

    other, session = _persistent_browser_library(tmp_path, monkeypatch, kind, [FakeResponse({"Items": last_page, "TotalRecordCount": 1})])
    items = other.get_all(builder_level="episode")
    assert [item.ratingKey for item in items] == ["two"]
    assert len(session.calls) == 1
    assert session.calls[0]["params"]["startIndex"] == 0
    cache, scope = other._persistent_catalog_cache()
    assert len(cache.query_native_response(scope, "catalog:Episode")) == 1
    assert cache.connection.execute("SELECT count(*) FROM silo_response_cache WHERE scope = ? AND resource LIKE 'catalog:Episode:pages%'", (scope,)).fetchone()[0] == 0
    cache.connection.close()


@pytest.mark.parametrize("kind", ["jellyfin", "emby"])
def test_forced_catalog_load_does_not_mix_old_and_new_checkpoint_pages(tmp_path, monkeypatch, kind):
    library, session = _persistent_browser_library(
        tmp_path, monkeypatch, kind, [FakeResponse({"Items": [{"Id": "old", "Type": "Episode"}], "TotalRecordCount": 1}), FakeResponse({"Items": [{"Id": "new-one", "Type": "Episode"}], "TotalRecordCount": 2}), requests.exceptions.SSLError("interrupted")]
    )
    library.get_all(builder_level="episode")
    with pytest.raises(Failed):
        library.get_all(builder_level="episode", load=True)
    cache, scope = library._persistent_catalog_cache()
    assert cache.query_native_response(scope, "catalog:Episode") is None
    cache.connection.close()
    other, session = _persistent_browser_library(tmp_path, monkeypatch, kind, [FakeResponse({"Items": [{"Id": "new-two", "Type": "Episode"}], "TotalRecordCount": 1})])
    assert [item.ratingKey for item in other.get_all(builder_level="episode")] == ["new-two"]
    assert len(session.calls) == 1
    other.config.Cache.connection.close()


@pytest.mark.parametrize("kind", ["jellyfin", "emby"])
def test_expired_partial_catalog_starts_a_fresh_page_generation(tmp_path, monkeypatch, kind):
    library, _ = _persistent_browser_library(tmp_path, monkeypatch, kind, [FakeResponse({"Items": [{"Id": "old", "Type": "Episode"}], "TotalRecordCount": 2}), requests.exceptions.SSLError("interrupted")])
    with pytest.raises(Failed):
        library.get_all(builder_level="episode")
    with library.config.Cache.connection:
        library.config.Cache.connection.execute("UPDATE silo_response_cache SET saved_at = 0")
    library.config.Cache.connection.close()
    other, session = _persistent_browser_library(tmp_path, monkeypatch, kind, [FakeResponse({"Items": [{"Id": "fresh", "Type": "Episode"}], "TotalRecordCount": 1})])
    assert [item.ratingKey for item in other.get_all(builder_level="episode")] == ["fresh"]
    assert session.calls[0]["params"]["startIndex"] == 0
    other.config.Cache.connection.close()


@pytest.mark.parametrize("kind", ["jellyfin", "emby"])
def test_collection_listing_pages_are_lightweight_and_complete(kind):
    rows = [{"Id": str(i), "Name": f"Collection {i}", "Type": "BoxSet"} for i in range(45)]
    session = FakeSession([FakeResponse({"Items": rows[start : start + 20], "TotalRecordCount": 45}) for start in (0, 20, 40)])
    library = _library(MediaBrowserClient(_server(kind), session=session), kind=kind)
    assert library.get_collection("Collection 44").ratingKey == "44"
    assert len(library.get_all_collections()) == 45
    assert len(session.calls) == 3
    for call, start in zip(session.calls, (0, 20, 40)):
        assert call["params"]["startIndex"] == start
        assert call["params"]["limit"] == 20
        assert call["params"]["enableUserData"] == "false"
        assert "People" not in call["params"]["fields"]
        assert "ChildCount" in call["params"]["fields"]


@pytest.mark.parametrize("kind", ["jellyfin", "emby"])
def test_failed_collection_lookup_never_creates_collection(kind, monkeypatch):
    library = _library(MediaBrowserClient(_server(kind), session=FakeSession([])), kind=kind)

    def failed_lookup(*args, **kwargs):
        raise Failed("Listing timed out")

    monkeypatch.setattr(library, "get_collection", failed_lookup)
    create = MagicMock()
    monkeypatch.setattr(library.client, "create_collection", create)
    with pytest.raises(Failed, match="Listing timed out"):
        library.create_blank_collection("New")
    if kind == "emby":
        with pytest.raises(Failed, match="Listing timed out"):
            library.alter_collection(["movie-1"], "New")
    create.assert_not_called()


@pytest.mark.parametrize("kind", ["jellyfin", "emby"])
def test_collection_reload_skips_jellyfin_playback_aggregation(kind):
    record = {"Id": "collection", "Name": "Fresh", "Type": "BoxSet", "Tags": ["Kometa"], "ChildCount": 12, "Overview": "Summary"}
    response = {"Items": [record], "TotalRecordCount": 1} if kind == "jellyfin" else record
    session = FakeSession([FakeResponse(response)])
    library = _library(MediaBrowserClient(_server(kind), session=session), kind=kind)
    item = library._wrap_collection({"Id": "collection", "Name": "Old", "Type": "BoxSet"})
    library.reload(item, force=True)
    assert item.title == "Fresh"
    assert item.data["Tags"] == ["Kometa"]
    assert item.data["ChildCount"] == 12
    assert item.summary == "Summary"
    library.reload(item)
    assert len(session.calls) == 1
    if kind == "jellyfin":
        assert session.calls[0]["url"].endswith("/Items")
        assert session.calls[0]["params"]["ids"] == "collection"
        assert session.calls[0]["params"]["enableUserData"] == "false"
    else:
        assert session.calls[0]["url"].endswith("/Users/user-1/Items/collection")


def test_missing_jellyfin_collection_reload_reports_not_found():
    session = FakeSession([FakeResponse({"Items": [], "TotalRecordCount": 0})])
    library = _library(MediaBrowserClient(_server(), session=session))
    item = library._wrap_collection({"Id": "gone", "Name": "Gone", "Type": "BoxSet"})
    with pytest.raises(browser_module.util.CollectionNotFound):
        library.reload(item, force=True)


def test_jellyfin_collection_metadata_write_avoids_single_item_endpoint():
    record = {"Id": "box", "Type": "BoxSet", "Name": "Box", "Overview": "Keep", "Tags": ["Kometa"], "Genres": ["Drama"]}
    session = FakeSession([FakeResponse({"Items": [record], "TotalRecordCount": 1}), FakeResponse({"Items": [record], "TotalRecordCount": 1}), FakeResponse(None, status_code=204)])
    library = _library(MediaBrowserClient(_server(), session=session))
    item = library.get_collection("Box")
    library.client.update_item(item.ratingKey, {"Name": "New"})
    reads = [call for call in session.calls if call["method"] == "GET"]
    assert all(call["url"].endswith("/Items") for call in reads)
    assert all(call["params"]["enableUserData"] == "false" for call in reads)
    payload = session.calls[-1]["json"]
    assert payload["Name"] == "New"
    assert payload["Overview"] == "Keep"
    assert payload["Tags"] == ["Kometa"]
    assert payload["Genres"] == ["Drama"]


@pytest.mark.parametrize("kind", ["jellyfin", "emby"])
def test_collection_listing_can_omit_expensive_counts(kind):
    session = FakeSession([FakeResponse({"Items": [{"Id": "box", "Name": "Box", "Type": "BoxSet", "Tags": ["Kometa"]}], "TotalRecordCount": 1})])
    library = _library(MediaBrowserClient(_server(kind), session=session), kind=kind)
    assert library.get_all_collections(load=True, include_counts=False)[0].tags == ["Kometa"]
    fields = session.calls[0]["params"]["fields"].split(",")
    assert "ChildCount" not in fields
    assert "RecursiveItemCount" not in fields


@pytest.mark.parametrize("kind", ["jellyfin", "emby"])
def test_collection_lookup_loads_item_counts_after_a_listing_that_omits_them(kind):
    # Collection operations list the collections without item counts. The collections step then needs the item
    # count of an existing collection for minimum_items. A count of 0 set the status "Minimum 1 Not Met", skipped the
    # detail updates, and deleted the collection when delete_below_minimum was enabled.
    row = {"Id": "box", "Name": "Heat (Films)", "Type": "BoxSet", "ProviderIds": {"KometaLibrary": "lib-1"}, "Tags": ["Kometa"]}
    session = FakeSession([FakeResponse({"Items": [row], "TotalRecordCount": 1}), FakeResponse({"Items": [{**row, "ChildCount": 3}], "TotalRecordCount": 1})])
    # Server item counts; collection_scope: shared counts only the library's members (test_shared_scope_counts_only_this_librarys_members).
    library = _library(MediaBrowserClient(_server(kind), session=session), kind=kind, server=_server(kind, collection_scope="library"))

    assert library.get_all_collections(load=True, include_counts=False)[0].childCount == 0
    assert "ChildCount" not in session.calls[0]["params"]["fields"].split(",")

    collection = library.get_collection("Heat")

    assert collection.childCount == 3
    assert "ChildCount" in session.calls[1]["params"]["fields"].split(",")
    # Each later caller in the run reuses the listing that has the item counts.
    assert library.get_collection("Heat") is collection
    assert library.get_all_collections()[0].childCount == 3
    assert library.get_all_collections(include_counts=False)[0].childCount == 3
    assert len(session.calls) == 2


@pytest.mark.parametrize("kind", ["jellyfin", "emby"])
def test_failed_item_count_listing_stops_the_collection_lookup(monkeypatch, kind):
    # A lookup must not fall back to the listing that has no item counts. Its count of 0 deletes the collection.
    monkeypatch.setattr(browser_module.time, "sleep", lambda seconds: None)
    row = {"Id": "box", "Name": "Heat (Films)", "Type": "BoxSet", "ProviderIds": {"KometaLibrary": "lib-1"}}
    session = FakeSession([FakeResponse({"Items": [row], "TotalRecordCount": 1}), *[requests.exceptions.ConnectionError("reset") for _ in range(3)], FakeResponse({"Items": [{**row, "ChildCount": 3}], "TotalRecordCount": 1})])
    # Server item counts; collection_scope: shared counts only the library's members (test_shared_scope_counts_only_this_librarys_members).
    library = _library(MediaBrowserClient(_server(kind), session=session), kind=kind, server=_server(kind, collection_scope="library"))
    library.get_all_collections(load=True, include_counts=False)
    with pytest.raises(Failed, match="GET /Items failed: reset"):
        library.get_collection("Heat")
    # The next lookup loads the item counts again.
    assert library.get_collection("Heat").childCount == 3
    assert all("ChildCount" in call["params"]["fields"] for call in session.calls[1:])
    assert len(session.calls) == 5


def test_jellyfin_network_discovery_and_search_share_stored_studios():
    library = _library(MediaBrowserClient(_server(), session=FakeSession([])))
    library.is_show = True
    library.is_movie = False
    shows = [MediaBrowserItem({"Id": "1", "Name": "One", "Type": "Series", "Studios": [{"Name": "HBO"}]}, library), MediaBrowserItem({"Id": "2", "Name": "Two", "Type": "Series", "Studios": [{"Name": "BBC"}]}, library)]
    library.get_all = lambda: shows
    assert [tag.title for tag in library.get_tags("network")] == ["BBC", "HBO"]
    selector = browser_module.compile_selector({"network": "HBO"})
    assert selector(library._search_metadata(shows[0]))
    assert not selector(library._search_metadata(shows[1]))
    assert library.client.session.calls == []


@pytest.mark.parametrize("kind", ["jellyfin", "emby"])
def test_episode_air_date_matches_episode_show_and_season_from_shared_catalog(kind):
    library = _library(MediaBrowserClient(_server(kind), session=FakeSession([])), kind=kind)
    episodes = [
        MediaBrowserItem({"Id": "recent", "Type": "Episode", "SeriesId": "show", "SeasonId": "season", "PremiereDate": "2026-11-02T00:00:00Z"}, library),
        MediaBrowserItem({"Id": "old", "Type": "Episode", "SeriesId": "other", "SeasonId": "other-season", "PremiereDate": "2020-01-01T00:00:00Z"}, library),
    ]
    library.get_all = MagicMock(return_value=episodes)
    predicate = browser_module.compile_selector({"episode_air_date": 7}, current_time=datetime(2026, 11, 4, tzinfo=timezone.utc))
    assert predicate(library._search_metadata(episodes[0]))
    assert not predicate(library._search_metadata(episodes[1]))
    for item_type, key in (("Series", "show"), ("Season", "season")):
        parent = MediaBrowserItem({"Id": key, "Type": item_type}, library)
        assert predicate(library._search_metadata(parent))
        assert predicate(library._search_metadata(parent))
    assert library.get_all.call_count == 2
    assert library.client.session.calls == []


@pytest.mark.parametrize("kind", ["jellyfin", "emby"])
@pytest.mark.parametrize("scope,level", [("episodes", "episode"), ("episode", "episode"), ("seasons", "season"), ("season", "season")])
def test_local_collection_search_selects_requested_tv_scope(kind, scope, level, monkeypatch):
    from modules import builder as builder_module

    monkeypatch.setattr(builder_module, "logger", FakeLogger())
    library = _library(MediaBrowserClient(_server(kind), session=FakeSession([])), kind=kind)
    library.is_movie = False
    library.is_show = True
    library.type = "Show"
    rows = [MediaBrowserItem({"Id": "old", "Name": "Old", "Type": level.title(), "PremiereDate": "2020-01-01T00:00:00Z"}, library), MediaBrowserItem({"Id": "new", "Name": "New", "Type": level.title(), "PremiereDate": "2026-01-01T00:00:00Z"}, library)]
    library.get_all = MagicMock(return_value=rows)
    definition = {"type": scope, "any": {"release.after": "2025-01-01"}, "sort_by": "release.desc", "limit": 1}
    data = {"smart_filter": definition}
    builder_module.CollectionBuilder._adapt_local_smart_filter(library, data, {"smart_filter": "smart_filter"})
    assert [item.ratingKey for item in library.fetchItems(data["library_search"])] == ["new"]
    library.get_all.assert_called_once_with(builder_level=level)
    assert library.client.session.calls == []


@pytest.mark.parametrize("kind", ["jellyfin", "emby"])
@pytest.mark.parametrize("scope,level", [("episodes", "episode"), ("seasons", "season")])
def test_show_collection_lists_the_shows_of_matching_episodes_once(kind, scope, level, monkeypatch):
    from modules import builder as builder_module

    monkeypatch.setattr(builder_module, "logger", FakeLogger())
    library = _library(MediaBrowserClient(_server(kind), session=FakeSession([])), kind=kind)
    library.is_movie = False
    library.is_show = True
    library.type = "Show"
    shows = [MediaBrowserItem({"Id": key, "Name": key, "Type": "Series"}, library) for key in ("a", "b", "c")]
    rows = [
        MediaBrowserItem({"Id": "a1", "Name": "a1", "Type": level.title(), "SeriesId": "a", "PremiereDate": "2026-11-01T00:00:00Z"}, library),
        MediaBrowserItem({"Id": "a2", "Name": "a2", "Type": level.title(), "SeriesId": "a", "PremiereDate": "2026-11-02T00:00:00Z"}, library),
        MediaBrowserItem({"Id": "b1", "Name": "b1", "Type": level.title(), "SeriesId": "b", "PremiereDate": "2026-10-01T00:00:00Z"}, library),
        MediaBrowserItem({"Id": "c1", "Name": "c1", "Type": level.title(), "SeriesId": "c", "PremiereDate": "2020-01-01T00:00:00Z"}, library),
    ]
    library.get_all = MagicMock(side_effect=lambda builder_level=None, **kwargs: rows if builder_level else shows)
    data = {"smart_filter": {"type": scope, "any": {"release.after": "2025-01-01"}, "sort_by": "release.desc"}}
    builder_module.CollectionBuilder._adapt_local_smart_filter(library, data, {"smart_filter": "smart_filter"})
    search = library.build_local_search(data["library_search"])
    rolled = builder_module.CollectionBuilder._roll_up_local_search("show", search)
    assert [item.ratingKey for item in library.fetchItems(rolled[2])] == ["a", "b"]
    limited = {**rolled[2], "local_collection_search": {**rolled[2]["local_collection_search"], "limit": 1}}
    assert [item.ratingKey for item in library.fetchItems(limited)] == ["a"]
    assert builder_module.CollectionBuilder._roll_up_local_search(level, search) is search
    assert [item.ratingKey for item in library.fetchItems(search[2])] == ["a2", "a1", "b1"]
    assert library.client.session.calls == []


def test_roll_up_local_search_leaves_other_searches_alone():
    from modules.builder import CollectionBuilder

    plain = (None, "label", {"local_collection_search": {"type": "shows", "any": {"title": "x"}}})
    assert CollectionBuilder._roll_up_local_search("show", plain) is plain
    metadata = (None, "label", {"local_metadata_search": {"title": "x"}})
    assert CollectionBuilder._roll_up_local_search("show", metadata) is metadata
    raw = {"any": {"title": "x"}}
    assert CollectionBuilder._roll_up_local_search("show", raw) is raw


@pytest.mark.parametrize("scope", ["episodes", "seasons"])
def test_movie_collection_search_rejects_tv_child_scope(scope):
    library = _library(MediaBrowserClient(_server(), session=FakeSession([])))
    with pytest.raises(Failed, match="not supported for this library"):
        library.validate_collection_search({"type": scope, "any": {"title": "Example"}})


@pytest.mark.parametrize("kind", ["jellyfin", "emby"])
@pytest.mark.parametrize("level", ["item", "show", "season", "episode"])
def test_library_all_uses_browser_catalog_for_each_tv_level(kind, level):
    library = _library(MediaBrowserClient(_server(kind), session=FakeSession([])), kind=kind)
    library.is_show = True
    library.is_movie = False
    library.get_all = MagicMock(return_value=[SimpleNamespace(ratingKey="one"), SimpleNamespace(ratingKey="two")])
    assert library.get_rating_keys("library_all", level) == [("one", "ratingKey"), ("two", "ratingKey")]
    library.get_all.assert_called_once_with(**({"builder_level": level} if level in ("season", "episode") else {}))
    assert library.client.session.calls == []


@pytest.mark.parametrize("kind", ["jellyfin", "emby"])
def test_episode_duplicate_uses_child_sources_and_reuses_details(kind):
    session = FakeSession([FakeResponse({"Id": "dup", "Type": "Episode", "SeriesId": "show", "SeasonId": "season", "MediaSources": [{"Id": "a"}, {"Id": "b"}]})])
    library = _library(MediaBrowserClient(_server(kind), session=session), kind=kind)
    duplicate = MediaBrowserItem({"Id": "dup", "Type": "Episode", "SeriesId": "show", "SeasonId": "season"}, library)
    single = MediaBrowserItem({"Id": "single", "Type": "Episode", "SeriesId": "other", "SeasonId": "other-season", "MediaSources": [{"Id": "one"}]}, library)
    library.get_all = MagicMock(return_value=[duplicate, single])
    predicate = browser_module.compile_selector({"episode_duplicate": True})
    for item_type, key in (("Series", "show"), ("Season", "season"), ("Episode", "dup")):
        item = duplicate if item_type == "Episode" else MediaBrowserItem({"Id": key, "Type": item_type}, library)
        assert predicate(library._search_metadata(item))
        assert predicate(library._search_metadata(item))
    assert not predicate(library._search_metadata(single))
    assert not predicate(library._search_metadata(MediaBrowserItem({"Id": "other", "Type": "Series"}, library)))
    assert len(session.calls) == 1


@pytest.mark.parametrize("kind", ["jellyfin", "emby"])
def test_show_and_season_media_fields_match_their_episodes(kind):
    def detail(identifier, series, season, width, height, video_range, audio, subtitle=None):
        streams = [{"Type": "Video", "Width": width, "Height": height, "VideoRangeType": video_range}, {"Type": "Audio", "Language": audio}]
        streams += [{"Type": "Subtitle", "Language": subtitle}] if subtitle else []
        return {"Id": identifier, "Type": "Episode", "SeriesId": series, "SeasonId": season, "MediaSources": [{"Id": identifier, "MediaStreams": streams}]}

    session = FakeSession(
        [
            FakeResponse(detail("hd", "show", "season-one", 1920, 1080, "SDR", "eng", "fra")),
            FakeResponse(detail("dolby", "show", "season-two", 1280, 720, "DOVIWithHDR10", "jpn")),
            FakeResponse(detail("sd", "other", "other-season", 720, 480, "SDR", "deu")),
        ]
    )
    library = _library(MediaBrowserClient(_server(kind), session=session), kind=kind)
    episodes = [
        MediaBrowserItem({"Id": "hd", "Type": "Episode", "SeriesId": "show", "SeasonId": "season-one"}, library),
        MediaBrowserItem({"Id": "dolby", "Type": "Episode", "SeriesId": "show", "SeasonId": "season-two"}, library),
        MediaBrowserItem({"Id": "sd", "Type": "Episode", "SeriesId": "other", "SeasonId": "other-season"}, library),
    ]
    library.get_all = MagicMock(return_value=episodes)

    def matches(definition, item_type, key):
        return browser_module.compile_selector(definition)(library._search_metadata(MediaBrowserItem({"Id": key, "Type": item_type}, library)))

    assert matches({"resolution": "1080p"}, "Series", "show")
    assert matches({"resolution": "720p"}, "Series", "show")
    assert not matches({"resolution": "480p"}, "Series", "show")
    assert matches({"hdr": True}, "Series", "show")
    assert matches({"has_dolby_vision": True}, "Series", "show")
    assert matches({"resolution": "1080p"}, "Season", "season-one")
    assert not matches({"resolution": "720p"}, "Season", "season-one")
    assert not matches({"hdr": True}, "Season", "season-one")
    assert matches({"has_dolby_vision": True}, "Season", "season-two")
    assert matches({"resolution.regex": "1080"}, "Series", "show")
    assert matches({"audio_language": "eng"}, "Series", "show")
    assert matches({"audio_language": "jpn"}, "Series", "show")
    assert not matches({"audio_language": "deu"}, "Series", "show")
    assert matches({"subtitle_language": "fra"}, "Series", "show")
    assert not matches({"subtitle_language": "jpn"}, "Series", "show")
    assert matches({"audio_language": "jpn"}, "Season", "season-two")
    assert not matches({"audio_language": "jpn"}, "Season", "season-one")
    assert matches({"resolution": "480p"}, "Series", "other")
    assert not matches({"hdr": True}, "Series", "other")
    assert not matches({"resolution": "1080p"}, "Series", "empty")
    assert len(session.calls) == 3


@pytest.mark.parametrize("kind", ["jellyfin", "emby"])
def test_overlay_writes_preserve_episode_catalog_across_restart(tmp_path, monkeypatch, kind):
    library, session = _persistent_browser_library(tmp_path, monkeypatch, kind, [FakeResponse({}, status_code=204), FakeResponse({}, status_code=204)])
    cache, scope = library._persistent_catalog_cache()
    show = {"Id": "show", "Type": "Series", "Tags": [], "Overview": "Keep"}
    episodes = [{"Id": "episode", "Type": "Episode", "SeriesId": "show", "Tags": ["Unchanged"]}]
    cache.update_native_response(scope, "catalog:Series", [show])
    cache.update_native_response(scope, "catalog:Series:pages:generation:0:20", {"Items": [show], "TotalRecordCount": 1})
    cache.update_native_response(scope, "catalog:Episode", episodes)
    cache.update_native_response(scope, "item:episode", episodes[0])
    cache.update_native_response(scope, "item:show", show)
    before = cache.connection.execute("SELECT resource, saved_at FROM silo_response_cache WHERE scope = ?", (scope,)).fetchall()
    library.client.request("POST", "/Items/show/Images/Primary", data=b"image")
    assert cache.query_native_response(scope, "item:show") is None
    library.client.request("POST", "/Items/show", json_body={**show, "Tags": ["Overlay"]})
    assert cache.query_native_response(scope, "catalog:Series")[0]["Tags"] == ["Overlay"]
    assert cache.query_native_response(scope, "catalog:Series")[0]["Overview"] == "Keep"
    assert cache.query_native_response(scope, "catalog:Series:pages:generation:0:20")["Items"][0]["Tags"] == ["Overlay"]
    assert cache.query_native_response(scope, "catalog:Episode") == episodes
    assert cache.query_native_response(scope, "item:episode") == episodes[0]
    after = dict((r["resource"], r["saved_at"]) for r in cache.connection.execute("SELECT resource, saved_at FROM silo_response_cache WHERE scope = ?", (scope,)))
    assert all(after[r["resource"]] == r["saved_at"] for r in before if r["resource"] in after)
    cache.connection.close()
    other, other_session = _persistent_browser_library(tmp_path, monkeypatch, kind, [FakeResponse({"Items": [{"Id": "episode"}], "TotalRecordCount": 1})])
    assert other.get_all(builder_level="episode")[0].ratingKey == "episode"
    assert len(other_session.calls) == 1
    other.config.Cache.connection.close()


@pytest.mark.parametrize("kind,path", [("jellyfin", "/UserItems/one/UserData"), ("emby", "/Users/user/Items/one/UserData")])
def test_user_state_write_patches_only_matching_cached_item(tmp_path, monkeypatch, kind, path):
    library, _ = _persistent_browser_library(tmp_path, monkeypatch, kind, [FakeResponse({}, status_code=204)])
    cache, scope = library._persistent_catalog_cache()
    record = {"Id": "one", "UserData": {"Played": False, "Rating": 8}}
    cache.update_native_response(scope, "catalog:Episode", [record, {"Id": "other"}])
    cache.update_native_response(scope, "item:one", record)
    library.client.request("POST", path, json_body={"Played": True})
    assert cache.query_native_response(scope, "item:one")["UserData"] == {"Played": True, "Rating": 8}
    assert cache.query_native_response(scope, "catalog:Episode")[1] == {"Id": "other"}
    cache.connection.close()


@pytest.mark.parametrize("kind", ["jellyfin", "emby"])
@pytest.mark.parametrize("level,native_type", [(None, "Series"), ("season", "Season"), ("episode", "Episode")])
def test_overlay_cleanup_uses_cached_tags_and_backup_records(tmp_path, monkeypatch, kind, level, native_type):
    from modules.overlays import Overlays

    library, session = _persistent_browser_library(tmp_path, monkeypatch, kind, [FakeResponse({"Items": [{"Id": key} for key in ("tagged", "backup", "both", "legacy", "untouched")], "TotalRecordCount": 5})])
    library.is_show = True
    library.is_movie = False
    cache, scope = library._persistent_catalog_cache()
    cache.update_native_response(
        scope,
        f"catalog:{native_type}",
        [
            {"Id": "tagged", "Type": native_type, "Tags": ["Overlay"]},
            {"Id": "backup", "Type": native_type},
            {"Id": "both", "Type": native_type, "Tags": ["Overlay"]},
            {"Id": "legacy", "Type": native_type, "Tags": ["Old Overlay"]},
            {"Id": "untouched", "Type": native_type},
        ],
    )
    overlays = Overlays.__new__(Overlays)
    overlays.library = library
    overlays._overlay_backup_extensions = {"backup": "png", "both": "jpg"}
    assert [item.ratingKey for item in overlays.get_overlay_items(libtype=level)] == ["tagged", "backup", "both"]
    assert [item.ratingKey for item in overlays.get_overlay_items(libtype=level, ignore=["tagged"])] == ["backup", "both"]
    assert [item.ratingKey for item in overlays.get_overlay_items(label="Old Overlay", libtype=level)] == ["legacy"]
    assert len(session.calls) == 1
    cache.connection.close()


def test_native_request_logging_includes_tag_filter(monkeypatch):
    logger = MagicMock()
    logger.log_requests = True
    monkeypatch.setattr(browser_module, "logger", logger)
    client = MediaBrowserClient(_server(), session=FakeSession([FakeResponse({"Items": [], "TotalRecordCount": 0})]))
    client.items({"tags": "Overlay", "enableUserData": "false"})
    start = logger.debug.call_args_list[0].args[0]
    assert "'tags': 'Overlay'" in start
    assert "'enableUserData': 'false'" in start
    assert "userId" not in start


@pytest.mark.parametrize("kind", ["jellyfin", "emby"])
@pytest.mark.parametrize("native_type", ["Movie", "Series", "Season", "Episode"])
def test_native_runtime_exposes_overlay_milliseconds(kind, native_type):
    library = _library(MediaBrowserClient(_server(kind), session=FakeSession([])), kind=kind)
    item = MediaBrowserItem({"Id": "one", "Type": native_type, "RunTimeTicks": 7380 * 10000000}, library)
    assert item.duration == 7380000
    assert int((item.duration / 60000) // 60) == 2
    assert int((item.duration / 60000) % 60) == 3
    item.apply({"RunTimeTicks": 60 * 10000000})
    assert item.duration == 60000
    item.apply({"RunTimeTicks": None})
    assert item.duration is None
    assert library.client.session.calls == []


@pytest.mark.parametrize("ticks,expected", [(None, None), (0, 0)])
def test_native_runtime_preserves_missing_and_zero(ticks, expected):
    library = _library(MediaBrowserClient(_server(), session=FakeSession([])))
    item = MediaBrowserItem({"Id": "one", "Type": "Episode", "RunTimeTicks": ticks}, library)
    assert item.duration == expected


@pytest.mark.parametrize("kind", ["jellyfin", "emby"])
def test_native_episode_overlay_canvas_preserves_landscape_aspect(kind):
    from PIL import Image

    from modules.overlay import get_canvas_size

    library = _library(MediaBrowserClient(_server(kind), session=FakeSession([])), kind=kind)
    episode = MediaBrowserItem({"Id": "one", "Type": "Episode"}, library)
    canvas = get_canvas_size(episode)
    original = Image.new("RGB", (1280, 720))
    rendered = original.resize(canvas)
    assert rendered.size == (1920, 1080)
    assert rendered.width / rendered.height == original.width / original.height


@pytest.mark.parametrize("kind", ["jellyfin", "emby"])
def test_metadata_batch_combines_fields_and_preserves_loaded_values_without_get(kind, monkeypatch):
    from modules.native_metadata import apply_edit

    logger = MagicMock()
    monkeypatch.setattr(browser_module, "logger", logger)
    session = FakeSession([FakeResponse(None, status_code=204), FakeResponse(None, status_code=204)])
    library = _library(MediaBrowserClient(_server(kind), session=session), kind=kind)
    item = MediaBrowserItem({"Id": "episode", "Type": "Episode", "Name": "Episode", "Overview": "Keep", "Genres": ["Drama"], "Tags": ["Existing"], "UserData": {"Played": True}}, library)
    with library.batch_metadata_updates():
        apply_edit(library, item, fields={"audienceRating": 7.5})
        apply_edit(library, item, fields={"rating": 8.2})
        apply_edit(library, item, tags={"label": (["Added"], [])})
        apply_edit(library, item, fields={"userRating": 9})
        assert session.calls == []
    assert len(session.calls) == 2
    assert all(call["method"] == "POST" for call in session.calls)
    metadata = session.calls[0]["json"]
    assert metadata["CommunityRating"] == 7.5
    assert metadata["CriticRating"] == 82
    assert metadata["Tags"] == ["Existing", "Added"]
    assert metadata["Overview"] == "Keep"
    assert metadata["Genres"] == ["Drama"]
    assert session.calls[1]["json"] == {"Played": True, "Rating": 9.0}
    assert any("1/1 items" in call.args[0] for call in logger.info.call_args_list)


@pytest.mark.parametrize("kind", ["jellyfin", "emby"])
def test_metadata_batch_patches_catalog_once_per_hundred_successful_items(tmp_path, monkeypatch, kind):
    from modules.native_metadata import apply_edit

    count = 201
    library, session = _persistent_browser_library(tmp_path, monkeypatch, kind, [FakeResponse(None, status_code=204) for _ in range(count)])
    cache, scope = library._persistent_catalog_cache()
    records = [{"Id": str(i), "Type": "Episode", "Name": f"Episode {i}", "CommunityRating": 1, "CriticRating": 10} for i in range(count)]
    cache.update_native_response(scope, "catalog:Episode", records)
    patch = MagicMock(wraps=cache.patch_native_items)
    monkeypatch.setattr(cache, "patch_native_items", patch)
    with library.batch_metadata_updates():
        for record in records:
            item = MediaBrowserItem(record, library)
            apply_edit(library, item, fields={"audienceRating": 8})
            apply_edit(library, item, fields={"rating": 9})
    assert len(session.calls) == count
    assert all(call["method"] == "POST" for call in session.calls)
    assert [len(call.args[1]) for call in patch.call_args_list] == [100, 100, 1]
    saved = cache.query_native_response(scope, "catalog:Episode")
    assert all(row["CommunityRating"] == 8 and row["CriticRating"] == 90 for row in saved)
    cache.connection.close()


@pytest.mark.parametrize("kind", ["jellyfin", "emby"])
def test_metadata_batch_failure_does_not_patch_failed_item_and_continues(tmp_path, monkeypatch, kind):
    from modules.native_metadata import apply_edit

    logger = MagicMock()
    monkeypatch.setattr(browser_module, "logger", logger)
    library, session = _persistent_browser_library(tmp_path, monkeypatch, kind, [FakeResponse({}, status_code=400), FakeResponse(None, status_code=204)])
    cache, scope = library._persistent_catalog_cache()
    records = [{"Id": "bad", "Name": "Bad", "Type": "Episode", "CommunityRating": 1}, {"Id": "good", "Name": "Good", "Type": "Episode", "CommunityRating": 1}]
    cache.update_native_response(scope, "catalog:Episode", records)
    with library.batch_metadata_updates():
        for record in records:
            apply_edit(library, MediaBrowserItem(record, library), fields={"audienceRating": 8})
    saved = cache.query_native_response(scope, "catalog:Episode")
    assert saved[0]["CommunityRating"] == 1
    assert saved[1]["CommunityRating"] == 8
    assert len(session.calls) == 2
    assert any("2/2 items" in call.args[0] and "1 failed requests" in call.args[0] for call in logger.info.call_args_list)
    assert library.client._metadata_write_queue is None
    assert library.client._pending_cache_patches is None
    cache.connection.close()


@pytest.mark.parametrize("kind", ["jellyfin", "emby"])
@pytest.mark.parametrize("current_ids", [[], ["one"], ["one", "new"], ["one", "two", "new"]])
def test_persistent_catalog_refreshes_changed_membership(tmp_path, monkeypatch, kind, current_ids):
    library, session = _persistent_browser_library(
        tmp_path,
        monkeypatch,
        kind,
        [FakeResponse({"Items": [{"Id": key} for key in current_ids], "TotalRecordCount": len(current_ids)}), FakeResponse({"Items": [{"Id": key, "Type": "Series", "Name": key} for key in current_ids], "TotalRecordCount": len(current_ids)})],
    )
    library.is_show = True
    library.is_movie = False
    cache, scope = library._persistent_catalog_cache()
    cache.update_native_response(scope, "catalog:Series", [{"Id": key, "Type": "Series"} for key in ("one", "two")])
    cache.update_native_response(scope, "catalog:Series:pages", {"generation": "old"})
    cache.update_native_response(scope, "catalog:Series:pages:old:0:20", {"Items": [{"Id": "removed", "Type": "Series"}], "TotalRecordCount": 1})
    assert [item.ratingKey for item in library.get_all()] == current_ids
    assert [row["Id"] for row in cache.query_native_response(scope, "catalog:Series")] == current_ids
    assert [item.ratingKey for item in library.get_cached_items()] == current_ids
    assert len(session.calls) == 2
    assert session.calls[0]["params"]["parentId"] == library.library_id
    assert session.calls[0]["params"]["includeItemTypes"] == "Series"
    cache.connection.close()


@pytest.mark.parametrize("kind", ["jellyfin", "emby"])
def test_catalog_membership_check_failure_does_not_use_stale_items(tmp_path, monkeypatch, kind):
    library, session = _persistent_browser_library(tmp_path, monkeypatch, kind, [FakeResponse({}, status_code=403)])
    cache, scope = library._persistent_catalog_cache()
    cache.update_native_response(scope, "catalog:Movie", [{"Id": "removed", "Type": "Movie"}])
    with pytest.raises(Failed, match="403"):
        library.get_all()
    assert not library._all_items
    assert not library._catalog_items_by_type
    cache.connection.close()


@pytest.mark.parametrize("kind", ["jellyfin", "emby"])
@pytest.mark.parametrize("include,level", [("Episode", "episode"), ("Season", "season"), ("Series", None)])
def test_catalog_membership_logs_added_and_removed_items(tmp_path, monkeypatch, kind, include, level):
    added = {"Id": "new", "Type": include, "Name": "New title", "SeriesName": "Ahsoka", "ParentIndexNumber": 1, "IndexNumber": 2}
    removed = {"Id": "old", "Type": include, "Name": "Old title", "SeriesName": "Ahsoka", "ParentIndexNumber": 1, "IndexNumber": 1}
    unchanged = {"Id": "same", "Type": include, "Name": "Unchanged"}
    rows = [added, unchanged]
    library, session = _persistent_browser_library(tmp_path, monkeypatch, kind, [FakeResponse({"Items": rows, "TotalRecordCount": 2}), FakeResponse({"Items": rows, "TotalRecordCount": 2})])
    library.is_show = True
    library.is_movie = False
    logger = FakeLogger()
    monkeypatch.setattr(browser_module, "logger", logger)
    cache, scope = library._persistent_catalog_cache()
    cache.update_native_response(scope, f"catalog:{include}", [removed, unchanged])
    library.get_all(builder_level=level)
    messages = logger.info_messages
    assert any("(1 added, 1 removed)" in message for message in messages)
    added_title = "Ahsoka S01E02: New title" if level == "episode" else "Ahsoka: New title" if level == "season" else "New title"
    removed_title = "Ahsoka S01E01: Old title" if level == "episode" else "Ahsoka: Old title" if level == "season" else "Old title"
    assert f"Added {include}: {added_title} [ID: new]" in messages
    assert f"Removed {include}: {removed_title} [ID: old]" in messages
    assert not any("Unchanged" in message for message in messages)
    assert len(session.calls) == 2
    cache.connection.close()


@pytest.mark.parametrize("kind", ["jellyfin", "emby"])
def test_overlay_removal_batches_cache_patches_and_flushes_on_failure(kind):
    session = FakeSession([FakeResponse(None, status_code=204) for _ in range(101)])
    client = MediaBrowserClient(_server(kind), session=session)
    cache = MagicMock()
    client._persistent_catalog_caches = {(1, "scope"): (cache, "scope")}
    with pytest.raises(Failed, match="restore failed"):
        with client.batch_overlay_removal():
            for index in range(101):
                client.request("POST", f"/Items/{index}", json_body={"Id": str(index), "Type": "Episode", "Tags": []})
            assert len(session.calls) == 101
            assert cache.patch_native_items.call_count == 1
            assert len(cache.patch_native_items.call_args.args[1]) == 100
            raise Failed("restore failed")
    assert cache.patch_native_items.call_count == 2
    assert list(cache.patch_native_items.call_args.args[1]) == ["100"]
    assert client._pending_cache_patches is None
    assert client._batch_overlay_removal is False


@pytest.mark.parametrize("kind", ["jellyfin", "emby"])
@pytest.mark.parametrize("tvdb_id", ["79323", "UNKNOWN"])
def test_invalid_provider_ids_allow_tmdb_fallback(kind, tvdb_id):
    from modules.tmdb import TMDb

    library = _library(MediaBrowserClient(_server(kind), session=FakeSession([])), kind=kind)
    item = MediaBrowserItem({"Id": "show", "Type": "Series", "Name": "Example", "ProviderIds": {"Tmdb": "UNKNOWN", "Tvdb": tvdb_id, "Imdb": "tt0419326"}}, library)
    ids = library.get_ids(item)
    assert ids == (None, 79323 if tvdb_id == "79323" else None, "tt0419326")
    service = TMDb.__new__(TMDb)
    convert = MagicMock()
    convert.tvdb_to_tmdb.return_value = 1720
    convert.imdb_to_tmdb.return_value = (1720, "show")
    service.config = SimpleNamespace(Convert=convert)
    service.get_show = MagicMock()
    assert service.get_item(item, *ids, is_movie=False) is service.get_show.return_value
    service.get_show.assert_called_once_with(1720)
    if tvdb_id == "79323":
        convert.tvdb_to_tmdb.assert_called_once_with(79323)
        convert.imdb_to_tmdb.assert_not_called()
    else:
        convert.imdb_to_tmdb.assert_called_once_with("tt0419326")
        convert.tvdb_to_tmdb.assert_not_called()


@pytest.mark.parametrize("kind", ["jellyfin", "emby"])
@pytest.mark.parametrize("image_type", ["Primary", "Logo", "Banner", "Thumb"])
@pytest.mark.parametrize("error", [requests.ConnectionError("reset"), requests.Timeout("timeout")])
def test_remote_fixed_image_download_retries_connection_failure(monkeypatch, kind, image_type, error):
    delays = []
    monkeypatch.setattr(browser_module.time, "sleep", delays.append)
    session = FakeSession([error, FakeResponse(None, status_code=204)])
    MediaBrowserClient(_server(kind), session=session).download_remote_image("30895", image_type, "https://example.com/poster.jpg")
    assert len(session.calls) == 2
    assert session.calls[0] == session.calls[1]
    assert session.calls[0]["params"] == {"type": image_type, "imageUrl": "https://example.com/poster.jpg"}
    assert delays == [1]


@pytest.mark.parametrize("kind", ["jellyfin", "emby"])
def test_remote_poster_download_retry_limit(monkeypatch, kind):
    delays = []
    monkeypatch.setattr(browser_module.time, "sleep", delays.append)
    session = FakeSession([requests.ConnectionError("reset") for _ in range(3)])
    with pytest.raises(Failed, match="RemoteImages/Download failed: reset"):
        MediaBrowserClient(_server(kind), session=session).download_remote_image("30895", "Primary", "https://example.com/poster.jpg")
    assert len(session.calls) == 3
    assert delays == [1, 2]


def test_remote_backdrop_download_is_not_replayed(monkeypatch):
    sleep = MagicMock()
    monkeypatch.setattr(browser_module.time, "sleep", sleep)
    session = FakeSession([FakeResponse([]), requests.ConnectionError("reset"), FakeResponse([{"ImageType": "Backdrop", "ImageTag": "new"}])])
    with pytest.raises(Failed, match="result uncertain"):
        MediaBrowserClient(_server("emby"), session=session).download_remote_image("30895", "Backdrop", "https://example.com/backdrop.jpg")
    assert [call["method"] for call in session.calls] == ["GET", "POST", "GET"]
    sleep.assert_called_once_with(1)


@pytest.mark.parametrize("kind", ["jellyfin", "emby"])
def test_remote_backdrop_retries_only_after_unchanged_snapshot(monkeypatch, kind):
    delays = []
    monkeypatch.setattr(browser_module.time, "sleep", delays.append)
    images = [{"ImageType": "Backdrop", "ImageTag": "original", "ImageIndex": 0}]
    session = FakeSession([FakeResponse(images), requests.ConnectionError("reset"), FakeResponse(images), FakeResponse(None, status_code=204)])
    MediaBrowserClient(_server(kind), session=session).download_remote_image("30895", "Backdrop", "https://example.com/backdrop.jpg")
    assert [call["method"] for call in session.calls] == ["GET", "POST", "GET", "POST"]
    assert session.calls[1] == session.calls[3]
    assert delays == [1]


@pytest.mark.parametrize("response", [FakeResponse({}), FakeResponse([{"unexpected": "value"}]), FakeResponse(status_code=403)])
def test_remote_backdrop_does_not_retry_when_verification_fails(monkeypatch, response):
    monkeypatch.setattr(browser_module.time, "sleep", lambda _: None)
    session = FakeSession([FakeResponse([]), requests.ConnectionError("reset"), response])
    with pytest.raises(Failed):
        MediaBrowserClient(_server("emby"), session=session).download_remote_image("30895", "Backdrop", "https://example.com/backdrop.jpg")
    assert [call["method"] for call in session.calls] == ["GET", "POST", "GET"]


def test_remote_backdrop_download_success_needs_only_initial_snapshot():
    session = FakeSession([FakeResponse([]), FakeResponse(None, status_code=204)])
    MediaBrowserClient(_server("emby"), session=session).download_remote_image("30895", "Backdrop", "https://example.com/backdrop.jpg")
    assert [call["method"] for call in session.calls] == ["GET", "POST"]


def test_remote_backdrop_retry_limit(monkeypatch):
    delays = []
    monkeypatch.setattr(browser_module.time, "sleep", delays.append)
    session = FakeSession([FakeResponse([]), requests.ConnectionError("reset"), FakeResponse([]), requests.ConnectionError("reset"), FakeResponse([]), requests.ConnectionError("reset")])
    with pytest.raises(Failed, match="RemoteImages/Download failed: reset"):
        MediaBrowserClient(_server("emby"), session=session).download_remote_image("30895", "Backdrop", "https://example.com/backdrop.jpg")
    assert [call["method"] for call in session.calls] == ["GET", "POST", "GET", "POST", "GET", "POST"]
    assert delays == [1, 2]


@pytest.mark.parametrize("method,artwork", [("poster_update", "Poster"), ("background_update", "Background"), ("logo_update", "Logo"), ("square_art_update", "Square Art")])
def test_image_operation_errors_identify_artwork(monkeypatch, method, artwork):
    import modules.library as library_module

    logger = FakeLogger()
    monkeypatch.setattr(library_module, "logger", logger)
    library = _library(MediaBrowserClient(_server("emby"), session=FakeSession([])), kind="emby")
    library.image_update = MagicMock(side_effect=Failed("connection reset"))
    item = MediaBrowserItem({"Id": "show", "Type": "Series", "Name": "Example"}, library)
    assert getattr(library, method)(item, "https://example.com/image.jpg") == ("Reset", "Assets", "Failed")
    assert logger.error_messages == [f"Emby Image Error: Example | {artwork}: connection reset"]


@pytest.mark.parametrize("kind", ["jellyfin", "emby"])
@pytest.mark.parametrize("keys", [set(), {"episode-1"}])
def test_targeted_native_catalog_reads_preserve_complete_cache(kind, keys):
    library = _library(MediaBrowserClient(_server(kind), session=FakeSession([])), kind=kind)
    complete = [SimpleNamespace(ratingKey="show-1")]
    library._all_items = complete
    library._catalog_items_by_type = {"Series": complete}
    selected = SimpleNamespace(ratingKey="episode-1")
    library.fetch_item = MagicMock(return_value=selected)
    assert library.get_cached_items(target_keys=keys) == ([selected] if keys else [])
    assert library._all_items is complete
    assert library._catalog_items_by_type == {"Series": complete}
    assert library.fetch_item.call_count == len(keys)
    assert library.client.session.calls == []
    assert library.get_rating_keys(f"{kind}_all", "item", target_keys=keys) == ([("episode-1", "ratingKey")] if keys else [])
    assert library.fetch_item.call_count == 2 * len(keys)


@pytest.mark.parametrize("kind", ["jellyfin", "emby"])
def test_url_artwork_download_does_not_carry_the_server_credential(monkeypatch: pytest.MonkeyPatch, kind: str) -> None:
    # The library lends its session to image downloads (download_url_assets: true). The key goes to the server poster only.
    monkeypatch.setattr(library_module, "logger", FakeLogger())
    client = MediaBrowserClient(_server(kind))
    adapter = recording_session(client.session)
    library = _library(client, kind)
    library.session = client.session
    library.config.Requests = Requests("2.5.5", "14", "master", "nightly")
    with tempfile.TemporaryDirectory() as directory:
        library.pick_image("Title", {"url_poster": "https://images.example.invalid/poster.png"}, False, True, directory, image_type="poster", image_name="poster")
        library.check_image_for_overlay("http://media:8096/Items/movie-1/Images/Primary?tag=abc", directory)
    assert [request.headers.get("X-Emby-Token") for request in adapter.requests] == [None, "token"]


@pytest.mark.parametrize("kind", ["jellyfin", "emby"])
def test_client_api_request_carries_the_credential(kind: str) -> None:
    client = MediaBrowserClient(_server(kind))
    adapter = recording_session(client.session)
    client.request("GET", "/System/Info")
    assert adapter.requests[0].headers["X-Emby-Token"] == "token"


@pytest.mark.parametrize("kind", ["jellyfin", "emby"])
def test_client_drops_the_credential_on_a_server_redirect(monkeypatch: pytest.MonkeyPatch, kind: str, patch_util_logger: FakeLogger) -> None:
    # The server sends the request to another port or scheme. The token stays behind, and the user gets one warning.
    client = MediaBrowserClient(_server(kind))
    adapter = recording_session(client.session, redirect="https://media:8920/System/Info")
    client.request("GET", "/System/Info")
    assert [request.headers.get("X-Emby-Token") for request in adapter.requests] == ["token", None]
    assert len(patch_util_logger.warning_messages) == 1


@pytest.mark.parametrize("kind", ["jellyfin", "emby"])
def test_content_rating_keys_use_the_defaults_form(kind):
    """content_rating dynamic collections match addons such as gb/15 on Emby, which stores GB-15 (#3932)."""
    library = _library(MediaBrowserClient(_server(kind), session=FakeSession([])), kind=kind)
    ratings = ["GB-15", "gb/15", "FSK-16", "PG-13", "TV-MA", "15", None]
    library.get_all = lambda: [MediaBrowserItem({"Id": str(i), "Name": f"Movie {i}", "Type": "Movie", "OfficialRating": rating}, library) for i, rating in enumerate(ratings)]
    assert [tag.key for tag in library.get_tags("content_rating")] == ["15", "de/16", "gb/15", "PG-13", "TV-MA"]


class CollectionServer:
    """In-memory Jellyfin/Emby collections shared by every library on one server (#3920)."""

    def __init__(self, boxsets):
        self.boxsets = {row["Id"]: {"Type": "BoxSet", "ProviderIds": {}, **row} for row in boxsets}
        self.members = {row["Id"]: list(row.get("_members", [])) for row in boxsets}
        for row in self.boxsets.values():
            row.pop("_members", None)
        self.deleted, self.removed, self.created = [], [], []

    def items(self, params, **kwargs):
        if params.get("includeItemTypes") == "BoxSet":
            return [dict(row) for row in self.boxsets.values()]
        return [dict(row) for row in self.members.get(params.get("parentId"), [])]

    def get_item(self, item_id):
        return dict(self.boxsets.get(item_id, {}))

    def update_item(self, item_id, fields, current=None):
        self.boxsets[item_id].update(fields)
        return dict(self.boxsets[item_id])

    def delete_item(self, item_id):
        self.deleted.append(item_id)
        self.boxsets.pop(item_id)

    def remove_collection_items(self, collection_id, item_ids):
        self.removed.append((collection_id, list(item_ids)))
        self.members[collection_id] = [row for row in self.members[collection_id] if row["Id"] not in item_ids]

    def add_collection_items(self, collection_id, item_ids):
        self.members[collection_id].extend({"Id": item_id} for item_id in item_ids)

    def create_collection(self, name, item_ids=None, parent_id=None):
        new_id = f"new-{len(self.created) + 1}"
        self.created.append(new_id)
        self.boxsets[new_id] = {"Id": new_id, "Name": name, "Type": "BoxSet", "ProviderIds": {}}
        self.members[new_id] = [{"Id": item_id} for item_id in item_ids or []]
        return {"Id": new_id}


MOVIES = [{"Id": "m1", "Type": "Movie"}, {"Id": "m2", "Type": "Movie"}]
SHOWS = [{"Id": "s1", "Type": "Series"}, {"Id": "e1", "Type": "Episode", "SeriesId": "s1"}]


def _scoped_library(server_state, library_id, own_rows, scope, kind="jellyfin"):
    library = _library(server_state, kind=kind, server=_server(kind, collection_scope=scope))
    library.library_id = library_id
    library.name = library_id
    library.get_all = lambda: [MediaBrowserItem(row, library) for row in own_rows if row["Type"] in ("Movie", "Series")]
    return library


@pytest.mark.parametrize("kind", ["jellyfin", "emby"])
def test_shared_scope_reads_only_this_librarys_members(kind):
    state = CollectionServer([{"Id": "box", "Name": "IMDb Popular", "_members": MOVIES + SHOWS}])
    movies = _scoped_library(state, "movies", MOVIES, "shared", kind)
    shows = _scoped_library(state, "shows", SHOWS, "shared", kind)
    assert [item.ratingKey for item in movies.get_collection_items(movies.get_collection("IMDb Popular"), False)] == ["m1", "m2"]
    assert [item.ratingKey for item in shows.get_collection_items(shows.get_collection("IMDb Popular"), False)] == ["s1", "e1"]


def test_shared_scope_delete_keeps_collection_with_other_librarys_items():
    state = CollectionServer([{"Id": "box", "Name": "IMDb Top 250", "_members": MOVIES + SHOWS}])
    shows = _scoped_library(state, "shows", SHOWS, "shared")
    assert shows.delete(shows.get_collection("IMDb Top 250"), notify=False) is False
    assert state.deleted == []
    assert state.removed == [("box", ["e1", "s1"])]
    assert [row["Id"] for row in state.members["box"]] == ["m1", "m2"]


def test_shared_scope_delete_removes_collection_holding_only_this_librarys_items():
    state = CollectionServer([{"Id": "box", "Name": "Newly Released", "_members": SHOWS}])
    shows = _scoped_library(state, "shows", SHOWS, "shared")
    shows.delete(shows.get_collection("Newly Released"), notify=False)
    assert state.deleted == ["box"]


def test_library_scope_ignores_another_librarys_collection():
    state = CollectionServer([{"Id": "box", "Name": "IMDb Popular (movies)", "ProviderIds": {"KometaLibrary": "movies"}, "_members": MOVIES}])
    shows = _scoped_library(state, "shows", SHOWS, "library")
    with pytest.raises(Failed, match="not found"):
        shows.get_collection("IMDb Popular")
    assert shows.get_all_collections() == []


def test_library_scope_uses_its_own_named_collection_under_the_configured_title():
    state = CollectionServer(
        [
            {"Id": "movies-box", "Name": "IMDb Popular (movies)", "ProviderIds": {"KometaLibrary": "movies"}, "_members": MOVIES},
            {"Id": "shows-box", "Name": "IMDb Popular (shows)", "ProviderIds": {"KometaLibrary": "shows"}, "_members": SHOWS},
        ]
    )
    shows = _scoped_library(state, "shows", SHOWS, "library")
    collection = shows.get_collection("IMDb Popular")
    assert (collection.ratingKey, collection.title) == ("shows-box", "IMDb Popular")
    assert [(c.ratingKey, c.title) for c in shows.get_all_collections()] == [("shows-box", "IMDb Popular")]


def test_library_scope_claims_an_unmarked_collection_named_for_it():
    state = CollectionServer([{"Id": "box", "Name": "IMDb Popular (shows)", "ProviderIds": {"Imdb": "keep"}, "_members": SHOWS}])
    shows = _scoped_library(state, "shows", SHOWS, "library")
    assert shows.get_collection("IMDb Popular").ratingKey == "box"
    assert state.boxsets["box"]["ProviderIds"] == {"Imdb": "keep", "KometaLibrary": "shows"}


def test_library_scope_leaves_the_plain_named_collection_alone():
    state = CollectionServer([{"Id": "box", "Name": "IMDb Popular", "_members": MOVIES + SHOWS}])
    shows = _scoped_library(state, "shows", SHOWS, "library")
    with pytest.raises(Failed, match="not found"):
        shows.get_collection("IMDb Popular")
    assert state.boxsets["box"]["ProviderIds"] == {}


def test_library_scope_creates_a_collection_named_for_the_library():
    state = CollectionServer([{"Id": "box", "Name": "IMDb Popular (movies)", "ProviderIds": {"KometaLibrary": "movies"}, "_members": MOVIES}])
    shows = _scoped_library(state, "shows", SHOWS, "library")
    created = shows.create_blank_collection("IMDb Popular")
    assert (created.ratingKey, created.title) == ("new-1", "IMDb Popular")
    assert state.boxsets["new-1"]["Name"] == "IMDb Popular (shows)"
    assert state.boxsets["new-1"]["ProviderIds"] == {"KometaLibrary": "shows"}
    assert state.boxsets["box"]["ProviderIds"] == {"KometaLibrary": "movies"}


def test_library_scope_names_and_marks_emby_collections_created_with_members():
    state = CollectionServer([])
    shows = _scoped_library(state, "shows", SHOWS, "library", kind="emby")
    shows.alter_collection([MediaBrowserItem(SHOWS[0], shows)], "IMDb Popular")
    assert state.boxsets["new-1"]["Name"] == "IMDb Popular (shows)"
    assert state.boxsets["new-1"]["ProviderIds"] == {"KometaLibrary": "shows"}


@pytest.mark.parametrize("kind", ["jellyfin", "emby"])
def test_collection_scope_setting(kind):
    from modules.media_server import build_media_server

    assert build_media_server("server", {"type": kind, "url": "http://media:8096", "token": "t"}).collection_scope == "shared"
    assert build_media_server("server", {"type": kind, "url": "http://media:8096", "token": "t", "collection_scope": "Library"}).collection_scope == "library"
    with pytest.raises(Failed, match="collection_scope must be one of shared, library"):
        build_media_server("server", {"type": kind, "url": "http://media:8096", "token": "t", "collection_scope": "per-library"})


def test_shared_scope_counts_only_this_librarys_members():
    """minimum_items and delete_collections less: count what this library manages, not the server-wide total."""
    state = CollectionServer([{"Id": "box", "Name": "IMDb Popular", "ChildCount": 4, "_members": MOVIES + SHOWS}])
    shows = _scoped_library(state, "shows", SHOWS, "shared")
    assert shows.get_collection("IMDb Popular").childCount == 2
    state.boxsets["box"].update({"Name": "IMDb Popular (shows)", "ProviderIds": {"KometaLibrary": "shows"}})
    assert _scoped_library(state, "shows", SHOWS, "library").get_collection("IMDb Popular").childCount == 4


def test_builder_reports_a_kept_shared_collection():
    from tests.factories import make_builder

    collection = SimpleNamespace(title="IMDb Top 250")
    builder = make_builder(library=SimpleNamespace(delete_collection=lambda obj: False))
    builder.obj, builder.playlist, builder.smart_label_collection, builder.Type = collection, False, False, "Collection"
    assert builder.delete() == "Collection IMDb Top 250 kept because other libraries still have items in it"
    assert builder.deleted is False


def test_renamed_default_cleanup_keeps_a_collection_another_library_uses(monkeypatch):
    """Renaming a default in the TV library doesn't delete the Movies collection under the old name (#3985)."""
    from modules import builder as builder_module
    from tests.factories import make_builder

    builder_logger, browser_logger = FakeLogger(), FakeLogger()
    monkeypatch.setattr(builder_module, "logger", builder_logger)
    monkeypatch.setattr(browser_module, "logger", browser_logger)
    state = CollectionServer([{"Id": "box", "Name": "IMDb Popular", "_members": MOVIES}])
    shows = _scoped_library(state, "shows", SHOWS, "shared")
    make_builder(library=shows)._delete_collections_named(["IMDb Popular"])
    assert state.deleted == []
    assert [row["Id"] for row in state.members["box"]] == ["m1", "m2"]
    # The library logs that it kept the collection; the builder doesn't also report it as deleted.
    assert builder_logger.info_messages == []
    assert browser_logger.info_messages == ["Collection IMDb Popular kept because 2 items from other libraries remain; removed 0 items from shows"]


def test_library_scope_reads_emby_lowercased_owner_key():
    """Emby can return provider ID keys lower-cased."""
    state = CollectionServer([{"Id": "box", "Name": "IMDb Popular (shows)", "ProviderIds": {"kometalibrary": "shows"}, "_members": SHOWS}])
    shows = _scoped_library(state, "shows", SHOWS, "library", kind="emby")
    collection = shows.get_collection("IMDb Popular")
    assert (collection.ratingKey, collection.title) == ("box", "IMDb Popular")
    assert state.boxsets["box"]["ProviderIds"] == {"kometalibrary": "shows"}
    movies = _scoped_library(state, "movies", MOVIES, "library", kind="emby")
    assert movies.get_all_collections() == []


def test_shared_scope_spots_collections_holding_only_other_librarys_items():
    """Library operations skip these: every library on the server lists every collection (#3985)."""
    state = CollectionServer(
        [
            {"Id": "tv", "Name": "Reality", "_members": SHOWS},
            {"Id": "mixed", "Name": "IMDb Popular", "_members": MOVIES + SHOWS},
            {"Id": "empty", "Name": "Empty", "_members": []},
        ]
    )
    movies = _scoped_library(state, "movies", MOVIES, "shared")
    tv, mixed, empty = (movies.get_collection(name) for name in ("Reality", "IMDb Popular", "Empty"))
    assert [movies.collection_belongs_to_other_libraries(c) for c in (tv, mixed, empty)] == [True, False, False]


def test_shared_scope_treats_a_collection_it_cannot_read_as_another_librarys(monkeypatch):
    """Nothing is deleted or changed on a guess when the members can't be read."""
    logger = FakeLogger()
    monkeypatch.setattr(browser_module, "logger", logger)
    state = CollectionServer([{"Id": "box", "Name": "IMDb Popular", "_members": MOVIES}])
    movies = _scoped_library(state, "movies", MOVIES, "shared")
    collection = movies.get_collection("IMDb Popular")

    def fail(params, **kwargs):
        raise Failed("Jellyfin Error: 503")

    state.items = fail
    assert movies.collection_belongs_to_other_libraries(collection) is True
    assert "Skipping collection IMDb Popular; its items could not be read" in logger.warning_messages[0]


def test_library_scope_never_reports_a_collection_as_another_librarys():
    state = CollectionServer([{"Id": "box", "Name": "Reality (movies)", "ProviderIds": {"KometaLibrary": "movies"}, "_members": SHOWS}])
    movies = _scoped_library(state, "movies", MOVIES, "library")
    assert movies.collection_belongs_to_other_libraries(movies.get_collection("Reality")) is False


READ_ONLY_DTO = {
    "Trickplay": {"src": {"320": {"Width": 320, "Height": 180, "TileWidth": 10, "TileHeight": 10, "ThumbnailCount": 100, "Interval": 10000, "Bandwidth": 1}}},
    "MediaSources": [{"Id": "src"}],
    "MediaStreams": [{"Type": "Video"}],
    "Chapters": [{"StartPositionTicks": 0}],
    "ImageBlurHashes": {"Primary": {"tag": "hash"}},
    "UserData": {"Played": True},
    "_kometa_collections": ["Example"],
}


@pytest.mark.parametrize("kind", ["jellyfin", "emby"])
def test_metadata_update_omits_read_only_fields(kind):
    """Jellyfin 12 answers 500 when POST /Items/{id} echoes the read-only Trickplay field (#3919)."""
    session = FakeSession([FakeResponse({"Id": "558", "Name": "Star Trek", "Overview": "Old", "Tags": ["Old"], **READ_ONLY_DTO}), FakeResponse(None, status_code=204)])
    client = MediaBrowserClient(_server(kind), session=session)
    returned = client.update_item("558", {"Overview": "New"})
    assert session.calls[1]["json"] == {"Id": "558", "Name": "Star Trek", "Overview": "New", "Tags": ["Old"]}
    assert returned["Trickplay"] == READ_ONLY_DTO["Trickplay"]


@pytest.mark.parametrize("kind", ["jellyfin", "emby"])
def test_metadata_batch_omits_read_only_fields(kind):
    from modules.native_metadata import apply_edit

    session = FakeSession([FakeResponse(None, status_code=204), FakeResponse(None, status_code=204)])
    library = _library(MediaBrowserClient(_server(kind), session=session), kind=kind)
    item = MediaBrowserItem({"Id": "movie", "Type": "Movie", "Name": "Movie", "Overview": "Keep", "Tags": [], **READ_ONLY_DTO}, library)
    with library.batch_metadata_updates():
        apply_edit(library, item, tags={"label": (["Overlay"], [])})
    metadata = session.calls[0]["json"]
    assert metadata["Tags"] == ["Overlay"] and metadata["Overview"] == "Keep" and metadata["Name"] == "Movie"
    assert not set(metadata) & set(READ_ONLY_DTO)


def test_batch_add_label_continues_after_a_failed_item(monkeypatch):
    logger = MagicMock()
    monkeypatch.setattr(browser_module, "logger", logger)
    library = _library(MediaBrowserClient(_server(), session=FakeSession([])))
    items = [MediaBrowserItem({"Id": str(i), "Type": "Movie", "Name": f"Movie {i}", "Tags": []}, library) for i in range(3)]
    labeled = []

    def edit_tags(attr, item, add_tags=None, do_print=True):
        if item.ratingKey == "1":
            raise Failed("Jellyfin Error: POST /Items/1 failed: 500 Error processing request")
        labeled.append(item.ratingKey)

    monkeypatch.setattr(library, "edit_tags", edit_tags)
    library.batch_add_label(items, "Overlay")
    assert labeled == ["0", "2"]
    assert any("Movie 1" in call.args[0] for call in logger.error.call_args_list)
    assert any("1 items didn't get the Overlay label" in call.args[0] for call in logger.warning.call_args_list)


def test_item_imdb_ids_are_normalized():
    library = _library(MediaBrowserClient(_server("emby"), session=FakeSession([])), kind="emby")
    library.imdb_rating_key_map = {}
    library.imdb_map = {}
    items = [
        MediaBrowserItem({"Id": "1", "Name": "Digits", "Type": "Movie", "ProviderIds": {"Imdb": "1523606"}}, library),
        MediaBrowserItem({"Id": "2", "Name": "Prefixed", "Type": "Movie", "ProviderIds": {"IMDB": "tt0113277"}}, library),
        MediaBrowserItem({"Id": "3", "Name": "Malformed", "Type": "Movie", "ProviderIds": {"Imdb": "nm0000123"}}, library),
    ]
    assert [item.imdb_id for item in items] == ["tt1523606", "tt0113277", None]
    library.map_guids(items)
    assert library.imdb_map == {"tt1523606": ["1"], "tt0113277": ["2"]}


def test_new_collection_joins_the_loaded_catalog_without_a_reload():
    session = FakeSession(
        [
            FakeResponse({"Items": [{"Id": "col-1", "Name": "Alien", "Type": "BoxSet", "ChildCount": 4}], "TotalRecordCount": 1}),
            FakeResponse({"Id": "col-2"}),
            FakeResponse({"Id": "col-2", "Name": "Heat", "Type": "BoxSet", "ChildCount": 0}),
        ]
    )
    library = _library(MediaBrowserClient(_server(), session=session))
    assert library.get_collection("Alien").ratingKey == "col-1"
    created = library.create_blank_collection("Heat")
    assert library.get_collection("Heat") is created
    assert [collection.ratingKey for collection in library.get_all_collections()] == ["col-1", "col-2"]
    assert len(session.calls) == 3
    assert session.responses == []


def test_emby_collection_created_with_members_joins_the_loaded_catalog():
    session = FakeSession(
        [
            FakeResponse({"Items": [{"Id": "col-1", "Name": "Alien", "Type": "BoxSet"}], "TotalRecordCount": 1}),
            FakeResponse({"Id": "col-2"}),
            FakeResponse({"Id": "col-2", "Name": "Star Trek Stuff", "Type": "BoxSet", "ChildCount": 1}),
        ]
    )
    library = _library(MediaBrowserClient(_server("emby"), session=session), kind="emby")
    library.alter_collection(["558"], "Star Trek Stuff")
    assert library.get_collection("Star Trek Stuff").ratingKey == "col-2"
    assert len(session.calls) == 3
    assert session.responses == []


class FakeOrderedCollectionClient:
    """A Jellyfin collection as the server keeps it: added members go to the end and removal keeps the rest in place.

    With ``keeps_order=False`` it behaves like a server that ignores DisplayOrder "Default" and always sorts by ID.
    """

    def __init__(self, members, display_order="PremiereDate", keeps_order=True, fail_add=False):
        self.members = list(members)
        self.display_order = display_order
        self.keeps_order = keeps_order
        self.fail_add = fail_add
        self.calls = []

    def update_item(self, item_id, fields, current=None):
        self.calls.append(("update", dict(fields)))
        self.display_order = fields.get("DisplayOrder", self.display_order)
        return {"Id": item_id, "DisplayOrder": self.display_order}

    def items(self, params, **kwargs):
        self.calls.append(("items", params.get("parentId")))
        members = self.members if self.keeps_order and self.display_order == "Default" else sorted(self.members)
        return [{"Id": key} for key in members]

    def remove_collection_items(self, collection_id, item_ids):
        self.calls.append(("remove", list(item_ids)))
        self.members = [key for key in self.members if key not in set(item_ids)]

    def add_collection_items(self, collection_id, item_ids):
        self.calls.append(("add", list(item_ids)))
        if self.fail_add:
            raise Failed("POST /Collections/col-1/Items failed: 500")
        self.members.extend(key for key in item_ids if key not in self.members)


def _ordered_collection(library, display_order="PremiereDate"):
    return library._wrap_collection({"Id": "col-1", "Name": "Ordered", "Type": "BoxSet", "DisplayOrder": display_order})


def _items(library, *keys):
    return [MediaBrowserItem({"Id": key, "Name": key, "Type": "Movie"}, library) for key in keys]


@pytest.mark.parametrize(
    "current,desired,moved",
    [
        (["a", "b", "c"], ["a", "b", "c"], []),
        (["c", "b", "a"], ["a", "b", "c"], ["b", "c"]),
        (["b", "a", "c", "d"], ["a", "b", "c", "d"], ["b", "c", "d"]),
        (["a", "b", "d", "c"], ["a", "b", "c", "d"], ["d"]),
        (["d", "a", "b", "c"], ["a", "b", "c", "d"], ["d"]),
        ([], [], []),
    ],
)
def test_members_to_move_keeps_the_longest_ordered_leading_run(current, desired, moved):
    assert browser_module._members_to_move(current, desired) == moved
    # Removing the moved members and adding them back at the end gives the desired order.
    assert [key for key in current if key not in moved] + moved == desired


@pytest.mark.parametrize("order,expected,moved", [("custom", ["4", "1", "3", "2"], ["1", "3", "2"]), ("custom.asc", ["4", "1", "3", "2"], ["1", "3", "2"]), ("custom.desc", ["2", "3", "1", "4"], ["1", "4"])])
def test_jellyfin_custom_order_reorders_by_remove_and_add(monkeypatch, order, expected, moved):
    logger = FakeLogger()
    monkeypatch.setattr(browser_module, "logger", logger)
    client = FakeOrderedCollectionClient(["1", "2", "3", "4"])
    library = _library(client)
    collection = _ordered_collection(library)
    library.sort_collection_items(collection, _items(library, "4", "1", "3", "2"), order)
    assert client.members == expected
    assert client.display_order == "Default"
    assert collection.data["DisplayOrder"] == "Default"
    assert collection.collectionSort == 2
    assert [call for call in client.calls if call[0] in ("remove", "add")] == [("remove", moved), ("add", moved)]
    assert logger.warning_messages == []


def test_jellyfin_custom_order_makes_no_changes_when_already_ordered(monkeypatch):
    monkeypatch.setattr(browser_module, "logger", FakeLogger())
    client = FakeOrderedCollectionClient(["1", "2", "3"], display_order="Default")
    library = _library(client)
    library.sort_collection_items(_ordered_collection(library, "Default"), _items(library, "1", "2", "3"), "custom")
    assert client.calls == [("items", "col-1")]


def test_jellyfin_custom_order_keeps_members_the_run_did_not_return(monkeypatch):
    monkeypatch.setattr(browser_module, "logger", FakeLogger())
    # "x" stays from an earlier append-mode run; "z" was found this run but isn't in the collection, so it isn't added.
    client = FakeOrderedCollectionClient(["x", "1", "2"], display_order="Default")
    library = _library(client)
    library.sort_collection_items(_ordered_collection(library, "Default"), _items(library, "2", "z", "1", "2"), "custom")
    assert client.members == ["2", "1", "x"]


def _ordering_library(client, library_id, own_keys):
    library = _library(client)
    library.library_id = library.name = library_id
    library.get_all = lambda: _items(library, *own_keys)
    return library


@pytest.mark.parametrize("order", ["custom", "custom.desc"])
def test_jellyfin_custom_order_leaves_other_librarys_items_in_place_in_a_shared_collection(monkeypatch, order):
    """Two libraries ordering one shared collection don't move each other's items, so a second pass changes nothing (#3985)."""
    monkeypatch.setattr(browser_module, "logger", FakeLogger())
    client = FakeOrderedCollectionClient(["m1", "s1", "m2", "s2", "m3"], display_order="Default")
    movies = _ordering_library(client, "movies", ["m1", "m2", "m3"])
    shows = _ordering_library(client, "shows", ["s1", "s2"])
    movie_order, show_order = ["m3", "m1", "m2"], ["s2", "s1"]
    if order == "custom.desc":
        movie_order, show_order = movie_order[::-1], show_order[::-1]
    for _ in range(2):
        movies.sort_collection_items(_ordered_collection(movies, "Default"), _items(movies, "m3", "m1", "m2"), order)
        shows.sort_collection_items(_ordered_collection(shows, "Default"), _items(shows, "s2", "s1"), order)
    assert [key for key in client.members if key.startswith("m")] == movie_order
    assert [key for key in client.members if key.startswith("s")] == show_order
    client.calls.clear()
    movies.sort_collection_items(_ordered_collection(movies, "Default"), _items(movies, "m3", "m1", "m2"), order)
    shows.sort_collection_items(_ordered_collection(shows, "Default"), _items(shows, "s2", "s1"), order)
    assert [call for call in client.calls if call[0] in ("remove", "add")] == []


def test_jellyfin_custom_order_keeps_other_librarys_items_where_they_are(monkeypatch):
    monkeypatch.setattr(browser_module, "logger", FakeLogger())
    # "x" is this library's, from an earlier append-mode run; "s1" belongs to another library.
    client = FakeOrderedCollectionClient(["m1", "s1", "x", "m2"], display_order="Default")
    movies = _ordering_library(client, "movies", ["m1", "m2", "x"])
    movies.sort_collection_items(_ordered_collection(movies, "Default"), _items(movies, "m2", "m1"), "custom")
    assert client.members == ["m2", "s1", "m1", "x"]


def test_jellyfin_custom_order_warns_when_the_server_does_not_keep_it(monkeypatch):
    logger = FakeLogger()
    monkeypatch.setattr(browser_module, "logger", logger)
    client = FakeOrderedCollectionClient(["1", "2", "3"], keeps_order=False)
    library = _library(client)
    library.sort_collection_items(_ordered_collection(library), _items(library, "3", "2", "1"), "custom")
    assert len(logger.warning_messages) == 1
    assert "needs Jellyfin 10.11.5 or later" in logger.warning_messages[0]


def test_jellyfin_custom_order_reports_members_it_could_not_add_back(monkeypatch):
    monkeypatch.setattr(browser_module, "logger", FakeLogger())
    client = FakeOrderedCollectionClient(["1", "2", "3"], display_order="Default", fail_add=True)
    library = _library(client)
    with pytest.raises(Failed, match="2 items were removed from Ordered to reorder it and could not be added back"):
        library.sort_collection_items(_ordered_collection(library, "Default"), _items(library, "3", "1", "2"), "custom")


def test_jellyfin_custom_order_skips_during_a_metadata_batch(monkeypatch):
    logger = FakeLogger()
    monkeypatch.setattr(browser_module, "logger", logger)
    client = FakeOrderedCollectionClient(["1", "2"])
    client._metadata_write_queue = {}
    library = _library(client)
    library.sort_collection_items(_ordered_collection(library), _items(library, "2", "1"), "custom")
    assert client.calls == []
    assert "metadata update batch" in logger.warning_messages[0]


def test_jellyfin_custom_order_runs_through_builder(monkeypatch):
    from modules import builder as builder_module
    from tests.factories import make_builder

    monkeypatch.setattr(builder_module, "logger", FakeLogger())
    monkeypatch.setattr(browser_module, "logger", FakeLogger())
    client = FakeOrderedCollectionClient(["1", "2", "3"])
    library = _library(client)
    builder = make_builder(library=library, obj=_ordered_collection(library), custom_sort="custom", found_items=_items(library, "3", "1", "2"))
    builder.sort_collection()
    assert client.members == ["3", "1", "2"]


@pytest.mark.parametrize("server_type", ["jellyfin", "emby"])
@pytest.mark.parametrize("source", ["server", "plex"])
@pytest.mark.parametrize("image_type,native_type", [("poster", "Primary"), ("background", "Backdrop"), ("logo", "Logo"), ("square_art", "Thumb")])
def test_server_image_source_uses_remote_provider_choices(server_type, source, image_type, native_type):
    client = MediaBrowserClient(_server(server_type))
    library = _library(client, kind=server_type)
    client.request = MagicMock(return_value={"Images": [{"Type": native_type, "Url": "https://provider.example/original.png"}]})
    client.download_remote_image = MagicMock()
    item = MediaBrowserItem({"Id": "item-one", "Type": "Movie"}, library)
    assert library.image_update(item, None, tmdb=(source, None), image_type=image_type) == ("Reset", library.server.type_label, "Updated")
    client.request.assert_called_once_with("GET", "/Items/item-one/RemoteImages", params={"type": native_type, "limit": 20})
    client.download_remote_image.assert_called_once_with("item-one", native_type, "https://provider.example/original.png")


@pytest.mark.parametrize("server_type", ["jellyfin", "emby"])
def test_server_image_source_missing_does_not_write(server_type):
    client = MediaBrowserClient(_server(server_type))
    library = _library(client, kind=server_type)
    client.request = MagicMock(return_value={"Images": []})
    client.download_remote_image = MagicMock()
    item = MediaBrowserItem({"Id": "one", "Type": "Episode"}, library)
    assert library.image_update(item, None, tmdb=("server", None)) == ("Reset", library.server.type_label, "Missing")
    client.download_remote_image.assert_not_called()


@pytest.mark.parametrize("kind", ["jellyfin", "emby"])
@pytest.mark.parametrize("width,height,expected", [(854, 480, "480p"), (720, 480, "480p"), (1024, 576, "576p"), (1024, 432, "576p"), (1920, 800, "1080p")])
def test_resolution_uses_sd_height_without_losing_cropped_hd(kind, width, height, expected):
    library = _library(MediaBrowserClient(_server(kind), session=FakeSession([])), kind=kind)
    item = MediaBrowserItem({"Id": "one", "Type": "Episode", "MediaSources": [{"MediaStreams": [{"Type": "Video", "Width": width, "Height": height}]}]}, library)
    assert library._search_metadata(item).data["versions"][0]["resolution"] == expected


@pytest.mark.parametrize("kind", ["jellyfin", "emby"])
@pytest.mark.parametrize("item_type", ["Series", "Season", "Episode"])
@pytest.mark.parametrize("reset_origin", ["operation", "external"])
@pytest.mark.parametrize("legacy_cache", [False, True])
def test_reset_poster_reapplies_unchanged_overlays_and_tracks_applied_tag(tmp_path, monkeypatch, kind, item_type, reset_origin, legacy_cache):
    from copy import deepcopy

    from PIL import Image

    from modules import cache as cache_module
    from modules import overlays as overlays_module
    from modules.cache import Cache
    from modules.overlays import Overlays

    logger = FakeLogger()
    monkeypatch.setattr(cache_module, "logger", logger)
    monkeypatch.setattr(overlays_module, "logger", logger)
    cache = Cache(str(tmp_path / "config.yml"), 30)
    record = {"Id": "one", "Name": "Example", "Type": item_type, "ImageTags": {"Primary": "original"}, "Tags": []}
    client = MediaBrowserClient(_server(kind))
    library = _library(client, kind=kind)
    library.config.Cache = cache
    library.image_table_name = cache.get_image_table_name("PosterReset")
    library.session = client.session
    library.overlay_backup = str(tmp_path / "backup")
    library.overlay_folder = str(tmp_path)
    library.remove_overlays = library.reapply_overlays = library.assets_for_all = library.is_music = False
    library.reset_overlays = None
    library.asset_directory = library.collection_asset_directory = []
    library.asset_folders = library.create_asset_folders = False
    library.asset_depth = library.plex_bulk_edit_batch_size = 0
    library.overlay_artwork_filetype = "png"
    library.overlay_artwork_quality = None
    client.get_item = MagicMock(side_effect=lambda *args, **kwargs: deepcopy(record))
    client.update_item = MagicMock(side_effect=lambda identity, fields: record.update(fields))

    def upload(*args):
        record["ImageTags"] = {"Primary": f"applied-{client.upload_image.call_count}"}

    client.upload_image = MagicMock(side_effect=upload)
    client.download_remote_image = MagicMock(side_effect=lambda *args: record.update(ImageTags={"Primary": "replacement"}))
    downloads = []

    def download(title, url, path, **kwargs):
        downloads.append(url)
        path += ".png"
        Image.new("RGB", (10, 15), "blue" if "replacement" in url else "red").save(path)
        return SimpleNamespace(location=path)

    library.config.Requests = SimpleNamespace(download_image=download)
    item = MediaBrowserItem(deepcopy(record), library)
    library.get_all = lambda **kwargs: [item]
    library.search = lambda **kwargs: [item] if kwargs.get("label") in item.tags else []
    definition = SimpleNamespace(name="blur(2)", mapping_name="Blur", variables=[], updated=False, image=None, get_overlay_compare=lambda: "unchanged")
    engine = Overlays.__new__(Overlays)
    engine.library = library
    engine.cache = cache
    engine.compile_overlays = lambda target_keys=None: ({item.ratingKey: (item, ["Blur"])}, {"Blur": definition})
    engine.run_overlays()
    if legacy_cache:
        table = f"{library.image_table_name}_overlays"
        _location, compare = cache.query_overlay_poster(item.ratingKey, table)
        cache.update_overlay_poster(item.ratingKey, table, library.find_poster_url(item).replace("applied-1", "original"), compare)
    engine.run_overlays()
    assert cache.query_overlay_poster(item.ratingKey, f"{library.image_table_name}_overlays")[0].startswith("mediabrowser-artwork-v1:")
    assert client.upload_image.call_count == 1
    assert len(downloads) == 1
    assert any("Overlay Update Not Needed" in message for message in logger.info_messages)
    if reset_origin == "operation":
        # Legacy entries stored the source poster, so its URL may already equal
        # the reset original. The operation must still refresh that backup.
        table = f"{library.image_table_name}_overlays"
        location, compare = cache.query_overlay_poster(item.ratingKey, table)
        cache.update_overlay_poster(item.ratingKey, table, location.replace("applied-1", "replacement"), compare)
        assert library.image_update(item, None, tmdb=("server", "https://provider.example/poster.png")) == ("Reset", library.server.type_label, "Updated")
        assert cache.query_overlay_state(item.ratingKey, f"{library.image_table_name}_overlay_state") == {}
    else:
        record["ImageTags"] = {"Primary": "replacement"}
        assert cache.query_overlay_state(item.ratingKey, f"{library.image_table_name}_overlay_state")
    assert item.tags == ["Overlay"]  # The server preserves the old tag during reset.
    engine.run_overlays()
    assert client.upload_image.call_count == 2
    assert len(downloads) == 2
    assert "replacement" in downloads[-1]
    location, _compare = cache.query_overlay_poster(item.ratingKey, f"{library.image_table_name}_overlays")
    assert "applied-2" in location
    engine.run_overlays()
    assert client.upload_image.call_count == 2
    with Image.open(tmp_path / "backup" / "one.png") as backup:
        assert backup.getpixel((0, 0)) == (0, 0, 255)
    assert logger.error_messages == []
    cache.connection.close()


@pytest.mark.parametrize("field", list(browser_module.DESCENDING_COLLECTION_SORTS))
@pytest.mark.parametrize("through_query", [False, True])
def test_jellyfin_descending_collection_sorts_all_members(monkeypatch, field, through_query):
    from tests.factories import make_builder

    logger = FakeLogger()
    monkeypatch.setattr(browser_module, "logger", logger)
    monkeypatch.setattr("modules.builder.logger", logger)
    client = FakeOrderedCollectionClient(["missing", "low", "other", "high", "tie"])
    library = _library(client)
    library._library_item_ids = {"missing", "low", "high", "tie"}
    text = field in browser_module.TEXT_COLLECTION_SORTS
    low, high = ("a", "z") if text else (2, 10)
    rows = {key: {"Id": key, "Name": key, "Type": "Movie"} for key in client.members}
    for key, value in (("low", low), ("high", high), ("tie", high)):
        source = rows[key].setdefault("UserData", {}) if field in browser_module.USER_COLLECTION_SORTS else rows[key]
        source[browser_module.DESCENDING_COLLECTION_SORTS[field]] = value
    if field == "title":
        rows["missing"].pop("Name")
    original_items = client.items
    client.items = lambda params: [rows[row["Id"]] for row in original_items(params)]
    collection = _ordered_collection(library)
    if through_query:
        library.collection_order_query(collection, f"{field}.desc")
    else:
        # The low item is the only builder result: append-mode members must also be sorted.
        make_builder(library=library, obj=collection, found_items=_items(library, "low"), custom_sort=[f"{field}.desc"]).sort_collection()
    assert client.members == ["high", "tie", "other", "low", "missing"]
    assert client.display_order == "Default"
    mutations = [call for call in client.calls if call[0] in ("remove", "add")]
    library.sort_collection_items(collection, [], [f"{field}.desc"])
    assert [call for call in client.calls if call[0] in ("remove", "add")] == mutations
    assert logger.warning_messages == []
