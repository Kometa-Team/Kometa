"""Tests for util.py — exception hierarchy and helpers."""

from __future__ import annotations

from datetime import datetime

import pytest

import modules.builder  # noqa: F401


class TestExceptionHierarchy:
    def test_failed_is_base(self):
        from modules.util import BuilderValidationError, Failed, FilterFailed, MappingConvertError, NoValueFound, OverlayError, ServiceError

        assert issubclass(FilterFailed, Failed)
        assert issubclass(BuilderValidationError, Failed)
        assert issubclass(OverlayError, Failed)
        assert issubclass(NoValueFound, Failed)
        assert issubclass(MappingConvertError, Failed)
        assert issubclass(ServiceError, Failed)

    def test_not_scheduled_is_exception(self):
        from modules.util import NotScheduled, NotScheduledRange

        assert issubclass(NotScheduledRange, NotScheduled)
        assert issubclass(NotScheduled, Exception)

    def test_continue_is_exception(self):
        from modules.util import Continue, Deleted, NonExisting

        assert issubclass(Continue, Exception)
        assert issubclass(Deleted, Exception)
        assert issubclass(NonExisting, Exception)

    def test_exceptions_can_be_raised(self):
        from modules.util import Failed, FilterFailed

        with pytest.raises(Failed):
            raise Failed("test")
        with pytest.raises(Failed):
            raise FilterFailed("test")


class TestMonthlyScheduleRanges:
    def test_numeric_range_runs_on_each_inclusive_day(self):
        from datetime import datetime

        from modules.util import schedule_check

        for day in range(1, 8):
            schedule_check("schedule", "monthly(1-7)", datetime(2026, 8, day), 0)

    def test_numeric_range_skips_days_outside_the_range(self):
        from datetime import datetime

        from modules.util import NotScheduled, schedule_check

        with pytest.raises(NotScheduled):
            schedule_check("schedule", "monthly(1-7)", datetime(2026, 8, 8), 0)

    def test_range_ending_in_last_runs_through_the_last_day(self):
        from datetime import datetime

        from modules.util import NotScheduled, schedule_check

        schedule_check("schedule", "monthly(21-last)", datetime(2026, 2, 28), 0)
        with pytest.raises(NotScheduled):
            schedule_check("schedule", "monthly(21-last)", datetime(2026, 2, 20), 0)

    def test_pipe_separates_monthly_days_and_ranges(self):
        from datetime import datetime

        from modules.util import NotScheduled, schedule_check

        schedule = "monthly(1|3|5|7|9-last)"
        for day in [1, 3, 5, 7, 9, 10, 11, 12, 13, 14, 15, 16, 17, 18, 19, 20, 21, 22, 23, 24, 25, 26, 27, 28, 29, 30, 31]:
            schedule_check("schedule", schedule, datetime(2026, 8, day), 0)
        with pytest.raises(NotScheduled):
            schedule_check("schedule", schedule, datetime(2026, 8, 8), 0)


class TestPipeSeparatedSchedules:
    def test_hourly_accepts_hours_and_ranges(self):
        from datetime import datetime

        from modules.util import NotScheduled, schedule_check

        schedule_check("schedule", "hourly(2|5-7|22)", datetime(2026, 8, 1), 6)
        with pytest.raises(NotScheduled):
            schedule_check("schedule", "hourly(2|5-7|22)", datetime(2026, 8, 1), 8)

    def test_yearly_accepts_multiple_dates(self):
        from datetime import datetime

        from modules.util import NotScheduled, schedule_check

        schedule_check("schedule", "yearly(01/01|08/14|12/25)", datetime(2026, 8, 14), 0)
        with pytest.raises(NotScheduled):
            schedule_check("schedule", "yearly(01/01|08/14|12/25)", datetime(2026, 8, 15), 0)

    def test_date_only_runs_on_that_date(self):
        from modules.util import NotScheduled, schedule_check

        schedule_check("schedule", "date(12/25/2026)", datetime(2026, 12, 25), 0)
        with pytest.raises(NotScheduled):
            schedule_check("schedule", "date(12/25/2026)", datetime(2027, 12, 25), 0)

    @pytest.mark.parametrize("schedule", ["date(25/12/2026)", "date(12/2026)", "date(2026-12-25)", "date(12/-5/2026)", "yearly(12/-5)"])
    def test_invalid_date_is_reported_and_not_scheduled(self, schedule, monkeypatch):
        from modules import util
        from tests.conftest import FakeLogger

        logger = FakeLogger()
        monkeypatch.setattr(util, "logger", logger)

        with pytest.raises(util.NotScheduled):
            util.schedule_check("schedule", schedule, datetime(2026, 12, 25), 0)
        assert len(logger.error_messages) == 1 and "must be in the MM/DD" in logger.error_messages[0]


