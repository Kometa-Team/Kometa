"""Tests for modules/plex.py — the Plex class.

Focuses on methods that can be tested in isolation without a real Plex
server connection.  Test instances are created via ``Plex.__new__`` with
manually-set attributes.
"""

from __future__ import annotations

import os
from types import SimpleNamespace
from typing import cast
from unittest.mock import MagicMock
from xml.etree.ElementTree import Element, ParseError, SubElement  # nosec B405

import pytest
from plexapi.audio import Album, Artist, Track
from plexapi.exceptions import BadRequest, NotFound
from plexapi.video import Episode, Movie, Season, Show
from requests.exceptions import ConnectionError, ConnectTimeout, ReadTimeout
from tenacity import wait_none

import modules.builder  # noqa: F401 — pre-import to break circular deps
from modules.plex import MusicMatcher, Plex, TracedPlexServer
from modules.util import Failed
from tests.conftest import FakeLogger
from tests.factories import FakePlexMetadata, make_builder, make_plex, make_plex_item

# ═══════════════════════════════════════════════════════════════════════
# Helpers
# ═══════════════════════════════════════════════════════════════════════


# ═══════════════════════════════════════════════════════════════════════
# image_update
# ═══════════════════════════════════════════════════════════════════════


class TestMDBListPrefetch:
    def test_prefetches_movie_tmdb_ids_and_imdb_fallbacks(self):
        config = SimpleNamespace(MDBList=MagicMock(limit=False))
        plex = make_plex(config=config)
        items = [make_plex_item(rating_key=1), make_plex_item(rating_key=2), make_plex_item(rating_key=3)]
        plex.get_ids = MagicMock(side_effect=[(101, None, "tt1"), (None, None, "tt2"), (303, None, None)])
        config.MDBList.get_items.side_effect = [{101: MagicMock(), 303: MagicMock()}, {"tt2": MagicMock()}]

        plex.prefetch_mdblist(items)

        assert config.MDBList.get_items.call_args_list == [
            (("tmdb", "movie", [101, 303]),),
            (("imdb", "movie", ["tt2"]),),
        ]

    def test_prefetches_show_tvdb_ids_and_deduplicates_items(self):
        config = SimpleNamespace(MDBList=MagicMock(limit=False))
        plex = make_plex(config=config, is_movie=False, is_show=True)
        item = make_plex_item(rating_key=1)
        plex.get_ids = MagicMock(return_value=(1001, 2001, "tt1"))
        config.MDBList.get_items.return_value = {2001: MagicMock()}

        plex.prefetch_mdblist([item, item])

        config.MDBList.get_items.assert_called_once_with("tvdb", "show", [2001])
        plex.get_ids.assert_called_once_with(item)

    def test_episode_items_are_deduplicated_by_parent_show(self):
        config = SimpleNamespace(MDBList=MagicMock(limit=False))
        plex = make_plex(config=config, is_movie=False, is_show=True)
        show = make_plex_item(rating_key=10)
        first = MagicMock(spec=Episode)
        second = MagicMock(spec=Episode)
        first.show.return_value = show
        second.show.return_value = show
        plex.get_ids = MagicMock(return_value=(None, 2001, "tt1"))
        config.MDBList.get_items.return_value = {2001: MagicMock()}

        plex.prefetch_mdblist([first, second])

        config.MDBList.get_items.assert_called_once_with("tvdb", "show", [2001])
        plex.get_ids.assert_called_once_with(show)

    def test_does_not_prefetch_after_limit_reached(self):
        config = SimpleNamespace(MDBList=MagicMock(limit=True))
        plex = make_plex(config=config)

        plex.prefetch_mdblist([make_plex_item()])

        config.MDBList.get_items.assert_not_called()

    def test_uses_imdb_fallback_when_primary_batch_omits_item(self):
        config = SimpleNamespace(MDBList=MagicMock(limit=False))
        plex = make_plex(config=config)
        items = [make_plex_item(rating_key=1), make_plex_item(rating_key=2)]
        fallback = MagicMock()
        plex.get_ids = MagicMock(side_effect=[(101, None, "tt1"), (202, None, "tt2")])
        config.MDBList.get_items.side_effect = [{101: MagicMock()}, {"tt2": fallback}]

        plex.prefetch_mdblist(items)

        assert config.MDBList.get_items.call_args_list == [
            (("tmdb", "movie", [101, 202]),),
            (("imdb", "movie", ["tt2"]),),
        ]
        config.MDBList.cache_item_alias.assert_called_once_with("tmdb", "movie", 202, fallback)


class TestIMDbPrefetch:
    def test_batches_ratings_and_genres_for_items_outside_the_library_pass(self):
        imdb = MagicMock()
        plex = make_plex(config=SimpleNamespace(IMDb=imdb))
        items = [make_plex_item(rating_key=1), make_plex_item(rating_key=2), make_plex_item(rating_key=1)]
        plex.get_ids = MagicMock(side_effect=[(None, None, "tt0111161"), (None, None, "tt0068646")])

        plex.prefetch_imdb(items, ratings=True, genres=True)

        imdb.cache_library_ratings.assert_called_once_with(["tt0111161", "tt0068646"])
        imdb.cache_library_genres.assert_called_once_with(["tt0111161", "tt0068646"])
        assert plex.get_ids.call_count == 2

    def test_episode_items_share_the_parent_show_id(self):
        imdb = MagicMock()
        plex = make_plex(config=SimpleNamespace(IMDb=imdb), is_movie=False, is_show=True)
        show = make_plex_item(rating_key=10)
        first = MagicMock(spec=Episode)
        second = MagicMock(spec=Episode)
        first.show.return_value = show
        second.show.return_value = show
        plex.get_ids = MagicMock(return_value=(None, None, "tt0096697"))

        plex.prefetch_imdb([first, second], ratings=True)

        imdb.cache_library_ratings.assert_called_once_with(["tt0096697"])
        imdb.cache_library_genres.assert_not_called()
        plex.get_ids.assert_called_once_with(show)

    def test_skips_when_imdb_is_not_configured(self):
        plex = make_plex(config=SimpleNamespace(IMDb=None))
        plex.get_ids = MagicMock()

        plex.prefetch_imdb([make_plex_item()], ratings=True, genres=True)

        plex.get_ids.assert_not_called()


class TestGetAll:
    def test_targeted_fetch_precedes_cache_and_does_not_replace_top_level_cache(self, monkeypatch):
        import modules.plex as plex_module

        cached_item = SimpleNamespace(ratingKey=10)
        target_item = SimpleNamespace(ratingKey=42)
        plex = make_plex(_all_items=[cached_item])
        plex.name = "Shows"
        plex.Plex.key = 1
        plex.Plex.findItems.return_value = [target_item]
        plex.Plex._server.query.return_value = MagicMock()
        monkeypatch.setattr(plex_module, "filter_items", lambda items, *_args, **_kwargs: items)

        assert plex.get_all(target_keys={42}) == [target_item]

        plex.Plex._server.query.assert_called_once_with("/library/metadata/42?includeGuids=1")
        assert plex._all_items == [cached_item]

    def test_targeted_fetch_failure_does_not_fall_back_to_full_library(self):
        plex = make_plex()
        plex.name = "Shows"
        plex.Plex.key = 1
        plex.Plex._server.query.side_effect = BadRequest("target fetch failed")

        with pytest.raises(BadRequest, match="target fetch failed"):
            plex.get_all(target_keys={42})
        plex.Plex._server.query.assert_called_once_with("/library/metadata/42?includeGuids=1")
        plex.Plex._server.query.assert_called_once_with("/library/metadata/42?includeGuids=1")


class TestUploadTheme:
    def test_uploads_theme_from_url(self):
        plex = make_plex()
        item = make_plex_item(rating_key=123)

        plex.upload_theme(item, url="https://example.com/theme music.mp3")

        plex.PlexServer.query.assert_called_once_with(
            "/library/metadata/123/themes?url=https%3A%2F%2Fexample.com%2Ftheme+music.mp3",
            method=plex.PlexServer._session.post,
        )

    def test_uploads_theme_from_file(self, tmp_path):
        plex = make_plex()
        item = make_plex_item(rating_key=456)
        theme_path = tmp_path / "theme.mp3"
        theme_path.write_bytes(b"theme data")

        plex.upload_theme(item, filepath=str(theme_path))

        plex.PlexServer.query.assert_called_once_with(
            "/library/metadata/456/themes",
            method=plex.PlexServer._session.post,
            data=b"theme data",
        )


class TestImageUpdate:
    def test_tmdb_reset_returns_structured_result_and_logs_success(self):
        import modules.plex as plex_module

        plex = make_plex(mass_poster_update={"source": "tmdb", "language": None})
        plex.upload_poster = MagicMock()
        plex.item_labels = MagicMock(return_value=[])

        result = plex.image_update(make_plex_item(), None, tmdb=("tmdb", "https://image.tmdb.org/poster.jpg"), title="S01E01")

        assert result == ("Reset", "TMDb", "Updated")
        plex.upload_poster.assert_called_once()
        assert "S01E01 Poster | Reset from TMDb" in plex_module.logger.info_messages

    def test_missing_tmdb_reset_returns_missing_result_and_keeps_warning(self):
        import modules.plex as plex_module

        plex = make_plex(mass_poster_update={"source": "tmdb", "language": None})

        result = plex.image_update(make_plex_item(), None, tmdb=("tmdb", None), title="S01E01")

        assert result == ("Reset", "TMDb", "Missing")
        assert "S01E01 Poster | No Reset Image Found" in plex_module.logger.warning_messages

    def test_asset_reset_is_counted_under_actual_source(self):
        plex = make_plex(mass_poster_update={"source": "tmdb", "language": None})
        plex.upload_poster = MagicMock()
        plex.item_labels = MagicMock(return_value=[])

        result = plex.image_update(make_plex_item(), SimpleNamespace(location="/assets/poster.jpg"), tmdb=("tmdb", "https://image.tmdb.org/poster.jpg"))

        assert result == ("Reset", "Assets", "Updated")

    def test_poster_reset_removing_overlay_invalidates_item_cache(self):
        item = make_plex_item(rating_key=42)
        plex = make_plex(
            mass_poster_update={"source": "tmdb", "language": None},
            cached_items={42: (item, True)},
            filter_attr_cache={(42, "labels"): ["Overlay"], (7, "labels"): ["Keep"]},
        )
        plex.upload_poster = MagicMock()
        plex.item_labels = MagicMock(return_value=[SimpleNamespace(tag="Overlay")])
        plex.edit_tags = MagicMock(return_value="Label | -Overlay")

        result = plex.image_update(item, None, tmdb=("tmdb", "https://image.tmdb.org/poster.jpg"))

        assert result == ("Reset", "TMDb", "Updated")
        plex.edit_tags.assert_called_once_with("label", item, remove_tags="Overlay", do_print=False)
        assert plex.cached_items == {}
        assert plex.filter_attr_cache == {(7, "labels"): ["Keep"]}


class TestUploadImages:
    @pytest.fixture
    def gateway_upload(self, monkeypatch):
        import modules.library as library_module
        import modules.plex as plex_module
        from modules.poster import ImageData

        test_logger = MagicMock()
        monkeypatch.setattr(library_module, "logger", test_logger)
        cache = MagicMock()
        cache.query_image_map.return_value = (None, None, None)
        plex = make_plex(config=SimpleNamespace(Cache=cache), image_table_name="images")
        plex.reload = MagicMock()
        monkeypatch.setattr(plex_module, "logger", test_logger)
        sleeps = []
        monkeypatch.setattr(Plex._upload_image_request.retry, "sleep", sleeps.append)
        item = make_plex_item(title="Gil Netter (Producer)")

        def run(artwork):
            image = ImageData(f"url_{artwork}", "https://example.com/image.jpg", image_type=artwork, is_url=True)
            return plex.upload_images(item, **{artwork: image})

        return plex, item, cache, test_logger, sleeps, run

    @pytest.mark.parametrize("artwork, method", [("poster", "uploadPoster"), ("background", "uploadArt"), ("logo", "uploadLogo"), ("square_art", "uploadSquareArt")])
    @pytest.mark.parametrize("status", [502, 503, 504])
    def test_gateway_upload_recovers(self, gateway_upload, artwork, method, status):
        plex, item, cache, test_logger, sleeps, run = gateway_upload
        upload = getattr(item, method)
        upload.side_effect = [BadRequest(f"({status}) gateway error"), BadRequest(f"({status}) gateway error"), None]

        result = run(artwork)

        assert result[("poster", "background", "logo", "square_art").index(artwork)] is True
        assert upload.call_count == 3
        assert sleeps == [2, 5]
        plex.reload.assert_called_once_with(item, force=True)
        cache.update_image_map.assert_called_once()
        test_logger.error.assert_not_called()
        test_logger.stacktrace.assert_not_called()

    @pytest.mark.parametrize("artwork, method", [("poster", "uploadPoster"), ("background", "uploadArt"), ("logo", "uploadLogo"), ("square_art", "uploadSquareArt")])
    @pytest.mark.parametrize("status", [502, 503, 504])
    def test_gateway_upload_exhausted_logs_details_without_traceback(self, gateway_upload, artwork, method, status):
        plex, item, cache, test_logger, sleeps, run = gateway_upload
        upload = getattr(item, method)
        upload.side_effect = BadRequest(f"({status}) gateway error; sensitive Plex request details")

        assert run(artwork) == (False, False, False, False)

        assert upload.call_count == 3
        assert sleeps == [2, 5]
        plex.reload.assert_not_called()
        item.refresh.assert_not_called()
        cache.update_image_map.assert_not_called()
        test_logger.stacktrace.assert_not_called()
        test_logger.error.assert_called_once()
        message = test_logger.error.call_args.args[0]
        assert "Gil Netter (Producer)" in message
        assert f"HTTP {status} after 3 upload attempts" in message
        assert "https://example.com/image.jpg" in message
        assert "Continuing the run" in message
        assert "sensitive Plex request details" not in message

    @pytest.mark.parametrize("artwork, method", [("poster", "uploadPoster"), ("background", "uploadArt"), ("logo", "uploadLogo"), ("square_art", "uploadSquareArt")])
    @pytest.mark.parametrize("url", [False, True])
    def test_direct_upload_helpers_retry_and_identify_image(self, gateway_upload, artwork, method, url):
        plex, item, cache, test_logger, sleeps, run = gateway_upload
        image = "https://example.com/image.jpg" if url else "/posters/local.jpg"
        upload = getattr(item, method)
        upload.side_effect = [BadRequest("(503) sensitive request text"), None]

        getattr(plex, f"upload_{artwork}")(item, image, url=url)

        assert upload.call_count == 2
        upload.assert_called_with(**{"url" if url else "filepath": image})
        assert sleeps == [2]
        message = test_logger.info.call_args.args[0]
        assert item.title in message
        assert artwork in message
        assert image in message
        assert "sensitive request text" not in message

    @pytest.mark.parametrize("artwork, method", [("poster", "uploadPoster"), ("background", "uploadArt"), ("logo", "uploadLogo"), ("square_art", "uploadSquareArt")])
    def test_direct_upload_exhaustion_is_not_retried_by_outer_policy(self, gateway_upload, artwork, method):
        from modules.util import PlexImageUploadError

        plex, item, cache, test_logger, sleeps, run = gateway_upload
        getattr(item, method).side_effect = BadRequest("(502) sensitive request text")

        with pytest.raises(PlexImageUploadError) as error:
            getattr(plex, f"upload_{artwork}")(item, "/posters/local.jpg")

        assert getattr(item, method).call_count == 3
        assert sleeps == [2, 5]
        assert item.title in str(error.value)
        assert artwork in str(error.value)
        assert "/posters/local.jpg" in str(error.value)
        assert "sensitive request text" not in str(error.value)

    @pytest.mark.parametrize("artwork, method", [("poster", "uploadPoster"), ("background", "uploadArt"), ("logo", "uploadLogo"), ("square_art", "uploadSquareArt")])
    def test_reset_failure_does_not_lock_artwork_or_remove_overlay_label(self, gateway_upload, artwork, method):
        plex, item, cache, test_logger, sleeps, run = gateway_upload
        setattr(plex, f"mass_{artwork}_update", {"source": "tmdb"})
        plex.query = MagicMock()
        plex.edit_tags = MagicMock()
        getattr(item, method).side_effect = BadRequest("(504) gateway timeout")

        assert plex.image_update(item, None, tmdb=("tmdb", "https://example.com/image.jpg"), image_type=artwork) == ("Reset", "TMDb", "Failed")

        assert getattr(item, method).call_count == 3
        plex.query.assert_not_called()
        plex.edit_tags.assert_not_called()
        test_logger.stacktrace.assert_not_called()

    @pytest.mark.parametrize("message", ["(400) bad_request", "(404) not_found", "(401) unauthorized", "(400) body mentions (502)"])
    def test_permanent_upload_error_is_not_retried_and_retains_traceback(self, gateway_upload, message):
        plex, item, cache, test_logger, sleeps, run = gateway_upload
        item.uploadPoster.side_effect = BadRequest(message)

        assert run("poster") == (False, False, False, False)

        item.uploadPoster.assert_called_once()
        item.refresh.assert_called_once()
        assert sleeps == []
        test_logger.stacktrace.assert_called_once()
        cache.update_image_map.assert_not_called()

    def test_exhausted_poster_upload_still_updates_background(self, gateway_upload):
        from modules.poster import ImageData

        plex, item, cache, test_logger, sleeps, run = gateway_upload
        item.uploadPoster.side_effect = BadRequest("(502) bad_gateway")
        poster = ImageData("url_poster", "https://example.com/poster.jpg")
        background = ImageData("url_background", "https://example.com/background.jpg", image_type="background")

        result = plex.upload_images(item, poster=poster, background=background)

        assert result == (False, True, False, False)
        assert item.uploadPoster.call_count == 3
        item.uploadArt.assert_called_once_with(url=background.location)
        cache.update_image_map.assert_called_once_with(item.ratingKey, "images_backgrounds", "", background.compare)
        test_logger.stacktrace.assert_not_called()

    def test_local_image_upload_uses_gateway_retries(self, gateway_upload):
        from modules.poster import ImageData

        plex, item, cache, test_logger, sleeps, run = gateway_upload
        plex.validate_image_size = MagicMock(return_value=True)
        image = ImageData("file_poster", "/posters/local.jpg", is_url=False, compare="local-image")
        item.uploadPoster.side_effect = [BadRequest("(503) service_unavailable"), None]

        assert plex.upload_images(item, poster=image) == (True, False, False, False)

        assert item.uploadPoster.call_count == 2
        item.uploadPoster.assert_called_with(filepath=image.location)
        assert sleeps == [2]
        test_logger.stacktrace.assert_not_called()

    @pytest.mark.parametrize("artwork, method", [("poster", "uploadPoster"), ("background", "uploadArt"), ("logo", "uploadLogo"), ("square_art", "uploadSquareArt")])
    @pytest.mark.parametrize("timeout", [ReadTimeout, ConnectTimeout])
    def test_upload_timeout_retries_and_logs_without_traceback(self, monkeypatch, artwork, method, timeout):
        import modules.library as library_module

        test_logger = MagicMock()
        monkeypatch.setattr(library_module, "logger", test_logger)
        cache = MagicMock()
        cache.query_image_map.return_value = (None, None, None)
        plex = make_plex(config=SimpleNamespace(Cache=cache), image_table_name="images")
        plex.reload = MagicMock()
        # Exercise the real retry policy without waiting between attempts.
        monkeypatch.setattr(Plex._upload_image.retry, "wait", wait_none())
        item = make_plex_item(rating_key=123)
        getattr(item, method).side_effect = timeout("Plex did not respond")
        image = SimpleNamespace(
            compare="artwork",
            attribute=f"url_{artwork}",
            message="artwork URL",
            is_url=True,
            location="https://example.com/image.jpg",
            is_poster=artwork == "poster",
            is_background=artwork == "background",
            is_square_art=artwork == "square_art",
        )

        result = plex.upload_images(item, **{artwork: image})

        assert result == (False, False, False, False)
        assert getattr(item, method).call_count == 6
        test_logger.error.assert_called_once_with(f"Plex Error: Plex server timed out while updating url_{artwork} artwork URL")
        test_logger.stacktrace.assert_not_called()
        cache.update_image_map.assert_not_called()

    def test_plex_timeout_removing_overlay_does_not_abort(self, monkeypatch):
        import modules.library as library_module

        test_logger = FakeLogger()
        monkeypatch.setattr(library_module, "logger", test_logger)
        plex = make_plex(config=SimpleNamespace(Cache=None))
        plex.image_table_name = "images"
        plex.show_asset_not_needed = False
        plex.reload = MagicMock()
        plex.item_labels = MagicMock(return_value=[SimpleNamespace(tag="Overlay")])
        plex._upload_image = MagicMock()
        item = make_plex_item(rating_key=123)
        item.removeLabel.side_effect = ReadTimeout("Plex did not respond")
        poster = SimpleNamespace(compare="poster", attribute="asset_directory", message="poster")

        result = plex.upload_images(item, poster=poster, overlay=True)

        assert result == (False, False, False, False)
        plex._upload_image.assert_not_called()
        assert "Plex Error: Plex server timed out while updating asset_directory poster" in test_logger.error_messages


