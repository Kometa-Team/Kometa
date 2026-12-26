from datetime import datetime
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from modules.tmdb import TMDb
from tests.factories import make_builder, make_plex


@pytest.mark.parametrize("is_movie", [True, False])
@pytest.mark.parametrize("modifier", [".gt", ".gte", ".lt", ".lte"])
@pytest.mark.parametrize("year", [None, 2019, 2020, 2021])
def test_tmdb_year_filter_handles_missing_and_present_dates(is_movie, modifier, year):
    date = datetime(year, 1, 1) if year else None
    item = SimpleNamespace(release_date=date, first_air_date=date)
    comparisons = {".gt": lambda y: y > 2020, ".gte": lambda y: y >= 2020, ".lt": lambda y: y < 2020, ".lte": lambda y: y <= 2020}
    expected = year is not None and comparisons[modifier](year)
    assert TMDb.__new__(TMDb).item_filter(item, "tmdb_year", modifier, f"tmdb_year{modifier}", 2020, is_movie, datetime.now()) is expected


@pytest.mark.parametrize("is_movie", [True, False])
def test_missing_year_filter_continues_after_item_without_date(is_movie):
    api = TMDb.__new__(TMDb)
    builder = make_builder(
        config=SimpleNamespace(TMDb=api),
        library=make_plex(),
        has_tmdb_filters=True,
        has_imdb_filters=False,
        filters=[[("tmdb_year.gte", 2020)]],
        current_time=datetime(2026, 1, 1),
    )
    items = [SimpleNamespace(release_date=None, first_air_date=None), SimpleNamespace(release_date=datetime(2021, 1, 1), first_air_date=datetime(2021, 1, 1))]
    api.get_movie = MagicMock(side_effect=items)
    api.get_show = MagicMock(side_effect=items)
    builder.config.Convert = SimpleNamespace(tvdb_to_tmdb=lambda item_id, fail: item_id)
    assert [builder.check_missing_filters(item_id, is_movie) for item_id in [1, 2]] == [False, True]


@pytest.mark.parametrize("is_movie", [True, False])
@pytest.mark.parametrize(
    ("attribute", "data", "matches"),
    [
        ("tmdb_year", 2020, True),
        ("tmdb_year", 2021, False),
        ("tmdb_year", "2019, 2020", True),
        ("tmdb_vote_count", 100, True),
        ("tmdb_vote_count", 99, False),
        ("tmdb_vote_average", 7.5, True),
        ("tmdb_vote_average", 7.4, False),
    ],
)
def test_tmdb_number_filters_match_equal_and_not_equal(is_movie, attribute, data, matches):
    date = datetime(2020, 1, 1)
    item = SimpleNamespace(release_date=date, first_air_date=date, vote_count=100, vote_average=7.5)
    builder = make_builder(library=make_plex())
    for modifier, expected in (("", matches), (".not", not matches)):
        filter_name = f"{attribute}{modifier}"
        filter_data = builder.validate_attribute(attribute, modifier, f"{filter_name} filter", data, True)
        assert TMDb.__new__(TMDb).item_filter(item, attribute, modifier, filter_name, filter_data, is_movie, datetime.now()) is expected


@pytest.mark.parametrize("modifier", ["", ".not"])
def test_tmdb_year_filter_rejects_items_without_date(modifier):
    item = SimpleNamespace(release_date=None)
    assert TMDb.__new__(TMDb).item_filter(item, "tmdb_year", modifier, f"tmdb_year{modifier}", [2020], True, datetime.now()) is False
