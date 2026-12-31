"""Tests for modules/overlays.py — the Overlays application engine.

Focuses on the simpler public methods: get_overlay_items and remove_overlay.
The compile_overlays and run_overlays methods are deeply coupled to
CollectionBuilder and are tested through integration tests.
"""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest
from plexapi.exceptions import NotFound
from plexapi.video import Episode, Season

import modules.builder  # noqa: F401
from modules.mdblist import MDBList
from modules.overlay import get_text_variables
from modules.plex import Plex
from modules.util import Failed
from tests.conftest import FakeLogger
from tests.factories import FakePlexMetadata, make_plex


def make_overlays(**attrs):
    """Create a minimal Overlays instance via __new__."""
    from modules.overlays import Overlays

    o = Overlays.__new__(Overlays)
    defaults = {
        "config": MagicMock(),
        "cache": MagicMock(),
        "library": MagicMock(),
        "overlays": [],
    }
    defaults.update(attrs)
    for k, v in defaults.items():
        setattr(o, k, v)
    return o


class TestInit:
    def test_sets_attributes(self):
        config = MagicMock()
        cache = MagicMock()
        config.Cache = cache
        lib = MagicMock()
        from modules.overlays import Overlays

        o = Overlays(config, lib)
        assert o.config is config
        assert o.cache is cache
        assert o.library is lib
        assert o.overlays == []


class TestGetOverlayItems:
    def test_searches_library_with_label(self):
        o = make_overlays()
        o.library.search.return_value = ["item1", "item2"]
        result = o.get_overlay_items(label="MyLabel")
        o.library.search.assert_called_once_with(label="MyLabel", libtype=None)
        assert result == ["item1", "item2"]

    def test_filters_ignored_items(self):
        o = make_overlays()
        item_a = MagicMock()
        item_a.ratingKey = "101"
        item_b = MagicMock()
        item_b.ratingKey = "102"
        o.library.search.return_value = [item_a, item_b]
        result = o.get_overlay_items(label="Overlay", ignore=["101"])
        assert result == [item_b]

    def test_empty_library_returns_empty(self):
        o = make_overlays()
        o.library.search.return_value = []
        result = o.get_overlay_items()
        assert result == []


