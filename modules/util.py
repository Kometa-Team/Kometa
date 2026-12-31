import glob
import math
import ntpath
import os
import re
import signal
import sys
import time
from datetime import datetime, timedelta, timezone
from email.utils import parsedate_to_datetime
from typing import TYPE_CHECKING, List, Literal, Optional, Union, overload

from num2words import num2words
from pathvalidate import is_valid_filename, sanitize_filename
from plexapi.audio import Album, Artist, Track
from plexapi.collection import Collection
from plexapi.library import LibrarySection
from plexapi.playlist import Playlist
from plexapi.video import Episode, Movie, Season, Show
from tenacity import retry_if_exception
from tenacity.wait import wait_base

from modules.logs import MyLogger

try:
    import msvcrt

    windows = True
except ModuleNotFoundError:
    windows = False


# Set by kometa.py at startup before any consumer's `from modules.X import ...`
# fires. The TYPE_CHECKING split declares the visible type as MyLogger (so
# consumers can call logger.info() without an Optional guard) while keeping the
# runtime default as None for the brief window before kometa.py assigns it.
if TYPE_CHECKING:
    logger: MyLogger
else:
    logger = None

TRAKT_REMOVAL_MESSAGE = "Trakt is no longer supported, please see the Announcements channel in the Kometa Discord server for further information"

# Retired Trakt rating-source option *values* - as opposed to TRAKT_KEYS below, these are values a
# user could set for a mass_*_rating_update attribute (e.g. `audience: trakt`). Checked explicitly
# during rating option validation so a config still carrying one of these gets the clear removal
# message instead of config.py's generic rating-value parser trying (and failing) to read "trakt"
# as a number between 0 and 10.
RETIRED_TRAKT_RATING_VALUES = frozenset({"trakt", "trakt_user", "mdb_trakt"})

# Retired Trakt config/builder attribute names, matched exactly (case-insensitive) against dict
# keys only - not substring-matched and never checked against string values. A substring check
# on values would false-positive on anything that merely mentions "trakt" without using it, e.g.
# an mdblist_list URL whose slug happens to include "trakt", or prose in a summary attribute.
TRAKT_KEYS = frozenset(
    {
        "trakt",  # legacy top-level API credentials block
        "trakt_chart",
        "trakt_userlist",
        "trakt_list",
        "trakt_list_details",
        "trakt_watchlist",
        "trakt_collection",
        "trakt_trending",
        "trakt_popular",
        "trakt_boxoffice",
        "trakt_collected_daily",
        "trakt_collected_weekly",
        "trakt_collected_monthly",
        "trakt_collected_yearly",
        "trakt_collected_all",
        "trakt_recommendations",
        "trakt_recommended",  # former alias of trakt_recommended_weekly
        "trakt_recommended_personal",
        "trakt_recommended_daily",
        "trakt_recommended_weekly",
        "trakt_recommended_monthly",
        "trakt_recommended_yearly",
        "trakt_recommended_all",
        "trakt_watched_daily",
        "trakt_watched_weekly",
        "trakt_watched_monthly",
        "trakt_watched_yearly",
        "trakt_watched_all",
        "trakt_watched",  # former alias of trakt_watched_weekly
        "trakt_collected",  # former alias of trakt_collected_weekly
        "sync_to_trakt_list",
        "sync_missing_to_trakt_list",
    }
)


def remove_trakt(data):
    """Remove retired Trakt configuration keys while preserving unrelated settings.

    Only matches known Trakt config/builder attribute names (see TRAKT_KEYS) - it does not scan
    or match on string values, so URLs, summaries, or collection names that simply mention
    "trakt" (e.g. an MDBList list sourced from Trakt data, or a collection named "Trakt
    Favorites") are left untouched.
    """
    if isinstance(data, dict):
        cleaned = {}
        found = False
        for key, value in data.items():
            if isinstance(key, str) and key.lower() in TRAKT_KEYS:
                found = True
                continue
            value, value_found = remove_trakt(value)
            found = found or value_found
            # Only drop entries that trakt removal actually produced; keep pre-existing None/empty values intact
            if value_found and (value is None or (isinstance(value, dict) and not value)):
                continue
            cleaned[key] = value
        return cleaned, found
    elif isinstance(data, list):
        cleaned = []
        found = False
        for value in data:
            value, value_found = remove_trakt(value)
            found = found or value_found
            if value_found and value is None:
                continue
            cleaned.append(value)
        return cleaned, found
    return data, False


class TimeoutExpired(Exception):
    pass


class LimitReached(Exception):
    pass


class Failed(Exception):
    pass


class CollectionNotFound(Failed):
    """A listed collection disappeared before it could be read."""


class PlexImageUploadError(Failed):
    """A temporary Plex image upload error persisted after bounded retries."""


class FilterFailed(Failed):
    pass


class Continue(Exception):
    pass


def is_missing_rating(value):
    return value is None or (isinstance(value, str) and value.strip().upper() in ["", "N/A"])


def is_valid_rating(value, minimum=0, maximum=10):
    if isinstance(value, bool) or is_missing_rating(value):
        return False
    try:
        rating = float(value)
    except (TypeError, ValueError, OverflowError):
        return False
    return math.isfinite(rating) and minimum <= rating <= maximum


class Deleted(Exception):
    pass


class NonExisting(Exception):
    pass


class NotScheduled(Exception):
    pass


class NotScheduledRange(NotScheduled):
    pass


class BuilderValidationError(Failed):
    pass


class OverlayError(Failed):
    pass


class ImageNotFound(Failed):
    """The image URL returned HTTP 404."""


class PosterHasOverlay(Failed):
    """A downloaded poster already carries Kometa's overlay marker, so it can't be used as an original."""


class NoValueFound(Failed):
    pass


class NoItemsFound(Failed):
    """A Plex builder matched no items."""


class MappingConvertError(Failed):
    pass


class ServiceError(Failed):
    pass


class DatasetUnavailable(ServiceError):
    """A fallback dataset could not be read, so whether a value exists is unknown."""


class retry_if_http_429_error(retry_if_exception):

    def __init__(self):
        def is_http_429_error(exception: BaseException) -> bool:
            response = getattr(exception, "response", None)
            return response is not None and response.status_code == 429

        super().__init__(predicate=is_http_429_error)


class wait_for_retry_after_header(wait_base):
    def __init__(self, fallback):
        self.fallback = fallback

    @staticmethod
    def parse(retry_after, now=None):
        if retry_after is None:
            return None
        try:
            return max(0, int(retry_after))
        except (TypeError, ValueError):
            pass
        try:
            retry_at = parsedate_to_datetime(str(retry_after))
            if retry_at.tzinfo is None:
                retry_at = retry_at.replace(tzinfo=timezone.utc)
            current = now or datetime.now(timezone.utc)
            if current.tzinfo is None:
                current = current.replace(tzinfo=timezone.utc)
            return max(0, (retry_at - current).total_seconds())
        except (TypeError, ValueError, OverflowError):
            return None

    def __call__(self, retry_state):
        exc = retry_state.outcome.exception() if retry_state.outcome is not None else None
        response = getattr(exc, "response", None)
        if response is not None:
            wait_time = self.parse(response.headers.get("Retry-After", None))
            if wait_time is not None:
                return wait_time

        return self.fallback(retry_state)


