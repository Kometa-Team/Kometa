"""Tests for modules/operations.py -- focused on _should_be_deleted / delete_collections.

Issue #3168: When run_order puts operations before collections, library.collections is always
empty at the time delete_collections runs.  The old code checked
    col_in.title in self.library.collections
so every managed collection appeared "unconfigured" and was deleted.

Fix: use self.library.collection_names (pre-populated from YAML before the run_order loop).
"""

from collections import Counter
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest
from plexapi.video import Episode, Season

import modules.builder  # noqa: F401 -- pre-import to break plex<->builder circular import
import modules.operations as ops_module

# util.logger is None until Kometa initialises its logger; patch it for tests.
ops_module.logger = MagicMock()

from modules.imdb import IMDb  # noqa: E402 -- must follow logger patch above
from modules.mdblist import MDBList  # noqa: E402 -- must follow logger patch above
from modules.operations import SHOW_OPERATION_RELOAD_EXCLUDE_ELEMENTS, Operations, _configured_collection_name_aliases, _image_operation_summary_rows  # noqa: E402 -- must follow logger patch above
from modules.overlays import Overlays  # noqa: E402 -- must follow logger patch above
from modules.plex import Plex  # noqa: E402 -- must follow logger patch above
from tests.factories import make_offline_imdb  # noqa: E402 -- must follow logger patch above

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def make_ops(collections, collection_names):
    """Return a minimal Operations instance with mocked config and library."""
    library = MagicMock()
    library.collections = list(collections)
    library.collection_names = list(collection_names)
    ops = Operations(config=MagicMock(), library=library)
    return ops


def make_col(title, childCount=5, smart=False):
    """Return a minimal mock Plex collection object."""
    col = MagicMock()
    col.title = title
    col.childCount = childCount
    col.smart = smart
    return col


def test_image_operation_summary_pivots_results_by_source_type_and_level():
    counts = Counter(
        {
            ("Reset", "TMDb", "Poster", "Episode", "Updated"): 11077,
            ("Reset", "TMDb", "Poster", "Episode", "Missing"): 318,
            ("Reset", "TMDb", "Poster", "Season", "Updated"): 923,
            ("Reset", "TMDb", "Poster", "Season", "Missing"): 6,
            ("Lock", "Plex", "Poster", "Item", "Updated"): 2,
        }
    )

    assert _image_operation_summary_rows(counts) == [
        ("Lock", "Plex", "Poster", "Item", 2, 0, 0, 0),
        ("Reset", "TMDb", "Poster", "Episode", 11077, 0, 318, 0),
        ("Reset", "TMDb", "Poster", "Season", 923, 0, 6, 0),
    ]


class TestMDBListPrefetch:
    def test_delegates_enabled_mdblist_operations_to_library(self):
        items = [SimpleNamespace(ratingKey=1)]
        library = make_mass_edit_library(items, mass_critic_rating_update=["mdb_imdb"])
        config = MagicMock()
        config.MDBList.limit = False

        Operations(config=config, library=library)._prefetch_mdblist(items)

        library.prefetch_mdblist.assert_called_once_with(items)

    def test_does_not_prefetch_without_an_mdblist_operation(self):
        items = [SimpleNamespace(ratingKey=1)]
        library = make_mass_edit_library(items, mass_critic_rating_update=["tmdb"])
        config = MagicMock()
        config.MDBList.limit = False

        Operations(config=config, library=library)._prefetch_mdblist(items)
        library.prefetch_mdblist.assert_not_called()

    def test_stops_prefetching_after_limit_is_reached(self):
        items = [SimpleNamespace(ratingKey=1), SimpleNamespace(ratingKey=2)]
        library = make_mass_edit_library(items, mass_originally_available_update=["mdb"])
        config = MagicMock()
        config.MDBList.limit = True

        Operations(config=config, library=library)._prefetch_mdblist(items)

        library.prefetch_mdblist.assert_not_called()

    def test_one_thousand_items_use_ten_bulk_requests(self):
        items = [SimpleNamespace(ratingKey=i) for i in range(1000)]
        library = make_mass_edit_library(items, mass_user_rating_update=["mdb"])
        config = MagicMock()
        config.MDBList = MDBList.__new__(MDBList)
        config.MDBList.cache = None
        config.MDBList.limit = False
        config.MDBList._run_cache = {}
        config.MDBList._request = MagicMock(return_value=([], {}))
        real_library = Plex.__new__(Plex)
        real_library.config = config
        real_library.is_movie = True
        real_library.is_show = False
        real_library.get_ids = MagicMock(side_effect=[(i, None, None) for i in range(1000)])
        for name in (
            "mass_user_rating_update",
            "mass_critic_rating_update",
            "mass_audience_rating_update",
            "mass_content_rating_update",
            "mass_originally_available_update",
            "mass_added_at_update",
        ):
            setattr(real_library, name, getattr(library, name))

        Operations(config=config, library=real_library)._prefetch_mdblist(items)

        assert config.MDBList._request.call_count == 10

    def test_operations_and_overlays_share_run_cache_without_persistent_cache(self):
        items = [SimpleNamespace(ratingKey=1), SimpleNamespace(ratingKey=2)]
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
        config = SimpleNamespace(MDBList=mdblist)
        library = Plex.__new__(Plex)
        library.config = config
        library.is_movie = True
        library.is_show = False
        library.get_ids = MagicMock(side_effect=lambda item: (item.ratingKey + 100, None, None))
        library.mass_audience_rating_update = ["mdb"]
        library.mass_critic_rating_update = None
        library.mass_user_rating_update = None
        library.mass_content_rating_update = None
        library.mass_originally_available_update = None
        library.mass_added_at_update = None

        Operations(config=config, library=library)._prefetch_mdblist(items)
        assert mdblist._request.call_count == 1

        overlays = Overlays.__new__(Overlays)
        overlays.cache = None
        overlays.library = library
        overlays._prefetch_mdblist(
            {
                1: (items[0], ["rating"]),
                2: (items[1], ["rating"]),
            },
            {"rating": SimpleNamespace(variables={"mdb_tomatoes_rating"})},
        )

        assert mdblist._request.call_count == 1


class TestIMDbPrefetch:
    def test_batches_imdb_mass_ratings_and_genres(self):
        items = [SimpleNamespace(ratingKey=1), SimpleNamespace(ratingKey=2)]
        library = make_mass_edit_library(items, mass_critic_rating_update=["imdb"], mass_genre_update=["imdb", "tmdb"])

        Operations(config=MagicMock(), library=library)._prefetch_imdb(items)

        library.prefetch_imdb.assert_called_once_with(items, ratings=True, genres=True)

    def test_skips_when_imdb_is_not_a_mass_source(self):
        items = [SimpleNamespace(ratingKey=1)]
        library = make_mass_edit_library(items, mass_critic_rating_update=["tmdb"], mass_genre_update=["omdb"])

        Operations(config=MagicMock(), library=library)._prefetch_imdb(items)

        library.prefetch_imdb.assert_not_called()

    def test_ratings_only_does_not_request_genres(self):
        items = [SimpleNamespace(ratingKey=1)]
        library = make_mass_edit_library(items, mass_user_rating_update=["imdb"])

        Operations(config=MagicMock(), library=library)._prefetch_imdb(items)

        library.prefetch_imdb.assert_called_once_with(items, ratings=True, genres=False)


# ---------------------------------------------------------------------------
# Regression: demonstrate the bug that existed before the fix
# ---------------------------------------------------------------------------


def test_configured_check_pre_fix_uses_wrong_attribute():
    """Pre-fix regression: the broken code checked col.title in library.collections
    (populated during the collection run) rather than library.collection_names
    (pre-populated before run_order).

    When operations runs before collections -- the user's run_order -- library.collections
    is always empty, so every managed collection appears unconfigured → deleted.

    This test replicates the broken logic inline to prove the flaw.
    """
    collection_names = ["SAG Award Winners"]
    collections = []  # always empty when operations runs first
    configured_in = False  # user setting: delete unconfigured collections

    # Broken logic (old line 99):
    is_configured_broken = "SAG Award Winners" in collections  # False (wrong: it IS configured)
    configured_check_broken = configured_in == is_configured_broken  # False == False → True (DELETE!)

    # Demonstrate the fix would work: when the code checks collection_names
    # (the actual configured list), the collection is correctly identified
    # as configured and NOT deleted.
    is_configured_fixed = "SAG Award Winners" in collection_names  # True
    configured_check_fixed = configured_in == is_configured_fixed  # False == True → False (keep)

    assert configured_check_broken, "Bug not reproduced: broken code should trigger delete for a configured collection " "when library.collections is empty"
    assert not configured_check_fixed, "Fix verification: collection_names check should keep configured collections"


# ---------------------------------------------------------------------------
# Core fix: _should_be_deleted uses library.collection_names
# ---------------------------------------------------------------------------


def test_all_none_never_deletes():
    """Safety guard: when all criteria are None, nothing is deleted."""
    ops = make_ops(collections=[], collection_names=[])
    col = make_col("Any Collection")
    assert ops._should_be_deleted(col, [], None, None, None) is False


def test_configured_false_collection_in_names_not_deleted():
    """configured=False + collection IS in collection_names → keep (not unconfigured).

    This is the primary fix for #3168.  Before the fix, library.collections was empty
    so is_configured was always False, causing the delete to fire.
    """
    ops = make_ops(collections=[], collection_names=["SAG Award Winners"])
    col = make_col("SAG Award Winners")
    result = ops._should_be_deleted(col, ["Kometa"], configured_in=False, managed_in=None, less_in=None)
    assert result is False, "Configured collection must NOT be deleted"


def test_configured_false_collection_not_in_names_deleted():
    """configured=False + collection NOT in collection_names → delete (genuinely unconfigured)."""
    ops = make_ops(collections=[], collection_names=["SAG Award Winners"])
    col = make_col("Stale Old Collection")
    result = ops._should_be_deleted(col, ["Kometa"], configured_in=False, managed_in=None, less_in=None)
    assert result is True, "Unconfigured collection should be deleted"


def test_configured_true_collection_in_names_deleted():
    """configured=True means 'delete configured collections' -- inverse of the common case."""
    ops = make_ops(collections=[], collection_names=["SAG Award Winners"])
    col = make_col("SAG Award Winners")
    result = ops._should_be_deleted(col, ["Kometa"], configured_in=True, managed_in=None, less_in=None)
    assert result is True