class TestNonExistingSchedules:
    outside_range = datetime(2026, 10, 3)
    inside_range = datetime(2026, 10, 10)
    either_schedule = ["non_existing", "range(10/05-10/31)"]
    all_schedule = "all[non_existing, range(10/05-10/31)]"

    @pytest.mark.parametrize(
        ("object_exists", "current_time", "scheduled"),
        [
            (False, outside_range, True),
            (True, outside_range, False),
            (False, inside_range, True),
            (True, inside_range, True),
        ],
    )
    def test_list_uses_or_logic(self, object_exists, current_time, scheduled):
        from modules.util import NotScheduled, schedule_check

        if scheduled:
            schedule_check("schedule", self.either_schedule, current_time, 0, object_exists=object_exists)
        else:
            with pytest.raises(NotScheduled):
                schedule_check("schedule", self.either_schedule, current_time, 0, object_exists=object_exists)

    @pytest.mark.parametrize(
        ("object_exists", "current_time", "scheduled"),
        [
            (False, outside_range, False),
            (True, outside_range, False),
            (False, inside_range, True),
            (True, inside_range, False),
        ],
    )
    def test_all_requires_every_condition(self, object_exists, current_time, scheduled):
        from modules.util import NotScheduled, schedule_check

        if scheduled:
            schedule_check("schedule", self.all_schedule, current_time, 0, object_exists=object_exists)
        else:
            with pytest.raises(NotScheduled):
                schedule_check("schedule", self.all_schedule, current_time, 0, object_exists=object_exists)

    @pytest.mark.parametrize(
        ("current_time", "outside_range"),
        [
            (datetime(2026, 1, 5), True),  # Monday outside the range
            (datetime(2026, 12, 7), False),  # Monday inside the range
        ],
    )
    def test_all_reports_a_missed_range(self, current_time, outside_range):
        """--ignore-schedules overrides NotScheduled but not NotScheduledRange."""
        from modules.util import NotScheduled, NotScheduledRange, schedule_check

        with pytest.raises(NotScheduled) as error:
            schedule_check("schedule", "all[weekly(sunday), range(12/01-12/31)]", current_time, 0)
        assert isinstance(error.value, NotScheduledRange) is outside_range

    @pytest.mark.parametrize("schedule", ["range.not(12/01-12/31)", "all[daily, range.not(12/01-12/31)]"])
    def test_excluded_range_is_reported_as_a_missed_range(self, schedule):
        from modules.util import NotScheduledRange, schedule_check

        schedule_check("schedule", schedule, datetime(2026, 1, 5), 0)
        with pytest.raises(NotScheduledRange):
            schedule_check("schedule", schedule, datetime(2026, 12, 7), 0)

    def test_non_existing_alone_only_runs_for_missing_object(self):
        from modules.util import NotScheduled, schedule_check

        schedule_check("schedule", "non_existing", self.outside_range, 0, object_exists=False)
        with pytest.raises(NotScheduled):
            schedule_check("schedule", "non_existing", self.outside_range, 0, object_exists=True)


# ═══════════════════════════════════════════════════════════════════════
# Helper functions
# ═══════════════════════════════════════════════════════════════════════


class TestCheckNum:
    def test_int_string(self):
        from modules.util import check_num

        assert check_num("42", is_int=True) == 42

    def test_int_value(self):
        from modules.util import check_num

        assert check_num(42, is_int=True) == 42

    def test_float_string(self):
        from modules.util import check_num

        assert check_num("7.5", is_int=False) == 7.5

    def test_none_returns_none(self):
        from modules.util import check_num

        assert check_num(None) is None

    def test_empty_string_returns_none(self):
        from modules.util import check_num

        assert check_num("") is None


class TestRatingValidation:
    @pytest.mark.parametrize("value", [0, 10, 7.5, "0", "10", "7.5"])
    def test_accepts_finite_values_in_range(self, value):
        from modules.util import is_valid_rating

        assert is_valid_rating(value)

    @pytest.mark.parametrize("value", [-0.1, 10.1, "not-a-rating", float("nan"), float("inf"), float("-inf"), None, "", "N/A", True, False, []])
    def test_rejects_every_illegal_rating_shape(self, value):
        from modules.util import is_valid_rating

        assert not is_valid_rating(value)

    def test_supports_provider_native_scale(self):
        from modules.util import is_valid_rating

        assert is_valid_rating(100, maximum=100)
        assert not is_valid_rating(100.1, maximum=100)


