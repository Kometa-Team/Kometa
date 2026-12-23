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


def plex_track(artist, album, title, rating_key, duration=0, parent_year=None, parent_rating_key=None):
    return SimpleNamespace(
        grandparentTitle=artist,
        parentTitle=album,
        title=title,
        ratingKey=rating_key,
        duration=duration,
        parentYear=parent_year,
        parentRatingKey=parent_rating_key,
        guids=[],
    )


def make_music_library(tracks, albums=None):
    albums = albums or []

    def get_all(builder_level="track", load=False):
        if builder_level == "album":
            return list(albums)
        return list(tracks)

    return SimpleNamespace(
        name="Music",
        type="Artist",
        is_music=True,
        is_movie=False,
        is_show=False,
        get_all=Mock(side_effect=get_all),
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
        general={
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
        },
        get_service_lock=lambda key: contextlib.nullcontext(),
    )


def _builder_metadata():
    return SimpleNamespace(
        language="en",
        type="Custom",
        asset_directory=[],
        collection_asset_directory=[],
        asset_directory_is_mapping=False,
    )


def _hydrate_library_for_builder(library, *, is_movie=False, is_show=False, is_music=False, lib_type="Movie"):
    library.is_movie = is_movie
    library.is_show = is_show
    library.is_music = is_music
    library.type = lib_type
    library.collections = []
    library.asset_directory = []
    library.collection_asset_directory = []
    library.Plex = SimpleNamespace(language="en", type="artist" if is_music else "show" if is_show else "movie")
    library.show_filtered = False
    library.show_unfiltered = False
    library.show_options = False
    library.show_missing = False
    library.save_report = False
    library.missing_only_released = False
    library.only_filter_missing = False
    library.asset_folders = False
    library.create_asset_folders = False
    library.delete_below_minimum = False
    library.delete_not_scheduled = False
    library.changes_webhooks = []
    library.mass_collection_mode = None
    library.minimum_items = 1
    library.ignore_ids = []
    library.ignore_imdb_ids = []
    library.sync_mode = "append"
    library.default_collection_order = None
    library.Radarr = None
    library.Sonarr = None
    library.Lidarr = None
    library.Seerr = None
    library.Tautulli = None
    library.Tracearr = None
    library.PlexServer = SimpleNamespace(machineIdentifier="machine-1")
    library.users = []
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


def _make_mediabrowser_library(kind):
    session = FakeSession()
    server = JellyfinMediaServer(url="http://media:8096", token="token", name="Cinema", user_id="user-1") if kind == "jellyfin" else EmbyMediaServer(url="http://media:8096", token="token", name="Cinema", user_id="user-1")
    library_class = Jellyfin if kind == "jellyfin" else Emby
    library = library_class.__new__(library_class)
    library.server = server
    library.client = MediaBrowserClient(server, session=session)
    library.url = server.url
    library.library_id = "lib-1"
    library.name = "Films"
    library.timeout = server.timeout
    library.stats = {"deleted": 0}
    library.config = SimpleNamespace(notify=lambda *a, **k: None, notify_delete=lambda *a, **k: None)
    _hydrate_library_for_builder(library, is_movie=True, is_show=False, is_music=False, lib_type="Movie")
    return library, session


def _make_silo_library():
    session = FakeSession()
    server = SiloMediaServer(url="http://silo:8090", token="token", name="Shelf", profile_id="profile")
    library = Silo.__new__(Silo)
    library.server = server
    library.client = SiloClient(server, session=session)
    library.library_id = "lib-1"
    library.name = "Films"
    library.timeout = server.timeout
    library.stats = {"deleted": 0}
    library.config = SimpleNamespace(notify=lambda *a, **k: None, notify_delete=lambda *a, **k: None)
    _hydrate_library_for_builder(library, is_movie=True, is_show=False, is_music=False, lib_type="Movie")
    return library, session


def _make_plex_library(*, is_movie=False, is_show=False, is_music=False):
    lib_type = "Artist" if is_music else "Show" if is_show else "Movie"
    library = SimpleNamespace(name=f"Test {lib_type}", server=None)
    return _hydrate_library_for_builder(library, is_movie=is_movie, is_show=is_show, is_music=is_music, lib_type=lib_type)