def test_configured_true_collection_not_in_names_not_deleted():
    """configured=True + collection NOT in names → keep (not configured, user wants to delete configured)."""
    ops = make_ops(collections=[], collection_names=["SAG Award Winners"])
    col = make_col("Manual Collection")
    result = ops._should_be_deleted(col, [], configured_in=True, managed_in=None, less_in=None)
    assert result is False


def test_configured_false_case_only_title_difference_not_deleted():
    """Men in Black in the config and Men In Black on Plex are the same collection (#4052)."""
    ops = make_ops(collections=[], collection_names=[])
    col = make_col("Men In Black")
    result = ops._should_be_deleted(col, ["Kometa"], configured_in=False, managed_in=None, less_in=None, configured_names={"Men in Black"})
    assert result is False, "A title that differs only by letter case is configured and must not be deleted"


def test_configured_true_case_only_title_difference_not_deleted():
    """configured=True stays an exact match so a case-only Plex title difference is not deleted."""
    ops = make_ops(collections=[], collection_names=["Men in Black"])
    col = make_col("Men In Black")
    result = ops._should_be_deleted(col, ["Kometa"], configured_in=True, managed_in=None, less_in=None)
    assert result is False, "configured: true must keep exact-case matching and not delete case-only differences"


def test_configured_false_title_differing_by_more_than_case_deleted():
    """A different title is still unconfigured when configured=False."""
    ops = make_ops(collections=[], collection_names=["Men in Black"])
    col = make_col("Men in Black II")
    result = ops._should_be_deleted(col, ["Kometa"], configured_in=False, managed_in=None, less_in=None)
    assert result is True, "A title that differs by more than letter case is still deleted"


# ---------------------------------------------------------------------------
# managed flag
# ---------------------------------------------------------------------------


def test_managed_true_deletes_kometa_label():
    """managed=True → delete collections labelled Kometa."""
    ops = make_ops(collections=[], collection_names=[])
    col = make_col("Managed Collection")
    assert ops._should_be_deleted(col, ["Kometa"], configured_in=None, managed_in=True, less_in=None) is True


def test_managed_true_deletes_pmm_label():
    """managed=True also matches the legacy PMM label."""
    ops = make_ops(collections=[], collection_names=[])
    col = make_col("PMM Collection")
    assert ops._should_be_deleted(col, ["PMM"], configured_in=None, managed_in=True, less_in=None) is True


def test_managed_true_keeps_unmanaged():
    """managed=True does not touch collections without a Kometa/PMM label."""
    ops = make_ops(collections=[], collection_names=[])
    col = make_col("Manual Collection")
    assert ops._should_be_deleted(col, [], configured_in=None, managed_in=True, less_in=None) is False


def test_managed_false_deletes_unmanaged():
    """managed=False → delete collections with no Kometa/PMM label."""
    ops = make_ops(collections=[], collection_names=[])
    col = make_col("Manual Collection")
    assert ops._should_be_deleted(col, [], configured_in=None, managed_in=False, less_in=None) is True


def test_managed_false_keeps_kometa():
    """managed=False does not touch Kometa-managed collections."""
    ops = make_ops(collections=[], collection_names=[])
    col = make_col("Managed Collection")
    assert ops._should_be_deleted(col, ["Kometa"], configured_in=None, managed_in=False, less_in=None) is False


# ---------------------------------------------------------------------------
# combined configured + managed (the real-world #3168 scenario)
# ---------------------------------------------------------------------------


def test_combined_managed_true_configured_false_keeps_configured_collection():
    """delete_collections: {configured: false, managed: true}

    A Kometa-managed collection that IS in collection_names must survive.
    Before the fix: library.collections was empty → is_configured=False →
    configured_check=True → all checks True → deleted incorrectly.
    After the fix:  library.collection_names has the title → is_configured=True →
    configured_check=False → not deleted.
    """
    ops = make_ops(collections=[], collection_names=["SAG Award Winners"])
    col = make_col("SAG Award Winners")
    result = ops._should_be_deleted(col, ["Kometa"], configured_in=False, managed_in=True, less_in=None)
    assert result is False, "Managed + configured collection must not be deleted by " "delete_collections: {configured: false, managed: true}"


def test_combined_managed_true_configured_false_deletes_unconfigured_collection():
    """delete_collections: {configured: false, managed: true}

    A Kometa-managed collection that is NOT in collection_names (stale/renamed) should be deleted.
    """
    ops = make_ops(collections=[], collection_names=["SAG Award Winners"])
    col = make_col("Spirit Best Feature Winners")  # old name, no longer in YAML
    result = ops._should_be_deleted(col, ["Kometa"], configured_in=False, managed_in=True, less_in=None)
    assert result is True, "Managed + unconfigured (stale) collection should be deleted"


# ---------------------------------------------------------------------------
# less (childCount threshold)
# ---------------------------------------------------------------------------


def test_less_deletes_small_collection():
    """less=5: collection with 3 items should be deleted."""
    ops = make_ops(collections=[], collection_names=[])
    col = make_col("Tiny Collection", childCount=3)
    assert ops._should_be_deleted(col, [], configured_in=None, managed_in=None, less_in=5) is True


def test_less_keeps_collection_at_threshold():
    """less=5: collection with exactly 5 items is NOT below the threshold → keep."""
    ops = make_ops(collections=[], collection_names=[])
    col = make_col("Threshold Collection", childCount=5)
    assert ops._should_be_deleted(col, [], configured_in=None, managed_in=None, less_in=5) is False


def test_less_keeps_large_collection():
    """less=5: collection with 10 items should be kept."""
    ops = make_ops(collections=[], collection_names=[])
    col = make_col("Big Collection", childCount=10)
    assert ops._should_be_deleted(col, [], configured_in=None, managed_in=None, less_in=5) is False


def test_less_none_childcount_treated_as_zero():
    """A collection with childCount=None is treated as 0 (< any positive less threshold)."""
    ops = make_ops(collections=[], collection_names=[])
    col = make_col("Empty Collection", childCount=None)
    assert ops._should_be_deleted(col, [], configured_in=None, managed_in=None, less_in=1) is True


# ---------------------------------------------------------------------------
# collection_names pre-populated vs collections (the timing mismatch)
# ---------------------------------------------------------------------------


def test_collection_names_used_not_collections():
    """Explicit proof that _should_be_deleted reads collection_names, not collections.

    Both lists are set explicitly to different values; the decision must match
    collection_names.
    """
    # collection_names says configured, collections says not (as it was during run)
    ops = make_ops(
        collections=[],  # empty -- as it is when ops runs first
        collection_names=["César Award Winners"],
    )
    col = make_col("César Award Winners")

    # If it incorrectly uses library.collections: is_configured=False → configured_check=True → DELETE
    # If it correctly uses library.collection_names: is_configured=True → configured_check=False → KEEP
    result = ops._should_be_deleted(col, ["Kometa"], configured_in=False, managed_in=True, less_in=None)
    assert result is False, "_should_be_deleted is reading library.collections instead of library.collection_names"


# ---------------------------------------------------------------------------
# delete_collections run-end statistics
# ---------------------------------------------------------------------------


def test_delete_collections_counts_successful_deletions_in_run_stats():
    """Library-operation deletions must be included in the run-end notification total."""
    collections = [make_col("Biopic Movies"), make_col("Musical Movies")]
    library = make_title_test_library([])
    library.name = "Movies"
    library.items_library_operation = False
    library.delete_collections = {"managed": True, "configured": None, "less": None, "ignore_empty_smart_collections": True}
    library.collection_names = []
    library.collection_files = []
    library.assets_for_all_collections = False
    library.stats = {"deleted": 0}
    library.get_all_collections.return_value = collections
    library.item_labels.return_value = [SimpleNamespace(tag="Kometa")]

    def delete_collection(_collection):
        library.stats["deleted"] += 1

    library.delete_collection.side_effect = delete_collection

    Operations(config=MagicMock(), library=library).run_operations()

    assert library.stats["deleted"] == 2
    assert library.delete_collection.call_count == 2


def _delete_collections_library(collections, delete_result=None, other_libraries=()):
    library = make_title_test_library([])
    library.name = "Movies"
    library.items_library_operation = False
    library.delete_collections = {"managed": True, "configured": None, "less": None, "ignore_empty_smart_collections": True}
    library.collection_names = []
    library.collection_files = []
    library.assets_for_all_collections = False
    library.show_unconfigured = True
    library.stats = {"deleted": 0}
    library.get_all_collections.return_value = collections
    library.item_labels.return_value = [SimpleNamespace(tag="Kometa")]
    library.delete_collection.return_value = delete_result
    library.collection_belongs_to_other_libraries.side_effect = lambda col: col.title in other_libraries
    return library


def test_delete_collections_reports_a_collection_kept_for_other_libraries(monkeypatch):
    """A Jellyfin or Emby collection shared with another library is kept, so it isn't logged as deleted (#3985)."""
    logged = []
    monkeypatch.setattr(ops_module, "logger", MagicMock(info=MagicMock(side_effect=lambda message="", *args, **kwargs: logged.append(str(message)))))
    library = _delete_collections_library([make_col("IMDb Popular")], delete_result=False)

    Operations(config=MagicMock(), library=library).run_operations()

    library.delete_collection.assert_called_once()
    # delete_collection logs that it kept the collection, so it isn't also reported as deleted.
    assert "IMDb Popular Deleted" not in logged


def test_delete_collections_skips_collections_holding_only_other_libraries_items(monkeypatch):
    """A Movies library neither deletes nor lists a collection that holds only TV items (#3985)."""
    logged = []
    monkeypatch.setattr(ops_module, "logger", MagicMock(info=MagicMock(side_effect=lambda message="", *args, **kwargs: logged.append(str(message)))))
    library = _delete_collections_library([make_col("Reality"), make_col("Biopic Movies")], other_libraries={"Reality"})
    library.delete_collections = {"managed": False, "configured": None, "less": None, "ignore_empty_smart_collections": True}
    library.item_labels.return_value = []

    Operations(config=MagicMock(), library=library).run_operations()

    assert [call.args[0].title for call in library.delete_collection.call_args_list] == ["Biopic Movies"]
    assert "Reality Deleted" not in logged


def test_unconfigured_listing_skips_collections_holding_only_other_libraries_items(monkeypatch):
    logged = []
    monkeypatch.setattr(ops_module, "logger", MagicMock(info=MagicMock(side_effect=lambda message="", *args, **kwargs: logged.append(str(message)))))
    library = _delete_collections_library([make_col("Reality"), make_col("Biopic Movies")], other_libraries={"Reality"})
    library.delete_collections = None

    Operations(config=MagicMock(), library=library).run_operations()

    library.delete_collection.assert_not_called()
    assert "Biopic Movies" in logged
    assert "Reality" not in logged
    assert "1 Unconfigured Collection" in logged