days_alias = {
    "monday": 0,
    "mon": 0,
    "m": 0,
    "tuesday": 1,
    "tues": 1,
    "tue": 1,
    "tu": 1,
    "t": 1,
    "wednesday": 2,
    "wed": 2,
    "w": 2,
    "thursday": 3,
    "thurs": 3,
    "thur": 3,
    "thu": 3,
    "th": 3,
    "r": 3,
    "friday": 4,
    "fri": 4,
    "f": 4,
    "saturday": 5,
    "sat": 5,
    "s": 5,
    "sunday": 6,
    "sun": 6,
    "su": 6,
    "u": 6,
}
mod_displays = {
    "": "is",
    ".not": "is not",
    ".is": "is",
    ".isnot": "is not",
    ".begins": "begins with",
    ".ends": "ends with",
    ".before": "is before",
    ".after": "is after",
    ".gt": "is greater than",
    ".gte": "is greater than or equal",
    ".lt": "is less than",
    ".lte": "is less than or equal",
    ".regex": "is",
}
pretty_days = {0: "Monday", 1: "Tuesday", 2: "Wednesday", 3: "Thursday", 4: "Friday", 5: "Saturday", 6: "Sunday"}
lower_days = {v.lower(): k for k, v in pretty_days.items()}
pretty_months = {1: "January", 2: "February", 3: "March", 4: "April", 5: "May", 6: "June", 7: "July", 8: "August", 9: "September", 10: "October", 11: "November", 12: "December"}
lower_months = {v.lower(): k for k, v in pretty_months.items()}
seasons = ["current", "winter", "spring", "summer", "fall"]
advance_tags_to_edit = {
    "Movie": ["metadata_language", "use_original_title", "credits_detection"],
    "Show": ["episode_sorting", "keep_episodes", "delete_episodes", "season_display", "episode_ordering", "metadata_language", "use_original_title", "credits_detection", "audio_language", "subtitle_language", "subtitle_mode"],
    "Season": ["audio_language", "subtitle_language", "subtitle_mode"],
    "Artist": ["album_sorting"],
}
tags_to_edit = {
    "Movie": ["genre", "label", "collection", "country", "director", "producer", "writer"],
    "Video": ["genre", "label", "collection", "country", "director", "producer", "writer"],
    "Show": ["genre", "label", "collection"],
    "Artist": ["genre", "label", "style", "mood", "country", "collection", "similar_artist"],
}
collection_mode_options = {"default": "default", "hide": "hide", "hide_items": "hideItems", "hideitems": "hideItems", "show_items": "showItems", "showitems": "showItems"}
image_content_types = ["image/png", "image/jpeg", "image/webp"]
parental_types = {"Sex & Nudity": "Nudity", "Violence & Gore": "Violence", "Profanity": "Profanity", "Alcohol, Drugs & Smoking": "Alcohol", "Frightening & Intense Scenes": "Frightening"}
parental_values = ["None", "Mild", "Moderate", "Severe"]
parental_levels = {"none": [], "mild": ["None"], "moderate": ["None", "Mild"], "severe": ["None", "Mild", "Moderate"]}
parental_labels = [f"{t}:{v}" for t in parental_types.values() for v in parental_values]
previous_time = None
start_time = None


def get_image_dicts(group, alias):
    posters = {}
    backgrounds = {}
    logos = {}
    square_arts = {}

    for attr in ["url_poster", "file_poster", "url_background", "file_background", "file_logo", "url_logo", "url_square_art", "file_square_art"]:
        if attr in alias:
            if group[alias[attr]]:
                if "poster" in attr:
                    posters[attr] = group[alias[attr]]
                elif "background" in attr:
                    backgrounds[attr] = group[alias[attr]]
                elif "square_art" in attr:
                    square_arts[attr] = group[alias[attr]]
                else:
                    logos[attr] = group[alias[attr]]
            else:
                logger.error(f"Metadata Error: {attr} attribute is blank")
    return posters, backgrounds, logos, square_arts


def add_dict_list(keys, value, dict_map):
    for key in keys:
        if key in dict_map:
            dict_map[key].append(int(value))
        else:
            dict_map[key] = [int(value)]


def get_list_bar_then_comma(data, lower=False, upper=False, split=True, int_list=False, trim=True, return_none=True):
    if split is True:
        split = "|"
    if data is None:
        return None if return_none else []
    elif isinstance(data, list):
        list_data = data
    elif isinstance(data, dict):
        return [data]
    elif split is False:
        list_data = [str(data)]
    else:
        list_data = [s.strip() for s in str(data).split(split)]
        if len(list_data) == 1:
            split = ","
            list_data = [s.strip() for s in str(data).split(split)]

    def get_str(input_data):
        return str(input_data).strip() if trim else str(input_data)

    if lower is True:
        return [get_str(d).lower() for d in list_data]
    elif upper is True:
        return [get_str(d).upper() for d in list_data]
    elif int_list is True:
        try:
            return [int(get_str(d)) for d in list_data]
        except ValueError:
            return []
    else:
        return [d if isinstance(d, dict) else get_str(d) for d in list_data]


@overload
def get_list(data, lower=False, upper=False, split=True, int_list=False, trim=True, *, return_none: Literal[False]) -> list: ...
@overload  # noqa: E302
def get_list(data, lower=False, upper=False, split=True, int_list=False, trim=True, *, return_none: Literal[True] = True) -> list | None: ...
def get_list(data, lower=False, upper=False, split=True, int_list=False, trim=True, return_none=True):  # noqa: E302
    if split is True:
        split = ","
    if data is None:
        return None if return_none else []
    elif isinstance(data, list):
        list_data = data
    elif isinstance(data, dict):
        return [data]
    elif split is False:
        list_data = [str(data)]
    else:
        list_data = [s.strip() for s in str(data).split(split)]

    def get_str(input_data):
        return str(input_data).strip() if trim else str(input_data)

    if lower is True:
        return [get_str(d).lower() for d in list_data]
    elif upper is True:
        return [get_str(d).upper() for d in list_data]
    elif int_list is True:
        try:
            return [int(get_str(d)) for d in list_data]
        except ValueError:
            return []
    else:
        return [d if isinstance(d, dict) else get_str(d) for d in list_data]


def get_int_list(data, id_type):
    int_values = []
    for value in get_list(data, return_none=False):
        try:
            int_values.append(regex_first_int(value, id_type))
        except Failed as e:
            logger.error(e)
    return int_values


