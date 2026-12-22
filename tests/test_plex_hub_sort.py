"""Tests for Plex.sort_collection_hubs placement around Continue Watching."""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import MagicMock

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
    def test_movie_custom_hubs_sort_after_continue_watching(self):
        section_key = 1
        hubs = [
            _hub("movie.recentlyadded", "Recently Added"),
            _custom(section_key, 101, "Bravo"),
            _custom(section_key, 202, "Alpha"),
            _hub("movie.inprogress", "Continue Watching"),
        ]

        assert _move_urls(hubs, section_key=section_key) == [
            "/hubs/sections/1/manage/custom.collection.1.202/move?after=movie.inprogress",
            "/hubs/sections/1/manage/custom.collection.1.101/move?after=custom.collection.1.202",
        ]

    def test_movie_uses_suffixed_continue_watching_when_exact_id_is_absent(self):
        section_key = 1
        hubs = [
            _hub("movie.inprogress.4", "Continue Watching"),
            _custom(section_key, 202, "Alpha"),
            _custom(section_key, 101, "Bravo"),
        ]

        assert _move_urls(hubs, section_key=section_key) == [
            "/hubs/sections/1/manage/custom.collection.1.202/move?after=movie.inprogress.4",
            "/hubs/sections/1/manage/custom.collection.1.101/move?after=custom.collection.1.202",
        ]

    def test_movie_prefers_exact_continue_watching_over_a_suffixed_id(self):
        section_key = 1
        hubs = [
            _hub("movie.inprogress.4", "Continue Watching"),
            _hub("movie.inprogress", "Continue Watching"),
            _custom(section_key, 202, "Alpha"),
        ]

        assert _move_urls(hubs, section_key=section_key) == [
            "/hubs/sections/1/manage/custom.collection.1.202/move?after=movie.inprogress",
        ]

    def test_show_custom_hubs_sort_after_on_deck(self):
        section_key = 2
        hubs = [
            _hub("tv.recentlyadded", "Recently Added"),
            _hub("tv.inprogress", "Continue Watching"),
            _custom(section_key, 101, "Bravo"),
            _custom(section_key, 202, "Alpha"),
            _hub("tv.ondeck", "On Deck"),
        ]

        assert _move_urls(hubs, is_movie=False, is_show=True, section_key=section_key) == [
            "/hubs/sections/2/manage/custom.collection.2.202/move?after=tv.ondeck",
            "/hubs/sections/2/manage/custom.collection.2.101/move?after=custom.collection.2.202",
        ]

    def test_show_uses_inprogress_when_on_deck_is_absent(self):
        section_key = 2
        hubs = [
            _hub("tv.inprogress", "Continue Watching"),
            _custom(section_key, 202, "Alpha"),
            _custom(section_key, 101, "Bravo"),
        ]

        assert _move_urls(hubs, is_movie=False, is_show=True, section_key=section_key) == [
            "/hubs/sections/2/manage/custom.collection.2.202/move?after=tv.inprogress",
            "/hubs/sections/2/manage/custom.collection.2.101/move?after=custom.collection.2.202",
        ]

    def test_show_uses_suffixed_inprogress_when_exact_ids_are_absent(self):
        section_key = 2
        hubs = [
            _hub("tv.ondeck.9", "On Deck"),
            _hub("tv.inprogress.7", "Continue Watching"),
            _custom(section_key, 202, "Alpha"),
            _custom(section_key, 101, "Bravo"),
        ]

        assert _move_urls(hubs, is_movie=False, is_show=True, section_key=section_key) == [
            "/hubs/sections/2/manage/custom.collection.2.202/move?after=tv.inprogress.7",
            "/hubs/sections/2/manage/custom.collection.2.101/move?after=custom.collection.2.202",
        ]

    def test_music_first_custom_hub_has_no_after(self):
        section_key = 3
        hubs = [
            _hub("artist.recent.added", "Recently Added"),
            _custom(section_key, 101, "Bravo"),
            _custom(section_key, 202, "Alpha"),
        ]

        assert _move_urls(hubs, is_movie=False, is_show=False, section_key=section_key) == [
            "/hubs/sections/3/manage/custom.collection.3.202/move",
            "/hubs/sections/3/manage/custom.collection.3.101/move?after=custom.collection.3.202",
        ]

    def test_movie_without_continue_watching_leaves_the_first_move_without_after(self):
        section_key = 1
        hubs = [
            _hub("movie.recentlyadded", "Recently Added"),
            _custom(section_key, 101, "Bravo"),
            _custom(section_key, 202, "Alpha"),
        ]

        assert _move_urls(hubs, section_key=section_key) == [
            "/hubs/sections/1/manage/custom.collection.1.202/move",
            "/hubs/sections/1/manage/custom.collection.1.101/move?after=custom.collection.1.202",
        ]

    def test_show_without_continue_watching_leaves_the_first_move_without_after(self):
        section_key = 2
        hubs = [
            _hub("tv.recentlyadded", "Recently Added"),
            _custom(section_key, 202, "Alpha"),
            _custom(section_key, 101, "Bravo"),
        ]

        assert _move_urls(hubs, is_movie=False, is_show=True, section_key=section_key) == [
            "/hubs/sections/2/manage/custom.collection.2.202/move",
            "/hubs/sections/2/manage/custom.collection.2.101/move?after=custom.collection.2.202",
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