# ═══════════════════════════════════════════════════════════════════════
# validate_image_size
# ═══════════════════════════════════════════════════════════════════════


class TestValidateImageSize:
    def test_returns_true_when_under_limit(self, tmp_path):
        plex = make_plex()
        path = tmp_path / "small.jpg"
        path.write_bytes(b"a" * 100)
        assert plex.validate_image_size(SimpleNamespace(location=str(path), compare="abc")) is True

    def test_returns_false_when_over_limit(self, tmp_path, monkeypatch):
        import modules.plex as plex_module

        monkeypatch.setattr(plex_module, "MAX_IMAGE_SIZE", 50)
        plex = make_plex()
        path = tmp_path / "large.jpg"
        path.write_bytes(b"a" * 100)
        assert plex.validate_image_size(SimpleNamespace(location=str(path), compare="abc")) is False

    def test_zero_byte_file_under_limit(self, tmp_path):
        plex = make_plex()
        path = tmp_path / "empty.jpg"
        path.write_bytes(b"")
        assert plex.validate_image_size(SimpleNamespace(location=str(path), compare="abc")) is True

    def test_exactly_at_limit(self, tmp_path, monkeypatch):
        import modules.plex as plex_module

        monkeypatch.setattr(plex_module, "MAX_IMAGE_SIZE", 10)
        plex = make_plex()
        path = tmp_path / "exact.jpg"
        path.write_bytes(b"1234567890")  # 10 bytes
        assert plex.validate_image_size(SimpleNamespace(location=str(path), compare="abc")) is False


# ═══════════════════════════════════════════════════════════════════════
# notify / notify_delete
# ═══════════════════════════════════════════════════════════════════════


class TestNotify:
    def test_notify_delegates_to_config(self):
        mock_config = MagicMock()
        plex = make_plex(config=mock_config, PlexServer=SimpleNamespace(friendlyName="MyServer"))
        plex.notify("Something happened", collection="Test Collection")
        mock_config.notify.assert_called_once()
        args, kwargs = mock_config.notify.call_args
        assert kwargs.get("server") == "MyServer"
        assert kwargs.get("collection") == "Test Collection"

    def test_notify_delete_delegates_to_config(self):
        mock_config = MagicMock()
        plex = make_plex(config=mock_config, PlexServer=SimpleNamespace(friendlyName="MyServer"))
        plex.notify_delete("Collection removed")
        mock_config.notify_delete.assert_called_once()
        args, kwargs = mock_config.notify_delete.call_args
        assert kwargs.get("server") == "MyServer"
        assert kwargs.get("library") == "Test Library"

    def test_notify_playlist_delete_omits_library(self):
        mock_config = MagicMock()
        plex = make_plex(config=mock_config, PlexServer=SimpleNamespace(friendlyName="MyServer"))
        plex.notify_delete("Playlist removed", playlist=True)
        mock_config.notify_delete.assert_called_once_with("Playlist removed", server="MyServer", library=None)


# ═══════════════════════════════════════════════════════════════════════
# search keys
# ═══════════════════════════════════════════════════════════════════════


class TestSearchKeys:
    def test_folder_location_uses_plex_source_filter(self):
        list_filters = MagicMock(
            return_value=[
                SimpleNamespace(filter="genre", title="Genre"),
                SimpleNamespace(filter="source", title="Folder Location"),
            ]
        )
        section = SimpleNamespace(
            TYPE="movie",
            listFilters=list_filters,
        )
        plex = make_plex(Plex=section)

        assert plex.get_search_key("folder_location") == "source"
        list_filters.assert_called_once_with("movie")

    def test_folder_location_uses_requested_track_filter_type(self):
        list_filters = MagicMock(return_value=[SimpleNamespace(filter="source", title="Folder Location")])
        section = SimpleNamespace(TYPE="artist", listFilters=list_filters)
        plex = make_plex(Plex=section, is_movie=False, type="Music")

        assert plex.get_search_key("folder_location", libtype="track") == "source"
        list_filters.assert_called_once_with("track")

    def test_folder_location_falls_back_to_filter_title(self):
        section = SimpleNamespace(
            TYPE="movie",
            listFilters=lambda libtype: [SimpleNamespace(filter="location", title="Folder Location")],
        )
        plex = make_plex(Plex=section)

        assert plex.get_search_key("folder_location") == "location"

    def test_audio_codec_uses_the_track_filter_advertised_by_plex(self):
        list_filters = MagicMock(return_value=[SimpleNamespace(filter="media.audioCodec", title="Audio Codec")])
        section = SimpleNamespace(TYPE="artist", listFilters=list_filters)
        plex = make_plex(Plex=section, is_movie=False, type="Music")

        assert plex.get_search_key("audio_codec") == "media.audioCodec"
        list_filters.assert_called_once_with("track")

    def test_folder_location_choices_map_paths_to_plex_location_ids(self):
        list_filters = MagicMock(return_value=[SimpleNamespace(filter="source", title="Folder Location")])
        section = SimpleNamespace(
            TYPE="movie",
            listFilters=list_filters,
        )
        plex = make_plex(Plex=section)
        plex.get_tags = MagicMock(
            return_value=[
                SimpleNamespace(title="/media/movies", key="7"),
                SimpleNamespace(title="/media/movies-4k", key="8"),
            ]
        )

        choices, names = plex.get_search_choices("folder_location", title=False, libtype="track")

        assert choices["/media/movies"] == "7"
        assert choices["/media/movies-4k"] == "8"
        assert names == ["/media/movies", "/media/movies-4k"]
        list_filters.assert_called_once_with("track")
        plex.get_tags.assert_called_once_with("track.source")

    def test_folder_location_raises_when_plex_does_not_expose_filter(self):
        section = SimpleNamespace(
            TYPE="movie",
            listFilters=lambda libtype: [SimpleNamespace(filter="genre", title="Genre")],
        )
        plex = make_plex(Plex=section)

        with pytest.raises(NotFound, match="folder_location"):
            plex.get_search_key("folder_location")

        with pytest.raises(Failed, match="folder_location not supported"):
            plex.get_search_choices("folder_location")


# ═══════════════════════════════════════════════════════════════════════
# item_labels
# ═══════════════════════════════════════════════════════════════════════


class TestItemLabels:
    def test_returns_labels_from_item(self):
        labels = [SimpleNamespace(tag="Kometa"), SimpleNamespace(tag="PMM")]
        item = make_plex_item(labels=labels)
        plex = make_plex()
        assert plex.item_labels(item) == labels

    def test_returns_empty_list_when_no_labels(self):
        item = make_plex_item(labels=[])
        plex = make_plex()
        assert plex.item_labels(item) == []


# ═══════════════════════════════════════════════════════════════════════
# find_poster_url
# ═══════════════════════════════════════════════════════════════════════


class TestFindPosterUrl:
    def test_returns_none_for_unknown_item(self):
        """Without TMDb mapping, find_poster_url returns None."""
        from plexapi.video import Movie

        item = MagicMock(spec=Movie)
        item.ratingKey = 1
        plex = make_plex(movie_rating_key_map={})
        url = plex.find_poster_url(item)
        assert url is None


# ═══════════════════════════════════════════════════════════════════════
# load_from_cache / load_list_from_cache
# ═══════════════════════════════════════════════════════════════════════


class TestLoadFromCache:
    def test_cache_hit(self):
        item = make_plex_item(rating_key=101)
        plex = make_plex(cached_items={101: (item, True)})
        assert plex.load_from_cache(101) is item

    def test_cache_miss(self):
        plex = make_plex()
        assert plex.load_from_cache(999) is None


class TestLoadListFromCache:
    def test_all_hit(self):
        items = {1: make_plex_item(rating_key=1), 2: make_plex_item(rating_key=2)}
        plex = make_plex(cached_items={k: (v, True) for k, v in items.items()})
        result = plex.load_list_from_cache([1, 2])
        assert len(result) == 2
        assert result[0] is items[1]

    def test_partial_miss(self):
        items = {1: make_plex_item(rating_key=1)}
        plex = make_plex(cached_items={1: (items[1], True)})
        result = plex.load_list_from_cache([1, 999])
        assert len(result) == 1
        assert result[0] is items[1]

    def test_all_miss(self):
        plex = make_plex()
        assert plex.load_list_from_cache([999, 888]) == []


# ═══════════════════════════════════════════════════════════════════════
# search / exact_search
# ═══════════════════════════════════════════════════════════════════════


class TestSearch:
    def test_search_calls_plex_library(self):
        mock_lib = MagicMock()
        mock_lib.search.return_value = [make_plex_item()]
        plex = make_plex(Plex=mock_lib)
        results = plex.search(title="Test", libtype="movie")
        mock_lib.search.assert_called_once_with(title="Test", sort=None, maxresults=None, libtype="movie")
        assert len(results) == 1

    def test_exact_search_with_year(self):
        mock_lib = MagicMock()
        mock_lib.search.return_value = [make_plex_item()]
        plex = make_plex(Plex=mock_lib)
        plex.exact_search(title="Test Movie", year=2023)
        mock_lib.search.assert_called_once_with(libtype=None, **{"title=": "Test Movie", "year": 2023})


# ═══════════════════════════════════════════════════════════════════════
# fetch_item
# ═══════════════════════════════════════════════════════════════════════


class TestFetchItem:
    def test_returns_cached_item(self):
        item = make_plex_item(rating_key=101)
        plex = make_plex(cached_items={101: (item, True)})
        plex.reload = MagicMock(return_value=item)
        result = plex.fetch_item(101)
        assert result is item

    def test_raises_failed_for_missing(self):
        from plexapi.exceptions import NotFound as PlexNotFound

        plex = make_plex()
        plex.fetchItem = MagicMock(side_effect=PlexNotFound("not found"))
        plex.item_reload = MagicMock()
        import modules.util as util

        with pytest.raises(util.Failed, match="not found"):
            plex.fetch_item(999)


class FakeItemServer(TracedPlexServer):
    """Answers /library/metadata/<keys> like Plex does, for one or more keys, and records the path of every request.

    ``items`` maps a rating key to the attributes of the item; ``labels`` in it becomes Label tags.
    """

    def __init__(self, items):
        self._server = self
        self.items = items
        self.requests = []

    def query(self, key, method=None, headers=None, params=None, timeout=None, **kwargs):
        self.requests.append(key)
        found = [int(k) for k in key.split("?")[0].rsplit("/", 1)[1].split(",") if int(k) in self.items]
        if not found:
            raise NotFound(f"(404) not_found; {key}")
        # Plex names only the library of the first item here, also when the others belong to another one.
        container = Element("MediaContainer", size=str(len(found)), librarySectionID=self.items[found[0]].get("librarySectionID", "1"))
        for rating_key in found:
            attributes = {"type": "episode", "title": f"Episode {rating_key}", "librarySectionID": "1", **self.items[rating_key]}
            labels = attributes.pop("labels", [])
            suffix = "/children" if attributes["type"] in ("show", "season") else ""
            element = SubElement(container, "Directory" if suffix or attributes["type"] == "collection" else "Video", ratingKey=str(rating_key), key=f"/library/metadata/{rating_key}{suffix}", **attributes)
            for label in labels:
                SubElement(element, "Label", tag=label)
        return container


