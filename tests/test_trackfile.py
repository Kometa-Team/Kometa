import builtins
import contextlib
import json
import os
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, Mock

import pytest
import requests
from jsonschema import Draft7Validator, ValidationError

import modules.builder as builder_module
from modules import trackfile
from modules.builder import CollectionBuilder
from modules.mediabrowser import Emby, EmbyMediaServer, Jellyfin, JellyfinMediaServer, MediaBrowserClient
from modules.silo import Silo, SiloClient, SiloMediaServer
from modules.util import BuilderValidationError, CollectionNotFound, Failed
from tests.conftest import FakeLogger
from tests.factories import make_builder

_LIBRARY_DEFAULTS = {
    "collections": [],
    "asset_directory": [],
    "collection_asset_directory": [],
    "changes_webhooks": [],
    "ignore_ids": [],
    "ignore_imdb_ids": [],
    "users": [],
    "show_filtered": False,
    "show_unfiltered": False,
    "show_options": False,
    "show_missing": False,
    "save_report": False,
    "missing_only_released": False,
    "only_filter_missing": False,
    "asset_folders": False,
    "create_asset_folders": False,
    "delete_below_minimum": False,
    "delete_not_scheduled": False,
    "mass_collection_mode": None,
    "default_collection_order": None,
    "minimum_items": 1,
    "sync_mode": "append",
    "Radarr": None,
    "Sonarr": None,
    "Lidarr": None,
    "Seerr": None,
    "Tautulli": None,
    "Tracearr": None,
}

_GENERAL_DEFAULTS = {
    "playlist_sync_to_users": [],
    "playlist_exclude_users": [],
    "playlist_sync_to_user": [],
    "playlist_exclude_user": [],
    "sync_mode": "append",
    "minimum_items": 1,
    "delete_below_minimum": False,
    "delete_not_scheduled": False,
    "show_filtered": False,
    "show_unfiltered": False,
    "show_options": False,
    "show_missing": False,
    "save_report": False,
    "missing_only_released": False,
    "only_filter_missing": False,
    "ignore_ids": [],
    "ignore_imdb_ids": [],
}


def plex_track(artist, album, title, rating_key, duration=0, parent_year=None, parent_rating_key=None, original_title=None):
    return SimpleNamespace(
        grandparentTitle=artist,
        parentTitle=album,
        title=title,
        ratingKey=rating_key,
        duration=duration,
        parentYear=parent_year,
        parentRatingKey=parent_rating_key,
        originalTitle=original_title,
        guids=[],
    )


def make_music_library(tracks, albums=None):
    albums = albums or []
    get_all = Mock(side_effect=lambda builder_level="track", load=False: list(albums) if builder_level == "album" else list(tracks))
    return SimpleNamespace(
        name="Music",
        type="Artist",
        is_music=True,
        is_movie=False,
        is_show=False,
        get_all=get_all,
        PlexServer=SimpleNamespace(machineIdentifier="machine-1"),
    )


def _builder_config():
    return SimpleNamespace(
        no_report=False,
        no_missing=False,
        Cache=None,
        FlickList=None,
        Listrr=None,
        WeTrakr=None,
        LastFM=None,
        YouTubeMusic=None,
        MyAnimeList=None,
        general={k: list(v) if isinstance(v, list) else v for k, v in _GENERAL_DEFAULTS.items()},
        get_service_lock=lambda key: contextlib.nullcontext(),
    )


def _builder_metadata():
    return SimpleNamespace(language="en", type="Custom", asset_directory=[], collection_asset_directory=[], asset_directory_is_mapping=False)


def _hydrate_library_for_builder(library, *, is_movie=False, is_show=False, is_music=False, lib_type="Movie"):
    for attr, default in _LIBRARY_DEFAULTS.items():
        setattr(library, attr, list(default) if isinstance(default, list) else default)
    library.is_movie, library.is_show, library.is_music, library.type = is_movie, is_show, is_music, lib_type
    library.Plex = SimpleNamespace(language="en", type="artist" if is_music else "show" if is_show else "movie")
    library.PlexServer = SimpleNamespace(machineIdentifier="machine-1")
    library.split = lambda value: (value.lower(), "", value)
    library.get_collection = lambda name, force_search=False: (_ for _ in ()).throw(CollectionNotFound("Not found"))
    library.get_playlist = lambda name: (_ for _ in ()).throw(Failed("Not found"))
    return library


class FakeSession:
    def __init__(self):
        self.headers = {}
        self.verify = True
        self.calls = []

    def request(self, method, url, **kwargs):
        self.calls.append((method, url, kwargs))
        raise AssertionError(f"Unexpected network call: {method} {url}")


