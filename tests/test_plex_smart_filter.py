"""Tests for Plex.get_smart_filter_from_uri.

Test instances are created via ``Plex.__new__`` with no server connection.
"""

from __future__ import annotations

from urllib.parse import quote

import pytest

import modules.builder  # noqa: F401 — pre-import to break circular deps
from modules.plex import Plex


def _smart_uri(key_query: str) -> str:
    key = quote(f"/library/sections/1/all?{key_query}", safe="")
    return f"https://app.plex.tv/desktop/#!/server/SERVER_ID/details?key={key}"


@pytest.mark.parametrize(
    ("key_query", "expected_type"),
    [
        ("type=10&sort=random", 10),
        ("type=1&sort=random", 1),
        ("type=2&sort=random", 2),
        ("sort=random&type=10", 10),
    ],
)
def test_get_smart_filter_from_uri_reads_the_plex_type(key_query, expected_type):
    plex = Plex.__new__(Plex)
    args, smart_type = plex.get_smart_filter_from_uri(_smart_uri(key_query))
    assert args == f"?{key_query}"
    assert smart_type == expected_type


def test_get_smart_filter_from_uri_rejects_a_missing_type():
    plex = Plex.__new__(Plex)
    with pytest.raises(ValueError):
        plex.get_smart_filter_from_uri(_smart_uri("sort=random"))


def test_get_smart_filter_from_uri_rejects_a_non_numeric_type():
    plex = Plex.__new__(Plex)
    with pytest.raises(ValueError):
        plex.get_smart_filter_from_uri(_smart_uri("type=album&sort=random"))