class TestItemsNotLoadedYet:
    """Seasons, episodes, albums and tracks are not in the library listing, so a builder has to load them by rating key."""

    @staticmethod
    def _library(items, **attrs):
        plex = make_plex(is_movie=False, is_show=True, PlexServer=FakeItemServer(items), **attrs)
        return plex, plex.PlexServer

    @staticmethod
    def _run_builder(monkeypatch, plex, ids, **attrs):
        logger = FakeLogger()
        monkeypatch.setattr(modules.builder, "logger", logger)
        builder = make_builder(library=plex, libraries=[plex], builder_level="episode", **attrs)
        builder.filter_and_save_items([(rating_key, "ratingKey") for rating_key in ids])
        return builder, logger

    def test_one_request_loads_an_item_completely(self):
        plex, server = self._library({7: {"labels": ["Kids"]}})

        item = plex.fetch_item(7)

        assert [label.tag for label in item.labels] == ["Kids"]
        # PlexAPI requests an item again when an empty field is read, unless that is switched off.
        assert item.audienceRating is None and item.writers == []
        assert plex.fetch_item("7") is item
        assert server.requests == ["/library/metadata/7"]

        server.items[7] = {"labels": ["Kids", "New"]}
        plex.reload(item, force=True)
        assert [label.tag for label in item.labels] == ["Kids", "New"]
        assert server.requests == ["/library/metadata/7"] * 2

    def test_partly_loaded_item_is_still_reloaded(self):
        plex, server = self._library({7: {"labels": ["Kids"]}})
        listed = server.fetchItem(7)
        plex.cached_items[7] = (listed, False)
        server.requests.clear()

        assert plex.fetch_item(7) is listed
        assert plex.cached_items[7] == (listed, True)
        assert server.requests == ["/library/metadata/7"]

    def test_loaded_item_drops_its_old_filter_values(self, monkeypatch):
        old = {(1, "labels"): ["old"], (2, "labels"): ["old"], (9, "labels"): ["other"]}
        plex, _ = self._library({1: {}, 2: {}, 3: {}}, filter_attr_cache=dict(old))
        self._run_builder(monkeypatch, plex, [1, 3])
        plex.fetch_item(2)

        assert plex.filter_attr_cache == {(9, "labels"): ["other"]}

    def test_builder_loads_new_items_in_batches_and_only_once(self, monkeypatch):
        keys = list(range(250, 0, -1))
        plex, server = self._library({key: {} for key in keys})

        builder, _ = self._run_builder(monkeypatch, plex, [*keys, 250, 1])
        self._run_builder(monkeypatch, plex, keys)

        assert [item.ratingKey for item in builder.found_items] == keys
        assert server.requests == ["/library/metadata/" + ",".join(map(str, chunk)) for chunk in (keys[:100], keys[100:200], keys[200:])]

    def test_batch_leaves_the_same_items_as_loading_them_one_by_one(self, monkeypatch):
        items = {1: {"labels": ["A"]}, 2: {"librarySectionID": "2", "labels": ["B"], "summary": "Text"}, 3: {"type": "show", "childCount": "2"}, 4: {"type": "season"}}
        plex, server = self._library(items)

        def kept(item):
            values = {name: value for name, value in vars(item).items() if name not in ("_data", "_parent", "labels")}
            return values, [label.tag for label in item.labels]

        self._run_builder(monkeypatch, plex, items)
        loaded = {key: kept(item) for key, (item, is_full) in plex.cached_items.items() if is_full}

        assert loaded == {key: kept(plex.item_reload(server.fetchItem(key))) for key in items}

    def test_item_that_is_gone_fails_alone(self, monkeypatch):
        plex, _ = self._library({1: {}, 3: {}})

        builder, logger = self._run_builder(monkeypatch, plex, [1, 2, 3])

        assert [item.ratingKey for item in builder.found_items] == [1, 3]
        assert [str(message) for message in logger.error_messages] == ["Plex Error: Item 2 not found"]

    def test_item_without_a_rating_key_does_not_stop_the_others(self, monkeypatch):
        plex, server = self._library({1: {}, 3: {}})
        answer = server.query

        def query(key, **kwargs):
            container = answer(key, **kwargs)
            if "," in key:
                container.insert(1, Element("Video", type="episode", key="/library/metadata/2", title="Episode 2"))
            return container

        monkeypatch.setattr(server, "query", query)
        builder, logger = self._run_builder(monkeypatch, plex, [1, 2, 3])

        assert [item.ratingKey for item in builder.found_items] == [1, 3]
        assert [str(message) for message in logger.error_messages] == ["Plex Error: Item 2 not found"]

    def test_key_of_a_collection_is_refused(self, monkeypatch):
        plex, _ = self._library({1: {}, 2: {"type": "collection"}})

        builder, logger = self._run_builder(monkeypatch, plex, [1, 2])

        assert [item.ratingKey for item in builder.found_items] == [1]
        assert [str(message) for message in logger.error_messages] == ["Plex Error: Item 2 not found"]
        assert 2 not in plex.cached_items

    @pytest.mark.parametrize("error", [BadRequest("(500) internal_server_error"), ReadTimeout("slow"), ConnectionError("reset"), ParseError("cut off"), None], ids=["500", "timeout", "reset", "cut off", "empty answer"])
    def test_failed_batch_falls_back_to_single_requests(self, monkeypatch, error):
        plex, server = self._library({key: {} for key in range(1, 151)})
        answer = server.query

        def query(key, **kwargs):
            if "," in key:
                server.requests.append(key)
                if error is None:
                    return None
                raise error
            return answer(key, **kwargs)

        monkeypatch.setattr(server, "query", query)
        builder, logger = self._run_builder(monkeypatch, plex, range(1, 151))

        assert [item.ratingKey for item in builder.found_items] == list(range(1, 151))
        assert logger.error_messages == []
        # One failure is enough to stop asking for batches, so a slow server does not have to time out for each of them.
        assert len([path for path in server.requests if "," in path]) == 1
        assert len(server.requests) == 151

    def test_ignored_and_known_items_are_not_requested(self, monkeypatch):
        plex, server = self._library({key: {} for key in range(1, 5)}, movie_map={}, show_map={555: [2]}, imdb_map={})
        plex.fetch_item(1)
        server.requests.clear()

        builder, _ = self._run_builder(monkeypatch, plex, [1, 2, 3, 4], ignore_ids=[555])

        assert [item.ratingKey for item in builder.found_items] == [1, 3, 4]
        assert server.requests == ["/library/metadata/3,4"]


# ═══════════════════════════════════════════════════════════════════════
# delete
# ═══════════════════════════════════════════════════════════════════════


class TestDelete:
    def test_delete_calls_server_delete_and_notifies_collection(self):
        item = make_plex_item(type="collection")
        mock_config = MagicMock()
        plex = make_plex(config=mock_config, PlexServer=SimpleNamespace(friendlyName="MyServer"))
        plex.delete(item)
        item.delete.assert_called_once()
        mock_config.notify_delete.assert_called_once_with("Collection Test Item deleted", server="MyServer", library="Test Library")

    def test_delete_notifies_playlist_without_library(self):
        item = make_plex_item(title="My Playlist", type="playlist")
        mock_config = MagicMock()
        plex = make_plex(config=mock_config, PlexServer=SimpleNamespace(friendlyName="MyServer"))

        plex.delete(item)

        mock_config.notify_delete.assert_called_once_with("Playlist My Playlist deleted", server="MyServer", library=None)

    def test_delete_can_suppress_notification(self):
        item = make_plex_item(type="playlist")
        mock_config = MagicMock()
        plex = make_plex(config=mock_config)

        plex.delete(item, notify=False)

        item.delete.assert_called_once()
        mock_config.notify_delete.assert_not_called()

    def test_failed_delete_does_not_notify(self):
        item = make_plex_item(type="collection")
        mock_config = MagicMock()
        plex = make_plex(config=mock_config)
        plex.query = MagicMock(side_effect=RuntimeError("delete failed"))

        with pytest.raises(Failed, match="Plex Error: Failed to delete Test Item"):
            plex.delete(item)

        mock_config.notify_delete.assert_not_called()

    def test_delete_collection_increments_run_stats_after_success(self):
        item = make_plex_item(type="collection")
        plex = make_plex()

        plex.delete_collection(item)

        assert plex.stats["deleted"] == 1

    def test_delete_collection_does_not_increment_run_stats_after_failure(self):
        item = make_plex_item(type="collection")
        plex = make_plex()
        plex.query = MagicMock(side_effect=RuntimeError("delete failed"))

        with pytest.raises(Failed, match="Plex Error: Failed to delete Test Item"):
            plex.delete_collection(item)

        assert plex.stats["deleted"] == 0

    def test_delete_user_playlist_includes_user(self):
        item = make_plex_item(title="My Playlist", type="playlist")
        mock_config = MagicMock()
        server = MagicMock()
        server.friendlyName = "MyServer"
        server.switchUser.return_value.playlist.return_value = item
        plex = make_plex(config=mock_config, PlexServer=server)

        plex.delete_user_playlist("My Playlist", "Friend")

        mock_config.notify_delete.assert_called_once_with("Playlist My Playlist deleted on User Friend", server="MyServer", library=None)

    def test_delete_user_playlist_can_suppress_notification(self):
        item = make_plex_item(title="My Playlist", type="playlist")
        mock_config = MagicMock()
        server = MagicMock()
        server.switchUser.return_value.playlist.return_value = item
        plex = make_plex(config=mock_config, PlexServer=server)

        plex.delete_user_playlist("My Playlist", "Friend", notify=False)

        item.delete.assert_called_once()
        mock_config.notify_delete.assert_not_called()


# ═══════════════════════════════════════════════════════════════════════
# moveItem retry behavior
# ═════════════════════════════════════════════════════════════════════


class TestMoveItemRetry:
    def test_bad_request_raises_failed_without_retry_error(self):
        import modules.util as util

        plex = make_plex()
        collection = MagicMock()
        collection.moveItem.side_effect = BadRequest("400 Bad Request")
        item = make_plex_item(title="Test Movie")

        with pytest.raises(util.Failed, match="Plex Error: Failed to move Test Movie: 400 Bad Request"):
            plex.moveItem(collection, item, None)

        collection.moveItem.assert_called_once_with(item, after=None)


class TestPlexRetryPolicy:
    def test_failed_is_terminal_for_generic_query(self):
        plex = make_plex()
        method = MagicMock(side_effect=Failed("terminal failure"))

        with pytest.raises(Failed, match="terminal failure"):
            plex.query(method)

        method.assert_called_once_with()

    def test_reload_wrapped_failed_is_terminal(self):
        plex = make_plex()
        plex.item_reload = MagicMock(side_effect=BadRequest("400 Bad Request"))
        item = make_plex_item(title="Test Movie")

        with pytest.raises(Failed, match="Item Failed to Load: 400 Bad Request"):
            plex.reload(item)

        plex.item_reload.assert_called_once_with(item)

    def test_query_collection_wraps_bad_request_without_retrying(self, monkeypatch):
        plex = make_plex()
        item = make_plex_item(title="Test Movie")
        item.addCollection.side_effect = BadRequest("400 Bad Request")
        monkeypatch.setattr(Plex.query_collection.retry, "wait", wait_none())

        with pytest.raises(Failed, match="Plex Error: Failed to add collection 'Favorites' to Test Movie: 400 Bad Request"):
            plex.query_collection(item, "Favorites")

        item.addCollection.assert_called_once_with("Favorites", locked=True)

    def test_get_actor_id_wraps_bad_request_without_retrying(self, monkeypatch):
        plex = make_plex()
        plex.Plex.hubSearch.side_effect = BadRequest("400 Bad Request")
        monkeypatch.setattr(Plex.get_actor_id.retry, "wait", wait_none())

        with pytest.raises(Failed, match="Plex Error: Failed to find person ID for 'Example Person': 400 Bad Request"):
            plex.get_actor_id("Example Person")

        plex.Plex.hubSearch.assert_called_once_with("Example Person")

    def test_exhausted_transient_error_reraises_underlying_exception(self, monkeypatch):
        plex = make_plex()
        plex.Plex.search.side_effect = ConnectionError("connection lost")
        monkeypatch.setattr(Plex.search.retry, "wait", wait_none())

        with pytest.raises(ConnectionError, match="connection lost"):
            plex.search(title="Test")

        assert plex.Plex.search.call_count == 6


# ════════════════════════════════════════════════════════════════════
# saveMultiEdits retry behavior
# ═══════════════════════════════════════════════════════════════════════


class TestSaveMultiEditsRetry:
    def test_retries_twice_then_succeeds(self, monkeypatch):
        import modules.plex as plex_module

        plex = make_plex()
        plex.Plex.saveMultiEdits.side_effect = [ReadTimeout("timeout-1"), ReadTimeout("timeout-2"), None]
        sleep_mock = MagicMock()
        monkeypatch.setattr(plex_module.time, "sleep", sleep_mock)

        plex._save_multi_edits_with_retry()

        assert plex.Plex.saveMultiEdits.call_count == 3
        sleep_mock.assert_any_call(2)
        sleep_mock.assert_any_call(5)
        assert any("attempt 1 timed out" in message for message in plex_module.logger.info_messages)
        assert any("attempt 2 timed out" in message for message in plex_module.logger.info_messages)

    def test_restores_batch_state_between_timeouts(self, monkeypatch):
        import modules.plex as plex_module

        plex = make_plex()
        plex.Plex._edits = {"items": [MagicMock()], "title.value": "New Title"}
        call_count = 0

        def save_multi_edits():
            nonlocal call_count
            call_count += 1
            if plex.Plex._edits is None:
                raise BadRequest("Batch multi-editing mode not enabled. Must call `batchMultiEdits()` first.")
            plex.Plex._edits = None
            if call_count == 1:
                raise ReadTimeout("timeout-1")

        plex.Plex.saveMultiEdits.side_effect = save_multi_edits
        sleep_mock = MagicMock()
        monkeypatch.setattr(plex_module.time, "sleep", sleep_mock)

        plex._save_multi_edits_with_retry()

        assert call_count == 2
        assert plex.Plex._edits is None

    def test_raises_after_third_timeout(self, monkeypatch):
        import modules.plex as plex_module
        import modules.util as util

        plex = make_plex()
        plex.Plex.saveMultiEdits.side_effect = [ReadTimeout("timeout-1"), ReadTimeout("timeout-2"), ReadTimeout("timeout-3")]
        sleep_mock = MagicMock()
        monkeypatch.setattr(plex_module.time, "sleep", sleep_mock)

        with pytest.raises(util.Failed, match="Plex Error: saveMultiEdits did not respond within the 30-second timeout"):
            plex._save_multi_edits_with_retry()

        assert plex.Plex.saveMultiEdits.call_count == 3
        sleep_mock.assert_any_call(2)
        sleep_mock.assert_any_call(5)
        assert any("attempt 2 timed out" in message for message in plex_module.logger.info_messages)


# ═══════════════════════════════════════════════════════════════════════
# reload
# ═══════════════════════════════════════════════════════════════════════


class TestReload:
    def test_item_reload_can_exclude_unused_elements(self):
        item = make_plex_item(rating_key=101)
        plex = make_plex()

        plex.item_reload(item, exclude_elements="Media,Role")

        assert item.reload.call_args.kwargs["excludeElements"] == "Media,Role"

    def test_reload_cached_item_does_not_refetch(self):
        item = make_plex_item(rating_key=101)
        plex = make_plex(cached_items={101: (item, True)})
        plex.item_reload = MagicMock()
        result = plex.reload(item)
        assert result is item
        plex.item_reload.assert_not_called()

    def test_reload_uncached_item_fetches(self):
        item = make_plex_item(rating_key=101)
        plex = make_plex()
        plex.item_reload = MagicMock()
        result = plex.reload(item)
        assert result is item
        plex.item_reload.assert_called_once_with(item)

    def test_limited_reload_is_not_cached_as_full(self):
        item = make_plex_item(rating_key=101)
        plex = make_plex(cached_items={101: (item, False)})
        plex.item_reload = MagicMock()

        plex.reload(item, exclude_elements="Media,Role")

        plex.item_reload.assert_called_once_with(item, exclude_elements="Media,Role")
        assert plex.cached_items[101] == (item, False)

        plex.reload(item)
        assert plex.item_reload.call_args_list[-1].args == (item,)
        assert plex.cached_items[101] == (item, True)

    def test_forced_limited_reload_downgrades_full_cache_entry(self):
        item = make_plex_item(rating_key=101)
        plex = make_plex(cached_items={101: (item, True)})
        plex.item_reload = MagicMock()

        plex.reload(item, force=True, exclude_elements="Media,Role")

        assert plex.cached_items[101] == (item, False)

    def test_real_reload_clears_filter_attr_cache_for_that_item(self):
        item = make_plex_item(rating_key=101)
        plex = make_plex(filter_attr_cache={(101, "genres"): ["stale"], (202, "genres"): ["untouched"]})
        plex.item_reload = MagicMock()
        plex.reload(item, force=True)
        assert (101, "genres") not in plex.filter_attr_cache
        assert (202, "genres") in plex.filter_attr_cache, "a different item's cached entries must not be touched"

    def test_cache_hit_reload_does_not_clear_filter_attr_cache(self):
        item = make_plex_item(rating_key=101)
        plex = make_plex(cached_items={101: (item, True)}, filter_attr_cache={(101, "genres"): ["Action"]})
        plex.item_reload = MagicMock()
        plex.reload(item)
        plex.item_reload.assert_not_called()
        assert plex.filter_attr_cache[(101, "genres")] == ["Action"]


class TestRefreshItemCacheAndMappings:
    def test_replaces_stale_items_and_all_rating_key_maps(self):
        fresh_item = make_plex_item(rating_key=202)
        plex = make_plex(is_movie=False, is_show=True)
        plex.is_music = False
        plex.schedule_mode = "full"
        plex.scheduled_item_keys = set()
        plex.get_all = MagicMock(return_value=[fresh_item])
        plex.map_guids = MagicMock()
        for attr in [
            "movie_map",
            "show_map",
            "imdb_map",
            "anidb_map",
            "reverse_anidb",
            "mal_map",
            "reverse_mal",
            "movie_rating_key_map",
            "show_rating_key_map",
            "imdb_rating_key_map",
            "plex_map",
        ]:
            setattr(plex, attr, {101: "stale"})
        plex.plex_map_levels = {"show"}
        plex.cached_items = {101: (make_plex_item(rating_key=101), True)}
        plex.filter_attr_cache = {(101, "genres"): ["stale"]}

        result = plex.refresh_item_cache_and_mappings()

        assert result == [fresh_item]
        plex.get_all.assert_called_once_with(load=True, ignore_schedule_scope=True)
        plex.map_guids.assert_called_once_with([fresh_item])
        assert plex.cached_items == {202: (fresh_item, False)}
        assert plex.filter_attr_cache == {}
        assert plex.plex_map_levels == set()
        for attr in [
            "movie_map",
            "show_map",
            "imdb_map",
            "anidb_map",
            "reverse_anidb",
            "mal_map",
            "reverse_mal",
            "movie_rating_key_map",
            "show_rating_key_map",
            "imdb_rating_key_map",
            "plex_map",
        ]:
            assert getattr(plex, attr) == {}


# ═══════════════════════════════════════════════════════════════════════
# check_filters / check_filter reload dedup
# ═══════════════════════════════════════════════════════════════════════


class TestImdbRatingCacheOnLibraryLoad:
    def test_map_guids_caches_ratings_after_the_library_loads(self, monkeypatch):
        monkeypatch.setattr("modules.library.logger", FakeLogger())
        library = MagicMock()
        library.anidb_map = {}
        library.mal_map = {}
        library.plex_map_levels = set()
        library.type = "Movie"
        Plex.map_guids(library, [])
        library.cache_imdb_ratings.assert_called_once_with()

    def test_cache_imdb_ratings_sends_that_librarys_ids(self):
        imdb = SimpleNamespace(cache_library_ratings=MagicMock())
        library = SimpleNamespace(name="Movies", imdb_map={"tt0111161": [1], "": [2], "tt0068646": [3]}, config=SimpleNamespace(IMDb=imdb))
        Plex.cache_imdb_ratings(library)
        imdb.cache_library_ratings.assert_called_once_with(["tt0111161", "tt0068646"])

    def test_cache_imdb_ratings_skips_silently_when_imdb_is_not_configured(self, monkeypatch):
        # Without the guard, the None.cache_library_ratings AttributeError would be swallowed and only show up as a logged error.
        logs = FakeLogger()
        monkeypatch.setattr("modules.library.logger", logs)
        library = SimpleNamespace(name="Movies", imdb_map={"tt0111161": [1]}, config=SimpleNamespace(IMDb=None))
        Plex.cache_imdb_ratings(library)
        assert library.imdb_map == {"tt0111161": [1]}
        assert logs.error_messages == []

    def test_cache_imdb_ratings_logs_and_continues_when_caching_fails(self, monkeypatch):
        logger = FakeLogger()
        monkeypatch.setattr("modules.library.logger", logger)
        imdb = SimpleNamespace(cache_library_ratings=MagicMock(side_effect=RuntimeError("db locked")))
        library = SimpleNamespace(name="Movies", imdb_map={"tt0111161": [1]}, config=SimpleNamespace(IMDb=imdb))
        Plex.cache_imdb_ratings(library)
        assert imdb.cache_library_ratings.called
        assert any("db locked" in message for message in logger.error_messages)