def _make_builder_library(kind):
    if kind in ("plex_movie", "plex_show", "plex_music"):
        is_movie, is_show, is_music = kind == "plex_movie", kind == "plex_show", kind == "plex_music"
        lib_type = "Artist" if is_music else "Show" if is_show else "Movie"
        return _hydrate_library_for_builder(SimpleNamespace(name=f"Test {lib_type}", server=None), is_movie=is_movie, is_show=is_show, is_music=is_music, lib_type=lib_type), None
    session = FakeSession()
    if kind in ("jellyfin", "emby"):
        server = (JellyfinMediaServer if kind == "jellyfin" else EmbyMediaServer)(url="http://media:8096", token="token", name="Cinema", user_id="user-1")
        library_class, client = (Jellyfin if kind == "jellyfin" else Emby), MediaBrowserClient(server, session=session)
    else:
        server = SiloMediaServer(url="http://silo:8090", token="token", name="Shelf", profile_id="profile")
        library_class, client = Silo, SiloClient(server, session=session)
    library = library_class.__new__(library_class)
    library.server, library.client, library.url, library.library_id, library.name = server, client, server.url, "lib-1", "Films"
    library.timeout, library.stats = server.timeout, {"deleted": 0}
    library.config = SimpleNamespace(notify=lambda *a, **k: None, notify_delete=lambda *a, **k: None)
    return _hydrate_library_for_builder(library, is_movie=True, lib_type="Movie"), session


@pytest.fixture(autouse=True)
def patch_loggers(monkeypatch):
    fake_logger = FakeLogger()
    monkeypatch.setattr(trackfile, "logger", fake_logger)
    monkeypatch.setattr(builder_module, "logger", fake_logger)
    return fake_logger


def test_csv_aliases_bom_extra_columns_order_and_duplicate_deduplication(tmp_path):
    csv_path = tmp_path / "export.csv"
    csv_path.write_text(
        "\ufeffPlaylist name,Type,Artist name,Album,Track name,ISRC,Spotify - id\n"
        "Road Trip,track,Second Artist,Album B,Second Song,US123,sp-2\n"
        "Other Playlist,track,First Artist,Album A,First Song,US456,sp-1\n"
        "Road Trip,track,Second Artist,Album B,Second Song,US123,sp-2\n"
        "Road Trip,track,Third Artist,Album C,Third Song,US789,sp-3\n"
        " , , , , , , \n",
        encoding="utf-8",
    )
    library = make_music_library(
        [
            plex_track("First Artist", "Album A", "First Song", 101, 180000),
            plex_track("Second Artist", "Album B", "Second Song", 202, 210000),
            plex_track("Third Artist", "Album C", "Third Song", 303, 195000),
        ]
    )
    assert trackfile.get_rating_keys(str(csv_path), library) == [(202, "ratingKey"), (101, "ratingKey"), (303, "ratingKey")]


@pytest.mark.parametrize(
    "header, row",
    [
        ("Artist,Album Name,Title,Time", "Artist One,,Song One,180"),
        (" artist , album , track , duration ", "Artist One,,Song One,3:00"),
        ("ARTIST NAME,ALBUM NAME,NAME", "Artist One,Album One,Song One"),
        ("Artist Name(s),Album,Track Name,Duration", "Artist One,,Song One,180"),
        ("ARTIST NAME(S),ALBUM NAME,TITLE", "Artist One,Album One,Song One"),
        ("Artist Name(s),Album Name,Track Name,Duration (ms)", "Artist One,,Song One,180000"),
        (" artist name(s) , album name , track name , track duration (ms) ", "Artist One,,Song One,180000"),
    ],
)
def test_csv_supports_case_insensitive_header_aliases(tmp_path, header, row):
    csv_path = tmp_path / "aliases.csv"
    csv_path.write_text(f"{header}\n{row}\n", encoding="utf-8")
    library = make_music_library([plex_track("Artist One", "Album One", "Song One", 11, 180000), plex_track("Artist One", "Album Two", "Song One", 12, 260000)])
    assert trackfile.get_rating_keys(str(csv_path), library) == [(11, "ratingKey")]


@pytest.mark.parametrize(
    "filename, content",
    [
        ("header-only.csv", "Artist,Album,Title\n"),
        ("blank-rows.csv", "Artist,Album,Title\n , , \n\n"),
        ("skipped-rows.csv", "Artist,Album,Title\nOnly Artist,Album A,\n,Album B,Only Title\n"),
        ("empty.m3u", ""),
        ("comments-only.m3u8", "#EXTM3U\n# just a comment\n\n"),
    ],
)
def test_empty_parsed_track_list_raises_failed(tmp_path, filename, content):
    file_path = tmp_path / filename
    file_path.write_text(content, encoding="utf-8")
    library = make_music_library([plex_track("Artist One", "Album One", "Song One", 11, 180000)])
    with pytest.raises(Failed, match=r"^Track File Error: No tracks found\.$"):
        trackfile.get_rating_keys(str(file_path), library)
    library.get_all.assert_not_called()