class TestCompileOverlays:
    @pytest.mark.parametrize(
        ("error", "expected_warnings"),
        [
            pytest.param("no_items", ["No Items found for Blank"], id="no-items-is-info"),
            pytest.param("failed", ["TMDb Error: Request failed", "No Items found for Blank"], id="other-failure-still-warns"),
        ],
    )
    def test_blank_results_allowed_logs_empty_plex_builder_as_info(self, monkeypatch, error, expected_warnings):
        from modules.util import NoItemsFound

        test_logger = FakeLogger()
        test_logger.separating_character = "="
        monkeypatch.setattr("modules.overlays.logger", test_logger)
        monkeypatch.setattr("modules.overlays.prefetch_gather_ids", lambda _config, builder: [None] * len(builder.builders))
        exception = NoItemsFound("Plex Error: No Items found in Plex") if error == "no_items" else Failed("TMDb Error: Request failed")

        def builder_factory(_config, _overlay_file, name, _data, library, overlay):
            return SimpleNamespace(
                overlay=SimpleNamespace(mapping_name=name, keys=[], suppress=[], group=None, weight=0),
                builders=[("plex_search", {})],
                gather_ids=MagicMock(side_effect=exception),
                filter_and_save_items=MagicMock(),
                ignore_blank_results=True,
                found_items=[],
                limit=None,
                display_filters=lambda: None,
            )

        monkeypatch.setattr("modules.overlays.CollectionBuilder", builder_factory)
        library = MagicMock(overlay_files=[SimpleNamespace(overlays={"Blank": {}})])
        overlays = make_overlays(library=library)

        overlays.compile_overlays()

        assert test_logger.warning_messages == expected_warnings
        if error == "no_items":
            assert "No items in Plex match this search" in test_logger.info_messages
        assert not any("Plex Error: No Items found in Plex" in message for message in test_logger.info_messages + test_logger.warning_messages)

    def test_suppress_rules_are_not_skipped_after_an_earlier_removal(self, monkeypatch):
        test_logger = FakeLogger()
        test_logger.separating_character = "="
        monkeypatch.setattr("modules.overlays.logger", test_logger)
        item = SimpleNamespace(ratingKey=1)
        overlay_names = ["Extended-Dovetail", "IMAX-Dovetail", "Extended", "IMAX"]
        suppressions = {
            "Extended-Dovetail": [],
            "IMAX-Dovetail": [],
            "Extended": ["Extended-Dovetail"],
            "IMAX": ["IMAX-Dovetail"],
        }

        def builder_factory(_config, _overlay_file, name, _data, library, overlay):
            overlay_object = SimpleNamespace(mapping_name=name, keys=[], suppress=suppressions[name], group=None, weight=0)
            return SimpleNamespace(
                overlay=overlay_object,
                builders=[],
                found_items=[item],
                limit=None,
                display_filters=lambda: None,
            )

        monkeypatch.setattr("modules.overlays.CollectionBuilder", builder_factory)
        overlay_file = SimpleNamespace(overlays={name: {} for name in overlay_names})
        library = MagicMock(overlay_files=[overlay_file])
        library.get_item_display_title.return_value = "Test Movie"
        overlays = make_overlays(library=library)

        key_to_overlays, _ = overlays.compile_overlays()

        assert key_to_overlays[item.ratingKey][1] == ["Extended", "IMAX"]

    def test_suppressed_overlay_does_not_execute_its_suppress_rules(self, monkeypatch):
        test_logger = FakeLogger()
        test_logger.separating_character = "="
        monkeypatch.setattr("modules.overlays.logger", test_logger)
        item = SimpleNamespace(ratingKey=1)
        overlay_names = ["Resolution-Dovetail", "Edition-Dovetail", "Resolution", "Edition"]
        suppressions = {
            "Resolution-Dovetail": ["Edition"],
            "Edition-Dovetail": ["Resolution"],
            "Resolution": ["Resolution-Dovetail"],
            "Edition": ["Edition-Dovetail"],
        }
        groups = {
            "Resolution-Dovetail": "resolution",
            "Edition-Dovetail": "edition",
            "Resolution": "resolution",
            "Edition": "edition",
        }

        def builder_factory(_config, _overlay_file, name, _data, library, overlay):
            overlay_object = SimpleNamespace(mapping_name=name, keys=[], suppress=suppressions[name], group=groups[name], weight=1)
            return SimpleNamespace(
                overlay=overlay_object,
                builders=[],
                found_items=[item],
                limit=None,
                display_filters=lambda: None,
            )

        monkeypatch.setattr("modules.overlays.CollectionBuilder", builder_factory)
        overlay_file = SimpleNamespace(overlays={name: {} for name in overlay_names})
        library = MagicMock(overlay_files=[overlay_file])
        library.get_item_display_title.return_value = "Edition Movie"
        overlays = make_overlays(library=library)

        key_to_overlays, _ = overlays.compile_overlays()

        assert key_to_overlays[item.ratingKey][1] == ["Resolution-Dovetail", "Edition-Dovetail"]

    @pytest.mark.parametrize(
        ("dovetail", "plain", "counterpart"),
        [
            ("Resolution-Dovetail", "Resolution", "Edition"),
            ("Edition-Dovetail", "Edition", "Resolution"),
        ],
    )
    def test_unpaired_dovetail_falls_back_to_plain_overlay(self, monkeypatch, dovetail, plain, counterpart):
        test_logger = FakeLogger()
        test_logger.separating_character = "="
        monkeypatch.setattr("modules.overlays.logger", test_logger)
        item = SimpleNamespace(ratingKey=1)
        overlay_names = [dovetail, plain]
        suppressions = {
            dovetail: [counterpart],
            plain: [dovetail],
        }

        def builder_factory(_config, _overlay_file, name, _data, library, overlay):
            overlay_object = SimpleNamespace(mapping_name=name, keys=[], suppress=suppressions[name], group=plain.lower(), weight=1)
            return SimpleNamespace(
                overlay=overlay_object,
                builders=[],
                found_items=[item],
                limit=None,
                display_filters=lambda: None,
            )

        monkeypatch.setattr("modules.overlays.CollectionBuilder", builder_factory)
        overlay_file = SimpleNamespace(overlays={name: {} for name in overlay_names})
        library = MagicMock(overlay_files=[overlay_file])
        library.get_item_display_title.return_value = "Standard Movie"
        overlays = make_overlays(library=library)

        key_to_overlays, _ = overlays.compile_overlays()

        assert key_to_overlays[item.ratingKey][1] == [plain]

    def test_group_loser_does_not_suppress_an_overlay(self, monkeypatch):
        test_logger = FakeLogger()
        test_logger.separating_character = "="
        monkeypatch.setattr("modules.overlays.logger", test_logger)
        item = SimpleNamespace(ratingKey=1)
        overlay_names = ["Group-Loser", "Group-Winner", "Independent"]
        suppressions = {
            "Group-Loser": ["Independent"],
            "Group-Winner": [],
            "Independent": [],
        }
        groups = {
            "Group-Loser": "group",
            "Group-Winner": "group",
            "Independent": None,
        }
        weights = {
            "Group-Loser": 1,
            "Group-Winner": 2,
            "Independent": 0,
        }

        def builder_factory(_config, _overlay_file, name, _data, library, overlay):
            overlay_object = SimpleNamespace(mapping_name=name, keys=[], suppress=suppressions[name], group=groups[name], weight=weights[name])
            return SimpleNamespace(
                overlay=overlay_object,
                builders=[],
                found_items=[item],
                limit=None,
                display_filters=lambda: None,
            )

        monkeypatch.setattr("modules.overlays.CollectionBuilder", builder_factory)
        overlay_file = SimpleNamespace(overlays={name: {} for name in overlay_names})
        library = MagicMock(overlay_files=[overlay_file])
        library.get_item_display_title.return_value = "Test Movie"
        overlays = make_overlays(library=library)

        key_to_overlays, _ = overlays.compile_overlays()

        assert key_to_overlays[item.ratingKey][1] == ["Group-Winner", "Independent"]

    def test_new_group_winner_suppresses_after_previous_winner_is_removed(self, monkeypatch):
        test_logger = FakeLogger()
        test_logger.separating_character = "="
        monkeypatch.setattr("modules.overlays.logger", test_logger)
        item = SimpleNamespace(ratingKey=1)
        overlay_names = ["Group-Loser", "Group-Winner", "Winner-Suppressor", "Target"]
        suppressions = {
            "Group-Loser": ["Target"],
            "Group-Winner": [],
            "Winner-Suppressor": ["Group-Winner"],
            "Target": [],
        }
        groups = {
            "Group-Loser": "group",
            "Group-Winner": "group",
            "Winner-Suppressor": None,
            "Target": None,
        }
        weights = {
            "Group-Loser": 1,
            "Group-Winner": 2,
            "Winner-Suppressor": 0,
            "Target": 0,
        }

        def builder_factory(_config, _overlay_file, name, _data, library, overlay):
            overlay_object = SimpleNamespace(mapping_name=name, keys=[], suppress=suppressions[name], group=groups[name], weight=weights[name])
            return SimpleNamespace(
                overlay=overlay_object,
                builders=[],
                found_items=[item],
                limit=None,
                display_filters=lambda: None,
            )

        monkeypatch.setattr("modules.overlays.CollectionBuilder", builder_factory)
        overlay_file = SimpleNamespace(overlays={name: {} for name in overlay_names})
        library = MagicMock(overlay_files=[overlay_file])
        library.get_item_display_title.return_value = "Test Movie"
        overlays = make_overlays(library=library)

        key_to_overlays, _ = overlays.compile_overlays()

        assert key_to_overlays[item.ratingKey][1] == ["Group-Loser", "Winner-Suppressor"]


