"""Tests for the Box Office Mojo builders."""

from __future__ import annotations

from datetime import date, datetime
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

import modules.builder  # noqa: F401
import modules.mojo as mojo
import modules.util as util
from tests.factories import make_builder


@pytest.fixture
def chart_url(monkeypatch):
    """Return a function that runs a builder definition and gives back the chart URL it requests."""
    monkeypatch.setattr(util, "logger", MagicMock())
    monkeypatch.setattr(mojo, "logger", MagicMock())

    def run(range_type, range_data, year=None):
        builder = make_builder(library=SimpleNamespace(is_movie=True, is_show=False), builders=[], current_time=datetime(2026, 1, 15))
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
        ("current-1", "2026-01-14"),
    ],
)
def test_daily_range_data(chart_url, range_data, expected):
    assert chart_url("daily", range_data) == f"/date/{expected}/"
    util.logger.warning.assert_not_called()


def test_daily_invalid_date_warns_about_the_date(chart_url):
    assert chart_url("daily", "13-45-2020") == f"/date/{datetime.now():%Y-%m-%d}/"
    assert "13/45/2020 must match pattern" in util.logger.warning.call_args.args[0]


@pytest.mark.parametrize(
    ("range_data", "year", "expected"),
    [
        ("march", 2020, "march/2020"),
        ("March", 2020, "march/2020"),
        ("current", "current", "january/2026"),
        ("current-1", "current", "december/2025"),
    ],
)
def test_monthly_range_data(chart_url, range_data, year, expected):
    assert chart_url("monthly", range_data, year) == f"/month/{expected}/"


@pytest.mark.parametrize("range_type", ["weekend", "weekly"])
@pytest.mark.parametrize("range_data", [5, "5"])
def test_week_range_data(chart_url, range_type, range_data):
    assert chart_url(range_type, range_data, 2020) == f"/{range_type}/2020W05/"