def test_multiple_files_succeed_when_one_is_header_only_and_another_has_tracks(tmp_path):
    empty_csv = tmp_path / "header-only.csv"
    empty_csv.write_text("Artist Name(s),Album,Track Name\n", encoding="utf-8")
    tracks_csv = tmp_path / "tracks.csv"
    tracks_csv.write_text("Artist Name(s),Album,Track Name\nArtist One,Album One,Song One\n", encoding="utf-8")
    library = make_music_library([plex_track("Artist One", "Album One", "Song One", 11, 180000)])
    assert trackfile.get_rating_keys([str(empty_csv), str(tracks_csv)], library) == [(11, "ratingKey")]


@pytest.mark.parametrize(
    "parser, raw_value, expected",
    [
        (trackfile._parse_duration, "180", 180.0),
        (trackfile._parse_duration, "180.5", 180.5),
        (trackfile._parse_duration, "3:20", 200.0),
        (trackfile._parse_duration, "03:20", 200.0),
        (trackfile._parse_duration, "3:20.5", 200.5),
        (trackfile._parse_duration, "0:45", 45.0),
        (trackfile._parse_duration, "1:02:03", 3723.0),
        (trackfile._parse_duration, "01:02:03.5", 3723.5),
        (trackfile._parse_duration, str(trackfile.max_duration_seconds), float(trackfile.max_duration_seconds)),
        (trackfile._parse_duration, "24:00:00", float(trackfile.max_duration_seconds)),
        (trackfile._parse_duration, "1440:00", float(trackfile.max_duration_seconds)),
        (trackfile._parse_duration_ms, "180000", 180.0),
        (trackfile._parse_duration_ms, "200500", 200.5),
        (trackfile._parse_duration_ms, str(trackfile.max_duration_seconds * 1000), float(trackfile.max_duration_seconds)),
    ],
)
def test_parse_duration_accepts_valid_seconds_clock_and_millisecond_values(parser, raw_value, expected, patch_loggers):
    assert parser(raw_value, source="playlist.csv row 2") == pytest.approx(expected)
    assert patch_loggers.info_messages == []


@pytest.mark.parametrize("parser", [trackfile._parse_duration, trackfile._parse_duration_ms])
@pytest.mark.parametrize("raw_value", [None, "", "   ", "0", 0, "-1", -1])
def test_parse_duration_quietly_ignores_empty_and_unknown_sentinels(parser, raw_value, patch_loggers):
    assert parser(raw_value, source="playlist.m3u line 2") is None
    assert patch_loggers.info_messages == []


@pytest.mark.parametrize(
    "parser, raw_value, expect_exceeds",
    [
        (trackfile._parse_duration, "bad", False),
        (trackfile._parse_duration, "abc", False),
        (trackfile._parse_duration, "3:99", False),
        (trackfile._parse_duration, "3:75", False),
        (trackfile._parse_duration, "1:60:00", False),
        (trackfile._parse_duration, "1:02:60", False),
        (trackfile._parse_duration, "1:2:3:4", False),
        (trackfile._parse_duration, "0:00", False),
        (trackfile._parse_duration, "0:00:00", False),
        (trackfile._parse_duration, "-5", False),
        (trackfile._parse_duration, "nan", False),
        (trackfile._parse_duration, "inf", False),
        (trackfile._parse_duration, "200000", True),
        (trackfile._parse_duration, str(trackfile.max_duration_seconds + 1), True),
        (trackfile._parse_duration, "24:00:01", True),
        (trackfile._parse_duration_ms, "bad", False),
        (trackfile._parse_duration_ms, "3:20", False),
        (trackfile._parse_duration_ms, "-5", False),
        (trackfile._parse_duration_ms, "-1000", False),
        (trackfile._parse_duration_ms, "nan", False),
        (trackfile._parse_duration_ms, "inf", False),
        (trackfile._parse_duration_ms, str(trackfile.max_duration_seconds * 1000 + 1), True),
    ],
)
def test_parse_duration_logs_and_ignores_invalid_or_out_of_range_values(parser, raw_value, expect_exceeds, patch_loggers):
    source = "/tmp/list.csv row 7"
    assert parser(raw_value, source=source) is None
    assert any(source in msg and raw_value in msg and (not expect_exceeds or "exceeds" in msg) for msg in patch_loggers.info_messages)