class TestScanOverlayBackupExtensions:
    """Covers the listdir-snapshot helper that replaced up to 3 os.path.exists() calls per item
    in run_overlays' per-item loop - see the perf-profiling project's steady-state findings."""

    def test_empty_directory_returns_empty_dict(self, tmp_path):
        o = make_overlays()
        o.library.overlay_backup = str(tmp_path)
        assert o._scan_overlay_backup_extensions() == {}

    def test_single_backup_file_found(self, tmp_path):
        o = make_overlays()
        o.library.overlay_backup = str(tmp_path)
        (tmp_path / "12345.png").write_bytes(b"fake")
        result = o._scan_overlay_backup_extensions()
        assert result == {"12345": {".png"}}

    def test_multiple_ratingkeys_each_tracked_separately(self, tmp_path):
        o = make_overlays()
        o.library.overlay_backup = str(tmp_path)
        (tmp_path / "111.png").write_bytes(b"fake")
        (tmp_path / "222.jpg").write_bytes(b"fake")
        (tmp_path / "333.webp").write_bytes(b"fake")
        result = o._scan_overlay_backup_extensions()
        assert result == {"111": {".png"}, "222": {".jpg"}, "333": {".webp"}}

    def test_same_ratingkey_multiple_formats_all_tracked(self, tmp_path):
        # Shouldn't normally happen, but the original per-format exists() code removed all matches, not just the highest-precedence one - the replacement must too.
        o = make_overlays()
        o.library.overlay_backup = str(tmp_path)
        (tmp_path / "999.png").write_bytes(b"fake")
        (tmp_path / "999.jpg").write_bytes(b"fake")
        result = o._scan_overlay_backup_extensions()
        assert result == {"999": {".png", ".jpg"}}

    def test_non_backup_files_ignored(self, tmp_path):
        o = make_overlays()
        o.library.overlay_backup = str(tmp_path)
        (tmp_path / "12345.png").write_bytes(b"fake")
        (tmp_path / "readme.txt").write_bytes(b"fake")
        (tmp_path / "12345.tmp").write_bytes(b"fake")
        result = o._scan_overlay_backup_extensions()
        assert result == {"12345": {".png"}}

    def test_extension_matching_is_exact_case(self, tmp_path):
        # os.path.exists() on a case-sensitive filesystem never matched "12345.PNG" against ".png" - the replacement must not become case-insensitive and start matching it.
        o = make_overlays()
        o.library.overlay_backup = str(tmp_path)
        (tmp_path / "12345.PNG").write_bytes(b"fake")
        result = o._scan_overlay_backup_extensions()
        assert result == {}


