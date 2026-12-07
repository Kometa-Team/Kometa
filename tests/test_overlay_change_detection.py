"""Overlay render decisions and saved state use the production implementation."""

import pytest

import modules.builder  # noqa: F401
from modules import cache as cache_module
from modules.cache import Cache
from modules.overlays import overlay_change_reason, overlay_text_change, write_overlay_state
from tests.conftest import FakeLogger


@pytest.mark.parametrize(
    "cached, current, updated, has_label, expected",
    [
        ({"4K": ("a", None)}, {"4K": "a"}, (), True, ""),
        ({}, {"4K": "a"}, (), True, "New Overlay: 4K"),
        ({"4K": ("a", None)}, {}, (), True, "Overlay Removed: 4K"),
        ({"4K": ("a", None)}, {"4K": "b"}, (), True, "Overlay Changed: 4K"),
        ({"4K": ("a", None)}, {"4K": "a"}, ("4K",), True, "Overlay Image Updated: 4K"),
        ({"4K": ("a", None)}, {"4K": "a"}, (), False, "No Overlay Label"),
        ({"old": ("a", None)}, {"new": "b"}, (), True, "Overlay Removed: old"),
        ({}, {"first": "a", "last": "b"}, (), True, "New Overlay: last"),
    ],
)
def test_overlay_render_reason(cached, current, updated, has_label, expected):
    assert overlay_change_reason(cached, current, updated, has_label) == expected


@pytest.fixture
def cache(tmp_path, monkeypatch):
    monkeypatch.setattr(cache_module, "logger", FakeLogger())
    return Cache(str(tmp_path / "test.yml"), 60)


@pytest.mark.parametrize(
    "cached, current, expected",
    [
        ({"rating": ("a", "67%")}, {"rating": "67%"}, ""),
        ({"rating": ("a", "67%")}, {"rating": "68%"}, "Overlay Text Changed: rating from 67% to 68%"),
        ({"rating": ("a", None)}, {"rating": None}, ""),
        ({"rating": ("a", None)}, {"rating": "7.5"}, "Overlay Text Changed: rating from None to 7.5"),
        ({"rating": ("a", "7.5")}, {"rating": None}, "Overlay Text Changed: rating from 7.5 to None"),
        ({}, {"rating": "7.5"}, ""),
        ({"4K": ("a", None), "rating": ("b", "7.5")}, {"rating": "7.5"}, ""),
    ],
)
def test_overlay_text_change(cached, current, expected):
    assert overlay_text_change(cached, current) == expected


def test_unresolved_text_overlay_is_rendered_once_its_value_is_found(cache):
    table = f"{cache.get_image_table_name('TestLib')}_overlay_state"
    hashes = {"rating": "a", "HDR": "b"}
    write_overlay_state(cache, 5173, table, hashes, {"rating": None})
    saved = cache.query_overlay_state(5173, table)
    assert saved == {"rating": ("a", None), "HDR": ("b", None)}
    # Still missing: nothing to render.
    assert overlay_change_reason(saved, hashes) == ""
    assert overlay_text_change(saved, {"rating": None}) == ""
    # Found: render it.
    assert overlay_text_change(saved, {"rating": "7.5"}) == "Overlay Text Changed: rating from None to 7.5"

    write_overlay_state(cache, 5173, table, hashes, {"rating": "7.5"})
    saved = cache.query_overlay_state(5173, table)
    assert saved == {"rating": ("a", "7.5"), "HDR": ("b", None)}
    assert overlay_text_change(saved, {"rating": "7.5"}) == ""


def test_overlay_state_replacement_removes_old_entries_and_isolates_items(cache):
    table = f"{cache.get_image_table_name('TestLib')}_overlay_state"
    write_overlay_state(cache, 1, table, {"old": "a"}, {})
    write_overlay_state(cache, 2, table, {"other": "b"}, {})
    write_overlay_state(cache, 1, table, {}, {})
    assert cache.query_overlay_state(1, table) == {}
    assert cache.query_overlay_state(2, table) == {"other": ("b", None)}