def test_csv_and_m3u_durations_tie_break_and_reject_unusable_values(tmp_path, patch_loggers):
    csv_path = tmp_path / "durations.csv"
    csv_path.write_text(
        "Artist Name(s),Album,Track Name,Duration\n"
        "Band,Different Compilation,Anthem,180\n"
        "Band,Duplicate Album,Ballad,240.6\n"
        "Band,,Short Track,3:20\n"
        "Band,,Long Track,1:02:03\n"
        "Band,,Millis Unique,200000\n"
        "Band,,Millis Ambiguous,200000\n"
        "Band,,Broken Clock,3:99\n"
        "Band,,Zero Duration,0\n"
        "Band,,Bad Text,bad\n",
        encoding="utf-8",
    )
    m3u_path = tmp_path / "durations.m3u8"
    m3u_path.write_text(
        "#EXTM3U\n"
        "#EXTINF:240.6,Band - Ballad\n/unused/ballad.flac\n"
        "#EXTINF:180,Band - Anthem\n/unused/anthem.flac\n"
        "#EXTINF:3:20,Band - Short Track\n/unused/short.flac\n"
        "#EXTINF:1:02:03,Band - Long Track\n/unused/long.flac\n"
        "#EXTINF:200000,Band - Millis Unique\n/unused/millis.flac\n"
        "#EXTINF:200000,Band - Millis Ambiguous\n/unused/millis-ambiguous.flac\n"
        "#EXTINF:3:99,Band - Broken Clock\n/unused/broken.flac\n",
        encoding="utf-8",
    )
    library = make_music_library(
        [
            plex_track("Band", "Album One", "Anthem", 1, 180500),
            plex_track("Band", "Album Two", "Anthem", 2, 260000),
            plex_track("Band", "Duplicate Album", "Ballad", 3, 190000),
            plex_track("Band", "Duplicate Album", "Ballad", 4, 240600),
            plex_track("Band", "Album One", "Short Track", 101, 200000),
            plex_track("Band", "Album Two", "Short Track", 102, 260000),
            plex_track("Band", "Album One", "Long Track", 201, 3723000),
            plex_track("Band", "Album Two", "Long Track", 202, 180000),
            plex_track("Band", "Album One", "Millis Unique", 301, 200000),
            plex_track("Band", "Album One", "Millis Ambiguous", 302, 200000000),
            plex_track("Band", "Album Two", "Millis Ambiguous", 303, 200000),
            plex_track("Band", "Album One", "Broken Clock", 401, 200000),
            plex_track("Band", "Album Two", "Broken Clock", 402, 250000),
            plex_track("Band", "Album One", "Zero Duration", 501, 200000),
            plex_track("Band", "Album Two", "Zero Duration", 502, 250000),
            plex_track("Band", "Album One", "Bad Text", 601, 200000),
            plex_track("Band", "Album Two", "Bad Text", 602, 250000),
        ]
    )

    csv_result = trackfile.get_rating_keys(str(csv_path), library)
    assert csv_result[:5] == [(1, "ratingKey"), (4, "ratingKey"), (101, "ratingKey"), (201, "ratingKey"), (301, "ratingKey")]
    assert [json.loads(payload)["reason"] for payload, kind in csv_result[5:] if kind == "music_missing"] == ["ambiguous"] * 4
    for row_num, bad_val in ((6, "200000"), (7, "200000"), (8, "3:99"), (10, "bad")):
        assert any(f"{csv_path.resolve()} row {row_num}" in msg and bad_val in msg for msg in patch_loggers.info_messages)
    assert not any(f"{csv_path.resolve()} row 9" in msg for msg in patch_loggers.info_messages)

    patch_loggers.info_messages.clear()
    m3u_result = trackfile.get_rating_keys(str(m3u_path), library)
    assert m3u_result[:5] == [(4, "ratingKey"), (1, "ratingKey"), (101, "ratingKey"), (201, "ratingKey"), (301, "ratingKey")]
    assert [json.loads(payload)["reason"] for payload, kind in m3u_result[5:] if kind == "music_missing"] == ["ambiguous", "ambiguous"]
    for line_num, bad_val in ((10, "200000"), (12, "200000"), (14, "3:99")):
        assert any(f"{m3u_path.resolve()} line {line_num}" in msg and bad_val in msg for msg in patch_loggers.info_messages)