class TestMDBListPrefetch:
    @pytest.mark.parametrize("source", ["silo_imdb_rating", "silo_tmdb_rating", "silo_tomatoes_rating", "silo_tomatoesaudience_rating", "silo_user_rating"])
    @pytest.mark.parametrize("modifier", ["", "%", "#", "/"])
    @pytest.mark.parametrize("level", ["movie", "show", "season", "episode"])
    def test_silo_rating_placeholders_are_recognized_by_text_renderer(self, source, modifier, level):
        from modules.overlay import vars_by_type

        text = f"<<{source}{modifier}>>"
        assert get_text_variables(text, level) == {source}
        assert f"{source}{modifier}" in vars_by_type[level]

    def test_text_variables_are_parsed_when_overlay_is_compiled(self):
        assert get_text_variables("IMDb: <<mdb_imdb_rating#>> / <<tmdb_rating>>", "movie") == {"mdb_imdb_rating", "tmdb_rating"}

    def test_prefetches_only_items_with_mdblist_text(self):
        o = make_overlays(cache=None)
        mdb_item = SimpleNamespace(ratingKey=1)
        tmdb_item = SimpleNamespace(ratingKey=2)
        key_to_overlays = {
            1: (mdb_item, ["mdb"]),
            2: (tmdb_item, ["tmdb"]),
        }
        properties = {
            "mdb": SimpleNamespace(variables={"mdb_tomatoes_rating"}),
            "tmdb": SimpleNamespace(variables={"tmdb_rating"}),
        }

        o._prefetch_mdblist(key_to_overlays, properties)

        o.library.prefetch_mdblist.assert_called_once_with([mdb_item])

    def test_skips_items_when_all_mdblist_values_are_fresh(self):
        cache = MagicMock()
        cache.query_overlay_value_cache.return_value = ("7.5", False)
        o = make_overlays(cache=cache)
        item = SimpleNamespace(ratingKey=1)

        o._prefetch_mdblist(
            {1: (item, ["mdb"])},
            {"mdb": SimpleNamespace(variables={"mdb_imdb_rating"})},
        )

        o.library.prefetch_mdblist.assert_not_called()

    def test_prefetches_item_when_any_mdblist_value_is_missing(self):
        cache = MagicMock()
        cache.query_overlay_value_cache.side_effect = [("7.5", False), (None, None)]
        o = make_overlays(cache=cache)
        item = SimpleNamespace(ratingKey=1)

        o._prefetch_mdblist(
            {1: (item, ["mdb"])},
            {"mdb": SimpleNamespace(variables={"mdb_imdb_rating", "mdb_tmdb_rating"})},
        )

        o.library.prefetch_mdblist.assert_called_once_with([item])