def _case_title_library(collections, configured):
    """Plex titles around ``Men in Black`` with ``delete_collections.configured`` set."""
    library = _delete_collections_library(collections)
    library.delete_collections = None if configured is None else {"managed": None, "configured": configured, "less": None, "ignore_empty_smart_collections": True}
    library.collection_names = ["Men in Black"]
    library.configured_collection_metadata_files = []
    return library


def test_unconfigured_listing_treats_case_only_titles_as_configured(monkeypatch):
    """Men In Black is configured as Men in Black, so the report lists only a title that really differs (#4052)."""
    logged = []
    monkeypatch.setattr(ops_module, "logger", MagicMock(info=MagicMock(side_effect=lambda message="", *args, **kwargs: logged.append(str(message)))))
    library = _case_title_library([make_col("Men In Black"), make_col("Men in Black II")], configured=None)

    Operations(config=MagicMock(), library=library).run_operations()

    library.delete_collection.assert_not_called()
    assert "Men in Black II" in logged
    assert "Men In Black" not in logged
    assert "1 Unconfigured Collection" in logged


def test_configured_false_deletes_only_titles_that_differ_by_more_than_case(monkeypatch):
    """configured: false keeps Men In Black and still deletes Men in Black II."""
    logged = []
    monkeypatch.setattr(ops_module, "logger", MagicMock(info=MagicMock(side_effect=lambda message="", *args, **kwargs: logged.append(str(message)))))
    library = _case_title_library([make_col("Men In Black"), make_col("Men in Black II")], configured=False)

    Operations(config=MagicMock(), library=library).run_operations()

    assert [call.args[0].title for call in library.delete_collection.call_args_list] == ["Men in Black II"]
    assert "Men In Black Deleted" not in logged
    assert "Men In Black" not in logged
    assert "Men in Black II Deleted" in logged


def test_configured_true_deletes_only_exact_title_and_lists_only_different_title(monkeypatch):
    """configured: true deletes exact Men in Black, keeps case-only Men In Black, and reports only Men in Black II."""
    logged = []
    monkeypatch.setattr(ops_module, "logger", MagicMock(info=MagicMock(side_effect=lambda message="", *args, **kwargs: logged.append(str(message)))))
    library = _case_title_library([make_col("Men in Black"), make_col("Men In Black"), make_col("Men in Black II")], configured=True)

    Operations(config=MagicMock(), library=library).run_operations()

    assert [call.args[0].title for call in library.delete_collection.call_args_list] == ["Men in Black"]
    assert "Men in Black Deleted" in logged
    assert "Men In Black Deleted" not in logged
    assert "Men In Black" not in logged
    assert "Men in Black II" in logged
    assert "Men in Black II Deleted" not in logged
    assert "1 Unconfigured Collection" in logged


def test_collection_operations_check_other_libraries_only_when_it_matters(monkeypatch):
    """The check reads each collection's members, so a delete_collections run that keeps everything doesn't make it."""
    monkeypatch.setattr(ops_module, "logger", MagicMock())
    library = _delete_collections_library([make_col("Biopic Movies")])
    library.show_unconfigured = False
    library.item_labels.return_value = []

    Operations(config=MagicMock(), library=library).run_operations()

    library.delete_collection.assert_not_called()
    library.collection_belongs_to_other_libraries.assert_not_called()


# ---------------------------------------------------------------------------
# remove_title_parentheses batching (run_operations / items_library_operation)
# ---------------------------------------------------------------------------


def make_item(rating_key, title, title_locked=False):
    """Return a minimal fake Plex item for run_operations()'s per-item loop."""
    return SimpleNamespace(
        ratingKey=rating_key,
        title=title,
        fields=[SimpleNamespace(name="title", locked=True)] if title_locked else [],
        locations=[],
    )


def make_title_test_library(items):
    """Return a MagicMock library that only exercises remove_title_parentheses inside
    run_operations() - every other items_library_operation feature is stubbed off,
    since a bare MagicMock returns truthy MagicMocks for anything not set explicitly
    and would otherwise fire unrelated code paths (Radarr/Sonarr, mass rating/genre
    updates, IMDb parental labels, delete_collections, etc.)."""
    library = MagicMock()
    items_by_key = {item.ratingKey: item for item in items}

    library.items_library_operation = True
    library.remove_title_parentheses = True
    library.is_movie = True
    library.is_show = False
    library.plex_bulk_edit_batch_size = None
    library.Radarr = None
    library.Sonarr = None
    library.delete_collections = None
    library.mass_collection_mode = None
    # These three are checked with "is not None", not truthiness, so False won't skip them.
    library.mass_episode_audience_rating_update = None
    library.mass_episode_critic_rating_update = None
    library.mass_episode_user_rating_update = None

    for flag in [
        "split_duplicates",
        "sync_watchlist_to_serializd",
        "update_blank_track_titles",
        "assets_for_all",
        "respect_ignore_ids",
        "mass_imdb_parental_labels",
        "mass_audience_rating_update",
        "mass_critic_rating_update",
        "mass_user_rating_update",
        "radarr_add_all_existing",
        "sonarr_add_all_existing",
        "mass_genre_update",
        "genre_mapper",
        "mass_content_rating_update",
        "content_rating_mapper",
        "mass_original_title_update",
        "mass_studio_update",
        "mass_poster_update",
        "mass_background_update",
        "mass_logo_update",
        "mass_square_art_update",
        "mass_originally_available_update",
        "mass_added_at_update",
        "radarr_remove_by_tag",
        "sonarr_remove_by_tag",
        "show_unmanaged",
        "show_unconfigured",
        "metadata_backup",
        "unused_assets_report",
        "label_operations",
    ]:
        setattr(library, flag, False)

    library.get_all.return_value = items
    library.reload.side_effect = lambda item, **_: item
    library.item_has_ignore_label.return_value = False
    library.collection_belongs_to_other_libraries.return_value = False
    library.get_ids.return_value = (None, None, None)
    library.load_list_from_cache.side_effect = lambda keys: [items_by_key[k] for k in keys]
    return library


class TestRemoveTitleParenthesesBatching:
    def test_silo_split_duplicates_is_disabled_during_configuration(self, monkeypatch):
        logger = MagicMock()
        monkeypatch.setattr(ops_module, "logger", logger)
        library = make_title_test_library([])
        library.server = SimpleNamespace(type_name="silo")
        from modules.native_metadata import configure_metadata_operations

        params = {"split_duplicates": True}
        configure_metadata_operations(params, "silo", logger)
        library.split_duplicates = params["split_duplicates"]

        Operations(config=MagicMock(), library=library).run_operations()

        logger.warning.assert_called_once_with("Config Warning: split_duplicates is not supported by silo: Silo grouping repair requires explicit file and target selections; skipping unsupported setting")
        logger.error.assert_not_called()
        library.search.assert_not_called()
        library.refresh_item_cache_and_mappings.assert_not_called()
        library.get_all.assert_called_once_with(target_keys=None)

    def test_split_duplicates_refreshes_items_and_mappings_before_item_operations(self):
        stale_item = make_item(1, "Split Show")
        stale_item.split = MagicMock()
        fresh_item = make_item(2, "Split Show")
        library = make_title_test_library([fresh_item])
        library.split_duplicates = True
        library.search.return_value = [stale_item]
        library.refresh_item_cache_and_mappings.return_value = [fresh_item]

        Operations(config=MagicMock(), library=library).run_operations()

        stale_item.split.assert_called_once_with()
        library.refresh_item_cache_and_mappings.assert_called_once_with()
        library.reload.assert_called_once_with(fresh_item)
        library.get_all.assert_not_called()

    def test_split_duplicates_does_not_refresh_when_plex_finds_none(self):
        library = make_title_test_library([])
        library.split_duplicates = True
        library.search.return_value = []

        Operations(config=MagicMock(), library=library).run_operations()

        library.refresh_item_cache_and_mappings.assert_not_called()
        library.get_all.assert_called_once_with(target_keys=None)

    def test_uses_limited_metadata_reload(self):
        item = make_item(1, "Show A")
        library = make_title_test_library([item])
        library.is_movie = False
        library.is_show = True

        Operations(config=MagicMock(), library=library).run_operations()

        library.reload.assert_called_once_with(item, exclude_elements=SHOW_OPERATION_RELOAD_EXCLUDE_ELEMENTS)

    def test_movie_uses_standard_metadata_reload(self):
        item = make_item(1, "Movie A")
        library = make_title_test_library([item])

        Operations(config=MagicMock(), library=library).run_operations()

        library.reload.assert_called_once_with(item)

    @pytest.mark.parametrize(
        "item_type,expected_cached_episode_lookup",
        [(Episode, False), (Season, True)],
    )
    def test_nested_show_targets_do_not_assume_every_item_is_a_show(self, item_type, expected_cached_episode_lookup):
        item = MagicMock(spec=item_type)
        item.ratingKey = 1
        item.title = "Targeted Item"
        item.fields = []
        item.locations = []
        library = make_title_test_library([item])
        library.is_movie = False
        library.is_show = True
        library.sync_watchlist_to_serializd = True
        library.mass_episode_audience_rating_update = []
        library.mass_episode_critic_rating_update = []
        library.mass_episode_user_rating_update = []
        library.mass_poster_update = {"source": "plex", "ignore_locked": False, "ignore_overlays": False, "episodes": True, "seasons": True} if item_type is Episode else False
        library.poster_update.return_value = None
        library.get_item_display_title.return_value = "Targeted Item"
        library.find_item_assets.return_value = (None, None, None, None, None, None)
        library.cached_item_subitems.return_value = []
        library.config = MagicMock()

        Operations(config=library.config, library=library).run_operations(target_keys={1})

        if expected_cached_episode_lookup:
            library.cached_item_subitems.assert_called_once_with(item, "episodes")
        else:
            library.cached_item_subitems.assert_not_called()

    def test_batches_by_distinct_new_title(self):
        """Two items with different target titles - one editField call per distinct value."""
        item_a = make_item(1, "Movie A (2020)")
        item_b = make_item(2, "Movie B (2021)")
        library = make_title_test_library([item_a, item_b])
        ops = Operations(config=MagicMock(), library=library)

        ops.run_operations()

        library.Plex.editField.assert_any_call("title", "Movie A")
        library.Plex.editField.assert_any_call("title", "Movie B")
        assert library.Plex.batchMultiEdits.call_count == 2
        assert library._save_multi_edits_with_retry.call_count == 2

    def test_groups_shared_new_title_into_one_batch(self):
        """Two items whose parenthetical strip lands on the same title - one batched call
        covering both items, not two separate editTitle-per-item calls."""
        item_a = make_item(1, "Same Title (2020)")
        item_b = make_item(2, "Same Title (2021)")
        library = make_title_test_library([item_a, item_b])
        ops = Operations(config=MagicMock(), library=library)

        ops.run_operations()

        library.Plex.editField.assert_called_once_with("title", "Same Title")
        library.Plex.batchMultiEdits.assert_called_once_with([item_a, item_b])
        library._save_multi_edits_with_retry.assert_called_once()

    def test_skips_locked_title(self):
        item = make_item(1, "Movie A (2020)", title_locked=True)
        library = make_title_test_library([item])
        ops = Operations(config=MagicMock(), library=library)

        ops.run_operations()

        library.Plex.editField.assert_not_called()
        library.Plex.batchMultiEdits.assert_not_called()

    def test_skips_title_without_trailing_parentheses(self):
        item = make_item(1, "Movie A")
        library = make_title_test_library([item])
        ops = Operations(config=MagicMock(), library=library)

        ops.run_operations()

        library.Plex.editField.assert_not_called()

    def test_disabled_flag_does_nothing(self):
        item = make_item(1, "Movie A (2020)")
        library = make_title_test_library([item])
        library.remove_title_parentheses = False
        ops = Operations(config=MagicMock(), library=library)

        ops.run_operations()

        library.Plex.editField.assert_not_called()