class TestImdbGenreCacheOnLibraryLoad:
    def test_map_guids_caches_genres_after_the_library_loads(self, monkeypatch):
        monkeypatch.setattr("modules.library.logger", FakeLogger())
        library = MagicMock()
        library.anidb_map = {}
        library.mal_map = {}
        library.plex_map_levels = set()
        library.type = "Movie"
        Plex.map_guids(library, [])
        library.cache_imdb_genres.assert_called_once_with()

    def test_cache_imdb_genres_sends_that_librarys_ids(self):
        imdb = SimpleNamespace(cache_library_genres=MagicMock())
        library = SimpleNamespace(name="Movies", imdb_map={"tt0111161": [1], "": [2], "tt0068646": [3]}, config=SimpleNamespace(IMDb=imdb))
        Plex.cache_imdb_genres(library)
        imdb.cache_library_genres.assert_called_once_with(["tt0111161", "tt0068646"])

    def test_cache_imdb_genres_skips_silently_when_imdb_is_not_configured(self, monkeypatch):
        # Without the guard, the None.cache_library_genres AttributeError would be swallowed and only show up as a logged error.
        logs = FakeLogger()
        monkeypatch.setattr("modules.library.logger", logs)
        library = SimpleNamespace(name="Movies", imdb_map={"tt0111161": [1]}, config=SimpleNamespace(IMDb=None))
        Plex.cache_imdb_genres(library)
        assert library.imdb_map == {"tt0111161": [1]}
        assert logs.error_messages == []

    def test_cache_imdb_genres_logs_and_continues_when_caching_fails(self, monkeypatch):
        logger = FakeLogger()
        monkeypatch.setattr("modules.library.logger", logger)
        imdb = SimpleNamespace(cache_library_genres=MagicMock(side_effect=RuntimeError("db locked")))
        library = SimpleNamespace(name="Movies", imdb_map={"tt0111161": [1]}, config=SimpleNamespace(IMDb=imdb))
        Plex.cache_imdb_genres(library)
        assert imdb.cache_library_genres.called
        assert any("db locked" in message for message in logger.error_messages)


class TestCheckFiltersReloadDedup:
    def test_first_tag_filter_forces_reload_second_does_not(self):
        plex = make_plex()
        plex.check_filter = MagicMock(return_value=True)
        item = make_plex_item()
        filters_in = [("genre", ["Action"]), ("label", ["Test"])]

        plex.check_filters(item, filters_in, None)

        first_call, second_call = plex.check_filter.call_args_list
        assert first_call.kwargs["force_reload"] is True
        assert second_call.kwargs["force_reload"] is False

    def test_non_tag_filter_never_forces_reload(self):
        plex = make_plex()
        plex.check_filter = MagicMock(return_value=True)
        item = make_plex_item()
        filters_in = [("title", ["Something"])]

        plex.check_filters(item, filters_in, None)

        assert plex.check_filter.call_args_list[0].kwargs["force_reload"] is False

    def test_mixed_filters_only_first_tag_filter_forces(self):
        plex = make_plex()
        plex.check_filter = MagicMock(return_value=True)
        item = make_plex_item()
        filters_in = [("title", ["Something"]), ("genre", ["Action"]), ("collection", ["Marvel"])]

        plex.check_filters(item, filters_in, None)

        calls = plex.check_filter.call_args_list
        assert calls[0].kwargs["force_reload"] is False  # title - never a tag filter
        assert calls[1].kwargs["force_reload"] is True  # genre - first tag filter this call
        assert calls[2].kwargs["force_reload"] is False  # collection - already reloaded this call

    def test_dedup_state_does_not_leak_across_separate_calls(self):
        """Each check_filters call is for a distinct item, so a fresh call must force again."""
        plex = make_plex()
        plex.check_filter = MagicMock(return_value=True)
        item_a = make_plex_item(rating_key=1)
        item_b = make_plex_item(rating_key=2)
        filters_in = [("genre", ["Action"])]

        plex.check_filters(item_a, filters_in, None)
        plex.check_filters(item_b, filters_in, None)

        assert plex.check_filter.call_args_list[0].kwargs["force_reload"] is True
        assert plex.check_filter.call_args_list[1].kwargs["force_reload"] is True

    def test_short_circuits_on_first_failing_filter(self):
        """A failing filter still short-circuits check_filters (dedup change must not affect this)."""
        plex = make_plex()
        plex.check_filter = MagicMock(side_effect=[False, True])
        item = make_plex_item()
        filters_in = [("genre", ["Action"]), ("label", ["Test"])]

        result = plex.check_filters(item, filters_in, None)

        assert result is False
        assert plex.check_filter.call_count == 1


class TestResolutionFilters:
    @pytest.mark.parametrize("resolution", ["sd", "480", "576", "720", "1080", "2k", "4k", "8k"])
    @pytest.mark.parametrize("item_class", [Movie, Episode])
    def test_validated_resolution_keys_match_media(self, resolution, item_class):
        plex = make_plex()
        title = f"{resolution}p" if resolution.isdigit() else resolution.upper()
        plex.get_tags = MagicMock(return_value=[SimpleNamespace(title=title, key=resolution)])
        choices, _ = plex.get_search_choices("resolution")
        values = [choices[title]]
        item = MagicMock(spec=item_class)
        item.media = [SimpleNamespace(videoResolution=resolution, parts=[])]
        plex.reload = MagicMock(return_value=item)

        assert plex.check_filter(item, "resolution", "", "resolution", values, None) is True
        assert plex.check_filter(item, "resolution", ".not", "resolution.not", values, None) is False
        item.media = [SimpleNamespace(videoResolution="other", parts=[])]
        assert plex.check_filter(item, "resolution", "", "resolution", values, None) is False
        assert plex.check_filter(item, "resolution", ".not", "resolution.not", values, None) is True

    @pytest.mark.parametrize("resolution,pattern", [("480", "^480p$"), ("576", "^576p$"), ("720", "^720p$"), ("1080", "^1080p$"), ("4k", "^4k$"), (None, "^1080p$")])
    def test_regex_keeps_display_resolution(self, resolution, pattern):
        plex = make_plex()
        item = MagicMock(spec=Movie)
        item.media = [SimpleNamespace(videoResolution=resolution, parts=[])]
        plex.reload = MagicMock(return_value=item)

        assert plex.check_filter(item, "resolution", ".regex", "resolution.regex", [pattern], None) is (resolution is not None)

    def test_matches_any_media_version(self):
        plex = make_plex()
        item = MagicMock(spec=Movie)
        item.media = [SimpleNamespace(videoResolution=value, parts=[]) for value in [None, "4k", "1080"]]
        plex.reload = MagicMock(return_value=item)

        assert plex.check_filter(item, "resolution", "", "resolution", ["1080", "720"], None) is True
        assert plex.check_filter(item, "resolution", ".not", "resolution.not", ["1080", "720"], None) is False


class TestDolbyVisionNumberFilters:
    @pytest.mark.parametrize("attribute,stream_attribute", [("dovi_level", "DOVILevel"), ("dovi_profile", "DOVIProfile")])
    def test_matches_video_streams_and_requires_metadata(self, attribute, stream_attribute):
        plex = make_plex()
        streams = [SimpleNamespace(DOVIPresent=True, **{stream_attribute: 6 if attribute == "dovi_level" else 7}), SimpleNamespace(DOVIPresent=True, **{stream_attribute: 9 if attribute == "dovi_level" else 8})]
        part = SimpleNamespace(videoStreams=lambda: streams)
        item = MagicMock(spec=Movie)
        item.ratingKey = 1
        item.media = [SimpleNamespace(parts=[part])]
        plex.reload = MagicMock(return_value=item)
        first, second = (6, 9) if attribute == "dovi_level" else (7, 8)

        assert plex.check_filter(item, attribute, "", attribute, first, None) is True
        assert plex.check_filter(item, attribute, ".gte", f"{attribute}.gte", second, None) is True
        assert plex.check_filter(item, attribute, ".not", f"{attribute}.not", first, None) is False
        assert plex.check_filter(item, attribute, ".not", f"{attribute}.not", 10 if attribute == "dovi_level" else 9, None) is True

        plex.filter_attr_cache.clear()
        streams[:] = [SimpleNamespace(DOVIPresent=False, **{stream_attribute: first})]
        assert plex.check_filter(item, attribute, "", attribute, first, None) is False
        assert plex.check_filter(item, attribute, ".not", f"{attribute}.not", first, None) is False


class TestCheckFilterForceReloadParam:
    def _movie_item(self, genres=None, labels=None):
        from plexapi.video import Movie

        item = MagicMock(spec=Movie)
        item.ratingKey = 1
        item.genres = genres if genres is not None else [MagicMock(tag="Action")]
        item.labels = labels if labels is not None else [MagicMock(tag="Test")]
        return item

    @pytest.mark.parametrize(
        ("attribute", "values", "force_reload", "expected_force"),
        [
            ("genre", ["Action"], True, True),
            ("genre", ["Action"], False, False),
            ("genre", ["Action"], None, True),  # a direct caller that bypasses check_filters keeps the old always-force behaviour
            ("title", ["Something"], None, False),  # a non-tag filter never forces a reload
        ],
        ids=["true_is_passed_through", "false_is_passed_through", "none_on_a_tag_filter_forces", "none_on_a_non_tag_filter_does_not_force"],
    )
    def test_force_reload_decides_whether_check_filter_forces_the_reload(self, attribute, values, force_reload, expected_force):
        plex = make_plex()
        item = self._movie_item()
        item.title = "Something"
        plex.reload = MagicMock(return_value=item)

        plex.check_filter(item, attribute, "", attribute, values, None, force_reload=force_reload)

        plex.reload.assert_called_once_with(item, force=expected_force)


# ═══════════════════════════════════════════════════════════════════════
# cached_item_attr - the per-run memo for check_filter's plain attribute reads
# ═══════════════════════════════════════════════════════════════════════


class TestCachedItemAttr:
    def test_first_read_hits_the_real_attribute(self):
        plex = make_plex()
        item = make_plex_item(rating_key=1, genres=["Action"])
        assert plex.cached_item_attr(item, "genres") == ["Action"]

    def test_repeat_read_returns_memoized_value_without_touching_the_item_again(self):
        plex = make_plex()
        item = MagicMock()
        item.ratingKey = 1
        item.genres = ["Action"]
        plex.cached_item_attr(item, "genres")
        item.genres = ["Changed"]  # if the memo weren't working, the second read would see this
        assert plex.cached_item_attr(item, "genres") == ["Action"]

    def test_different_items_get_independent_cache_entries(self):
        plex = make_plex()
        item_a = make_plex_item(rating_key=1, genres=["Action"])
        item_b = make_plex_item(rating_key=2, genres=["Comedy"])
        assert plex.cached_item_attr(item_a, "genres") == ["Action"]
        assert plex.cached_item_attr(item_b, "genres") == ["Comedy"]

    def test_different_attributes_on_the_same_item_get_independent_cache_entries(self):
        plex = make_plex()
        item = make_plex_item(rating_key=1, genres=["Action"], labels=["Test"])
        assert plex.cached_item_attr(item, "genres") == ["Action"]
        assert plex.cached_item_attr(item, "labels") == ["Test"]


# ═══════════════════════════════════════════════════════════════════════
# cached_item_subitems - the per-run memo for check_filter's seasons/episodes/albums/tracks
# filter branch (plex.py:2667-2675). Shares filter_attr_cache and reload()'s purge-on-force-reload
# with cached_item_attr above - Kometa never adds/removes seasons/episodes/albums/tracks from an
# item as part of its own writes, so this container listing carries no extra staleness risk beyond
# what cached_item_attr already covers.
# ═══════════════════════════════════════════════════════════════════════


class TestCachedItemSubitems:
    def test_first_read_calls_the_real_method(self):
        plex = make_plex()
        ep1, ep2 = MagicMock(), MagicMock()
        item = make_plex_item(rating_key=1, episodes=MagicMock(return_value=[ep1, ep2]))
        assert plex.cached_item_subitems(item, "episodes") == [ep1, ep2]
        item.episodes.assert_called_once()

    def test_repeat_read_returns_memoized_value_without_refetching(self):
        plex = make_plex()
        ep1 = MagicMock()
        item = make_plex_item(rating_key=1, episodes=MagicMock(return_value=[ep1]))
        first = plex.cached_item_subitems(item, "episodes")
        second = plex.cached_item_subitems(item, "episodes")
        assert first == second == [ep1]
        item.episodes.assert_called_once()  # second call must be served from the memo, not a refetch

    def test_different_items_get_independent_cache_entries(self):
        plex = make_plex()
        item_a = make_plex_item(rating_key=1, seasons=MagicMock(return_value=["A"]))
        item_b = make_plex_item(rating_key=2, seasons=MagicMock(return_value=["B"]))
        assert plex.cached_item_subitems(item_a, "seasons") == ["A"]
        assert plex.cached_item_subitems(item_b, "seasons") == ["B"]

    def test_different_methods_on_the_same_item_get_independent_cache_entries(self):
        plex = make_plex()
        item = make_plex_item(rating_key=1, seasons=MagicMock(return_value=["S1"]), episodes=MagicMock(return_value=["E1"]))
        assert plex.cached_item_subitems(item, "seasons") == ["S1"]
        assert plex.cached_item_subitems(item, "episodes") == ["E1"]

    def test_covers_all_four_sub_item_methods(self):
        plex = make_plex()
        for method_name in ("seasons", "episodes", "albums", "tracks"):
            item = make_plex_item(rating_key=1, **{method_name: MagicMock(return_value=["x"])})
            assert plex.cached_item_subitems(item, method_name) == ["x"]

    def test_reload_with_force_purges_subitems_cache_entry(self):
        # Same purge mechanism cached_item_attr relies on - reload(force=True) must drop stale sub-item listings too.
        plex = make_plex()
        item = make_plex_item(rating_key=1, episodes=MagicMock(return_value=["stale"]))
        plex.cached_item_subitems(item, "episodes")
        assert (1, "episodes") in plex.filter_attr_cache
        plex.item_reload = MagicMock()
        plex.reload(item, force=True)
        assert (1, "episodes") not in plex.filter_attr_cache

    def test_check_filter_seasons_branch_uses_the_cache(self):
        """End-to-end: the actual seasons/episodes/albums/tracks filter branch in check_filter goes through the memo, not a live call each time."""
        from plexapi.video import Show

        plex = make_plex()
        item = MagicMock(spec=Show)
        item.ratingKey = 1
        item.seasons = MagicMock(return_value=[])
        plex.reload = MagicMock(return_value=item)
        plex.check_filter(item, "seasons", "", "seasons", {"count": 0}, None, force_reload=False)
        plex.check_filter(item, "seasons", "", "seasons", {"count": 0}, None, force_reload=False)
        item.seasons.assert_called_once()


# ═══════════════════════════════════════════════════════════════════════
# check_filter - which attribute reads are cached vs. always read live
#
# genre/label/collection are protected by check_filters' own force-reload dedup above; every other
# cached attribute here is never written by Kometa anywhere, so a per-run memo changes nothing about
# the value ever returned. summary/editionTitle are the one pair confirmed writable by update_details
# with no cache eviction anywhere - these must stay live, not cached, and this must not silently
# regress if someone "helpfully" converts them later.
# ═══════════════════════════════════════════════════════════════════════


class TestCheckFilterCachingScope:
    def _movie_item(self, **extras):
        from plexapi.video import Movie

        item = MagicMock(spec=Movie)
        item.ratingKey = 1
        for key, value in extras.items():
            setattr(item, key, value)
        return item

    def test_has_collection_is_cached(self):
        plex = make_plex()
        item = self._movie_item(collections=[MagicMock(tag="Marvel")])
        plex.reload = MagicMock(return_value=item)
        plex.check_filter(item, "has_collection", "", "has_collection", True, None, force_reload=False)
        item.collections = []  # if cached correctly, this change must not be seen on the next call
        result = plex.check_filter(item, "has_collection", "", "has_collection", True, None, force_reload=False)
        assert result is True, "second call must still see the cached (pre-change) collections list"

    def test_has_edition_is_never_cached(self):
        # editionTitle is writable by update_details with no cache eviction - must always read live.
        plex = make_plex()
        item = self._movie_item(editionTitle="Director's Cut")
        plex.reload = MagicMock(return_value=item)
        plex.check_filter(item, "has_edition", "", "has_edition", True, None, force_reload=False)
        item.editionTitle = None
        result = plex.check_filter(item, "has_edition", "", "has_edition", True, None, force_reload=False)
        assert result is False, "has_edition must see the live value, not a stale cached one"
        assert (1, "editionTitle") not in plex.filter_attr_cache

    def test_summary_string_filter_is_never_cached(self):
        plex = make_plex()
        item = self._movie_item(summary="Original summary")
        plex.reload = MagicMock(return_value=item)
        plex.check_filter(item, "summary", "", "summary", ["Original summary"], None, force_reload=False)
        item.summary = "Changed summary"
        plex.check_filter(item, "summary", "", "summary", ["Changed summary"], None, force_reload=False)
        assert (1, "summary") not in plex.filter_attr_cache

    def test_title_string_filter_is_cached(self):
        # title is written only via operations.py's mass-edit path, which explicitly evicts cached_items - safe to cache here.
        plex = make_plex()
        item = self._movie_item(title="Original Title")
        plex.reload = MagicMock(return_value=item)
        plex.check_filter(item, "title", "", "title", ["Original Title"], None, force_reload=False)
        assert (1, "title") in plex.filter_attr_cache