def validate_date(date_text, return_as=None):
    if isinstance(date_text, datetime):
        date_obg = date_text
    else:
        try:
            date_obg = datetime.strptime(str(date_text), "%Y-%m-%d" if "-" in str(date_text) else "%m/%d/%Y")
        except ValueError:
            raise Failed(f"{date_text} must match pattern YYYY-MM-DD (e.g. 2020-12-25) or MM/DD/YYYY (e.g. 12/25/2020)")
    return datetime.strftime(date_obg, return_as) if return_as else date_obg


def resolve_relative_date(value, keywords=("today",)):
    """Turn ``today`` or ``today-N`` (N days ago) into a datetime; any other value is returned unchanged."""
    match = re.fullmatch(rf"\s*({'|'.join(keywords)})\s*([+-].*)?", str(value), re.IGNORECASE)
    if match is None:
        return value
    keyword, offset = match.group(1).lower(), match.group(2)
    if offset is None:
        return datetime.now()
    days = re.fullmatch(r"-\s*([0-9]+)\s*", offset)
    try:
        if days is None:
            raise ValueError
        return datetime.now() - timedelta(days=int(days.group(1)))
    except (ValueError, OverflowError):
        raise Failed(f"{value} must match pattern {keyword}-N where N is a number of days in the past (e.g. {keyword}-90)")


def validate_regex(data, col_type, validate=True):
    regex_list = get_list(data, split=False, return_none=False)
    valid_regex = []
    for reg in regex_list:
        try:
            re.compile(reg)
            valid_regex.append(reg)
        except re.error:
            err = f"{col_type} Error: Regular Expression Invalid: {reg}"
            if validate:
                raise Failed(err)
            else:
                logger.error(err)
    return valid_regex


def logger_input(prompt, timeout=60):
    if windows:
        return windows_input(prompt, timeout)
    elif hasattr(signal, "SIGALRM"):
        return unix_input(prompt, timeout)
    else:
        raise SystemError("Input Timeout not supported on this system")


def header(language="en-US,en;q=0.5"):
    return {"Accept-Language": "eng" if language == "default" else language, "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64; rv:109.0) Gecko/20100101 Firefox/113.0"}


def alarm_handler(signum, frame):
    raise TimeoutExpired


def unix_input(prompt, timeout=60):
    prompt = f"| {prompt}: "
    signal.signal(signal.SIGALRM, alarm_handler)
    signal.alarm(timeout)
    try:
        return input(prompt)
    except EOFError:
        raise Failed("Input Failed")
    finally:
        signal.alarm(0)


def windows_input(prompt, timeout=5):
    sys.stdout.write(f"| {prompt}: ")
    sys.stdout.flush()
    result = []
    s_time = time.time()
    while True:
        if msvcrt.kbhit():  # pyright: ignore[reportAttributeAccessIssue]
            char = msvcrt.getwche()  # pyright: ignore[reportAttributeAccessIssue]
            if ord(char) == 13:  # enter_key
                out = "".join(result)
                print("")
                logger.debug(f"{prompt}: {out}")
                return out
            elif ord(char) >= 32:  # space_char
                result.append(char)
        if (time.time() - s_time) > timeout:
            print("")
            raise TimeoutExpired


def get_id_from_imdb_url(imdb_url):
    match = re.search("(tt\\d+)", str(imdb_url))
    if match:
        return match.group(1)
    else:
        raise Failed(f"Regex Error: Failed to parse IMDb ID from IMDb URL: {imdb_url}")


def normalize_imdb_id(value):
    """Return a server-stored IMDb ID as ``tt<digits>``, or None when it isn't one."""
    if value is None:
        return None
    text = str(value).strip()
    if not text:
        return None
    if text.isdigit():
        return f"tt{text}"
    if re.fullmatch("tt\\d+", text):
        return text
    logger.debug(f"Ignoring malformed IMDb ID: {text}")
    return None


def regex_first_int(data, id_type, default=None):
    match = re.search("(\\d+)", str(data))
    if match:
        return int(match.group(1))
    elif default:
        logger.warning(f"Regex Warning: Failed to parse {id_type} from {data} using {default} as default")
        return int(default)
    else:
        raise Failed(f"Regex Error: Failed to parse {id_type} from {data}")


def validate_filename(filename):
    if is_valid_filename(str(filename)):
        return filename, None
    else:
        mapping_name = sanitize_filename(str(filename))
        return mapping_name, f"Log Folder Name: {filename} is invalid using {mapping_name}"


def item_title(item):
    if isinstance(item, Season):
        if f"Season {item.index}" == item.title:
            return f"{item.parentTitle} {item.title}"
        else:
            return f"{item.parentTitle} Season {item.index}: {item.title}"
    elif isinstance(item, Episode):
        season = item.parentIndex if item.parentIndex else 0
        episode = item.index if item.index else 0
        show_title = item.grandparentTitle if item.grandparentTitle else ""
        season_title = f"{item.parentTitle}: " if item.parentTitle and f"Season {season}" == item.parentTitle else ""
        return f"{show_title} S{season:02}E{episode:02}: {season_title}{item.title if item.title else ''}"
    elif isinstance(item, Movie) and item.year:
        return f"{item.title} ({item.year})"
    elif isinstance(item, Album):
        return f"{item.parentTitle} - {item.title}"
    elif isinstance(item, Track):
        return f"{item.grandparentTitle} - {item.title}"
    else:
        return item.title


type_to_class_map = {"movie": Movie, "show": Show, "episode": Episode, "season": Season, "artist": Artist, "album": Album, "track": Track, "collection": Collection, "playlist": Playlist}


def filter_items(items: List[Union[Season, Show, Episode, Movie, Album, Track, Artist, Collection, Playlist]], library: Optional[LibrarySection] = None, item_type: Optional[str] = None) -> List:
    results = []
    accepted = []
    discarded = []

    for i, item in enumerate(items, 1):
        if isinstance(item, Movie) and item.year:
            item_title = f"{item.title} ({item.year})"
        elif isinstance(item, Season):
            item_title = f"{item.parentTitle} {item.title}"
        elif isinstance(item, Episode):
            item_title = f"{item.grandparentTitle} {item.seasonEpisode.upper()} {item.title}"
        elif isinstance(item, Album):
            item_title = f"{item.parentTitle}: {item.title}"
        elif isinstance(item, Track):
            item_title = f"{item.grandparentTitle}: {item.title}"
        elif isinstance(item, Collection) and "Collection" not in item.title:
            item_title = f"{item.title} (Collection)"
        else:
            item_title = item.title

        if library and item.librarySectionID != library.key:
            discarded.append(f"{item_title} | ratingKey: {item.ratingKey} | Item belongs to library {item.librarySectionTitle}")
            continue

        expected_type = type_to_class_map.get(item_type, None) if item_type else None
        if expected_type and not isinstance(item, expected_type):
            discarded.append(f"{item_title} | ratingKey: {item.ratingKey} | Item is not a {item_type}")
            continue

        results.append(item)

        rkey_label = f" | ratingKey: {item.ratingKey}"
        tmdb_label = ""
        tvdb_label = ""
        imdb_label = ""
        guids = getattr(item, "guids", None)

        if guids:
            tmdb_id = next((guid.id for guid in guids if "tmdb://" in guid.id), None)
            tmdb_label = f' | {tmdb_id.replace("tmdb://", "TMDb ID: ")}' if tmdb_id else ""
            tvdb_id = next((guid.id for guid in guids if "tvdb://" in guid.id), None)
            tvdb_label = f' | {tvdb_id.replace("tvdb://", "TVDb ID: ")}' if tvdb_id else ""
            imdb_id = next((guid.id for guid in guids if guid.id.startswith("imdb://")), None)
            imdb_label = f' | {imdb_id.replace("imdb://", "IMDb ID: ")}' if imdb_id else ""

        accepted.append(f"{item_title}{rkey_label}{tmdb_label}{tvdb_label}{imdb_label}")

    if discarded:
        logger.debug("")
        logger.debug(f"Discarded {len(discarded)} item{'' if len(discarded) == 1 else 's'} for the following reasons")
        for i, message in enumerate(discarded, 1):
            logger.debug(f"({i}/{len(discarded)}) {message}")

    if accepted:
        logger.info("")
        logger.info(f"Successfully loaded {len(accepted)} item{'' if len(accepted) == 1 else 's'} from {library.title if library else 'this library'}")
        for i, message in enumerate(accepted, 1):
            logger.info(f"({i}/{len(accepted)}) {message}")
        logger.info("")
    else:
        logger.info("")
        logger.info(f"None of the target items are present in {library.title if library else 'this library'}")

    return results