@pytest.fixture(autouse=True)
def patch_loggers(monkeypatch):
    fake_logger = FakeLogger()
    monkeypatch.setattr(trackfile, "logger", fake_logger)
    monkeypatch.setattr(builder_module, "logger", fake_logger)
    return fake_logger


def test_csv_aliases_bom_extra_columns_order_and_duplicate_deduplication(tmp_path):
    csv_path = tmp_path / "export.csv"
    csv_content = (
        "\ufeffPlaylist name,Type,Artist name,Album,Track name,ISRC,Spotify - id\n"
        "Road Trip,track,Second Artist,Album B,Second Song,US123,sp-2\n"
        "Other Playlist,track,First Artist,Album A,First Song,US456,sp-1\n"
        "Road Trip,track,Second Artist,Album B,Second Song,US123,sp-2\n"
        "Road Trip,track,Third Artist,Album C,Third Song,US789,sp-3\n"
        " , , , , , , \n"
    )
    csv_path.write_text(csv_content, encoding="utf-8")

    library = make_music_library(
        [
            plex_track("First Artist", "Album A", "First Song", 101, 180000),
            plex_track("Second Artist", "Album B", "Second Song", 202, 210000),
            plex_track("Third Artist", "Album C", "Third Song", 303, 195000),
        ]
    )

    result = trackfile.get_rating_keys(str(csv_path), library)

    assert result == [(202, "ratingKey"), (101, "ratingKey"), (303, "ratingKey")]


@pytest.mark.parametrize(
    "header",
    [
        "Artist,Album Name,Title,Time",
        " artist , album , track , duration ",
        "ARTIST NAME,ALBUM NAME,NAME",
        "Artist Name(s),Album,Track Name,Duration",
        "ARTIST NAME(S),ALBUM NAME,TITLE",
    ],
)
def test_csv_supports_case_insensitive_header_aliases(tmp_path, header):
    csv_path = tmp_path / "aliases.csv"
    row = "Artist One,Album One,Song One,180" if header.count(",") == 3 else "Artist One,Album One,Song One"
    csv_path.write_text(f"{header}\n{row}\n", encoding="utf-8")

    library = make_music_library([plex_track("Artist One", "Album One", "Song One", 11, 180000)])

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
    "raw_value, expected",
    [
        ("180", 180.0),
        ("180.5", 180.5),
        ("3:20", 200.0),
        ("03:20", 200.0),
        ("3:20.5", 200.5),
        ("0:45", 45.0),
        ("1:02:03", 3723.0),
        ("01:02:03.5", 3723.5),
        (str(trackfile.max_duration_seconds), float(trackfile.max_duration_seconds)),
        ("24:00:00", float(trackfile.max_duration_seconds)),
        ("1440:00", float(trackfile.max_duration_seconds)),
    ],
)
def test_parse_duration_accepts_seconds_and_clock_formats(raw_value, expected, patch_loggers):
    assert trackfile._parse_duration(raw_value, source="playlist.csv row 2") == pytest.approx(expected)
    assert patch_loggers.info_messages == []


@pytest.mark.parametrize("raw_value", [None, "", "   ", "0", 0, "-1", -1])
def test_parse_duration_quietly_ignores_empty_and_unknown_sentinels(raw_value, patch_loggers):
    assert trackfile._parse_duration(raw_value, source="playlist.m3u line 2") is None
    assert patch_loggers.info_messages == []


@pytest.mark.parametrize(
    "raw_value",
    [
        "bad",
        "abc",
        "3:99",
        "3:75",
        "1:60:00",
        "1:02:60",
        "1:2:3:4",
        "0:00",
        "0:00:00",
        "-5",
        "nan",
        "inf",
        "200000",
        str(trackfile.max_duration_seconds + 1),
        "24:00:01",
    ],
)
def test_parse_duration_logs_and_ignores_invalid_or_out_of_range_values(raw_value, patch_loggers):
    source = "/tmp/list.csv row 7"
    assert trackfile._parse_duration(raw_value, source=source) is None
    assert any(source in msg and raw_value in msg for msg in patch_loggers.info_messages)