class TestGetIdFromImdbUrl:
    def test_full_url(self):
        from modules.util import get_id_from_imdb_url

        assert get_id_from_imdb_url("https://www.imdb.com/title/tt1234567/") == "tt1234567"

    def test_bare_id(self):
        from modules.util import get_id_from_imdb_url

        assert get_id_from_imdb_url("tt1234567") == "tt1234567"

    def test_url_with_ref(self):
        from modules.util import get_id_from_imdb_url

        assert get_id_from_imdb_url("https://www.imdb.com/title/tt9999999/?ref_=fn_al_tt_1") == "tt9999999"


class TestValidateFilename:
    def test_removes_invalid_chars(self):
        from modules.util import validate_filename

        result = validate_filename("My:File/Name*")
        assert ":" not in result
        assert "/" not in result
        assert "*" not in result


class TestIsLocked:
    def test_returns_none_for_nonexistent(self):
        from modules.util import is_locked

        assert is_locked("/nonexistent/file.txt") is None


class TestCheckInt:
    def test_valid_int(self):
        from modules.util import check_int

        assert check_int(5, "test") == 5

    def test_non_numeric_raises(self):
        from modules.util import Failed, check_int

        with pytest.raises(Failed, match="must be"):
            check_int("not-a-number", "test", throw=True)


class TestGetListOverload:
    """Regression tests for the @overload signature on util.get_list.

    The overload tells pyright that return_none=False guarantees list (never None).
    Behaviour is unchanged at runtime; these tests pin the contract.
    """

    def test_returns_none_for_none_input_by_default(self):
        from modules.util import get_list

        assert get_list(None) is None

    def test_returns_empty_list_when_return_none_false(self):
        from modules.util import get_list

        assert get_list(None, return_none=False) == []

    def test_returns_list_for_scalar(self):
        from modules.util import get_list

        assert get_list("foo", return_none=False) == ["foo"]


class TestParseValidatesOptionsList:
    """Regression for parse()'s error-message path when translation is invalid
    but options is None. The old code did `for o in options` and would crash
    with TypeError. After the fix it falls back to translation keys (or []).
    """

    def test_invalid_translation_with_none_options_does_not_crash(self):
        from modules.util import Failed, parse

        with pytest.raises(Failed, match="must be in"):
            parse(
                "Test",
                "attr",
                "bogus-value",
                datatype=None,
                translation={"alpha": 1, "beta": 2},
                options=None,
            )


class TestMediaDirname:
    """Plex reports paths using the separator of the machine running the server,
    which need not match the machine running Kometa. os.path.dirname only knows
    its own platform's separator, so a Linux Kometa talking to a Windows Plex
    returned "" for every movie and callers reported "No location found".
    """

    def test_windows_path_on_any_platform(self):
        from modules.util import media_dirname

        assert media_dirname(r"P:\Movies\Title (2024)\Title (2024).mkv") == r"P:\Movies\Title (2024)"

    def test_windows_unc_path(self):
        from modules.util import media_dirname

        assert media_dirname(r"\\server\share\Movies\Title\Title.mkv") == r"\\server\share\Movies\Title"

    def test_posix_path(self):
        from modules.util import media_dirname

        assert media_dirname("/media/Movies/Title (2024)/Title (2024).mkv") == "/media/Movies/Title (2024)"

    def test_windows_path_is_truthy(self):
        """The bug was the empty return being treated as 'no location found'."""
        from modules.util import media_dirname

        assert media_dirname(r"P:\Movies\Title\file.mkv")

    def test_accepts_non_str(self):
        from modules.util import media_dirname

        class FakePath:
            def __str__(self):
                return r"P:\Movies\Title\file.mkv"

        assert media_dirname(FakePath()) == r"P:\Movies\Title"


@pytest.mark.parametrize("value", [False, 123, {"movies": False}, {"My Movies": []}, {"Movies": []}, {"anime": []}, [None]])
def test_collection_asset_directory_rejects_invalid_values(value):
    from modules.util import Failed, asset_directory_paths

    with pytest.raises(Failed):
        asset_directory_paths(value)