def item_set(item, item_id):
    return {"title": item_title(item), "tmdb" if isinstance(item, Movie) else "tvdb": item_id}


def media_dirname(path):
    """Return the parent directory of a media path, using the path's own separator style.

    Plex reports paths from the server's platform, which need not match Kometa's.
    os.path.dirname returns "" for a Windows path on Linux, which callers read as
    "no location found".
    """
    path = str(path)
    if ntpath.splitdrive(path)[0] or path.startswith("\\\\") or ("\\" in path and "/" not in path):
        return ntpath.dirname(path)
    return os.path.dirname(path)


def is_locked(filepath):
    """Check if a file is locked without consuming file descriptors.

    Returns None if file doesn't exist, True if locked, False if accessible.
    Uses stat-based detection instead of open() to avoid FD exhaustion.
    """
    if not os.path.exists(filepath):
        return None
    try:
        # Try to open and immediately close. Use context manager to ensure cleanup.
        with open(filepath, "a"):
            pass
        return False
    except (IOError, OSError):
        # File is locked or inaccessible
        return True


_POSIX_TZ_WITH_OFFSET = re.compile(r"^(?:<[^>]+>|[A-Za-z]{3,})[+-]?\d{1,2}(?::\d{2}(?::\d{2})?)?")


def _zoneinfo_file_exists(tz: str, root: str) -> bool:
    if os.path.isabs(tz) or "\x00" in tz:
        return False
    parts = tz.split("/")
    if any(part in ("", ".", "..") for part in parts):
        return False
    return os.path.isfile(os.path.join(root, *parts))


def warn_unresolvable_tz(tz: str | None, logger, zoneinfo_root: str | None = None) -> None:
    """Log once when TZ names no installed zone and no POSIX offset. Leave the clock alone."""
    if tz is None or not tz.strip():
        return
    root = zoneinfo_root if zoneinfo_root is not None else os.environ.get("TZDIR") or "/usr/share/zoneinfo"
    if _zoneinfo_file_exists(tz, root) or _POSIX_TZ_WITH_OFFSET.match(tz):
        return
    logger.warning(f"TZ Warning: {tz} does not resolve; the clock is UTC")


def time_window(tw):
    today = datetime.now()
    if tw == "today":
        return f"{today:%Y-%m-%d}"
    elif tw == "yesterday":
        return f"{today - timedelta(days=1):%Y-%m-%d}"
    elif tw == "this_week":
        return f"{today:%Y-0%V}"
    elif tw == "last_week":
        return f"{today - timedelta(weeks=1):%Y-0%V}"
    elif tw == "this_month":
        return f"{today:%Y-%m}"
    elif tw == "last_month" and today.month == 1:
        return f"{today.year - 1}-12"
    elif tw == "last_month":
        return f"{today.year}-{today.month - 1:02}"
    elif tw == "this_year":
        return f"{today.year}"
    elif tw == "last_year":
        return f"{today.year - 1}"
    else:
        return tw


def asset_directory_paths(value, err_type="Config"):
    """Validate shared roots or roots grouped by media type and collections."""
    if isinstance(value, dict):
        if any(key not in ["movies", "shows", "music", "collections"] or isinstance(paths, dict) for key, paths in value.items()):
            raise Failed(f"{err_type} Error: asset_directory mapping keys must be movies, shows, music, or collections; values must be paths or lists of paths")
        return {key: asset_directory_paths(paths, err_type) for key, paths in value.items()}
    if value is None or value == "" or value == []:
        return []
    if not isinstance(value, (str, list)):
        raise Failed(f"{err_type} Error: asset_directory must be a path, list of paths, or mapping")
    if isinstance(value, list) and any(not isinstance(path, str) for path in value):
        raise Failed(f"{err_type} Error: asset_directory paths must be strings")
    paths = get_list(value, split=False, return_none=False)
    valid_paths = []
    for path in paths:
        if not isinstance(path, str):
            raise Failed(f"{err_type} Error: asset_directory paths must be strings: {path}")
        if os.path.exists(path):
            valid_paths.append(path)
        else:
            logger.warning(f"{err_type} Warning: Path does not exist: {os.path.abspath(path)}")
    return valid_paths


def resolve_asset_directories(value, library_type, inherited_items=None, inherited_collections=None):
    """Resolve partial mappings without discarding inherited item or collection roots."""
    if isinstance(value, dict):
        group = {"Movie": "movies", "Video": "movies", "Show": "shows", "Artist": "music"}.get(library_type)
        return value.get(group) or inherited_items or [], value.get("collections") or inherited_collections or []
    return (value, []) if value else (inherited_items or [], inherited_collections or [])