def test_clock_and_millisecond_durations_in_csv_and_m3u(tmp_path, patch_loggers):
    csv_path = tmp_path / "clock.csv"
    csv_path.write_text(
        "Artist Name(s),Album,Track Name,Duration\n" "Band,,Short Track,3:20\n" "Band,,Long Track,1:02:03\n" "Band,,Millis Track,200000\n" "Band,,Millis Ambiguous,200000\n" "Band,,Broken Clock,3:99\n" "Band,,Bad Text,bad\n",
        encoding="utf-8",
    )
    m3u_path = tmp_path / "clock.m3u8"
    m3u_path.write_text(
        "#EXTM3U\n"
        "#EXTINF:3:20,Band - Short Track\n"
        "/unused/short.flac\n"
        "#EXTINF:1:02:03,Band - Long Track\n"
        "/unused/long.flac\n"
        "#EXTINF:200000,Band - Millis Track\n"
        "/unused/millis.flac\n"
        "#EXTINF:200000,Band - Millis Ambiguous\n"
        "/unused/millis-ambiguous.flac\n"
        "#EXTINF:3:99,Band - Broken Clock\n"
        "/unused/broken.flac\n",
        encoding="utf-8",
    )

    library = make_music_library(
        [
            plex_track("Band", "Album One", "Short Track", 101, 200000),
            plex_track("Band", "Album Two", "Short Track", 102, 260000),
            plex_track("Band", "Album One", "Long Track", 201, 3723000),
            plex_track("Band", "Album Two", "Long Track", 202, 180000),
            plex_track("Band", "Album One", "Millis Track", 301, 200000),
            plex_track("Band", "Album One", "Millis Ambiguous", 302, 200000000),
            plex_track("Band", "Album Two", "Millis Ambiguous", 303, 200000),
            plex_track("Band", "Album One", "Broken Clock", 401, 200000),
            plex_track("Band", "Album Two", "Broken Clock", 402, 250000),
            plex_track("Band", "Album One", "Bad Text", 501, 200000),
            plex_track("Band", "Album Two", "Bad Text", 502, 250000),
        ]
    )

    csv_result = trackfile.get_rating_keys(str(csv_path), library)
    assert csv_result[:3] == [(101, "ratingKey"), (201, "ratingKey"), (301, "ratingKey")]
    assert [json.loads(payload)["reason"] for payload, kind in csv_result[3:] if kind == "music_missing"] == ["ambiguous", "ambiguous", "ambiguous"]
    assert any(f"{csv_path.resolve()} row 4" in msg and "200000" in msg for msg in patch_loggers.info_messages)
    assert any(f"{csv_path.resolve()} row 5" in msg and "200000" in msg for msg in patch_loggers.info_messages)
    assert any(f"{csv_path.resolve()} row 6" in msg and "3:99" in msg for msg in patch_loggers.info_messages)
    assert any(f"{csv_path.resolve()} row 7" in msg and "bad" in msg for msg in patch_loggers.info_messages)

    patch_loggers.info_messages.clear()
    m3u_result = trackfile.get_rating_keys(str(m3u_path), library)
    assert m3u_result[:3] == [(101, "ratingKey"), (201, "ratingKey"), (301, "ratingKey")]
    assert len(m3u_result) == 5
    assert [json.loads(payload)["reason"] for payload, kind in m3u_result[3:] if kind == "music_missing"] == ["ambiguous", "ambiguous"]
    assert any(f"{m3u_path.resolve()} line 6" in msg and "200000" in msg for msg in patch_loggers.info_messages)
    assert any(f"{m3u_path.resolve()} line 8" in msg and "200000" in msg for msg in patch_loggers.info_messages)
    assert any(f"{m3u_path.resolve()} line 10" in msg and "3:99" in msg for msg in patch_loggers.info_messages)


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
    library = make_music_library([])

    with pytest.raises(Failed, match=missing_field):
        trackfile.get_rating_keys(str(csv_path), library)


def test_csv_skips_and_logs_non_blank_row_missing_artist_or_title(tmp_path, patch_loggers):
    csv_path = tmp_path / "partial.csv"
    csv_path.write_text(
        "Artist,Album,Title\n" "Only Artist,Album A,\n" ",Album B,Only Title\n" "Good Artist,Album C,Good Title\n",
        encoding="utf-8",
    )
    library = make_music_library([plex_track("Good Artist", "Album C", "Good Title", 77, 180000)])

    result = trackfile.get_rating_keys(str(csv_path), library)

    assert result == [(77, "ratingKey")]
    assert any("Track File: skipped Only Artist" in msg and "missing title" in msg for msg in patch_loggers.info_messages)
    assert any("Track File: skipped Only Title" in msg and "missing artist" in msg for msg in patch_loggers.info_messages)


