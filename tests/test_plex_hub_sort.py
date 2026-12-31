"""Tests for Plex.sort_collection_hubs placement around Continue Watching."""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

import modules.builder  # noqa: F401 — pre-import to break circular deps
import modules.plex as plex_module
from tests.factories import make_plex


def _hub(identifier: str, title: str = "") -> SimpleNamespace:
    return SimpleNamespace(attrib={"identifier": identifier, "title": title})


def _custom(section_key: int, rating_key: int, title: str) -> SimpleNamespace:
    return _hub(f"custom.collection.{section_key}.{rating_key}", title)


def _move_urls(hubs: list[SimpleNamespace], *, is_movie: bool = True, is_show: bool = False, section_key: int = 1) -> list[str]:
    plex = make_plex(is_movie=is_movie, is_show=is_show)
    plex.Plex.key = section_key
    plex._query = MagicMock(return_value=hubs)
    plex.sort_collection_hubs({}, None)
    fetch = plex._query.call_args_list[0]
    assert fetch.args == (f"/hubs/sections/{section_key}/manage",)
    assert fetch.kwargs == {}
    moves = [call for call in plex._query.call_args_list if "/move" in call.args[0]]
    assert all(call.kwargs.get("put") is True for call in moves)
    return [call.args[0] for call in moves]


class TestSortCollectionHubs:
    # A number is a custom collection hub: 202 is "Alpha" and 101 is "Bravo", so 202 sorts first.
    @pytest.mark.parametrize(
        ("is_movie", "is_show", "section_key", "layout", "anchor"),
        [
            pytest.param(True, False, 1, ["movie.recentlyadded", 101, 202, "movie.inprogress"], "movie.inprogress", id="movie-after-continue-watching"),
            pytest.param(True, False, 1, ["movie.inprogress.4", 202, 101], "movie.inprogress.4", id="movie-suffixed-continue-watching"),
            pytest.param(True, False, 1, ["movie.inprogress.4", "movie.inprogress", 202, 101], "movie.inprogress", id="movie-exact-id-beats-suffixed"),
            pytest.param(False, True, 2, ["tv.recentlyadded", "tv.inprogress", 101, 202, "tv.ondeck"], "tv.ondeck", id="show-after-on-deck"),
            pytest.param(False, True, 2, ["tv.inprogress", 202, 101], "tv.inprogress", id="show-inprogress-without-on-deck"),
            pytest.param(False, True, 2, ["tv.ondeck.9", "tv.inprogress.7", 202, 101], "tv.inprogress.7", id="show-suffixed-ids"),
            pytest.param(False, False, 3, ["artist.recent.added", 101, 202], None, id="music-has-no-anchor"),
            pytest.param(True, False, 1, ["movie.recentlyadded", 101, 202], None, id="movie-without-continue-watching"),
            pytest.param(False, True, 2, ["tv.recentlyadded", 202, 101], None, id="show-without-continue-watching"),
        ],
    )
    def test_custom_hubs_are_placed_in_title_order_after_the_anchor(self, is_movie, is_show, section_key, layout, anchor):
        titles = {101: "Bravo", 202: "Alpha"}
        hubs = [_hub(entry) if isinstance(entry, str) else _custom(section_key, entry, titles[entry]) for entry in layout]
        manage = f"/hubs/sections/{section_key}/manage"
        first = f"custom.collection.{section_key}.202"
        after = f"?after={anchor}" if anchor else ""

        assert _move_urls(hubs, is_movie=is_movie, is_show=is_show, section_key=section_key) == [
            f"{manage}/{first}/move{after}",
            f"{manage}/custom.collection.{section_key}.101/move?after={first}",
        ]

    def test_failed_move_is_logged_and_the_next_hub_still_follows_that_custom_hub(self):
        section_key = 1
        hubs = [
            _hub("movie.inprogress", "Continue Watching"),
            _custom(section_key, 202, "Alpha"),
            _custom(section_key, 101, "Bravo"),
        ]
        plex = make_plex()
        plex.Plex.key = section_key
        seen: list[str] = []

        def query(key, post=False, put=False):
            seen.append(key)
            if put and "custom.collection.1.202" in key:
                raise RuntimeError("plex rejected the move")
            return hubs

        plex._query = query
        plex.sort_collection_hubs({}, None)

        assert seen == [
            "/hubs/sections/1/manage",
            "/hubs/sections/1/manage/custom.collection.1.202/move?after=movie.inprogress",
            "/hubs/sections/1/manage/custom.collection.1.101/move?after=custom.collection.1.202",
        ]
        assert any("Failed to move hub 'Alpha'" in message for message in plex_module.logger.error_messages)