def load_files(files_to_load, method, err_type="Config", schedule=None, lib_vars=None, single=False):
    files = []
    had_scheduled = False
    if not lib_vars:
        lib_vars = {}
    files_to_load = get_list(files_to_load, split=False, return_none=False)
    if single and len(files_to_load) > 1:
        raise Failed(f"{err_type} Error: {method} can only have one entry")
    for file in files_to_load:
        logger.info("")
        if isinstance(file, dict):
            current = []

            def check_dict(attr, name):
                if attr in file and (method != "metadata_files" or attr not in ["pmm", "default"]):
                    logger.info(f"Reading {attr}: {file[attr]}")
                    if file[attr]:
                        if attr in ["pmm", "default"] and file[attr] == "other_award":
                            logger.error(f"{err_type} Error: The Kometa Default other_award has been deprecated. Please visit the wiki for the full list of available award files")
                        elif attr == "git" and file[attr].startswith("PMM/"):
                            current.append(("Default", file[attr][4:]))
                        else:
                            current.append((name, file[attr]))
                    else:
                        logger.error(f"{err_type} Error: {method} {attr} is blank")
                return ""

            check_dict("url", "URL")
            check_dict("git", "Git")
            check_dict("pmm", "Default")
            check_dict("default", "Default")
            check_dict("repo", "Repo")
            check_dict("file", "File")
            if not single and "folder" in file:
                logger.info(f"Reading folder: {file['folder']}")
                if file["folder"] is None:
                    logger.error(f"{err_type} Error: {method} folder is blank")
                elif not os.path.isdir(file["folder"]):
                    logger.error(f"{err_type} Error: Folder not found: {file['folder']}")
                else:
                    yml_files = glob_filter(os.path.join(file["folder"], "*.yml"))
                    yml_files.extend(glob_filter(os.path.join(file["folder"], "*.yaml")))
                    if yml_files:
                        current.extend(("File", yml) for yml in sorted(yml_files, key=lambda path: (path.casefold(), path)))
                    else:
                        logger.error(f"{err_type} Error: No YAML (.yml,.yaml) files found in {file['folder']}")

            temp_vars = {}
            if "template_variables" in file and file["template_variables"] and isinstance(file["template_variables"], dict):
                temp_vars = file["template_variables"]
            for k, v in lib_vars.items():
                if k not in temp_vars:
                    temp_vars[k] = v
            if temp_vars:
                logger.info(f"Template Variables: {temp_vars}")

            asset_directory = []
            if isinstance(file.get("asset_directory"), dict):
                asset_directory = asset_directory_paths(file["asset_directory"], err_type)
            elif file.get("asset_directory"):
                for asset_path in get_list(file["asset_directory"], split=False, return_none=False):
                    if os.path.exists(asset_path):
                        asset_directory.append(asset_path)
                    else:
                        logger.error(f"{err_type} Error: Asset Directory Does Not Exist: {asset_path}")
            if asset_directory:
                logger.info(f"Asset Directory: {asset_directory}")

            if schedule and "schedule" in file and file["schedule"]:
                current_time, run_hour, ignore_schedules = schedule
                logger.info(f"Schedule: {file['schedule']}")
                err = None
                schedule_str = None
                try:
                    schedule_str = schedule_check("schedule", file["schedule"], current_time, run_hour)
                except NotScheduledRange as e:
                    err = e
                    schedule_str = e
                except NotScheduled as e:
                    if not ignore_schedules:
                        err = e
                        schedule_str = e
                if schedule_str:
                    logger.info(f"Schedule Read:{schedule_str}\n")

                if err:
                    had_scheduled = True
                    logger.warning(f"This {'set of files' if len(current) > 1 else 'file'} not scheduled to run")
                    continue
            files.extend([(ft, fp, temp_vars, asset_directory) for ft, fp in current])
        else:
            logger.info(f"Reading file: {file}")
            if os.path.exists(file):
                files.append(("File", file, {}, None))
            else:
                logger.error(f"{err_type} Error: Path not found: {file}")
    return files, had_scheduled


def check_num(num, is_int=True):
    try:
        return int(str(num)) if is_int else float(str(num))
    except (ValueError, TypeError):
        return None


def check_collection_mode(collection_mode):
    if collection_mode and str(collection_mode).lower() in collection_mode_options:
        return collection_mode_options[str(collection_mode).lower()]
    else:
        raise Failed(f"Config Error: {collection_mode} collection_mode invalid\n    default (Library default)\n    hide (Hide Collection)\n    hide_items (Hide Items in this Collection)\n    show_items (Show this Collection and its Items)")


def glob_filter(filter_in):
    filter_in = filter_in.translate({ord("["): "[[]", ord("]"): "[]]"}) if "[" in filter_in else filter_in
    return glob.glob(filter_in)


def is_date_filter(value, modifier, data, final, current_time):
    if value is None:
        return True
    if modifier in ["", ".not"]:
        threshold_date = current_time - timedelta(days=data)
        if (modifier == "" and (value is None or value < threshold_date)) or (modifier == ".not" and value and value >= threshold_date):
            return True
    elif modifier in [".before", ".after"]:
        try:
            filter_date = validate_date(data)
        except Failed as e:
            raise Failed(f"Collection Error: {final}: {e}")
        if (modifier == ".before" and value >= filter_date) or (modifier == ".after" and value <= filter_date):
            return True
    elif modifier == ".regex":
        jailbreak = False
        for check_data in data:
            if re.compile(check_data).match(value.strftime("%m/%d/%Y")):
                jailbreak = True
                break
        if not jailbreak:
            return True
    return False


def is_number_filter(value, modifier, data):
    return (
        value is None
        or (modifier == "" and value != data)
        or (modifier == ".not" and value == data)
        or (modifier == ".gt" and value <= data)
        or (modifier == ".gte" and value < data)
        or (modifier == ".lt" and value >= data)
        or (modifier == ".lte" and value > data)
    )


def is_boolean_filter(value, data):
    return (data and not value) or (not data and value)


def is_string_filter(values, modifier, data):
    jailbreak = False
    if modifier == ".regex":
        logger.trace(f"Regex Values: {values}")
    for value in values:
        for check_value in data:
            if (
                (modifier in ["", ".not"] and check_value.lower() in value.lower())
                or (modifier in [".is", ".isnot"] and value.lower() == check_value.lower())
                or (modifier == ".begins" and value.lower().startswith(check_value.lower()))
                or (modifier == ".ends" and value.lower().endswith(check_value.lower()))
                or (modifier == ".regex" and re.compile(check_value).search(value))
            ):
                jailbreak = True
                break
        if jailbreak:
            break
    return (jailbreak and modifier in [".not", ".isnot"]) or (not jailbreak and modifier in ["", ".is", ".begins", ".ends", ".regex"])


def check_day(_m, _d):
    if _m in [1, 3, 5, 7, 8, 10, 12] and _d > 31:
        return _m, 31
    elif _m in [4, 6, 9, 11] and _d > 30:
        return _m, 30
    elif _m == 2 and _d > 28:
        return _m, 28
    else:
        return _m, _d