# ---------------------------------------------------------------------------
# flush_combined_edits (checklist item 17)
# ---------------------------------------------------------------------------


def make_mass_edit_item(rating_key, title, rating=None, audience_rating=None, content_rating=None, genres=None):
    """Return a minimal fake Plex item for the mass_*_update branches of run_operations()."""
    return SimpleNamespace(
        ratingKey=rating_key,
        title=title,
        fields=[],
        locations=[],
        rating=rating,
        audienceRating=audience_rating,
        userRating=None,
        contentRating=content_rating,
        genres=genres if genres is not None else [],
        originalTitle=None,
        studio=None,
        originallyAvailableAt=None,
        addedAt=None,
    )


def make_mass_edit_library(items, **mass_update_overrides):
    """Return a MagicMock library exercising only the mass_*_update branches of
    run_operations() - everything else stubbed off, same convention as
    make_title_test_library(). mass_*_update options are set to literal values
    (e.g. "7.5") rather than provider names ("tmdb") so no TMDb/IMDb/etc. mocking
    is needed - operations.py falls through to using the option itself as the
    value when it doesn't match a known provider keyword."""
    library = MagicMock()
    library.collection_belongs_to_other_libraries.return_value = False
    items_by_key = {item.ratingKey: item for item in items}

    library.items_library_operation = True
    library.remove_title_parentheses = False
    library.is_movie = True
    library.is_show = False
    library.plex_bulk_edit_batch_size = None
    library.Radarr = None
    library.Sonarr = None
    library.delete_collections = None
    library.mass_collection_mode = None
    library.mass_episode_audience_rating_update = None
    library.mass_episode_critic_rating_update = None
    library.mass_episode_user_rating_update = None

    for flag in [
        "split_duplicates",
        "sync_watchlist_to_serializd",
        "update_blank_track_titles",
        "assets_for_all",
        "respect_ignore_ids",
        "mass_imdb_parental_labels",
        "mass_audience_rating_update",
        "mass_critic_rating_update",
        "mass_user_rating_update",
        "radarr_add_all_existing",
        "sonarr_add_all_existing",
        "mass_genre_update",
        "genre_mapper",
        "mass_content_rating_update",
        "content_rating_mapper",
        "mass_original_title_update",
        "mass_studio_update",
        "mass_poster_update",
        "mass_background_update",
        "mass_logo_update",
        "mass_square_art_update",
        "mass_originally_available_update",
        "mass_added_at_update",
        "radarr_remove_by_tag",
        "sonarr_remove_by_tag",
        "show_unmanaged",
        "show_unconfigured",
        "metadata_backup",
        "unused_assets_report",
        "label_operations",
    ]:
        setattr(library, flag, False)

    for key, value in mass_update_overrides.items():
        setattr(library, key, value)

    library.get_all.return_value = items
    library.reload.side_effect = lambda item, **_: item
    library.item_has_ignore_label.return_value = False
    library.get_ids.return_value = (None, None, None)
    library.load_list_from_cache.side_effect = lambda keys: [items_by_key[k] for k in keys if k in items_by_key]
    library._group_items_by_type.side_effect = lambda items_: [items_]
    return library