@pytest.mark.parametrize("ms_header", ["Duration (ms)", "Track Duration (ms)"])
def test_csv_millisecond_duration_headers_and_precedence(tmp_path, ms_header, patch_loggers):
    ms_csv = tmp_path / "exportify.csv"
    ms_csv.write_text(
        f"Artist Name(s),Album Name,Track Name,{ms_header}\n" "Band,,Tie Break,200400\n" "Band,,Zero Sentinel,0\n" "Band,,Minus One,-1\n" "Band,,Bad Text,nope\n" "Band,,Negative Ms,-5000\n" f"Band,,Too Long,{trackfile.max_duration_seconds * 1000 + 1}\n",
        encoding="utf-8",
    )
    library = make_music_library(
        [
            plex_track("Band", "Album One", "Tie Break", 11, 200000),
            plex_track("Band", "Album Two", "Tie Break", 12, 260000),
            plex_track("Band", "Album One", "Zero Sentinel", 21, 200000),
            plex_track("Band", "Album Two", "Zero Sentinel", 22, 260000),
            plex_track("Band", "Album One", "Minus One", 31, 200000),
            plex_track("Band", "Album Two", "Minus One", 32, 260000),
            plex_track("Band", "Album One", "Bad Text", 41, 200000),
            plex_track("Band", "Album Two", "Bad Text", 42, 260000),
            plex_track("Band", "Album One", "Negative Ms", 51, 200000),
            plex_track("Band", "Album Two", "Negative Ms", 52, 260000),
            plex_track("Band", "Album One", "Too Long", 61, 200000),
            plex_track("Band", "Album Two", "Too Long", 62, 260000),
        ]
    )

    result = trackfile.get_rating_keys(str(ms_csv), library)
    assert result[0] == (11, "ratingKey")
    assert [json.loads(payload)["reason"] for payload, kind in result[1:] if kind == "music_missing"] == ["ambiguous"] * 5
    assert not any(f"{ms_csv.resolve()} row 3" in msg or f"{ms_csv.resolve()} row 4" in msg for msg in patch_loggers.info_messages)
    for row_num, bad_val in ((5, "nope"), (6, "-5000"), (7, str(trackfile.max_duration_seconds * 1000 + 1))):
        assert any(f"{ms_csv.resolve()} row {row_num}" in msg and bad_val in msg for msg in patch_loggers.info_messages)

    # When both Duration and Duration (ms) headers exist, Duration takes precedence (and bare 200000 is still rejected).
    patch_loggers.info_messages.clear()
    both_csv = tmp_path / "both-durations.csv"
    both_csv.write_text(
        f"Artist Name(s),Album Name,Track Name,Duration,{ms_header}\n" "Band,,Tie Break,260,200000\n" "Band,,Zero Sentinel,200000,200000\n",
        encoding="utf-8",
    )
    both_result = trackfile.get_rating_keys(str(both_csv), library)
    assert both_result[0] == (12, "ratingKey")
    assert both_result[1][1] == "music_missing" and json.loads(both_result[1][0])["reason"] == "ambiguous"
    assert any(f"{both_csv.resolve()} row 3" in msg and "200000" in msg for msg in patch_loggers.info_messages)


def test_compilation_original_title_fallback_and_album_artist_precedence(tmp_path):
    csv_path = tmp_path / "compilations.csv"
    csv_path.write_text(
        "Artist Name(s),Album Name,Track Name,Duration (ms)\n"
        "Real Artist,Now 1,Compilation Hit,\n"
        "Tie Artist,,Duration Hit,240000\n"
        "Solo Comp,,Unique Comp,\n"
        "Primary Artist,Shared Album,Shared Song,\n"
        "Primary Artist,,Primary Duration,210000\n"
        "Primary Artist,,Primary Fallback,\n"
        "Dup Comp,Same Comp,Ambiguous Comp,\n"
        "Tie Artist,,Duration Hit,\n",
        encoding="utf-8",
    )
    library = make_music_library(
        [
            plex_track("Various Artists", "Now 1", "Compilation Hit", 101, 195000, original_title="Real Artist"),
            plex_track("Various Artists", "Now 1", "Duration Hit", 201, 180000, original_title="Tie Artist"),
            plex_track("Various Artists", "Now 2", "Duration Hit", 202, 240200, original_title="Tie Artist"),
            plex_track("Various Artists", "Greatest Mix", "Unique Comp", 301, 205000, original_title="Solo Comp"),
            plex_track("Primary Artist", "Shared Album", "Shared Song", 401, 210000),
            plex_track("Various Artists", "Shared Album", "Shared Song", 402, 210000, original_title="Primary Artist"),
            plex_track("Primary Artist", "Studio Album", "Primary Duration", 411, 210000),
            plex_track("Primary Artist", "Live Album", "Primary Duration", 413, 280000),
            plex_track("Various Artists", "Now 3", "Primary Duration", 412, 210000, original_title="Primary Artist"),
            plex_track("Primary Artist", "Studio Album", "Primary Fallback", 501, 190000),
            plex_track("Various Artists", "Compilation Album", "Primary Fallback", 502, 190000, original_title="Primary Artist"),
            plex_track("Various Artists", "Same Comp", "Ambiguous Comp", 601, 200000, original_title="Dup Comp"),
            plex_track("Various Artists", "Same Comp", "Ambiguous Comp", 602, 200000, original_title="Dup Comp"),
        ]
    )

    result = trackfile.get_rating_keys(str(csv_path), library)
    assert result[:6] == [(101, "ratingKey"), (202, "ratingKey"), (301, "ratingKey"), (401, "ratingKey"), (411, "ratingKey"), (501, "ratingKey")]
    missing = [json.loads(payload) for payload, kind in result[6:] if kind == "music_missing"]
    assert [(item["artist"], item["name"], item["reason"]) for item in missing] == [
        ("Dup Comp", "Ambiguous Comp", "ambiguous"),
        ("Tie Artist", "Duration Hit", "ambiguous"),
    ]