# ═══════════════════════════════════════════════════════════════════════
# Music tracks expose their selected media codec as ``audioCodec``. Plex Media
# Server 1.43.3.10861 also exposes this as a track-level advanced search filter.
class TestMusicTrackAudioCodec:
    def test_audio_codec_is_available_for_track_filters_and_searches(self):
        import modules.builder as builder_module
        import modules.plex as plex_module

        assert all("audio_codec" in builder_module.filters[item_type] for item_type in ["artist", "album", "track"])
        assert all(f"audio_codec{modifier}" in plex_module.track_only_searches for modifier in plex_module.string_modifiers)

    def test_audio_codec_filter_reads_track_media_codec(self):
        from plexapi.audio import Track

        plex = make_plex()
        item = MagicMock(spec=Track)
        item.ratingKey = 1
        item.media = [MagicMock(audioCodec="mp3")]
        plex.reload = MagicMock(return_value=item)

        assert plex.check_filter(item, "audio_codec", ".is", "audio_codec.is", ["mp3"], None, force_reload=False) is True
        assert plex.check_filter(item, "audio_codec", ".is", "audio_codec.is", ["flac"], None, force_reload=False) is False


# check_filter's number_filters branch (plex.py:2710-2745) - media-file-derived
# properties (channels/height/width/aspect/versions/audio_language/subtitle_language/
# duration) are cached under a "media_number:" key, since Kometa never writes them.
# critic_rating/audience_rating/user_rating/tmdb_* share this branch's generic getattr
# fallback and must stay live, since update_item_details can write those mid-run.
# ═══════════════════════════════════════════════════════════════════════


class TestCheckFilterNumberCache:
    def _movie_item(self, **extras):
        from plexapi.video import Movie

        item = MagicMock(spec=Movie)
        item.ratingKey = 1
        for key, value in extras.items():
            setattr(item, key, value)
        return item

    def test_versions_is_cached(self):
        plex = make_plex()
        item = self._movie_item(media=[MagicMock(), MagicMock()])
        plex.reload = MagicMock(return_value=item)
        plex.check_filter(item, "versions", "", "versions", 2, None, force_reload=False)
        item.media = [MagicMock()]  # if cached correctly, this change must not be seen
        result = plex.check_filter(item, "versions", "", "versions", 2, None, force_reload=False)
        assert result is True, "second call must still see the cached (pre-change) versions count"
        assert (1, "media_number:versions") in plex.filter_attr_cache

    def test_duration_is_cached(self):
        plex = make_plex()
        item = self._movie_item(duration=120000)
        plex.reload = MagicMock(return_value=item)
        plex.check_filter(item, "duration", "", "duration", 2.0, None, force_reload=False)
        item.duration = 60000  # if cached correctly, this change must not be seen
        result = plex.check_filter(item, "duration", "", "duration", 2.0, None, force_reload=False)
        assert result is True, "second call must still see the cached (pre-change) duration"

    def test_channels_is_cached(self):
        plex = make_plex()
        media = MagicMock(audioChannels=6)
        item = self._movie_item(media=[media])
        plex.reload = MagicMock(return_value=item)
        plex.check_filter(item, "channels", "", "channels", 6, None, force_reload=False)
        media.audioChannels = 2  # if cached correctly, this change must not be seen
        result = plex.check_filter(item, "channels", "", "channels", 6, None, force_reload=False)
        assert result is True, "second call must still see the cached (pre-change) channel count"

    def test_audio_language_is_cached(self):
        plex = make_plex()
        stream = MagicMock(language="English")
        part = MagicMock(audioStreams=MagicMock(return_value=[stream]))
        media = MagicMock(parts=[part])
        item = self._movie_item(media=[media])
        plex.reload = MagicMock(return_value=item)
        plex.check_filter(item, "audio_language", ".count_gte", "audio_language.count_gte", 1, None, force_reload=False)
        part.audioStreams = MagicMock(return_value=[])  # if cached correctly, this change must not be seen
        result = plex.check_filter(item, "audio_language", ".count_gte", "audio_language.count_gte", 1, None, force_reload=False)
        assert result is True, "second call must still see the cached (pre-change) audio_language list"

    def test_different_number_filters_on_the_same_item_get_independent_cache_entries(self):
        plex = make_plex()
        item = self._movie_item(media=[MagicMock()], duration=60000)
        plex.reload = MagicMock(return_value=item)
        plex.check_filter(item, "versions", "", "versions", 1, None, force_reload=False)
        plex.check_filter(item, "duration", "", "duration", 1.0, None, force_reload=False)
        assert (1, "media_number:versions") in plex.filter_attr_cache
        assert (1, "media_number:duration") in plex.filter_attr_cache

    def test_critic_rating_is_never_cached(self):
        # critic_rating shares this branch's generic getattr fallback but is written mid-run by
        # update_item_details/batch_edit_field with no cache eviction - must always read live.
        plex = make_plex()
        item = self._movie_item(rating=9.0)
        plex.reload = MagicMock(return_value=item)
        plex.check_filter(item, "critic_rating", "", "critic_rating", 9.0, None, force_reload=False)
        item.rating = 5.0
        result = plex.check_filter(item, "critic_rating", "", "critic_rating", 5.0, None, force_reload=False)
        assert result is True, "second call must see the live (changed) critic_rating, not a stale cached one"
        assert (1, "media_number:critic_rating") not in plex.filter_attr_cache


# ═══════════════════════════════════════════════════════════════════════
# tag_diff / batch_edit_tags
# ═══════════════════════════════════════════════════════════════════════


class TestTagDiff:
    def test_add_only(self):
        add, remove = Plex.tag_diff(["Action"], add_tags=["Drama"])
        assert add == ["Drama"]
        assert remove == []

    def test_add_skips_already_present(self):
        add, remove = Plex.tag_diff(["Action", "Drama"], add_tags=["Drama"])
        assert add == []
        assert remove == []

    def test_remove_only(self):
        add, remove = Plex.tag_diff(["Action", "Drama"], remove_tags=["Drama"])
        assert add == []
        assert remove == ["Drama"]

    def test_remove_absent_tag_is_noop(self):
        add, remove = Plex.tag_diff(["Action"], remove_tags=["Drama"])
        assert add == []
        assert remove == []

    def test_sync_removes_extraneous_and_adds_missing(self):
        add, remove = Plex.tag_diff(["Action", "Horror"], sync_tags=["Action", "Drama"])
        assert add == ["Drama"]
        assert remove == ["Horror"]

    def test_sync_with_nothing_to_change(self):
        add, remove = Plex.tag_diff(["Action", "Drama"], sync_tags=["Action", "Drama"])
        assert add == []
        assert remove == []

    def test_no_args_is_noop(self):
        add, remove = Plex.tag_diff(["Action"])
        assert add == []
        assert remove == []


class TestBatchEditTags:
    def test_noop_when_no_items(self):
        plex = make_plex()
        mock_section = cast(MagicMock, plex.Plex)
        plex.batch_edit_tags([], "label", add_tags=["Overlay"])
        mock_section.batchMultiEdits.assert_not_called()

    def test_noop_when_no_tags(self):
        plex = make_plex()
        mock_section = cast(MagicMock, plex.Plex)
        item = make_plex_item()
        plex.batch_edit_tags([item], "label")
        mock_section.batchMultiEdits.assert_not_called()

    def test_rejects_unsupported_attr(self):
        plex = make_plex()
        item = make_plex_item()
        with pytest.raises(NotImplementedError):
            plex.batch_edit_tags([item], "director", add_tags=["Someone"])

    def test_add_and_remove_labels_batched_once(self):
        plex = make_plex()
        mock_section = cast(MagicMock, plex.Plex)
        plex._save_multi_edits_with_retry = MagicMock()
        items = [make_plex_item(rating_key=i) for i in range(3)]

        plex.batch_edit_tags(items, "label", add_tags={"Overlay"}, remove_tags={"Stale"})

        mock_section.batchMultiEdits.assert_called_once_with(items)
        mock_section.addLabel.assert_called_once_with(["Overlay"], locked=True)
        mock_section.removeLabel.assert_called_once_with(["Stale"], locked=True)
        plex._save_multi_edits_with_retry.assert_called_once()

    def test_add_only_does_not_call_remove_method(self):
        plex = make_plex()
        mock_section = cast(MagicMock, plex.Plex)
        plex._save_multi_edits_with_retry = MagicMock()
        items = [make_plex_item()]

        plex.batch_edit_tags(items, "genre", add_tags={"Drama"})

        mock_section.addGenre.assert_called_once_with(["Drama"], locked=True)
        mock_section.removeGenre.assert_not_called()

    def test_chunks_large_batches(self):
        plex = make_plex()
        mock_section = cast(MagicMock, plex.Plex)
        plex._save_multi_edits_with_retry = MagicMock()
        items = [make_plex_item(rating_key=i) for i in range(150)]

        plex.batch_edit_tags(items, "label", add_tags={"Overlay"})

        assert mock_section.batchMultiEdits.call_count == 2
        assert plex._save_multi_edits_with_retry.call_count == 2

    def test_mixed_item_types_batched_separately(self):
        # Regression: batchMultiEdits() raises BadRequest("Cannot mix items of different type") if a chunk isn't homogeneous.
        plex = make_plex()
        mock_section = cast(MagicMock, plex.Plex)
        plex._save_multi_edits_with_retry = MagicMock()
        shows = [make_plex_item(rating_key=i, type="show") for i in range(2)]
        seasons = [make_plex_item(rating_key=i + 10, type="season") for i in range(2)]

        plex.batch_edit_tags(shows + seasons, "label", add_tags={"Overlay"})

        assert mock_section.batchMultiEdits.call_count == 2
        called_chunks = [call.args[0] for call in mock_section.batchMultiEdits.call_args_list]
        assert called_chunks == [shows, seasons]


class TestRemoveSmartLabelForCollection:
    def test_no_matching_plex_label_is_noop(self):
        plex = make_plex()
        plex.smart_label_check = MagicMock(return_value=False)
        plex.search = MagicMock()
        plex.batch_edit_tags = MagicMock()
        collection = SimpleNamespace(title="Apple TV+")

        result = plex.remove_smart_label_for_collection(collection)

        assert result == 0
        plex.search.assert_not_called()
        plex.batch_edit_tags.assert_not_called()

    def test_matching_label_but_no_labeled_items_is_noop(self):
        plex = make_plex()
        plex.smart_label_check = MagicMock(return_value=True)
        plex.search = MagicMock(return_value=[])
        plex.batch_edit_tags = MagicMock()
        collection = SimpleNamespace(title="Apple TV+")

        result = plex.remove_smart_label_for_collection(collection)

        assert result == 0
        plex.search.assert_called_once_with(label="Apple TV+")
        plex.batch_edit_tags.assert_not_called()

    def test_matching_label_batch_removes_from_labeled_items_only(self):
        plex = make_plex()
        plex.smart_label_check = MagicMock(return_value=True)
        items = [make_plex_item(rating_key=i) for i in range(3)]
        plex.search = MagicMock(return_value=items)
        plex.batch_edit_tags = MagicMock()
        collection = SimpleNamespace(title="Apple TV+")

        result = plex.remove_smart_label_for_collection(collection)

        assert result == 3
        plex.smart_label_check.assert_called_once_with("Apple TV+")
        plex.search.assert_called_once_with(label="Apple TV+")
        plex.batch_edit_tags.assert_called_once_with(items, "label", remove_tags=["Apple TV+"])


class TestBatchAddLabel:
    def test_noop_when_no_items(self):
        plex = make_plex()
        mock_section = cast(MagicMock, plex.Plex)
        plex.batch_add_label([], "Overlay")
        mock_section.batchMultiEdits.assert_not_called()

    def test_adds_label_to_all_items_in_one_batch(self):
        plex = make_plex()
        mock_section = cast(MagicMock, plex.Plex)
        plex._save_multi_edits_with_retry = MagicMock()
        items = [make_plex_item(rating_key=i) for i in range(3)]

        plex.batch_add_label(items, "Overlay")

        mock_section.batchMultiEdits.assert_called_once_with(items)
        mock_section.addLabel.assert_called_once_with("Overlay")
        plex._save_multi_edits_with_retry.assert_called_once()

    def test_chunks_large_batches(self):
        plex = make_plex()
        mock_section = cast(MagicMock, plex.Plex)
        plex._save_multi_edits_with_retry = MagicMock()
        items = [make_plex_item(rating_key=i) for i in range(150)]

        plex.batch_add_label(items, "Overlay")

        assert mock_section.batchMultiEdits.call_count == 2
        assert plex._save_multi_edits_with_retry.call_count == 2

    def test_mixed_item_types_batched_separately(self):
        # Regression: overlays.py accumulates overlay_label_items across a whole library run, which can span shows and seasons.
        plex = make_plex()
        mock_section = cast(MagicMock, plex.Plex)
        plex._save_multi_edits_with_retry = MagicMock()
        shows = [make_plex_item(rating_key=i, type="show") for i in range(2)]
        seasons = [make_plex_item(rating_key=i + 10, type="season") for i in range(2)]

        plex.batch_add_label(shows + seasons, "Overlay")

        assert mock_section.batchMultiEdits.call_count == 2
        called_chunks = [call.args[0] for call in mock_section.batchMultiEdits.call_args_list]
        assert called_chunks == [shows, seasons]


class TestBatchEditField:
    def test_noop_when_no_items(self):
        plex = make_plex()
        mock_section = cast(MagicMock, plex.Plex)
        plex.batch_edit_field([], "rating", 5.5)
        mock_section.batchMultiEdits.assert_not_called()

    def test_sets_same_value_for_whole_batch(self):
        plex = make_plex()
        mock_section = cast(MagicMock, plex.Plex)
        plex._save_multi_edits_with_retry = MagicMock()
        items = [make_plex_item(rating_key=i) for i in range(3)]

        plex.batch_edit_field(items, "rating", 5.5)

        mock_section.batchMultiEdits.assert_called_once_with(items)
        mock_section.editField.assert_called_once_with("rating", 5.5, locked=True)
        plex._save_multi_edits_with_retry.assert_called_once()

    def test_chunks_large_batches(self):
        plex = make_plex()
        mock_section = cast(MagicMock, plex.Plex)
        plex._save_multi_edits_with_retry = MagicMock()
        items = [make_plex_item(rating_key=i) for i in range(150)]

        plex.batch_edit_field(items, "rating", 5.5)

        assert mock_section.batchMultiEdits.call_count == 2
        assert plex._save_multi_edits_with_retry.call_count == 2

    def test_mixed_item_types_batched_separately(self):
        # Regression: item_critic/audience/user_rating batches can span shows and seasons in the same library run.
        plex = make_plex()
        mock_section = cast(MagicMock, plex.Plex)
        plex._save_multi_edits_with_retry = MagicMock()
        shows = [make_plex_item(rating_key=i, type="show") for i in range(2)]
        seasons = [make_plex_item(rating_key=i + 10, type="season") for i in range(2)]

        plex.batch_edit_field(shows + seasons, "rating", 5.5)

        assert mock_section.batchMultiEdits.call_count == 2
        called_chunks = [call.args[0] for call in mock_section.batchMultiEdits.call_args_list]
        assert called_chunks == [shows, seasons]


# ═══════════════════════════════════════════════════════════════════════
# bulk_reload (batch-prefetch via PMS's comma-separated /library/metadata/{ids})
# ═══════════════════════════════════════════════════════════════════════


def make_batch_element(rating_key: int) -> MagicMock:
    """A fake plexapi XML element as returned by PlexServer.query() for a batch metadata fetch."""
    element = MagicMock()
    element.attrib = {"ratingKey": str(rating_key)}
    return element