class TestFlushCombinedEdits:
    def test_syncs_plex_watched_episodes_to_serializd_by_season(self):
        ops_module.logger.reset_mock()
        item = make_mass_edit_item(1, "Attack on Titan")
        episodes = [
            SimpleNamespace(seasonNumber=1, episodeNumber=1, isWatched=True, viewCount=1),
            SimpleNamespace(seasonNumber=1, episodeNumber=2, isWatched=False, viewCount=0),
            SimpleNamespace(seasonNumber=2, episodeNumber=1, isWatched=False, viewCount=2),
        ]
        library = make_mass_edit_library([item], sync_watchlist_to_serializd=True)
        library.is_movie = False
        library.is_show = True
        library.get_ids.return_value = (1429, None, None)
        library.cached_item_subitems.return_value = episodes
        config = MagicMock()
        config.Cache = None
        config.Serializd.log_watched_episodes.return_value = True

        Operations(config=config, library=library).run_operations()

        assert config.Serializd.log_watched_episodes.call_args_list == [
            ((1429, 1, [1]),),
            ((1429, 2, [1]),),
        ]
        ops_module.logger.info.assert_any_call("Serializd Watched | Synced")

    def test_reports_no_updates_when_all_watched_episodes_are_cached(self):
        ops_module.logger.reset_mock()
        item = make_mass_edit_item(1, "Ted Lasso")
        episode = SimpleNamespace(seasonNumber=3, episodeNumber=1, isWatched=True, viewCount=1)
        library = make_mass_edit_library([item], sync_watchlist_to_serializd=True)
        library.is_movie = False
        library.is_show = True
        library.get_ids.return_value = (97546, None, None)
        library.cached_item_subitems.return_value = [episode]
        config = MagicMock()
        config.Serializd.cache_key = "account-key"
        config.Cache.query_serializd_watched.return_value = [1]

        Operations(config=config, library=library).run_operations()

        config.Serializd.log_watched_episodes.assert_not_called()
        ops_module.logger.info.assert_any_call("Serializd Watched | No Updates")

    def test_skips_cached_serializd_episodes_and_caches_successes(self):
        item = make_mass_edit_item(1, "Attack on Titan")
        episodes = [
            SimpleNamespace(seasonNumber=1, episodeNumber=1, isWatched=True, viewCount=1),
            SimpleNamespace(seasonNumber=1, episodeNumber=2, isWatched=True, viewCount=1),
        ]
        library = make_mass_edit_library([item], sync_watchlist_to_serializd=True)
        library.is_movie = False
        library.is_show = True
        library.get_ids.return_value = (1429, None, None)
        library.cached_item_subitems.return_value = episodes
        config = MagicMock()
        config.Serializd.cache_key = "account-key"
        config.Serializd.log_watched_episodes.return_value = True
        config.Cache.query_serializd_watched.return_value = [1]

        Operations(config=config, library=library).run_operations()

        config.Serializd.log_watched_episodes.assert_called_once_with(1429, 1, [2])
        config.Cache.update_serializd_watched.assert_called_once_with("account-key", 1429, 1, [2])

    def test_does_not_cache_failed_serializd_sync(self):
        item = make_mass_edit_item(1, "Attack on Titan")
        episode = SimpleNamespace(seasonNumber=1, episodeNumber=1, isWatched=True, viewCount=1)
        library = make_mass_edit_library([item], sync_watchlist_to_serializd=True)
        library.is_movie = False
        library.is_show = True
        library.get_ids.return_value = (1429, None, None)
        library.cached_item_subitems.return_value = [episode]
        config = MagicMock()
        config.Serializd.cache_key = "account-key"
        config.Serializd.log_watched_episodes.side_effect = ops_module.Failed("sync failed")
        config.Cache.query_serializd_watched.return_value = []

        Operations(config=config, library=library).run_operations()

        config.Cache.update_serializd_watched.assert_not_called()

    def test_serializd_genres_for_show(self):
        item = make_mass_edit_item(1, "Show A")
        library = make_mass_edit_library([item], mass_genre_update=["serializd"])
        library.is_movie = False
        library.is_show = True
        library.get_ids.return_value = (1396, None, "tt0903747")
        config = MagicMock()
        config.Serializd.get_show_genres.return_value = ["Drama", "Crime"]

        Operations(config=config, library=library).run_operations()

        config.Serializd.get_show_genres.assert_called_once_with(1396)
        library.Plex.editTags.assert_any_call("genre", "Crime", remove=False)
        library.Plex.editTags.assert_any_call("genre", "Drama", remove=False)

    def test_serializd_resolves_tvdb_id_to_tmdb_for_show(self):
        item = make_mass_edit_item(1, "Arcane")
        library = make_mass_edit_library([item], mass_genre_update=["serializd"])
        library.is_movie = False
        library.is_show = True
        library.get_ids.return_value = (None, 371028, None)
        config = MagicMock()
        config.Convert.tvdb_to_tmdb.return_value = 94605
        config.Serializd.get_show_genres.return_value = ["Animation", "Drama"]

        Operations(config=config, library=library).run_operations()

        config.Convert.tvdb_to_tmdb.assert_called_once_with(371028)
        config.Serializd.get_show_genres.assert_called_once_with(94605)
        library.Plex.editTags.assert_any_call("genre", "Animation", remove=False)
        library.Plex.editTags.assert_any_call("genre", "Drama", remove=False)

    def test_serializd_nanogenres_source(self):
        item = make_mass_edit_item(1, "Attack on Titan")
        library = make_mass_edit_library([item], mass_genre_update=["serializd_nanogenres"])
        library.is_movie = False
        library.is_show = True
        library.get_ids.return_value = (1429, None, None)
        config = MagicMock()
        config.Serializd.get_show_nanogenres.return_value = ["Anime", "Monsters"]

        Operations(config=config, library=library).run_operations()

        config.Serializd.get_show_nanogenres.assert_called_once_with(1429)
        library.Plex.editTags.assert_any_call("genre", "Anime", remove=False)
        library.Plex.editTags.assert_any_call("genre", "Monsters", remove=False)

    def test_serializd_show_rating_source(self):
        item = make_mass_edit_item(1, "Attack on Titan")
        library = make_mass_edit_library([item], mass_audience_rating_update=["serializd"])
        library.is_movie = False
        library.is_show = True
        library.get_ids.return_value = (1429, None, None)
        config = MagicMock()
        config.Serializd.get_show_rating.return_value = 9.07

        Operations(config=config, library=library).run_operations()

        config.Serializd.get_show_rating.assert_called_once_with(1429)
        library.Plex.editField.assert_any_call("audienceRating", "9.1")

    def test_serializd_episode_rating_source(self):
        item = make_mass_edit_item(1, "Attack on Titan")
        episode = SimpleNamespace(ratingKey=2, audienceRating=None, rating=None, userRating=None, seasonNumber=1, episodeNumber=1)
        library = make_mass_edit_library([item], mass_episode_user_rating_update=["serializd"])
        library.is_movie = False
        library.is_show = True
        library.get_ids.return_value = (1429, None, None)
        library.cached_item_subitems.return_value = [episode]
        library.get_item_display_title.return_value = "S01E01"
        config = MagicMock()
        config.Serializd.get_episode_rating.return_value = 8.79

        Operations(config=config, library=library).run_operations()

        config.Serializd.get_episode_rating.assert_called_once_with(1429, 1, 1)
        library.Plex.editField.assert_any_call("userRating", "8.8")

    def _run_imdb_episode_operation(self, tmp_path, sources, failing=()):
        episode = SimpleNamespace(ratingKey=2, audienceRating=7.7, rating=None, userRating=None, seasonNumber=5, episodeNumber=12)
        library = make_mass_edit_library([make_mass_edit_item(1, "The Simpsons")], mass_episode_audience_rating_update=sources)
        library.is_movie = False
        library.is_show = True
        library.imdb_map = {"tt0096697": [1]}
        library.get_ids.return_value = (None, None, "tt0096697")
        library.cached_item_subitems.return_value = [episode]
        library.get_item_display_title.return_value = "S05E12"
        config = MagicMock()
        config.IMDb, downloads, _ = make_offline_imdb(tmp_path, failing=failing)
        Operations(config=config, library=library).run_operations()
        return library, config.IMDb, downloads

    @pytest.mark.parametrize("fallback", ["remove", "reset", "5.0"])
    def test_unreadable_imdb_datasets_leave_episode_ratings_alone(self, tmp_path, fallback):
        # An outage is not "no rating": the next source must not remove or replace what is there.
        library, _, _ = self._run_imdb_episode_operation(tmp_path, ["imdb", fallback], failing=["episode"])

        library.Plex.editField.assert_not_called()

    def test_imdb_episode_fallback_loads_only_this_library(self, tmp_path):
        library, imdb, downloads = self._run_imdb_episode_operation(tmp_path, ["imdb"])

        library.Plex.editField.assert_called_once_with("audienceRating", "8.1")
        # The other shows were not kept, so asking for one takes another read.
        assert imdb.get_episode_rating("tt9999999", 1, 1) == "3.0"
        assert downloads.count("episode") == 2

    def test_serializd_user_episode_rating_source(self):
        item = make_mass_edit_item(1, "Attack on Titan")
        episode = SimpleNamespace(ratingKey=2, audienceRating=None, rating=None, userRating=None, seasonNumber=1, episodeNumber=1)
        library = make_mass_edit_library([item], mass_episode_user_rating_update=["serializd_user"])
        library.is_movie = False
        library.is_show = True
        library.get_ids.return_value = (1429, None, None)
        library.cached_item_subitems.return_value = [episode]
        library.get_item_display_title.return_value = "S01E01"
        config = MagicMock()
        config.Serializd.get_episode_user_rating.return_value = 9

        Operations(config=config, library=library).run_operations()

        config.Serializd.get_episode_user_rating.assert_called_once_with(1429, 1, 1)
        library.Plex.editField.assert_any_call("userRating", "9.0")

    def test_floppy_show_rating_resolves_tmdb_id_from_tvdb_first_plex_mapping(self):
        item = make_mass_edit_item(1, "Arcane")
        item.guid = "plex://show/arcane"
        library = make_mass_edit_library([item], mass_user_rating_update=["floppy"])
        library.is_movie = False
        library.is_show = True
        library.get_ids.return_value = (None, 371028, "tt11126994")
        config = MagicMock()
        config.TMDb.get_item.return_value = SimpleNamespace(tmdb_id=94605)
        config.Floppy.get_rating.return_value = 5.0

        Operations(config=config, library=library).run_operations()

        config.Floppy.get_rating.assert_called_once_with("tv", tmdb_id=94605, tvdb_id=371028, imdb_id="tt11126994")
        library.Plex.editField.assert_called_once_with("userRating", "5.0")

    @pytest.mark.parametrize(("operation", "field"), [("mass_originally_available_update", "originallyAvailableAt"), ("mass_added_at_update", "addedAt")])
    @pytest.mark.parametrize("digital_date", ["2020-08-12", None])
    def test_mdb_digital_enriches_prefetch_after_rating_lookup(self, monkeypatch, operation, field, digital_date):
        monkeypatch.setattr("modules.mdblist.logger", MagicMock())
        item = make_mass_edit_item(1, "Greenland")
        library = make_mass_edit_library([item], mass_user_rating_update=["mdb"], **{operation: ["mdb_digital"]})
        library.get_ids.return_value = (524047, None, None)
        mdblist = MDBList.__new__(MDBList)
        mdblist.cache = None
        mdblist.limit = False
        mdblist._run_cache = {}
        mdblist._request = MagicMock(
            side_effect=[
                ([{"id": 524047, "title": "Greenland", "score": 80}], {}),
                ({"id": 524047, "title": "Greenland", "score": 80, "released_digital": digital_date}, {}),
            ]
        )
        library.prefetch_mdblist.side_effect = lambda items: mdblist.get_items("tmdb", "movie", [524047])
        config = MagicMock()
        config.MDBList = mdblist

        Operations(config=config, library=library).run_operations()

        assert mdblist._request.call_count == 2
        mdblist._request.assert_called_with("https://api.mdblist.com/tmdb/movie/524047/", params={})
        date_calls = [call for call in library.Plex.editField.call_args_list if call.args[0] == field]
        if digital_date:
            assert len(date_calls) == 1
            value = date_calls[0].args[1]
            if field == "addedAt":
                from datetime import datetime

                value = datetime.fromtimestamp(value).strftime("%Y-%m-%d")
            assert value == digital_date
        else:
            assert not date_calls

    def test_mdb_letterboxd_rating_above_ten_is_not_sent_to_plex(self):
        ops_module.logger.reset_mock()
        item = make_mass_edit_item(1, "Invalid Letterboxd Rating")
        library = make_mass_edit_library([item], mass_user_rating_update=["mdb_letterboxd"])
        library.get_ids.return_value = (123, None, None)
        config = MagicMock()
        config.MDBList.limit = False
        config.MDBList.get_movie.return_value = SimpleNamespace(letterboxd_rating=5.1)

        Operations(config=config, library=library).run_operations()

        library.Plex.editField.assert_not_called()
        ops_module.logger.warning.assert_any_call("mdb_letterboxd User Rating value 5.1 is invalid for the provider's 0 to 5 scale; expected a finite number; skipping")

    @pytest.mark.parametrize("value", [-0.1, 100.1, "bad", float("nan"), float("inf"), float("-inf"), True])
    def test_every_illegal_provider_rating_is_not_sent_to_plex(self, value):
        ops_module.logger.reset_mock()
        item = make_mass_edit_item(1, "Invalid Provider Rating")
        library = make_mass_edit_library([item], mass_user_rating_update=["mdb"])
        library.get_ids.return_value = (123, None, None)
        config = MagicMock()
        config.MDBList.limit = False
        config.MDBList.get_movie.return_value = SimpleNamespace(score=value)

        Operations(config=config, library=library).run_operations()

        library.Plex.editField.assert_not_called()
        assert any("expected a finite number" in call.args[0] for call in ops_module.logger.warning.call_args_list)

    def test_missing_tmdb_season_continues_mass_studio_updates(self):
        broken = make_mass_edit_item(1, "Broken Show")
        healthy = make_mass_edit_item(2, "Healthy Show")
        library = make_mass_edit_library([broken, healthy], mass_studio_update=["tmdb"])
        library.is_movie = False
        library.is_show = True
        library.get_ids.side_effect = [(101, None, "tt0000101"), (102, None, "tt0000102")]
        config = MagicMock()
        message = "TMDb Error: Season 2 not found (404) for Broken Show (TMDb ID: 101); unable to load show metadata"
        config.TMDb.get_item.side_effect = [ops_module.Failed(message), SimpleNamespace(studio="Example Studio")]

        Operations(config=config, library=library).run_operations()

        assert config.TMDb.get_item.call_count == 2
        library.Plex.editField.assert_called_once_with("studio", "Example Studio")
        ops_module.logger.error.assert_any_call(message)
        ops_module.logger.stacktrace.assert_not_called()
        ops_module.logger.critical.assert_not_called()

    def test_tmdb_parse_failure_skips_item_and_continues_mass_ratings(self):
        broken = make_mass_edit_item(1, "Broken Show")
        healthy = make_mass_edit_item(2, "Healthy Show")
        library = make_mass_edit_library([broken, healthy], mass_audience_rating_update=["tmdb"])
        library.is_movie = False
        library.is_show = True
        library.get_ids.side_effect = [(101, None, "tt0000101"), (102, None, "tt0000102")]
        config = MagicMock()
        config.TMDb.get_item.side_effect = [ops_module.Failed("TMDb Error: Failed to parse Show with TMDb ID 101"), SimpleNamespace(vote_average=8.0)]

        Operations(config=config, library=library).run_operations()

        assert config.TMDb.get_item.call_count == 2
        library.Plex.editField.assert_called_once_with("audienceRating", "8.0")
        ops_module.logger.error.assert_any_call("TMDb Error: Failed to parse Show with TMDb ID 101")

    def test_merges_multiple_attribute_types_into_one_put(self):
        """An item needing rating + audience rating + genre + content rating all changed in
        the same run gets ONE batchMultiEdits()/saveMultiEdits() PUT, not four."""
        item = make_mass_edit_item(1, "Movie A")
        library = make_mass_edit_library(
            [item],
            mass_critic_rating_update=["7.5"],
            mass_audience_rating_update=["8.0"],
            mass_genre_update=[["Action"]],
            mass_content_rating_update=["PG-13"],
        )
        ops = Operations(config=MagicMock(), library=library)

        ops.run_operations()

        library.Plex.batchMultiEdits.assert_called_once_with([item])
        library._save_multi_edits_with_retry.assert_called_once()
        library.Plex.editField.assert_any_call("rating", "7.5")
        library.Plex.editField.assert_any_call("audienceRating", "8.0")
        library.Plex.editField.assert_any_call("contentRating", "PG-13")
        library.Plex.editTags.assert_any_call("genre", ["Action"], remove=False)

    def test_single_attribute_type_item_not_merged(self):
        """An item needing only ONE attribute type changed still goes through the normal
        per-attribute flush path, unaffected by the merge logic."""
        item = make_mass_edit_item(1, "Movie A")
        library = make_mass_edit_library([item], mass_genre_update=[["Action"]])
        ops = Operations(config=MagicMock(), library=library)

        ops.run_operations()

        library.Plex.batchMultiEdits.assert_called_once_with([item])
        library._save_multi_edits_with_retry.assert_called_once()
        # Not merged (one attribute type only), so this is the pre-existing per-value-keyed flush path.
        library.Plex.editTags.assert_any_call("genre", "Action", remove=False)

    def test_mixed_run_only_merges_multi_attribute_items(self):
        """One item needs rating + genre (merged into one PUT); the other already has the rating, so it needs only a genre and takes the normal flush path."""
        merged_item = make_mass_edit_item(1, "Merged Movie")
        single_item = make_mass_edit_item(2, "Single Movie", rating=7.5)
        library = make_mass_edit_library(
            [merged_item, single_item],
            mass_critic_rating_update=["7.5"],
            mass_genre_update=[["Action"]],
        )
        ops = Operations(config=MagicMock(), library=library)

        ops.run_operations()

        assert library.Plex.batchMultiEdits.call_count == 2  # one PUT per item
        library.Plex.batchMultiEdits.assert_any_call([merged_item])
        library.Plex.batchMultiEdits.assert_any_call([single_item])
        assert library._save_multi_edits_with_retry.call_count == 2
        assert [c.args for c in library.Plex.editField.call_args_list if c.args[0] == "rating"] == [("rating", "7.5")]  # only the merged item needs the rating
        library.Plex.editTags.assert_any_call("genre", ["Action"], remove=False)  # merged item: combined path
        library.Plex.editTags.assert_any_call("genre", "Action", remove=False)  # single item: per-value path

    def test_no_mass_update_flags_does_nothing(self):
        item = make_mass_edit_item(1, "Movie A")
        library = make_mass_edit_library([item])
        ops = Operations(config=MagicMock(), library=library)

        ops.run_operations()

        library.Plex.editField.assert_not_called()
        library.Plex.editTags.assert_not_called()
        library.Plex.batchMultiEdits.assert_not_called()