@pytest.mark.parametrize(
    "content, missing_field",
    [
        ("", "artist"),
        ("Artist,Title\nArtist One,Song One\n", "album"),
        ("Album,Title\nAlbum One,Song One\n", "artist"),
        ("Artist,Album\nArtist One,Album One\n", "title"),
    ],
)
def test_csv_missing_required_header_raises_failed(tmp_path, content, missing_field):
    csv_path = tmp_path / "bad.csv"
    csv_path.write_text(content, encoding="utf-8")
    with pytest.raises(Failed, match=missing_field):
        trackfile.get_rating_keys(str(csv_path), make_music_library([]))


def test_csv_skips_and_logs_non_blank_row_missing_artist_or_title(tmp_path, patch_loggers):
    csv_path = tmp_path / "partial.csv"
    csv_path.write_text("Artist,Album,Title\nOnly Artist,Album A,\n,Album B,Only Title\nGood Artist,Album C,Good Title\n", encoding="utf-8")
    library = make_music_library([plex_track("Good Artist", "Album C", "Good Title", 77, 180000)])
    assert trackfile.get_rating_keys(str(csv_path), library) == [(77, "ratingKey")]
    assert any("Track File: skipped Only Artist" in msg and "missing title" in msg for msg in patch_loggers.info_messages)
    assert any("Track File: skipped Only Title" in msg and "missing artist" in msg for msg in patch_loggers.info_messages)


def test_empty_album_and_m3u_negative_duration_match_unique_and_skip_ambiguous_without_earliest_fallback(tmp_path, patch_loggers):
    csv_path = tmp_path / "blank-album.csv"
    csv_path.write_text("Artist,Album,Title\nSolo Artist,,Unique Track\nMulti Artist,,Shared Track\n", encoding="utf-8")
    m3u_path = tmp_path / "negative-duration.m3u"
    m3u_path.write_text("#EXTM3U\n#EXTINF:-1,Solo Artist - Unique Track\n/nonexistent/unique.flac\n#EXTINF:-1,Multi Artist - Shared Track\n/nonexistent/shared.flac\n", encoding="utf-8")
    albums = [SimpleNamespace(ratingKey=9001, originallyAvailableAt=datetime(1990, 1, 1), year=1990), SimpleNamespace(ratingKey=9002, originallyAvailableAt=datetime(2020, 1, 1), year=2020)]
    library = make_music_library(
        [
            plex_track("Solo Artist", "Only Album", "Unique Track", 10, 200000, parent_year=2001, parent_rating_key=9001),
            plex_track("Multi Artist", "Early Album", "Shared Track", 20, 180000, parent_year=1990, parent_rating_key=9001),
            plex_track("Multi Artist", "Later Album", "Shared Track", 21, 240000, parent_year=2020, parent_rating_key=9002),
        ],
        albums=albums,
    )

    for file_path in (csv_path, m3u_path):
        patch_loggers.info_messages.clear()
        result = trackfile.get_rating_keys(str(file_path), library)
        assert result[0] == (10, "ratingKey") and len(result) == 2 and result[1][1] == "music_missing"
        assert json.loads(result[1][0]) == {"level": "track", "artist": "Multi Artist", "album": None, "name": "Shared Track", "mbid": None, "reason": "ambiguous"}
        assert any("Track File: skipped Multi Artist - Shared Track (ambiguous)" in msg for msg in patch_loggers.info_messages)


def test_missing_track_logs_skip_and_emits_deduplicated_music_missing(tmp_path, patch_loggers):
    csv_path = tmp_path / "missing.csv"
    csv_path.write_text("Artist,Album,Title\nPresent Artist,Present Album,Present Song\nGhost Artist,Ghost Album,Vanished Song\nGhost Artist,Ghost Album,Vanished Song\n", encoding="utf-8")
    library = make_music_library([plex_track("Present Artist", "Present Album", "Present Song", 55, 180000)])
    result = trackfile.get_rating_keys(str(csv_path), library)
    assert result[0] == (55, "ratingKey") and len(result) == 2 and result[1][1] == "music_missing"
    assert json.loads(result[1][0]) == {"level": "track", "artist": "Ghost Artist", "album": "Ghost Album", "name": "Vanished Song", "mbid": None, "reason": "not found"}
    assert any("Track File: skipped Ghost Artist - Ghost Album - Vanished Song (not found)" in msg for msg in patch_loggers.info_messages)