class TestIMDbRatingPrefetch:
    def test_batches_items_whose_overlay_uses_imdb_rating(self):
        o = make_overlays(cache=None)
        imdb_item = SimpleNamespace(ratingKey=1)
        tmdb_item = SimpleNamespace(ratingKey=2)
        key_to_overlays = {
            1: (imdb_item, ["imdb"]),
            2: (tmdb_item, ["tmdb"]),
        }
        properties = {
            "imdb": SimpleNamespace(variables={"imdb_rating"}),
            "tmdb": SimpleNamespace(variables={"tmdb_rating"}),
        }

        o._prefetch_imdb_ratings(key_to_overlays, properties)

        o.library.prefetch_imdb.assert_called_once_with([imdb_item], ratings=True)

    def test_skips_items_when_the_overlay_value_is_fresh(self):
        cache = MagicMock()
        cache.query_overlay_value_cache.return_value = ("8.1", False)
        o = make_overlays(cache=cache)
        item = SimpleNamespace(ratingKey=1)

        o._prefetch_imdb_ratings({1: (item, ["imdb"])}, {"imdb": SimpleNamespace(variables={"imdb_rating"})})

        o.library.prefetch_imdb.assert_not_called()

    def test_does_not_treat_mdb_imdb_rating_as_a_direct_imdb_lookup(self):
        o = make_overlays(cache=None)

        o._prefetch_imdb_ratings({1: (SimpleNamespace(ratingKey=1), ["mdb"])}, {"mdb": SimpleNamespace(variables={"mdb_imdb_rating"})})

        o.library.prefetch_imdb.assert_not_called()


class TestMDBListBulkPrefetch:
    def test_one_thousand_overlay_items_use_ten_requests(self):
        items = [SimpleNamespace(ratingKey=i) for i in range(1000)]
        mdblist = MDBList.__new__(MDBList)
        mdblist.cache = None
        mdblist.expiration = 60
        mdblist.limit = False
        mdblist._run_cache = {}

        def batch_response(url, json_data):
            return (
                [
                    {
                        "id": media_id,
                        "title": f"Movie {media_id}",
                        "released": None,
                        "released_digital": None,
                    }
                    for media_id in json_data["ids"]
                ],
                {},
            )

        mdblist._request = MagicMock(side_effect=batch_response)
        library = Plex.__new__(Plex)
        library.config = SimpleNamespace(MDBList=mdblist)
        library.is_movie = True
        library.is_show = False
        library.get_ids = MagicMock(side_effect=lambda item: (item.ratingKey + 1000, None, None))
        o = make_overlays(cache=None, library=library)

        o._prefetch_mdblist(
            {item.ratingKey: (item, ["rating"]) for item in items},
            {"rating": SimpleNamespace(variables={"mdb_tomatoes_rating"})},
        )

        assert mdblist._request.call_count == 10
        assert [len(call.kwargs["json_data"]["ids"]) for call in mdblist._request.call_args_list] == [100] * 10


