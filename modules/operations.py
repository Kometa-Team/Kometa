import copy
import math
import os
import random
import re
from collections import Counter
from contextlib import contextmanager, nullcontext
from datetime import datetime, timezone

from plexapi.exceptions import NotFound
from plexapi.video import Episode, Movie, Season, Show

from modules import anidb, plex, timings, tvdb, util
from modules.asset_audit import run_unused_assets_report
from modules.media_server import Capability
from modules.native_metadata import apply_edit, backup_metadata, browser_content_rating, current_value, is_native
from modules.rating_operations import BROWSER_RATING_FIELDS, SILO_OPERATIONS, browser_rating_value, update_silo_ratings
from modules.request import urlparse
from modules.util import CollectionNotFound, DatasetUnavailable, Failed, LimitReached, ServiceError

logger = util.logger

meta_operations = [
    "mass_audience_rating_update",
    "mass_user_rating_update",
    "mass_critic_rating_update",
    "mass_episode_audience_rating_update",
    "mass_episode_user_rating_update",
    "mass_episode_critic_rating_update",
    "mass_genre_update",
    "mass_content_rating_update",
    "mass_originally_available_update",
    "mass_added_at_update",
    "mass_original_title_update",
    "mass_poster_update",
    "mass_background_update",
    "mass_studio_update",
]
name_display = {"audienceRating": "Audience Rating", "rating": "Critic Rating", "userRating": "User Rating", "originallyAvailableAt": "Originally Available Date", "addedAt": "Added At Date", "contentRating": "Content Rating"}
tmdb_release_types = {
    "tmdb_premiere": 1,
    "tmdb_theatricallimited": 2,
    "tmdb_theatrical": 3,
    "tmdb_digital": 4,
    "tmdb_physical": 5,
    "tmdb_tv": 6,
}

meta_operations.extend(SILO_OPERATIONS.values())

# Library operations do not inspect these potentially large show-level elements. Excluding
# them keeps Plex from serializing an aggregated cast/crew/media payload before operations
# such as show and season poster updates. Limited reloads are not cached as full objects.
SHOW_OPERATION_RELOAD_EXCLUDE_ELEMENTS = "Media,Role,Director,Writer,Producer,Similar,Style,Mood,Format"


def _item_batches(items_iterable, batch_size):
    for batch_num in range(0, math.ceil(len(items_iterable) / batch_size)):
        yield items_iterable[batch_num * batch_size : (batch_num + 1) * batch_size]


def _format_plex_rating(value, source, rating_name):
    if not util.is_valid_rating(value):
        logger.warning(f"{source} {rating_name} value {value} is invalid for Plex; expected a finite number from 0 to 10; skipping")
        raise Failed
    rating = float(value)
    return f"{rating:.1f}"


def _random_rating(current):
    rating = random.randint(0, 100) / 10  # nosec B311
    while rating == current:
        rating = random.randint(0, 100) / 10  # nosec B311
    return rating


def _scale_provider_rating(value, source, rating_name, maximum, factor):
    if util.is_missing_rating(value):
        return None
    if not util.is_valid_rating(value, maximum=maximum):
        logger.warning(f"{source} {rating_name} value {value} is invalid for the provider's 0 to {maximum} scale; expected a finite number; skipping")
        raise Failed
    return float(value) * factor


def _image_operation_summary_rows(counts):
    rows = {}
    for (operation, source, image_type, level, status), count in counts.items():
        key = operation, source, image_type, level
        if key not in rows:
            rows[key] = {result: 0 for result in ("Updated", "Skipped", "Missing", "Failed")}
        rows[key][status] += count
    return [(*key, *(results[result] for result in ("Updated", "Skipped", "Missing", "Failed"))) for key, results in sorted(rows.items())]


def _apply_collection_name_vars(value, variables, key_name=None, limit=None):
    if value is None:
        return None
    output = str(value)
    if "<<library_type>>" in output:
        output = output.replace("<<library_type>>", "<<library_translation>>")
    if "<<library_typeU>>" in output:
        output = output.replace("<<library_typeU>>", "<<library_translationU>>")
    for variable, variable_value in variables.items():
        output = output.replace(f"<<{variable}>>", str(variable_value))
        output = output.replace(f"<<{variable}U>>", str(variable_value).capitalize())
    if key_name is not None:
        output = output.replace("<<key_name>>", str(key_name))
    if limit is not None:
        output = output.replace("<<limit>>", str(limit))
    return output


def _configured_collection_name_aliases(config, library, metadata_file, mapping_name, collection_data, include_name_mapping=False):
    """Resolve names which may identify one configured collection in Plex; ``include_name_mapping`` adds the asset folder name."""
    aliases = {str(mapping_name)}
    if not isinstance(collection_data, dict):
        return aliases

    data = copy.deepcopy(collection_data)
    methods = {method.lower(): method for method in data}
    if "collection_name" in methods and data[methods["collection_name"]]:
        data["name"] = data[methods["collection_name"]]
        methods["name"] = "name"

    if "template" in methods:
        variables = data[methods["variables"]] if "variables" in methods and isinstance(data[methods["variables"]], dict) else {}
        explicit_name = data[methods["name"]] if "name" in methods else None
        expanded = metadata_file.apply_template(explicit_name, mapping_name, data, data[methods["template"]], variables)
        for attribute, value in expanded.items():
            if attribute.lower() not in methods:
                data[attribute] = value
                methods[attribute.lower()] = attribute

    if include_name_mapping and "name_mapping" in methods and data[methods["name_mapping"]]:
        aliases.add(str(data[methods["name_mapping"]]))

    language = metadata_file.language
    if "language" in methods and data[methods["language"]]:
        requested_language = str(data[methods["language"]]).lower()
        if requested_language in config.GitHub.translation_keys:
            language = requested_language

    explicit_name = str(data[methods["name"]]) if "name" in methods and data[methods["name"]] else None
    translation_key = str(data[methods["translation_key"]]) if "translation_key" in methods and data[methods["translation_key"]] else None
    key_name = str(data[methods["key_name"]]) if "key_name" in methods and data[methods["key_name"]] else None
    limit = data[methods["limit"]] if "limit" in methods and data[methods["limit"]] is not None else None
    translation_prefix = str(data[methods["translation_prefix"]]) if "translation_prefix" in methods and data[methods["translation_prefix"]] else ""

    if not any([explicit_name, translation_key]):
        return aliases

    english = config.GitHub.translation_yaml("en")
    translations = config.GitHub.translation_yaml(language)
    library_type = library.type.lower()
    english_variables = {key: value[library_type] for key, value in english.get("variables", {}).items() if library_type in value and value[library_type]}
    translated_variables = {key: value[library_type] for key, value in translations.get("variables", {}).items() if library_type in value and value[library_type]}
    for key, value in english_variables.items():
        translated_variables.setdefault(key, value)

    english_key_name = key_name
    translated_key_name = key_name
    if key_name and language != "en":
        key_name_key = next((key for key, value in english.get("key_names", {}).items() if value == key_name), None)
        if key_name_key:
            translated_key_name = translations.get("key_names", {}).get(key_name_key, key_name)

    english_name = None
    translated_name = None
    if translation_key and translation_key in english.get("collections", {}):
        english_name = english["collections"][translation_key].get("name")
        translated_name = translations.get("collections", {}).get(translation_key, {}).get("name")
        if english_name:
            english_name = f"{translation_prefix}{english_name}"
        if translated_name:
            translated_name = f"{translation_prefix}{translated_name}"

    for resolved_name in [
        _apply_collection_name_vars(explicit_name, translated_variables, translated_key_name, limit),
        _apply_collection_name_vars(english_name, english_variables, english_key_name, limit),
        _apply_collection_name_vars(translated_name, translated_variables, translated_key_name, limit),
    ]:
        if resolved_name:
            aliases.add(resolved_name)
    return aliases