def test_m3u_extinf_extalb_directives_order_orphan_location_and_never_opens_location_lines(tmp_path, monkeypatch, patch_loggers):
    m3u_path = tmp_path / "playlist.m3u8"
    bogus_locations = ["/definitely/missing/01.flac", "https://example.invalid/do-not-fetch.mp3", str(tmp_path / "orphan-track.mp3"), "/definitely/missing/02.flac"]
    m3u_path.write_text(
        f"\ufeff#EXTM3U\n# a plain comment line\n#EXT-X-VERSION:3\n\n"
        f"#EXTINF:215,Artist Alpha - Song One - Part 1\n#EXTALB:Album Two\n{bogus_locations[0]}\n"
        f"#EXTALB:Stray Album Should Not Leak\n{bogus_locations[2]}\n"
        f"#EXTINF:180,Malformed Entry Without Dash\n{bogus_locations[1]}\n"
        f"#EXTINF:195,Artist Beta - Song Two\n#extalbum:Album Beta\n{bogus_locations[3]}\n",
        encoding="utf-8",
    )
    library = make_music_library(
        [
            plex_track("Artist Alpha", "Album One", "Song One - Part 1", 31, 215000),
            plex_track("Artist Alpha", "Album Two", "Song One - Part 1", 32, 215000),
            plex_track("Artist Beta", "Album Beta", "Song Two", 33, 195000),
            plex_track("Artist Beta", "Other Album", "Song Two", 34, 195000),
        ]
    )
    opened_paths = []
    real_open = builtins.open

    def tracking_open(file, *args, **kwargs):
        opened_paths.append(os.fspath(file))
        return real_open(file, *args, **kwargs)

    monkeypatch.setattr(builtins, "open", tracking_open)
    assert trackfile.get_rating_keys(str(m3u_path), library) == [(32, "ratingKey"), (33, "ratingKey")]
    assert opened_paths == [str(m3u_path.resolve())]
    assert all(location not in opened_paths for location in bogus_locations)
    assert any("Track File: skipped" in msg and "orphan-track.mp3" in msg and "missing #EXTINF" in msg for msg in patch_loggers.info_messages)
    assert any("Track File: skipped Malformed Entry Without Dash" in msg for msg in patch_loggers.info_messages)


def test_m3u_consecutive_extinf_does_not_leak_extalb(tmp_path):
    m3u_path = tmp_path / "no-leak.m3u"
    m3u_path.write_text("#EXTM3U\n#EXTINF:200,Artist - Repeated\n#EXTALB:Album A\n#EXTINF:-1,Artist - Repeated\n/unused/second.flac\n", encoding="utf-8")
    library = make_music_library([plex_track("Artist", "Album A", "Repeated", 41, 200000), plex_track("Artist", "Album B", "Repeated", 42, 250000)])
    result = trackfile.get_rating_keys(str(m3u_path), library)
    assert result[0] == (41, "ratingKey") and result[1][1] == "music_missing"
    missing = json.loads(result[1][0])
    assert missing["album"] is None and missing["reason"] == "ambiguous"


def test_multiple_files_concatenate_in_order_and_register_single_builder(tmp_path):
    first = tmp_path / "first.m3u"
    first.write_text("#EXTM3U\n#EXTINF:200,Artist One - Track A\n/unused/a.mp3\n", encoding="utf-8")
    second = tmp_path / "second.csv"
    second.write_text("Artist,Album,Title\nArtist One,Album One,Track A\nArtist Two,Album Two,Track B\n", encoding="utf-8")
    library = make_music_library([plex_track("Artist One", "Album One", "Track A", 101, 200000), plex_track("Artist Two", "Album Two", "Track B", 102, 180000)])
    assert trackfile.get_rating_keys([str(first), str(second)], library) == [(101, "ratingKey"), (102, "ratingKey")]

    # Real CollectionBuilder: multi-file YAML list counts as ONE builder for custom order and music_playlists.
    expected = [("track_file", [str(first.resolve()), str(second.resolve())])]
    collection = CollectionBuilder(_builder_config(), _builder_metadata(), "Combined Mix", {"track_file": [str(first), str(second)], "collection_order": "custom"}, library=_make_builder_library("plex_music")[0])
    playlist = CollectionBuilder(_builder_config(), _builder_metadata(), "Combined Playlist", {"track_file": [str(first), str(second)]}, library=_make_builder_library("plex_music")[0], music_playlist=True)
    assert collection.builder_level == "track" and collection.builders == expected
    assert playlist.builder_level == "track" and playlist.builders == expected


@pytest.mark.parametrize(
    "bad_value, match",
    [
        ("http://example.com/playlist.m3u", "URLs are not supported"),
        ("https://example.com/playlist.csv", "URLs are not supported"),
        ("HTTPS://example.com/playlist.m3u8", "URLs are not supported"),
        ("", "blank"),
        ("   ", "blank"),
        ([], "empty"),
        (True, "file path"),
        (123, "file path"),
        ({"file": "a.csv"}, "file path"),
        ([123], "strings"),
        ([True], "strings"),
    ],
)
def test_validate_file_rejects_urls_and_invalid_inputs_without_network(monkeypatch, bad_value, match):
    network_spy = Mock(side_effect=AssertionError("Network requests are forbidden for track_file"))
    monkeypatch.setattr(requests, "get", network_spy)
    monkeypatch.setattr(requests.Session, "request", network_spy)
    with pytest.raises(Failed, match=match):
        trackfile.validate_file(bad_value)
    network_spy.assert_not_called()