class TestRemoveOverlay:
    @pytest.fixture
    def overlay(self):
        o = make_overlays()
        o.library.find_item_assets.return_value = (None, None, None, None, None, None)
        o.library.item_posters.return_value = "/path/to/poster.jpg"
        return o

    def test_removes_label_via_edit_tags(self, overlay, monkeypatch):
        monkeypatch.setattr("modules.overlays.logger", FakeLogger())
        item = MagicMock()
        overlay.library.item_labels.return_value = [SimpleNamespace(tag="Overlay")]
        overlay.remove_overlay(item, "Test Item", "Overlay", ["/tmp/poster.png"])
        overlay.library.edit_tags.assert_called_once_with("label", item, remove_tags=["Overlay"], do_print=False)

    @pytest.mark.parametrize("server_error", ["Plex returned HTTP 502 after 3 upload attempts", "Silo Error: images/apply returned 500"])
    def test_failed_restore_keeps_overlay_label_and_backup(self, overlay, monkeypatch, tmp_path, server_error):

        test_logger = MagicMock()
        monkeypatch.setattr("modules.overlays.logger", test_logger)
        backup = tmp_path / "poster.png"
        backup.write_bytes(b"original poster")
        overlay.library.upload_poster.side_effect = Failed(server_error)

        overlay.remove_overlay(MagicMock(), "Test Item", "Overlay", [str(backup)])

        overlay.library.edit_tags.assert_not_called()
        assert backup.read_bytes() == b"original poster"
        test_logger.stacktrace.assert_not_called()
        assert "Test Item" in test_logger.error.call_args.args[0]

    def test_handles_missing_assets_gracefully(self, overlay, monkeypatch):
        monkeypatch.setattr("modules.overlays.logger", FakeLogger())
        overlay.library.find_item_assets.side_effect = Failed("not found")
        overlay.library.item_posters.side_effect = Failed("not found")
        item = MagicMock()
        overlay.remove_overlay(item, "Test", "Overlay", ["/nonexistent"])
        overlay.library.edit_tags.assert_not_called()


class NoMembershipList(list):
    def __contains__(self, value):
        raise AssertionError("Overlay compilation must not scan the ordered key list")


@pytest.mark.parametrize("limit", [None, 3])
def test_compile_overlay_keys_preserves_order_and_duplicates_count_toward_limit(monkeypatch, limit):
    test_logger = FakeLogger()
    test_logger.separating_character = "="
    monkeypatch.setattr("modules.overlays.logger", test_logger)
    overlay_object = SimpleNamespace(mapping_name="Test", keys=NoMembershipList([2]), suppress=[], group=None, weight=0)
    items = [SimpleNamespace(ratingKey=key, title=str(key)) for key in [2, 1, 2, 3]]
    builder = SimpleNamespace(overlay=overlay_object, builders=[], found_items=items, limit=limit, display_filters=lambda: None)
    monkeypatch.setattr("modules.overlays.CollectionBuilder", lambda *args, **kwargs: builder)
    library = MagicMock(overlay_files=[SimpleNamespace(overlays={"Test": {}})])
    library.get_item_display_title.side_effect = lambda item: item.title
    overlays = make_overlays(library=library)

    key_to_overlays, properties = overlays.compile_overlays()

    expected = [2, 1] if limit else [2, 1, 3]
    assert list(properties["Test"].keys) == expected
    assert list(key_to_overlays) == expected
    assert all(names == ["Test"] for _, names in key_to_overlays.values())


def test_compile_large_overlay_does_not_scan_ordered_key_list(monkeypatch):
    test_logger = FakeLogger()
    test_logger.separating_character = "="
    monkeypatch.setattr("modules.overlays.logger", test_logger)
    count = 80_000
    items = [SimpleNamespace(ratingKey=key, title=str(key)) for key in range(count)]
    overlay_object = SimpleNamespace(mapping_name="Large", keys=NoMembershipList(), suppress=[], group=None, weight=0)
    builder = SimpleNamespace(overlay=overlay_object, builders=[], found_items=items, limit=None, display_filters=lambda: None)
    monkeypatch.setattr("modules.overlays.CollectionBuilder", lambda *args, **kwargs: builder)
    library = MagicMock(overlay_files=[SimpleNamespace(overlays={"Large": {}})])
    library.get_item_display_title.side_effect = lambda item: item.title
    overlays = make_overlays(library=library)

    key_to_overlays, properties = overlays.compile_overlays()

    assert list(properties["Large"].keys) == list(range(count))
    assert list(key_to_overlays) == list(range(count))