class Operations:
    def __init__(self, config, library):
        self.config = config
        self.library = library

    def _configured_collection_names(self, for_assets=False):
        """Names configured collections may use; ``for_assets`` adds ``name_mapping`` and raises instead of skipping unresolvable names."""
        configured_names = set(self.library.collection_names)
        for metadata_file in self.library.configured_collection_metadata_files:
            for mapping_name, collection_data in (metadata_file.collections or {}).items():
                try:
                    configured_names.update(_configured_collection_name_aliases(self.config, self.library, metadata_file, mapping_name, collection_data, include_name_mapping=for_assets))
                except Exception as e:
                    if for_assets:
                        raise Failed(f"could not resolve the names of collection {mapping_name}: {e}") from e
                    logger.debug(f"Configured name resolution failed for {mapping_name}: {e}")
        return configured_names

    def _uses_mdblist(self):
        sources = [
            self.library.mass_audience_rating_update,
            self.library.mass_critic_rating_update,
            self.library.mass_user_rating_update,
            self.library.mass_content_rating_update,
            self.library.mass_originally_available_update,
            self.library.mass_added_at_update,
        ]
        native = getattr(self.library, "silo_rating_updates", None)
        if isinstance(native, dict):
            sources.extend(native.values())
        return any(str(option).startswith("mdb") for source in sources if source for option in util.get_list(source, split=False, return_none=False))

    def _prefetch_mdblist(self, items):
        if not self._uses_mdblist() or self.config.MDBList.limit is not False:
            return
        self.library.prefetch_mdblist(items)

    @staticmethod
    def _includes_imdb_option(value):
        if isinstance(value, (list, tuple, set)):
            return any(item == "imdb" for item in value)
        return value == "imdb"

    def _prefetch_imdb(self, items):
        """Collect IMDb ids for this operations pass and load them in one batch.

        Mass rating and genre updates run after the library preload, and can include
        ids that preload did not see. ``get_rating`` / ``get_genres`` will not POST
        for those misses.
        """
        rating_sources = (self.library.mass_audience_rating_update, self.library.mass_critic_rating_update, self.library.mass_user_rating_update)
        ratings = any(self._includes_imdb_option(source) for source in rating_sources)
        genres = self._includes_imdb_option(self.library.mass_genre_update)
        if ratings or genres:
            self.library.prefetch_imdb(items, ratings=ratings, genres=genres)

    def _sync_serializd_watched(self, item, tmdb_id):
        watched_by_season = {}
        for episode in self.library.cached_item_subitems(item, "episodes"):
            if getattr(episode, "isWatched", False) or (getattr(episode, "viewCount", 0) or 0) > 0:
                watched_by_season.setdefault(episode.seasonNumber, set()).add(episode.episodeNumber)

        updated = False
        if watched_by_season:
            show_tmdb_id = tmdb_id()
            for season_number, episode_numbers in sorted(watched_by_season.items()):
                already_synced = set(self.config.Cache.query_serializd_watched(self.config.Serializd.cache_key, show_tmdb_id, season_number)) if self.config.Cache else set()
                pending = sorted(episode_numbers - already_synced)
                if pending and self.config.Serializd.log_watched_episodes(show_tmdb_id, season_number, pending):
                    updated = True
                    if self.config.Cache:
                        self.config.Cache.update_serializd_watched(self.config.Serializd.cache_key, show_tmdb_id, season_number, pending)
        logger.info(f"Serializd Watched | {'Synced' if updated else 'No Updates'}")

    def _collection_title_configured(self, title, names):
        """Return whether ``title`` matches a configured collection name, ignoring letter case.

        The configured names are casefolded once for each ``names`` object, then reused.
        """
        if not isinstance(title, str):
            return False
        cached = getattr(self, "_casefolded_configured_names", None)
        if cached is None or cached[0] is not names:
            folded_names = {name.casefold() for name in names if isinstance(name, str)}
            self._casefolded_configured_names = (names, folded_names)
        else:
            folded_names = cached[1]
        return title.casefold() in folded_names

    def _should_be_deleted(self, col_in, labels_in, configured_in, managed_in, less_in, configured_names=None):
        # Return True if the collection matches the delete_collections criteria.
        if all((x is None for x in [configured_in, managed_in, less_in])):
            return False

        less_check = True
        if less_in is not None and less_in != "all":
            col_count = col_in.childCount if col_in.childCount is not None else 0
            less_check = col_count < less_in
            logger.trace(f"{col_in.title} - collection size: {col_count} < less: {less_in}, DELETE: {less_check}")

        managed_check = True
        if managed_in is not None:
            is_managed = "PMM" in labels_in or "Kometa" in labels_in
            managed_check = managed_in == is_managed
            logger.trace(f"{col_in.title} - collection managed: {is_managed} vs managed: {managed_in}, DELETE: {managed_check}")

        configured_check = True
        if configured_in is not None:
            names = configured_names if configured_names is not None else self.library.collection_names
            is_configured = (col_in.title in names) if configured_in else self._collection_title_configured(col_in.title, names)
            configured_check = configured_in == is_configured
            logger.trace(f"{col_in.title} - collection configured: {is_configured} vs configured: {configured_in}, DELETE: {configured_check}")

        return all((less_check, managed_check, configured_check))

    def _library_basics_ids(self):
        ids = set()
        library = getattr(self, "library", None)
        if library is None:
            return ids
        imdb_map = getattr(library, "imdb_map", None)
        if isinstance(imdb_map, dict):
            ids.update(imdb_id for imdb_id in imdb_map if imdb_id)
        rating_map = getattr(library, "imdb_rating_key_map", None)
        if isinstance(rating_map, dict):
            ids.update(imdb_id for imdb_id in rating_map.values() if imdb_id)
        return ids

    def _basics_imdb(self):
        config = getattr(self, "config", None)
        imdb = getattr(config, "IMDb", None) if config is not None else None
        if imdb is None:
            return None
        genres = getattr(imdb, "_genres", None)
        if genres is not None and not isinstance(genres, dict):
            return None
        return imdb

    @contextmanager
    def _imdb_basics_scope(self):
        imdb = self._basics_imdb()
        if imdb is None:
            yield
            return
        previous_ids = getattr(imdb, "_basics_ids", None)
        imdb._basics_ids = self._library_basics_ids()
        try:
            yield
        finally:
            imdb._genres = None
            imdb._basics_ids = previous_ids

    @timings.timed("operations")
    def run_operations(self, target_keys=None):
        with self._imdb_basics_scope():
            return self._run_operations(target_keys)

    def _run_operations(self, target_keys=None):
        operation_start = datetime.now()
        logger.info("")
        logger.separator(f"{self.library.name} Library Operations")
        logger.info("")
        logger.info(f"Assets For All: {self.library.assets_for_all}")
        logger.info(f"Delete Collections: {self.library.delete_collections}")
        logger.info(f"Show Unmanaged Collections: {self.library.show_unmanaged}")
        logger.info(f"Show Unconfigured Collections: {self.library.show_unconfigured}")
        logger.info(f"Mass Genre Update: {self.library.mass_genre_update}")
        logger.info(f"Mass Audience Rating Update: {self.library.mass_audience_rating_update}")
        logger.info(f"Mass Critic Rating Update: {self.library.mass_critic_rating_update}")
        native_ratings = getattr(self.library, "silo_rating_updates", None)
        user_rating = native_ratings.get("silo_user", self.library.mass_user_rating_update) if isinstance(native_ratings, dict) else self.library.mass_user_rating_update
        logger.info(f"Mass User Rating Update: {user_rating}")
        if isinstance(native_ratings, dict) and native_ratings:
            for target, name in (("silo_imdb", "IMDb"), ("silo_tmdb", "TMDb"), ("silo_tomatoes", "Rotten Tomatoes Critic"), ("silo_tomatoesaudience", "Rotten Tomatoes Audience")):
                logger.info(f"Mass {name} Rating Update: {native_ratings.get(target)}")
        logger.info(f"Mass Episode Audience Rating Update: {self.library.mass_episode_audience_rating_update}")
        logger.info(f"Mass Episode Critic Rating Update: {self.library.mass_episode_critic_rating_update}")
        logger.info(f"Mass Episode User Rating Update: {self.library.mass_episode_user_rating_update}")
        logger.info(f"Mass Content Rating Update: {self.library.mass_content_rating_update}")
        logger.info(f"Mass Original Title Update: {self.library.mass_original_title_update}")
        logger.info(f"Mass Studio Update: {self.library.mass_studio_update}")
        logger.info(f"Mass Originally Available Update: {self.library.mass_originally_available_update}")
        logger.info(f"Mass Added At Update: {self.library.mass_added_at_update}")
        logger.info(f"Mass IMDb Parental Labels: {self.library.mass_imdb_parental_labels}")
        logger.info(f"Mass Poster Update: {self.library.mass_poster_update}")
        logger.info(f"Mass Background Update: {self.library.mass_background_update}")
        logger.info(f"Mass Logo Update: {self.library.mass_logo_update}")
        logger.info(f"Mass Square Art Update: {self.library.mass_square_art_update}")
        logger.info(f"Mass Collection Mode Update: {self.library.mass_collection_mode}")
        logger.info(f"Split Duplicates: {self.library.split_duplicates}")
        logger.info(f"Sync Watchlist to Serializd: {self.library.sync_watchlist_to_serializd}")
        logger.info(f"Radarr Add All Existing: {self.library.radarr_add_all_existing}")
        logger.info(f"Radarr Remove by Tag: {self.library.radarr_remove_by_tag}")
        logger.info(f"Sonarr Add All Existing: {self.library.sonarr_add_all_existing}")
        logger.info(f"Sonarr Remove by Tag: {self.library.sonarr_remove_by_tag}")
        logger.info(f"Lidarr Add All Existing: {self.library.lidarr_add_all_existing}")
        logger.info(f"Lidarr Remove by Tag: {self.library.lidarr_remove_by_tag}")
        logger.info(f"Update Blank Track Titles: {self.library.update_blank_track_titles}")
        logger.info(f"Update Remove Title Parentheses: {self.library.remove_title_parentheses}")
        logger.info(f"Genre Mapper: {self.library.genre_mapper}")
        logger.info(f"Content Rating Mapper: {self.library.content_rating_mapper}")
        logger.info(f"Metadata Backup: {self.library.metadata_backup}")
        logger.info(f"Unused Assets Report: {self.library.unused_assets_report}")
        logger.info(f"Ignore Labels: {self.library.ignore_labels}")
        logger.info(f"Respect Ignore IDs: {self.library.respect_ignore_ids}")
        logger.info(f"Item Operation: {self.library.items_library_operation}")
        logger.info(f"Plex Bulk Edit Batch Size: {self.library.plex_bulk_edit_batch_size}")
        logger.info("")

        # Populated before the delete loop; closure captures by reference.
        configured_names = None

        def should_be_deleted(col_in, labels_in, configured_in, managed_in, less_in):
            return self._should_be_deleted(col_in, labels_in, configured_in, managed_in, less_in, configured_names=configured_names)

        native = is_native(self.library)
        operation_items = {}
        refreshed_items = None
        if self.library.split_duplicates:
            duplicate_items = self.library.search(**{"duplicate": True})
            split_count = 0
            for item in duplicate_items:
                try:
                    if item.split() is False:
                        continue
                    split_count += 1
                    logger.info(f"{item.title[:25]:<25} | Splitting")
                except Failed as error:
                    logger.error(f"{item.title} | Splitting failed: {error}")
            if split_count:
                refreshed_items = self.library.refresh_item_cache_and_mappings()

        if self.library.update_blank_track_titles:
            tracks = self.library.get_all(builder_level="track")
            num_edited = 0
            for i, track in enumerate(tracks, 1):
                logger.ghost(f"Processing Track: {i}/{len(tracks)} {track.title}")
                if not track.title and track.titleSort:
                    track.editTitle(track.titleSort)
                    num_edited += 1
                    logger.info(f"Track: {track.titleSort} was updated with sort title")
            logger.info(f"{len(tracks)} Tracks Processed; {num_edited} Blank Track Titles Updated")

        if self.library.items_library_operation:
            if self.library.assets_for_all and not self.library.asset_directory:
                logger.error("Asset Error: No Asset Directory for Assets For All")

            items = refreshed_items if refreshed_items is not None else self.library.get_all(target_keys=target_keys)
            total_items = len(items)
            self._prefetch_mdblist(items)
            self._prefetch_imdb(items)

            radarr_adds = []
            sonarr_adds = []
            lidarr_adds = []
            label_edits = {"add": {}, "remove": {}}
            rating_edits = {"audienceRating": {}, "rating": {}, "userRating": {}}
            genre_edits = {"add": {}, "remove": {}}
            native_clear_edits = {}
            native_episode_clear_edits = {}
            content_edits = {}
            studio_edits = {}
            original_title_edits = {}
            title_edits = {}
            date_edits = {"originallyAvailableAt": {}, "addedAt": {}}
            remove_edits = {}
            reset_edits = {}
            lock_edits = {}
            unlock_edits = {}
            combinable_edits = {}  # per-item {ratingKey: {"fields": {attr: value}, "genre": (add, remove)}} for flush_combined_edits()
            ep_rating_edits = {"audienceRating": {}, "rating": {}, "userRating": {}}
            ep_remove_edits = {}
            ep_reset_edits = {}
            ep_lock_edits = {}
            ep_unlock_edits = {}
            image_operation_counts = Counter()

            def record_image_operation(result, image_type, level):
                if result:
                    operation, source, status = result
                    source = {"tmdb": "TMDb", "tvdb": "TVDb", "plex": "Plex", "server": "Server", "assets": "Assets", "ytmusic": "YouTube Music"}.get(str(source).lower(), str(source))
                    image_operation_counts[(operation, source, image_type, level, status)] += 1

            # Pre-warms reload data for the whole library in batched requests instead of one per item - see plex.py's bulk_reload().
            self.library.bulk_reload(items)
            for i, item in enumerate(items, 1):
                logger.info("")
                logger.info(f"({i}/{total_items}) {item.title}")
                try:
                    reload_options = {"exclude_elements": SHOW_OPERATION_RELOAD_EXCLUDE_ELEMENTS} if self.library.is_show else {}
                    item = self.library.reload(item, **reload_options)
                except Failed as e:
                    logger.error(e)
                    continue

                operation_items[item.ratingKey] = item
                current_labels = [la.tag for la in self.library.item_labels(item)] if self.library.label_operations and self.library.supports(Capability.GET_ITEM_LABELS) else []
                if self.library.item_has_ignore_label(item, current_labels=current_labels):
                    logger.info("Ignored by ignore_labels")
                    continue

                tmdb_id, tvdb_id, imdb_id = self.library.get_ids(item)
                if self.library.respect_ignore_ids and self.library.item_is_ignored(item, tmdb_id=tmdb_id, tvdb_id=tvdb_id, imdb_id=imdb_id):
                    logger.info("Ignored by ignore_ids or ignore_imdb_ids")
                    continue

                if self.library.assets_for_all and self.library.asset_directory:
                    self.library.find_and_upload_assets(item, current_labels, targeted_update=target_keys is not None)

                if isinstance(native_ratings, dict) and native_ratings:
                    try:
                        update_silo_ratings(self.library, item, native_ratings, logger)
                    except Failed as error:
                        logger.error(f"Silo Rating Error: {item.title}: {error}")

                locked_fields = [f.name for f in getattr(item, "fields", []) if f.locked]

                item_edits = ""

                if self.library.remove_title_parentheses:
                    if not any([f.name == "title" and f.locked for f in item.fields]) and item.title.endswith(")"):
                        new_title = re.sub(" \\(\\w+\\)$", "", item.title)
                        title_edits.setdefault(new_title, []).append(item.ratingKey)
                        item_edits += f"\nUpdated Title (Batched): {item.title[:25]:<25} | {new_title}"

                if self.library.mass_imdb_parental_labels:
                    try:
                        if self.library.mass_imdb_parental_labels == "remove":
                            parental_labels = []
                        elif not imdb_id:
                            raise Failed(f"IMDb Error: No IMDb ID for {item.title}")
                        else:
                            parental_guide = self.config.IMDb.parental_guide(imdb_id)
                            parental_labels = [f"{k}:{v}" for k, v in parental_guide.items() if v and v not in util.parental_levels[self.library.mass_imdb_parental_labels]]
                        add_labels = [la for la in parental_labels if la not in current_labels]
                        remove_labels = [la for la in current_labels if la in util.parental_labels and la not in parental_labels]
                        for label_list, edit_type in [(add_labels, "add"), (remove_labels, "remove")]:
                            if label_list:
                                for label in label_list:
                                    if label not in label_edits[edit_type]:
                                        label_edits[edit_type][label] = []
                                    label_edits[edit_type][label].append(item.ratingKey)
                                item_edits += f"\n{edit_type.capitalize()} IMDb Parental Labels (Batched) | {', '.join(label_list)}"
                    except Failed:
                        pass
                locations = getattr(item, "locations", [])
                if locations:
                    path = util.media_dirname(locations[0]) if self.library.is_movie else str(locations[0])
                    if self.library.Radarr and self.library.radarr_add_all_existing and tmdb_id:
                        path = path.replace(self.library.Radarr.plex_path, self.library.Radarr.radarr_path)
                        path = path[:-1] if path.endswith(("/", "\\")) else path
                        radarr_adds.append((tmdb_id, path))
                    if self.library.Sonarr and self.library.sonarr_add_all_existing and tvdb_id:
                        path = path.replace(self.library.Sonarr.plex_path, self.library.Sonarr.sonarr_path)
                        path = path[:-1] if path.endswith(("/", "\\")) else path
                        sonarr_adds.append((tvdb_id, path))
                if self.library.Lidarr and self.library.Lidarr.add_existing and self.library.lidarr_add_all_existing and self.library.is_music:
                    artist_mbids = [guid.id.removeprefix("mbid://") for guid in getattr(item, "guids", []) if guid.id.startswith("mbid://")]
                    valid_mbids = [mbid for mbid in artist_mbids if self.library.Lidarr.valid_mbid(mbid)]
                    if len(valid_mbids) == 1:
                        lidarr_adds.append((valid_mbids[0], item.title))
                    elif not valid_mbids:
                        logger.warning(f"Lidarr Warning: Skipping {item.title}; no valid MusicBrainz artist ID in Plex")
                    else:
                        logger.warning(f"Lidarr Warning: Skipping {item.title}; Plex returned multiple MusicBrainz IDs")

                _flicklist_ratings = None

                def flicklist_ratings():
                    nonlocal _flicklist_ratings
                    if _flicklist_ratings is None:
                        _flicklist_ratings = self.config.FlickList.user_ratings(self.library.is_movie)
                    if not _flicklist_ratings:
                        raise Failed
                    return _flicklist_ratings

                _wetrakr_ratings = None

                def wetrakr_ratings():
                    nonlocal _wetrakr_ratings
                    if _wetrakr_ratings is None:
                        _wetrakr_ratings = self.config.WeTrakr.user_ratings(self.library.is_movie)
                    if not _wetrakr_ratings:
                        raise Failed
                    return _wetrakr_ratings

                _tmdb_obj = None

                def tmdb_obj():
                    nonlocal _tmdb_obj
                    if _tmdb_obj is None:
                        _tmdb_obj = False
                        try:
                            _item = self.config.TMDb.get_item(item, tmdb_id, tvdb_id, imdb_id, is_movie=self.library.is_movie)
                            if _item:
                                _tmdb_obj = _item
                        except Failed as err:
                            logger.error(str(err))
                    if not _tmdb_obj:
                        raise Failed
                    return _tmdb_obj

                _serializd_tmdb_id = None

                def serializd_tmdb_id():
                    nonlocal _serializd_tmdb_id
                    if _serializd_tmdb_id is None:
                        _serializd_tmdb_id = tmdb_id or False
                        if not _serializd_tmdb_id and tvdb_id:
                            _serializd_tmdb_id = self.config.Convert.tvdb_to_tmdb(tvdb_id) or False
                        if not _serializd_tmdb_id and imdb_id:
                            converted_id, converted_type = self.config.Convert.imdb_to_tmdb(imdb_id)
                            if converted_type == "show":
                                _serializd_tmdb_id = converted_id or False
                    if not _serializd_tmdb_id:
                        raise Failed(f"Serializd Error: No TMDb ID for {item.title}")
                    return _serializd_tmdb_id

                _serializd_rating = None

                def serializd_rating():
                    nonlocal _serializd_rating
                    if not self.config.Serializd:
                        raise Failed("Serializd Error: Serializd is not configured")
                    if _serializd_rating is None:
                        _serializd_rating = self.config.Serializd.get_show_rating(serializd_tmdb_id())
                    return _serializd_rating

                if self.library.sync_watchlist_to_serializd:
                    if not self.library.is_show:
                        logger.warning("Serializd Warning: sync_watchlist_to_serializd is only available for show libraries")
                    elif not isinstance(item, (Season, Episode)):
                        if not self.config.Serializd:
                            logger.error("Serializd Error: sync_watchlist_to_serializd requires Serializd authentication")
                        else:
                            try:
                                self._sync_serializd_watched(item, serializd_tmdb_id)
                            except Failed as err:
                                logger.error(err)

                _tmdb_release_dates_obj = None

                def tmdb_release_date(release_option):
                    nonlocal _tmdb_release_dates_obj
                    if not self.library.is_movie:
                        logger.info(f"TMDb Release Dates are only available for Movies: {item.title}")
                        raise Failed
                    if _tmdb_release_dates_obj is None:
                        _tmdb_release_dates_obj = False
                        try:
                            _tmdb_release_dates_obj = self.config.TMDb.get_movie_release_dates(tmdb_obj().tmdb_id)
                        except Failed as err:
                            logger.error(str(err))
                    if not _tmdb_release_dates_obj:
                        raise Failed
                    release_dates = []
                    region = self.config.TMDb.region
                    for releases in [_tmdb_release_dates_obj[region]] if region and region in _tmdb_release_dates_obj else _tmdb_release_dates_obj.values():
                        release_dates.extend([release.release_date for release in releases if release.type == tmdb_release_types[release_option] and release.release_date])
                    if not release_dates:
                        raise Failed
                    return min(release_dates)

                _omdb_obj = None

                def omdb_obj():
                    nonlocal _omdb_obj
                    if _omdb_obj is None:
                        _omdb_obj = False
                        if self.config.OMDb.limit is not False:
                            logger.error("Daily OMDb Limit Reached")
                        elif not imdb_id:
                            logger.info(f"No IMDb ID for: {item.title}")
                        else:
                            try:
                                _omdb_obj = self.config.OMDb.get_omdb(imdb_id)
                            except Failed as err:
                                logger.error(str(err))
                            except Exception:
                                logger.error(f"IMDb ID: {imdb_id}")
                                raise
                    if not _omdb_obj:
                        raise Failed
                    return _omdb_obj

                missing_provider_ids = set()
                reported_missing_ids = set()

                def report_missing_id(operation, provider):
                    key = (operation, provider)
                    if provider in missing_provider_ids and key not in reported_missing_ids:
                        logger.info(f"{operation} | No {provider} ID found")
                        reported_missing_ids.add(key)

                _tvdb_obj = None

                def tvdb_obj():
                    nonlocal _tvdb_obj
                    if _tvdb_obj is None:
                        _tvdb_obj = False
                        item_tvdb_id = tvdb_id or (getattr(item, "tvdb_id", None) if native else None)
                        if not item_tvdb_id and self.library.is_movie:
                            try:
                                for guid_tag in item.guids:
                                    url_parsed = urlparse(guid_tag.id)
                                    if url_parsed.scheme == "tvdb":
                                        item_tvdb_id = int(url_parsed.netloc)
                                        break
                            except (AttributeError, TypeError, ValueError):
                                pass
                        if item_tvdb_id:
                            try:
                                _tvdb_obj = self.config.TVDb.get_tvdb_obj(item_tvdb_id, is_movie=self.library.is_movie)
                            except tvdb.NotFound as err:
                                logger.debug(str(err))
                            except tvdb.CircuitOpen:
                                pass
                            except tvdb.Unavailable as err:
                                logger.warning(str(err))
                            except Failed as err:
                                logger.error(str(err))
                        else:
                            missing_provider_ids.add("TVDb")
                    if not _tvdb_obj:
                        raise Failed
                    return _tvdb_obj

                _mdb_obj = None

                def mdb_obj(require_digital=False):
                    nonlocal _mdb_obj
                    if _mdb_obj is None or (require_digital and _mdb_obj and not _mdb_obj.digital_release_checked):
                        _mdb_obj = False
                        lookup_options = {"require_digital": True} if require_digital else {}
                        if self.config.MDBList.limit is False:
                            if self.library.is_show and tvdb_id:
                                try:
                                    _mdb_obj = self.config.MDBList.get_series(tvdb_id, **lookup_options)
                                except LimitReached as err:
                                    logger.debug(err)
                                except Failed as err:
                                    logger.error(str(err))
                                except Exception:
                                    logger.trace(f"TVDb ID: {tvdb_id}")
                                    raise
                            if self.library.is_movie and tmdb_id:
                                try:
                                    _mdb_obj = self.config.MDBList.get_movie(tmdb_id, **lookup_options)
                                except LimitReached as err:
                                    logger.debug(err)
                                except Failed as err:
                                    logger.error(str(err))
                                except Exception:
                                    logger.trace(f"TMDb ID: {tmdb_id}")
                                    raise
                            if imdb_id and not _mdb_obj:
                                try:
                                    _mdb_obj = self.config.MDBList.get_imdb(imdb_id, **lookup_options)
                                except LimitReached as err:
                                    logger.debug(err)
                                except Failed as err:
                                    logger.error(str(err))
                                except Exception:
                                    logger.trace(f"IMDb ID: {imdb_id}")
                                    raise
                            if not _mdb_obj:
                                logger.warning(f"No MdbItem for {item.title} (Guid: {item.guid})")
                    if not _mdb_obj:
                        raise Failed
                    return _mdb_obj

                anidb_id = None

                def get_anidb_id():
                    temp_id = self.config.Convert.ids_to_anidb(self.library, item.ratingKey, tvdb_id, imdb_id, tmdb_id)
                    return temp_id if temp_id else False

                _anidb_obj = None

                def anidb_obj():
                    nonlocal anidb_id, _anidb_obj
                    if _anidb_obj is None:
                        _anidb_obj = False
                        if anidb_id is None:
                            anidb_id = get_anidb_id()
                        if anidb_id:
                            try:
                                _anidb_obj = self.config.AniDB.get_anime(anidb_id)
                            except Failed as err:
                                logger.error(str(err))
                        else:
                            missing_provider_ids.add("AniDB")
                    if not _anidb_obj:
                        raise Failed
                    return _anidb_obj

                _mal_obj = None

                def mal_obj():
                    nonlocal anidb_id, _mal_obj
                    if _mal_obj is None:
                        _mal_obj = False
                        if anidb_id is None:
                            anidb_id = get_anidb_id()
                        mal_id = None
                        if item.ratingKey in self.library.reverse_mal:
                            mal_id = self.library.reverse_mal[item.ratingKey]
                        elif not anidb_id:
                            logger.warning(f"Convert Warning: No AniDB ID to Convert to MyAnimeList ID for '{item.title}'")
                        else:
                            try:
                                mal_id = self.config.Convert.anidb_to_mal(anidb_id)
                            except Failed as err:
                                logger.warning(f"{err} for: {item.title}")
                        if mal_id:
                            try:
                                _mal_obj = self.config.MyAnimeList.get_anime(mal_id)
                            except Failed as err:
                                logger.error(str(err))
                    if not _mal_obj:
                        raise Failed
                    return _mal_obj

                for attribute, item_attr in [(self.library.mass_audience_rating_update, "audienceRating"), (self.library.mass_critic_rating_update, "rating"), (self.library.mass_user_rating_update, "userRating")]:
                    if attribute:
                        current = current_value(item, item_attr) if native else getattr(item, item_attr)
                        for option in attribute:
                            if native and option == "clear":
                                native_clear_edits.setdefault(item_attr, []).append(item.ratingKey)
                                break
                            if option in ["lock", "remove"]:
                                if option == "remove" and current:
                                    if item_attr not in remove_edits:
                                        remove_edits[item_attr] = []
                                    remove_edits[item_attr].append(item.ratingKey)
                                    item_edits += f"\nRemove {name_display[item_attr]} (Batched)"
                                elif item_attr not in locked_fields:
                                    if item_attr not in lock_edits:
                                        lock_edits[item_attr] = []
                                    lock_edits[item_attr].append(item.ratingKey)
                                    item_edits += f"\nLock {name_display[item_attr]} (Batched)"
                                break
                            elif option in ["unlock", "reset"]:
                                if option == "reset" and current:
                                    if item_attr not in reset_edits:
                                        reset_edits[item_attr] = []
                                    reset_edits[item_attr].append(item.ratingKey)
                                    item_edits += f"\nReset {name_display[item_attr]} (Batched)"
                                elif item_attr in locked_fields:
                                    if item_attr not in unlock_edits:
                                        unlock_edits[item_attr] = []
                                    unlock_edits[item_attr].append(item.ratingKey)
                                    item_edits += f"\nUnlock {name_display[item_attr]} (Batched)"
                                break
                            else:
                                try:
                                    if option in BROWSER_RATING_FIELDS:
                                        found_rating = browser_rating_value(self.library, item, option)
                                    elif option == "random":
                                        found_rating = _random_rating(current)
                                    elif option == "tmdb":
                                        found_rating = tmdb_obj().vote_average  # noqa
                                    elif option == "imdb":
                                        found_rating = self.config.IMDb.get_rating(imdb_id)
                                    elif option == "flicklist_user":
                                        if not self.config.FlickList:
                                            raise Failed
                                        _ratings = flicklist_ratings()
                                        _id = tmdb_id if self.library.is_movie else tvdb_id
                                        if _id in _ratings:
                                            found_rating = _ratings[_id]
                                        else:
                                            raise Failed
                                    elif option == "wetrakr_user":
                                        if not self.config.WeTrakr:
                                            raise Failed
                                        _ratings = wetrakr_ratings()
                                        _id = tmdb_id if self.library.is_movie else tvdb_id
                                        if _id in _ratings:
                                            found_rating = _ratings[_id]
                                        else:
                                            raise Failed
                                    elif option == "serializd":
                                        if self.library.is_movie:
                                            logger.info(f"Serializd Ratings are only available for Shows: {item.title}")
                                            raise Failed
                                        found_rating = serializd_rating()
                                    elif option == "floppy":
                                        if not self.config.Floppy:
                                            raise Failed
                                        floppy_tmdb_id = tmdb_id
                                        if not self.library.is_movie and floppy_tmdb_id is None:
                                            try:
                                                floppy_tmdb_id = tmdb_obj().tmdb_id
                                            except Failed:
                                                pass
                                        found_rating = self.config.Floppy.get_rating(
                                            "movie" if self.library.is_movie else "tv",
                                            tmdb_id=floppy_tmdb_id,
                                            tvdb_id=tvdb_id,
                                            imdb_id=imdb_id,
                                        )
                                    elif str(option).startswith("plex"):
                                        ratings = self.library.get_ratings(item)
                                        try:
                                            found_rating = ratings[option]  # noqa
                                        except KeyError:
                                            found_rating = None
                                    elif str(option).startswith("omdb"):
                                        omdb_item = omdb_obj()
                                        if option == "omdb_metascore":
                                            found_rating = _scale_provider_rating(omdb_item.metacritic_rating, option, name_display[item_attr], 100, 0.1)  # noqa
                                        elif option == "omdb_tomatoes":
                                            found_rating = _scale_provider_rating(omdb_item.rotten_tomatoes, option, name_display[item_attr], 100, 0.1)  # noqa
                                        else:
                                            found_rating = omdb_item.imdb_rating  # noqa
                                    elif str(option).startswith("mdb"):
                                        mdb_item = mdb_obj()
                                        if option == "mdb_average":
                                            found_rating = _scale_provider_rating(mdb_item.average, option, name_display[item_attr], 100, 0.1)  # noqa
                                        elif option == "mdb_imdb":
                                            found_rating = mdb_item.imdb_rating if mdb_item.imdb_rating else None  # noqa
                                        elif option == "mdb_metacritic":
                                            found_rating = _scale_provider_rating(mdb_item.metacritic_rating, option, name_display[item_attr], 100, 0.1)  # noqa
                                        elif option == "mdb_metacriticuser":
                                            found_rating = mdb_item.metacriticuser_rating if mdb_item.metacriticuser_rating else None  # noqa
                                        elif option == "mdb_trakt":
                                            found_rating = _scale_provider_rating(mdb_item.trakt_rating, option, name_display[item_attr], 100, 0.1)  # noqa
                                        elif option == "mdb_tomatoes":
                                            found_rating = _scale_provider_rating(mdb_item.tomatoes_rating, option, name_display[item_attr], 100, 0.1)  # noqa
                                        elif option == "mdb_tomatoesaudience":
                                            found_rating = _scale_provider_rating(mdb_item.tomatoesaudience_rating, option, name_display[item_attr], 100, 0.1)  # noqa
                                        elif option == "mdb_tmdb":
                                            found_rating = _scale_provider_rating(mdb_item.tmdb_rating, option, name_display[item_attr], 100, 0.1)  # noqa
                                        elif option == "mdb_letterboxd":
                                            found_rating = _scale_provider_rating(mdb_item.letterboxd_rating, option, name_display[item_attr], 5, 2)  # noqa
                                        elif option == "mdb_myanimelist":
                                            found_rating = mdb_item.myanimelist_rating if mdb_item.myanimelist_rating else None  # noqa
                                        else:
                                            found_rating = _scale_provider_rating(mdb_item.score, option, name_display[item_attr], 100, 0.1)  # noqa
                                    elif option == "anidb_rating":
                                        found_rating = anidb_obj().rating  # noqa
                                    elif option == "anidb_average":
                                        found_rating = anidb_obj().average  # noqa
                                    elif option == "anidb_score":
                                        found_rating = anidb_obj().score  # noqa
                                    elif option == "mal":
                                        found_rating = mal_obj().score  # noqa
                                    else:
                                        found_rating = option
                                    if found_rating is None:
                                        logger.info(f"No {option} {name_display[item_attr]} Found")
                                        raise Failed
                                    found_rating = _format_plex_rating(found_rating, option, name_display[item_attr])
                                    if str(current) != found_rating:
                                        if found_rating not in rating_edits[item_attr]:
                                            rating_edits[item_attr][found_rating] = []
                                        rating_edits[item_attr][found_rating].append(item.ratingKey)
                                        combinable_edits.setdefault(item.ratingKey, {}).setdefault("fields", {})[item_attr] = found_rating
                                        item_edits += f"\n{name_display[item_attr]} (Batched) | {found_rating}"
                                    else:
                                        logger.info(f"{name_display[item_attr]} Unchanged | {current}")
                                    break
                                except Failed:
                                    continue

                if self.library.mass_genre_update or self.library.genre_mapper:
                    new_genres = []
                    extra_option = None
                    if self.library.mass_genre_update:
                        for option in self.library.mass_genre_update:
                            if option in ["lock", "unlock", "remove", "reset"]:
                                extra_option = option
                                break
                            try:
                                if option == "tmdb":
                                    new_genres = tmdb_obj().genres  # noqa
                                elif option == "imdb":
                                    new_genres = self.config.IMDb.get_genres(imdb_id)
                                elif option == "omdb":
                                    new_genres = omdb_obj().genres  # noqa
                                elif option == "tvdb":
                                    new_genres = tvdb_obj().genres  # noqa
                                elif option in ["serializd", "serializd_nanogenres", "serializd_all"]:
                                    if self.library.is_movie:
                                        logger.info(f"Serializd Genres are only available for Shows: {item.title}")
                                        raise Failed
                                    if not self.config.Serializd:
                                        logger.info("Serializd Error: Serializd is not configured")
                                        raise Failed
                                    serializd_id = serializd_tmdb_id()
                                    if option == "serializd_nanogenres":
                                        new_genres = self.config.Serializd.get_show_nanogenres(serializd_id)
                                    elif option == "serializd_all":
                                        new_genres = self.config.Serializd.get_show_all_genres(serializd_id)
                                    else:
                                        new_genres = self.config.Serializd.get_show_genres(serializd_id)
                                elif str(option) in anidb.weights:
                                    new_genres = [str(t).title() for t, w in anidb_obj().tags.items() if w >= anidb.weights[str(option)]]  # noqa
                                elif option == "mal":
                                    new_genres = mal_obj().genres  # noqa
                                elif option == "mal_all":
                                    new_genres = mal_obj().genres + mal_obj().explicit_genres + mal_obj().themes + mal_obj().demographics  # noqa
                                else:
                                    new_genres = option
                                if not new_genres:
                                    logger.info(f"No {option} Genres Found")
                                    raise Failed
                                break
                            except Failed:
                                continue

                    item_genres = [getattr(g, "tag", g) for g in item.genres]
                    if not new_genres and extra_option not in ["remove", "reset"]:
                        new_genres = item_genres
                    if self.library.genre_mapper:
                        mapped_genres = []
                        for genre in new_genres:
                            if genre in self.library.genre_mapper:
                                if self.library.genre_mapper[genre]:
                                    mapped_genres.append(self.library.genre_mapper[genre])
                            else:
                                mapped_genres.append(genre)
                        new_genres = mapped_genres
                    _add = sorted(set(new_genres) - set(item_genres))
                    _remove = sorted(set(item_genres) - set(new_genres))
                    if _add or _remove:
                        combinable_edits.setdefault(item.ratingKey, {})["genre"] = (_add, _remove)
                    for genre_list, edit_type in [(_add, "add"), (_remove, "remove")]:
                        if genre_list:
                            for g in genre_list:
                                if g not in genre_edits[edit_type]:
                                    genre_edits[edit_type][g] = []
                                genre_edits[edit_type][g].append(item.ratingKey)
                            item_edits += f"\nGenres {'Added' if edit_type == 'add' else 'Removed'} (Batched) | {', '.join(genre_list)}"
                    if extra_option in ["unlock", "reset"] and ("genre" in locked_fields or _add or _remove):
                        if "genre" not in unlock_edits:
                            unlock_edits["genre"] = []
                        unlock_edits["genre"].append(item.ratingKey)
                        item_edits += "\nUnlock Genre (Batched)"
                    elif extra_option in ["lock", "remove"] and "genre" not in locked_fields and not _add and not _remove:
                        if "genre" not in lock_edits:
                            lock_edits["genre"] = []
                        lock_edits["genre"].append(item.ratingKey)
                        item_edits += "\nLock Genre (Batched)"

                if self.library.mass_content_rating_update or self.library.content_rating_mapper:
                    new_rating = None
                    extra_option = None
                    if self.library.mass_content_rating_update:
                        for option in self.library.mass_content_rating_update:
                            if option in ["lock", "unlock", "remove", "reset"]:
                                extra_option = option
                                break
                            try:
                                if option == "omdb":
                                    new_rating = omdb_obj().content_rating  # noqa
                                elif option == "tmdb":
                                    try:
                                        new_rating = self.config.TMDb.get_content_rating(tmdb_obj().tmdb_id, self.library.is_movie)
                                        if new_rating and getattr(getattr(self.library, "server", None), "type_name", None) in ("jellyfin", "emby"):
                                            new_rating = browser_content_rating(new_rating)
                                    except ServiceError as err:
                                        # TMDb is down: keep the current rating rather than switching to the next source until it is back
                                        logger.error(str(err))
                                        new_rating = None
                                        break
                                    except Failed as err:
                                        if str(err):
                                            logger.error(str(err))
                                        raise
                                elif option == "mdb":
                                    _rating = mdb_obj().content_rating  # noqa
                                    new_rating = _rating if _rating else None
                                elif str(option).startswith("mdb_commonsense"):
                                    _rating = None
                                    if mdb_obj().commonsense:
                                        _rating = mdb_obj().age_rating  # noqa
                                    if not _rating:
                                        new_rating = None
                                    elif option == "mdb_commonsense0":
                                        new_rating = str(_rating).rjust(2, "0")
                                    else:
                                        new_rating = _rating
                                elif str(option).startswith("mdb_age_rating"):
                                    _rating = mdb_obj().age_rating  # noqa
                                    if not _rating:
                                        new_rating = None
                                    elif option == "mdb_age_rating0":
                                        new_rating = str(_rating).rjust(2, "0")
                                    else:
                                        new_rating = _rating
                                elif str(option).startswith("plex_csm"):
                                    _rating = None
                                    csm = getattr(item, "commonSenseMedia", None)
                                    ratings = getattr(csm, "ageRatings", None) if csm else None
                                    if ratings:
                                        official = next((r for r in ratings if getattr(r, "type", None) == "official"), None)
                                        if official is not None and getattr(official, "age", None) is not None:
                                            _rating = str(int(round(float(official.age))))
                                    if not _rating:
                                        new_rating = None
                                    elif option == "plex_csm0":
                                        new_rating = str(_rating).rjust(2, "0")
                                    else:
                                        new_rating = _rating
                                elif option == "mal":
                                    new_rating = mal_obj().rating  # noqa
                                else:
                                    new_rating = option
                                if new_rating is None:
                                    logger.info(f"No {option} Content Rating Found")
                                    raise Failed
                                else:
                                    new_rating = str(new_rating)
                                    break
                            except Failed:
                                continue

                    is_none = False
                    do_lock = False
                    do_unlock = False
                    current_rating = item.contentRating
                    if not new_rating:
                        new_rating = current_rating
                    if self.library.content_rating_mapper:
                        if new_rating in self.library.content_rating_mapper:
                            new_rating = self.library.content_rating_mapper[new_rating]
                            if not new_rating:
                                is_none = True
                    if extra_option == "reset":
                        if current_rating:
                            if "contentRating" not in reset_edits:
                                reset_edits["contentRating"] = []
                            reset_edits["contentRating"].append(item.ratingKey)
                            item_edits += "\nReset Content Rating (Batched)"
                        elif "contentRating" in locked_fields:
                            do_unlock = True
                    elif extra_option == "remove" or is_none:
                        if current_rating:
                            if "contentRating" not in remove_edits:
                                remove_edits["contentRating"] = []
                            remove_edits["contentRating"].append(item.ratingKey)
                            item_edits += "\nRemove Content Rating (Batched)"
                        elif "contentRating" not in locked_fields:
                            do_lock = True
                    elif new_rating and new_rating != current_rating:
                        if new_rating not in content_edits:
                            content_edits[new_rating] = []
                        content_edits[new_rating].append(item.ratingKey)
                        combinable_edits.setdefault(item.ratingKey, {}).setdefault("fields", {})["contentRating"] = new_rating
                        item_edits += f"\nContent Rating (Batched) | {new_rating}"
                        do_lock = False

                    if extra_option == "lock" or do_lock:
                        if "contentRating" not in lock_edits:
                            lock_edits["contentRating"] = []
                        lock_edits["contentRating"].append(item.ratingKey)
                        item_edits += "\nLock Content Rating (Batched)"
                    elif extra_option == "unlock" or do_unlock:
                        if "contentRating" not in unlock_edits:
                            unlock_edits["contentRating"] = []
                        unlock_edits["contentRating"].append(item.ratingKey)
                        item_edits += "\nUnlock Content Rating (Batched)"

                if self.library.mass_original_title_update:
                    current_original = item.originalTitle
                    for option in self.library.mass_original_title_update:
                        if option in ["lock", "remove"]:
                            if option == "remove" and current_original:
                                if "originalTitle" not in remove_edits:
                                    remove_edits["originalTitle"] = []
                                remove_edits["originalTitle"].append(item.ratingKey)
                                item_edits += "\nRemove Original Title (Batched)"
                            elif "originalTitle" not in locked_fields:
                                if "originalTitle" not in lock_edits:
                                    lock_edits["originalTitle"] = []
                                lock_edits["originalTitle"].append(item.ratingKey)
                                item_edits += "\nLock Original Title (Batched)"
                            break
                        elif option in ["unlock", "reset"]:
                            if option == "reset" and current_original:
                                if "originalTitle" not in reset_edits:
                                    reset_edits["originalTitle"] = []
                                reset_edits["originalTitle"].append(item.ratingKey)
                                item_edits += "\nReset Original Title (Batched)"
                            elif "originalTitle" in locked_fields:
                                if "originalTitle" not in unlock_edits:
                                    unlock_edits["originalTitle"] = []
                                unlock_edits["originalTitle"].append(item.ratingKey)
                                item_edits += "\nUnlock Original Title (Batched)"
                            break
                        else:
                            try:
                                if option == "tmdb":
                                    new_original_title = tmdb_obj().original_title
                                elif option == "anidb":
                                    new_original_title = anidb_obj().main_title  # noqa
                                elif option == "anidb_official":
                                    new_original_title = anidb_obj().official_title  # noqa
                                elif option == "mal":
                                    new_original_title = mal_obj().title  # noqa
                                elif option == "mal_english":
                                    new_original_title = mal_obj().title_english  # noqa
                                elif option == "mal_japanese":
                                    new_original_title = mal_obj().title_japanese  # noqa
                                else:
                                    new_original_title = option
                                if not new_original_title:
                                    logger.info(f"No {option} Original Title Found")
                                    raise Failed
                                if str(current_original) != str(new_original_title):
                                    if native:
                                        original_title_edits.setdefault(new_original_title, []).append(item.ratingKey)
                                        combinable_edits.setdefault(item.ratingKey, {}).setdefault("fields", {})["originalTitle"] = new_original_title
                                    else:
                                        item.editOriginalTitle(new_original_title)
                                    item_edits += f"\nOriginal Title | {new_original_title}"
                                break
                            except Failed:
                                if option in ("anidb", "anidb_official"):
                                    report_missing_id("Original Title", "AniDB")
                                continue

                if self.library.mass_studio_update:
                    current_studio = item.studio
                    for option in self.library.mass_studio_update:
                        if option in ["lock", "remove"]:
                            if option == "remove" and current_studio:
                                if "studio" not in remove_edits:
                                    remove_edits["studio"] = []
                                remove_edits["studio"].append(item.ratingKey)
                                item_edits += "\nRemove Studio (Batched)"
                            elif "studio" not in locked_fields:
                                if "studio" not in lock_edits:
                                    lock_edits["studio"] = []
                                lock_edits["studio"].append(item.ratingKey)
                                item_edits += "\nLock Studio (Batched)"
                            break
                        elif option in ["unlock", "reset"]:
                            if option == "reset" and current_studio:
                                if "studio" not in reset_edits:
                                    reset_edits["studio"] = []
                                reset_edits["studio"].append(item.ratingKey)
                                item_edits += "\nReset Studio (Batched)"
                            elif "studio" in locked_fields:
                                if "studio" not in unlock_edits:
                                    unlock_edits["studio"] = []
                                unlock_edits["studio"].append(item.ratingKey)
                                item_edits += "\nUnlock Studio (Batched)"
                            break
                        else:
                            try:
                                if option == "tmdb":
                                    new_studio = tmdb_obj().studio  # noqa
                                elif option == "anidb":
                                    new_studio = anidb_obj().studio  # noqa
                                elif option == "mal":
                                    new_studio = mal_obj().studio  # noqa
                                else:
                                    new_studio = option
                                if not new_studio:
                                    logger.info(f"No {option} Studio Found")
                                    raise Failed
                                if str(current_studio) != str(new_studio):
                                    if new_studio not in studio_edits:
                                        studio_edits[new_studio] = []
                                    studio_edits[new_studio].append(item.ratingKey)
                                    if native:
                                        combinable_edits.setdefault(item.ratingKey, {}).setdefault("fields", {})["studio"] = new_studio
                                    item_edits += f"\nStudio (Batched) | {new_studio}"
                                else:
                                    logger.info(f"Studio Unchanged | {current_studio}")
                                break
                            except Failed:
                                continue

                for attribute, item_attr in [(self.library.mass_originally_available_update, "originallyAvailableAt"), (self.library.mass_added_at_update, "addedAt")]:
                    if attribute:
                        current = current_value(item, item_attr) if native else getattr(item, item_attr)
                        if current:
                            current = current.strftime("%Y-%m-%d")
                        for option in attribute:
                            if option in ["lock", "remove"]:
                                if option == "remove" and current:
                                    if item_attr not in remove_edits:
                                        remove_edits[item_attr] = []
                                    remove_edits[item_attr].append(item.ratingKey)
                                    item_edits += f"\nRemove {name_display[item_attr]} (Batched)"
                                elif item_attr not in locked_fields:
                                    if item_attr not in lock_edits:
                                        lock_edits[item_attr] = []
                                    lock_edits[item_attr].append(item.ratingKey)
                                    item_edits += f"\nLock {name_display[item_attr]} (Batched)"
                                break
                            elif option in ["unlock", "reset"]:
                                if option == "reset" and current:
                                    if item_attr not in reset_edits:
                                        reset_edits[item_attr] = []
                                    reset_edits[item_attr].append(item.ratingKey)
                                    item_edits += f"\nReset {name_display[item_attr]} (Batched)"
                                elif item_attr in locked_fields:
                                    if item_attr not in unlock_edits:
                                        unlock_edits[item_attr] = []
                                    unlock_edits[item_attr].append(item.ratingKey)
                                    item_edits += f"\nUnlock {name_display[item_attr]} (Batched)"
                                break
                            else:
                                try:
                                    if option == "tmdb":
                                        new_date = tmdb_obj().release_date if self.library.is_movie else tmdb_obj().first_air_date  # noqa
                                    elif option in tmdb_release_types:
                                        new_date = tmdb_release_date(option)
                                    elif option == "omdb":
                                        new_date = omdb_obj().released  # noqa
                                    elif option == "tvdb":
                                        new_date = tvdb_obj().release_date  # noqa
                                    elif option == "mdb":
                                        new_date = mdb_obj().released  # noqa
                                    elif option == "mdb_digital":
                                        new_date = mdb_obj(require_digital=True).released_digital  # noqa
                                    elif option == "anidb":
                                        new_date = anidb_obj().released  # noqa
                                    elif option == "mal":
                                        new_date = mal_obj().aired  # noqa
                                    else:
                                        new_date = option
                                    if not new_date:
                                        logger.info(f"No {option} {name_display[item_attr]} Found")
                                        raise Failed
                                    new_date = new_date.strftime("%Y-%m-%d")
                                    if current != new_date:
                                        if new_date not in date_edits[item_attr]:
                                            date_edits[item_attr][new_date] = []
                                        date_edits[item_attr][new_date].append(item.ratingKey)
                                        combinable_edits.setdefault(item.ratingKey, {}).setdefault("fields", {})[item_attr] = new_date
                                        item_edits += f"\n{name_display[item_attr]} (Batched) | {new_date}"
                                    else:
                                        logger.info(f"{name_display[item_attr]} Unchanged | {current}")
                                    break
                                except Failed:
                                    continue

                if len(item_edits) > 0:
                    logger.info(item_edits[1:].replace("(Batched)", "(Queued)") if native else item_edits[1:])
                else:
                    logger.info("No Item Edits")

                if self.library.mass_poster_update or self.library.mass_background_update or self.library.mass_logo_update or self.library.mass_square_art_update:
                    try:
                        new_poster, new_background, new_logo, new_square_art, item_dir, name = self.library.find_item_assets(item)  # noqa: F841
                    except Failed:
                        new_poster, new_background, new_logo, new_square_art, item_dir, name = None, None, None, None, None, None  # noqa: F841
                    try:
                        tmdb_item = tmdb_obj()
                    except Failed:
                        tmdb_item = None

                    def _image_sources(image_config):
                        return image_config.get("sources") or ([image_config.get("source")] if image_config and image_config.get("source") else [])

                    def _get_tmdb_image_url(image_config, is_poster=True, image_type=None):
                        # Get the TMDb image URL, using language override if configured.
                        lang = image_config.get("language") if image_config else None

                        def _get_tmdb_logo_url(tmdb_image_item):
                            logos = getattr(tmdb_image_item, "logos", None) or []
                            if not logos:
                                return None

                            def _logo_url(logo_obj):
                                return (
                                    getattr(logo_obj, "logo_url", None)
                                    or getattr(logo_obj, "file_url", None)
                                    or getattr(logo_obj, "image_url", None)
                                    or getattr(logo_obj, "url", None)
                                    or (logo_obj._image_url(logo_obj.file_path) if hasattr(logo_obj, "_image_url") and hasattr(logo_obj, "file_path") else None)
                                )

                            for logo in logos:
                                logo_language = getattr(logo, "iso_639_1", None)
                                if logo_language is None and hasattr(logo, "language"):
                                    logo_language = getattr(logo.language, "iso_639_1", logo.language)
                                if lang and logo_language == lang:
                                    return _logo_url(logo)
                            logo = logos[0]
                            return _logo_url(logo)

                        if lang and tmdb_item:
                            original_language = self.config.TMDb.language
                            original_api_language = self.config.TMDb.TMDb.language
                            try:
                                self.config.TMDb.language = lang
                                self.config.TMDb.TMDb.language = lang
                                lang_tmdb_item = self.config.TMDb.get_movie(tmdb_item.tmdb_id, ignore_cache=True) if self.library.is_movie else self.config.TMDb.get_show(tmdb_item.tmdb_id, ignore_cache=True)  # noqa
                                if image_type == "logo":
                                    return _get_tmdb_logo_url(lang_tmdb_item)
                                return lang_tmdb_item.poster_url if is_poster else lang_tmdb_item.backdrop_url
                            except Failed:
                                return None
                            finally:
                                self.config.TMDb.language = original_language
                                self.config.TMDb.TMDb.language = original_api_language
                        if tmdb_item and image_type == "logo":
                            logo_url = _get_tmdb_logo_url(tmdb_item)
                            if logo_url:
                                return logo_url
                            try:
                                full_tmdb_item = self.config.TMDb.get_movie(tmdb_item.tmdb_id, ignore_cache=True) if self.library.is_movie else self.config.TMDb.get_show(tmdb_item.tmdb_id, ignore_cache=True)  # noqa
                                return _get_tmdb_logo_url(full_tmdb_item)
                            except Failed:
                                return None
                        return (tmdb_item.poster_url if is_poster else tmdb_item.backdrop_url) if tmdb_item else None

                    def _get_tvdb_image_url(image_config, is_poster=True, image_type=None):
                        if not image_config:
                            return None
                        try:
                            tvdb_item = tvdb_obj()
                            if image_type == "logo":
                                return tvdb_item.logo_url
                            if image_type == "square_art":
                                return tvdb_item.icon_url
                            return tvdb_item.poster_url if is_poster else tvdb_item.background_url
                        except Failed:
                            return None

                    def _get_external_image(image_config, is_poster=True, image_type=None, season=None, episode=None):
                        last_source = None
                        for source in _image_sources(image_config):
                            last_source = source
                            if source == "tvdb":
                                image_url = _get_tvdb_image_url(image_config, is_poster=is_poster, image_type=image_type)
                            elif source == "tmdb":
                                image_url = _get_tmdb_image_url(image_config, is_poster=is_poster, image_type=image_type)
                            elif source == "ytmusic":
                                try:
                                    image_url = self.config.YouTubeMusic.artist_image_url(item.title, background=not is_poster) if self.library.is_music and self.config.YouTubeMusic else None
                                except Exception as e:
                                    logger.warning(f"YouTube Music Warning: unable to fetch artwork for {item.title} ({type(e).__name__}); continuing with the next image source")
                                    image_url = None
                            elif source in ("server", "plex"):
                                source = "server"
                                artwork = image_type or ("poster" if is_poster else "background")
                                if {"poster": new_poster, "background": new_background, "logo": new_logo, "square_art": new_square_art}.get(artwork):
                                    return source, None
                                image_url = self.library.get_server_image(item, image_type=artwork)
                            else:
                                continue
                            if image_url:
                                return source, image_url
                        return last_source, None

                    def _show_level_image_update_enabled(image_config, level):
                        return image_config and image_config.get(level) and any(source != "tvdb" for source in _image_sources(image_config))

                    def _get_show_level_external_image(image_config, tmdb_url=None, is_poster=True, season=None, episode=None, target=None, asset=None):
                        last_source = None
                        for source in _image_sources(image_config):
                            last_source = source
                            if source == "tmdb":
                                image_url = tmdb_url if is_poster else None
                            elif source in ("server", "plex"):
                                source = "server"
                                if asset:
                                    return source, None
                                image_url = self.library.get_server_image(target, image_type="poster" if is_poster else "background")
                            else:
                                image_url = None
                            if image_url:
                                return source, image_url
                        return last_source, None

                    def _field_locked(field_name):
                        return any(f.name == field_name and f.locked for f in item.fields)

                    if self.library.mass_poster_update:
                        source = self.library.mass_poster_update["source"]
                        ignore_locked = self.library.mass_poster_update["ignore_locked"]
                        ignore_overlays = self.library.mass_poster_update.get("ignore_overlays")
                        thumb_locked = any(f.name == "thumb" and f.locked for f in item.fields)
                        has_overlay_label = self.library.item_has_overlay(item) if native else "Overlay" in [la.tag for la in self.library.item_labels(item)]
                        resolved_source, poster_url = _get_external_image(self.library.mass_poster_update, is_poster=True)

                        # Bypass ignore_locked and ignore_overlays checks if the source is "unlock" or "lock"
                        if source in ["unlock", "lock"] and len(_image_sources(self.library.mass_poster_update)) == 1:
                            result = self.library.poster_update(item, new_poster, tmdb=(resolved_source, poster_url))
                            record_image_operation(result, "Poster", "Item")
                        elif ignore_locked and thumb_locked:
                            # Skip processing if ignore_locked is True and thumb is locked
                            record_image_operation(("Reset", resolved_source, "Skipped"), "Poster", "Item")
                        elif ignore_overlays and has_overlay_label:
                            # Skip processing if ignore_overlays is True and Overlay label is found.
                            if new_poster or poster_url:
                                logger.info("Poster | Skipped because the item has an Overlay")
                            record_image_operation(("Reset", resolved_source, "Skipped"), "Poster", "Item")
                        else:
                            result = self.library.poster_update(item, new_poster, tmdb=(resolved_source, poster_url))
                            record_image_operation(result, "Poster", "Item")

                    if self.library.mass_background_update:
                        source = self.library.mass_background_update["source"]
                        ignore_locked = self.library.mass_background_update["ignore_locked"]
                        ignore_overlays = self.library.mass_background_update["ignore_overlays"]
                        art_locked = _field_locked("art")
                        resolved_source, background_url = _get_external_image(self.library.mass_background_update, is_poster=False)

                        if source in ["unlock", "lock"] and len(_image_sources(self.library.mass_background_update)) == 1:
                            result = self.library.background_update(item, new_background, tmdb=(resolved_source, background_url))
                            record_image_operation(result, "Background", "Item")

                        elif not (ignore_locked and art_locked):
                            result = self.library.background_update(item, new_background, tmdb=(resolved_source, background_url))
                            record_image_operation(result, "Background", "Item")
                        else:
                            record_image_operation(("Reset", resolved_source, "Skipped"), "Background", "Item")

                    if self.library.mass_logo_update:
                        source = self.library.mass_logo_update["source"]
                        ignore_locked = self.library.mass_logo_update["ignore_locked"]
                        logo_locked = _field_locked("clearLogo")  # Plex's Field name for the logo is "clearLogo", not "logo" - matches lockLogo()/unlockLogo()'s clearLogo.locked
                        resolved_source, logo_url = _get_external_image(self.library.mass_logo_update, is_poster=False, image_type="logo")
                        if (source in ["unlock", "lock"] and len(_image_sources(self.library.mass_logo_update)) == 1) or not (ignore_locked and logo_locked):
                            result = self.library.logo_update(item, new_logo, tmdb=(resolved_source, logo_url))
                            record_image_operation(result, "Logo", "Item")
                        else:
                            record_image_operation(("Reset", resolved_source, "Skipped"), "Logo", "Item")

                    if self.library.mass_square_art_update:
                        source = self.library.mass_square_art_update["source"]
                        ignore_locked = self.library.mass_square_art_update["ignore_locked"]
                        square_art_locked = _field_locked("squareArt")
                        resolved_source, square_art_url = _get_external_image(self.library.mass_square_art_update, is_poster=False, image_type="square_art")
                        if (source in ["unlock", "lock"] and len(_image_sources(self.library.mass_square_art_update)) == 1) or not (ignore_locked and square_art_locked):
                            if not new_square_art and not square_art_url and resolved_source == "tvdb" and "TVDb" in missing_provider_ids:
                                report_missing_id("Square Art", "TVDb")
                                result = ("Reset", resolved_source, "Missing")
                            else:
                                result = self.library.square_art_update(item, new_square_art, tmdb=(resolved_source, square_art_url))
                            record_image_operation(result, "Square Art", "Item")
                        else:
                            record_image_operation(("Reset", resolved_source, "Skipped"), "Square Art", "Item")

                    if (
                        self.library.is_show
                        and not isinstance(item, (Season, Episode))
                        and (
                            _show_level_image_update_enabled(self.library.mass_poster_update, "seasons")
                            or _show_level_image_update_enabled(self.library.mass_poster_update, "episodes")
                            or _show_level_image_update_enabled(self.library.mass_background_update, "seasons")
                            or _show_level_image_update_enabled(self.library.mass_background_update, "episodes")
                        )
                    ):
                        # Determine if any language override applies for season/episode TMDb fetches
                        _image_lang = None
                        if self.library.mass_poster_update and self.library.mass_poster_update.get("language") and "tmdb" in _image_sources(self.library.mass_poster_update):
                            _image_lang = self.library.mass_poster_update["language"]
                        elif self.library.mass_background_update and self.library.mass_background_update.get("language") and "tmdb" in _image_sources(self.library.mass_background_update):
                            _image_lang = self.library.mass_background_update["language"]

                        _orig_lang = self.config.TMDb.language
                        _orig_api_lang = self.config.TMDb.TMDb.language
                        if _image_lang:
                            self.config.TMDb.language = _image_lang
                            self.config.TMDb.TMDb.language = _image_lang

                        def update_child_image(kind, child, image, source, url, title):
                            options = self.library.mass_poster_update if kind == "poster" else self.library.mass_background_update
                            if native:
                                if kind == "poster" and options.get("ignore_overlays") and self.library.item_has_overlay(child):
                                    if image or url:
                                        logger.info(f"{title} Poster | Skipped because the item has an Overlay")
                                    return "Reset", source, "Skipped"
                                if options.get("ignore_locked") and any(field.locked and field.name == ("thumb" if kind == "poster" else "art") for field in child.fields):
                                    return "Reset", source, "Skipped"
                            method = self.library.poster_update if kind == "poster" else self.library.background_update
                            return method(child, image, tmdb=(source, url), title=title)

                        try:
                            real_show = None
                            try:
                                real_show = tmdb_item.load_show() if tmdb_item else None  # noqa
                            except Failed as e:
                                logger.error(e)
                            tmdb_season_numbers = {s.season_number for s in real_show.seasons} if real_show else set()
                            for season in self.library.query(item.seasons):
                                if native:
                                    season = self.library.reload(season)
                                tmdb_season = None
                                if tmdb_item and season.seasonNumber in tmdb_season_numbers:
                                    try:
                                        tmdb_season = self.config.TMDb.get_season(tmdb_item.tmdb_id, season.seasonNumber)
                                    except Failed:
                                        pass
                                if _show_level_image_update_enabled(self.library.mass_poster_update, "seasons") or _show_level_image_update_enabled(self.library.mass_background_update, "seasons"):
                                    try:
                                        season_poster, season_background, _, _, _, _ = self.library.find_item_assets(season, item_asset_directory=item_dir, folder_name=name)
                                    except Failed:
                                        season_poster = None
                                        season_background = None
                                    season_title = f"Season {season.seasonNumber:02}"
                                    tmdb_poster = tmdb_season.poster_url if tmdb_season else None
                                    if _show_level_image_update_enabled(self.library.mass_poster_update, "seasons"):
                                        resolved_source, resolved_url = _get_show_level_external_image(self.library.mass_poster_update, tmdb_url=tmdb_poster, is_poster=True, season=season.seasonNumber, target=season, asset=season_poster)
                                        result = update_child_image("poster", season, season_poster, resolved_source, resolved_url, season_title if season else None)
                                        record_image_operation(result, "Poster", "Season")
                                    if _show_level_image_update_enabled(self.library.mass_background_update, "seasons"):
                                        resolved_source, resolved_url = _get_show_level_external_image(self.library.mass_background_update, is_poster=False, season=season.seasonNumber, target=season, asset=season_background)
                                        result = update_child_image("background", season, season_background, resolved_source, resolved_url, season_title if season else None)
                                        record_image_operation(result, "Background", "Season")

                                if _show_level_image_update_enabled(self.library.mass_poster_update, "episodes") or _show_level_image_update_enabled(self.library.mass_background_update, "episodes"):
                                    tmdb_episodes = {}
                                    if tmdb_season:
                                        for episode in tmdb_season.episodes:
                                            episode._partial = False
                                            try:
                                                tmdb_episodes[episode.episode_number] = episode
                                            except NotFound:
                                                logger.error(f"TMDb Error: An Episode of Season {season.seasonNumber} was Not Found")

                                    for episode in self.library.query(season.episodes):
                                        try:
                                            episode = self.library.reload(episode)
                                        except Failed:
                                            logger.error(f"S{season.seasonNumber:02}E{episode.episodeNumber:02} Failed to Reload from Plex")
                                            continue
                                        if self.library.item_has_ignore_label(episode):
                                            logger.info(f"S{season.seasonNumber:02}E{episode.episodeNumber:02} Ignored by ignore_labels")
                                            continue
                                        try:
                                            episode_poster, episode_background, _, _, _, _ = self.library.find_item_assets(episode, item_asset_directory=item_dir, folder_name=name)
                                        except Failed:
                                            episode_poster = None
                                            episode_background = None
                                        episode_title = f"S{season.seasonNumber:02}E{episode.episodeNumber:02}"
                                        tmdb_poster = tmdb_episodes[episode.episodeNumber].still_url if episode.episodeNumber in tmdb_episodes else None
                                        if _show_level_image_update_enabled(self.library.mass_poster_update, "episodes"):
                                            resolved_source, resolved_url = _get_show_level_external_image(
                                                self.library.mass_poster_update, tmdb_url=tmdb_poster, is_poster=True, season=season.seasonNumber, episode=episode.episodeNumber, target=episode, asset=episode_poster
                                            )
                                            result = update_child_image("poster", episode, episode_poster, resolved_source, resolved_url, episode_title if episode else None)
                                            record_image_operation(result, "Poster", "Episode")
                                        if _show_level_image_update_enabled(self.library.mass_background_update, "episodes"):
                                            resolved_source, resolved_url = _get_show_level_external_image(
                                                self.library.mass_background_update, is_poster=False, season=season.seasonNumber, episode=episode.episodeNumber, target=episode, asset=episode_background
                                            )
                                            result = update_child_image("background", episode, episode_background, resolved_source, resolved_url, episode_title if episode else None)
                                            record_image_operation(result, "Background", "Episode")
                        finally:
                            if _image_lang:
                                self.config.TMDb.language = _orig_lang
                                self.config.TMDb.TMDb.language = _orig_api_lang

                episode_ops = [(self.library.mass_episode_audience_rating_update, "audienceRating"), (self.library.mass_episode_critic_rating_update, "rating"), (self.library.mass_episode_user_rating_update, "userRating")]

                if self.library.is_show and any([x is not None for x, _ in episode_ops]):

                    if any(["imdb" in x for x, _ in episode_ops if x]) and not imdb_id:
                        logger.info(f"No IMDb ID for: {item.title}")

                    if isinstance(item, Episode):
                        episode_items = [item]
                    else:
                        episode_items = self.library.cached_item_subitems(item, "episodes")
                    for ep in episode_items:
                        ep = self.library.reload(ep)
                        operation_items[ep.ratingKey] = ep
                        item_title = self.library.get_item_display_title(ep)
                        logger.info("")
                        logger.info(f"{item_title}")
                        if self.library.item_has_ignore_label(ep):
                            logger.info("Ignored by ignore_labels")
                            continue
                        item_edits = ""

                        for attribute, item_attr in episode_ops:
                            if attribute:
                                current = current_value(ep, item_attr) if native else getattr(ep, item_attr)
                                for option in attribute:
                                    if native and option == "clear":
                                        native_episode_clear_edits.setdefault(item_attr, []).append(ep)
                                        break
                                    if option in ["lock", "remove"]:
                                        if option == "remove" and current:
                                            if item_attr not in ep_remove_edits:
                                                ep_remove_edits[item_attr] = []
                                            ep_remove_edits[item_attr].append(ep)
                                            item_edits += f"\nRemove {name_display[item_attr]} (Batched)"
                                        elif item_attr not in locked_fields:
                                            if item_attr not in ep_lock_edits:
                                                ep_lock_edits[item_attr] = []
                                            ep_lock_edits[item_attr].append(ep)
                                            item_edits += f"\nLock {name_display[item_attr]} (Batched)"
                                        break
                                    elif option in ["unlock", "reset"]:
                                        if option == "reset" and current:
                                            if item_attr not in ep_reset_edits:
                                                ep_reset_edits[item_attr] = []
                                            ep_reset_edits[item_attr].append(ep)
                                            item_edits += f"\nReset {name_display[item_attr]} (Batched)"
                                        elif item_attr in locked_fields:
                                            if item_attr not in ep_unlock_edits:
                                                ep_unlock_edits[item_attr] = []
                                            ep_unlock_edits[item_attr].append(ep)
                                            item_edits += f"\nUnlock {name_display[item_attr]} (Batched)"
                                        break
                                    else:
                                        try:
                                            try:
                                                tmdb_item = None if option == "random" or option in BROWSER_RATING_FIELDS else tmdb_obj()
                                            except Failed:
                                                tmdb_item = None
                                            found_rating = None
                                            if option in BROWSER_RATING_FIELDS:
                                                found_rating = browser_rating_value(self.library, ep, option)
                                            elif str(option).startswith("plex"):
                                                ratings = self.library.get_ratings(ep)
                                                try:
                                                    found_rating = ratings[option]  # noqa
                                                except KeyError:
                                                    found_rating = None
                                            if option in BROWSER_RATING_FIELDS:
                                                pass
                                            elif option == "random":
                                                found_rating = _random_rating(current)
                                            elif tmdb_item and option == "tmdb":
                                                try:
                                                    found_rating = self.library.get_tmdb_episode(ep, tmdb_item.tmdb_id).vote_average  # noqa
                                                except Failed as er:
                                                    logger.error(er)
                                            elif imdb_id and option == "imdb":
                                                found_rating = self.config.IMDb.get_episode_rating(imdb_id, ep.seasonNumber, ep.episodeNumber, show_ids=self.library.imdb_map)
                                            elif option == "serializd":
                                                if not self.config.Serializd:
                                                    raise Failed("Serializd Error: Serializd is not configured")
                                                found_rating = self.config.Serializd.get_episode_rating(serializd_tmdb_id(), ep.seasonNumber, ep.episodeNumber)
                                            elif option == "serializd_user":
                                                if not self.config.Serializd:
                                                    raise Failed("Serializd Error: Serializd is not configured")
                                                found_rating = self.config.Serializd.get_episode_user_rating(serializd_tmdb_id(), ep.seasonNumber, ep.episodeNumber)
                                            elif option == "floppy":
                                                if not self.config.Floppy:
                                                    raise Failed
                                                show_tmdb_id = tmdb_item.tmdb_id if tmdb_item else tmdb_id
                                                found_rating = self.config.Floppy.get_rating(
                                                    "episode",
                                                    tmdb_id=show_tmdb_id,
                                                    tvdb_id=tvdb_id,
                                                    imdb_id=imdb_id,
                                                    season=ep.seasonNumber,
                                                    episode=ep.episodeNumber,
                                                )
                                            else:
                                                try:
                                                    found_rating = float(option)
                                                except ValueError:
                                                    pass
                                            if found_rating is None:
                                                logger.info(f"  No {option} {name_display[item_attr]} Found")
                                                raise Failed
                                            found_rating = _format_plex_rating(found_rating, option, name_display[item_attr])
                                            if str(current) != found_rating:
                                                if found_rating not in ep_rating_edits[item_attr]:
                                                    ep_rating_edits[item_attr][found_rating] = []
                                                ep_rating_edits[item_attr][found_rating].append(ep)
                                                item_edits += f"\n{name_display[item_attr]} (Batched) | {found_rating}"
                                            else:
                                                logger.info(f"{name_display[item_attr]} Unchanged | {current}")
                                            break
                                        except DatasetUnavailable:
                                            # An outage is not a missing rating, so the next source must not remove or replace this one.
                                            logger.info(f"  {name_display[item_attr]} Skipped | {option} is unavailable")
                                            break
                                        except Failed:
                                            continue

                        if len(item_edits) > 0:
                            logger.info(item_edits[1:].replace("(Batched)", "(Queued)") if native else item_edits[1:])
                        else:
                            logger.info("No Item Edits")

            if image_operation_counts:
                logger.info("")
                logger.separator("Image Operations Summary", space=False, border=False)
                logger.info("")
                logger.info("Operation | Source | Image      | Level   | Updated | Skipped | Missing | Failed")
                logger.info("----------|--------|------------|---------|---------|---------|---------|-------")
                for operation, source, image_type, level, updated, skipped, missing, failed in _image_operation_summary_rows(image_operation_counts):
                    logger.info(f"{operation:<9} | {source:<6} | {image_type:<10} | {level:<7} | {updated:>7} | {skipped:>7} | {missing:>7} | {failed:>6}")

            logger.info("")
            logger.separator("Metadata Updates" if native else "Plex Updates", space=False, border=False)
            logger.info("")

            epoch = datetime(1970, 1, 1)
            cache_evictions = set()

            def plex_update_in_batches(_edits, display_attr=None, out_type=None, tag_type=None, is_episode=None, evict_cache=False):
                _size = len(_edits.items())
                for j, (update_value, rating_keys) in enumerate(sorted(_edits.items()), 1):
                    update_attr = update_value if display_attr is None else name_display[display_attr] if display_attr in name_display else display_attr.capitalize()
                    if native:
                        update_items = rating_keys if is_episode else [operation_items[key] for key in rating_keys if key in operation_items]
                        action = "Queued" if isinstance(getattr(getattr(self.library, "client", None), "_metadata_write_queue", None), dict) else "Update"
                        logger.info(f"{self.library.server.type_label} {update_attr} {action} ({j}/{_size}): {len(update_items)} items")
                        for target in update_items:
                            try:
                                apply_edit(
                                    self.library,
                                    target,
                                    fields={update_value: None} if out_type else {display_attr: update_value} if not tag_type else None,
                                    tags={display_attr: (util.get_list(update_value), []) if tag_type == "add" else ([], util.get_list(update_value))} if tag_type else None,
                                    control=out_type,
                                )
                            except Failed as error:
                                logger.error(f"{self.library.server.type_label} Metadata Error: {target.title}: {error}")
                        continue
                    update_items = rating_keys if is_episode else self.library.load_list_from_cache(rating_keys)
                    if not update_items:
                        continue
                    total_update_items = len(update_items)
                    batch_size = self.library.plex_bulk_edit_batch_size if self.library.plex_bulk_edit_batch_size else total_update_items
                    num_batches = math.ceil(total_update_items / batch_size)
                    display_value = update_value if out_type is None else None
                    item_type_name = f"{'Episode' if is_episode else 'Movie' if self.library.is_movie else 'Show'}{'s' if total_update_items > 1 else ''}"
                    logger.info(
                        f"Plex {update_attr} Update ({j}/{_size}): "
                        f"{f'{out_type.capitalize()} ' if out_type else ''}"
                        f"{f'Adding {display_value} to ' if tag_type == 'add' else f'Removing {display_value} from ' if tag_type == 'remove' else ''}"
                        f"{total_update_items} {item_type_name}{'' if out_type or tag_type else f' updated to {display_value}'}"
                    )
                    for batch_num, batch_items in enumerate(_item_batches(update_items, batch_size), 1):
                        if num_batches > 1:
                            logger.info(f"    Processing Batch {batch_num}/{num_batches} {len(batch_items)} {item_type_name}")
                        self.library.Plex.batchMultiEdits(batch_items)
                        if display_attr == "addedAt":
                            update_date = datetime.strptime(update_value, "%Y-%m-%d")
                            try:
                                update_value = int(round(update_date.timestamp()))
                            except (TypeError, OSError):
                                offset = int(datetime(2000, 1, 1, tzinfo=timezone.utc).timestamp() - datetime(2000, 1, 1).timestamp())
                                update_value = int((update_date - epoch).total_seconds()) - offset
                        elif isinstance(update_value, datetime):
                            update_value = update_value.strftime("%Y-%m-%d")
                        if out_type is not None:
                            if out_type in ["remove", "reset"]:
                                self.library.Plex.editField(update_value, None, locked=out_type == "remove")
                            else:
                                self.library.Plex._edit(**{f"{update_value}.locked": 1 if out_type == "lock" else 0})
                        elif tag_type is not None:
                            self.library.Plex.editTags(display_attr, update_value, remove=tag_type == "remove")
                        else:
                            self.library.Plex.editField(display_attr, update_value)
                        self.library._save_multi_edits_with_retry()
                        if evict_cache:
                            for batch_item in batch_items:
                                cache_evictions.add(batch_item.ratingKey)

            def flush_combined_edits():
                # perf checklist item 17: merges items needing 2+ rating/genre/contentRating/date changes into one PUT instead of one per attribute type.
                merge_keys = [rk for rk, edit in combinable_edits.items() if len(edit.get("fields", {})) + (1 if "genre" in edit else 0) >= 2]
                if not merge_keys:
                    return
                merge_items = [operation_items[key] for key in merge_keys if key in operation_items] if native else self.library.load_list_from_cache(merge_keys)
                if not merge_items:
                    return
                item_type_name = f"{'Movie' if self.library.is_movie else 'Show'}{'s' if len(merge_items) > 1 else ''}"
                logger.info(f"{self.library.server.type_label if native else 'Plex'} Combined Update: {len(merge_items)} {item_type_name} with 2+ attribute types changed this run")
                if native:
                    for item in merge_items:
                        edit = combinable_edits[item.ratingKey]
                        try:
                            apply_edit(self.library, item, fields=edit.get("fields"), tags={"genre": edit["genre"]} if "genre" in edit else None)
                        except Failed as error:
                            logger.error(f"{self.library.server.type_label} Metadata Error: {item.title}: {error}")
                else:
                    for group in self.library._group_items_by_type(merge_items):
                        for item in group:
                            edit = combinable_edits[item.ratingKey]
                            self.library.Plex.batchMultiEdits([item])
                            for field, value in edit.get("fields", {}).items():
                                if field == "addedAt":
                                    update_date = datetime.strptime(value, "%Y-%m-%d")
                                    try:
                                        value = int(round(update_date.timestamp()))
                                    except (TypeError, OSError):
                                        offset = int(datetime(2000, 1, 1, tzinfo=timezone.utc).timestamp() - datetime(2000, 1, 1).timestamp())
                                        value = int((update_date - epoch).total_seconds()) - offset
                                self.library.Plex.editField(field, value)
                            if "genre" in edit:
                                genre_add, genre_remove = edit["genre"]
                                if genre_add:
                                    self.library.Plex.editTags("genre", genre_add, remove=False)
                                if genre_remove:
                                    self.library.Plex.editTags("genre", genre_remove, remove=True)
                            self.library._save_multi_edits_with_retry()
                            cache_evictions.add(item.ratingKey)
                # Purge merged items from the value-keyed dicts below so they aren't written twice.
                merge_key_set = set(merge_keys)
                purge_targets = [*rating_edits.values(), content_edits, date_edits["originallyAvailableAt"], date_edits["addedAt"], genre_edits["add"], genre_edits["remove"]]
                if native:
                    purge_targets.extend([studio_edits, original_title_edits])
                for edit_dict in purge_targets:
                    for value_key in list(edit_dict.keys()):
                        edit_dict[value_key] = [rk for rk in edit_dict[value_key] if rk not in merge_key_set]
                        if not edit_dict[value_key]:
                            del edit_dict[value_key]

            native_batch = getattr(type(self.library), "batch_metadata_updates", None) if native else None
            with native_batch(self.library) if callable(native_batch) else nullcontext():
                flush_combined_edits()

                if native:
                    plex_update_in_batches(native_clear_edits, out_type="clear")
                    plex_update_in_batches(native_episode_clear_edits, out_type="clear", is_episode=True)
                if native:
                    plex_update_in_batches(original_title_edits, "originalTitle")
                for tag_attribute, edit_dict in [("label", label_edits), ("genre", genre_edits)]:
                    for tag_operation, batch_edits in edit_dict.items():
                        plex_update_in_batches(batch_edits, display_attr=tag_attribute, tag_type=tag_operation, evict_cache=True)
                for item_attr, rt_edits in rating_edits.items():
                    plex_update_in_batches(rt_edits, display_attr=item_attr, evict_cache=True)
                plex_update_in_batches(content_edits, display_attr="contentRating", evict_cache=True)
                plex_update_in_batches(studio_edits, display_attr="studio", evict_cache=True)
                plex_update_in_batches(title_edits, display_attr="title", evict_cache=True)
                plex_update_in_batches(date_edits["originallyAvailableAt"], display_attr="originallyAvailableAt", evict_cache=True)
                plex_update_in_batches(date_edits["addedAt"], display_attr="addedAt", evict_cache=True)
                plex_update_in_batches(remove_edits, out_type="remove", evict_cache=True)
                plex_update_in_batches(reset_edits, out_type="reset", evict_cache=True)
                plex_update_in_batches(lock_edits, out_type="lock", evict_cache=True)
                plex_update_in_batches(unlock_edits, out_type="unlock", evict_cache=True)
                for item_attr, ep_edits in ep_rating_edits.items():
                    plex_update_in_batches(ep_edits, item_attr, is_episode=True, evict_cache=True)
                plex_update_in_batches(ep_remove_edits, out_type="remove", is_episode=True, evict_cache=True)
                plex_update_in_batches(ep_reset_edits, out_type="reset", is_episode=True, evict_cache=True)
                plex_update_in_batches(ep_lock_edits, out_type="lock", is_episode=True, evict_cache=True)
                plex_update_in_batches(ep_unlock_edits, out_type="unlock", is_episode=True, evict_cache=True)
            for rating_key in cache_evictions:
                self.library.cached_items.pop(rating_key, None)

            if self.library.Radarr and self.library.radarr_add_all_existing:
                logger.info("")
                logger.separator(f"Radarr Add All Existing: {len(radarr_adds)} Movies", space=False, border=False)
                logger.info("")
                try:
                    self.library.Radarr.add_tmdb(radarr_adds)
                except Failed as e:
                    logger.error(e)

            if self.library.Sonarr and self.library.sonarr_add_all_existing:
                logger.info("")
                logger.separator(f"Sonarr Add All Existing: {len(sonarr_adds)} Shows", space=False, border=False)
                logger.info("")
                try:
                    self.library.Sonarr.add_tvdb(sonarr_adds)
                except Failed as e:
                    logger.error(e)

            if self.library.Lidarr and self.library.Lidarr.add_existing and self.library.lidarr_add_all_existing:
                logger.info("")
                logger.separator(f"Lidarr Add All Existing: {len(lidarr_adds)} Artists", space=False, border=False)
                logger.info("")
                try:
                    self.library.Lidarr.add_artists(list(dict.fromkeys(lidarr_adds)))
                except Failed as e:
                    logger.error(e)

            logger.info("")

        if self.library.radarr_remove_by_tag:
            logger.info("")
            logger.separator(f"Radarr Remove {len(self.library.radarr_remove_by_tag)} Movies with Tags: {', '.join(self.library.radarr_remove_by_tag)}", space=False, border=False)
            logger.info("")
            try:
                self.library.Radarr.remove_all_with_tags(self.library.radarr_remove_by_tag)
            except Failed as e:
                logger.error(e)
        if self.library.sonarr_remove_by_tag:
            logger.info("")
            logger.separator(f"Sonarr Remove {len(self.library.sonarr_remove_by_tag)} Shows with Tags: {', '.join(self.library.sonarr_remove_by_tag)}", space=False, border=False)
            logger.info("")
            try:
                self.library.Sonarr.remove_all_with_tags(self.library.sonarr_remove_by_tag)
            except Failed as e:
                logger.error(e)
        if self.library.lidarr_remove_by_tag:
            logger.info("")
            logger.separator(f"Lidarr Remove Artists with Tags: {', '.join(self.library.lidarr_remove_by_tag)}", space=False, border=False)
            logger.info("")
            self.library.Lidarr.remove_all_with_tags(self.library.lidarr_remove_by_tag)

        if self.library.delete_collections or self.library.show_unmanaged or self.library.show_unconfigured or self.library.assets_for_all or self.library.mass_collection_mode:
            logger.info("")
            logger.separator("Collection Operations", space=False, border=False)
            logger.info("")

            if self.library.delete_collections:
                logger.info("")
                logger.separator("Deleting Collections", space=False, border=False)
                logger.info("")

            less = self.library.delete_collections["less"] if self.library.delete_collections and self.library.delete_collections["less"] is not None else None
            managed = self.library.delete_collections["managed"] if self.library.delete_collections else None
            configured = self.library.delete_collections["configured"] if self.library.delete_collections else None
            ignore_smart = self.library.delete_collections["ignore_empty_smart_collections"] if self.library.delete_collections else True
            configured_names = set(self.library.collection_names)
            if configured is not None:
                configured_names = self._configured_collection_names()

            unmanaged_collections = []
            unconfigured_collections = []
            # On Jellyfin and Emby every library lists every collection. collection_belongs_to_other_libraries reads the collection's members,
            # so it runs only when the answer changes what happens to the collection.
            lists_used = self.library.show_unmanaged or self.library.show_unconfigured or self.library.assets_for_all_collections or self.library.mass_collection_mode
            browser_collections = getattr(getattr(self.library, "server", None), "type_name", None) in ("jellyfin", "emby")
            # Native listings include tags and counts. Refresh once after any
            # membership edits, rather than reloading every collection.
            if browser_collections and less in (None, "all"):
                all_collections = self.library.get_all_collections(load=True, include_counts=False)
            else:
                all_collections = self.library.get_all_collections(load=True) if browser_collections else self.library.get_all_collections()
            for i, col in enumerate(all_collections, 1):
                logger.ghost(f"Reading Collection: {i}/{len(all_collections)} {col.title}")
                try:
                    if not browser_collections:
                        col = self.library.reload(col, force=True)
                except (CollectionNotFound, NotFound) as e:
                    logger.warning(f"Collection Warning: Skipping {col.title}; collection no longer exists. {e}")
                    continue
                labels = [la.tag for la in self.library.item_labels(col)] if self.library.supports(Capability.GET_ITEM_LABELS) else []

                if should_be_deleted(col, labels, configured, managed, None if col.smart and ignore_smart else less):
                    if self.library.collection_belongs_to_other_libraries(col):
                        continue
                    try:
                        # False: a Jellyfin or Emby collection kept for another library's items, which delete_collection logs.
                        if self.library.delete_collection(col) is not False:
                            logger.info(f"{col.title} Deleted")
                    except Failed as e:
                        logger.error(e)
                else:
                    unmanaged = "PMM" not in labels and "Kometa" not in labels
                    unconfigured = not self._collection_title_configured(col.title, configured_names)
                    if (unmanaged or unconfigured) and lists_used and self.library.collection_belongs_to_other_libraries(col):
                        continue
                    if unmanaged:
                        unmanaged_collections.append(col)
                    if unconfigured:
                        unconfigured_collections.append(col)

            if self.library.show_unmanaged and len(unmanaged_collections) > 0:
                logger.info("")
                logger.separator(f"Unmanaged Collections in {self.library.name} Library", space=False, border=False)
                logger.info("")
                for col in unmanaged_collections:
                    logger.info(col.title)
                logger.info("")
                logger.info(f"{len(unmanaged_collections)} Unmanaged Collection{'s' if len(unmanaged_collections) > 1 else ''}")
            elif self.library.show_unmanaged:
                logger.info("")
                logger.separator(f"No Unmanaged Collections in {self.library.name} Library", space=False, border=False)
                logger.info("")

            if self.library.show_unconfigured and len(unconfigured_collections) > 0:
                logger.info("")
                logger.separator(f"Unconfigured Collections in {self.library.name} Library", space=False, border=False)
                logger.info("")
                for col in unconfigured_collections:
                    logger.info(col.title)
                logger.info("")
                logger.info(f"{len(unconfigured_collections)} Unconfigured Collection{'s' if len(unconfigured_collections) > 1 else ''}")
            elif self.library.show_unconfigured:
                logger.info("")
                logger.separator(f"No Unconfigured Collections in {self.library.name} Library", space=False, border=False)
                logger.info("")

            if self.library.assets_for_all_collections and len(unconfigured_collections) > 0:
                logger.info("")
                logger.separator(f"Unconfigured Collection Assets Check for {self.library.name} Library", space=False, border=False)
                logger.info("")
                for col in unconfigured_collections:
                    try:
                        poster, background, logo, square_art, item_dir, name = self.library.find_item_assets(col)
                        if poster or background or logo or square_art:
                            self.library.upload_images(col, poster=poster, background=background, logo=logo, square_art=square_art)
                        elif self.library.show_missing_assets:
                            directories = item_dir or "', '".join(self.library.collection_asset_directory or self.library.asset_directory)
                            logger.warning(f"Asset Warning: No poster or background found in an assets folder for '{name}' [{directories}]")
                    except Failed as e:
                        logger.warning(e)

            if self.library.mass_collection_mode:
                logger.info("")
                logger.separator(f"Unconfigured Mass Collection Mode to {self.library.mass_collection_mode} for {self.library.name} Library", space=False, border=False)
                logger.info("")
                for col in unconfigured_collections:
                    if int(col.collectionMode) not in plex.collection_mode_keys or plex.collection_mode_keys[int(col.collectionMode)] != self.library.mass_collection_mode:
                        self.library.collection_mode_query(col, self.library.mass_collection_mode)
                        logger.info(f"{col.title} Collection Mode Updated")

        if self.library.metadata_backup and native:
            backup_metadata(self.config, self.library, logger)
        if self.library.metadata_backup and not native:
            logger.info("")
            logger.separator(f"Metadata Backup for {self.library.name} Library", space=False, border=False)
            logger.info("")
            logger.info(f"Metadata Backup Path: {self.library.metadata_backup['path']}")
            logger.info("")
            yaml = None
            if os.path.exists(self.library.metadata_backup["path"]):
                try:
                    yaml = self.config.Requests.file_yaml(self.library.metadata_backup["path"])
                except Failed as e:
                    logger.error(e)
                    filename, file_extension = os.path.splitext(self.library.metadata_backup["path"])
                    i = 1
                    while os.path.exists(f"{filename}{i}{file_extension}"):
                        i += 1
                    os.rename(self.library.metadata_backup["path"], f"{filename}{i}{file_extension}")
                    logger.error(f"Backup failed to load saving copy to {filename}{i}{file_extension}")
            if not yaml:
                yaml = self.config.Requests.file_yaml(self.library.metadata_backup["path"], create=True)
            if "metadata" not in yaml.data or not isinstance(yaml.data["metadata"], dict):
                yaml.data["metadata"] = {}
            special_names = {}
            for mk, mv in yaml.data["metadata"].items():
                if mv and "title" in mv:
                    special_names[mv["title"]] = mk
                    if "year" in mv:
                        special_names[f"{mv['title']} ({mv['year']})"] = mk
            items = self.library.get_all(load=True)
            total_items = len(items)
            titles = []
            year_titles = []
            for item in items:
                titles.append(item.title)
                if isinstance(item, (Movie, Show)):
                    year_titles.append(f"{item.title} ({item.year})")
            for i, item in enumerate(items, 1):
                logger.ghost(f"({i}/{total_items}) {item.title}")
                map_key, attrs = self.library.get_locked_attributes(item, titles, year_titles)
                if map_key in special_names:
                    map_key = special_names[map_key]
                og_dict = yaml.data["metadata"][map_key] if map_key in yaml.data["metadata"] and yaml.data["metadata"][map_key] and isinstance(yaml.data["metadata"][map_key], dict) else {}
                if attrs or (self.library.metadata_backup["add_blank_entries"] and not og_dict):

                    def loop_dict(looping, dest_dict):
                        if not looping:
                            return None
                        for lk, lv in looping.items():
                            if isinstance(lv, dict) and lk in dest_dict and dest_dict[lk] and isinstance(dest_dict[lk], dict):
                                dest_dict[lk] = loop_dict(lv, dest_dict[lk])
                            else:
                                dest_dict[lk] = lv
                        return dest_dict

                    yaml.data["metadata"][map_key] = loop_dict(attrs, og_dict)
            logger.exorcise()
            yaml.save()
            logger.info(f"{len(yaml.data['metadata'])} {self.library.type}{'s' if len(yaml.data['metadata']) > 1 else ''} Backed Up")

        if self.library.unused_assets_report:
            if target_keys is not None:
                logger.info("")
                logger.info("Unused Assets Report skipped: targeted runs only load some items")
            else:
                run_unused_assets_report(self.config, self.library, lambda lib: lib.Operations._configured_collection_names(for_assets=True), logger)

        operation_run_time = str(datetime.now() - operation_start).split(".")[0]
        logger.info("")
        logger.separator(f"Finished {self.library.name} Library Operations\nOperations Run Time: {operation_run_time}")
        return operation_run_time
