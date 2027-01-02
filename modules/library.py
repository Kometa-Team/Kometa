import hashlib
import json
import os
import re
import shutil
import time
from abc import ABC, abstractmethod
from contextlib import nullcontext
from datetime import datetime, timezone
from typing import cast

from PIL import Image, UnidentifiedImageError
from requests.exceptions import RequestException, Timeout

from modules import people_posters, timings, util
from modules.media_server import Capability
from modules.meta import MetadataFile, OverlayFile
from modules.operations import Operations
from modules.poster import ImageData
from modules.rating_operations import SILO_OPERATIONS
from modules.schedule_mode import cached_item_key, parse_added_duration
from modules.util import Failed, NotScheduled, PlexImageUploadError, PosterHasOverlay

# Above this many rating keys a diff run's overlays gather library-wide instead:
# the keys travel in request URLs, and a large diff gains little from targeting.
DIFF_TARGET_KEY_LIMIT = 500

logger = util.logger


class Library(ABC):
    # Shows and artists fetched through their episodes, seasons and albums, by rating key. Only a dict during an overlay run, so nothing else works with an old title or path.
    parent_items: dict | None = None

    def __init__(self, config, params):
        self.server = params.get("server") if isinstance(params, dict) else None
        self.clean_bundles = False
        self.empty_trash = False
        self.optimize = False
        self.session = None
        self.Radarr = None
        self.Sonarr = None
        self.Seerr = None
        self.Lidarr = None
        self.Tautulli = None
        self.Tracearr = None
        self.Webhooks = None
        self.Operations = Operations(config, self)
        self.Overlays = None
        self.collections = []
        self.collection_names = []
        self.metadatas = []
        self.queues = {}
        self.image_styles = {}
        self.collection_images = {}
        self.queue_current = 0
        self.collection_files = []
        # Includes parsed files which are configured but scheduled out of this run.
        self.configured_collection_metadata_files = []
        # Collection files whose configured names could not be read this run.
        self.incomplete_collection_files = []
        self.metadata_files = []
        self.overlay_files = []
        self.images_files = []
        self.movie_map = {}
        self.show_map = {}
        self.imdb_map = {}
        self.anidb_map = {}
        self.reverse_anidb = {}
        self.mal_map = {}
        self.reverse_mal = {}
        self.movie_rating_key_map = {}
        self.show_rating_key_map = {}
        self.imdb_rating_key_map = {}
        self.plex_map = {}
        self.plex_map_levels = set()
        self.cached_items = {}
        self.scheduled_cached_keys = set()
        self.scheduled_item_keys = set()
        # Seasons, episodes, albums and tracks a search returned from outside the schedule scope.
        self.unscheduled_item_keys = set()
        self.schedule_mode = params.get("schedule_mode", "full")
        # Per-run memo for check_filter's plain item attribute reads, keyed by (ratingKey, attr) - cleared per-item in reload() whenever a real reload happens, so it never outlives cached_items' own freshness guarantee.
        self.filter_attr_cache = {}
        self.run_again = []
        self.type = ""
        self.config = config
        self.name = params["name"]
        self.original_mapping_name = params["mapping_name"]
        self.scanned_collection_files = params["collection_files"]
        self.configured_collection_files = params.get("configured_collection_files", params["collection_files"])
        self.scanned_metadata_files = params["metadata_files"]
        self.scanned_overlay_files = params["overlay_files"]
        self.scanned_image_files = params["image_files"]
        self.skip_library = params["skip_library"]
        self.asset_depth = params["asset_depth"]
        self.asset_directory = params["asset_directory"] if params["asset_directory"] else []
        self.collection_asset_directory = params.get("collection_asset_directory") or []
        self.default_dir = params["default_dir"]
        self.mapping_name, output = util.validate_filename(self.original_mapping_name)
        self.image_table_name = self.config.Cache.get_image_table_name(self.original_mapping_name) if self.config.Cache else None
        self.xml_library_id = int(self.image_table_name.rsplit("_", 1)[1]) if self.image_table_name else None
        self.xml_updates = []
        self.overlay_folder = os.path.join(self.config.default_dir, "overlays")
        self.silo_shelves = params.get("silo_shelves", False)
        self.overlay_backup = os.path.join(self.overlay_folder, f"{self.mapping_name} Original Posters")
        self.report_path = params["report_path"] if params["report_path"] else os.path.join(self.default_dir, f"{self.mapping_name}_report.yml")
        self.report_data = {}
        self.run_order = params["run_order"]
        self.asset_folders = params["asset_folders"]
        self.create_asset_folders = params["create_asset_folders"]
        self.dimensional_asset_rename = params["dimensional_asset_rename"]
        self.prioritize_assets = params["prioritize_assets"]
        self.download_url_assets = params["download_url_assets"]
        self.show_missing_season_assets = params["show_missing_season_assets"]
        self.show_missing_episode_assets = params["show_missing_episode_assets"]
        self.show_asset_not_needed = params["show_asset_not_needed"]
        self.sync_mode = params["sync_mode"]
        self.allow_smart_fallback = params.get("allow_smart_fallback", True)
        self.default_collection_order = params["default_collection_order"]
        self.minimum_items = params["minimum_items"]
        self.item_refresh_delay = params["item_refresh_delay"]
        self.delete_below_minimum = params["delete_below_minimum"]
        self.delete_not_scheduled = params["delete_not_scheduled"]
        self.auto_sort_hubs = params["auto_sort_hubs"]
        self.hub_priorities = {}
        self.hub_config_order = {}
        self.hub_title_sorts = {}
        self.missing_only_released = params["missing_only_released"]
        self.show_unmanaged = params["show_unmanaged"]
        self.show_unconfigured = params["show_unconfigured"]
        self.show_filtered = params["show_filtered"]
        self.show_unfiltered = params["show_unfiltered"]
        self.show_options = params["show_options"]
        self.show_missing = params["show_missing"]
        self.show_missing_assets = params["show_missing_assets"]
        self.save_report = params["save_report"]
        self.only_filter_missing = params["only_filter_missing"]
        self.ignore_ids = params["ignore_ids"]
        self.ignore_imdb_ids = params["ignore_imdb_ids"]
        self.ignore_labels = params["ignore_labels"]
        self.respect_ignore_ids = bool(params["respect_ignore_ids"])
        self.overlay_artwork_quality = params["overlay_artwork_quality"]
        self.overlay_artwork_filetype = params["overlay_artwork_filetype"]
        self.assets_for_all = params["assets_for_all"]
        self.assets_for_all_collections = params["assets_for_all_collections"]
        self.delete_collections = params["delete_collections"]
        self.mass_studio_update = params["mass_studio_update"]
        self.silo_rating_updates = {target: params[operation] for target, operation in SILO_OPERATIONS.items() if params.get(operation)}
        self.mass_genre_update = params["mass_genre_update"]
        self.mass_audience_rating_update = params["mass_audience_rating_update"]
        self.mass_critic_rating_update = params["mass_critic_rating_update"]
        self.mass_user_rating_update = params["mass_user_rating_update"]
        self.mass_episode_audience_rating_update = params["mass_episode_audience_rating_update"]
        self.mass_episode_critic_rating_update = params["mass_episode_critic_rating_update"]
        self.mass_episode_user_rating_update = params["mass_episode_user_rating_update"]
        self.mass_content_rating_update = params["mass_content_rating_update"]
        self.mass_original_title_update = params["mass_original_title_update"]
        self.mass_originally_available_update = params["mass_originally_available_update"]
        self.mass_added_at_update = params["mass_added_at_update"]
        self.mass_imdb_parental_labels = params["mass_imdb_parental_labels"]
        self.mass_poster_update = params["mass_poster_update"]
        self.mass_background_update = params["mass_background_update"]
        self.mass_logo_update = params["mass_logo_update"]
        self.mass_square_art_update = params["mass_square_art_update"]
        self.radarr_add_all_existing = params["radarr_add_all_existing"]
        self.radarr_remove_by_tag = params["radarr_remove_by_tag"]
        self.sonarr_add_all_existing = params["sonarr_add_all_existing"]
        self.sonarr_remove_by_tag = params["sonarr_remove_by_tag"]
        self.lidarr_add_all_existing = params["lidarr_add_all_existing"]
        self.lidarr_remove_by_tag = params["lidarr_remove_by_tag"]
        self.update_blank_track_titles = params["update_blank_track_titles"]
        self.remove_title_parentheses = params["remove_title_parentheses"]
        self.remove_overlays = params["remove_overlays"]
        self.reapply_overlays = params["reapply_overlays"]
        self.reset_overlays = params["reset_overlays"]
        self.replace_overlaid_posters = params.get("replace_overlaid_posters")
        self.mass_collection_mode = params["mass_collection_mode"]
        self.metadata_backup = params["metadata_backup"]
        self.unused_assets_report = params.get("unused_assets_report")
        self.genre_mapper = params["genre_mapper"]
        self.content_rating_mapper = params["content_rating_mapper"]
        self.changes_webhooks = params["changes_webhooks"]
        self.split_duplicates = params["split_duplicates"]  # TODO: Here or just in Plex?
        self.sync_watchlist_to_serializd = params["sync_watchlist_to_serializd"]
        self.stats = {
            "created": 0,
            "modified": 0,
            "deleted": 0,
            "added": 0,
            "unchanged": 0,
            "removed": 0,
            "radarr": 0,
            "sonarr": 0,
            "lidarr": 0,
            "names": [],
        }
        self.status = {}
        self.plex_bulk_edit_batch_size = params["plex_bulk_edit_batch_size"]

        self.items_library_operation = (
            True
            if self.assets_for_all
            or self.silo_rating_updates
            or self.mass_genre_update
            or self.remove_title_parentheses
            or self.mass_audience_rating_update
            or self.mass_critic_rating_update
            or self.mass_user_rating_update
            or self.mass_episode_audience_rating_update
            or self.mass_episode_critic_rating_update
            or self.mass_episode_user_rating_update
            or self.mass_content_rating_update
            or self.mass_originally_available_update
            or self.mass_added_at_update
            or self.mass_original_title_update
            or self.mass_imdb_parental_labels
            or self.genre_mapper
            or self.content_rating_mapper
            or self.mass_studio_update
            or self.radarr_add_all_existing
            or self.sonarr_add_all_existing
            or self.lidarr_add_all_existing
            or self.mass_poster_update
            or self.mass_background_update
            or self.mass_logo_update
            or self.mass_square_art_update
            or self.sync_watchlist_to_serializd
            else False
        )
        self.library_operation = (
            True
            if self.items_library_operation
            or self.delete_collections
            or self.mass_collection_mode
            or self.radarr_remove_by_tag
            or self.sonarr_remove_by_tag
            or self.lidarr_remove_by_tag
            or self.show_unmanaged
            or self.show_unconfigured
            or self.metadata_backup
            or self.unused_assets_report
            or self.update_blank_track_titles
            else False
        )
        self.label_operations = True if self.assets_for_all or self.mass_imdb_parental_labels or self.ignore_labels else False

        if not params.get("defer_asset_directory_logging", False):
            if self.asset_directory:
                logger.info("")
                for ad in self.asset_directory:
                    logger.info(f"Using Asset Directory: {ad}")

            for ad in self.collection_asset_directory:
                logger.info(f"Using Collection Asset Directory: {ad}")

        if output:
            logger.info("")
            logger.info(output)

    def supports(self, capability: Capability) -> bool:
        return self.server is not None and self.server.supports(capability)

    def require(self, capability: Capability):
        """Raise ``Failed`` when this library's server cannot perform ``capability``."""
        if self.server is None:
            raise Failed("Media server is not configured for this library")
        return self.server.require(capability)

    def item_is_ignored(self, item, tmdb_id=None, tvdb_id=None, imdb_id=None):
        if not self.ignore_ids and not self.ignore_imdb_ids:
            return False
        ignored_ids = {str(ignore_id) for ignore_id in self.ignore_ids}
        if any(item_id is not None and str(item_id) in ignored_ids for item_id in [tmdb_id, tvdb_id]):
            return True
        if tmdb_id is None and tvdb_id is None and imdb_id is None:
            try:
                tmdb_id, tvdb_id, imdb_id = self.get_ids(item)
            except Failed:
                tmdb_id = None
                tvdb_id = None
                imdb_id = None
        if any(item_id is not None and str(item_id) in ignored_ids for item_id in [tmdb_id, tvdb_id]):
            return True
        return imdb_id is not None and str(imdb_id).lower() in self.ignore_imdb_ids

    def item_has_ignore_label(self, item, current_labels=None):
        if not self.ignore_labels:
            return False
        labels = current_labels if current_labels is not None else [la.tag for la in self.item_labels(item)]
        return any(label in labels for label in self.ignore_labels)

    def scan_configured_collection_names(self, scheduled_only=False):
        """Read configured names from files that are not run this time, or with ``scheduled_only`` from the files that are."""
        for file_entry in self.configured_collection_files:
            if (file_entry in self.scanned_collection_files) != scheduled_only:
                continue
            file_type, metadata_file, temp_vars, asset_directory = file_entry
            try:
                meta_obj = MetadataFile(self.config, self, file_type, metadata_file, temp_vars, asset_directory, "collection", configured_names_only=True)
                self.configured_collection_metadata_files.append(meta_obj)
                if meta_obj.collections:
                    self.collection_names.extend([c for c in meta_obj.collections if c not in self.collection_names])
            except NotScheduled:
                self.incomplete_collection_files.append(str(metadata_file))
            except Failed as e:
                logger.debug(f"Configured collection names failed to load from {metadata_file}: {e}")
                self.incomplete_collection_files.append(str(metadata_file))

    def scan_files(self, operations_only, overlays_only, collection_only, metadata_only):
        self.scan_configured_collection_names()
        if not operations_only and not overlays_only and not metadata_only:
            for file_entry in self.scanned_collection_files:
                file_type, metadata_file, temp_vars, asset_directory = file_entry
                try:
                    meta_obj = MetadataFile(self.config, self, file_type, metadata_file, temp_vars, asset_directory, "collection")
                    if meta_obj.collections:
                        self.collections.extend([c for c in meta_obj.collections])
                        self.collection_names.extend([c for c in meta_obj.collections if c not in self.collection_names])
                    self.collection_files.append(meta_obj)
                    self.configured_collection_metadata_files.append(meta_obj)
                except Failed as e:
                    logger.error(e)
                    logger.info("Collection File Failed To Load")
                    self.incomplete_collection_files.append(str(metadata_file))
                except NotScheduled as e:
                    logger.info("")
                    logger.separator(f"Skipping {e} Collection File")
                    self.incomplete_collection_files.append(str(metadata_file))
        elif getattr(self, "unused_assets_report", None):
            # Collection files are not run in this mode, but the report still needs every configured name.
            self.scan_configured_collection_names(scheduled_only=True)
        if not operations_only and not overlays_only and not collection_only:
            for file_type, metadata_file, temp_vars, asset_directory in self.scanned_metadata_files:
                try:
                    meta_obj = MetadataFile(self.config, self, file_type, metadata_file, temp_vars, asset_directory, "metadata")
                    if meta_obj.metadata:
                        self.metadatas.extend([m for m in meta_obj.metadata])
                    self.metadata_files.append(meta_obj)
                except Failed as e:
                    logger.error(e)
                    logger.info("Metadata File Failed To Load")
                except NotScheduled as e:
                    logger.info("")
                    logger.separator(f"Skipping {e} Metadata File")
        if not operations_only and not collection_only and not metadata_only:
            for file_type, overlay_file, temp_vars, asset_directory in self.scanned_overlay_files:
                try:
                    overlay_obj = OverlayFile(self.config, self, file_type, overlay_file, temp_vars, asset_directory, self.queue_current)
                    self.overlay_files.append(overlay_obj)
                    for qk, qv in overlay_obj.queues.items():
                        self.queues[self.queue_current] = qv
                        self.queue_current += 1
                except Failed as e:
                    logger.error(e)
                    logger.info("Overlay File Failed To Load")
                except NotScheduled as e:
                    logger.info("")
                    logger.separator(f"Skipping {e} Overlay File")
        if not operations_only and not overlays_only and not collection_only:
            for file_type, images_file, temp_vars, asset_directory in self.scanned_image_files:
                try:
                    images_obj = MetadataFile(self.config, self, file_type, images_file, temp_vars, asset_directory, "image")
                    self.images_files.append(images_obj)
                except Failed as e:
                    logger.error(e)
                    logger.info("Image File Failed To Load")
                except NotScheduled as e:
                    logger.info("")
                    logger.separator(f"Skipping {e} Image File")

    @timings.timed("image_upload")
    def upload_images(self, item, poster=None, background=None, logo=None, square_art=None, overlay=False):
        poster_uploaded = False
        if poster is not None:
            try:
                image_compare = None
                if self.config.Cache:
                    _, image_compare, _ = self.config.Cache.query_image_map(item.ratingKey, self.image_table_name)
                cache_validator = getattr(self, "poster_cache_is_valid", None)
                if image_compare and callable(cache_validator) and not cache_validator(item):
                    image_compare = None
                if not image_compare or str(poster.compare) != str(image_compare):
                    if overlay:
                        self.reload(item, force=True)
                        if overlay and "Overlay" in [la.tag for la in self.item_labels(item)]:
                            item.removeLabel("Overlay")
                    poster_uploaded = self._upload_image(item, poster)
                    logger.info(f"Metadata: {poster.attribute} updated {poster.message}")
                elif self.show_asset_not_needed:
                    logger.info(f"Metadata: {poster.prefix}poster update not needed")
            except PlexImageUploadError as e:
                logger.error(f"Metadata: {poster.attribute} update skipped for {item.title}: {e}; {poster.message}. Continuing the run.")
            except Timeout:
                logger.error(f"Plex Error: Plex server timed out while updating {poster.attribute} {poster.message}")
            except (Failed, RequestException):
                logger.stacktrace()
                logger.error(f"Metadata: {poster.attribute} failed to update {poster.message}")

        background_uploaded = False
        if background is not None:
            try:
                image_compare = None
                if self.config.Cache:
                    _, image_compare, _ = self.config.Cache.query_image_map(item.ratingKey, f"{self.image_table_name}_backgrounds")
                if not image_compare or str(background.compare) != str(image_compare):
                    background_uploaded = self._upload_image(item, background)
                    logger.info(f"Metadata: {background.attribute} updated {background.message}")
                elif self.show_asset_not_needed:
                    logger.info(f"Metadata: {background.prefix}background update not needed")
            except PlexImageUploadError as e:
                logger.error(f"Metadata: {background.attribute} update skipped for {item.title}: {e}; {background.message}. Continuing the run.")
            except Timeout:
                logger.error(f"Plex Error: Plex server timed out while updating {background.attribute} {background.message}")
            except (Failed, RequestException):
                logger.stacktrace()
                logger.error(f"Metadata: {background.attribute} failed to update {background.message}")

        logo_uploaded = False
        if logo is not None:
            try:
                image_compare = None
                if self.config.Cache:
                    _, image_compare, _ = self.config.Cache.query_image_map(item.ratingKey, f"{self.image_table_name}_logos")
                if not image_compare or str(logo.compare) != str(image_compare):
                    logo_uploaded = self._upload_image(item, logo)
                    logger.info(f"Metadata: {logo.attribute} updated {logo.message}")
                elif self.show_asset_not_needed:
                    logger.info(f"Metadata: {logo.prefix}logo update not needed")
            except PlexImageUploadError as e:
                logger.error(f"Metadata: {logo.attribute} update skipped for {item.title}: {e}; {logo.message}. Continuing the run.")
            except Timeout:
                logger.error(f"Plex Error: Plex server timed out while updating {logo.attribute} {logo.message}")
            except (Failed, RequestException):
                logger.stacktrace()
                logger.error(f"Metadata: {logo.attribute} failed to update {logo.message}")

        square_art_uploaded = False
        if square_art is not None:
            try:
                image_compare = None
                if self.config.Cache:
                    _, image_compare, _ = self.config.Cache.query_image_map(item.ratingKey, f"{self.image_table_name}_square_arts")
                if not image_compare or str(square_art.compare) != str(image_compare):
                    square_art_uploaded = self._upload_image(item, square_art)
                    logger.info(f"Metadata: {square_art.attribute} updated {square_art.message}")
                elif self.show_asset_not_needed:
                    logger.info(f"Metadata: {square_art.prefix}square art update not needed")
            except PlexImageUploadError as e:
                logger.error(f"Metadata: {square_art.attribute} update skipped for {item.title}: {e}; {square_art.message}. Continuing the run.")
            except Timeout:
                logger.error(f"Plex Error: Plex server timed out while updating {square_art.attribute} {square_art.message}")
            except (Failed, RequestException):
                logger.stacktrace()
                logger.error(f"Metadata: {square_art.attribute} failed to update {square_art.message}")

        if self.config.Cache:
            if poster_uploaded:
                self.config.Cache.update_image_map(item.ratingKey, self.image_table_name, "", poster.compare if poster else "")
            if background_uploaded:
                self.config.Cache.update_image_map(item.ratingKey, f"{self.image_table_name}_backgrounds", "", background.compare if background else "")
            if logo_uploaded:
                self.config.Cache.update_image_map(item.ratingKey, f"{self.image_table_name}_logos", "", logo.compare if logo else "")
            if square_art_uploaded:
                self.config.Cache.update_image_map(item.ratingKey, f"{self.image_table_name}_square_arts", "", square_art.compare if square_art else "")

        return poster_uploaded, background_uploaded, logo_uploaded, square_art_uploaded

    def get_id_from_maps(self, key):
        if key in self.movie_rating_key_map:
            return self.movie_rating_key_map[key]
        if key in self.show_rating_key_map:
            return self.show_rating_key_map[key]
        try:
            numeric = int(key)
        except (TypeError, ValueError):
            return None
        if numeric in self.movie_rating_key_map:
            return self.movie_rating_key_map[numeric]
        if numeric in self.show_rating_key_map:
            return self.show_rating_key_map[numeric]

    def _add_to_plex_map(self, key, values):
        key = int(key)
        for value in values:
            value = str(value).lower()
            if value in self.plex_map:
                if key not in self.plex_map[value]:
                    self.plex_map[value].append(key)
            else:
                self.plex_map[value] = [key]

    def map_plex_ids(self, items, builder_level=None):
        for item in items:
            if isinstance(item, tuple):
                key, guid = item
            else:
                key = item.ratingKey
                guid = item.guid
            guid = str(guid).lower()
            if guid.startswith("plex://"):
                self._add_to_plex_map(key, [guid, guid.rsplit("/", 1)[-1]])
        if builder_level:
            self.plex_map_levels.add(str(builder_level).lower())

    def ensure_plex_map(self, builder_level):
        builder_level = str(builder_level).lower()
        if builder_level not in self.plex_map_levels:
            self.map_plex_ids(self.get_all(builder_level=builder_level), builder_level=builder_level)

    @abstractmethod
    def notify(self, text, collection=None, critical=True):
        pass

    def collection_belongs_to_other_libraries(self, collection):
        """Whether ``collection`` holds only other libraries' items, so this library's collection operations leave it alone.

        Only Jellyfin and Emby list every collection on the server in every library (``collection_scope: shared``). Plex and Silo list a library's
        own collections, and Silo's ``delete_collection`` protects the other libraries of a collection attached to several.
        """
        return False

    @abstractmethod
    def notify_delete(self, message):
        pass

    @abstractmethod
    def _upload_image(self, item, image):
        pass

    @abstractmethod
    def upload_poster(self, item, image, url=False):
        pass

    def _image_operation_update(self, item, image, tmdb=None, title=None, poster=True, image_type=None):
        try:
            return self.image_update(item, image, tmdb=tmdb, title=title, poster=poster, image_type=image_type)
        except Failed as error:
            server = self.server
            if server is None or server.type_name not in ("silo", "jellyfin", "emby"):
                raise
            source = tmdb[0] if isinstance(tmdb, tuple) else "Assets" if image is not None else "URL"
            artwork = (image_type or ("poster" if poster else "background")).replace("_", " ").title()
            logger.error(f"{server.type_label} Image Error: {item.title} | {artwork}: {error}")
            return "Reset", source, "Failed"

    def poster_update(self, item, image, tmdb=None, title=None):
        return self._image_operation_update(item, image, tmdb=tmdb, title=title)

    def background_update(self, item, image, tmdb=None, title=None):
        return self._image_operation_update(item, image, tmdb=tmdb, title=title, poster=False)

    def logo_update(self, item, image, tmdb=None, title=None):
        return self._image_operation_update(item, image, tmdb=tmdb, title=title, poster=False, image_type="logo")

    def square_art_update(self, item, image, tmdb=None, title=None):
        return self._image_operation_update(item, image, tmdb=tmdb, title=title, poster=False, image_type="square_art")

    @abstractmethod
    def image_update(self, item, image, tmdb=None, title=None, poster=True, image_type=None):
        pass

    def batch_overlay_removal(self):
        return nullcontext()

    def item_has_overlay(self, item, current_labels=None):
        if current_labels is None:
            current_labels = [label.tag for label in self.item_labels(item)] if self.supports(Capability.GET_ITEM_LABELS) else []
        backup = self.__dict__.get("overlay_backup")
        return "Overlay" in current_labels or bool(backup and any(os.path.isfile(os.path.join(backup, f"{item.ratingKey}.{extension}")) for extension in ("png", "jpg", "webp")))

    def find_and_upload_assets(self, item, current_labels, asset_directory=None, targeted_update=False):
        """Use the shared filesystem uploader and native overlay backup markers."""
        from modules.plex import Plex

        labels = list(current_labels or [])
        backup = self.__dict__.get("overlay_backup")
        if backup and any(os.path.isfile(os.path.join(backup, f"{item.ratingKey}.{extension}")) for extension in ("png", "jpg", "webp")):
            if "Overlay" not in labels:
                labels.append("Overlay")
        return Plex.find_and_upload_assets(cast("Plex", self), item, labels, asset_directory=asset_directory, targeted_update=targeted_update)

    def overlay_cache_key(self, item):
        """Keep Plex keys compatible; isolate native values by acting identity."""
        server = getattr(self, "server", None)
        if server is None or server.type_name == "plex":
            return item.ratingKey
        client = getattr(self, "client", None)
        identity = [
            server.type_name,
            str(getattr(client, "base", server.url)).rstrip("/"),
            hashlib.sha256(str(server.token).encode()).hexdigest(),
            getattr(server, "profile_id", None),
            getattr(client, "user_id", getattr(server, "user_id", None)),
            getattr(self, "library_id", getattr(self, "original_mapping_name", "")),
            str(item.ratingKey),
        ]
        return f"native:{hashlib.sha256(json.dumps(identity).encode()).hexdigest()}"

    def overlay_bitrates(self, item):
        """Return media bitrates in kilobits per second, in source order."""
        return [getattr(media, "bitrate", None) for media in getattr(item, "media", [])]

    def overlay_version_count(self, item):
        media = getattr(item, "media", None)
        return len(media) if media is not None else None

    def overlay_season_title(self, item):
        """Return an episode's season title, or None when it is unknown."""
        return getattr(item, "parentTitle", None)

    def fetch_overlay_value(self, item, variable_name):
        """Reuse provider rating lookup and its cache for non-Plex adapters."""
        from modules.plex import Plex

        if str(variable_name).startswith(("jellyfin_", "emby_")):
            raise Failed(f"Overlay Error: {variable_name} requires the matching Jellyfin or Emby library")
        if str(variable_name).startswith("silo_"):
            raise Failed(f"Overlay Error: {variable_name} requires a Silo library")
        if getattr(item, "type", None) in ("season", "episode"):
            raise Failed("Overlay Error: Provider rating lookup for non-Plex seasons and episodes is not implemented")
        if str(variable_name).startswith("plex"):
            raise Failed(f"Overlay Error: {variable_name} requires Plex provider rating metadata; use a provider rating variable such as imdb_rating")
        return Plex.fetch_overlay_value(cast("Plex", self), item, variable_name)

    def prefetch_mdblist(self, items):
        from modules.plex import Plex

        return Plex.prefetch_mdblist(cast("Plex", self), [item for item in items if getattr(item, "type", None) not in ("season", "episode")])

    def prefetch_imdb(self, items, ratings=False, genres=False):
        from modules.plex import Plex

        return Plex.prefetch_imdb(cast("Plex", self), [item for item in items if getattr(item, "type", None) not in ("season", "episode")], ratings=ratings, genres=genres)

    def _people_poster(self, title, spec, attr):
        """Returns the People Poster for ``spec``; ``None`` to leave the current poster unchanged this run; ``False`` to try the next poster source.

        When the poster can't be generated for any reason except the person having no image, the published poster from the People Images repositories is
        used instead, so a GitHub or rendering problem never downgrades the poster. Its URL is always rebuilt from the spec, because a legacy ``url_poster``
        built from the old ``key_name_first_letter`` can point at a ``#`` folder that doesn't exist.
        """
        generator = getattr(self.config, "PeoplePosters", None)
        if generator is None:
            error = "People Posters are unavailable this run"
        else:
            try:
                image = generator.image(spec)
            except people_posters.Missing as e:
                logger.warning(e)
                return False
            except (Failed, OSError) as e:
                error = str(e)
            else:
                if image is None:
                    logger.info(f"Metadata: {title}'s poster will be generated on a later run")
                return image
        fallback = generator.repo_url(spec) if generator else people_posters.repo_url(spec)
        try:
            self.config.Requests.get_image(fallback, validate_only=True)
        except Failed as e:
            logger.warning(f"{error}; {title}'s published People Poster is unavailable too ({e})")
            return False
        logger.warning(f"{error}; using {title}'s published People Poster {fallback}")
        return ImageData("people_poster", fallback, prefix=f"{title}'s ", image_type="poster")

    def pick_image(self, title, images, prioritize_assets, download_url_assets, item_dir, image_type="poster", image_name=None):
        if image_name is None:
            image_name = image_type
        if images:
            logger.debug(f"{len(images)} {image_type}{'s' if len(images) > 1 else ''} found:")
            for i in images:
                logger.debug(f"Method: {i} {image_type.capitalize()}: {images[i]}")
            if prioritize_assets and "asset_directory" in images:
                return images["asset_directory"]
            for attr in [
                "style_data",
                f"url_{image_type}",
                f"file_{image_type}",
                "people_poster",
                f"tmdb_{image_type}",
                "tmdb_profile",
                "tmdb_list_poster",
                "tvdb_list_poster",
                "ytmusic_list",
                f"tvdb_{image_type}",
                "asset_directory",
                f"pmm_{image_type}",
                "tmdb_person",
                "tmdb_collection_details",
                "tmdb_actor_details",
                "tmdb_crew_details",
                "tmdb_director_details",
                "tmdb_producer_details",
                "tmdb_writer_details",
                "tmdb_movie_details",
                "tmdb_list_details",
                "tvdb_list_details",
                "tvdb_movie_details",
                "tvdb_show_details",
                "tmdb_show_details",
            ]:
                if attr in images:
                    if image_type == "poster" and attr in ["style_data", "url_poster", "people_poster"]:
                        if attr == "people_poster":
                            spec = images[attr]
                        else:
                            spec = people_posters.legacy_spec(images[attr]) if getattr(self.config, "PeoplePosters", None) else None
                        if spec:
                            people_image = self._people_poster(title, spec, attr)
                            if people_image is False:
                                continue
                            if people_image is None:
                                return None
                            if people_image.is_url:
                                images = {**images, attr: people_image.location}
                            elif download_url_assets and item_dir:
                                if "asset_directory" in images:
                                    return images["asset_directory"]
                                asset_path = os.path.join(item_dir, f"{image_name}{os.path.splitext(people_image.location)[1]}")
                                shutil.copyfile(people_image.location, asset_path)
                                return ImageData("asset_directory", asset_path, prefix=f"{title}'s ", image_type=image_type, is_url=False)
                            else:
                                return people_image
                    if attr in ["style_data", f"url_{image_type}", "people_poster"] and download_url_assets and item_dir:
                        if "asset_directory" in images:
                            return images["asset_directory"]
                        else:
                            try:
                                return self.config.Requests.download_image(
                                    title,
                                    images[attr],
                                    item_dir,
                                    session=self.session,
                                    image_type=image_type,
                                    filename=image_name,
                                )
                            except Failed as e:
                                logger.error(e)
                    if attr in ["asset_directory", f"pmm_{image_type}"]:
                        return images[attr]
                    return ImageData(attr, images[attr], image_type=image_type, is_url=attr != f"file_{image_type}")

    @abstractmethod
    def reload(self, item, force=False):
        pass

    @abstractmethod
    def edit_tags(self, attr, obj, add_tags=None, remove_tags=None, sync_tags=None, do_print=True, locked=True, is_locked=None):
        pass

    @abstractmethod
    def item_labels(self, item) -> list: ...

    @abstractmethod
    def find_poster_url(self, item):
        pass

    def overlay_poster_location(self, item):
        """Poster identity stored by overlay tracking; adapters may version it."""
        return item.thumb

    def record_poster_reset(self, item):
        vars(self).setdefault("_reset_posters", set()).add(str(item.ratingKey))
        cache = getattr(self.config, "Cache", None)
        table = getattr(self, "image_table_name", None)
        if cache and table:
            cache.delete_overlay_state(item.ratingKey, f"{table}_overlay_state")

    def check_image_for_overlay(self, image_url, image_path, remove=False):
        temporary = f"{image_path}.refresh"
        try:
            downloaded = self._download_overlay_original(image_url, temporary, remove=remove)
            if remove:
                return None
            if not downloaded:
                raise Failed("Image Error: Replacement poster download returned no image")
            extension = os.path.splitext(downloaded)[1]
            target = f"{image_path}{extension}"
            os.replace(downloaded, target)
            for old_extension in (".png", ".jpg", ".jpeg", ".webp"):
                old_backup = f"{image_path}{old_extension}"
                if old_backup != target and os.path.isfile(old_backup):
                    os.remove(old_backup)
            return target
        finally:
            for extension in ("", ".png", ".jpg", ".jpeg", ".webp"):
                temporary_file = f"{temporary}{extension}"
                if os.path.isfile(temporary_file):
                    os.remove(temporary_file)

    def _download_overlay_original(self, image_url, image_path, remove=False):
        image_path = self.config.Requests.download_image("", image_url, image_path, session=self.session).location
        # Wait for file to be unlocked (up to 10 seconds)
        timeout = 10
        elapsed = 0
        while util.is_locked(image_path) and elapsed < timeout:
            time.sleep(0.1)
            elapsed += 0.1
        try:
            with Image.open(image_path) as image:
                exif_tags = image.getexif()
        except UnidentifiedImageError as e:
            raise Failed(f"Cannot read poster image '{image_path}': unsupported image format or corrupt file. Check the poster source and replace this file with a valid original poster before rerunning overlays.") from e
        if 0x04BC in exif_tags and exif_tags[0x04BC] == "overlay":
            os.remove(image_path)
            raise PosterHasOverlay("This item's poster already has an Overlay. Choose a poster without overlays for it, or set the library attribute 'replace_overlaid_posters' to 'server' or 'tmdb'.")
        if remove:
            os.remove(image_path)
        else:
            return image_path

    @abstractmethod
    def item_posters(self, item, providers=None):
        pass

    def _original_poster_url(self, item, providers=None):
        """Return a poster without overlays for a Jellyfin, Emby or Silo item, or None.

        ``plex`` means the item's own server, as it does for image operations. The item's current poster is never
        returned, because it is usually the one Kometa put overlays on.
        """
        for provider in ["plex", "tmdb"] if providers is None else providers:
            url = None
            try:
                if provider == "plex":
                    url = self._server_image_url(self.get_server_image(item))
                elif provider == "tmdb":
                    url = self._tmdb_poster_url(item)
            except Failed as e:
                logger.trace(e)
            if url and str(url).startswith(("http://", "https://")):
                return url
        return None

    def _server_image_url(self, choice):
        """Return the address a ``get_server_image`` result can be downloaded from."""
        return choice

    def _tmdb_poster_url(self, item):
        if item.type == "movie":
            tmdb_id = item.tmdb_id or self.movie_rating_key_map.get(item.ratingKey)
            return self.config.TMDb.get_movie(tmdb_id).poster_url if tmdb_id else None
        show = item.show() if item.type in ("season", "episode") else item
        tmdb_id = show.tmdb_id
        if not tmdb_id:
            tvdb_id = show.tvdb_id or self.show_rating_key_map.get(show.ratingKey)
            tmdb_id = self.config.Convert.tvdb_to_tmdb(tvdb_id) if tvdb_id else None
        if not tmdb_id:
            return None
        if item.type == "season":
            return self.config.TMDb.get_season(tmdb_id, item.seasonNumber).poster_url
        if item.type == "episode":
            return self.get_tmdb_episode(item, tmdb_id).still_url
        return self.config.TMDb.get_show(tmdb_id).poster_url

    def get_tmdb_episode(self, item, show_tmdb_id):
        return self.config.TMDb.get_episode(show_tmdb_id, item.seasonNumber, item.episodeNumber)

    def get_server_image(self, item, image_type="poster"):
        return None

    @abstractmethod
    def get_all(self, builder_level=None, load=False, ignore_schedule_scope=False, target_keys=None) -> list: ...

    @abstractmethod
    def get_items_added_since(self, builder_level, cutoff) -> list: ...

    @abstractmethod
    def cached_item_subitems(self, item, method_name) -> list: ...

    @abstractmethod
    def get_ids(self, item) -> tuple: ...

    def add_additions(self, collection, items, is_movie):
        self._add_to_file("Added", collection, items, is_movie)

    def add_missing(self, collection, items, is_movie, is_music=False):
        self._add_to_file("Missing", collection, items, is_movie, is_music=is_music)

    def add_removed(self, collection, items, is_movie):
        self._add_to_file("Removed", collection, items, is_movie)

    def add_filtered(self, collection, items, is_movie):
        self._add_to_file("Filtered", collection, items, is_movie)

    def _add_to_file(self, file_type, collection, items, is_movie, is_music=False):
        if collection not in self.report_data:
            self.report_data[collection] = {}
        parts = isinstance(items[0], str)
        if parts:
            other = f"Parts {file_type}"
            section = other
        elif is_music:
            music_level = {True: "Artists", "artist": "Artists", "album": "Albums", "track": "Tracks"}.get(is_music, "Artists")
            other = f"{music_level} {file_type}"
            section = f"{other} (MusicBrainz IDs)"
        elif is_movie:
            other = f"Movies {file_type}"
            section = f"{other} (TMDb IDs)"
        else:
            other = f"Shows {file_type}"
            section = f"{other} (TVDb IDs)"
        if section not in self.report_data[collection]:
            self.report_data[collection][section] = [] if parts else {}
        if parts:
            self.report_data[collection][section].extend(items)
        else:
            for title, item_id in items:
                if item_id:
                    self.report_data[collection][section][str(item_id) if is_music else int(item_id)] = title
                else:
                    if other not in self.report_data[collection]:
                        self.report_data[collection][other] = []
                    self.report_data[collection][other].append(title)

        yaml = self.config.Requests.file_yaml(self.report_path, start_empty=True)
        yaml.data = self.report_data
        yaml.save()

    def cache_items(self, target_keys=None):
        logger.info("")
        logger.separator(f"Caching {self.name} Library Items", space=False, border=False)
        logger.info("")
        items = self.get_cached_items(target_keys=target_keys)
        for item in items:
            self.cached_items[item.ratingKey] = (item, False)
        return items

    def get_cached_items(self, target_keys=None):
        """Return the unscoped top-level item snapshot cached for this run."""
        return self.get_all(ignore_schedule_scope=True, target_keys=target_keys)

    def _schedule_item_keys(self, items):
        """Return the top-level Plex rating keys selected by today's schedule mode."""
        if self.schedule_mode == "full":
            return {item.ratingKey for item in items}
        if self.schedule_mode.startswith("items(") and self.schedule_mode.endswith(")"):
            identifiers = set()
            for value in self.schedule_mode[6:-1].split("|"):
                id_type, separator, item_id = value.strip().lower().partition(":")
                if not separator or not ((id_type in {"tmdb", "tvdb", "plex"} and re.fullmatch(r"[0-9]+", item_id) and int(item_id) > 0) or (id_type == "imdb" and re.fullmatch(r"tt[0-9]+", item_id))):
                    raise Failed(f"Config Error: schedule mode {self.schedule_mode} invalid; expected items(tmdb:<id>|tvdb:<id>|imdb:<id>|plex:<ratingKey>)")
                identifiers.add((id_type, item_id if id_type == "imdb" else str(int(item_id))))
            if getattr(self, "is_show", False):
                for id_type, item_id in list(identifiers):
                    if id_type == "tmdb":
                        tvdb_id = self.config.Convert.tmdb_to_tvdb(int(item_id))
                        if tvdb_id:
                            identifiers.add(("tvdb", str(tvdb_id)))
            server_type = getattr(getattr(self, "server", None), "type_name", "plex")
            selected = set()
            for item in items:
                if ("plex", str(item.ratingKey)) in identifiers:
                    selected.add(item.ratingKey)
                    continue
                if getattr(self, "is_music", False) or all(id_type == "plex" for id_type, _ in identifiers):
                    continue
                # Resolve IDs before the scoped library mapping is built, including
                # legacy Plex agents and runs with the persistent cache disabled.
                if server_type == "plex":
                    media_type, main_ids, imdb_ids = self.config.Convert.get_id(item, self)
                    provider = "tmdb" if media_type == "movie" else "tvdb"
                    item_ids = {(provider, str(item_id)) for item_id in main_ids or []}
                    item_ids.update(("imdb", str(item_id).lower()) for item_id in imdb_ids or [])
                else:
                    # Jellyfin, Emby and Silo items carry their own provider IDs; Convert only understands Plex agents.
                    tmdb_id, tvdb_id, imdb_id = self.get_ids(item)
                    item_ids = {("tmdb", str(tmdb_id)), ("imdb", str(imdb_id).lower())}
                    if getattr(self, "is_show", False):
                        item_ids.add(("tvdb", str(tvdb_id)))
                if identifiers.intersection(item_ids):
                    selected.add(item.ratingKey)
            return selected
        if self.schedule_mode == "diff":
            if not getattr(self, "is_show", False):
                return {item.ratingKey for item in items if item.ratingKey not in self.scheduled_cached_keys}
            server_type = getattr(getattr(self, "server", None), "type_name", "plex")
            changed_shows = set()
            cached_updates = self.config.Cache.query_xml_updated_at(self.xml_library_id) if self.xml_library_id else {}
            for index, show in enumerate(items, 1):
                logger.ghost(f"Loading Seasons: {index}/{len(items)} {show.title}")
                for season in self.cached_item_subitems(show, "seasons"):
                    season_key = str(season.ratingKey)
                    updated_at = str(getattr(season, "updatedAt", ""))
                    parent_key = str(show.ratingKey)
                    self.xml_updates.append((parent_key, season_key, updated_at))
                    if cached_updates.get((parent_key, season_key)) != updated_at:
                        changed_shows.add(cached_item_key(show.ratingKey, server_type))
            return changed_shows
        if self.schedule_mode.lower().startswith("added(") and self.schedule_mode.endswith(")"):
            try:
                duration = parse_added_duration(self.schedule_mode)
            except ValueError as error:
                raise Failed(f"Config Error: schedule mode {self.schedule_mode} invalid; {error}") from error
            try:
                cutoff = datetime.now(timezone.utc) - duration
            except OverflowError as error:
                raise Failed(f"Config Error: schedule mode {self.schedule_mode} invalid; added duration is too large") from error
            scheduled_keys = {item.ratingKey for item in items if getattr(item, "addedAt", None) and (item.addedAt.replace(tzinfo=timezone.utc) if item.addedAt.tzinfo is None else item.addedAt.astimezone(timezone.utc)) >= cutoff}
            if getattr(self, "is_show", False):
                server_type = getattr(getattr(self, "server", None), "type_name", "plex")
                for episode in self.get_items_added_since("episode", cutoff):
                    if getattr(episode, "grandparentRatingKey", None) is not None:
                        scheduled_keys.add(cached_item_key(episode.grandparentRatingKey, server_type))
            return scheduled_keys
        index_match = re.fullmatch(r"index\(([a-z])(?:-([a-z])(#)?)?\)", self.schedule_mode)
        if index_match:
            start, end, include_non_alphabetical = index_match.groups()
            end = end or start
            if start > end:
                raise Failed(f"Config Error: schedule mode {self.schedule_mode} invalid; index range must be ascending")

            def index_initial(item):
                title = str(getattr(item, "titleSort", None) or getattr(item, "title", "")).lstrip()
                return title[:1].lower()

            return {item.ratingKey for item in items if (start <= index_initial(item) <= end or (include_non_alphabetical and not re.match(r"[a-z]", index_initial(item), re.IGNORECASE)))}
        raise Failed(f"Config Error: schedule mode {self.schedule_mode} invalid; expected full, diff, added(<positive integer>[m|h|d]), index(<range>), or items(<ids>)")

    def diff_target_keys(self, items):
        """Return the rating keys a scoped run's overlays can be limited to, or None to gather library-wide.

        Shows expand to their seasons and episodes, because season- and episode-level
        overlay searches match those keys rather than the show's.
        """
        if self.schedule_mode == "full" or getattr(self, "is_music", False) or self.remove_overlays:
            return None
        # Jellyfin, Emby and Silo ignore the overlay level when given target keys, so only diff runs use them there.
        if self.schedule_mode != "diff" and getattr(getattr(self, "server", None), "type_name", "plex") != "plex":
            return None
        keys = set()
        for item in items:
            keys.add(item.ratingKey)
            if getattr(self, "is_show", False):
                for method_name in ("seasons", "episodes"):
                    keys.update(subitem.ratingKey for subitem in self.cached_item_subitems(item, method_name))
            if len(keys) > DIFF_TARGET_KEY_LIMIT:
                return None
        return keys

    @property
    def has_schedule_scope(self):
        return self.schedule_mode != "full"

    def is_scheduled_item(self, item):
        """Return whether an item belongs to the scheduled top-level library scope."""
        return any(key in self.scheduled_item_keys for key in (getattr(item, "ratingKey", None), getattr(item, "parentRatingKey", None), getattr(item, "grandparentRatingKey", None)))

    def remember_unscheduled_items(self, items):
        """Remember which children in search results are out of scope, so builders can drop them without loading them."""
        if not getattr(self, "has_schedule_scope", False):
            return
        for item in items:
            # Not read with getattr, because PlexAPI reloads an item from the server when a key is missing. Episodes keep the key of their season in _parentRatingKey.
            parent_keys = [value for name, value in vars(item).items() if name in ("grandparentRatingKey", "parentRatingKey", "_parentRatingKey")]
            if not parent_keys or None in parent_keys or not self.scheduled_item_keys.isdisjoint([item.ratingKey, *parent_keys]):
                # In scope, or only the loaded item can tell. This also corrects what an earlier list said.
                self.unscheduled_item_keys.discard(item.ratingKey)
            else:
                self.unscheduled_item_keys.add(item.ratingKey)

    def refresh_item_cache_and_mappings(self):
        """Reload library items and rebuild every rating-key-based lookup.

        Plex can replace a metadata rating key when a duplicate item is split. Any
        objects and provider-ID mappings collected before the split therefore point
        at metadata endpoints that no longer exist and must be discarded together.
        """
        self.movie_map = {}
        self.show_map = {}
        self.imdb_map = {}
        self.anidb_map = {}
        self.reverse_anidb = {}
        self.mal_map = {}
        self.reverse_mal = {}
        self.movie_rating_key_map = {}
        self.show_rating_key_map = {}
        self.imdb_rating_key_map = {}
        self.plex_map = {}
        self.plex_map_levels = set()
        self.cached_items = {}
        self.unscheduled_item_keys = set()
        self.filter_attr_cache = {}

        items = self.get_all(load=True, ignore_schedule_scope=True)
        for item in items:
            self.cached_items[item.ratingKey] = (item, False)
        if not getattr(self, "is_music", False):
            self.map_guids(items)
        return [item for item in items if item.ratingKey in self.scheduled_item_keys] if self.has_schedule_scope else items

    def map_guids(self, items):
        for i, item in enumerate(items, 1):
            if isinstance(item, tuple):
                logger.ghost(f"Processing: {i}/{len(items)}")
                key, guid = item
            else:
                logger.ghost(f"Processing: {i}/{len(items)} {item.title}")
                key = item.ratingKey
                guid = item.guid
            self.map_plex_ids([(key, guid)])
            if key not in self.movie_rating_key_map and key not in self.show_rating_key_map:
                if isinstance(item, tuple):
                    item_type, check_id = self.config.Convert.scan_guid(guid)
                    id_type, main_id, imdb_id, _ = self.config.Convert.ids_from_cache(key, guid, item_type, check_id, self)
                else:
                    id_type, main_id, imdb_id = self.config.Convert.get_id(item, self)
                if main_id:
                    if id_type == "movie":
                        if len(main_id) > 1:
                            for _id in main_id:
                                try:
                                    self.config.TMDb.get_movie(_id)
                                    self.movie_rating_key_map[key] = _id
                                    break
                                except Failed:
                                    pass
                        else:
                            self.movie_rating_key_map[key] = main_id[0]
                        util.add_dict_list(main_id, key, self.movie_map)
                    elif id_type == "show":
                        if len(main_id) > 1:
                            for _id in main_id:
                                try:
                                    self.config.Convert.tvdb_to_tmdb(_id, fail=True)
                                    self.show_rating_key_map[key] = _id
                                    break
                                except Failed:
                                    pass
                        else:
                            self.show_rating_key_map[key] = main_id[0]
                        util.add_dict_list(main_id, key, self.show_map)
                if imdb_id:
                    self.imdb_rating_key_map[key] = imdb_id[0]
                    util.add_dict_list(imdb_id, key, self.imdb_map)
        self.reverse_anidb = {}
        for k, v in self.anidb_map.items():
            self.reverse_anidb[v] = k
        self.reverse_mal = {}
        for k, v in self.mal_map.items():
            self.reverse_mal[v] = k
        self.plex_map_levels.update({self.type, self.type.lower()})
        logger.info("")
        logger.info(f"Processed {len(items)} {self.type}s")
        self.cache_imdb_ratings()
        self.cache_imdb_genres()

    def cache_imdb_ratings(self):
        """Batch-fill the local IMDb rating cache with this library's ids.

        Called when the library finishes loading so later IMDb direct rating lookups
        read the cache. Ids outside this pass are collected by the later pass and
        sent together.
        """
        imdb = getattr(getattr(self, "config", None), "IMDb", None)
        if imdb is None or not self.imdb_map:
            return
        imdb_ids = [imdb_id for imdb_id in self.imdb_map if imdb_id]
        if not imdb_ids:
            return
        try:
            imdb.cache_library_ratings(imdb_ids)
        except Exception as error:
            logger.error(f"IMDb Error: Failed to cache ratings for {self.name}: {error}")

    def cache_imdb_genres(self):
        """Batch-fill the local IMDb genre cache with this library's ids.

        Called when the library finishes loading so later IMDb genre lookups
        read the cache. Ids outside this pass are collected by the later pass and
        sent together.
        """
        imdb = getattr(getattr(self, "config", None), "IMDb", None)
        if imdb is None or not self.imdb_map:
            return
        imdb_ids = [imdb_id for imdb_id in self.imdb_map if imdb_id]
        if not imdb_ids:
            return
        try:
            imdb.cache_library_genres(imdb_ids)
        except Exception as error:
            logger.error(f"IMDb Error: Failed to cache genres for {self.name}: {error}")