def schedule_check(attribute, data, current_time, run_hour, is_all=False, object_exists=False):
    range_collection = False
    all_check = 0
    schedules_run = 0
    next_month = current_time.replace(day=28) + timedelta(days=4)
    last_day = next_month - timedelta(days=next_month.day)
    schedule_str = ""
    if isinstance(data, str) and (("all" in data and not data.endswith("]")) or data.count("all") > 1):
        raise Failed("Schedule Error: each all schedule must be on its own line")
    elif isinstance(data, str) and "all" in data:
        data = [data]
    for schedule in get_list(data, return_none=False):
        run_time = str(schedule).lower()
        display = f"{attribute} attribute {schedule} invalid"
        schedules_run += 1
        modifier_match = re.match(r"^([a-z]+)\.([a-z]+)(\(.+\))$", run_time)
        if modifier_match:
            schedule_type, modifier, parameters = modifier_match.groups()
            if modifier != "not":
                logger.error(f"Schedule Error: {display}")
                continue
            try:
                schedule_check(attribute, f"{schedule_type}{parameters}", current_time, run_hour)
            except NotScheduled as e:
                # An invalid schedule has no description and must not be inverted
                if str(e):
                    all_check += 1
            else:
                if schedule_type == "range":
                    range_collection = True
            continue
        if run_time.startswith("all"):
            match = re.search("\\[([^\\]]+)\\]", run_time)
            if not match:
                logger.error(f"Schedule Error: failed to parse {attribute}: {schedule}")
                continue
            try:
                schedule_str += "\nScheduled to meet all of these:\n    "
                schedule_str += schedule_check(attribute, match.group(1), current_time, run_hour, is_all=True, object_exists=object_exists)
                all_check += 1
            except NotScheduled as e:
                if isinstance(e, NotScheduledRange):
                    range_collection = True
                schedule_str += str(e)
                continue
        elif run_time.startswith(("day", "daily")):
            all_check += 1
        elif run_time.startswith("non_existing"):
            if not object_exists:
                all_check += 1
        elif run_time == "never":
            schedule_str += "\nNever scheduled to run"
        elif run_time.startswith(("hour", "week", "month", "year", "date", "range")):
            match = re.search("\\(([^)]+)\\)", run_time)
            if not match:
                logger.error(f"Schedule Error: failed to parse {attribute}: {schedule}")
                continue
            param = match.group(1)
            if run_time.startswith("hour"):
                hour_pass = False
                for ok_hour in param.split("|"):
                    try:
                        if "-" in ok_hour:
                            start, end = map(int, ok_hour.split("-"))
                            if start != end and 0 <= start <= 23 and 0 <= end <= 23:
                                schedule_str += f"\nScheduled to run between the {num2words(start, to='ordinal_num')} hour and the {num2words(end, to='ordinal_num')} hour"
                                if (end > start and start <= run_hour <= end) or (start > end and (start <= run_hour or run_hour <= end)):
                                    hour_pass = True
                            else:
                                raise ValueError
                        else:
                            hour = int(ok_hour)
                            if 0 <= hour <= 23:
                                schedule_str += f"\nScheduled to run on the {num2words(hour, to='ordinal_num')} hour"
                                if run_hour == hour:
                                    hour_pass = True
                            else:
                                raise ValueError
                    except ValueError:
                        logger.error(f"Schedule Error: hourly {display} must be an integer between 0 and 23 or a range of two different hours")
                if hour_pass:
                    all_check += 1
            elif run_time.startswith("week"):
                ok_days = param.lower().split("|")
                err = None
                for ok_day in ok_days:
                    if ok_day not in days_alias:
                        err = f"Schedule Error: weekly {display} must be a day of the week i.e. weekly(Monday)"
                if err:
                    logger.error(err)
                    continue
                pass_day = False
                for ok_day in ok_days:
                    weekday = days_alias[ok_day]
                    schedule_str += f"\nScheduled weekly on {pretty_days[weekday]}"
                    if weekday == current_time.weekday():
                        pass_day = True
                if pass_day:
                    all_check += 1
            elif run_time.startswith("month"):
                month_pass = False
                for ok_day in param.split("|"):
                    try:
                        if ok_day == "last":
                            schedule_str += "\nScheduled monthly on the last day of the month"
                            if current_time.day == last_day.day:
                                month_pass = True
                        elif "-" in ok_day:
                            start, end = ok_day.split("-", 1)
                            start_day = int(start)
                            end_day = 31 if end == "last" else int(end)
                            if not 1 <= start_day <= end_day <= 31:
                                raise ValueError
                            end_display = "last day of the month" if end == "last" else num2words(end_day, to="ordinal_num")
                            schedule_str += f"\nScheduled monthly between the {num2words(start_day, to='ordinal_num')} and {end_display}"
                            range_end = last_day.day if end == "last" else end_day
                            if start_day <= current_time.day <= range_end:
                                month_pass = True
                        else:
                            day = int(ok_day)
                            if not 1 <= day <= 31:
                                raise ValueError
                            schedule_str += f"\nScheduled monthly on the {num2words(day, to='ordinal_num')}"
                            if current_time.day == day:
                                month_pass = True
                            elif day > last_day.day:
                                logger.warning(
                                    f"Schedule Warning: monthly({day}) will not run this month; "
                                    f"{current_time.strftime('%B')} does not have a {num2words(day, to='ordinal_num')} day. "
                                    f"Use monthly(last) if you want to schedule for the last day of every month."
                                )
                    except ValueError:
                        logger.error(f"Schedule Error: monthly {display} must be a day from 1 to 31, 'last', or a range ending in a day or 'last'")
                if month_pass:
                    all_check += 1
            elif run_time.startswith("year"):
                year_pass = False
                for ok_date in param.split("|"):
                    try:
                        month, day = map(int, ok_date.split("/"))
                        schedule_str += f"\nScheduled yearly on {pretty_months[month]} {num2words(day, to='ordinal_num')}"
                        if current_time.month == month and (current_time.day == day or (current_time.day == last_day.day and day > last_day.day)):
                            year_pass = True
                    except (KeyError, TypeError, ValueError):
                        logger.error(f"Schedule Error: yearly {display} must be in the MM/DD format i.e. yearly(11/22)")
                if year_pass:
                    all_check += 1
            elif run_time.startswith("date"):
                try:
                    month, day, year = map(int, param.split("/"))
                    schedule_str += f"\nScheduled on {pretty_months[month]} {num2words(day, to='ordinal_num')}, {year}"
                    if current_time.year == year and current_time.month == month and (current_time.day == day or (current_time.day == last_day.day and day > last_day.day)):
                        all_check += 1
                except (KeyError, TypeError, ValueError):
                    logger.error(f"Schedule Error: date {display} must be in the MM/DD/YYYY format i.e. date(12/25/2024)")
            elif run_time.startswith("range"):
                ranges = []
                range_pass = False
                for ok_range in param.lower().split("|"):
                    match = re.match("^(1[0-2]|0?[1-9])/(3[01]|[12][0-9]|0?[1-9])-(1[0-2]|0?[1-9])/(3[01]|[12][0-9]|0?[1-9])$", ok_range)
                    if not match:
                        logger.error(f"Schedule Error: range {display} must be in the MM/DD-MM/DD format i.e. range(12/01-12/25)")
                        continue
                    month_start, day_start = check_day(int(match.group(1)), int(match.group(2)))
                    month_end, day_end = check_day(int(match.group(3)), int(match.group(4)))
                    month_check, day_check = check_day(current_time.month, current_time.day)
                    check = (month_check, day_check)
                    start = (month_start, day_start)
                    end = (month_end, day_end)
                    if start == end:
                        ranges.append(f"{pretty_months[month_start]} {num2words(day_start, to='ordinal_num')}")
                        if check == start:
                            range_pass = True
                    elif start < end:
                        ranges.append(f"{pretty_months[month_start]} {num2words(day_start, to='ordinal_num')} and {pretty_months[month_end]} {num2words(day_end, to='ordinal_num')}")
                        if start <= check <= end:
                            range_pass = True
                    else:
                        ranges.append(f"{pretty_months[month_start]} {num2words(day_start, to='ordinal_num')} and {pretty_months[month_end]} {num2words(day_end, to='ordinal_num')}")
                        if check <= end or check >= start:
                            range_pass = True
                if ranges:
                    schedule_str += f"\nScheduled {' or '.join(ranges)}"
                if range_pass:
                    all_check += 1
                elif ranges:
                    range_collection = True
        else:
            logger.error(f"Schedule Error: {display}")
    if is_all:
        schedule_str.replace("\n", "\n    ")
    if (all_check == 0 and not is_all) or (is_all and schedules_run != all_check):
        if range_collection:
            raise NotScheduledRange(schedule_str)
        else:
            raise NotScheduled(schedule_str)
    return schedule_str