def test_empty_album_and_m3u_negative_duration_match_unique_and_skip_ambiguous_without_earliest_fallback(tmp_path, patch_loggers):
    csv_path = tmp_path / "blank-album.csv"
    csv_path.write_text(
        "Artist,Album,Title\n" "Solo Artist,,Unique Track\n" "Multi Artist,,Shared Track\n",
        encoding="utf-8",
    )
    m3u_path = tmp_path / "negative-duration.m3u"
    m3u_path.write_text(
        "#EXTM3U\n" "#EXTINF:-1,Solo Artist - Unique Track\n" "/nonexistent/unique.flac\n" "#EXTINF:-1,Multi Artist - Shared Track\n" "/nonexistent/shared.flac\n",
        encoding="utf-8",
    )

    albums = [
        SimpleNamespace(ratingKey=9001, originallyAvailableAt=datetime(1990, 1, 1), year=1990),
        SimpleNamespace(ratingKey=9002, originallyAvailableAt=datetime(2020, 1, 1), year=2020),
    ]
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
        assert result[0] == (10, "ratingKey")
        assert len(result) == 2
        assert result[1][1] == "music_missing"
        missing = json.loads(result[1][0])
        assert missing == {"level": "track", "artist": "Multi Artist", "album": None, "name": "Shared Track", "mbid": None, "reason": "ambiguous"}
        assert any("Track File: skipped Multi Artist - Shared Track (ambiguous)" in msg for msg in patch_loggers.info_messages)


def test_duration_in_seconds_int_and_float_selects_album_when_album_match_is_not_unique(tmp_path):
    csv_path = tmp_path / "durations.csv"
    csv_path.write_text(
        "Artist,Album,Title,Duration\n" "Band,Different Compilation,Anthem,180\n" "Band,Duplicate Album,Ballad,240.6\n" "Band,,No Duration,0\n" "Band,,Bad Duration,not-a-number\n",
        encoding="utf-8",
    )
    m3u_path = tmp_path / "durations.m3u8"
    m3u_path.write_text(
        "#EXTM3U\n" "#EXTINF:240.6,Band - Ballad\n" "/unused/ballad.flac\n" "#EXTINF:180,Band - Anthem\n" "/unused/anthem.flac\n",
        encoding="utf-8",
    )

    library = make_music_library(
        [
            plex_track("Band", "Album One", "Anthem", 1, 180500),
            plex_track("Band", "Album Two", "Anthem", 2, 260000),
            plex_track("Band", "Duplicate Album", "Ballad", 3, 190000),
            plex_track("Band", "Duplicate Album", "Ballad", 4, 240600),
            plex_track("Band", "Album One", "No Duration", 5, 200000),
            plex_track("Band", "Album Two", "No Duration", 6, 250000),
            plex_track("Band", "Album One", "Bad Duration", 7, 200000),
            plex_track("Band", "Album Two", "Bad Duration", 8, 250000),
        ]
    )

    csv_result = trackfile.get_rating_keys(str(csv_path), library)
    assert csv_result[:2] == [(1, "ratingKey"), (4, "ratingKey")]
    assert [json.loads(payload)["reason"] for payload, kind in csv_result[2:] if kind == "music_missing"] == ["ambiguous", "ambiguous"]

    m3u_result = trackfile.get_rating_keys(str(m3u_path), library)
    assert m3u_result == [(4, "ratingKey"), (1, "ratingKey")]


def test_missing_track_logs_skip_and_emits_deduplicated_music_missing(tmp_path, patch_loggers):
    csv_path = tmp_path / "missing.csv"
    csv_path.write_text(
        "Artist,Album,Title\n" "Present Artist,Present Album,Present Song\n" "Ghost Artist,Ghost Album,Vanished Song\n" "Ghost Artist,Ghost Album,Vanished Song\n",
        encoding="utf-8",
    )
    library = make_music_library([plex_track("Present Artist", "Present Album", "Present Song", 55, 180000)])

    result = trackfile.get_rating_keys(str(csv_path), library)

    assert result[0] == (55, "ratingKey")
    assert len(result) == 2
    assert result[1][1] == "music_missing"
    assert json.loads(result[1][0]) == {
        "level": "track",
        "artist": "Ghost Artist",
        "album": "Ghost Album",
        "name": "Vanished Song",
        "mbid": None,
        "reason": "not found",
    }
    assert any("Track File: skipped Ghost Artist - Ghost Album - Vanished Song (not found)" in msg for msg in patch_loggers.info_messages)


