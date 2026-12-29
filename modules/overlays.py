import filecmp
import os
import re
import shutil
from datetime import datetime

from num2words import num2words
from PIL import Image, ImageFilter
from plexapi.exceptions import BadRequest
from plexapi.video import Episode, Season

from modules import overlay, plex, timings, util
from modules.builder import CollectionBuilder, prefetch_gather_ids
from modules.util import Failed, FilterFailed, NoItemsFound, NotScheduled, OverlayError, PosterHasOverlay

logger = util.logger


def overlay_change_reason(cached_state, current_hashes, updated_names=(), has_overlay=True):
    """Return the render reason, preserving removal and overlay ordering priorities."""
    reason = "" if has_overlay else "No Overlay Label"
    if not reason:
        for name in cached_state:
            if name not in current_hashes:
                reason = f"Overlay Removed: {name}"
    if not reason:
        for name, current_hash in current_hashes.items():
            if name not in cached_state:
                reason = f"New Overlay: {name}"
            elif cached_state[name][0] != current_hash:
                reason = f"Overlay Changed: {name}"
            elif name in updated_names:
                reason = f"Overlay Image Updated: {name}"
    return reason


def overlay_text_change(cached_state, current_texts):
    """Return the render reason when a text overlay would now show different text than it was last rendered with.

    current_texts maps each text overlay whose text is built from item values to the text it would show now, or None when a value it needs can't be found.
    """
    reason = ""
    for name, text in current_texts.items():
        if name in cached_state and cached_state[name][1] != text:
            reason = f"Overlay Text Changed: {name} from {cached_state[name][1]} to {text}"
    return reason


def write_overlay_state(cache, rating_key, state_table, current_hashes, current_texts):
    """Replace saved state with each overlay's definition and the text it shows.

    A text overlay whose value couldn't be found is saved without text, so it's rendered again as soon as the value is found, and not on every run until then.
    """
    cache.delete_overlay_state(rating_key, state_table)
    for name, definition_hash in current_hashes.items():
        cache.update_overlay_state(rating_key, name, state_table, definition_hash, current_texts.get(name))