def check_int(value, datatype="int", minimum=1, maximum=None, throw=False):
    try:
        value = int(str(value)) if datatype == "int" else float(str(value))
        if (
            (maximum is None and minimum is None)
            or (maximum is not None and minimum is None and maximum >= value)
            or (maximum is None and minimum is not None and minimum <= value)
            or (maximum is not None and minimum is not None and minimum <= value <= maximum)
        ):
            return value
    except ValueError:
        if throw:
            message = f"{value} must be {'an integer' if datatype == 'int' else 'a number'}"
            if maximum is not None and minimum is None:
                message = f"{message} {maximum} or less"
            elif maximum is None and minimum is not None:
                message = f"{message} {minimum} or greater"
            elif maximum is not None and minimum is not None:
                message = f"{message} between {minimum} and {maximum}"
            raise Failed(message)
        return None


def parse_and_or(error, attribute, data, test_list):
    out = ""
    final = ""
    ands = [d.strip() for d in data.split(",")]
    for an in ands:
        ors = [a.strip() for a in an.split("|")]
        or_num = []
        for item in ors:
            if not item:
                raise Failed(f"{error} Error: Cannot have a blank {attribute}")
            if str(item) not in test_list:
                raise Failed(f"{error} Error: {attribute} {item} is invalid")
            or_num.append(str(test_list[str(item)]))
        if final:
            final += ","
        final += "|".join(or_num)
        if out:
            out += " and "
        if len(ands) > 1 and len(ors) > 1:
            out += "("
        if len(ors) > 1:
            out += " or ".join([test_list[test_list[str(o)]] if test_list else o for o in ors])
        else:
            out += test_list[test_list[str(ors[0])]] if test_list else ors[0]
        if len(ands) > 1 and len(ors) > 1:
            out += ")"
    return out, final


def parse(error, attribute, data, datatype=None, methods=None, parent=None, default=None, options=None, translation=None, minimum=1, maximum=None, regex=None, range_split=None, date_return=None):
    display = f"{parent + ' ' if parent else ''}{attribute} attribute"
    if options is None and translation is not None:
        options = [o for o in translation]
    value = data[methods[attribute]] if methods and attribute in methods else data

    if datatype in ["list", "commalist", "strlist", "lowerlist", "upperlist"]:
        final_list = []
        if value:
            if isinstance(value, dict):
                raise Failed(f"{error} Error: {display} {value} must be a list or string")
            if datatype == "commalist":
                value = get_list(value)
            if datatype == "lowerlist":
                value = get_list(value, lower=True)
            if datatype == "upperlist":
                value = get_list(value, upper=True)
            if not isinstance(value, list):
                value = [value]
            for v in value:
                if v or v == 0:
                    if options is None or (options and (v in options or (datatype == "strlist" and str(v) in options))):
                        final_list.append(str(v) if datatype == "strlist" else v)
                    elif options:
                        raise Failed(f"{error} Error: {display} {v} is invalid; Options include: {', '.join([o for o in options])}")
        return final_list
    elif datatype == "intlist":
        if value:
            try:
                return [int(v) for v in value if v] if isinstance(value, list) else get_list(value, int_list=True)
            except ValueError:
                pass
        return []
    elif datatype == "listdict":
        final_list = []
        for dict_data in get_list(value, split=False, return_none=False):
            if isinstance(dict_data, dict):
                final_list.append(dict_data)
            else:
                raise Failed(f"{error} Error: {display} {dict_data} is not a dictionary")
        return final_list
    elif datatype in ["dict", "dictlist", "dictdict", "strdict", "dictliststr"]:
        if isinstance(value, dict):
            if datatype == "dict":
                return value
            elif datatype == "dictlist":
                return {k: v if isinstance(v, list) else [v] if v else [] for k, v in value.items()}
            elif datatype == "dictliststr":
                return {str(k): [str(y) for y in v] if isinstance(v, list) else [str(v)] for k, v in value.items()}
            elif datatype == "strdict":
                return {str(k): str(v) for k, v in value.items()}
            else:
                final_dict = {}
                for dict_key, dict_data in value.items():
                    if isinstance(dict_data, dict) and dict_data:
                        new_data = {}
                        for dict_data_key, dict_data_data in dict_data.items():
                            new_data[str(dict_data_key)] = dict_data_data
                        final_dict[dict_key] = new_data
                    else:
                        raise Failed(f"{error} Warning: {display} {dict_key} is not a dictionary")
                return final_dict
        else:
            raise Failed(f"{error} Error: {display} {value} is not a dictionary")
    elif methods and attribute not in methods:
        message = f"{display} not found"
    elif value is None:
        message = f"{display} is blank"
    elif regex is not None:
        regex_str, example = regex
        if re.compile(regex_str).match(str(value)):
            return str(value)
        else:
            message = f"{display}: {value} must match pattern {regex_str} e.g. {example}"
    elif datatype == "bool":
        if isinstance(value, bool):
            return value
        elif isinstance(value, (int, float)):
            return value > 0
        elif str(value).lower() in ["t", "true", "y", "yes"]:
            return True
        elif str(value).lower() in ["f", "false", "n", "no"]:
            return False
        else:
            message = f"{display} must be either true or false"
    elif datatype in ["int", "float"]:
        if range_split:
            range_values = str(value).split(range_split)
            if len(range_values) == 2:
                start = check_int(range_values[0], datatype=datatype, minimum=minimum, maximum=maximum)
                end = check_int(range_values[1], datatype=datatype, minimum=minimum, maximum=maximum)
                if start and end and start < end:
                    return f"{start}{range_split}{end}"
        else:
            new_value = check_int(value, datatype=datatype, minimum=minimum, maximum=maximum)
            if new_value is not None:
                return new_value
        message = f"{display} {value} must {'each ' if range_split else ''}be {'an integer' if datatype == 'int' else 'a number'}"
        if maximum is not None and minimum is None:
            message = f"{message} {maximum} or less"
        elif maximum is None and minimum is not None:
            message = f"{message} {minimum} or greater"
        elif maximum is not None and minimum is not None:
            message = f"{message} between {minimum} and {maximum}"
        if range_split:
            message = f"{message} separated by a {range_split}"
    elif datatype == "date":
        try:
            if default in ["today", "current"]:
                default = validate_date(datetime.now(), return_as=date_return)
            return validate_date(resolve_relative_date(value, keywords=("today", "current")), return_as=date_return)
        except Failed as e:
            message = f"{e}"
    elif (translation is not None and str(value).lower() not in translation) or (options is not None and translation is None and str(value).lower() not in options):
        valid_options = options if options is not None else list(translation) if translation is not None else []
        message = f"{display} {value} must be in [{', '.join([str(o) for o in valid_options])}]"
    else:
        return translation[str(value).lower()] if translation is not None else value

    if default is None:
        raise Failed(f"{error} Error: {message}")
    else:
        logger.warning(f"{error} Warning: {message} using {default} as default")
        return translation[default] if translation is not None else default