class TestBulkReload:
    def test_ids_in_same_objects_out(self):
        item1 = make_plex_item(rating_key=1, type="movie")
        item2 = make_plex_item(rating_key=2, type="movie")
        for item in (item1, item2):
            item._buildDetailsKey = MagicMock(return_value="/library/metadata/1,2")
        plex = make_plex()
        plex.PlexServer.query = MagicMock(return_value=[make_batch_element(1), make_batch_element(2)])
        plex.item_reload = MagicMock()

        plex.bulk_reload([item1, item2])

        assert plex.cached_items[1] == (item1, True)
        assert plex.cached_items[2] == (item2, True)
        item1._invalidateCacheAndLoadData.assert_called_once()
        item2._invalidateCacheAndLoadData.assert_called_once()
        plex.item_reload.assert_not_called()

    def test_missing_ratingkey_falls_back_to_single_item_reload(self):
        """A dropped/invalid ratingKey in the batch response must still get reloaded, not silently skipped."""
        item1 = make_plex_item(rating_key=1, type="movie")
        item2 = make_plex_item(rating_key=2, type="movie")
        for item in (item1, item2):
            item._buildDetailsKey = MagicMock(return_value="/library/metadata/1,2")
        plex = make_plex()
        plex.PlexServer.query = MagicMock(return_value=[make_batch_element(1)])
        plex.item_reload = MagicMock(side_effect=lambda i: i)

        plex.bulk_reload([item1, item2])

        plex.item_reload.assert_called_once_with(item2)
        assert plex.cached_items[1] == (item1, True)
        assert plex.cached_items[2] == (item2, True)

    def test_whole_chunk_http_failure_falls_back_for_every_item(self):
        item1 = make_plex_item(rating_key=1, type="movie")
        item1._buildDetailsKey = MagicMock(return_value="/library/metadata/1")
        plex = make_plex()
        plex.PlexServer.query = MagicMock(side_effect=BadRequest("boom"))
        plex.item_reload = MagicMock(side_effect=lambda i: i)

        plex.bulk_reload([item1])

        plex.item_reload.assert_called_once_with(item1)
        assert plex.cached_items[1] == (item1, True)

    def test_skips_items_already_fully_cached_when_not_forced(self):
        item1 = make_plex_item(rating_key=1, type="movie")
        plex = make_plex(cached_items={1: (item1, True)})
        plex.PlexServer.query = MagicMock()

        plex.bulk_reload([item1])

        plex.PlexServer.query.assert_not_called()

    def test_force_refetches_even_if_already_cached(self):
        item1 = make_plex_item(rating_key=1, type="movie")
        item1._buildDetailsKey = MagicMock(return_value="/library/metadata/1")
        plex = make_plex(cached_items={1: (item1, True)})
        plex.PlexServer.query = MagicMock(return_value=[make_batch_element(1)])

        plex.bulk_reload([item1], force=True)

        plex.PlexServer.query.assert_called_once()

    def test_empty_items_is_a_noop(self):
        plex = make_plex()
        plex.PlexServer.query = MagicMock()

        plex.bulk_reload([])

        plex.PlexServer.query.assert_not_called()

    def test_mixed_types_are_batched_in_separate_requests(self):
        movie = make_plex_item(rating_key=1, type="movie")
        show = make_plex_item(rating_key=2, type="show")
        movie._buildDetailsKey = MagicMock(return_value="/library/metadata/1")
        show._buildDetailsKey = MagicMock(return_value="/library/metadata/2")
        plex = make_plex()
        plex.PlexServer.query = MagicMock(side_effect=[[make_batch_element(1)], [make_batch_element(2)]])

        plex.bulk_reload([movie, show])

        assert plex.PlexServer.query.call_count == 2

    def test_reloaded_item_clears_stale_filter_attr_cache(self):
        item1 = make_plex_item(rating_key=1, type="movie")
        item1._buildDetailsKey = MagicMock(return_value="/library/metadata/1")
        plex = make_plex(filter_attr_cache={(1, "genres"): ["stale"], (2, "genres"): ["untouched"]})
        plex.PlexServer.query = MagicMock(return_value=[make_batch_element(1)])

        plex.bulk_reload([item1])

        assert (1, "genres") not in plex.filter_attr_cache
        assert (2, "genres") in plex.filter_attr_cache


# ═══════════════════════════════════════════════════════════════════════
# Edge cases
# ═══════════════════════════════════════════════════════════════════════


# ═══════════════════════════════════════════════════════════════════════
# base_language_code / get_language_search_values
# ═══════════════════════════════════════════════════════════════════════


def make_filter_choice(key: str, title: str | None = None) -> SimpleNamespace:
    return SimpleNamespace(key=key, title=title if title is not None else key)


class TestBaseLanguageCode:
    @pytest.mark.parametrize(
        "value, expected",
        [
            ("es-419", "es"),
            ("en-US", "en"),
            ("en_US", "en"),
            ("es-ES", "es"),
            ("spa", "es"),
            ("deu", "de"),
            ("ger", "de"),
            ("chi", "zh"),
            ("zh", "zh"),
            ("ES-419", "es"),
        ],
    )
    def test_normalizes_to_base_iso_639_1_code(self, value, expected):
        from modules.plex import base_language_code

        assert base_language_code(value) == expected

    def test_leaves_codes_without_a_two_letter_equivalent_unchanged(self):
        from modules.plex import base_language_code

        assert base_language_code("fil") == "fil"

    def test_leaves_unparseable_values_unchanged(self):
        from modules.plex import base_language_code

        assert base_language_code("en/USA") == "en/USA"
        assert base_language_code("PG-13") == "PG-13"

    def test_handles_falsy_input(self):
        from modules.plex import base_language_code

        assert base_language_code("") == ""
        assert base_language_code(None) is None


class TestGetSearchChoicesEpisodeLanguage:
    """get_search_choices returns raw, unstripped locale-tagged keys (e.g. "es-ES", not "es")."""

    def test_title_keyed_choice_keeps_the_raw_locale_tagged_key(self):
        plex = make_plex(is_show=True)
        plex.get_tags = MagicMock(return_value=[make_filter_choice("es-ES", title="Spanish")])
        choices, _ = plex.get_search_choices("audio_language", title=False)
        assert choices["Spanish"] == "es-ES"

    def test_names_used_by_the_regex_branch_are_unaffected_by_locale_variants(self):
        plex = make_plex(is_show=True)
        plex.get_tags = MagicMock(
            return_value=[
                make_filter_choice("es-ES", title="Spanish"),
                make_filter_choice("es-MX", title="Spanish"),
            ]
        )
        _, names = plex.get_search_choices("audio_language", title=False, name_pairs=True)
        assert names == [("Spanish", "es-ES"), ("Spanish", "es-MX")]


class TestGetLanguageSearchValues:
    def test_groups_existing_choices_by_base_code(self):
        plex = make_plex()
        plex.get_tags = MagicMock(
            return_value=[
                make_filter_choice("es-419"),
                make_filter_choice("es-MX"),
                make_filter_choice("spa"),
                make_filter_choice("en-US"),
            ]
        )
        assert sorted(plex.get_language_search_values("audio_language", "es")) == ["es-419", "es-MX", "spa"]
        assert plex.get_language_search_values("audio_language", "en") == ["en-US"]

    def test_returns_empty_list_for_code_not_present_in_library(self):
        plex = make_plex()
        plex.get_tags = MagicMock(return_value=[make_filter_choice("en-US")])
        assert plex.get_language_search_values("audio_language", "zh") == []

    def test_matches_language_name_reported_by_plex(self):
        plex = make_plex()
        plex.get_tags = MagicMock(
            return_value=[
                make_filter_choice("nl", title="Dutch"),
                make_filter_choice("nld", title="Dutch"),
                make_filter_choice("eng", title="English"),
            ]
        )
        assert plex.get_language_search_values("audio_language", "Dutch") == ["nl", "nld"]

    def test_falls_back_from_three_letter_code_to_base_language_variants(self):
        plex = make_plex()
        plex.get_tags = MagicMock(
            return_value=[
                make_filter_choice("nl", title="Dutch"),
                make_filter_choice("nl-NL", title="Dutch"),
            ]
        )
        assert plex.get_language_search_values("audio_language", "nld") == ["nl", "nl-NL"]

    def test_returns_cached_language_names_for_validation_errors(self):
        plex = make_plex()
        plex.get_tags = MagicMock(
            return_value=[
                make_filter_choice("nl", title="Dutch"),
                make_filter_choice("nld", title="Dutch"),
                make_filter_choice("eng", title="English"),
            ]
        )
        plex.get_language_search_values("audio_language", "missing")
        assert plex.get_language_search_options("audio_language") == ["Dutch", "English"]
        plex.get_tags.assert_called_once()

    def test_caches_choices_and_only_queries_plex_once(self):
        plex = make_plex()
        plex.get_tags = MagicMock(return_value=[make_filter_choice("es-419")])
        plex.get_language_search_values("audio_language", "es")
        plex.get_language_search_values("audio_language", "es")
        plex.get_language_search_values("audio_language", "en")
        plex.get_tags.assert_called_once()

    def test_audio_and_subtitle_are_cached_independently(self):
        plex = make_plex()
        plex.get_tags = MagicMock(return_value=[make_filter_choice("es-419")])
        plex.get_language_search_values("audio_language", "es")
        plex.get_language_search_values("subtitle_language", "es")
        assert plex.get_tags.call_count == 2

    def test_show_library_queries_the_episode_level_field(self):
        plex = make_plex(is_show=True)
        plex.get_tags = MagicMock(return_value=[make_filter_choice("es-419")])
        plex.get_language_search_values("audio_language", "es")
        plex.get_tags.assert_called_once_with("episode.audioLanguage")

    def test_not_found_from_plex_yields_no_matches_without_raising(self):
        plex = make_plex()
        plex.get_tags = MagicMock(side_effect=NotFound("nope"))
        assert plex.get_language_search_values("audio_language", "es") == []

    def test_exact_locale_value_targets_only_that_variant(self):
        """A user explicitly configuring a specific locale (e.g. es-419) should get only that
        variant, not every Spanish variant in the library."""
        plex = make_plex()
        plex.get_tags = MagicMock(
            return_value=[
                make_filter_choice("es-419"),
                make_filter_choice("es-MX"),
                make_filter_choice("spa"),
            ]
        )
        assert plex.get_language_search_values("audio_language", "es-419") == ["es-419"]

    def test_exact_three_letter_code_targets_only_that_variant(self):
        plex = make_plex()
        plex.get_tags = MagicMock(return_value=[make_filter_choice("es-419"), make_filter_choice("spa")])
        assert plex.get_language_search_values("audio_language", "spa") == ["spa"]

    def test_base_code_still_expands_to_every_variant_even_if_also_a_literal_choice(self):
        """A bare base code always means "every variant of this language", even when that exact
        base code also happens to be one of the library's own choices."""
        plex = make_plex()
        plex.get_tags = MagicMock(
            return_value=[
                make_filter_choice("es"),
                make_filter_choice("es-419"),
                make_filter_choice("es-MX"),
            ]
        )
        assert sorted(plex.get_language_search_values("audio_language", "es")) == ["es", "es-419", "es-MX"]

    def test_nonexistent_exact_locale_returns_empty(self):
        plex = make_plex()
        plex.get_tags = MagicMock(return_value=[make_filter_choice("es-419")])
        assert plex.get_language_search_values("audio_language", "es-xx") == []


class TestEdgeCases:
    def test_collection_mode_query_calls_mode_update(self):
        """collection_mode_query calls modeUpdate on the collection."""
        plex = make_plex()
        collection = MagicMock()
        plex.collection_mode_query(collection, "default")
        collection.modeUpdate.assert_called_once_with(mode="default")

    def test_collection_order_query_calls_sort_update(self):
        plex = make_plex()
        collection = MagicMock()
        plex.collection_order_query(collection, "release")
        collection.sortUpdate.assert_called_once_with(sort="release")


class TestCheckImageForOverlay:
    @pytest.mark.parametrize("contents", [b"", b"<html>Upstream server error</html>"])
    def test_unrecognized_download_is_a_handled_error(self, tmp_path, monkeypatch, contents):
        path = tmp_path / "104617.jpg"
        path.write_bytes(contents)
        config = SimpleNamespace(Requests=MagicMock())
        config.Requests.download_image.return_value = SimpleNamespace(location=str(path))
        plex = make_plex(config=config)
        logger = MagicMock()
        monkeypatch.setattr("modules.library.logger", logger)

        with pytest.raises(Failed) as caught:
            plex.check_image_for_overlay("https://example.com/poster.jpg", str(tmp_path / "104617"))

        assert str(path) in str(caught.value)
        assert "unsupported image format or corrupt file" in str(caught.value)
        assert "valid original poster" in str(caught.value)
        assert path.read_bytes() == contents
        logger.stacktrace.assert_not_called()

    def test_valid_download_is_returned(self, tmp_path):
        from PIL import Image

        path = tmp_path / "104617.jpg"
        Image.new("RGB", (2, 2)).save(path)
        config = SimpleNamespace(Requests=MagicMock())
        config.Requests.download_image.return_value = SimpleNamespace(location=str(path))
        plex = make_plex(config=config)

        assert plex.check_image_for_overlay("https://example.com/poster.jpg", str(tmp_path / "104617")) == str(path)
        assert path.exists()


class TestTracedPlexServer:
    @pytest.fixture
    def server(self):
        server = TracedPlexServer.__new__(TracedPlexServer)
        server._baseurl = "http://plex.example:32400"
        server._token = "private-token"
        server._showSecrets = False
        server._timeout = 60
        server._session = MagicMock()
        server._session.get.__name__ = "get"
        return server

    @pytest.mark.parametrize("timeout", [None, 15])
    def test_logs_before_transport_and_after_response(self, monkeypatch, server, timeout):
        test_logger = MagicMock(is_trace=True)
        monkeypatch.setattr("modules.plex.logger", test_logger)
        monkeypatch.setattr("modules.plex.time.monotonic", MagicMock(side_effect=[10, 12.5]))
        label = f"GET /library/metadata/77499 (timeout: {timeout or 60}s)"

        def send(url, **kwargs):
            test_logger.trace.assert_called_once_with(f"Plex request starting: {label}")
            assert kwargs["timeout"] == (timeout or 60)
            assert kwargs["headers"]["X-Plex-Token"] == "private-token"
            assert kwargs["params"] == {"private": "query-secret"}
            return SimpleNamespace(status_code=200, text='<MediaContainer size="0"/>')

        server._session.get.side_effect = send
        result = server.query("/library/metadata/77499?X-Plex-Token=url-secret", params={"private": "query-secret"}, timeout=timeout)

        assert result.tag == "MediaContainer"
        assert test_logger.trace.call_count == 2
        test_logger.trace.assert_called_with(f"Plex request completed: {label} after 2.500s")
        assert "secret" not in str(test_logger.trace.call_args_list)
        assert "private-token" not in str(test_logger.trace.call_args_list)

    @pytest.mark.parametrize("exception", [ReadTimeout, ConnectionError, BadRequest])
    def test_failure_logs_elapsed_time_and_preserves_exception(self, monkeypatch, server, exception):
        test_logger = MagicMock(is_trace=True)
        monkeypatch.setattr("modules.plex.logger", test_logger)
        monkeypatch.setattr("modules.plex.time.monotonic", MagicMock(side_effect=[10, 70]))
        error = exception("private exception details")

        def post(url, **kwargs):
            test_logger.trace.assert_called_once_with("Plex request starting: POST /library/metadata/77499/posters (timeout: 60s)")
            assert kwargs["data"] == b"private body"
            raise error

        with pytest.raises(exception) as caught:
            server.query("/library/metadata/77499/posters", method=post, data=b"private body")

        assert caught.value is error
        assert test_logger.trace.call_count == 2
        test_logger.trace.assert_called_with(f"Plex request failed: POST /library/metadata/77499/posters (timeout: 60s) after 60.000s ({exception.__name__})")
        test_logger.stacktrace.assert_not_called()
        assert "private" not in str(test_logger.trace.call_args_list)

    def test_trace_disabled_preserves_query_without_extra_logging(self, monkeypatch, server):
        test_logger = MagicMock(is_trace=False)
        monkeypatch.setattr("modules.plex.logger", test_logger)
        clock = MagicMock()
        monkeypatch.setattr("modules.plex.time.monotonic", clock)
        server._session.get.return_value = SimpleNamespace(status_code=200, text='<MediaContainer size="0"/>')

        assert server.query("/library/metadata/77499").tag == "MediaContainer"

        test_logger.trace.assert_not_called()
        clock.assert_not_called()


@pytest.mark.parametrize("asset_folders", [True, False])
@pytest.mark.parametrize("season_messages,episode_messages", [(True, True), (False, True), (True, False), (False, False)])
def test_missing_show_artwork_logs_paths_and_respects_settings(tmp_path, asset_folders, season_messages, episode_messages):
    show = MagicMock(spec=Show, title="The Agency (2024)", locations=["/media/The Agency (2024)"])
    seasons = [MagicMock(spec=Season, seasonNumber=n, parentTitle=show.title) for n in (1, 2)]
    episodes = [MagicMock(spec=Episode, seasonEpisode=f"s01e{n:02}", grandparentTitle=show.title) for n in (1, 2)]
    show.seasons.return_value = seasons
    seasons[0].episodes.return_value = episodes
    seasons[1].episodes.return_value = []
    for child in [*seasons, *episodes]:
        child.show.return_value = show
    root = tmp_path / "assets"
    directory = root / show.title if asset_folders else root
    directory.mkdir(parents=True)
    prefix = "" if asset_folders else f"{show.title}_"
    for filename in ["poster" if asset_folders else show.title, f"{prefix}Season01", f"{prefix}S01E01"]:
        (directory / f"{filename}.png").write_bytes(b"artwork")
    plex = make_plex(
        asset_directory=[str(root)],
        asset_folders=asset_folders,
        asset_depth=0,
        create_asset_folders=False,
        dimensional_asset_rename=False,
        show_missing_assets=True,
        show_missing_season_assets=season_messages,
        show_missing_episode_assets=episode_messages,
        query=lambda method: method(),
        upload_images=MagicMock(),
        item_labels=lambda item: [],
    )
    plex.find_and_upload_assets(show, [])
    import modules.plex as plex_module

    output = "\n".join(plex_module.logger.info_messages)
    season_path = os.path.join(directory, f"{prefix}Season02.*")
    assert (f"Missing Season 2 Poster [{season_path}]" in output) is season_messages
    episode_path = os.path.join(directory, f"{prefix}S01E02.*")
    assert (f"Missing S01E02 Title Card [{episode_path}]" in output) is episode_messages
    assert plex.upload_images.call_count == 3