class TestOverlayText:
    """_overlay_text returns the text an overlay shows, which the render decision compares with the saved text."""

    @pytest.fixture(autouse=True)
    def _logger(self, monkeypatch):
        monkeypatch.setattr("modules.overlays.logger", FakeLogger())

    @staticmethod
    def _overlays(rating=None, error=None):
        library = MagicMock()
        if error:
            library.fetch_overlay_value.side_effect = error
        else:
            library.fetch_overlay_value.return_value = rating
        return make_overlays(library=library)

    @pytest.mark.parametrize("rating", [6.751, 6.758, 6.7])
    def test_rating_changes_below_the_shown_precision_give_the_same_text(self, rating):
        text_overlay = SimpleNamespace(name="text(<<tmdb_rating%>>%)", level="movie")
        assert self._overlays(rating)._overlay_text(SimpleNamespace(), "Movie", text_overlay) == "67%"

    def test_rating_change_that_shows_gives_new_text(self):
        text_overlay = SimpleNamespace(name="text(<<imdb_rating>>)", level="movie")
        assert self._overlays(7.3)._overlay_text(SimpleNamespace(), "Movie", text_overlay) == "7.3"
        assert self._overlays(7.4)._overlay_text(SimpleNamespace(), "Movie", text_overlay) == "7.4"

    def test_missing_rating_fails(self):
        text_overlay = SimpleNamespace(name="text(<<mdb_tomatoes_rating%>>%)", level="movie")
        with pytest.raises(Failed, match="No 'mdb_tomatoes_rating' found for 'Movie'"):
            self._overlays(None)._overlay_text(SimpleNamespace(), "Movie", text_overlay)

    def test_rating_lookup_error_fails(self):
        text_overlay = SimpleNamespace(name="text(<<tmdb_rating>>)", level="movie")
        with pytest.raises(Failed):
            self._overlays(error=Failed("TMDb Error"))._overlay_text(SimpleNamespace(), "Movie", text_overlay)

    def test_plex_attribute(self):
        text_overlay = SimpleNamespace(name="text(<<user_rating>>/10)", level="movie")
        assert self._overlays()._overlay_text(SimpleNamespace(userRating=6.4), "Movie", text_overlay) == "6.4/10"

    def test_missing_plex_attribute_fails(self):
        text_overlay = SimpleNamespace(name="text(<<user_rating>>)", level="movie")
        with pytest.raises(Failed):
            self._overlays()._overlay_text(SimpleNamespace(userRating=None), "Movie", text_overlay)

    def test_static_text(self):
        text_overlay = SimpleNamespace(name="text(EN)", level="movie")
        assert self._overlays()._overlay_text(SimpleNamespace(), "Movie", text_overlay) == "EN"

    def test_values_are_not_written_to_the_value_cache(self):
        overlays = self._overlays(7.3)
        text_overlay = SimpleNamespace(name="text(<<runtime>> min <<imdb_rating>>)", level="movie")
        assert overlays._overlay_text(SimpleNamespace(duration=5_400_000), "Movie", text_overlay) == "90 min 7.3"
        overlays.cache.update_overlay_value_cache.assert_not_called()


@pytest.mark.parametrize("kind", ["plex", "jellyfin", "emby"])
@pytest.mark.parametrize("level", ["movie", "episode"])
@pytest.mark.parametrize("mod,expected", [("", "12000"), ("H", "24000"), ("L", "6000")])
def test_bitrate_text_uses_server_sources(kind, level, mod, expected):
    from modules.mediabrowser import MediaBrowserItem
    from tests.server_fakes import browser_library as _library

    if kind == "plex":
        library = Plex.__new__(Plex)
        item = SimpleNamespace(media=[SimpleNamespace(bitrate=rate) for rate in (12000, 24000, 6000)])
    else:
        library = _library(MagicMock(), kind=kind)
        item = MediaBrowserItem({"Id": "one", "Type": "Movie" if level == "movie" else "Episode", "Name": "Movie", "MediaSources": [{"Bitrate": rate} for rate in (12000000, 24000000, 6000000)]}, library)
    text_overlay = SimpleNamespace(name=f"text(<<bitrate{mod}>>)", level=level)
    assert make_overlays(library=library)._overlay_text(item, "Movie", text_overlay) == expected