@pytest.mark.parametrize("method", ["collection_files", "metadata_files", "overlay_files", "playlist_files"])
def test_folder_files_are_alphabetical_across_yaml_extensions(tmp_path, monkeypatch, method):
    from modules import util
    from tests.conftest import FakeLogger

    monkeypatch.setattr(util, "logger", FakeLogger())
    paths = {name: str(tmp_path / name) for name in ["zebra.yml", "Bravo.yml", "alpha.yaml", "bravo.yml"]}
    monkeypatch.setattr(util, "glob_filter", lambda pattern: [paths["zebra.yml"], paths["bravo.yml"], paths["Bravo.yml"]] if pattern.endswith("*.yml") else [paths["alpha.yaml"]])

    files, _ = util.load_files([{"folder": str(tmp_path)}], method)

    assert [file[1] for file in files] == [paths[name] for name in ["alpha.yaml", "Bravo.yml", "bravo.yml", "zebra.yml"]]


def test_explicit_file_entries_keep_configured_order(tmp_path, monkeypatch):
    from modules import util
    from tests.conftest import FakeLogger

    monkeypatch.setattr(util, "logger", FakeLogger())
    paths = [tmp_path / "zebra.yml", tmp_path / "alpha.yaml"]
    for path in paths:
        path.write_text("collections: {}")

    files, _ = util.load_files([{"file": str(path)} for path in paths], "collection_files")

    assert [file[1] for file in files] == [str(path) for path in paths]


def test_collection_file_assets_are_carried_separately(tmp_path, monkeypatch):
    from modules import util
    from tests.conftest import FakeLogger

    monkeypatch.setattr(util, "logger", FakeLogger())
    collection_file = tmp_path / "collections.yml"
    collection_file.write_text("collections: {}")
    item_assets = tmp_path / "items"
    collection_assets = tmp_path / "collections"
    item_assets.mkdir()
    collection_assets.mkdir()
    files, _ = util.load_files([{"file": str(collection_file), "asset_directory": {"movies": str(item_assets), "collections": str(collection_assets)}}], "collection_files")
    assert files[0][3] == {"movies": [str(item_assets)], "collections": [str(collection_assets)]}
    legacy, _ = util.load_files([{"file": str(collection_file), "asset_directory": str(item_assets)}], "collection_files")
    assert len(legacy[0]) == 4


@pytest.mark.parametrize(
    "value, expected",
    [
        ({"collections": ["local"]}, (["items"], ["local"])),
        ({"movies": ["local"]}, (["local"], ["collections"])),
        ({"shows": ["other-type"]}, (["items"], ["collections"])),
        ({"movies": [], "collections": None}, (["items"], ["collections"])),
        (["legacy"], (["legacy"], [])),
    ],
)
def test_grouped_asset_inheritance(value, expected):
    from modules.util import resolve_asset_directories

    assert resolve_asset_directories(value, "Movie", ["items"], ["collections"]) == expected


@pytest.mark.parametrize("grouped", [False, True])
def test_asset_paths_skip_missing_paths_and_keep_valid_paths(tmp_path, monkeypatch, grouped):
    from modules import util
    from tests.conftest import FakeLogger

    logger = FakeLogger()
    monkeypatch.setattr(util, "logger", logger)
    missing = str(tmp_path / "missing")
    paths = [missing, str(tmp_path)]
    value = {"movies": paths} if grouped else paths
    expected = {"movies": [str(tmp_path)]} if grouped else [str(tmp_path)]
    assert util.asset_directory_paths(value) == expected
    assert any(missing in message for message in logger.warning_messages)


@pytest.mark.parametrize("grouped", [False, True])
def test_collection_files_skip_missing_asset_roots(tmp_path, monkeypatch, grouped):
    from modules import util
    from tests.conftest import FakeLogger

    monkeypatch.setattr(util, "logger", FakeLogger())
    collection_file = tmp_path / "collections.yml"
    collection_file.write_text("collections: {}")
    paths = [str(tmp_path / "missing"), str(tmp_path)]
    value = {"collections": paths} if grouped else paths
    files, _ = util.load_files([{"file": str(collection_file), "asset_directory": value}], "collection_files")
    assert files[0][3] == ({"collections": [str(tmp_path)]} if grouped else [str(tmp_path)])


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        ("tt1523606", "tt1523606"),
        ("1523606", "tt1523606"),
        (1523606, "tt1523606"),
        (" 0113277 ", "tt0113277"),
        (None, None),
        ("", None),
        ("nm0000123", None),
        ("tt", None),
        ("TT1523606", None),
        ("tt1523606x", None),
    ],
)
def test_normalize_imdb_id(value, expected):
    from modules.util import normalize_imdb_id

    assert normalize_imdb_id(value) == expected