@pytest.mark.parametrize("item_class", [Movie, Show])
@pytest.mark.parametrize("enabled", [True, False])
def test_missing_asset_folder_logs_all_search_locations(tmp_path, item_class, enabled):
    item = MagicMock(spec=item_class, title="Missing", locations=["/media/Missing/file.mkv" if item_class is Movie else "/media/Missing"])
    roots = [str(tmp_path / "assets"), str(tmp_path / "other")]
    plex = make_plex(asset_directory=roots, asset_folders=True, asset_depth=1, create_asset_folders=False, show_missing_assets=enabled)
    plex.find_and_upload_assets(item, [])
    import modules.plex as plex_module

    warnings = plex_module.logger.warning_messages
    assert bool(warnings) is enabled
    if enabled:
        for root in roots:
            assert os.path.join(root, "Missing") in warnings[0]
            assert os.path.join(root, "*", "Missing") in warnings[0]


@pytest.mark.parametrize("enabled", [True, False])
def test_missing_album_poster_logs_path_and_respects_setting(tmp_path, enabled):
    artist = MagicMock(spec=Artist, title="Artist")
    albums = [MagicMock(spec=Album, title=title) for title in ["Found", "Missing"]]
    artist.albums.return_value = albums
    directory = str(tmp_path / "Artist")
    plex = make_plex(
        asset_directory=[str(tmp_path)],
        asset_folders=True,
        asset_depth=0,
        show_missing_assets=False,
        show_missing_season_assets=enabled,
        query=lambda method: method(),
        upload_images=MagicMock(),
    )
    plex.find_item_assets = MagicMock(side_effect=[(None, None, None, None, directory, "Artist"), (True, None, None, None, directory, "Artist"), (None, None, None, None, directory, "Artist")])
    plex.find_and_upload_assets(artist, [])
    import modules.plex as plex_module

    output = "\n".join(plex_module.logger.info_messages)
    album_path = os.path.join(directory, "Missing.*")
    assert (f"Missing Album Missing Poster [{album_path}]" in output) is enabled


def test_flat_artwork_search_paths_include_override_roots():
    episode = MagicMock(spec=Episode, seasonEpisode="s01e08")
    plex = make_plex(asset_directory=["unused"], asset_folders=False)
    roots = [os.path.join("config", "assets"), os.path.join("extra", "assets")]
    expected = ", ".join(os.path.join(root, "The Agency (2024)_S01E08.*") for root in roots)
    assert plex.asset_search_paths(episode, folder_name="The Agency (2024)", asset_directory=roots) == expected


@pytest.mark.parametrize("asset_folders", [True, False])
def test_collection_assets_are_separate_from_item_assets(tmp_path, asset_folders):
    from plexapi.collection import Collection

    item_root = tmp_path / "items"
    collection_root = tmp_path / "collections"
    item_root.mkdir()
    collection_root.mkdir()
    name = "Shared Name"
    for root, content in [(item_root, b"item artwork"), (collection_root, b"collection artwork")]:
        directory = root / name if asset_folders else root
        directory.mkdir(exist_ok=True)
        (directory / ("poster.png" if asset_folders else f"{name}.png")).write_bytes(content)
    collection = MagicMock(spec=Collection, title=name)
    movie = MagicMock(spec=Movie, title=name, locations=[f"/media/{name}/video.mkv"])
    plex = make_plex(
        asset_directory=[str(item_root)],
        collection_asset_directory=[str(collection_root)],
        asset_folders=asset_folders,
        asset_depth=0,
        create_asset_folders=False,
        dimensional_asset_rename=False,
    )
    collection_poster = plex.find_item_assets(collection)[0]
    item_poster = plex.find_item_assets(movie)[0]
    from pathlib import Path

    assert Path(collection_poster.location).read_bytes() == b"collection artwork"
    assert Path(item_poster.location).read_bytes() == b"item artwork"
    plex.collection_asset_directory = []
    assert plex.find_item_assets(collection)[0].location == item_poster.location


def make_asset_library(root, **attrs):
    options = {"asset_folders": True, "asset_depth": 0, "create_asset_folders": False, "dimensional_asset_rename": False, "show_missing_assets": False, "show_missing_season_assets": False, "show_missing_episode_assets": False}
    return make_plex(asset_directory=[str(root)], query=lambda method: method(), upload_images=MagicMock(), item_has_overlay=lambda item: False, **{**options, **attrs})


def make_asset_show(name="Example"):
    show = MagicMock(spec=Show, title=name, locations=[f"/media/{name}"])
    seasons = [MagicMock(spec=Season, title=f"Season {n}", seasonNumber=n, parentTitle=name) for n in (1, 2)]
    for season in seasons:
        season.episodes.return_value = [MagicMock(spec=Episode, title=f"s{season.seasonNumber:02}e{n:02}", seasonEpisode=f"s{season.seasonNumber:02}e{n:02}", grandparentTitle=name) for n in (1, 2)]
        for child in [season, *season.episodes.return_value]:
            child.show.return_value = show
    show.seasons.return_value = seasons
    return show


def uploaded_assets(library):
    return {(call.args[0].title, kind): os.path.basename(image.location) for call in library.upload_images.call_args_list for kind, image in call.kwargs.items() if image}


@pytest.mark.parametrize("name", ["Example", "Example [tmdb-1]"])
@pytest.mark.parametrize("asset_folders", [True, False])
def test_asset_lookup_lists_the_folder_once(tmp_path, folder_listings, asset_folders, name):
    folder = tmp_path / name if asset_folders else tmp_path
    folder.mkdir(exist_ok=True)
    prefix = "" if asset_folders else f"{name}_"
    for file_name in ["poster.jpg" if asset_folders else f"{name}.jpg", f"{prefix}background.jpg", f"{prefix}logo.png"]:
        (folder / file_name).write_bytes(b"image")
    movie = MagicMock(spec=Movie, title=name, locations=[f"/media/{name}/movie.mkv"])
    poster, background, logo, square_art, _, _ = make_asset_library(tmp_path, asset_folders=asset_folders).find_item_assets(movie)
    assert (bool(poster), bool(background), bool(logo), bool(square_art)) == (True, True, True, False)
    assert folder_listings == [str(folder)]


@pytest.mark.parametrize("asset_folders,show_poster", [(True, True), (False, True), (False, False)])
def test_seasons_and_episodes_share_one_asset_folder_listing(tmp_path, folder_listings, asset_folders, show_poster):
    folder = tmp_path / "Example" if asset_folders else tmp_path
    folder.mkdir(exist_ok=True)
    prefix = "" if asset_folders else "Example_"
    children = {f"{prefix}Season01.jpg", f"{prefix}Season02.jpg", f"{prefix}S01E02.jpg", f"{prefix}S02E01.png"}
    for file_name in children | ({"poster.jpg" if asset_folders else "Example.jpg"} if show_poster else set()):
        (folder / file_name).write_bytes(b"image")
    library = make_asset_library(tmp_path, asset_folders=asset_folders)
    library.find_and_upload_assets(make_asset_show(), [])
    assert {file_name for (title, _), file_name in uploaded_assets(library).items() if title != "Example"} == children
    # Once for the show and once for all of its seasons and episodes.
    assert folder_listings == [str(folder)] * 2


def test_albums_share_one_asset_folder_listing(tmp_path, folder_listings):
    folder = tmp_path / "Artist"
    folder.mkdir()
    artist = MagicMock(spec=Artist, title="Artist", locations=["/media/Artist"])
    artist.albums.return_value = [MagicMock(spec=Album, title=title, parentTitle="Artist") for title in ("First", "Second", "Third")]
    for name in ("First.jpg", "Third-1.jpg"):
        (folder / name).write_bytes(b"image")
    library = make_asset_library(tmp_path)
    library.find_and_upload_assets(artist, [])
    assert uploaded_assets(library) == {("First", "poster"): "First.jpg", ("Third", "poster"): "Third-1.jpg"}
    assert folder_listings == [str(folder)] * 2


@pytest.mark.parametrize(
    "file_name,files,expected",
    [
        ("poster", ["poster-1.jpg", "poster.png", "posterx.jpg"], "poster.png"),
        ("poster", ["poster.txt", "poster-2.jpg"], "poster-2.jpg"),
        ("poster", ["posterx.jpg", "poster-x.jpg", "poster-1-2.jpg", ".poster.jpg", "poster.gif"], None),
        ("poster", ["poster.TBN"], "poster.TBN"),
        ("Album [x]", ["Album x.jpg", "Album [x]-1.jpg"], "Album [x]-1.jpg"),
        (".5 Album", [".5 Album.jpg", "5 Album.jpg"], ".5 Album.jpg"),
        pytest.param("poster", ["Poster.jpg"], None, marks=pytest.mark.skipif(os.path.normcase("A") == "a", reason="file names ignore case")),
        pytest.param("Al*m?", ["Album1.jpg", "Al*m?.jpg"], "Al*m?.jpg", marks=pytest.mark.skipif(os.name == "nt", reason="not allowed in Windows file names")),
    ],
)
def test_asset_file_names(tmp_path, file_name, files, expected):
    for name in files:
        (tmp_path / name).write_bytes(b"image")
    item = "Example" if file_name == "poster" else MagicMock(spec=Album, title=file_name, parentTitle="Artist")
    poster = make_asset_library(tmp_path).find_item_assets(item, item_asset_directory=str(tmp_path), folder_name="Example")[0]
    assert (os.path.basename(poster.location) if poster else None) == expected


def test_unusable_entries_are_not_assets(tmp_path):
    (tmp_path / "poster.jpg").mkdir()
    if os.name != "nt":  # creating links needs extra rights on Windows
        (tmp_path / "background.jpg").symlink_to(tmp_path / "gone.jpg")
    (tmp_path / "background-1.jpg").write_bytes(b"image")
    library = make_asset_library(tmp_path)
    poster, background, *_ = library.find_item_assets("Example", item_asset_directory=str(tmp_path), folder_name="Example")
    assert poster is None
    assert os.path.basename(background.location) == "background-1.jpg"
    assert library.find_item_assets("Example", item_asset_directory=str(tmp_path / "gone"), folder_name="Example")[:4] == (None, None, None, None)


def test_asset_file_deleted_or_replaced_while_its_show_is_processed(tmp_path):
    folder = tmp_path / "Example"
    folder.mkdir()
    for name in ["S01E01.jpg", "S01E02.jpg", "S02E01.jpg", "S02E01-1.jpg", "S02E02.jpg"]:
        (folder / name).write_bytes(b"image")
    library = make_asset_library(tmp_path)

    def change_files(item, **kwargs):
        if item.title == "s01e01":
            (folder / "S01E02.jpg").unlink()
            (folder / "S02E01.jpg").unlink()
            (folder / "S02E02.jpg").write_bytes(b"new image")

    library.upload_images.side_effect = change_files
    library.find_and_upload_assets(make_asset_show(), [])
    assert uploaded_assets(library) == {("s01e01", "poster"): "S01E01.jpg", ("s02e01", "poster"): "S02E01-1.jpg", ("s02e02", "poster"): "S02E02.jpg"}
    assert f":{len(b'new image')}:" in library.upload_images.call_args.kwargs["poster"].compare


def test_children_see_files_renamed_for_their_show(tmp_path):
    from PIL import Image

    folder = tmp_path / "Example"
    folder.mkdir()
    Image.new("RGB", (2, 3)).save(folder / "tall.png")
    Image.new("RGB", (3, 2)).save(folder / "wide.png")
    (folder / "S01E01.jpg").write_bytes(b"image")
    library = make_asset_library(tmp_path, dimensional_asset_rename=True)
    library.find_and_upload_assets(make_asset_show(), [])
    assert uploaded_assets(library) == {("Example", "poster"): "poster.png", ("Example", "background"): "background.png", ("s01e01", "poster"): "S01E01.jpg"}
    assert sorted(os.listdir(folder)) == ["S01E01.jpg", "background.png", "poster.png"]


@pytest.mark.skipif(os.name == "nt", reason="not allowed in Windows file names")
def test_renaming_by_dimensions_leaves_similar_folders_alone(tmp_path):
    from PIL import Image

    for folder, name, size in [("Ex*mple", "tall.png", (2, 3)), ("Example", "poster.jpg", (3, 2)), ("Example", "background.jpg", (2, 3))]:
        (tmp_path / folder).mkdir(exist_ok=True)
        Image.new("RGB", size).save(tmp_path / folder / name)
    library = make_asset_library(tmp_path, dimensional_asset_rename=True)
    poster, background, *_ = library.find_item_assets("Ex*mple", item_asset_directory=str(tmp_path / "Ex*mple"), folder_name="Ex*mple")
    assert (poster.location, background) == (str(tmp_path / "Ex*mple" / "poster.png"), None)
    assert sorted(os.listdir(tmp_path / "Example")) == ["background.jpg", "poster.jpg"]


def test_folder_is_read_again_after_a_failed_read(tmp_path, monkeypatch):
    (tmp_path / "cover.jpg").write_bytes(b"image")
    failures = [OSError(5, "Input/output error")]

    def fail_once(function):
        def wrapper(*args, **kwargs):
            if failures:
                raise failures.pop()
            return function(*args, **kwargs)

        return wrapper

    for name in ("listdir", "scandir"):
        monkeypatch.setattr(os, name, fail_once(getattr(os, name)))
    poster = make_asset_library(tmp_path).find_item_assets("Example", item_asset_directory=str(tmp_path), folder_name="Example")[0]
    assert not failures
    assert os.path.basename(poster.location) == "cover.jpg"


def test_artwork_saved_into_the_asset_folder_is_found_by_the_next_lookup(tmp_path, monkeypatch):
    monkeypatch.setattr("modules.library.logger", FakeLogger())
    folder = tmp_path / "Example"
    folder.mkdir()
    show = make_asset_show()
    season = show.seasons()[0]

    def download(title, url, directory, session=None, image_type="poster", filename=None):
        path = os.path.join(directory, f"{filename}.jpg")
        with open(path, "wb") as file:
            file.write(b"image")
        return SimpleNamespace(location=path)

    library = make_asset_library(tmp_path, prioritize_assets=False, download_url_assets=True, config=SimpleNamespace(Requests=SimpleNamespace(download_image=download)))
    library.upload_images = MagicMock(return_value=(True, False, False, False))
    library.item_images(season, {"url_poster": "https://example.com/poster.jpg"}, {"url_poster": "url_poster"}, asset_location=str(folder), image_name="Season01", folder_name="Example")
    assert os.path.basename(library.find_item_assets(season, item_asset_directory=str(folder), folder_name="Example")[0].location) == "Season01.jpg"


@pytest.mark.parametrize("override", [None, ["collection-art"]])
def test_collection_file_asset_override_reaches_metadata_scan(monkeypatch, override):
    import modules.library as library_module

    entry = ("File", "collections.yml", {}, ["item-art"])
    if override:
        entry = ("File", "collections.yml", {}, {"movies": ["item-art"], "collections": override})
    metadata = SimpleNamespace(collections={"Test": {}})
    constructor = MagicMock(return_value=metadata)
    monkeypatch.setattr(library_module, "MetadataFile", constructor)
    library = make_plex(
        config=SimpleNamespace(),
        configured_collection_files=[entry],
        scanned_collection_files=[entry],
        configured_collection_metadata_files=[],
        collection_names=[],
        collections=[],
        collection_files=[],
    )
    library.scan_files(False, False, True, False)
    constructor.assert_called_once_with(library.config, library, "File", "collections.yml", {}, entry[3], "collection")
    assert library.configured_collection_metadata_files == [metadata]
    assert library.collection_names == ["Test"]
    assert library.collections == ["Test"]


def music_item(rating_key, title, artist=None, album=None, mbid=None):
    item = SimpleNamespace(ratingKey=rating_key, title=title, guids=[SimpleNamespace(id=f"mbid://{mbid}")] if mbid else [])
    if artist:
        item.parentTitle = artist
    if album:
        item.grandparentTitle = artist
        item.parentTitle = album
    return item


def test_music_artist_id_then_unique_title_fallback_and_ambiguity():
    artists = [music_item(1, "Beyoncé", mbid="6bcf8d06-9648-456b-970f-ae9ba1c9ae95"), music_item(2, "Beyoncé & Shakira"), music_item(3, "Duplicate"), music_item(4, "Duplicate")]
    library = SimpleNamespace(is_music=True, get_all=MagicMock(return_value=artists))
    matcher = MusicMatcher([library], "artist")

    assert matcher.match(mbid="6BCF8D06-9648-456B-970F-AE9BA1C9AE95", artist="Other name") == (artists[0], None)
    assert matcher.match(mbid="18dd525e-7efb-4a2e-b2cb-f6199acaeae2", artist="BEYONCÉ & SHAKIRA") == (artists[1], None)
    assert matcher.match(artist="Duplicate") == (None, "ambiguous")
    assert matcher.match(artist="Beyoncé & Shakira feat. Someone") == (None, "not found")


def test_music_album_fallback_requires_unique_artist_and_title():
    albums = [music_item(1, "Greatest Hits", artist="ABBA"), music_item(2, "Greatest Hits", artist="Queen"), music_item(3, "Deluxe", artist="ABBA"), music_item(4, "Deluxe", artist="ABBA")]
    library = SimpleNamespace(is_music=True, get_all=MagicMock(return_value=albums))
    matcher = MusicMatcher([library], "album")

    assert matcher.match(mbid="68c46898-e359-4cad-9d35-1576b66919d4", artist="abba", album="GREATEST HITS") == (albums[0], None)
    assert matcher.match(artist="Queen", album="Greatest Hits") == (albums[1], None)
    assert matcher.match(artist="ABBA", album="Deluxe") == (None, "ambiguous")


