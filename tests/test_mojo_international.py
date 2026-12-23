"""Tests for the country and paging parameters sent to Box Office Mojo."""

from __future__ import annotations

from datetime import datetime
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest
from lxml import html

import modules.builder  # noqa: F401
import modules.mojo as mojo
import modules.util as util
from tests.factories import make_builder

AREAS = {"international": "XNDOM", "germany": "DE"}


@pytest.fixture
def client(monkeypatch):
    monkeypatch.setattr(util, "logger", MagicMock())
    monkeypatch.setattr(mojo, "logger", MagicMock())
    client = mojo.BoxOfficeMojo(MagicMock(), None)
    client._intl_options = AREAS
    return client


def requested(client, method, data):
    """Parse a builder definition and return the URL and parameters it requests."""
    builder = make_builder(
        library=SimpleNamespace(is_movie=True, is_show=False),
        builders=[],
        current_time=datetime(2026, 1, 15),
        config=SimpleNamespace(BoxOfficeMojo=client),
    )
    builder._mojo(method, data)
    client._parse_list = MagicMock(return_value=[])
    with pytest.raises(util.Failed, match="No List Items found"):
        client.get_imdb_ids(*builder.builders[0])
    return client._parse_list.call_args.args[:2]


@pytest.mark.parametrize(
    ("chart", "area"),
    [({}, "XNDOM"), ({"chart": "international"}, "XNDOM"), ({"chart": "germany"}, "DE"), ({"chart": "Germany"}, "DE")],
)
@pytest.mark.parametrize(
    ("period", "url"),
    [
        ({"range": "weekend", "range_data": 5}, "/weekend/2020W05/"),
        ({"range": "quarterly", "range_data": "q1"}, "/quarter/q1/2020/"),
        ({"range": "yearly"}, "/year/2020/"),
    ],
)
def test_international_sends_the_country(client, chart, area, period, url):
    assert requested(client, "mojo_international", {**period, **chart, "year": 2020}) == (url, {"area": area})


def test_domestic_sends_no_country(client):
    assert requested(client, "mojo_domestic", {"range": "yearly", "year": 2020}) == ("/year/2020/", None)


def chart_request(client, method, data):
    """Return the URL and parameters requested for already parsed builder data."""
    client._parse_list = MagicMock(return_value=[])
    with pytest.raises(util.Failed, match="No List Items found"):
        client.get_imdb_ids(method, {"limit": 0, **data})
    return client._parse_list.call_args.args[:2]


def test_international_month_sends_the_country(client):
    data = {"range": "monthly", "range_data": "march", "year": 2020, "chart": "germany"}
    assert chart_request(client, "mojo_international", data) == ("/month/march/2020/", {"area": "DE"})


def test_chart_without_an_area_code_sends_no_area(client):
    client._intl_options = {"nowhere": ""}
    client._never_options = {"nowhere": ""}
    assert chart_request(client, "mojo_international", {"range": "yearly", "range_data": 2020, "year": 2020, "chart": "nowhere"}) == ("/year/2020/", None)
    assert chart_request(client, "mojo_never", {"chart": "nowhere", "never": "5"}) == ("/chart/never_in_top/", {"by_rank_threshold": "5"})


@pytest.mark.parametrize(("chart", "params"), [("Germany", {"by_rank_threshold": "5", "area": "DE"}), ("Domestic", {"by_rank_threshold": "5"})])
def test_never_chart_ignores_case(client, chart, params):
    client._never_options = {"domestic": "", "germany": "DE"}
    assert chart_request(client, "mojo_never", {"chart": chart, "never": "5"}) == ("/chart/never_in_top/", params)


@pytest.mark.parametrize("chart", mojo.top_options)
def test_record_chart_parameters_are_mappings(client, chart):
    _, params = chart_request(client, "mojo_record", {"chart": chart})
    assert params is None or isinstance(params, dict)


def test_combined_rating_is_not_encoded_twice(client):
    assert chart_request(client, "mojo_record", {"chart": "g/pg"})[1] == {"by_mpaa": "G/PG"}
    assert chart_request(client, "mojo_all_time", {"chart": "domestic", "content_rating_filter": "g/pg"})[1] == {"by_mpaa": "G/PG"}


@pytest.mark.parametrize("params", [None, {"area": "DE", "by_rank_threshold": "5"}])
@pytest.mark.parametrize(("limit", "offsets"), [(0, [200, 400]), (200, []), (250, [200]), (1000, [200, 400])])
def test_later_pages_keep_the_parameters(client, params, limit, offsets):
    page = """<ul><li class="mojo-pagination-button-center"><a>1-200 of 500</a></li></ul>
        <table><tr><td class="mojo-field-type-release "><a href="/release/rl1/?ref_=x">A</a></td></tr></table>"""
    client._request = MagicMock(return_value=html.fromstring(f"<div>{page}</div>"))

    client._parse_list("/chart/never_in_top/", params, limit)

    assert [call.kwargs["params"] for call in client._request.call_args_list] == [params, *({**(params or {}), "offset": offset} for offset in offsets)]
