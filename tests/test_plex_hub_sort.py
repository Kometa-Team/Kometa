"""Tests for Plex.sort_collection_hubs placement around Continue Watching."""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest
from plexapi.exceptions import BadRequest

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
    # 202 is "Alpha" and 101 is "Bravo", so 202 sorts first. The manage list never holds the Continue Watching row.
    @pytest.mark.parametrize(
        ("is_movie", "is_show", "anchor"),
        [
            pytest.param(True, False, "movie.inprogress", id="movie"),
            pytest.param(False, True, "tv.ondeck", id="show"),
            pytest.param(False, False, None, id="music"),
        ],
    )
    def test_custom_hubs_are_placed_in_title_order_after_continue_watching(self, is_movie, is_show, anchor):
        hubs = [_hub("recent.library.playlists"), _custom(1, 101, "Bravo"), _custom(1, 202, "Alpha")]
        manage = "/hubs/sections/1/manage"
        after = f"?after={anchor}" if anchor else ""

        assert _move_urls(hubs, is_movie=is_movie, is_show=is_show) == [
            f"{manage}/custom.collection.1.202/move{after}",
            f"{manage}/custom.collection.1.101/move?after=custom.collection.1.202",
        ]

    def test_rejected_anchor_moves_the_first_hub_to_the_top(self):
        hubs = [_custom(1, 202, "Alpha"), _custom(1, 101, "Bravo")]
        plex = make_plex()
        plex.Plex.key = 1
        moves: list[str] = []

        def query(key, post=False, put=False):
            if put:
                moves.append(key)
                if "after=movie.inprogress" in key:
                    raise BadRequest("(400) bad_request")
            return hubs

        plex._query = query
        plex.sort_collection_hubs({}, None)

        assert moves == [
            "/hubs/sections/1/manage/custom.collection.1.202/move?after=movie.inprogress",
            "/hubs/sections/1/manage/custom.collection.1.202/move",
            "/hubs/sections/1/manage/custom.collection.1.101/move?after=custom.collection.1.202",
        ]

    def test_failed_move_is_logged_and_the_next_hub_still_follows_that_custom_hub(self):
        section_key = 1
        hubs = [_custom(section_key, 202, "Alpha"), _custom(section_key, 101, "Bravo")]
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