# ---------------------------------------------------------------------------
# Module-level pure functions
# ---------------------------------------------------------------------------


class TestItemBatches:
    """Tests for operations._item_batches generator."""

    def test_empty_list_yields_nothing(self):
        from modules.operations import _item_batches

        assert list(_item_batches([], 10)) == []

    def test_exact_multiple(self):
        from modules.operations import _item_batches

        result = list(_item_batches([1, 2, 3, 4, 5, 6], 2))
        assert result == [[1, 2], [3, 4], [5, 6]]

    def test_leftover_batch(self):
        from modules.operations import _item_batches

        result = list(_item_batches([1, 2, 3, 4, 5], 2))
        assert result == [[1, 2], [3, 4], [5]]

    def test_batch_larger_than_items(self):
        from modules.operations import _item_batches

        result = list(_item_batches([1, 2, 3], 100))
        assert result == [[1, 2, 3]]

    def test_batch_size_one(self):
        from modules.operations import _item_batches

        result = list(_item_batches([1, 2, 3], 1))
        assert result == [[1], [2], [3]]


class TestConfiguredCollectionNameAliases:
    @staticmethod
    def _objects(expanded, language="fr"):
        english = {
            "variables": {"library_translation": {"movie": "movie"}},
            "key_names": {"chart": "Chart"},
            "collections": {
                "separator": {"name": "<<key_name>> Collections"},
                "tmdb_popular": {"name": "TMDb Popular"},
            },
        }
        french = {
            "variables": {"library_translation": {"movie": "film"}},
            "key_names": {"chart": "Classement"},
            "collections": {
                "separator": {"name": "Collections <<key_name>>"},
                "tmdb_popular": {"name": "TMDb Populaire"},
            },
        }
        german = {
            "variables": {"library_translation": {"movie": "film"}},
            "key_names": {"chart": "Rangliste"},
            "collections": {"separator": {"name": "<<key_name>> Sammlungen"}},
        }
        spanish = {
            "variables": {"library_translation": {"movie": "película"}},
            "key_names": {"chart": "Clasificación"},
            "collections": {"separator": {"name": "Colecciones de <<key_name>>"}},
        }
        japanese = {
            "variables": {"library_translation": {"movie": "映画"}},
            "key_names": {"chart": "ランキング"},
            "collections": {"separator": {"name": "<<key_name>>コレクション"}},
        }
        italian = {
            "variables": {"library_translation": {"movie": "film"}},
            "key_names": {"chart": "Classifica"},
            "collections": {},
        }
        translations = {"en": english, "fr": french, "de": german, "es": spanish, "ja": japanese, "it": italian}
        config = MagicMock()
        config.GitHub.translation_keys = list(translations)
        config.GitHub.translation_yaml.side_effect = translations.__getitem__
        library = SimpleNamespace(type="Movie")
        metadata_file = SimpleNamespace(language=language, apply_template=MagicMock(return_value=expanded))
        return config, library, metadata_file

    def test_resolves_mapping_english_and_selected_language_names(self):
        config, library, metadata_file = self._objects({"translation_key": "separator", "key_name": "Chart"})

        aliases = _configured_collection_name_aliases(config, library, metadata_file, "Chart Collections", {"template": [{"name": "separator"}]})

        assert aliases == {"Chart Collections", "Collections Classement"}
        operations = make_ops(collections=[], collection_names=[])
        french_collection = make_col("Collections Classement")
        assert operations._should_be_deleted(french_collection, ["Kometa"], configured_in=False, managed_in=True, less_in=None, configured_names=aliases) is False

    def test_includes_custom_name_override_and_translation_aliases(self):
        custom_name = "🌍 Films populaires dans le monde"
        config, library, metadata_file = self._objects({"name": custom_name, "translation_key": "tmdb_popular"})

        aliases = _configured_collection_name_aliases(config, library, metadata_file, "TMDb Popular", {"template": [{"name": "shared"}]})

        assert aliases == {"TMDb Popular", "TMDb Populaire", custom_name}

    def test_resolves_generated_dynamic_collection_without_reapplying_template(self):
        config, library, metadata_file = self._objects({})
        collection_data = {"translation_key": "separator", "key_name": "Chart"}

        aliases = _configured_collection_name_aliases(config, library, metadata_file, "Chart Collections", collection_data)

        assert aliases == {"Chart Collections", "Collections Classement"}
        metadata_file.apply_template.assert_not_called()

    def test_resolves_selected_languages_without_language_specific_code(self):
        expected_names = {
            "fr": "Collections Classement",
            "de": "Rangliste Sammlungen",
            "es": "Colecciones de Clasificación",
            "ja": "ランキングコレクション",
        }
        collection_data = {"translation_key": "separator", "key_name": "Chart"}

        for language, expected_name in expected_names.items():
            config, library, metadata_file = self._objects({}, language=language)
            aliases = _configured_collection_name_aliases(config, library, metadata_file, "Chart Collections", collection_data)
            assert expected_name in aliases

    def test_collection_language_override_takes_priority_over_file_language(self):
        config, library, metadata_file = self._objects({}, language="fr")
        collection_data = {"language": "ja", "translation_key": "separator", "key_name": "Chart"}

        aliases = _configured_collection_name_aliases(config, library, metadata_file, "Chart Collections", collection_data)

        assert "ランキングコレクション" in aliases
        assert "Collections Classement" not in aliases

    def test_falls_back_to_english_when_selected_language_has_no_collection_name(self):
        config, library, metadata_file = self._objects({}, language="it")
        collection_data = {"translation_key": "separator", "key_name": "Chart"}

        aliases = _configured_collection_name_aliases(config, library, metadata_file, "Chart Collections", collection_data)

        assert aliases == {"Chart Collections"}

    def test_zero_limit_is_substituted(self):
        config, library, metadata_file = self._objects({})
        collection_data = {"name": "Top <<limit>>", "limit": 0}

        aliases = _configured_collection_name_aliases(config, library, metadata_file, "Top", collection_data)

        assert "Top 0" in aliases

    @pytest.mark.parametrize(("language", "localized_name"), [("fr", "Collections Classement"), ("ja", "ランキングコレクション")])
    def test_operation_names_include_localized_aliases_from_scheduled_out_files(self, language, localized_name):
        config, library, metadata_file = self._objects({}, language=language)
        metadata_file.collections = {"Chart Collections": {"translation_key": "separator", "key_name": "Chart"}}
        library.collection_names = ["Manual Collection"]
        library.collection_files = []
        library.configured_collection_metadata_files = [metadata_file]

        configured_names = Operations(config, library)._configured_collection_names()

        assert configured_names == {"Manual Collection", "Chart Collections", localized_name}

    def test_keeps_mapping_name_when_name_resolution_fails(self):
        config, library, metadata_file = self._objects({})

        aliases = _configured_collection_name_aliases(config, library, metadata_file, "Manual Collection", {})

        assert aliases == {"Manual Collection"}


# ---------------------------------------------------------------------------
# Module constants — sanity checks on the dispatch / format tables
# ---------------------------------------------------------------------------


