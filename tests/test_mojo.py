"""Tests for the Box Office Mojo builders."""

from __future__ import annotations

from datetime import date, datetime
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest
from lxml import html

import modules.builder
import modules.mojo as mojo
import modules.util as util
from tests.factories import make_builder


@pytest.fixture
def chart_url(monkeypatch):
    """Return a function that runs a builder definition and gives back the chart URL it requests."""
    monkeypatch.setattr(util, "logger", MagicMock())
    monkeypatch.setattr(mojo, "logger", MagicMock())
    monkeypatch.setattr(modules.builder, "logger", MagicMock())

    def run(range_type, range_data, year=None, now=datetime(2026, 1, 15)):
        builder = make_builder(library=SimpleNamespace(is_movie=True, is_show=False), builders=[], current_time=now)
        data = {"range": range_type, "range_data": range_data}
        if year is not None:
            data["year"] = year
        builder._mojo("mojo_domestic", data)
        method, parsed = builder.builders[0]
        client = mojo.BoxOfficeMojo.__new__(mojo.BoxOfficeMojo)
        client._parse_list = MagicMock(return_value=[])
        with pytest.raises(util.Failed, match="No List Items found"):
            client.get_imdb_ids(method, parsed)
        return client._parse_list.call_args.args[0]

    return run


@pytest.mark.parametrize(
    ("range_data", "expected"),
    [
        ("07-04-2020", "2020-07-04"),
        ("7-4-2020", "2020-07-04"),
        ("07/04/2020", "2020-07-04"),
        ("2020-07-04", "2020-07-04"),
        (date(2020, 7, 4), "2020-07-04"),
        ("current", "2026-01-15"),
        ("Current", "2026-01-15"),
        ("current-1", "2026-01-14"),
        ("Current-1", "2026-01-14"),
        ("today-1", "2026-01-14"),
        (" 07-04-2020 ", "2020-07-04"),
    ],
)
def test_daily_range_data(chart_url, range_data, expected):
    assert chart_url("daily", range_data) == f"/date/{expected}/"
    modules.builder.logger.warning.assert_not_called()


def test_daily_invalid_date_warns_about_the_date(chart_url):
    assert chart_url("daily", "13-45-2020") == "/date/2026-01-15/"
    assert "range_data attribute 13-45-2020 must match pattern" in modules.builder.logger.warning.call_args.args[0]


@pytest.mark.parametrize("range_data", ["current-abc", "Current-abc", "today-abc", "today+5", "current-", "current-999999999", "currently"])
def test_daily_invalid_offset_is_an_error(chart_url, range_data):
    with pytest.raises(util.BuilderValidationError, match="range_data attribute invalid"):
        chart_url("daily", range_data)


@pytest.mark.parametrize(
    ("range_data", "year", "expected"),
    [
        ("march", 2020, "march/2020"),
        ("March", 2020, "march/2020"),
        ("current", "current", "january/2026"),
        ("Current", "Current", "january/2026"),
        ("current-1", "current", "december/2025"),
    ],
)
def test_monthly_range_data(chart_url, range_data, year, expected):
    assert chart_url("monthly", range_data, year) == f"/month/{expected}/"


@pytest.mark.parametrize("range_type", ["weekend", "weekly"])
@pytest.mark.parametrize("range_data", [5, "5"])
def test_week_range_data(chart_url, range_type, range_data):
    assert chart_url(range_type, range_data, 2020) == f"/{range_type}/2020W05/"


@pytest.mark.parametrize("range_type", ["weekend", "weekly"])
def test_current_week_ignores_case(chart_url, range_type):
    assert chart_url(range_type, "Current", "current") == f"/{range_type}/2026W03/"


@pytest.mark.parametrize(
    ("range_type", "range_data", "expected"),
    [
        ("quarterly", "Current", "/quarter/q1/2020/"),
        ("quarterly", "Q3", "/quarter/q3/2020/"),
        ("season", "Current", "/season/winter/2020/"),
        ("season", "Summer", "/season/summer/2020/"),
        ("holiday", "Easter", "/holiday/easter_sunday/2020/"),
        ("Quarterly", "q3", "/quarter/q3/2020/"),
    ],
)
def test_named_values_ignore_case(chart_url, range_type, range_data, expected):
    assert chart_url(range_type, range_data, 2020) == expected