def test_validate_file_rejects_missing_file_directory_and_unsupported_extension(tmp_path):
    with pytest.raises(Failed, match="File not found"):
        trackfile.validate_file(str(tmp_path / "does-not-exist.csv"))
    with pytest.raises(Failed, match="File not found"):
        trackfile.validate_file(str(tmp_path))
    txt_file = tmp_path / "tracks.txt"
    txt_file.write_text("Artist - Song\n", encoding="utf-8")
    with pytest.raises(Failed, match="Unsupported file type"):
        trackfile.validate_file(str(txt_file))
    upper_csv = tmp_path / "UPPER.CSV"
    upper_csv.write_text("Artist,Album,Title\n", encoding="utf-8")
    assert trackfile.validate_file(str(upper_csv)) == [str(upper_csv.resolve())]


@pytest.mark.parametrize("library_kind", ["plex_movie", "plex_show", "jellyfin", "emby", "silo"])
def test_collection_builder_rejects_non_music_libraries(tmp_path, library_kind):
    csv_path = tmp_path / "tracks.csv"
    csv_path.write_text("Artist,Album,Title\n", encoding="utf-8")
    library, session = _make_builder_library(library_kind)
    with pytest.raises(BuilderValidationError, match="only allowed for Music libraries"):
        CollectionBuilder(_builder_config(), _builder_metadata(), "Music Mix", {"track_file": str(csv_path)}, library=library)
    if session is not None:
        assert session.calls == []


def test_builder_registration_default_level_and_level_validation(tmp_path):
    csv_path = tmp_path / "tracks.csv"
    csv_path.write_text("Artist,Album,Title\n", encoding="utf-8")
    assert builder_module._default_music_level({"track_file": "track_file"}) == "track"
    assert builder_module._service_lock_key("track_file") == "trackfile"
    for registry in (builder_module.all_builders, builder_module.music_only_builders, builder_module.music_attributes, builder_module.custom_sort_builders, builder_module.parts_collection_valid, builder_module.playlist_attributes):
        assert "track_file" in registry
    for invalid_level in ("artist", "album"):
        with pytest.raises(BuilderValidationError, match="track-level"):
            CollectionBuilder(_builder_config(), _builder_metadata(), "Wrong Level", {"builder_level": invalid_level, "track_file": str(csv_path)}, library=_make_builder_library("plex_music")[0])


def test_gather_ids_dispatches_track_file_and_scopes_cache_key(tmp_path):
    csv_path = tmp_path / "cached.csv"
    csv_path.write_text("Artist,Album,Title\nArtist One,Album One,Song One\n", encoding="utf-8")
    library = make_music_library([plex_track("Artist One", "Album One", "Song One", 88, 180000)])
    cache = MagicMock()
    cache.query_list_cache.return_value = (None, True)
    cache.update_list_cache.return_value = "list-key-1"
    builder = make_builder(library=library, builder_level="track", details={"cache_builders": 1}, config=SimpleNamespace(Cache=cache, get_service_lock=lambda key: contextlib.nullcontext()))
    assert builder.gather_ids("track_file", str(csv_path)) == [(88, "ratingKey")]
    cache.query_list_cache.assert_called_once_with(builder._list_cache_type("track_file"), str(csv_path), 1)
    cache.update_list_cache.assert_called_once_with(builder._list_cache_type("track_file"), str(csv_path), True, 1)
    cache.update_list_ids.assert_called_once_with("list-key-1", [(88, "ratingKey")])


def test_collection_and_playlist_schemas_validate_track_file():
    root = Path(__file__).resolve().parents[1]
    collection_validator = Draft7Validator(json.loads((root / "json-schema" / "collection-schema.json").read_text(encoding="utf-8")))
    playlist_validator = Draft7Validator(json.loads((root / "json-schema" / "playlist-schema.json").read_text(encoding="utf-8")))
    collection_validator.validate({"collections": {"Road Trip": {"track_file": "config/lists/road-trip.csv", "collection_order": "custom"}}})
    collection_validator.validate({"collections": {"Combined": {"track_file": ["config/lists/a.m3u", "config/lists/b.csv"]}}})
    playlist_validator.validate({"music_playlists": {"Road Trip": {"track_file": "config/lists/road-trip.m3u8"}}})
    for invalid in ([], "", [""], [123], 42, True, {"path": "a.csv"}):
        with pytest.raises(ValidationError):
            collection_validator.validate({"collections": {"Bad": {"track_file": invalid}}})