def test_music_ambiguous_id_can_be_resolved_by_unique_titles():
    shared_mbid = "e4be8595-a0f9-4f7e-acf1-23ffef126a23"
    albums = [music_item(1, "Original", artist="Artist", mbid=shared_mbid), music_item(2, "Remaster", artist="Artist", mbid=shared_mbid)]
    library = SimpleNamespace(is_music=True, get_all=MagicMock(return_value=albums))
    matcher = MusicMatcher([library], "album")

    assert matcher.match(mbid=shared_mbid, artist="Artist", album="Original") == (albums[0], None)
    assert matcher.match(mbid=shared_mbid, artist="Artist", album="Unknown") == (None, "ambiguous")


def test_music_track_fallback_requires_artist_album_and_track():
    tracks = [music_item(1, "Black Velvet", artist="Alannah Myles", album="Alannah Myles"), music_item(2, "Black Velvet", artist="Alannah Myles", album="Greatest Hits")]
    library = SimpleNamespace(is_music=True, get_all=MagicMock(return_value=tracks))
    matcher = MusicMatcher([library], "track")

    assert matcher.match(mbid="be191a11-c480-4240-8baa-6c4be0f8d400", artist="ALANNAH MYLES", album="Alannah Myles", track="black velvet") == (tracks[0], None)
    assert matcher.match(artist="Alannah Myles", track="Black Velvet") == (None, "not found")
    assert matcher.match(artist="Alannah Myles", album="Greatest Hits", track="Black Velvet") == (tracks[1], None)


def test_music_track_duration_requires_one_close_match():
    tracks = [music_item(1, "Black Velvet", artist="Alannah Myles", album="Alannah Myles"), music_item(2, "Black Velvet", artist="Alannah Myles", album="Greatest Hits")]
    tracks[0].duration = 287477
    tracks[1].duration = 305000
    library = SimpleNamespace(is_music=True, get_all=MagicMock(return_value=tracks))
    matcher = MusicMatcher([library], "track")

    assert matcher.match_track_duration("ALANNAH MYLES", "Black Velvet", 288000) == (tracks[0], None)
    assert matcher.match_track_duration("Alannah Myles", "Black Velvet", 0) == (None, "not found")
    tracks[1].duration = 288500
    assert matcher.match_track_duration("Alannah Myles", "Black Velvet", 288000) == (None, "ambiguous")


def test_music_track_matches_unicode_and_ascii_artist_hyphens():
    track = music_item(11526, "Crying at the Discotheque", artist="Sophie Ellis‐Bextor", album="Crying at the Discotheque")
    track.duration = 231444
    library = SimpleNamespace(is_music=True, get_all=MagicMock(return_value=[track]))
    matcher = MusicMatcher([library], "track")

    assert matcher.match_track_duration("Sophie Ellis-Bextor", "Crying at the Discotheque", 231000) == (track, None)
    assert matcher.match(artist="Sophie Ellis-Bextor", album="Crying at the Discotheque", track="Crying at the Discotheque") == (track, None)


def test_music_dash_normalization_still_requires_unique_match():
    tracks = [music_item(1, "Crying at the Discotheque", artist="Sophie Ellis‐Bextor", album="Crying at the Discotheque"), music_item(2, "Crying at the Discotheque", artist="Sophie Ellis-Bextor", album="Crying at the Discotheque")]
    for track in tracks:
        track.duration = 231444
    library = SimpleNamespace(is_music=True, get_all=MagicMock(return_value=tracks))
    matcher = MusicMatcher([library], "track")

    assert matcher.match_track_duration("Sophie Ellis-Bextor", "Crying at the Discotheque", 231000) == (None, "ambiguous")
    assert matcher.match(artist="Sophie Ellis-Bextor", album="Crying at the Discotheque", track="Crying at the Discotheque") == (None, "ambiguous")


def test_music_track_original_title_fallback_and_album_artist_precedence():
    compilation_early = music_item(1, "Song", artist="Various Artists", album="Now 1")
    compilation_early.originalTitle = "Real Artist"
    compilation_early.duration = 195000
    compilation_early.parentYear = 1998

    compilation_late = music_item(2, "Song", artist="Various Artists", album="Now 2")
    compilation_late.originalTitle = "Real Artist"
    compilation_late.duration = 240000
    compilation_late.parentYear = 2005

    album_artist_track = music_item(3, "Shared", artist="Main Artist", album="Shared Album")
    album_artist_track.duration = 210000
    compilation_shadow = music_item(4, "Shared", artist="Various Artists", album="Shared Album")
    compilation_shadow.originalTitle = "Main Artist"
    compilation_shadow.duration = 210000

    library = SimpleNamespace(is_music=True, get_all=MagicMock(return_value=[compilation_early, compilation_late, album_artist_track, compilation_shadow]))

    # Default MusicMatcher keeps track-artist fallback off for other music builders.
    default_matcher = MusicMatcher([library], "track")
    assert default_matcher.match(artist="Real Artist", album="Now 1", track="Song") == (None, "not found")
    assert default_matcher.match_track_duration("Real Artist", "Song", 240500) == (None, "not found")
    assert default_matcher.match_earliest_track("Real Artist", "Song") == (None, "not found")
    assert default_matcher.match_track_artist_title("Real Artist", "Song") == (None, "not found")
    assert default_matcher.match(artist="Main Artist", album="Shared Album", track="Shared") == (album_artist_track, None)

    matcher = MusicMatcher([library], "track", track_artist_fallback=True)

    assert matcher.match(artist="Real Artist", album="Now 1", track="Song") == (compilation_early, None)
    assert matcher.match_track_duration("Real Artist", "Song", 240500) == (compilation_late, None)
    assert matcher.match_earliest_track("Real Artist", "Song") == (compilation_early, None)
    assert matcher.match_track_artist_title("Real Artist", "Song") == (None, "ambiguous")
    # Exact album-artist matches keep priority and do not turn ambiguous when a compilation also uses originalTitle.
    assert matcher.match(artist="Main Artist", album="Shared Album", track="Shared") == (album_artist_track, None)
    assert matcher.match_track_duration("Main Artist", "Shared", 210000) == (album_artist_track, None)
    assert matcher.match_track_artist_title("Main Artist", "Shared") == (album_artist_track, None)


def test_music_matcher_track_artist_fallback_does_not_reload_partial_plexapi_tracks():
    server = MagicMock()
    server.query.side_effect = AssertionError("unexpected Plex reload")
    initpath = "/library/sections/3/all?type=10"

    normal_el = Element(
        "Track",
        ratingKey="101",
        key="/library/metadata/101",
        parentRatingKey="201",
        title="Regular Song",
        grandparentTitle="Regular Artist",
        parentTitle="Regular Album",
        duration="200000",
    )
    SubElement(normal_el, "Guid", id="mbid://11111111-1111-1111-1111-111111111111")
    normal_track = Track(server, normal_el, initpath=initpath)

    compilation_el = Element(
        "Track",
        ratingKey="102",
        key="/library/metadata/102",
        parentRatingKey="202",
        title="Comp Song",
        grandparentTitle="Various Artists",
        parentTitle="Now 1",
        originalTitle="Real Artist",
        duration="215000",
    )
    SubElement(compilation_el, "Guid", id="mbid://22222222-2222-2222-2222-222222222222")
    compilation_track = Track(server, compilation_el, initpath=initpath)

    assert normal_track.isFullObject() is False
    assert compilation_track.isFullObject() is False

    library = SimpleNamespace(is_music=True, get_all=MagicMock(return_value=[normal_track, compilation_track]))
    matcher = MusicMatcher([library], "track", track_artist_fallback=True)

    assert server.query.call_count == 0
    assert matcher.match(artist="Regular Artist", album="Regular Album", track="Regular Song") == (normal_track, None)
    assert matcher.match(artist="Real Artist", album="Now 1", track="Comp Song") == (compilation_track, None)
    assert matcher.match_track_duration("Real Artist", "Comp Song", 215500) == (compilation_track, None)
    assert matcher.match_track_artist_title("Real Artist", "Comp Song") == (compilation_track, None)
    assert server.query.call_count == 0


def _rating(image, value, rating_type):
    return SimpleNamespace(image=image, value=value, type=rating_type)


@pytest.mark.parametrize(
    "ratings, expected_critic, expected_audience",
    [
        # Plex's own agents: ripe/rotten critic scores and upright/spilled audience scores.
        ([_rating("rottentomatoes://image.rating.ripe", 9.1, "critic"), _rating("rottentomatoes://image.rating.upright", 8.4, "audience")], 9.1, 8.4),
        ([_rating("rottentomatoes://image.rating.rotten", 3.2, "critic"), _rating("rottentomatoes://image.rating.spilled", 4.5, "audience")], 3.2, 4.5),
        # Certified Fresh critic scores use the certified icon.
        ([_rating("rottentomatoes://image.rating.certified", 9.6, "critic"), _rating("rottentomatoes://image.rating.upright", 8.8, "audience")], 9.6, 8.8),
        ([_rating("rottentomatoes://image.rating.certified", 9.6, "critic")], 9.6, None),
        # Without a type, the icon decides.
        ([_rating("rottentomatoes://image.rating.certified", 9.6, None), _rating("rottentomatoes://image.rating.spilled", 5.0, None)], 9.6, 5.0),
    ],
)
def test_get_ratings_sorts_rotten_tomatoes_critic_and_audience_scores(ratings, expected_critic, expected_audience):
    item = SimpleNamespace(ratings=[_rating("imdb://image.rating", 8.7, "audience"), *ratings])
    result = Plex.get_ratings(cast(Plex, None), item)
    assert result["plex_imdb"] == 8.7
    assert result["plex_tomatoes"] == expected_critic
    assert result["plex_tomatoesaudience"] == expected_audience


class TestNoItemsFound:
    def test_plex_builder_that_matches_nothing_raises_no_items_found(self, monkeypatch):
        from modules.util import Failed, NoItemsFound

        monkeypatch.setattr("modules.plex.logger", FakeLogger())
        plex = Plex.__new__(Plex)
        plex.get_all = MagicMock(return_value=[])

        with pytest.raises(NoItemsFound, match="Plex Error: No Items found in Plex") as raised:
            plex.get_rating_keys("library_all", "movie")

        assert isinstance(raised.value, Failed)


@pytest.mark.parametrize("source", ["server", "plex"])
def test_server_image_source_preserves_plex_picker_behavior(source):
    plex = make_plex(mass_poster_update={"source": source, "language": None})
    plex.upload_poster = MagicMock()
    plex.item_labels = MagicMock(return_value=[])
    item = make_plex_item()
    item.posters.return_value = [SimpleNamespace(key="https://provider.example/poster.jpg")]
    assert plex.image_update(item, None, tmdb=(source, None)) == ("Reset", "Plex", "Updated")
    plex.upload_poster.assert_called_once_with(item, "https://provider.example/poster.jpg", url=True)


def test_rejected_overlaid_download_preserves_original_backup(tmp_path):
    from PIL import Image

    library = make_plex()
    backup = tmp_path / "original.png"
    Image.new("RGB", (10, 15), "red").save(backup)

    def download(title, url, path, **kwargs):
        image = Image.new("RGB", (10, 15), "blue")
        exif = image.getexif()
        exif[0x04BC] = "overlay"
        image.save(path + ".png", exif=exif)
        return SimpleNamespace(location=path + ".png")

    library.config.Requests = SimpleNamespace(download_image=download)
    with pytest.raises(Failed, match="already has an Overlay"):
        library.check_image_for_overlay("https://example.com/already-overlaid.png", str(tmp_path / "original"))
    with Image.open(backup) as image:
        assert image.getpixel((0, 0)) == (255, 0, 0)
    assert not list(tmp_path.glob("*.refresh*"))


def test_server_source_warns_and_fails_when_plex_image_type_is_unavailable():
    import modules.plex as plex_module

    plex = make_plex(mass_logo_update={"source": "server", "language": None})
    item = SimpleNamespace(title="Unsupported")
    assert plex.image_update(item, None, tmdb=("server", None), image_type="logo") == ("Reset", "Plex", "Failed")
    assert "Logo | Plex Image Type Not Supported" in plex_module.logger.warning_messages


class TestParentItems:
    """Sorting overlays, finding assets and reading ratings share one request per show or artist."""

    @staticmethod
    def _library(tmp_path, folders=(), **attrs):
        for folder in folders:
            (tmp_path / folder).mkdir()
        return make_plex(is_movie=False, is_show=True, asset_directory=[str(tmp_path)], asset_folders=True, imdb_map={}, asset_depth=0, create_asset_folders=False, dimensional_asset_rename=False, parent_items={}, **attrs)

    def test_each_show_is_requested_once_for_all_its_seasons_and_episodes(self, tmp_path):
        imdb = MagicMock(get_rating=lambda imdb_id: {"tt1": 8.0, "tt2": 5.0}[imdb_id], get_episode_rating=lambda imdb_id, season, episode, show_ids=None: {"tt1": 8.0, "tt2": 5.0}[imdb_id] + episode / 10)
        config = SimpleNamespace(Cache=None, MDBList=MagicMock(limit=False), IMDb=imdb)
        plex = self._library(tmp_path, ["Example (1990)", "Example (2020)"], config=config)
        plex.get_ids = lambda show: (None, None, f"tt{show.ratingKey}")
        # Equal titles: only the rating key tells these two shows apart.
        server = FakePlexMetadata(
            {
                1: {"title": "Example", "titleSort": "Example 2", "locations": ["/tv/Example (2020)"]},
                2: {"title": "Example", "titleSort": "Example 1", "locations": ["/tv/Example (1990)"]},
            }
        )
        items = [server.item(Episode, key * 100 + number, key, parentIndex="1", index=str(number), grandparentTitle="Example") for number in (1, 2, 3) for key in (1, 2)]
        items += [server.item(Season, key * 10, key, index="1", parentTitle="Example") for key in (1, 2)]

        titles = [plex.get_item_display_title(item, sort=True) for item in items]
        folders = [plex.find_item_assets(item)[5] for item in items]
        plex.prefetch_mdblist(items)
        plex.prefetch_imdb(items, ratings=True)
        ratings = [plex.fetch_overlay_value(item, "imdb_rating") for item in items]

        assert titles == ["Example 2 S01E01", "Example 1 S01E01", "Example 2 S01E02", "Example 1 S01E02", "Example 2 S01E03", "Example 1 S01E03", "Example 2 Season 1", "Example 1 Season 1"]
        assert folders == ["Example (2020)", "Example (1990)"] * 4
        assert ratings == [8.1, 5.1, 8.2, 5.2, 8.3, 5.3, 8.0, 5.0]
        assert server.requests == [1, 2]

    def test_outside_an_overlay_run_every_item_requests_its_parent(self, tmp_path):
        plex = self._library(tmp_path, ["Old", "New"])
        plex.parent_items = None
        server = FakePlexMetadata({1: {"title": "Example", "locations": ["/tv/Old"]}})
        season = server.item(Season, 10, 1, index="1")

        assert plex.find_item_assets(season)[5] == "Old"
        server.parents[1]["locations"] = ["/tv/New"]
        assert plex.find_item_assets(season)[5] == "New"
        assert server.requests == [1, 1]

    def test_each_artist_is_requested_once_for_all_its_albums(self, tmp_path):
        plex = self._library(tmp_path, ["The Band"])
        server = FakePlexMetadata({1: {"type": "artist", "title": "The Band", "titleSort": "Band", "locations": ["/music/The Band"]}})
        albums = [server.item(Album, 10 + number, 1, title=f"Album {number}") for number in (1, 2, 3)]

        assert [plex.get_item_display_title(album, sort=True) for album in albums] == ["Band Album Album 1", "Band Album Album 2", "Band Album Album 3"]
        assert {plex.find_item_assets(album)[5] for album in albums} == {"The Band"}
        assert server.requests == [1]

    def test_items_without_a_parent_rating_key_request_their_own_parent(self, tmp_path):
        plex = self._library(tmp_path)
        server = FakePlexMetadata({1: {"title": "First"}, 2: {"title": "Second"}})
        episodes = [server.item(Episode, key * 10, key, parentIndex="1", index="1", grandparentRatingKey=None) for key in (1, 2)]
        for episode in episodes:
            # PlexAPI reloads such an item as soon as the missing key is read. The server does not know these episodes, so that would fail.
            episode._autoReload = True

        assert [plex.get_item_display_title(episode, sort=True) for episode in episodes] == ["First S01E01", "Second S01E01"]
        assert server.requests == [1, 2]

    def test_failed_parent_request_is_raised_and_tried_again(self, tmp_path):
        plex = self._library(tmp_path)
        server = FakePlexMetadata({})
        episode = server.item(Episode, 10, 1, parentIndex="1", index="1")

        with pytest.raises(NotFound):
            plex.find_item_assets(episode)
        server.parents[1] = {"title": "Example"}

        assert plex.get_item_display_title(episode, sort=True) == "Example S01E01"
        assert server.requests == [1, 1]

    def test_every_episode_of_a_show_without_locations_fails(self, tmp_path):
        plex = self._library(tmp_path)
        server = FakePlexMetadata({1: {"title": "Example"}})
        for number in (1, 2):
            with pytest.raises(Failed, match=f"No video filepath found for Episode {number}"):
                plex.find_item_assets(server.item(Episode, number + 10, 1, title=f"Episode {number}", parentIndex="1", index=str(number)))


class TestAudioProfileFilter:
    def test_audio_profile_filter_reads_media_audio_profile(self):
        from datetime import datetime

        plex = make_plex()
        movie = MagicMock(spec=Movie)
        movie.media = [SimpleNamespace(audioProfile="ma")]
        plex.reload = MagicMock(return_value=movie)

        assert plex.check_filter(movie, "audio_profile", "", "audio_profile", ["ma"], datetime.now()) is True
        assert plex.check_filter(movie, "audio_profile", "", "audio_profile", ["lc"], datetime.now()) is False