class TestModuleConstants:
    """Verify the operations module's lookup tables are well-formed.

    These constants drive runtime dispatch (e.g. ``meta_operations``
    enumerates the supported mass-update operations). A duplicate
    or typo here is a silent bug — these tests catch it at CI time.
    """

    def test_meta_operations_no_duplicates(self):
        from modules.operations import meta_operations

        assert len(meta_operations) == len(set(meta_operations)), f"meta_operations has duplicates: " f"{[x for x in meta_operations if meta_operations.count(x) > 1]}"

    def test_meta_operations_all_strings(self):
        from modules.operations import meta_operations

        for op in meta_operations:
            assert isinstance(op, str)
            assert op  # non-empty

    def test_meta_operations_naming_convention(self):
        """Every meta-operation must start with 'mass_' and end with '_update'."""
        from modules.operations import meta_operations

        for op in meta_operations:
            assert op.startswith("mass_"), f"{op!r} doesn't follow mass_*_update convention"
            assert op.endswith("_update"), f"{op!r} doesn't follow mass_*_update convention"

    def test_name_display_keys_are_camelcase(self):
        """name_display maps Plex field names (camelCase) to human labels."""
        from modules.operations import name_display

        for plex_field in name_display:
            assert isinstance(plex_field, str)
            # Plex field names are camelCase — should never contain underscores
            assert "_" not in plex_field, f"{plex_field!r} looks like snake_case, not a Plex field"

    def test_tmdb_release_types_have_valid_ids(self):
        """TMDb release_type IDs are 1-6 per the TMDb API spec."""
        from modules.operations import tmdb_release_types

        for key, value in tmdb_release_types.items():
            assert key.startswith("tmdb_"), f"{key!r} should start with tmdb_"
            assert 1 <= value <= 6, f"{key}={value} is outside TMDb's valid release_type range (1-6)"

    def test_tmdb_release_types_values_unique(self):
        """Each release_type ID maps to one Kometa key."""
        from modules.operations import tmdb_release_types

        values = list(tmdb_release_types.values())
        assert len(values) == len(set(values)), "tmdb_release_types has duplicate IDs"


@pytest.mark.parametrize("missing", [True, False])
def test_collection_operations_skip_only_missing_collections(monkeypatch, missing):
    from modules.util import CollectionNotFound, Failed

    logger = MagicMock()
    monkeypatch.setattr(ops_module, "logger", logger)
    library = make_mass_edit_library([], show_unmanaged=True, items_library_operation=False)
    library.assets_for_all_collections = False
    library.collection_names = []
    library.supports.return_value = False
    gone = SimpleNamespace(title="Gone", smart=False, childCount=1)
    survivor = SimpleNamespace(title="Survivor", smart=False, childCount=1)
    library.get_all_collections.return_value = [gone, survivor]
    failure = CollectionNotFound("404 missing") if missing else Failed("403 forbidden")
    library.reload.side_effect = [failure, survivor]
    if missing:
        Operations(config=MagicMock(), library=library).run_operations()
        assert library.reload.call_count == 2
        logger.warning.assert_called_once()
        assert "Skipping Gone" in logger.warning.call_args.args[0]
        logger.info.assert_any_call("Survivor")
    else:
        with pytest.raises(Failed, match="403 forbidden"):
            Operations(config=MagicMock(), library=library).run_operations()
    library.delete_collection.assert_not_called()


@pytest.mark.parametrize("field", ["audienceRating", "rating", "userRating"])
@pytest.mark.parametrize("episode", [False, True])
@pytest.mark.parametrize("draw, expected", [(0, "0.0"), (57, "5.7"), (100, "10.0")])
@pytest.mark.parametrize("retry", [False, True])
def test_random_rating_source(monkeypatch, field, episode, draw, expected, retry):
    item = make_mass_edit_item(1, "Test")
    rating_type = {"audienceRating": "audience", "rating": "critic", "userRating": "user"}[field]
    operation = f"mass_{'episode_' if episode else ''}{rating_type}_rating_update"
    library = make_mass_edit_library([item], **{operation: ["random"]})
    if episode:
        library.is_movie = False
        library.is_show = True
        library.cached_item_subitems.return_value = [SimpleNamespace(ratingKey=2, audienceRating=None, rating=None, userRating=None, seasonNumber=1, episodeNumber=1)]
    if retry:
        target = library.cached_item_subitems.return_value[0] if episode else item
        setattr(target, field, ((draw + 1) % 101) / 10)
        randint = MagicMock(side_effect=[(draw + 1) % 101, (draw + 1) % 101, draw])
    else:
        randint = MagicMock(return_value=draw)
    monkeypatch.setattr(ops_module.random, "randint", randint)

    Operations(config=MagicMock(), library=library).run_operations()

    assert randint.call_count == (3 if retry else 1)
    assert all(call.args == (0, 100) for call in randint.call_args_list)
    library.Plex.editField.assert_any_call(field, expected)


def test_assets_for_all_without_native_labels_or_plex_fields(monkeypatch):
    from modules.media_server import Capability

    logger = MagicMock()
    monkeypatch.setattr(ops_module, "logger", logger)
    item = SimpleNamespace(ratingKey="movie-1", title="Example")
    library = make_title_test_library([item])
    library.remove_title_parentheses = False
    library.assets_for_all = True
    library.asset_directory = ["assets"]
    library.label_operations = True
    library.supports.side_effect = lambda capability: capability != Capability.GET_ITEM_LABELS
    library.item_labels.side_effect = AssertionError("native labels must not be read")
    Operations(config=MagicMock(), library=library).run_operations()
    library.find_and_upload_assets.assert_called_once_with(item, [], targeted_update=False)
    library.item_labels.assert_not_called()


def test_native_silo_rating_operations_write_without_plex_batches(monkeypatch):
    logger = MagicMock()
    monkeypatch.setattr(ops_module, "logger", logger)
    item = make_item("movie-1", "Example")
    item.data = {}
    library = make_title_test_library([item])
    library.remove_title_parentheses = False
    library.silo_rating_updates = {"silo_imdb": [8.2], "silo_user": [7]}
    Operations(config=MagicMock(), library=library).run_operations()
    assert library.update_native_ratings.call_count == 2
    assert library.update_native_ratings.call_args_list[0].args == (item, {"rating_imdb": 8.2})
    assert library.update_native_ratings.call_args_list[1].args == (item, {"user_rating": 4})
    library.Plex.batchMultiEdits.assert_not_called()


def test_failed_duplicate_split_does_not_prevent_other_splits_or_mapping_refresh(monkeypatch):
    logger = MagicMock()
    monkeypatch.setattr(ops_module, "logger", logger)
    library = make_title_test_library([])
    library.split_duplicates = True
    bad = SimpleNamespace(title="Bad", split=MagicMock(side_effect=ops_module.Failed("forbidden")))
    good = SimpleNamespace(title="Good", split=MagicMock())
    library.search.return_value = [bad, good]
    library.refresh_item_cache_and_mappings.return_value = []
    Operations(config=MagicMock(), library=library).run_operations()
    good.split.assert_called_once()
    library.refresh_item_cache_and_mappings.assert_called_once()
    logger.error.assert_any_call("Bad | Splitting failed: forbidden")


@pytest.mark.parametrize("kind", ["jellyfin", "emby"])
def test_browser_collection_operations_use_one_fresh_listing(monkeypatch, kind):
    logger = MagicMock()
    monkeypatch.setattr(ops_module, "logger", logger)
    library = make_mass_edit_library([], show_unmanaged=True, items_library_operation=False)
    library.server = SimpleNamespace(type_name=kind)
    library.assets_for_all_collections = False
    library.collection_names = []
    library.supports.return_value = True
    library.delete_collections = {"managed": True, "configured": None, "less": 2, "ignore_empty_smart_collections": True}
    empty = SimpleNamespace(title="Small", smart=False, childCount=1)
    populated = SimpleNamespace(title="Large", smart=False, childCount=12)
    library.get_all_collections.return_value = [empty, populated]
    library.item_labels.return_value = [SimpleNamespace(tag="Kometa")]
    Operations(config=MagicMock(), library=library).run_operations()
    library.get_all_collections.assert_called_once_with(load=True)
    library.reload.assert_not_called()
    library.delete_collection.assert_called_once_with(empty)


@pytest.mark.parametrize("managed,configured,expected", [(None, None, True), (False, None, False), (True, False, True), (True, True, False)])
def test_less_all_preserves_other_deletion_conditions(managed, configured, expected):
    ops = make_ops([], [])
    col = SimpleNamespace(title="Unconfigured")
    assert ops._should_be_deleted(col, ["Kometa"], configured, managed, "all") is expected


@pytest.mark.parametrize("kind", ["jellyfin", "emby"])
def test_less_all_collection_operations_skip_count_loading(monkeypatch, kind):
    monkeypatch.setattr(ops_module, "logger", MagicMock())
    library = make_mass_edit_library([], items_library_operation=False)
    library.server = SimpleNamespace(type_name=kind)
    library.assets_for_all_collections = False
    library.collection_names = []
    library.delete_collections = {"managed": None, "configured": None, "less": "all", "ignore_empty_smart_collections": True}
    col = SimpleNamespace(title="Any size", smart=False)
    library.get_all_collections.return_value = [col]
    library.item_labels.return_value = []
    Operations(config=MagicMock(), library=library).run_operations()
    library.get_all_collections.assert_called_once_with(load=True, include_counts=False)
    library.reload.assert_not_called()
    library.delete_collection.assert_called_once_with(col)


def test_browser_operation_flush_combines_requests_across_attribute_groups(monkeypatch):
    from modules.mediabrowser import MediaBrowserClient, MediaBrowserItem
    from tests.test_mediabrowser import FakeResponse, FakeSession, _library, _server

    monkeypatch.setattr(ops_module, "logger", MagicMock())
    session = FakeSession([FakeResponse(None, status_code=204)])
    client = MediaBrowserClient(_server(), session=session)
    native_library = _library(client)
    item = MediaBrowserItem({"Id": "one", "Name": "Movie", "Type": "Movie", "CommunityRating": 1, "CriticRating": 10, "Overview": "Keep", "Tags": []}, native_library)
    library = make_mass_edit_library([item], mass_critic_rating_update=["7.5"], mass_audience_rating_update=["8.0"], mass_content_rating_update=["PG-13"])
    library.server = native_library.server
    library.client = client
    library.is_show = False
    monkeypatch.setattr(type(library), "batch_metadata_updates", lambda self: self.client.batch_metadata_updates(), raising=False)
    Operations(config=MagicMock(), library=library).run_operations()
    assert len(session.calls) == 1
    assert session.calls[0]["method"] == "POST"
    assert session.calls[0]["json"]["CommunityRating"] == 8.0
    assert session.calls[0]["json"]["CriticRating"] == 75
    assert session.calls[0]["json"]["OfficialRating"] == "PG-13"
    assert session.calls[0]["json"]["Overview"] == "Keep"