@pytest.mark.parametrize("kind", ["plex", "jellyfin", "emby"])
def test_missing_bitrate_is_an_overlay_warning(kind):
    from modules.mediabrowser import MediaBrowserItem
    from tests.server_fakes import browser_library as _library

    if kind == "plex":
        library = Plex.__new__(Plex)
        item = SimpleNamespace(media=[SimpleNamespace(bitrate=value) for value in (None, "bad", True)])
    else:
        library = _library(MagicMock(), kind=kind)
        item = MediaBrowserItem({"Id": "one", "Type": "Movie", "MediaSources": [{}, {"Bitrate": None}, {"Bitrate": "bad"}, {"Bitrate": True}]}, library)
    text_overlay = SimpleNamespace(name="text(<<bitrateH>>)", level="movie")
    with pytest.raises(Failed, match="No 'bitrate' found"):
        make_overlays(library=library)._overlay_text(item, "Movie", text_overlay)


def test_bitrate_loads_missing_native_sources():
    from modules.mediabrowser import MediaBrowserItem
    from tests.server_fakes import browser_library as _library

    library = _library(MagicMock())
    item = MediaBrowserItem({"Id": "one", "Type": "Movie"}, library)
    library._item_detail = MagicMock(return_value={"Id": "one", "Type": "Movie", "MediaSources": [{"Bitrate": 12000500}]})
    text_overlay = SimpleNamespace(name="text(<<bitrate>>)", level="movie")
    overlays = make_overlays(library=library)
    assert overlays._overlay_text(item, "Movie", text_overlay) == "12000"
    assert overlays._overlay_text(item, "Movie", text_overlay) == "12000"
    # The detail read may be served from the persistent native response cache.
    library._item_detail.assert_called_once_with("one", force=False)


def test_overlay_runs_request_each_show_once_and_sort_by_its_current_title(tmp_path, monkeypatch):
    monkeypatch.setattr("modules.overlays.logger", FakeLogger())
    server = FakePlexMetadata({1: {"title": "One", "titleSort": "A", "locations": ["/tv/One"]}, 2: {"title": "Two", "titleSort": "B", "locations": ["/tv/Two"]}})
    items = [server.item(Episode, key * 100 + number, key, parentIndex="1", index=str(number)) for number in (2, 1) for key in (2, 1)]
    items += [server.item(Season, key * 10, key, index="1") for key in (2, 1)]
    library = make_plex(is_movie=False, is_show=True, asset_directory=[], asset_folders=True, asset_depth=0, create_asset_folders=False, overlay_backup=str(tmp_path))
    library.remove_overlays = library.reapply_overlays = library.assets_for_all = library.is_music = library.reset_overlays = False
    library.plex_bulk_edit_batch_size = 0
    library.Plex.listFilterChoices.return_value = []
    library.search = MagicMock(return_value=[])
    library.bulk_reload = MagicMock()
    library.reload = MagicMock()
    library.item_labels = MagicMock(return_value=[])
    # Ends each item once its assets were looked up, before anything is rendered.
    library.check_image_for_overlay = MagicMock(side_effect=Failed("no image"))
    overlays = make_overlays(library=library, cache=None)
    overlay = SimpleNamespace(name="blur(2)", mapping_name="Blur", variables=[], updated=False, queue_name=None, image=None, get_overlay_compare=lambda: "hash")
    overlays.compile_overlays = lambda target_keys=None: ({item.ratingKey: (item, ["Blur"]) for item in items}, {"Blur": overlay})

    def run():
        server.requests.clear()
        library.reload.reset_mock()
        overlays.run_overlays()
        assert library.parent_items is None
        return [call.args[0].ratingKey for call in library.reload.call_args_list]

    assert run() == [101, 102, 10, 201, 202, 20]
    assert sorted(server.requests) == [1, 2]

    server.parents[1]["titleSort"] = "C"
    assert run() == [201, 202, 20, 101, 102, 10]
    assert sorted(server.requests) == [1, 2]

    del server.parents[1]
    with pytest.raises(NotFound):
        overlays.run_overlays()
    assert library.parent_items is None