def parse_cords(data, parent, required=False, err_type="Overlay", default=None):
    dho, dha, dvo, dva = default if default else (None, None, None, None)
    horizontal_align = parse(err_type, "horizontal_align", data["horizontal_align"], parent=parent, options=["left", "center", "right"]) if "horizontal_align" in data else None
    if horizontal_align is None:
        if required:
            raise Failed(f"{err_type} Error: {parent} horizontal_align is required")
        horizontal_align = dha

    vertical_align = parse(err_type, "vertical_align", data["vertical_align"], parent=parent, options=["top", "center", "bottom"]) if "vertical_align" in data else None
    if vertical_align is None:
        if required:
            raise Failed(f"{err_type} Error: {parent} vertical_align is required")
        vertical_align = dva

    horizontal_offset = None
    if "horizontal_offset" in data and data["horizontal_offset"] is not None:
        x_off = data["horizontal_offset"]
        per = False
        if str(x_off).endswith("%"):
            x_off = x_off[:-1]
            per = True
        x_off = check_num(x_off)
        error = f"{err_type} Error: {parent} horizontal_offset: {data['horizontal_offset']} must be a number"
        if x_off is None:
            raise Failed(error)
        if horizontal_align != "center" and not per and x_off < 0:
            raise Failed(f"{error} 0 or greater")
        elif horizontal_align != "center" and per and (x_off > 100 or x_off < 0):
            raise Failed(f"{error} between 0% and 100%")
        elif horizontal_align == "center" and per and (x_off > 50 or x_off < -50):
            raise Failed(f"{error} between -50% and 50%")
        horizontal_offset = f"{x_off}%" if per else x_off
    if horizontal_offset is None:
        if required:
            raise Failed(f"{err_type} Error: {parent} horizontal_offset is required")
        horizontal_offset = dho

    vertical_offset = None
    if "vertical_offset" in data and data["vertical_offset"] is not None:
        y_off = data["vertical_offset"]
        per = False
        if str(y_off).endswith("%"):
            y_off = y_off[:-1]
            per = True
        y_off = check_num(y_off)
        error = f"{err_type} Error: {parent} vertical_offset: {data['vertical_offset']} must be a number"
        if y_off is None:
            raise Failed(error)
        if vertical_align != "center" and not per and y_off < 0:
            raise Failed(f"{error} 0 or greater")
        elif vertical_align != "center" and per and (y_off > 100 or y_off < 0):
            raise Failed(f"{error} between 0% and 100%")
        elif vertical_align == "center" and per and (y_off > 50 or y_off < -50):
            raise Failed(f"{error} between -50% and 50%")
        vertical_offset = f"{y_off}%" if per else y_off
    if vertical_offset is None:
        if required:
            raise Failed(f"{err_type} Error: {parent} vertical_offset is required")
        vertical_offset = dvo

    return horizontal_offset, horizontal_align, vertical_offset, vertical_align


def parse_scale(data, parent, err_type="Overlay"):
    width = None
    if "scale_width" in data and data["scale_width"] is not None:
        scale_width = data["scale_width"]
        per = False
        if str(scale_width).endswith("%"):
            scale_width = scale_width[:-1]
            per = True
        scale_width = check_num(scale_width)
        error = f"{err_type} Error: {parent} scale_width: {data['scale_width']} must be a number or a percent"
        if scale_width is None:
            raise ValueError(error)
        if scale_width < 1:
            raise ValueError(f"{error} greater than 0")
        width = f"{scale_width}%" if per else scale_width

    height = None
    if "scale_height" in data and data["scale_height"] is not None:
        scale_height = data["scale_height"]
        per = False
        if str(scale_height).endswith("%"):
            scale_height = scale_height[:-1]
            per = True
        scale_height = check_num(scale_height)
        error = f"{err_type} Error: {parent} scale_height: {data['scale_height']} must be a number or a percent"
        if scale_height is None:
            raise ValueError(error)
        if scale_height < 1:
            raise ValueError(f"{error} greater than 0")
        height = f"{scale_height}%" if per else scale_height

    return width, height


def replace_label(_label, _data):
    replaced = False
    if isinstance(_data, dict):
        final_data = {}
        for sm, sd in _data.items():
            try:
                _new_data, _new_replaced = replace_label(_label, sd)
                final_data[sm] = _new_data
                if _new_replaced:
                    replaced = True
            except Failed:
                continue
    elif isinstance(_data, list):
        final_data = []
        for li in _data:
            try:
                _new_data, _new_replaced = replace_label(_label, li)
                final_data.append(_new_data)
                if _new_replaced:
                    replaced = True
            except Failed:
                continue
    elif "<<smart_label>>" in str(_data):
        final_data = str(_data).replace("<<smart_label>>", _label)
        replaced = True
    else:
        final_data = _data

    return final_data, replaced


def check_time(message, end=False):
    global previous_time
    global start_time
    current_time = time.time()
    if end:
        previous_time = start_time
    if previous_time is None:
        logger.debug(f"{message}: {current_time}")
        start_time = current_time
    else:
        logger.debug(f"{message}: {current_time - previous_time}")
    previous_time = None if end else current_time


system_fonts = []


def get_system_fonts():
    global system_fonts
    if not system_fonts:
        dirs = []
        if sys.platform == "win32":
            windir = os.environ.get("WINDIR")
            if windir:
                dirs.append(os.path.join(windir, "fonts"))
        elif sys.platform in ("linux", "linux2"):
            lindirs = os.environ.get("XDG_DATA_DIRS", "")
            if not lindirs:
                lindirs = "/usr/share"
            dirs += [os.path.join(lindir, "fonts") for lindir in lindirs.split(":")]
        elif sys.platform == "darwin":
            dirs += ["/Library/Fonts", "/System/Library/Fonts", os.path.expanduser("~/Library/Fonts")]
        else:
            return dirs
        system_fonts = [n for d in dirs for _, _, ns in os.walk(d) for n in ns]
    return system_fonts