class TestTMDbContentRating:
    def _run(self, config, is_movie=True, sources=("tmdb", "PG-13"), server_type="plex", content_rating=None):
        item = make_mass_edit_item(1, "Movie A", content_rating=content_rating)
        library = make_mass_edit_library([item], mass_content_rating_update=list(sources))
        library.server = SimpleNamespace(type_name=server_type)
        library.is_movie = is_movie
        library.is_show = not is_movie
        library.get_ids.return_value = (603, None, "tt0133093")
        Operations(config=config, library=library).run_operations()
        return library

    def test_uses_the_tmdb_certification(self):
        config = MagicMock()
        config.TMDb.get_item.return_value = SimpleNamespace(tmdb_id=603)
        config.TMDb.get_content_rating.return_value = "de/16"

        library = self._run(config)

        config.TMDb.get_content_rating.assert_called_once_with(603, True)
        library.Plex.editField.assert_called_once_with("contentRating", "de/16")

    def test_passes_the_library_type_for_shows(self):
        config = MagicMock()
        config.TMDb.get_item.return_value = SimpleNamespace(tmdb_id=1399)
        config.TMDb.get_content_rating.return_value = "de/16"

        self._run(config, is_movie=False)

        config.TMDb.get_content_rating.assert_called_once_with(1399, False)

    def test_falls_back_to_the_next_source_without_a_certification(self):
        config = MagicMock()
        config.TMDb.get_item.return_value = SimpleNamespace(tmdb_id=603)
        config.TMDb.get_content_rating.return_value = None

        library = self._run(config)

        library.Plex.editField.assert_called_once_with("contentRating", "PG-13")

    def test_falls_back_to_the_next_source_when_tmdb_fails(self):
        ops_module.logger.reset_mock()
        config = MagicMock()
        config.TMDb.get_item.return_value = SimpleNamespace(tmdb_id=603)
        config.TMDb.get_content_rating.side_effect = ops_module.Failed("TMDb Error: No Movie found for TMDb ID 603")

        library = self._run(config)

        library.Plex.editField.assert_called_once_with("contentRating", "PG-13")
        ops_module.logger.error.assert_any_call("TMDb Error: No Movie found for TMDb ID 603")

    def test_keeps_the_current_rating_when_tmdb_is_unavailable(self):
        ops_module.logger.reset_mock()
        config = MagicMock()
        config.TMDb.get_item.return_value = SimpleNamespace(tmdb_id=603)
        config.TMDb.get_content_rating.side_effect = ops_module.ServiceError("TMDb Error: Service unavailable after 6 attempts")

        library = self._run(config)

        library.Plex.editField.assert_not_called()
        ops_module.logger.error.assert_any_call("TMDb Error: Service unavailable after 6 attempts")

    @pytest.mark.parametrize("server_type, expected", [("plex", "de/16"), ("silo", "de/16"), ("jellyfin", "FSK-16"), ("emby", "FSK-16")])
    def test_writes_the_country_form_the_server_uses(self, server_type, expected):
        config = MagicMock()
        config.TMDb.get_item.return_value = SimpleNamespace(tmdb_id=603)
        config.TMDb.get_content_rating.return_value = "de/16"

        with patch.object(ops_module, "is_native", return_value=False):
            library = self._run(config, server_type=server_type)

        library.Plex.editField.assert_called_once_with("contentRating", expected)

    def test_unchanged_emby_rating_is_not_rewritten(self):
        config = MagicMock()
        config.TMDb.get_item.return_value = SimpleNamespace(tmdb_id=603)
        config.TMDb.get_content_rating.return_value = "de/16"

        with patch.object(ops_module, "is_native", return_value=False):
            library = self._run(config, server_type="emby", content_rating="FSK-16")

        library.Plex.editField.assert_not_called()


@pytest.mark.parametrize("server_image", [None, "https://server.example/provider.png"])
def test_server_image_source_preserves_fallback_order(server_image):
    item = make_item(1, "Example")
    library = make_title_test_library([item])
    library.remove_title_parentheses = False
    library.server = SimpleNamespace(type_name="silo")
    library.mass_poster_update = {"source": "server", "sources": ["server", "tmdb"], "language": None, "ignore_locked": False, "ignore_overlays": False, "seasons": False, "episodes": False}
    library.find_item_assets.return_value = (None, None, None, None, None, None)
    library.item_has_overlay.return_value = False
    library.get_server_image.return_value = server_image
    library.poster_update.return_value = None
    config = MagicMock()
    config.TMDb.get_item.return_value = SimpleNamespace(poster_url="https://tmdb.example/poster.png")
    Operations(config=config, library=library).run_operations()
    library.get_server_image.assert_called_once_with(item, image_type="poster")
    library.poster_update.assert_called_once_with(item, None, tmdb=("server", server_image) if server_image else ("tmdb", "https://tmdb.example/poster.png"))


@pytest.mark.parametrize("sources", [["tmdb"], ["server", "tmdb"]])
@pytest.mark.parametrize("artwork", ["poster", "background", "logo"])
def test_image_language_applies_when_tmdb_is_a_fallback_source(artwork, sources):
    item = make_item(1, "Example")
    library = make_title_test_library([item])
    library.remove_title_parentheses = False
    library.server = SimpleNamespace(type_name="silo")
    setattr(library, f"mass_{artwork}_update", {"source": sources[0], "sources": sources, "language": "de", "ignore_locked": False, "ignore_overlays": False, "seasons": False, "episodes": False})
    library.find_item_assets.return_value = (None, None, None, None, None, None)
    library.item_has_overlay.return_value = False
    library.get_server_image.return_value = None
    update = getattr(library, f"{artwork}_update")
    update.return_value = None

    def tmdb_movie(language):
        logo = SimpleNamespace(iso_639_1=language, logo_url=f"https://tmdb.example/logo-{language}.png")
        return SimpleNamespace(tmdb_id=603, poster_url=f"https://tmdb.example/poster-{language}.png", backdrop_url=f"https://tmdb.example/background-{language}.png", logos=[logo])

    config = MagicMock()
    config.TMDb.language = "en"
    config.TMDb.get_item.return_value = tmdb_movie("en")
    config.TMDb.get_movie.side_effect = lambda tmdb_id, ignore_cache: tmdb_movie(config.TMDb.language)
    Operations(config=config, library=library).run_operations()
    update.assert_called_once_with(item, None, tmdb=("tmdb", f"https://tmdb.example/{artwork}-de.png"))
    assert config.TMDb.language == "en"


def test_server_image_source_preserves_local_asset_priority():
    item = make_item(1, "Example")
    library = make_title_test_library([item])
    library.remove_title_parentheses = False
    library.server = SimpleNamespace(type_name="silo")
    library.mass_poster_update = {"source": "server", "sources": ["server"], "language": None, "ignore_locked": False, "ignore_overlays": False, "seasons": False, "episodes": False}
    asset = SimpleNamespace(location="/assets/poster.png")
    library.find_item_assets.return_value = (asset, None, None, None, None, None)
    library.item_has_overlay.return_value = False
    library.poster_update.return_value = None
    Operations(config=MagicMock(), library=library).run_operations()
    library.get_server_image.assert_not_called()
    library.poster_update.assert_called_once_with(item, asset, tmdb=("server", None))


def test_server_image_source_uses_each_native_show_season_and_episode():
    show = make_item("show-one", "Example")
    season = make_item("season-one", "Season 1")
    episode = make_item("episode-one", "Episode 1")
    show.type, season.type, episode.type = "show", "season", "episode"
    season.seasonNumber = episode.seasonNumber = episode.episodeNumber = 1
    show.seasons = lambda: [season]
    season.episodes = lambda: [episode]
    library = make_title_test_library([show])
    library.remove_title_parentheses = False
    library.server = SimpleNamespace(type_name="silo")
    library.is_movie, library.is_show = False, True
    library.query.side_effect = lambda method, *args, **kwargs: method(*args, **kwargs)
    library.mass_poster_update = {"source": "server", "sources": ["server"], "language": None, "ignore_locked": False, "ignore_overlays": False, "seasons": True, "episodes": True}
    library.find_item_assets.return_value = (None, None, None, None, None, None)
    library.item_has_overlay.return_value = False
    library.get_server_image.side_effect = lambda item, image_type: "https://provider.example/" + item.ratingKey
    library.poster_update.return_value = None
    config = MagicMock()
    config.TMDb.get_item.return_value = None
    Operations(config=config, library=library).run_operations()
    assert [call.args[0] for call in library.get_server_image.call_args_list] == [show, season, episode]
    assert [call.args[0] for call in library.poster_update.call_args_list] == [show, season, episode]
    for call in library.poster_update.call_args_list:
        assert call.kwargs["tmdb"] == ("server", "https://provider.example/" + call.args[0].ratingKey)


def test_run_operations_scopes_basics_ids_and_clears_genres_without_the_body():
    imdb = IMDb(requests=MagicMock(), cache=None, default_dir="/tmp")
    imdb._genres = {"tt9999999": ["Horror"]}
    imdb._basics_ids = {"tt0000009"}
    library = SimpleNamespace(imdb_map={"tt0111161": [1]}, imdb_rating_key_map={2: "tt0068646"})
    ops = Operations(config=SimpleNamespace(IMDb=imdb), library=library)
    seen = {}

    def body(target_keys=None):
        seen["target"] = target_keys
        seen["ids"] = set(imdb._basics_ids)
        return "ran"

    ops._run_operations = body
    assert ops.run_operations(target_keys={7}) == "ran"
    assert seen["target"] == {7}
    assert seen["ids"] == {"tt0111161", "tt0068646"}
    assert imdb._genres is None
    assert imdb._basics_ids == {"tt0000009"}


def test_run_operations_clears_basics_genres_when_the_body_raises():
    imdb = IMDb(requests=MagicMock(), cache=None, default_dir="/tmp")
    imdb._genres = {"tt0111161": ["Drama"]}
    imdb._basics_ids = {"tt0000009"}
    library = SimpleNamespace(imdb_map={"tt0111161": [1]}, imdb_rating_key_map={})
    ops = Operations(config=SimpleNamespace(IMDb=imdb), library=library)

    def body(target_keys=None):
        assert imdb._basics_ids == {"tt0111161"}
        raise RuntimeError("operations failed")

    ops._run_operations = body
    with pytest.raises(RuntimeError, match="operations failed"):
        ops.run_operations()
    assert imdb._genres is None
    assert imdb._basics_ids == {"tt0000009"}


def test_run_operations_leaves_a_mock_imdb_unchanged():
    config = MagicMock()
    sentinel = config.IMDb._genres
    library = MagicMock()
    ops = Operations(config=config, library=library)
    ops._run_operations = lambda target_keys=None: "ok"
    assert ops.run_operations() == "ok"
    assert config.IMDb._genres is sentinel
    library.get_all.assert_not_called()