def test_m3u_extinf_extalb_directives_order_orphan_location_and_never_opens_location_lines(tmp_path, monkeypatch, patch_loggers):
    m3u_path = tmp_path / "playlist.m3u8"
    bogus_locations = [
        "/definitely/missing/01.flac",
        "https://example.invalid/do-not-fetch.mp3",
        str(tmp_path / "orphan-track.mp3"),
        "/definitely/missing/02.flac",
    ]
    m3u_path.write_text(
        "\ufeff#EXTM3U\n"
        "# a plain comment line\n"
        "#EXT-X-VERSION:3\n"
        "\n"
        "#EXTINF:215,Artist Alpha - Song One - Part 1\n"
        "#EXTALB:Album Two\n"
        f"{bogus_locations[0]}\n"
        "#EXTALB:Stray Album Should Not Leak\n"
        f"{bogus_locations[2]}\n"
        "#EXTINF:180,Malformed Entry Without Dash\n"
        f"{bogus_locations[1]}\n"
        "#EXTINF:195,Artist Beta - Song Two\n"
        "#extalbum:Album Beta\n"
        f"{bogus_locations[3]}\n",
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

    result = trackfile.get_rating_keys(str(m3u_path), library)

    assert result == [(32, "ratingKey"), (33, "ratingKey")]
    assert opened_paths == [str(m3u_path.resolve())]
    for location in bogus_locations:
        assert location not in opened_paths
    assert any("Track File: skipped" in msg and "orphan-track.mp3" in msg and "missing #EXTINF" in msg for msg in patch_loggers.info_messages)
    assert any("Track File: skipped Malformed Entry Without Dash" in msg for msg in patch_loggers.info_messages)


def test_m3u_consecutive_extinf_does_not_leak_extalb(tmp_path):
    m3u_path = tmp_path / "no-leak.m3u"
    m3u_path.write_text(
        "#EXTM3U\n" "#EXTINF:200,Artist - Repeated\n" "#EXTALB:Album A\n" "#EXTINF:-1,Artist - Repeated\n" "/unused/second.flac\n",
        encoding="utf-8",
    )
    library = make_music_library(
        [
            plex_track("Artist", "Album A", "Repeated", 41, 200000),
            plex_track("Artist", "Album B", "Repeated", 42, 250000),
        ]
    )

    result = trackfile.get_rating_keys(str(m3u_path), library)

    assert result[0] == (41, "ratingKey")
    assert result[1][1] == "music_missing"
    missing = json.loads(result[1][0])
    assert missing["album"] is None
    assert missing["reason"] == "ambiguous"


def test_multiple_files_concatenate_in_order_and_register_single_builder(tmp_path):
    first = tmp_path / "first.m3u"
    first.write_text("#EXTM3U\n#EXTINF:200,Artist One - Track A\n/unused/a.mp3\n", encoding="utf-8")
    second = tmp_path / "second.csv"
    second.write_text(
        "Artist,Album,Title\n" "Artist One,Album One,Track A\n" "Artist Two,Album Two,Track B\n",
        encoding="utf-8",
    )
    library = make_music_library(
        [
            plex_track("Artist One", "Album One", "Track A", 101, 200000),
            plex_track("Artist Two", "Album Two", "Track B", 102, 180000),
        ]
    )

    assert trackfile.get_rating_keys([str(first), str(second)], library) == [(101, "ratingKey"), (102, "ratingKey")]

    # Real CollectionBuilder: multi-file YAML list counts as ONE builder for custom order and music_playlists.
    music_collection_library = _make_plex_library(is_music=True)
    collection = CollectionBuilder(
        _builder_config(),
        _builder_metadata(),
        "Combined Mix",
        {"track_file": [str(first), str(second)], "collection_order": "custom"},
        library=music_collection_library,
    )
    assert collection.builder_level == "track"
    assert collection.builders == [("track_file", [str(first.resolve()), str(second.resolve())])]

    music_playlist_library = _make_plex_library(is_music=True)
    playlist = CollectionBuilder(
        _builder_config(),
        _builder_metadata(),
        "Combined Playlist",
        {"track_file": [str(first), str(second)]},
        library=music_playlist_library,
        music_playlist=True,
    )
    assert playlist.builder_level == "track"
    assert playlist.builders == [("track_file", [str(first.resolve()), str(second.resolve())])]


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
    missing = tmp_path / "does-not-exist.csv"
    with pytest.raises(Failed, match="File not found"):
        trackfile.validate_file(str(missing))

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

    session = None
    if library_kind == "plex_movie":
        library = _make_plex_library(is_movie=True)
    elif library_kind == "plex_show":
        library = _make_plex_library(is_show=True)
    elif library_kind in ("jellyfin", "emby"):
        library, session = _make_mediabrowser_library(library_kind)
    else:
        library, session = _make_silo_library()

    with pytest.raises(BuilderValidationError, match="only allowed for Music libraries"):
        CollectionBuilder(_builder_config(), _builder_metadata(), "Music Mix", {"track_file": str(csv_path)}, library=library)

    if session is not None:
        assert session.calls == []


def test_builder_registration_default_level_and_level_validation(tmp_path):
    csv_path = tmp_path / "tracks.csv"
    csv_path.write_text("Artist,Album,Title\n", encoding="utf-8")

    assert builder_module._default_music_level({"track_file": "track_file"}) == "track"
    assert builder_module._service_lock_key("track_file") == "trackfile"
    assert "track_file" in builder_module.all_builders
    assert "track_file" in builder_module.music_only_builders
    assert "track_file" in builder_module.music_attributes
    assert "track_file" in builder_module.custom_sort_builders
    assert "track_file" in builder_module.parts_collection_valid
    assert "track_file" in builder_module.playlist_attributes

    for invalid_level in ("artist", "album"):
        library = _make_plex_library(is_music=True)
        with pytest.raises(BuilderValidationError, match="track-level"):
            CollectionBuilder(
                _builder_config(),
                _builder_metadata(),
                "Wrong Level",
                {"builder_level": invalid_level, "track_file": str(csv_path)},
                library=library,
            )


def test_gather_ids_dispatches_track_file_and_scopes_cache_key(tmp_path):
    csv_path = tmp_path / "cached.csv"
    csv_path.write_text("Artist,Album,Title\nArtist One,Album One,Song One\n", encoding="utf-8")
    library = make_music_library([plex_track("Artist One", "Album One", "Song One", 88, 180000)])

    cache = MagicMock()
    cache.query_list_cache.return_value = (None, True)
    cache.update_list_cache.return_value = "list-key-1"

    builder = make_builder(
        library=library,
        builder_level="track",
        details={"cache_builders": 1},
        config=SimpleNamespace(Cache=cache, get_service_lock=lambda key: contextlib.nullcontext()),
    )

    ids = builder.gather_ids("track_file", str(csv_path))

    assert ids == [(88, "ratingKey")]
    cache.query_list_cache.assert_called_once_with("machine-1:Music:Artist:track_file", str(csv_path), 1)
    cache.update_list_cache.assert_called_once_with("machine-1:Music:Artist:track_file", str(csv_path), True, 1)
    cache.update_list_ids.assert_called_once_with("list-key-1", [(88, "ratingKey")])


def test_collection_and_playlist_schemas_validate_track_file():
    root = Path(__file__).resolve().parents[1]
    collection_schema = json.loads((root / "json-schema" / "collection-schema.json").read_text(encoding="utf-8"))
    playlist_schema = json.loads((root / "json-schema" / "playlist-schema.json").read_text(encoding="utf-8"))

    collection_validator = Draft7Validator(collection_schema)
    playlist_validator = Draft7Validator(playlist_schema)

    collection_validator.validate({"collections": {"Road Trip": {"track_file": "config/lists/road-trip.csv", "collection_order": "custom"}}})
    collection_validator.validate({"collections": {"Combined": {"track_file": ["config/lists/a.m3u", "config/lists/b.csv"]}}})
    playlist_validator.validate({"music_playlists": {"Road Trip": {"track_file": "config/lists/road-trip.m3u8"}}})

    for invalid in ([], "", [""], [123], 42, True, {"path": "a.csv"}):
        with pytest.raises(ValidationError):
            collection_validator.validate({"collections": {"Bad": {"track_file": invalid}}})