@pytest.mark.parametrize("year", [2020, "2020"])
def test_year_accepts_a_quoted_number(chart_url, year):
    assert chart_url("quarterly", "q1", year) == "/quarter/q1/2020/"


@pytest.mark.parametrize(
    ("now", "year", "expected"),
    [
        (datetime(2026, 12, 30), 2024, "2024W05"),
        (datetime(2026, 1, 1), 2021, "2021W05"),
    ],
)
def test_fixed_week_keeps_the_requested_year_around_new_year(chart_url, now, year, expected):
    assert chart_url("weekend", 5, year, now=now) == f"/weekend/{expected}/"


@pytest.mark.parametrize("range_type", ["weekend", "weekly"])
@pytest.mark.parametrize(
    ("now", "year", "expected"),
    [
        (datetime(2027, 1, 1), "current", "2026W52"),
        (datetime(2027, 1, 3), "Current", "2026W52"),
        (datetime(2027, 1, 4), "current", "2027W52"),
        (datetime(2024, 12, 30), "current", "2024W52"),
        (datetime(2027, 1, 1), 2027, "2027W52"),
    ],
)
def test_fixed_week_with_the_current_year_around_new_year(chart_url, monkeypatch, range_type, now, year, expected):
    monkeypatch.setattr(mojo, "year_options", ["current"] + [str(y) for y in range(1977, 2028)])
    assert chart_url(range_type, "52", year, now=now) == f"/{range_type}/{expected}/"


def test_current_week_uses_the_iso_year_around_new_year(chart_url):
    assert chart_url("weekend", "current", "current", now=datetime(2027, 1, 1)) == "/weekend/2026W53/"


@pytest.mark.parametrize("range_type", ["weekend", "weekly", "monthly", "quarterly"])
def test_out_of_range_offset_is_an_error(chart_url, range_type):
    with pytest.raises(util.BuilderValidationError, match="range_data attribute invalid"):
        chart_url(range_type, "current-9999999999999", 2020)


def test_out_of_range_year_offset_is_an_error(chart_url):
    with pytest.raises(util.BuilderValidationError, match="year attribute invalid"):
        chart_url("quarterly", "q1", "current-9999999999999")


def test_imdb_id_comes_from_the_release_title_tab():
    page = '<a href="/title/tt0000001/">Related</a><a class="mojo-navigation-tab mojo-navigation-tab-active" href="/title/tt13433802/?ref_=bo_rl_tab">Title</a>'
    client = mojo.BoxOfficeMojo.__new__(mojo.BoxOfficeMojo)
    client._request = MagicMock(return_value=html.fromstring(page))
    assert client._imdb("/release/rl1/") == "tt13433802"


def test_cached_imdb_id_is_reused_after_expiry(monkeypatch):
    monkeypatch.setattr(mojo, "logger", MagicMock())
    client = mojo.BoxOfficeMojo.__new__(mojo.BoxOfficeMojo)
    client.cache = MagicMock(query_mojo_map=MagicMock(return_value=("tt13433802", True)))
    client._parse_list = MagicMock(return_value=["/release/rl1/"])
    client._imdb = MagicMock()
    assert client.get_imdb_ids("mojo_world", {"year": 2024, "limit": 1}) == [("tt13433802", "imdb")]
    client._imdb.assert_not_called()


def test_refused_request_stops_the_lookups(monkeypatch):
    monkeypatch.setattr(mojo, "logger", MagicMock())
    client = mojo.BoxOfficeMojo.__new__(mojo.BoxOfficeMojo)
    client.cache = None
    client.requests = MagicMock(get=MagicMock(return_value=SimpleNamespace(status_code=503, content=b"")))
    client._parse_list = MagicMock(return_value=["/release/rl1/", "/release/rl2/"])
    with pytest.raises(util.ServiceError, match="503"):
        client.get_imdb_ids("mojo_world", {"year": 2024, "limit": 2})
    client.requests.get.assert_called_once()