class Overlays:
    def __init__(self, config, library):
        self.config = config
        self.cache = self.config.Cache
        self.library = library
        self.overlays = []

    def _overlay_text(self, item, item_title, text_overlay):
        """Return the text a text overlay shows for item. Raises Failed when a value it needs can't be found."""
        full_text = text_overlay.name[5:-1]
        for format_var in overlay.vars_by_type[text_overlay.level]:
            if f"<<{format_var}" in full_text and format_var == "originally_available[":
                mod = re.search("<<originally_available\\[(.+)]>>", full_text).group(1)  # type: ignore[union-attr]
                format_var = "originally_available"
            elif f"<<{format_var}>>" in full_text and format_var.endswith(tuple(m for m in overlay.double_mods)):
                mod = format_var[-2:]
                format_var = format_var[:-2]
            elif f"<<{format_var}>>" in full_text and format_var.endswith(tuple(m for m in overlay.single_mods)):
                mod = format_var[-1]
                format_var = format_var[:-1]
            elif f"<<{format_var}>>" in full_text:
                mod = ""
            else:
                continue
            if format_var == "show_title":
                actual_attr = "parentTitle" if text_overlay.level == "season" else "grandparentTitle"
            elif format_var in plex.attribute_translation:
                actual_attr = plex.attribute_translation[format_var]
            else:
                actual_attr = format_var
            if format_var == "bitrate":
                rates = []
                for value in self.library.overlay_bitrates(item):
                    if value is None or isinstance(value, bool):
                        continue
                    try:
                        current = int(value)
                    except (TypeError, ValueError, OverflowError):
                        continue
                    if current >= 0:
                        rates.append(current)
                if not rates:
                    raise OverlayError(f"Overlay Warning: No 'bitrate' found for '{item_title}'")
                actual_value = max(rates) if mod == "H" else min(rates) if mod == "L" else rates[0]
            elif format_var == "versions":
                actual_value = self.library.overlay_version_count(item)
                if actual_value is None:
                    raise OverlayError(f"Overlay Warning: No 'versions' found for '{item_title}'")
            elif format_var == "season_title":
                actual_value = self.library.overlay_season_title(item)
                if not actual_value:
                    raise OverlayError(f"Overlay Warning: No 'season_title' found for '{item_title}'")
            elif format_var in overlay.rating_sources:
                found_rating = None
                try:
                    found_rating = self.library.fetch_overlay_value(item, format_var)
                except Failed as err:
                    logger.error(err)
                if found_rating is not None:
                    actual_value = found_rating
                    logger.trace(f"{format_var}: {actual_value}")
                else:
                    raise OverlayError(f"Overlay Warning: No '{format_var}' found for '{item_title}'")
            elif format_var == "runtime" and text_overlay.level in ["show", "season", "artist", "album"]:
                duration = getattr(item, "duration", None)
                if duration:
                    actual_value = duration
                else:
                    with timings.track("overlay_runtime_lookup", library=self.library.name):
                        sub_items = self.library.cached_item_subitems(item, "episodes") if text_overlay.level in ["show", "season"] else self.library.cached_item_subitems(item, "tracks")
                        sub_items = [ep.duration for ep in sub_items if hasattr(ep, "duration") and ep.duration]  # type: ignore[union-attr]
                    if not sub_items:
                        raise OverlayError(f"Overlay Warning: No 'runtime' found for '{item_title}'")
                    actual_value = sum(sub_items) / len(sub_items)
            elif format_var == "total_runtime":
                with timings.track("overlay_runtime_lookup", library=self.library.name):
                    sub_items = self.library.cached_item_subitems(item, "episodes") if text_overlay.level in ["show", "season"] else self.library.cached_item_subitems(item, "tracks")
                    sub_items = [ep.duration for ep in sub_items if hasattr(ep, "duration") and ep.duration]  # type: ignore[union-attr]
                if not sub_items:
                    raise OverlayError(f"Overlay Warning: No 'total_runtime' found for '{item_title}'")
                actual_value = sum(sub_items)
            else:
                actual_value = getattr(item, actual_attr, None)
                if actual_value is None:
                    raise OverlayError(f"Overlay Error: No '{full_text}' found")
            sub_value = None
            if format_var == "originally_available":
                if mod:
                    sub_value = "<<originally_available\\[(.+)]>>"
                    final_value = actual_value.strftime(mod)  # type: ignore[union-attr]
                else:
                    final_value = actual_value.strftime("%Y-%m-%d")  # type: ignore[union-attr]
            elif format_var in ["runtime", "total_runtime"]:
                if mod == "H":
                    final_value = int((actual_value / 60000) // 60)  # type: ignore[operator]
                elif mod == "M":
                    final_value = int((actual_value / 60000) % 60)  # type: ignore[operator]
                else:
                    final_value = int(actual_value / 60000)  # type: ignore[operator]
            elif mod == "%":
                final_value = int(float(actual_value) * 10)  # type: ignore[arg-type]
            elif mod == "#":
                actual_value = f"{float(actual_value):.1f}"  # type: ignore[arg-type]
                final_value = actual_value[:-2] if actual_value.endswith(".0") else actual_value
            elif mod == "/":
                final_value = f"{float(actual_value) / 2:.1f}"  # type: ignore[arg-type]
            elif mod == "W":
                final_value = num2words(int(actual_value))  # type: ignore[arg-type]
            elif mod == "WU":
                final_value = num2words(int(actual_value)).upper()  # type: ignore[arg-type]
            elif mod == "WL":
                final_value = num2words(int(actual_value)).lower()  # type: ignore[arg-type]
            elif mod == "0":
                final_value = f"{int(actual_value):02}"  # type: ignore[arg-type]
            elif mod == "00":
                final_value = f"{int(actual_value):03}"  # type: ignore[arg-type]
            elif mod == "U":
                final_value = str(actual_value).upper()
            elif mod == "L":
                final_value = str(actual_value).lower()
            elif mod == "P":
                final_value = str(actual_value).title()
            elif format_var in overlay.rating_sources:
                final_value = f"{float(actual_value):.1f}"  # type: ignore[arg-type]
            else:
                final_value = actual_value
            if sub_value:
                full_text = re.sub(sub_value, str(final_value), full_text)
            else:
                full_text = full_text.replace(f"<<{format_var}{mod}>>", str(final_value))
        return str(full_text)

    def _scan_overlay_backup_extensions(self):
        # Snapshots the backup folder once instead of up to 3 os.path.exists() calls per item in run_overlays - exact-case match, not lower()'d, to match os.path.exists()'s behavior on a case-sensitive filesystem.
        extensions_by_ratingkey = {}
        for fname in os.listdir(self.library.overlay_backup):
            stem, ext = os.path.splitext(fname)
            if ext in (".png", ".jpg", ".webp"):
                extensions_by_ratingkey.setdefault(stem, set()).add(ext)
        return extensions_by_ratingkey

    def _back_up_asset(self, item, location):
        """Keep a copy of an asset poster as the item's original-poster backup.

        On a server without labels the backup is the only thing that marks an item as having overlays.
        """
        key = str(item.ratingKey)
        # The backup scan only recognizes these three extensions; Pillow reads the image by content.
        ext = os.path.splitext(location)[1].lower()
        ext = ext if ext in (".png", ".webp") else ".jpg"
        target = os.path.join(self.library.overlay_backup, f"{key}{ext}")
        existing = self._overlay_backup_extensions.get(key, set())
        try:
            if ext not in existing or not filecmp.cmp(location, target, shallow=False):
                temporary = f"{target}.refresh"
                shutil.copyfile(location, temporary)
                os.replace(temporary, target)
            for old_ext in existing - {ext}:
                os.remove(os.path.join(self.library.overlay_backup, f"{key}{old_ext}"))
        except OSError as e:
            raise Failed(f"  Overlay Error: Could not back up the asset poster: {e}") from e
        self._overlay_backup_extensions[key] = {ext}

    @staticmethod
    def _clean_backup(path):
        """Return the backup saved at ``path`` (without its extension), or None if there isn't one or it has overlays itself."""
        for ext in (".png", ".jpg", ".webp"):
            backup = f"{path}{ext}"
            if os.path.isfile(backup):
                try:
                    with Image.open(backup) as image:
                        overlaid = image.getexif().get(0x04BC) == "overlay"
                except OSError as e:
                    # It may still be the only copy of the original, so never replace it.
                    raise Failed(f"Could not read the original-poster backup '{backup}': {e}") from e
                if not overlaid:
                    return backup
        return None

    def _save_original(self, item, url):
        """Download an item's clean poster as its backup.

        If the poster already has overlays and ``replace_overlaid_posters`` is set, use the item's existing backup.
        Only an item without one gets a replacement from those sources, tried in order.
        """
        path = os.path.join(self.library.overlay_backup, f"{item.ratingKey}")
        try:
            return self.library.check_image_for_overlay(url, path)
        except PosterHasOverlay:
            sources = getattr(self.library, "replace_overlaid_posters", None)
            if not sources:
                raise
        existing = self._clean_backup(path)
        if existing:
            logger.info("  Poster already had an Overlay; using the existing original-poster backup")
            return existing
        for source in sources:
            name = "TMDb" if source == "tmdb" else getattr(getattr(self.library, "server", None), "type_label", "Plex")
            try:
                original = self.library.check_image_for_overlay(self.library.item_posters(item, providers=[source]), path)
            except Failed as e:
                logger.debug(f"  No replacement poster from {name}: {e}")
                continue
            logger.info(f"  Poster already had an Overlay; replaced with a poster from {name}")
            return original
        raise PosterHasOverlay("This item's poster already has an Overlay, and 'replace_overlaid_posters' found no poster without one. Choose a poster without overlays for it.")

    def _prefetch_mdblist(self, key_to_overlays, properties):
        items = []
        for item, over_names in key_to_overlays.values():
            variables = sorted({variable for over_name in over_names for variable in properties[over_name].variables if variable.startswith("mdb")})
            if not variables:
                continue
            if self.cache:
                needs_fetch = False
                for variable in variables:
                    cached_value, expired = self.cache.query_overlay_value_cache(self.library.overlay_cache_key(item), variable)
                    if cached_value is None or expired:
                        needs_fetch = True
                        break
                if not needs_fetch:
                    continue
            items.append(item)
        if items:
            self.library.prefetch_mdblist(items)

    def _prefetch_imdb_ratings(self, key_to_overlays, properties):
        """Batch IMDb ratings for overlay items that were not in the library preload."""
        items = []
        for item, over_names in key_to_overlays.values():
            if not any("imdb_rating" in getattr(properties.get(over_name), "variables", ()) for over_name in over_names):
                continue
            if self.cache:
                cached_value, expired = self.cache.query_overlay_value_cache(item.ratingKey, "imdb_rating")
                if cached_value is not None and not expired:
                    continue
            items.append(item)
        if items:
            self.library.prefetch_imdb(items, ratings=True)

    def run_overlays(self, target_keys=None):
        self.library.parent_items = {}
        try:
            return self._run_overlays(target_keys=target_keys)
        finally:
            self.library.parent_items = None

    def _run_overlays(self, target_keys=None):
        self.library._overlay_value_misses = set()
        overlay_start = datetime.now()
        logger.info("")
        logger.separator(f"{self.library.name} Library Overlays")
        logger.info("")
        os.makedirs(self.library.overlay_backup, exist_ok=True)
        self._overlay_backup_extensions = self._scan_overlay_backup_extensions()

        key_to_overlays = {}
        properties = {}
        if not self.library.remove_overlays:
            key_to_overlays, properties = self.compile_overlays(target_keys=target_keys)
            self._prefetch_mdblist(key_to_overlays, properties)
            self._prefetch_imdb_ratings(key_to_overlays, properties)
        ignore_list = [rk for rk in key_to_overlays]

        uses_labels = getattr(self.library, "uses_overlay_labels", True) is not False
        if callable(getattr(type(self.library), "get_legacy_overlay_labels", None)):
            old_overlays = self.library.get_legacy_overlay_labels()
        else:
            old_overlays = [la for la in self.library.Plex.listFilterChoices("label") if str(la.title).lower().endswith(" overlay")] if uses_labels else []
        if old_overlays:
            logger.separator(f"Removing Old Overlays for the {self.library.name} Library")
            logger.info("")
            for old_overlay in old_overlays:
                label_items = self.get_overlay_items(label=old_overlay, target_keys=target_keys)
                if label_items:
                    logger.info("")
                    logger.separator(f"Removing {old_overlay.title}")
                    logger.info("")
                    for i, item in enumerate(label_items, 1):
                        item_title = self.library.get_item_display_title(item)
                        logger.ghost(f"Restoring {old_overlay.title}: {i}/{len(label_items)} {item_title}")
                        self.remove_overlay(item, item_title, old_overlay.title, [os.path.join(self.library.overlay_folder, old_overlay.title[:-8], f"{item.ratingKey}.png")])
            logger.info("")

        remove_overlays = self.get_overlay_items(ignore=ignore_list, target_keys=target_keys)
        if self.library.is_show:
            remove_overlays.extend(self.get_overlay_items(libtype="episode", ignore=ignore_list, target_keys=target_keys))
            remove_overlays.extend(self.get_overlay_items(libtype="season", ignore=ignore_list, target_keys=target_keys))
        elif self.library.is_music:
            remove_overlays.extend(self.get_overlay_items(libtype="album", ignore=ignore_list, target_keys=target_keys))

        if remove_overlays:
            logger.separator(f"Removing {'All ' if self.library.remove_overlays else ''}Overlays for the {self.library.name} Library")
            with self.library.batch_overlay_removal():
                for i, item in enumerate(remove_overlays, 1):
                    item_title = self.library.get_item_display_title(item)
                    logger.ghost(f"Restoring: {i}/{len(remove_overlays)} {item_title}")
                    self.remove_overlay(
                        item,
                        item_title,
                        "Overlay",
                        [os.path.join(self.library.overlay_backup, f"{item.ratingKey}.png"), os.path.join(self.library.overlay_backup, f"{item.ratingKey}.jpg"), os.path.join(self.library.overlay_backup, f"{item.ratingKey}.webp")],
                    )
            logger.exorcise()
        else:
            logger.separator(f"No Overlays to Remove for the {self.library.name} Library")
        logger.info("")
        if not self.library.remove_overlays:
            logger.separator(f"{'Re-' if self.library.reapply_overlays else ''}Applying Overlays for the {self.library.name} Library")
            logger.info("")

            total_keys = len(key_to_overlays)
            # Plain attribute (not a `with` block, to avoid re-indenting ~370 lines) tagging every network call in this loop with this library, for per-library cost in timings-*.json.
            timings.registry.library_ctx = self.library.name
            # Items freshly composed this run - flushed every plex_bulk_edit_batch_size items (if set), else once at the end.
            overlay_label_items = []
            # Pre-warms reload data for every item in this overlay pass in batched requests instead of one per item - see plex.py's bulk_reload().
            # Native poster identities must be current here; other bulk-reload
            # callers can still reuse their cached metadata.
            force_reload = self.library.reapply_overlays or getattr(self.library, "overlay_requires_fresh_metadata", False) is True
            self.library.bulk_reload([item for item, _ in key_to_overlays.values()], force=force_reload)
            for i, (over_key, (item, over_names)) in enumerate(sorted(key_to_overlays.items(), key=lambda io: self.library.get_item_display_title(io[1][0], sort=True)), 1):
                item_title = self.library.get_item_display_title(item)

                try:
                    logger.ghost(f"Overlaying: ({i}/{total_keys}) {item_title}")
                    image_compare = None
                    cached_state = {}
                    poster = None
                    if self.cache:
                        _, image_compare = self.cache.query_overlay_poster(item.ratingKey, f"{self.library.image_table_name}_overlays")
                        cached_state = self.cache.query_overlay_state(item.ratingKey, f"{self.library.image_table_name}_overlay_state")
                    with timings.track("overlay_item_reload", library=self.library.name):
                        self.library.reload(item, force=self.library.reapply_overlays)
                    has_overlay = any([item_tag.tag.lower() == "overlay" for item_tag in self.library.item_labels(item)]) if uses_labels else bool(self._overlay_backup_extensions.get(str(item.ratingKey)))
                    if getattr(self.library, "overlay_backup_fallback", False) is True:
                        has_overlay = has_overlay or bool(self._overlay_backup_extensions.get(str(item.ratingKey)))

                    current_hashes = {properties[ov].mapping_name: properties[ov].get_overlay_compare() for ov in over_names}
                    blur_num = 0
                    applied_names = []
                    queue_overlays = {}
                    for over_name in over_names:
                        current_overlay = properties[over_name]
                        if current_overlay.name.startswith("blur"):
                            logger.info(over_name)
                            blur_test = int(re.search("\\(([^)]+)\\)", current_overlay.name).group(1))  # type: ignore[union-attr]
                            if blur_test > blur_num:
                                blur_num = blur_test
                        elif current_overlay.queue_name:
                            if current_overlay.queue not in queue_overlays:
                                queue_overlays[current_overlay.queue] = {}
                            if current_overlay.weight in queue_overlays[current_overlay.queue]:
                                raise OverlayError("Overlay Error: Overlays in a queue cannot have the same 'weight' value")
                            queue_overlays[current_overlay.queue][current_overlay.weight] = over_name
                        else:
                            applied_names.append(over_name)

                    updated_names = {properties[name].mapping_name for name in over_names if properties[name].updated}
                    overlay_change = overlay_change_reason(cached_state, current_hashes, updated_names, has_overlay)

                    try:
                        poster, background, logo, square_art, item_dir, name = self.library.find_item_assets(item)
                        if not poster and self.library.assets_for_all:
                            if (
                                (isinstance(item, Episode) and self.library.show_missing_episode_assets)
                                or (isinstance(item, Season) and self.library.show_missing_season_assets)
                                or (not isinstance(item, (Episode, Season)) and self.library.show_missing_assets)
                            ):
                                paths = self.library.asset_search_paths(item, item_dir, name)
                                if self.library.asset_folders:
                                    logger.warning(f"Asset Warning: No poster found for '{item_title}' in the assets folder '{item_dir}' [{paths}]")
                                else:
                                    logger.warning(f"Asset Warning: No poster '{name}' found in the assets folders [{paths}]")
                        if background:
                            self.library.upload_images(item, background=background)
                        if logo:
                            self.library.upload_images(item, logo=logo)
                        if square_art:
                            self.library.upload_images(item, square_art=square_art)
                    except Failed as e:
                        if self.library.assets_for_all and self.library.show_missing_assets:
                            logger.warning(e)

                    has_original = None
                    new_backup = None
                    changed_image = False
                    if poster:
                        if image_compare and str(poster.compare) != str(image_compare):
                            changed_image = True
                        if uses_labels:
                            for ext in self._overlay_backup_extensions.pop(str(item.ratingKey), set()):
                                os.remove(os.path.join(self.library.overlay_backup, f"{item.ratingKey}{ext}"))
                        else:
                            self._back_up_asset(item, poster.location)
                    elif has_overlay:
                        existing_exts = self._overlay_backup_extensions.get(str(item.ratingKey), set())
                        if ".png" in existing_exts:
                            has_original = os.path.join(self.library.overlay_backup, f"{item.ratingKey}.png")
                        elif ".jpg" in existing_exts:
                            has_original = os.path.join(self.library.overlay_backup, f"{item.ratingKey}.jpg")
                        elif ".webp" in existing_exts:
                            has_original = os.path.join(self.library.overlay_backup, f"{item.ratingKey}.webp")
                        if self.library.reset_overlays:
                            reset_list = self.library.reset_overlays
                        elif has_original is None and not self.library.reset_overlays:
                            reset_list = ["plex", "tmdb"]
                        else:
                            reset_list = []
                        try:
                            with timings.track("overlay_fetch", library=self.library.name):
                                new_backup = self.library.item_posters(item, providers=reset_list)
                        except Failed as e:
                            if any(r in reset_list for r in ["plex", "tmdb"]):
                                logger.error(e)
                    else:
                        new_backup = item.posterUrl
                    logger.info("")
                    logger.info(f"({i}/{len(key_to_overlays)}) {item_title}")
                    current_texts = {}
                    variable_texts = {}
                    for over_name in over_names:
                        text_overlay = properties[over_name]
                        if text_overlay.name.startswith("text"):
                            try:
                                text = self._overlay_text(item, item_title, text_overlay)
                            except Failed as e:
                                logger.warning(f"  {e}")
                                text = None
                            current_texts[text_overlay.mapping_name] = text
                            # A fixed text is part of the overlay's definition, so the definition hash already catches a change to it.
                            if "<<" in text_overlay.name:
                                variable_texts[text_overlay.mapping_name] = text
                    text_change = overlay_text_change(cached_state, variable_texts)
                    if text_change and not overlay_change:
                        overlay_change = text_change
                    if new_backup:
                        try:
                            with timings.track("overlay_fetch", library=self.library.name):
                                has_original = self._save_original(item, new_backup)
                        except Failed as e:
                            raise Failed(f"  Overlay Error: {e}")
                    poster_compare = None
                    if poster is None and has_original is None:
                        logger.error("  Overlay Error: No poster found")
                    elif self.library.reapply_overlays or new_backup or overlay_change or changed_image:
                        try:
                            if not self.library.reapply_overlays and new_backup:
                                logger.trace("  Overlay Reason: New image detected")
                            elif not self.library.reapply_overlays and overlay_change:
                                logger.trace(f"  Overlay Reason: Overlay changed {overlay_change}")
                            canvas_width, canvas_height = overlay.get_canvas_size(item)
                            with timings.track("overlay_compose", library=self.library.name), Image.open(poster.location if poster else has_original) as new_poster:  # type: ignore[arg-type]
                                exif_tags = new_poster.getexif()
                                exif_tags[0x04BC] = "overlay"
                                new_poster = new_poster.convert("RGB").resize((canvas_width, canvas_height), Image.Resampling.LANCZOS)

                                rendered_names = []
                                if blur_num > 0:
                                    new_poster = new_poster.filter(ImageFilter.GaussianBlur(blur_num))
                                    rendered_names.extend(name for name in over_names if properties[name].name == f"blur({blur_num})")

                                for over_name in applied_names:
                                    current_overlay = properties[over_name]
                                    if current_overlay.name.startswith("text"):
                                        if "<<" in current_overlay.name:
                                            image_box = current_overlay.image.size if current_overlay.image else None
                                            rendered_text = current_texts.get(current_overlay.mapping_name)
                                            if rendered_text is None:
                                                continue
                                            overlay_image, addon_box = current_overlay.get_backdrop((canvas_width, canvas_height), box=image_box, text=rendered_text)
                                            new_poster.paste(overlay_image, (0, 0), overlay_image)
                                        else:
                                            overlay_image, addon_box = current_overlay.get_canvas(item)
                                            new_poster.paste(overlay_image, (0, 0), overlay_image)
                                        if current_overlay.image:
                                            new_poster.paste(current_overlay.image, addon_box, current_overlay.image)
                                    elif current_overlay.name == "backdrop":
                                        overlay_image, _ = current_overlay.get_canvas(item)
                                        new_poster.paste(overlay_image, (0, 0), overlay_image)
                                    else:
                                        if current_overlay.has_coordinates():
                                            overlay_image, overlay_box = current_overlay.get_canvas(item)
                                            if overlay_image is not None:
                                                new_poster.paste(overlay_image, (0, 0), overlay_image)
                                            new_poster.paste(current_overlay.image, overlay_box, current_overlay.image)
                                        else:
                                            new_poster = new_poster.resize(current_overlay.image.size, Image.Resampling.LANCZOS)
                                            new_poster.paste(current_overlay.image, (0, 0), current_overlay.image)
                                            new_poster = new_poster.resize((canvas_width, canvas_height), Image.Resampling.LANCZOS)

                                    rendered_names.append(over_name)

                                for queue, weights in queue_overlays.items():
                                    cords = self.library.queues[queue]
                                    sorted_weights = sorted(weights.items(), reverse=True)
                                    for o, cord in enumerate(cords):
                                        if len(sorted_weights) <= o:
                                            break
                                        over_name = sorted_weights[o][1]
                                        current_overlay = properties[over_name]
                                        if current_overlay.name.startswith("text"):
                                            image_box = current_overlay.image.size if current_overlay.image else None
                                            rendered_text = current_texts.get(current_overlay.mapping_name)
                                            if rendered_text is None:
                                                continue
                                            overlay_image, addon_box = current_overlay.get_backdrop((canvas_width, canvas_height), box=image_box, text=rendered_text, new_cords=cord)
                                            new_poster.paste(overlay_image, (0, 0), overlay_image)
                                            if current_overlay.image:
                                                new_poster.paste(current_overlay.image, addon_box, current_overlay.image)
                                        else:
                                            if current_overlay.has_back:
                                                overlay_image, overlay_box = current_overlay.get_backdrop((canvas_width, canvas_height), box=current_overlay.image.size, new_cords=cord)
                                                new_poster.paste(overlay_image, (0, 0), overlay_image)
                                            else:
                                                overlay_box = current_overlay.get_coordinates((canvas_width, canvas_height), box=current_overlay.image.size, new_cords=cord)
                                            new_poster.paste(current_overlay.image, overlay_box, current_overlay.image)
                                        rendered_names.append(over_name)
                                ext = "webp" if self.library.overlay_artwork_filetype.startswith("webp") else self.library.overlay_artwork_filetype
                                temp = os.path.join(self.library.overlay_folder, f"temp.{ext}")
                                if self.library.overlay_artwork_quality and self.library.overlay_artwork_filetype in ["jpg", "webp_lossy"]:
                                    new_poster.save(temp, exif=exif_tags, quality=self.library.overlay_artwork_quality)
                                elif self.library.overlay_artwork_filetype == "webp_lossless":
                                    new_poster.save(temp, exif=exif_tags, lossless=True)
                                else:
                                    new_poster.save(temp, exif=exif_tags)
                                with timings.track("overlay_plex_upload", library=self.library.name):
                                    self.library.upload_poster(item, temp)
                                    refresh_poster = getattr(self.library, "refresh_overlay_poster", None)
                                    if callable(refresh_poster):
                                        refresh_poster(item)
                                if uses_labels:
                                    overlay_label_items.append(item)
                                if self.library.plex_bulk_edit_batch_size and len(overlay_label_items) >= self.library.plex_bulk_edit_batch_size:
                                    self.library.batch_add_label(overlay_label_items, "Overlay")
                                    overlay_label_items = []
                                poster_compare = poster.compare if poster else item.thumb
                                logger.info(f"  Overlays Applied: {', '.join(rendered_names) if rendered_names else 'None'}")
                        except (OSError, BadRequest, SyntaxError) as e:
                            logger.stacktrace()
                            raise Failed(f"  Overlay Error: {e}")
                    else:
                        logger.info(f"  Overlay Update Not Needed (Current Overlays: {', '.join(over_names)})")

                    if self.cache and poster_compare:
                        self.cache.update_overlay_poster(item.ratingKey, f"{self.library.image_table_name}_overlays", self.library.overlay_poster_location(item), poster_compare)
                        state_table = f"{self.library.image_table_name}_overlay_state"
                        write_overlay_state(self.cache, item.ratingKey, state_table, current_hashes, current_texts)
                except Failed as e:
                    logger.error(f"  {e}\n  Overlays Attempted on {item_title}: {', '.join(over_names)}")
                except Exception as e:
                    logger.info(e)
                    logger.info(type(e))
                    logger.stacktrace()
                    logger.info("")
                    logger.error(f"Overlays Attempted on {item_title}: {', '.join(over_names)}")
            if overlay_label_items:
                self.library.batch_add_label(overlay_label_items, "Overlay")
        timings.registry.library_ctx = None
        logger.exorcise()
        for _, over in properties.items():
            if over.image:
                over.image.close()
        overlay_run_time = str(datetime.now() - overlay_start).split(".")[0]
        logger.info("")
        logger.separator(f"Finished {self.library.name} Library Overlays\nOverlays Run Time: {overlay_run_time}")
        return overlay_run_time

    @timings.timed("compile_overlays")
    def compile_overlays(self, target_keys=None):
        key_to_item = {}
        properties = {}
        overlay_groups = {}
        key_to_overlays = {}

        with timings.overlay_context(True):
            for overlay_file in self.library.overlay_files:
                for k, v in overlay_file.overlays.items():
                    try:
                        builder = CollectionBuilder(self.config, overlay_file, k, v, library=self.library, overlay=True)
                        logger.info("")

                        logger.separator(f"Gathering Items for {k} Overlay", space=False, border=False)

                        prop_name = builder.overlay.mapping_name
                        properties[prop_name] = builder.overlay

                        builder.display_filters()

                        # Experiment C: non-Plex gather_ids calls for this overlay's builders start running in the background now; Plex-method builders (None here) still run inline below, on the main thread, in order.
                        prefetched = prefetch_gather_ids(self.config, builder)
                        for i, (method, value) in enumerate(builder.builders):
                            logger.debug("")
                            logger.debug(f"Builder: {method}: {value}")
                            logger.info("")
                            try:
                                pending = prefetched[i]
                                ids = pending.result() if pending is not None else builder.gather_ids(method, value, target_keys=target_keys)
                                builder.filter_and_save_items(ids)
                            except Failed as e:
                                if builder.ignore_blank_results:
                                    logger.info("")
                                    # Blank results are allowed here, so matching nothing isn't an error. "No Items found for" below still reports an empty overlay.
                                    if isinstance(e, NoItemsFound):
                                        logger.info("No items in Plex match this search")
                                    else:
                                        logger.warning(e)
                                else:
                                    raise Failed(e)

                        added_titles = []
                        overlay_item_keys = set(properties[prop_name].keys)
                        if builder.found_items:
                            found_items = [item for item in builder.found_items if item.ratingKey in target_keys] if target_keys else builder.found_items
                            for item in found_items:
                                if builder.limit and len(added_titles) >= builder.limit:
                                    break
                                key_to_item[item.ratingKey] = item
                                added_titles.append(item)
                                if item.ratingKey not in overlay_item_keys:
                                    properties[prop_name].keys.append(item.ratingKey)
                                    overlay_item_keys.add(item.ratingKey)
                        if added_titles:
                            logger.info(f"{len(added_titles)} Items found for {prop_name}")
                            logger.trace(f"Titles Found: {[self.library.get_item_display_title(a) for a in added_titles]}")
                        else:
                            logger.warning(f"No Items found for {prop_name}")
                        logger.info("")
                    except NotScheduled as e:
                        logger.info(e)
                    except FilterFailed:
                        pass
                    except Failed as e:
                        logger.error(e)
                        logger.info("")
                    except Exception as e:
                        logger.stacktrace()
                        logger.error(f"Unknown Error: {e}")
                        logger.info("")

        logger.separator(f"Overlay Operation for the {self.library.name} Library")
        logger.debug("")
        logger.debug(f"Remove Overlays: {self.library.remove_overlays}")
        logger.debug(f"Reapply Overlays: {self.library.reapply_overlays}")
        logger.debug(f"Reset Overlays: {self.library.reset_overlays}")
        logger.debug(f"Replace Overlaid Posters: {getattr(self.library, 'replace_overlaid_posters', None)}")
        logger.debug("")
        logger.separator("Number of Items Per Overlay", space=False, border=False)
        logger.info("")

        longest = 7
        for overlay_name in properties:
            if len(overlay_name) > longest:
                longest = len(overlay_name)

        logger.info(f"{'Overlay':^{longest}} | Number |")
        logger.info(f"{logger.separating_character * longest} | {logger.separating_character * 6} |")
        for overlay_name, over_obj in properties.items():
            logger.info(f"{overlay_name:<{longest}} | {len(over_obj.keys):^6} |")
        logger.info("")

        for overlay_name, over_obj in properties.items():
            if over_obj.group:
                if over_obj.group not in overlay_groups:
                    overlay_groups[over_obj.group] = {}
                overlay_groups[over_obj.group][overlay_name] = over_obj.weight

        for overlay_name, over_obj in properties.items():
            for over_key in over_obj.keys:
                if over_key not in key_to_overlays:
                    key_to_overlays[over_key] = (key_to_item[over_key], [])
                key_to_overlays[over_key][1].append(overlay_name)

        for over_key, (item, over_names) in key_to_overlays.items():
            group_status = {}
            for over_name in over_names:
                for overlay_group, group_names in overlay_groups.items():
                    if over_name in group_names:
                        if overlay_group not in group_status:
                            group_status[overlay_group] = []
                        group_status[overlay_group].append(over_name)
            processed_suppressors = set()
            while True:
                group_highest_weights = {}
                for group_name, group_overlays in group_status.items():
                    remaining_group = [v for v in group_overlays if v in over_names]
                    if remaining_group:
                        group_highest_weights[group_name] = max(overlay_groups[group_name][v] for v in remaining_group)
                eligible_suppressors = []
                for over_name in over_names:
                    if over_name in processed_suppressors:
                        continue
                    over_obj = properties[over_name]
                    if not over_obj.group or over_obj.weight == group_highest_weights[over_obj.group]:
                        eligible_suppressors.append(over_name)
                if not eligible_suppressors:
                    break
                for over_name in eligible_suppressors:
                    if over_name not in over_names:
                        continue
                    processed_suppressors.add(over_name)
                    for suppress_name in properties[over_name].suppress:
                        if suppress_name in over_names:
                            key_to_overlays[over_key][1].remove(suppress_name)
            for gk, gv in group_status.items():
                remaining = [v for v in gv if v in over_names]
                if len(remaining) > 1:
                    highest_weight = max(overlay_groups[gk][v] for v in remaining)
                    # Tied weights retain the first overlay in definition order.
                    final = next(v for v in remaining if overlay_groups[gk][v] == highest_weight)
                    for v in remaining:
                        if final != v:
                            key_to_overlays[over_key][1].remove(v)
        return key_to_overlays, properties

    def get_overlay_items(self, label="Overlay", libtype=None, ignore=None, target_keys=None):
        if getattr(self.library, "uses_overlay_labels", True) is False:
            backups = self._overlay_backup_extensions
            items = [item for item in self.library.get_all(builder_level=libtype) if str(item.ratingKey) in backups]
        elif getattr(self.library, "overlay_backup_fallback", False) is True:
            # Native catalogs already carry tags. Avoid another paginated
            # server search before applying overlays at each builder level.
            backups = self._overlay_backup_extensions if label == "Overlay" else {}
            items = [item for item in self.library.get_all(builder_level=libtype) if any(str(tag.tag).casefold() == str(label).casefold() for tag in self.library.item_labels(item)) or str(item.ratingKey) in backups]
        else:
            items = self.library.search(label=label, libtype=libtype)
        # get_all() returns the whole library, so without this a scoped run would strip overlays from every item outside its scope.
        if getattr(self.library, "has_schedule_scope", False) is True:
            items = [item for item in items if self.library.is_scheduled_item(item)]
        if ignore:
            items = [item for item in items if item.ratingKey not in ignore]
        return [item for item in items if item.ratingKey in target_keys] if target_keys else items

    def remove_overlay(self, item, item_title, label, locations):
        try:
            poster, _, _, _, _, _ = self.library.find_item_assets(item)
        except Failed:
            poster = None
        is_url = False
        poster_location = None
        if poster:
            poster_location = poster.location
        elif any([os.path.exists(loc) for loc in locations]):
            poster_location = next((loc for loc in locations if os.path.exists(loc)))
        if not poster_location:
            is_url = True
            try:
                poster_location = self.library.item_posters(item)
            except Failed:
                pass
        if poster_location:
            try:
                self.library.upload_poster(item, poster_location, url=is_url)
            except Failed as e:
                logger.error(f"Overlay removal skipped for {item_title}: {e}. Continuing the run.")
                return
            if getattr(self.library, "uses_overlay_labels", True) is not False:
                if any(tag.tag == label for tag in self.library.item_labels(item)):
                    self.library.edit_tags("label", item, remove_tags=[label], do_print=False)
            elif self.cache:
                self.cache.delete_overlay_state(item.ratingKey, f"{self.library.image_table_name}_overlay_state")
            for loc in locations:
                if os.path.exists(loc):
                    os.remove(loc)
        else:
            logger.error(f"No Poster found to restore for {item_title}")