def test_normalize_imdb_id_logs_malformed_ids(patch_util_logger):
    from modules.util import normalize_imdb_id

    assert normalize_imdb_id("nm0000123") is None
    assert patch_util_logger.debug_messages == ["Ignoring malformed IMDb ID: nm0000123"]


def test_unresolvable_tz_warns_once(tmp_path, monkeypatch, patch_util_logger):
    import os

    from modules import util

    calls = []
    monkeypatch.setattr(util.time, "tzset", lambda: calls.append(1), raising=False)
    monkeypatch.setenv("TZ", "keep-me")
    util.warn_unresolvable_tz("US/Eastern", patch_util_logger, zoneinfo_root=str(tmp_path))
    assert patch_util_logger.warning_messages == ["TZ Warning: US/Eastern does not resolve; the clock is UTC"]
    assert calls == []
    assert os.environ["TZ"] == "keep-me"


def test_resolvable_tz_does_not_warn(tmp_path, monkeypatch, patch_util_logger):
    import os

    from modules import util

    zone = tmp_path / "America" / "New_York"
    zone.parent.mkdir()
    zone.write_text("", encoding="utf-8")
    calls = []
    monkeypatch.setattr(util.time, "tzset", lambda: calls.append(1), raising=False)
    monkeypatch.setenv("TZ", "keep-me")
    util.warn_unresolvable_tz("America/New_York", patch_util_logger, zoneinfo_root=str(tmp_path))
    util.warn_unresolvable_tz("EST5EDT", patch_util_logger, zoneinfo_root=str(tmp_path))
    util.warn_unresolvable_tz(None, patch_util_logger, zoneinfo_root=str(tmp_path))
    util.warn_unresolvable_tz("", patch_util_logger, zoneinfo_root=str(tmp_path))
    assert patch_util_logger.warning_messages == []
    assert calls == []
    assert os.environ["TZ"] == "keep-me"


class TestRelativeDates:
    @pytest.fixture(autouse=True)
    def frozen_now(self, monkeypatch):
        import modules.util as util

        class FrozenDatetime(datetime):
            @classmethod
            def now(cls, tz=None):
                return cls(2026, 3, 1, 12, 30, tzinfo=tz)

        monkeypatch.setattr(util, "datetime", FrozenDatetime)

    @pytest.mark.parametrize(
        ("value", "expected"),
        [
            ("today", "2026-03-01"),
            ("current", "2026-03-01"),
            ("today-0", "2026-03-01"),
            ("today-1", "2026-02-28"),
            ("today-90", "2025-12-01"),
            ("current-90", "2025-12-01"),
            ("Today - 90", "2025-12-01"),
            ("2020-01-02", "2020-01-02"),
            ("01/02/2020", "2020-01-02"),
        ],
    )
    def test_parse_date(self, value, expected):
        from modules.util import parse

        assert parse("Test", "release.after", value, datatype="date", date_return="%Y-%m-%d") == expected

    @pytest.mark.parametrize("value", ["today-", "today-abc", "today--5", "today-1.5", "today-99999999", "today-99999999999999", "today+5", "Today + 5"])
    def test_parse_date_rejects_invalid_offsets(self, value):
        from modules.util import Failed, parse

        with pytest.raises(Failed, match="must match pattern today-N where N is a number of days in the past"):
            parse("Test", "release.after", value, datatype="date", date_return="%Y-%m-%d")

    def test_parse_date_leaves_other_words_to_the_date_check(self):
        from modules.util import Failed, parse

        with pytest.raises(Failed, match="todayish must match pattern YYYY-MM-DD"):
            parse("Test", "release.after", "todayish", datatype="date")

    @pytest.mark.parametrize(("value", "expected"), [("2020-01-02", "2020-01-02"), ("today", "2026-03-01"), ("today-90", "2025-12-01")])
    def test_parse_date_reads_the_attribute_named_in_methods(self, value, expected):
        from modules.util import parse

        assert parse("Test", "start", {"Start": value}, methods={"start": "Start"}, datatype="date", date_return="%Y-%m-%d") == expected

    def test_current_is_not_a_keyword_by_default(self):
        from modules.util import resolve_relative_date

        assert resolve_relative_date("current-5") == "current-5"

    def test_validate_date_still_rejects_relative_dates(self):
        from modules.util import Failed, validate_date

        with pytest.raises(Failed):
            validate_date("today-90")
