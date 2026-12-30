import fnmatch
import glob
import os
import re
import time
from datetime import datetime, timedelta, timezone
from xml.etree.ElementTree import ParseError  # nosec B405

import langcodes
import plexapi
from PIL import Image
from plexapi import utils  # type: ignore[attr-defined]  # utils is not re-exported from plexapi.__init__
from plexapi.audio import Album, Artist, Track
from plexapi.collection import Collection
from plexapi.exceptions import BadRequest, NotFound, Unauthorized
from plexapi.library import FilterChoice, LibrarySection, Role
from plexapi.playlist import Playlist
from plexapi.server import PlexServer
from plexapi.video import Episode, Movie, Season, Show
from requests.exceptions import ConnectionError, ConnectTimeout, ReadTimeout
from tenacity import retry, retry_if_exception, retry_if_exception_type, retry_if_not_exception_type, stop_after_attempt, wait_chain, wait_fixed

from modules import builder, timings, util
from modules.library import Library
from modules.media_server import Capability, PlexMediaServer
from modules.poster import ImageData
from modules.request import parse_qs, quote_plus, urlparse
from modules.util import DatasetUnavailable, Failed, LimitReached, MappingConvertError, NoItemsFound, OverlayError, PlexImageUploadError, ServiceError, filter_items

logger = util.logger

music_mbid_pattern = re.compile(r"^[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}$", re.IGNORECASE)
music_dash_translation = str.maketrans({dash: "-" for dash in "‐‑‒–—−"})


def music_title_key(value):
    return value.casefold().translate(music_dash_translation)


class MusicMatcher:
    """Resolve external music IDs and unique titles against Plex items."""

    def __init__(self, libraries, level, load_dates=False, track_artist_fallback=False):
        if level not in ("artist", "album", "track"):
            raise ValueError(f"Unsupported music level: {level}")
        self.by_mbid = {}
        self.by_title = {}
        self.by_track_artist_title = {}
        self.tracks_by_artist_title = {}
        self.tracks_by_track_artist_title = {}
        self.track_album_dates = {}
        for library in libraries:
            if not library.is_music:
                continue
            library_items = library.get_all(builder_level=level, load=load_dates) if load_dates else library.get_all(builder_level=level)
            album_dates = {}
            if load_dates and level == "track":
                album_dates = {album.ratingKey: getattr(album, "originallyAvailableAt", None) or getattr(album, "year", None) for album in library.get_all(builder_level="album")}
            for item in library_items:
                for guid in getattr(item, "guids", []):
                    guid_id = str(guid.id)
                    if guid_id.lower().startswith("mbid://"):
                        mbid = guid_id[7:].lower()
                        if music_mbid_pattern.fullmatch(mbid):
                            matches = self.by_mbid.setdefault(mbid, [])
                            if item not in matches:
                                matches.append(item)
                if level == "artist":
                    title_key = (music_title_key(item.title),)
                elif level == "album":
                    title_key = (music_title_key(item.parentTitle), music_title_key(item.title))
                else:
                    album_artist_key = music_title_key(item.grandparentTitle)
                    album_key = music_title_key(item.parentTitle)
                    track_key = music_title_key(item.title)
                    title_key = (album_artist_key, album_key, track_key)
                    self.tracks_by_artist_title.setdefault((album_artist_key, track_key), []).append(item)
                    if track_artist_fallback:
                        track_artist = vars(item).get("originalTitle") if hasattr(item, "__dict__") else getattr(item, "originalTitle", None)
                        if isinstance(track_artist, str):
                            track_artist_key = music_title_key(track_artist.strip())
                            if track_artist_key and track_artist_key != album_artist_key:
                                self.by_track_artist_title.setdefault((track_artist_key, album_key, track_key), []).append(item)
                                self.tracks_by_track_artist_title.setdefault((track_artist_key, track_key), []).append(item)
                    album_date = album_dates.get(getattr(item, "parentRatingKey", None))
                    self.track_album_dates[item.ratingKey] = album_date or getattr(item, "parentYear", None)
                self.by_title.setdefault(title_key, []).append(item)

    def _track_candidates(self, artist, track):
        key = (music_title_key(artist), music_title_key(track))
        return self.tracks_by_artist_title.get(key) or self.tracks_by_track_artist_title.get(key, [])

    def match(self, mbid=None, artist=None, album=None, track=None):
        valid_mbid = str(mbid).lower() if mbid and music_mbid_pattern.fullmatch(str(mbid)) else None
        candidates = self.by_mbid.get(valid_mbid, []) if valid_mbid else []
        if len(candidates) == 1:
            return candidates[0], None
        id_ambiguous = len(candidates) > 1
        titles = tuple(music_title_key(value) for value in (artist, album, track) if value is not None)
        candidates = self.by_title.get(titles, []) if titles else []
        if not candidates and titles:
            candidates = self.by_track_artist_title.get(titles, [])
        if len(candidates) == 1:
            return candidates[0], None
        return None, "ambiguous" if candidates or id_ambiguous else "not found"

    def match_track_artist_title(self, artist, track):
        """Match a track when only one library item shares the artist and title."""
        if not artist or not track:
            return None, "not found"
        candidates = self._track_candidates(artist, track)
        if len(candidates) == 1:
            return candidates[0], None
        return None, "ambiguous" if len(candidates) > 1 else "not found"

    def match_track_duration(self, artist, track, duration_ms, tolerance_ms=2000):
        if not artist or not track or not duration_ms or duration_ms <= 0:
            return None, "not found"
        candidates = self._track_candidates(artist, track)
        matches = [item for item in candidates if getattr(item, "duration", 0) and abs(item.duration - duration_ms) <= tolerance_ms]
        if len(matches) == 1:
            return matches[0], None
        return None, "ambiguous" if len(matches) > 1 else "not found"

    def match_earliest_track(self, artist, track):
        """Choose the exact artist/title match whose album has the earliest known release date."""
        candidates = self._track_candidates(artist, track)
        if not candidates:
            return None, "not found"
        if len(candidates) == 1:
            return candidates[0], None

        def release_sort_key(item):
            date = self.track_album_dates.get(item.ratingKey)
            if isinstance(date, datetime):
                date_key = (date.year, date.month, date.day)
            elif isinstance(date, int):
                date_key = (date, 0, 0)
            else:
                date_key = (9999, 12, 31)
            return (*date_key, str(getattr(item, "parentTitle", "")).casefold(), item.ratingKey)

        return min(candidates, key=release_sort_key), None


PLEX_RETRY = retry(stop=stop_after_attempt(6), wait=wait_fixed(10), retry=retry_if_not_exception_type((BadRequest, NotFound, Unauthorized, Failed)), reraise=True)
SAVE_MULTI_EDITS_RETRY_DELAYS = (2, 5)
SAVE_MULTI_EDITS_RETRY_WAIT = wait_chain(*[wait_fixed(delay) for delay in SAVE_MULTI_EDITS_RETRY_DELAYS])


def _plex_timeout_sleep(seconds):
    time.sleep(seconds)


def _plex_image_upload_status(exception):
    # PlexAPI's BadRequest exposes HTTP status in its message, not an attribute.
    match = re.match(r"^\((502|503|504)\)", str(exception)) if isinstance(exception, BadRequest) else None
    return match.group(1) if match else None


def _plex_image_upload_retryable(exception):
    return _plex_image_upload_status(exception) is not None


def _plex_image_upload_exhausted(retry_state):
    exception = retry_state.outcome.exception()
    raise PlexImageUploadError(f"Plex returned HTTP {_plex_image_upload_status(exception)} after {retry_state.attempt_number} upload attempts for {retry_state.kwargs['upload_context']}") from exception


def _plex_image_upload_before_sleep(retry_state):
    logger.info(f"Plex image upload for {retry_state.kwargs['upload_context']} returned HTTP {_plex_image_upload_status(retry_state.outcome.exception())}; retrying in {int(retry_state.next_action.sleep)} seconds.")


def _plex_timeout_retry_label(retry_state):
    return "saveMultiEdits"


def _plex_timeout_retry_exhausted(retry_state):
    self = retry_state.args[0]
    exception = retry_state.outcome.exception()
    label = "saveMultiEdits"
    raise Failed(f"Plex Error: {label} did not respond within the {self.timeout}-second timeout: {exception}") from exception


def _plex_timeout_before_sleep(retry_state):
    exception = retry_state.outcome.exception()
    label = _plex_timeout_retry_label(retry_state)
    logger.info(f"Plex Error: {label} attempt {retry_state.attempt_number} timed out: {exception}")
    if retry_state.next_action is not None:
        logger.info(f"Plex Error: retrying {label} in {int(retry_state.next_action.sleep)} seconds.")


builders = ["plex_id", "plex_rating_key", "plex_watchlist", "plex_pilots", "plex_collectionless"]
library_types = ["movie", "show", "artist"]
asset_image_extensions = (".jpg", ".jpeg", ".png", ".webp", ".tbn")
search_translation = {
    "episode_actor": "episode.actor",
    "episode_title": "episode.title",
    "network": "show.network",
    "edition": "editionTitle",
    "critic_rating": "rating",
    "audience_rating": "audienceRating",
    "episode_critic_rating": "episode.rating",
    "episode_audience_rating": "episode.audienceRating",
    "user_rating": "userRating",
    "episode_user_rating": "episode.userRating",
    "content_rating": "contentRating",
    "commonsense_rating": "contentRatingAge",
    "episode_year": "episode.year",
    "release": "originallyAvailableAt",
    "show_unmatched": "show.unmatched",
    "episode_unmatched": "episode.unmatched",
    "episode_duplicate": "episode.duplicate",
    "added": "addedAt",
    "episode_added": "episode.addedAt",
    "episode_air_date": "episode.originallyAvailableAt",
    "plays": "viewCount",
    "episode_plays": "episode.viewCount",
    "last_played": "lastViewedAt",
    "episode_last_played": "episode.lastViewedAt",
    "unplayed": "unwatched",
    "episode_unplayed": "episode.unwatched",
    "dovi": "dovi",
    "subtitle_language": "subtitleLanguage",
    "audio_language": "audioLanguage",
    "progress": "inProgress",
    "episode_progress": "episode.inProgress",
    "unplayed_episodes": "show.unwatchedLeaves",
    "watched_episode_count": "show.viewedLeafCount",
    "season_collection": "season.collection",
    "episode_collection": "episode.collection",
    "season_label": "season.label",
    "episode_label": "episode.label",
    "artist_title": "artist.title",
    "artist_rating": "artist.userRating",
    "artist_user_rating": "artist.userRating",
    "artist_genre": "artist.genre",
    "artist_collection": "artist.collection",
    "artist_country": "artist.country",
    "artist_mood": "artist.mood",
    "artist_style": "artist.style",
    "artist_added": "artist.addedAt",
    "date_artist_added": "artist.addedAt",
    "artist_last_played": "artist.lastViewedAt",
    "artist_unmatched": "artist.unmatched",
    "artist_label": "artist.label",
    "album_title": "album.title",
    "album_year": "album.year",
    "album_decade": "album.decade",
    "album_genre": "album.genre",
    "album_plays": "album.viewCount",
    "album_last_played": "album.lastViewedAt",
    "album_user_rating": "album.userRating",
    "album_rating": "album.userRating",
    "album_critic_rating": "album.rating",
    "album_record_label": "album.studio",
    "album_mood": "album.mood",
    "album_style": "album.style",
    "album_format": "album.format",
    "album_type": "album.subformat",
    "album_collection": "album.collection",
    "album_added": "album.addedAt",
    "album_released": "album.originallyAvailableAt",
    "date_album_added": "album.addedAt",
    "date_album_released": "album.originallyAvailableAt",
    "album_unmatched": "album.unmatched",
    "album_source": "album.source",
    "album_label": "album.label",
    "track_mood": "track.mood",
    "track_genre": "track.genre",
    "track_title": "track.title",
    "track_plays": "track.viewCount",
    "track_last_played": "track.lastViewedAt",
    "track_skips": "track.skipCount",
    "track_last_skipped": "track.lastSkippedAt",
    "track_user_rating": "track.userRating",
    "track_rating": "track.userRating",
    "track_last_rated": "track.lastRatedAt",
    "track_added": "track.addedAt",
    "track_added_at": "track.addedAt",
    "track_trash": "track.trash",
    "track_source": "track.source",
    "track_label": "track.label",
}


def base_language_code(value):
    """Reduce a language value in any common form down to its base ISO 639-1 code ("es", "en"):
    a 3-letter ISO 639-2/3 code, including bibliographic/terminological pairs that differ from
    their ISO 639-1 equivalent (e.g. "chi" -> "zh", "deu"/"ger" -> "de"), or a BCP-47/POSIX locale
    tag (e.g. "es-419", "en_US"). Falls back to the value unchanged if it can't be parsed."""
    if not value:
        return value
    try:
        return langcodes.Language.get(str(value)).language or value
    except ValueError:
        return value


def get_asset_image_matches(folder, file_name, listings):
    """Find the images for ``file_name`` in ``folder``, which is only listed if ``listings`` does not have it yet."""
    if folder not in listings:
        try:
            listings[folder] = os.listdir(folder)
        except OSError:
            return []
    files = [os.path.join(folder, name) for name in fnmatch.filter(listings[folder], f"{glob.escape(file_name)}*.*")]
    matches = [m for m in files if os.path.isfile(m) and os.path.splitext(m)[1].lower() in asset_image_extensions]
    exact_matches = []
    numbered_matches = []
    for match in matches:
        file_stem = os.path.splitext(os.path.basename(match))[0].lower()
        target_name = file_name.lower()
        if file_stem == target_name:
            exact_matches.append(match)
        elif re.match(rf"{re.escape(target_name)}-\d+$", file_stem):
            numbered_matches.append(match)
    return exact_matches or numbered_matches


show_translation = {
    "title": "show.title",
    "country": "show.country",
    "studio": "show.studio",
    "rating": "show.rating",
    "audienceRating": "show.audienceRating",
    "userRating": "show.userRating",
    "contentRating": "show.contentRating",
    "year": "show.year",
    "originallyAvailableAt": "show.originallyAvailableAt",
    "unmatched": "show.unmatched",
    "genre": "show.genre",
    "collection": "show.collection",
    "actor": "show.actor",
    "addedAt": "show.addedAt",
    "viewCount": "show.viewCount",
    "lastViewedAt": "show.lastViewedAt",
    "editionTitle": "show.editionTitle",
    "resolution": "episode.resolution",
    "hdr": "episode.hdr",
    "dovi": "episode.dovi",
    "subtitleLanguage": "episode.subtitleLanguage",
    "audioLanguage": "episode.audioLanguage",
    "trash": "episode.trash",
    "label": "show.label",
}
get_tags_translation = {"episode.actor": "actor"}
modifier_translation = {"": "", ".not": "!", ".is": "%3D", ".isnot": "!%3D", ".gt": "%3E%3E", ".gte": "%3E", ".lt": "%3C%3C", ".lte": "%3C", ".before": "%3C%3C", ".after": "%3E%3E", ".begins": "%3C", ".ends": "%3E", ".regex": "", ".rated": ""}
attribute_translation = {
    "aspect": "aspectRatio",
    "channels": "audioChannels",
    "audio_codec": "audioCodec",
    "audio_profile ": "audioProfile",
    "video_codec": "videoCodec",
    "video_profile": "videoProfile",
    "resolution": "videoResolution",
    "record_label": "studio",
    "similar_artist": "similar",
    "actor": "actors",
    "audience_rating": "audienceRating",
    "collection": "collections",
    "content_rating": "contentRating",
    "country": "countries",
    "critic_rating": "rating",
    "director": "directors",
    "genre": "genres",
    "label": "labels",
    "producer": "producers",
    "release": "originallyAvailableAt",
    "originally_available": "originallyAvailableAt",
    "added": "addedAt",
    "last_played": "lastViewedAt",
    "plays": "viewCount",
    "user_rating": "userRating",
    "writer": "writers",
    "mood": "moods",
    "style": "styles",
    "episode_number": "episodeNumber",
    "season_number": "seasonNumber",
    "original_title": "originalTitle",
    "edition": "editionTitle",
    "runtime": "duration",
    "season_title": "parentTitle",
    "episode_count": "leafCount",
    "versions": "media",
}
method_alias = {
    "actors": "actor",
    "role": "actor",
    "roles": "actor",
    "show_actor": "actor",
    "show_actors": "actor",
    "show_role": "actor",
    "show_roles": "actor",
    "collections": "collection",
    "plex_collection": "collection",
    "show_collections": "collection",
    "show_collection": "collection",
    "content_ratings": "content_rating",
    "contentRating": "content_rating",
    "contentRatings": "content_rating",
    "countries": "country",
    "decades": "decade",
    "directors": "director",
    "genres": "genre",
    "labels": "label",
    "item.label": "item_label",
    "collection_minimum": "minimum_items",
    "playlist_minimum": "minimum_items",
    "save_missing": "save_report",
    "rating": "critic_rating",
    "show_user_rating": "user_rating",
    "video_resolution": "resolution",
    "tmdb_trending": "tmdb_trending_daily",
    "play": "plays",
    "show_plays": "plays",
    "show_play": "plays",
    "episode_play": "episode_plays",
    "originally_available": "release",
    "episode_originally_available": "episode_air_date",
    "episode_release": "episode_air_date",
    "episode_released": "episode_air_date",
    "show_originally_available": "release",
    "show_release": "release",
    "show_air_date": "release",
    "released": "release",
    "show_released": "release",
    "max_age": "release",
    "studios": "studio",
    "networks": "network",
    "producers": "producer",
    "writers": "writer",
    "years": "year",
    "show_year": "year",
    "show_years": "year",
    "filter": "filters",
    "seasonyear": "year",
    "isadult": "adult",
    "startdate": "start",
    "enddate": "end",
    "averagescore": "score",
    "minimum_tag_percentage": "min_tag_percent",
    "minimumtagrank": "min_tag_percent",
    "minimum_tag_rank": "min_tag_percent",
    "anilist_tag": "anilist_search",
    "anilist_genre": "anilist_search",
    "anilist_season": "anilist_search",
    "mal_producer": "mal_studio",
    "mal_licensor": "mal_studio",
    "collection_changes_webhooks": "changes_webhooks",
    "radarr_add": "radarr_add_missing",
    "sonarr_add": "sonarr_add_missing",
    "collection_level": "builder_level",
    "overlay_level": "builder_level",
}
modifier_alias = {".greater": ".gt", ".less": ".lt"}
date_sub_mods = {"s": "Seconds", "m": "Minutes", "h": "Hours", "d": "Days", "w": "Weeks", "o": "Months", "y": "Years"}
album_sorting_options = {"default": -1, "newest": 0, "oldest": 1, "name": 2}
episode_sorting_options = {"default": -1, "oldest": 0, "newest": 1}
keep_episodes_options = {"all": 0, "5_latest": 5, "3_latest": 3, "latest": 1, "past_3": -3, "past_7": -7, "past_30": -30}
delete_episodes_options = {"never": 0, "day": 1, "week": 7, "month": 30, "refresh": 100}
season_display_options = {"default": -1, "show": 0, "hide": 1}
episode_ordering_options = {"default": None, "tmdb_aired": "tmdbAiring", "tvdb_aired": "tvdbAiring", "tvdb_dvd": "tvdbDvd", "tvdb_absolute": "tvdbAbsolute"}
plex_languages = [
    "default",
    "ar-SA",
    "ca-ES",
    "cs-CZ",
    "da-DK",
    "de-DE",
    "el-GR",
    "en-AU",
    "en-CA",
    "en-GB",
    "en-US",
    "es-ES",
    "es-MX",
    "et-EE",
    "fa-IR",
    "fi-FI",
    "fr-CA",
    "fr-FR",
    "he-IL",
    "hi-IN",
    "hu-HU",
    "id-ID",
    "it-IT",
    "ja-JP",
    "ko-KR",
    "lt-LT",
    "lv-LV",
    "nb-NO",
    "nl-NL",
    "pl-PL",
    "pt-BR",
    "pt-PT",
    "ro-RO",
    "ru-RU",
    "sk-SK",
    "sv-SE",
    "th-TH",
    "tr-TR",
    "uk-UA",
    "vi-VN",
    "zh-CN",
    "zh-HK",
    "zh-TW",
]
metadata_language_options = {lang.lower(): lang for lang in plex_languages}
metadata_language_options["default"] = None  # type: ignore[assignment]  # intentional: None signals "use Plex default"
use_original_title_options = {"default": -1, "no": 0, "yes": 1}
credits_detection_options = {"default": -1, "disabled": 0}
audio_language_options = {lang.lower(): lang for lang in plex_languages}
audio_language_options["en"] = "en"
subtitle_language_options = {lang.lower(): lang for lang in plex_languages}
subtitle_language_options["en"] = "en"
subtitle_mode_options = {"default": -1, "manual": 0, "foreign": 1, "always": 2}
collection_order_options = ["release", "alpha", "custom"]
collection_filtering_options = ["user", "admin"]
collection_mode_options = {"default": "default", "hide": "hide", "hide_items": "hideItems", "hideitems": "hideItems", "show_items": "showItems", "showitems": "showItems"}
builder_level_show_options = ["episode", "season"]
builder_level_music_options = ["album", "track"]
builder_level_options = builder_level_show_options + builder_level_music_options
collection_mode_keys = {-1: "default", 0: "hide", 1: "hideItems", 2: "showItems"}
collection_order_keys = {0: "release", 1: "alpha", 2: "custom"}
item_advance_keys = {
    "item_album_sorting": ("albumSort", album_sorting_options),
    "item_episode_sorting": ("episodeSort", episode_sorting_options),
    "item_keep_episodes": ("autoDeletionItemPolicyUnwatchedLibrary", keep_episodes_options),
    "item_delete_episodes": ("autoDeletionItemPolicyWatchedLibrary", delete_episodes_options),
    "item_season_display": ("flattenSeasons", season_display_options),
    "item_episode_ordering": ("showOrdering", episode_ordering_options),
    "item_metadata_language": ("languageOverride", metadata_language_options),
    "item_use_original_title": ("useOriginalTitle", use_original_title_options),
    "item_credits_detection": ("enableCreditsMarkerGeneration", credits_detection_options),
    "item_audio_language": ("audioLanguage", audio_language_options),
    "item_subtitle_language": ("subtitleLanguage", subtitle_language_options),
    "item_subtitle_mode": ("subtitleMode", subtitle_mode_options),
}
new_plex_agents = ["tv.plex.agents.movie", "tv.plex.agents.series"]
# Plex Media Server 1.43+ custom metadata providers. They can supply networks, but Plex offers no per-item metadata language or original title settings for them.
custom_agent_prefix = "tv.plex.agents.custom."
and_searches = [
    "title.and",
    "studio.and",
    "actor.and",
    "audio_language.and",
    "collection.and",
    "content_rating.and",
    "country.and",
    "director.and",
    "folder_location.and",
    "genre.and",
    "label.and",
    "network.and",
    "producer.and",
    "subtitle_language.and",
    "writer.and",
]
or_searches = [
    "title",
    "studio",
    "actor",
    "audio_language",
    "collection",
    "content_rating",
    "country",
    "director",
    "folder_location",
    "genre",
    "label",
    "network",
    "producer",
    "subtitle_language",
    "writer",
    "decade",
    "resolution",
    "year",
    "episode_title",
    "episode_year",
]
movie_only_searches = [
    "director",
    "director.not",
    "producer",
    "producer.not",
    "writer",
    "writer.not",
    "decade",
    "duplicate",
    "unplayed",
    "progress",
    "duration.gt",
    "duration.gte",
    "duration.lt",
    "duration.lte",
]
show_only_searches = [
    "network",
    "network.not",
    "season_collection",
    "season_collection.not",
    "episode_collection",
    "episode_collection.not",
    "season_label",
    "season_label.not",
    "episode_label",
    "episode_label.not",
    "episode_title",
    "episode_title.not",
    "episode_title.is",
    "episode_title.isnot",
    "episode_title.begins",
    "episode_title.ends",
    "episode_added",
    "episode_added.not",
    "episode_added.before",
    "episode_added.after",
    "episode_air_date",
    "episode_air_date.not",
    "episode_air_date.before",
    "episode_air_date.after",
    "episode_last_played",
    "episode_last_played.not",
    "episode_last_played.before",
    "episode_last_played.after",
    "episode_plays.gt",
    "episode_plays.gte",
    "episode_plays.lt",
    "episode_plays.lte",
    "watched_episode_count",
    "watched_episode_count.is",
    "watched_episode_count.isnot",
    "watched_episode_count.gt",
    "watched_episode_count.gte",
    "watched_episode_count.lt",
    "watched_episode_count.lte",
    "episode_user_rating.gt",
    "episode_user_rating.gte",
    "episode_user_rating.lt",
    "episode_user_rating.lte",
    "episode_user_rating.rated",
    "episode_critic_rating.gt",
    "episode_critic_rating.gte",
    "episode_critic_rating.lt",
    "episode_critic_rating.lte",
    "episode_critic_rating.rated",
    "episode_audience_rating.gt",
    "episode_audience_rating.gte",
    "episode_audience_rating.lt",
    "episode_audience_rating.lte",
    "episode_audience_rating.rated",
    "episode_year",
    "episode_year.not",
    "episode_year.gt",
    "episode_year.gte",
    "episode_year.lt",
    "episode_year.lte",
    "unplayed_episodes",
    "episode_unplayed",
    "episode_duplicate",
    "episode_progress",
    "episode_unmatched",
    "show_unmatched",
]
string_attributes = ["title", "studio", "edition", "episode_title", "artist_title", "album_title", "album_record_label", "record_label", "track_title", "audio_codec"]
string_modifiers = ["", ".not", ".is", ".isnot", ".begins", ".ends"]
boolean_attributes = [
    "dovi",
    "hdr",
    "hdr10plus",
    "atmos",
    "unmatched",
    "duplicate",
    "unplayed",
    "progress",
    "trash",
    "unplayed_episodes",
    "episode_unplayed",
    "episode_duplicate",
    "episode_progress",
    "episode_unmatched",
    "show_unmatched",
    "artist_unmatched",
    "album_unmatched",
    "track_trash",
]
tmdb_attributes = ["actor", "director", "producer", "writer"]
date_attributes = [
    "added",
    "episode_added",
    "release",
    "episode_air_date",
    "last_played",
    "episode_last_played",
    "artist_added",
    "date_artist_added",
    "artist_last_played",
    "album_last_played",
    "album_added",
    "album_released",
    "date_album_added",
    "date_album_released",
    "track_last_played",
    "track_last_skipped",
    "track_last_rated",
    "track_added",
    "track_added_at",
]
date_modifiers = ["", ".not", ".before", ".after", ".last", ".notlast"]
year_attributes = ["decade", "year", "episode_year", "album_year", "album_decade"]
number_attributes = ["plays", "episode_plays", "watched_episode_count", "album_plays", "track_plays", "track_skips", "commonsense_rating"] + year_attributes
number_modifiers = [".is", ".isnot", ".gt", ".gte", ".lt", ".lte"]
float_attributes = [
    "user_rating",
    "episode_user_rating",
    "critic_rating",
    "episode_critic_rating",
    "audience_rating",
    "episode_audience_rating",
    "duration",
    "artist_user_rating",
    "artist_rating",
    "album_user_rating",
    "album_rating",
    "album_critic_rating",
    "track_user_rating",
    "track_rating",
]
float_modifiers = number_modifiers + [".rated"]
search_display = {"added": "Date Added", "release": "Release Date", "folder_location": "Folder Location", "hdr": "HDR", "progress": "In Progress", "episode_progress": "Episode In Progress"}
tag_attributes = [
    "actor",
    "episode_actor",
    "audio_language",
    "collection",
    "content_rating",
    "country",
    "director",
    "folder_location",
    "genre",
    "label",
    "season_label",
    "episode_label",
    "network",
    "producer",
    "resolution",
    "studio",
    "subtitle_language",
    "writer",
    "season_collection",
    "episode_collection",
    "edition",
    "artist_genre",
    "artist_collection",
    "artist_country",
    "artist_mood",
    "artist_label",
    "artist_style",
    "album_genre",
    "album_mood",
    "album_style",
    "album_format",
    "album_type",
    "album_collection",
    "album_source",
    "album_label",
    "track_mood",
    "track_genre",
    "track_source",
    "track_label",
]
tag_modifiers = ["", ".not", ".regex"]
no_not_mods = ["resolution", "decade", "album_decade"]
searches = (
    boolean_attributes
    + [f"{f}{m}" for f in string_attributes for m in string_modifiers]
    + [f"{f}{m}" for f in tag_attributes + year_attributes for m in tag_modifiers if f not in no_not_mods or m != ".not"]
    + [f"{f}{m}" for f in date_attributes for m in date_modifiers]
    + number_attributes
    + [f"{f}{m}" for f in number_attributes for m in number_modifiers if f not in no_not_mods or m != ".isnot"]
    + ["commonsense_rating"]
    + float_attributes
    + [f"{f}{m}" for f in float_attributes for m in float_modifiers if f != "duration" or m != ".rated"]
)
shared_music_searches = [search for search in dict.fromkeys(searches) if search == "year" or search.startswith("year.")] + ["unmatched", "trash"]
music_searches = [a for a in searches if a.startswith(("artist", "album", "track", "date_album"))] + [f"date_artist_added{modifier}" for modifier in date_modifiers] + [f"record_label{modifier}" for modifier in string_modifiers]
track_only_searches = ["folder_location", "folder_location.not", "folder_location.regex"] + [f"audio_codec{modifier}" for modifier in string_modifiers]
movie_sorts = {
    "title.asc": "titleSort",
    "title.desc": "titleSort%3Adesc",
    "year.asc": "year",
    "year.desc": "year%3Adesc",
    "originally_available.asc": "originallyAvailableAt",
    "originally_available.desc": "originallyAvailableAt%3Adesc",
    "release.asc": "originallyAvailableAt",
    "release.desc": "originallyAvailableAt%3Adesc",
    "critic_rating.asc": "rating",
    "critic_rating.desc": "rating%3Adesc",
    "audience_rating.asc": "audienceRating",
    "audience_rating.desc": "audienceRating%3Adesc",
    "user_rating.asc": "userRating",
    "user_rating.desc": "userRating%3Adesc",
    "content_rating.asc": "contentRating",
    "content_rating.desc": "contentRating%3Adesc",
    "duration.asc": "duration",
    "duration.desc": "duration%3Adesc",
    "progress.asc": "viewOffset",
    "progress.desc": "viewOffset%3Adesc",
    "plays.asc": "viewCount",
    "plays.desc": "viewCount%3Adesc",
    "added.asc": "addedAt",
    "added.desc": "addedAt%3Adesc",
    "viewed.asc": "lastViewedAt",
    "viewed.desc": "lastViewedAt%3Adesc",
    "resolution.asc": "mediaHeight",
    "resolution.desc": "mediaHeight%3Adesc",
    "bitrate.asc": "mediaBitrate",
    "bitrate.desc": "mediaBitrate%3Adesc",
    "random": "random",
}
show_sorts = {
    "title.asc": "titleSort",
    "title.desc": "titleSort%3Adesc",
    "year.asc": "year",
    "year.desc": "year%3Adesc",
    "originally_available.asc": "originallyAvailableAt",
    "originally_available.desc": "originallyAvailableAt%3Adesc",
    "episode_originally_available.asc": "episode.originallyAvailableAt",
    "episode_originally_available.desc": "episode.originallyAvailableAt%3Adesc",
    "release.asc": "originallyAvailableAt",
    "release.desc": "originallyAvailableAt%3Adesc",
    "episode_release.asc": "episode.originallyAvailableAt",
    "episode_release.desc": "episode.originallyAvailableAt%3Adesc",
    "critic_rating.asc": "rating",
    "critic_rating.desc": "rating%3Adesc",
    "audience_rating.asc": "audienceRating",
    "audience_rating.desc": "audienceRating%3Adesc",
    "user_rating.asc": "userRating",
    "user_rating.desc": "userRating%3Adesc",
    "content_rating.asc": "contentRating",
    "content_rating.desc": "contentRating%3Adesc",
    "unplayed.asc": "unviewedLeafCount",
    "unplayed.desc": "unviewedLeafCount%3Adesc",
    "episode_added.asc": "episode.addedAt",
    "episode_added.desc": "episode.addedAt%3Adesc",
    "added.asc": "addedAt",
    "added.desc": "addedAt%3Adesc",
    "viewed.asc": "lastViewedAt",
    "viewed.desc": "lastViewedAt%3Adesc",
    "random": "random",
}
season_sorts = {
    "season.asc": "season.index%2Cseason.titleSort",
    "season.desc": "season.index%3Adesc%2Cseason.titleSort",
    "show.asc": "show.titleSort%2Cindex",
    "show.desc": "show.titleSort%3Adesc%2Cindex",
    "user_rating.asc": "userRating",
    "user_rating.desc": "userRating%3Adesc",
    "added.asc": "addedAt",
    "added.desc": "addedAt%3Adesc",
    "random": "random",
}
episode_sorts = {
    "title.asc": "titleSort",
    "title.desc": "titleSort%3Adesc",
    "show.asc": "show.titleSort%2Cseason.index%3AnullsLast%2Cepisode.index%3AnullsLast%2Cepisode.originallyAvailableAt%3AnullsLast%2Cepisode.titleSort%2Cepisode.id",
    "show.desc": "show.titleSort%3Adesc%2Cseason.index%3AnullsLast%2Cepisode.index%3AnullsLast%2Cepisode.originallyAvailableAt%3AnullsLast%2Cepisode.titleSort%2Cepisode.id",
    "year.asc": "year",
    "year.desc": "year%3Adesc",
    "originally_available.asc": "originallyAvailableAt",
    "originally_available.desc": "originallyAvailableAt%3Adesc",
    "episode_originally_available.asc": "episode.originallyAvailableAt",
    "episode_originally_available.desc": "episode.originallyAvailableAt%3Adesc",
    "release.asc": "originallyAvailableAt",
    "release.desc": "originallyAvailableAt%3Adesc",
    "episode_release.asc": "episode.originallyAvailableAt",
    "episode_release.desc": "episode.originallyAvailableAt%3Adesc",
    "critic_rating.asc": "rating",
    "critic_rating.desc": "rating%3Adesc",
    "audience_rating.asc": "audienceRating",
    "audience_rating.desc": "audienceRating%3Adesc",
    "user_rating.asc": "userRating",
    "user_rating.desc": "userRating%3Adesc",
    "duration.asc": "duration",
    "duration.desc": "duration%3Adesc",
    "progress.asc": "viewOffset",
    "progress.desc": "viewOffset%3Adesc",
    "plays.asc": "viewCount",
    "plays.desc": "viewCount%3Adesc",
    "added.asc": "addedAt",
    "added.desc": "addedAt%3Adesc",
    "viewed.asc": "lastViewedAt",
    "viewed.desc": "lastViewedAt%3Adesc",
    "resolution.asc": "mediaHeight",
    "resolution.desc": "mediaHeight%3Adesc",
    "bitrate.asc": "mediaBitrate",
    "bitrate.desc": "mediaBitrate%3Adesc",
    "random": "random",
}
artist_sorts = {
    "title.asc": "titleSort",
    "title.desc": "titleSort%3Adesc",
    "user_rating.asc": "userRating",
    "user_rating.desc": "userRating%3Adesc",
    "added.asc": "addedAt",
    "added.desc": "addedAt%3Adesc",
    "played.asc": "lastViewedAt",
    "played.desc": "lastViewedAt%3Adesc",
    "plays.asc": "viewCount",
    "plays.desc": "viewCount%3Adesc",
    "random": "random",
}
album_sorts = {
    "title.asc": "titleSort",
    "title.desc": "titleSort%3Adesc",
    "album_artist.asc": "artist.titleSort%2Calbum.titleSort%2Calbum.index%2Calbum.id%2Calbum.originallyAvailableAt",
    "album_artist.desc": "artist.titleSort%3Adesc%2Calbum.titleSort%2Calbum.index%2Calbum.id%2Calbum.originallyAvailableAt",
    "year.asc": "year",
    "year.desc": "year%3Adesc",
    "originally_available.asc": "originallyAvailableAt",
    "originally_available.desc": "originallyAvailableAt%3Adesc",
    "release.asc": "originallyAvailableAt",
    "release.desc": "originallyAvailableAt%3Adesc",
    "critic_rating.asc": "rating",
    "critic_rating.desc": "rating%3Adesc",
    "user_rating.asc": "userRating",
    "user_rating.desc": "userRating%3Adesc",
    "added.asc": "addedAt",
    "added.desc": "addedAt%3Adesc",
    "played.asc": "lastViewedAt",
    "played.desc": "lastViewedAt%3Adesc",
    "plays.asc": "viewCount",
    "plays.desc": "viewCount%3Adesc",
    "random": "random",
}
track_sorts = {
    "title.asc": "titleSort",
    "title.desc": "titleSort%3Adesc",
    "album_artist.asc": "artist.titleSort%2Calbum.titleSort%2Calbum.year%2Ctrack.absoluteIndex%2Ctrack.index%2Ctrack.titleSort%2Ctrack.id",
    "album_artist.desc": "artist.titleSort%3Adesc%2Calbum.titleSort%2Calbum.year%2Ctrack.absoluteIndex%2Ctrack.index%2Ctrack.titleSort%2Ctrack.id",
    "artist.asc": "originalTitle",
    "artist.desc": "originalTitle%3Adesc",
    "album.asc": "album.titleSort",
    "album.desc": "album.titleSort%3Adesc",
    "user_rating.asc": "userRating",
    "user_rating.desc": "userRating%3Adesc",
    "duration.asc": "duration",
    "duration.desc": "duration%3Adesc",
    "plays.asc": "viewCount",
    "plays.desc": "viewCount%3Adesc",
    "added.asc": "addedAt",
    "added.desc": "addedAt%3Adesc",
    "played.asc": "lastViewedAt",
    "played.desc": "lastViewedAt%3Adesc",
    "rated.asc": "lastRatedAt",
    "rated.desc": "lastRatedAt%3Adesc",
    "popularity.asc": "ratingCount",
    "popularity.desc": "ratingCount%3Adesc",
    "bitrate.asc": "mediaBitrate",
    "bitrate.desc": "mediaBitrate%3Adesc",
    "random": "random",
}
sort_types = {
    "movie": ("title.asc", 1, movie_sorts),
    "show": ("title.asc", 2, show_sorts),
    "season": ("season.asc", 3, season_sorts),
    "episode": ("title.asc", 4, episode_sorts),
    "artist": ("title.asc", 8, artist_sorts),
    "album": ("title.asc", 9, album_sorts),
    "track": ("title.asc", 10, track_sorts),
}
watchlist_sorts = {
    "added.asc": "watchlistedAt:asc",
    "added.desc": "watchlistedAt:desc",
    "title.asc": "titleSort:asc",
    "title.desc": "titleSort:desc",
    "release.asc": "originallyAvailableAt:asc",
    "release.desc": "originallyAvailableAt:desc",
    "critic_rating.asc": "rating:asc",
    "critic_rating.desc": "rating:desc",
}

MAX_IMAGE_SIZE = 10480000  # a little less than 10MB


class TracedPlexServer(PlexServer):
    def query(self, key, method=None, headers=None, params=None, timeout=None, **kwargs):
        if not logger.is_trace:
            return super().query(key, method=method, headers=headers, params=params, timeout=timeout, **kwargs)

        # Keep item paths visible without logging query parameters, headers, or bodies.
        path = urlparse(key).path
        verb = getattr(method, "__name__", "GET").upper() if method else "GET"
        effective_timeout = self._timeout if timeout is None else timeout
        request = f"{verb} {path} (timeout: {effective_timeout}s)"
        logger.trace(f"Plex request starting: {request}")
        started = time.monotonic()
        try:
            result = super().query(key, method=method, headers=headers, params=params, timeout=timeout, **kwargs)
        except Exception as error:
            logger.trace(f"Plex request failed: {request} after {time.monotonic() - started:.3f}s ({type(error).__name__})")
            raise
        logger.trace(f"Plex request completed: {request} after {time.monotonic() - started:.3f}s")
        return result


class Plex(Library):
    def __init__(self, config, params):
        if isinstance(params, dict) and params.get("server") is None and isinstance(params.get("plex"), dict):
            params["server"] = PlexMediaServer.from_config(params["plex"])
        super().__init__(config, params)
        server = self.server
        if not isinstance(server, PlexMediaServer):
            raise Failed("Plex Error: Library is not connected to a Plex server")
        self.plex = params["plex"]
        self.url = server.url
        self.clean_bundles = params["plex"]["clean_bundles"]
        self.empty_trash = params["plex"]["empty_trash"]
        self.optimize = params["plex"]["optimize"]
        self.session = self.config.Requests.session
        if server.verify_ssl is False and self.config.Requests.global_ssl is True:
            logger.debug("Overriding verify_ssl to False for Plex connection")
            self.session = self.config.Requests.create_session(verify_ssl=False, url=self.url)
        if server.verify_ssl is True and self.config.Requests.global_ssl is False:
            logger.debug("Overriding verify_ssl to True for Plex connection")
            self.session = self.config.Requests.create_session()
        self.token = server.token
        self.timeout = server.timeout
        logger.secret(self.url)
        logger.secret(self.token)
        try:
            self.PlexServer = TracedPlexServer(baseurl=self.url, token=self.token, session=self.session, timeout=self.timeout)
            timings.registry.set_plex_hostname(self.url)
            plexapi.server.TIMEOUT = self.timeout  # pyright: ignore[reportOptionalMemberAccess,reportAttributeAccessIssue]
            os.environ["PLEXAPI_PLEXAPI_TIMEOUT"] = str(self.timeout)
            logger.info(f"Connected to server {self.PlexServer.friendlyName} version {self.PlexServer.version}")
            logger.info(f"Running on {self.PlexServer.platform} version {self.PlexServer.platformVersion}")
            srv_settings = self.PlexServer.settings
            self._apply_db_cache(server.db_cache)
            try:
                chl_num = srv_settings.get("butlerUpdateChannel").value
                if chl_num == "16":
                    uc_str = "Public update channel."
                elif chl_num == "8":
                    uc_str = "PlexPass update channel."
                else:
                    uc_str = f"Unknown update channel: {chl_num}."
            except NotFound:
                uc_str = "Unknown update channel."
            logger.info(f"PlexPass: {self.PlexServer.myPlexSubscription} on {uc_str}")
            try:
                logger.info(f"Scheduled maintenance running between {srv_settings.get('butlerStartHour').value}:00 and {srv_settings.get('butlerEndHour').value}:00")
            except NotFound:
                logger.info("Scheduled maintenance times could not be found")
        except Unauthorized:
            logger.info("Plex Error: Plex connection attempt returned 'Unauthorized'")
            raise Failed("Plex Error: Plex token is invalid")
        except ConnectTimeout:
            raise Failed(f"Plex Error: Plex did not respond within the {self.timeout}-second timeout.")
        except ValueError as e:
            logger.info("Plex Error: Plex connection attempt returned 'ValueError'")
            logger.stacktrace()
            raise Failed(f"Plex Error: {e}")
        except (ConnectionError, ParseError):
            logger.info("Plex Error: Plex connection attempt returned 'ConnectionError' or 'ParseError'")
            logger.stacktrace()
            raise Failed("Plex Error: Plex URL is probably invalid")
        self.Plex: LibrarySection = None  # type: ignore[assignment]  # guaranteed non-None after __init__ raises if not found
        library_names = []
        for s in self.PlexServer.library.sections():
            library_names.append(s.title)
            if s.title == params["name"]:
                self.Plex = s
                break
        if not self.Plex:
            raise Failed(f"Plex Error: Plex Library '{params['name']}' not found. Options: {library_names}")
        if self.Plex.type not in library_types:
            raise Failed("Plex Error: Plex Library must be a Movies, TV Shows, or Music library")
        if not self.Plex.allowSync:
            raise Failed("Plex Error: Plex Token is read only. Please get a new token")

        self.type = self.Plex.type.capitalize()
        self.plex_pass = self.PlexServer.myPlexSubscription
        self._users = []
        self._all_items = []
        self._account = None
        self._language_choice_cache = {}
        self.agent = self.Plex.agent
        self.scanner = self.Plex.scanner
        source_setting = next((s for s in self.Plex.settings() if s.id in ["ratingsSource"]), None)  # type: ignore[union-attr]
        try:
            self.ratings_source = source_setting.enumValues[source_setting.value] if source_setting else "N/A"
        except Exception:
            self.ratings_source = "N/A"
        self.is_movie = self.type == "Movie"
        self.is_show = self.type == "Show"
        self.is_music = self.type == "Artist"
        self.is_other = self.agent == "com.plexapp.agents.none"
        if self.is_other and self.type == "Movie":
            self.type = "Video"
        if not self.is_music and self.update_blank_track_titles:
            self.update_blank_track_titles = False
            logger.error("update_blank_track_titles library operation only works with music libraries")
        logger.info(f"Connected to library {params['name']}")
        logger.info(f"Type: {self.type}")
        logger.info(f"Agent: {self.agent}")
        logger.info(f"Scanner: {self.scanner}")
        logger.info(f"Ratings Source: {self.ratings_source}")

    def notify(self, text, collection=None, critical=True):
        self.config.notify(text, server=self.PlexServer.friendlyName, library=self.name, collection=collection, critical=critical)

    def notify_delete(self, message, playlist=False):
        self.config.notify_delete(message, server=self.PlexServer.friendlyName, library=None if playlist else self.name)

    def set_server_preroll(self, preroll):
        self.PlexServer.settings.get("cinemaTrailersPrerollID").set(preroll)
        self.PlexServer.settings.save()

    def get_all_collections(self, label=None):
        args = "?type=18"
        if label:
            label_id = next((c.key for c in self.get_tags("label") if c.title == label), None)  # type: ignore[union-attr] # noqa
            if label_id:
                args = f"{args}&label={label_id}"
            else:
                return []
        return self.fetchItems(args)

    @PLEX_RETRY
    def search(self, title=None, sort=None, maxresults=None, libtype=None, **kwargs):
        items = self.Plex.search(title=title, sort=sort, maxresults=maxresults, libtype=libtype, **kwargs)
        if getattr(self, "has_schedule_scope", False):
            return [item for item in items if not isinstance(item, (Movie, Show, Season, Episode, Artist, Album, Track)) or self.is_scheduled_item(item)]
        return items

    @PLEX_RETRY
    def exact_search(self, title, libtype=None, year=None):
        terms = {"title=": title}
        if year:
            terms["year"] = year
        items = self.Plex.search(libtype=libtype, **terms)
        if getattr(self, "has_schedule_scope", False):
            return [item for item in items if not isinstance(item, (Movie, Show, Season, Episode, Artist, Album, Track)) or self.is_scheduled_item(item)]
        return items

    def fetch_item(self, item):
        if isinstance(item, (Movie, Show, Season, Episode, Artist, Album, Track)):
            return self.reload(item)
        key = int(item)
        if key in self.cached_items:
            return self.reload(self.cached_items[key][0])
        try:
            current = self.fetchItem(key)
            if isinstance(current, (Movie, Show, Season, Episode, Artist, Album, Track)):
                self._cache_loaded_items([current])
                return self.reload(current)
        except (BadRequest, NotFound) as e:
            logger.trace(e)
        raise Failed(f"Plex Error: Item {item} not found")

    def prefetch_items(self, rating_keys):
        """Load the items that are not cached yet with up to 100 per request, so fetch_item() finds them. Whatever is missing afterwards is left to fetch_item()."""
        keys = [key for key in dict.fromkeys(rating_keys) if key not in self.cached_items]
        for i in range(0, len(keys), 100):
            path = f"/library/metadata/{','.join(str(key) for key in keys[i : i + 100])}"
            try:
                with timings.tag_context("fetch_item_batch"):
                    # Not PlexServer.fetchItems(), which gives every item the library of the first one.
                    items = self.PlexServer.findItems(self.PlexServer.query(path), initpath=path)
                self._cache_loaded_items([item for item in items if isinstance(item, (Movie, Show, Season, Episode, Artist, Album, Track))])
            except Exception as e:
                logger.trace(f"Plex batch failed, loading the items one by one: {e}")
                return

    def _cache_loaded_items(self, items):
        """Cache items just read from /library/metadata as fully loaded, because reload() would send the same request again."""
        loaded = set()
        for item in items:
            if item.ratingKey not in self.cached_items:
                item._initpath = f"/library/metadata/{item.ratingKey}"
                item._autoReload = False
                self.cached_items[item.ratingKey] = (item, True)
                loaded.add(item.ratingKey)
        for key in [k for k in self.filter_attr_cache if k[0] in loaded]:
            del self.filter_attr_cache[key]

    @PLEX_RETRY
    def fetchItem(self, data):
        # Tagged to confirm this is the mystery batchable-but-untagged single-item GET population found by the reload-origin census - see perf-results-log.md.
        with timings.tag_context("fetch_item"):
            return self.PlexServer.fetchItem(data)

    @PLEX_RETRY
    def fetchItems(self, uri_args, target_keys=None):
        if target_keys:
            keys_str = ",".join(str(k) for k in target_keys)
            key = f"/library/sections/{self.Plex.key}/all{uri_args if uri_args else ''}{'&' if uri_args else '?'}id={keys_str}&includeGuids=1"
            items = self.Plex.fetchItems(key)
            return items

        return self.Plex.fetchItems(f"/library/sections/{self.Plex.key}/all{'' if uri_args is None else uri_args}")

    def get_all(self, builder_level=None, load=False, ignore_schedule_scope=False, target_keys=None):
        cache_top_level = builder_level in [None, "show", "artist", "movie"]
        if load and cache_top_level:
            self._all_items = []

        if target_keys:
            logger.info(f"Directly fetching {len(target_keys)} target item(s) from Library: {self.name}")

            keys_str = ",".join(str(k) for k in target_keys)
            key = f"/library/metadata/{keys_str}?includeGuids=1"

            data = self.Plex._server.query(key)
            results = self.Plex.findItems(data, initpath=key)

            return filter_items(results, self.Plex, builder_level)

        if self._all_items and cache_top_level:
            if not ignore_schedule_scope and getattr(self, "has_schedule_scope", False):
                return [item for item in self._all_items if item.ratingKey in self.scheduled_item_keys]
            return self._all_items

        builder_type = builder_level if builder_level else self.Plex.TYPE
        if not builder_level:
            builder_level = self.type
        logger.info(f"Loading All {builder_level.capitalize()}s from Library: {self.name}")
        key = f"/library/sections/{self.Plex.key}/all?includeGuids=1&type={utils.searchType(builder_type)}"
        container_start = 0
        container_size: int = plexapi.X_PLEX_CONTAINER_SIZE  # type: ignore[assignment]
        results = []
        total_size = 1
        while total_size > len(results) and container_start <= total_size:
            data = self.Plex._server.query(key, headers={"X-Plex-Container-Start": str(container_start), "X-Plex-Container-Size": str(container_size)})
            subresults = self.Plex.findItems(data, initpath=key)
            total_size = utils.cast(int, data.attrib.get("totalSize") or data.attrib.get("size")) or len(subresults)

            librarySectionID = utils.cast(int, data.attrib.get("librarySectionID"))
            if librarySectionID:
                for item in subresults:
                    item.librarySectionID = librarySectionID  # type: ignore[union-attr]

            results.extend(subresults)
            container_start += container_size
            logger.ghost(f"Loaded: {total_size if container_start > total_size else container_start}/{total_size}")

        logger.info(f"Loaded {total_size} {builder_level.capitalize()}s")
        if cache_top_level:
            self._all_items = results
        if cache_top_level and not ignore_schedule_scope and getattr(self, "has_schedule_scope", False):
            return [item for item in results if item.ratingKey in self.scheduled_item_keys]
        return results

    def get_items_added_since(self, builder_level, cutoff):
        """Load newest Plex items until reaching an item older than ``cutoff``."""
        logger.info(f"Loading {builder_level.capitalize()}s Added Since {cutoff.date()} from Library: {self.name}")
        key = f"/library/sections/{self.Plex.key}/all?includeGuids=1&type={utils.searchType(builder_level)}&sort=addedAt%3Adesc"
        container_start = 0
        container_size: int = plexapi.X_PLEX_CONTAINER_SIZE  # type: ignore[assignment]
        results = []
        total_size = 1
        while total_size > container_start:
            data = self.Plex._server.query(key, headers={"X-Plex-Container-Start": str(container_start), "X-Plex-Container-Size": str(container_size)})
            subresults = self.Plex.findItems(data, initpath=key)
            total_size = utils.cast(int, data.attrib.get("totalSize") or data.attrib.get("size")) or len(subresults)
            for item in subresults:
                added_at = getattr(item, "addedAt", None)
                if not added_at:
                    return results
                added_at = added_at.replace(tzinfo=timezone.utc) if added_at.tzinfo is None else added_at.astimezone(timezone.utc)
                if added_at < cutoff:
                    return results
                results.append(item)
            container_start += container_size
            logger.ghost(f"Loaded: {min(container_start, total_size)}/{total_size}")
        logger.info(f"Loaded {len(results)} {builder_level.capitalize()}s Added Since {cutoff.date()}")
        return results

    def upload_theme(self, item, url=None, filepath=None):
        self.require(Capability.UPLOAD_THEME_SONG)
        self.require(Capability.UPLOAD_THEME_VIDEO)
        key = f"/library/metadata/{item.ratingKey}/themes"
        if url:
            self.PlexServer.query(f"{key}?url={quote_plus(url)}", method=self.PlexServer._session.post)
        elif filepath:
            with open(filepath, "rb") as theme_file:
                self.PlexServer.query(key, method=self.PlexServer._session.post, data=theme_file.read())

    @PLEX_RETRY
    def create_playlist(self, name, items):
        self.require(Capability.CREATE_PLAYLIST)
        return self.PlexServer.createPlaylist(name, items=items)

    @PLEX_RETRY
    def moveItem(self, obj, item, after):
        try:
            obj.moveItem(item, after=after)
        except (BadRequest, NotFound, Unauthorized) as e:
            logger.error(e)
            raise Failed(f"Plex Error: Failed to move {util.item_title(item)}: {e}") from e

    @PLEX_RETRY
    def query(self, method):
        return method()

    def delete(self, obj, notify=True, delete_message=None):
        try:
            result = self.query(obj.delete)
        except Exception:
            logger.stacktrace()
            raise Failed(f"Plex Error: Failed to delete {obj.title}")
        if notify:
            is_playlist = isinstance(obj, Playlist) or getattr(obj, "type", None) == "playlist"
            self.notify_delete(delete_message or f"{'Playlist' if is_playlist else 'Collection'} {obj.title} deleted", playlist=is_playlist)
        return result

    def delete_collection(self, obj, notify=True, delete_message=None):
        self.require(Capability.DELETE_COLLECTION)
        result = self.delete(obj, notify=notify, delete_message=delete_message)
        self.stats["deleted"] += 1
        return result

    def _apply_db_cache(self, wanted):
        """Sets the server's DatabaseCacheSize to ``db_cache`` when it differs. No value or 0 leaves the setting alone."""
        try:
            db_cache = self.PlexServer.settings.get("DatabaseCacheSize")
        except NotFound:
            logger.info("Plex DB cache setting: Unknown")
            return
        logger.info(f"Plex DB cache setting: {db_cache.value} MB")
        if wanted and wanted != db_cache.value:
            db_cache.set(wanted)
            self.PlexServer.settings.save()
            logger.info(f"Plex DB Cache updated to {wanted} MB")
            logger.warning(f"Plex Warning: The new DB cache size of {wanted} MB takes effect after Plex Media Server is restarted")

    @PLEX_RETRY
    def query_data(self, method, data):
        return method(data)

    @PLEX_RETRY
    def tag_edit(self, item, attribute, data, locked=True, remove=False):
        return item.editTags(attribute, data, locked=locked, remove=remove)

    @PLEX_RETRY
    def query_collection(self, item, collection, locked=True, add=True):
        try:
            if add:
                item.addCollection(collection, locked=locked)
            else:
                item.removeCollection(collection, locked=locked)
        except (BadRequest, NotFound, Unauthorized) as e:
            action = "add" if add else "remove"
            preposition = "to" if add else "from"
            raise Failed(f"Plex Error: Failed to {action} collection '{collection}' {preposition} {util.item_title(item)}: {e}") from e

    @PLEX_RETRY
    def collection_mode_query(self, collection, data):
        collection.modeUpdate(mode=data)

    @PLEX_RETRY
    def collection_order_query(self, collection, data):
        collection.sortUpdate(sort=data)

    @PLEX_RETRY
    def item_labels(self, item):
        self.require(Capability.GET_ITEM_LABELS)
        try:
            return item.labels
        except BadRequest:
            raise Failed(f"Item: {item.title} Labels failed to load")

    def find_poster_url(self, item):
        if isinstance(item, Movie):
            if item.ratingKey in self.movie_rating_key_map:
                return self.config.TMDb.get_movie(self.movie_rating_key_map[item.ratingKey]).poster_url
        elif isinstance(item, (Show, Season, Episode)):
            check_key = item.ratingKey if isinstance(item, Show) else item.show().ratingKey  # type: ignore[union-attr]
            if check_key in self.show_rating_key_map:
                tmdb_id = self.config.Convert.tvdb_to_tmdb(self.show_rating_key_map[check_key])
                if isinstance(item, Show) and item.ratingKey in self.show_rating_key_map:
                    return self.config.TMDb.get_show(tmdb_id).poster_url
                elif isinstance(item, Season):
                    return self.config.TMDb.get_season(tmdb_id, item.seasonNumber).poster_url
                elif isinstance(item, Episode):
                    return self.config.TMDb.get_episode(tmdb_id, item.seasonNumber, item.episodeNumber).still_url

    def item_posters(self, item, providers=None):
        if providers is None:
            providers = ["plex", "tmdb"]
        image_url = None
        for provider in providers:
            if provider == "plex":
                for poster in item.posters():
                    if poster.key.startswith("/"):
                        image_url = f"{self.url}{poster.key}&X-Plex-Token={self.token}"
                        if poster.ratingKey.startswith("upload"):
                            try:
                                self.check_image_for_overlay(image_url, os.path.join(self.overlay_backup, "temp"), remove=True)
                            except Failed as e:
                                logger.trace(f"Plex Error: {e}")
                                image_url = None
                                continue
                    else:
                        image_url = poster.key
                    break
            if provider == "tmdb":
                try:
                    image_url = self.find_poster_url(item)
                except Failed as e:
                    logger.trace(e)
                    continue
            if image_url:
                break
        if not image_url and "plex" in providers and isinstance(item, Season):
            for poster in item.show().posters():  # type: ignore[union-attr]
                if poster.key.startswith("/"):
                    image_url = f"{self.url}{poster.key}&X-Plex-Token={self.token}"
                    if poster.ratingKey.startswith("upload"):
                        try:
                            self.check_image_for_overlay(image_url, os.path.join(self.overlay_backup, "temp"), remove=True)
                        except Failed as e:
                            logger.trace(f"Plex Error: {e}")
                            image_url = None
                            continue
                else:
                    image_url = poster.key
                break
        if not image_url:
            raise Failed("Overlay Error: No Poster found to reset")
        return image_url

    def item_reload(self, item, exclude_elements=None):
        # Tagged so the census can isolate single-item reload GETs (the read-batching candidate) from every other kind of plex network call - see perf-results-log.md's call census entry.
        reload_options = {
            "checkFiles": False,
            "includeAllConcerts": False,
            "includeBandwidths": False,
            "includeChapters": False,
            "includeChildren": False,
            "includeConcerts": False,
            "includeExternalMedia": False,
            "includeExtras": False,
            "includeFields": False,
            "includeGeolocation": False,
            "includeLoudnessRamps": False,
            "includeMarkers": False,
            "includeOnDeck": False,
            "includePopularLeaves": False,
            "includeRelated": False,
            "includeRelatedCount": 0,
            "includeReviews": False,
            "includeStations": False,
        }
        if exclude_elements:
            reload_options["excludeElements"] = exclude_elements
        with timings.tag_context("item_reload"):
            item.reload(**reload_options)
        item._autoReload = False
        return item

    def load_from_cache(self, rating_key):
        if rating_key in self.cached_items:
            item, _ = self.cached_items[rating_key]
            return item

    def load_list_from_cache(self, rating_keys):
        item_list = []
        for rating_key in rating_keys:
            item = self.load_from_cache(rating_key)
            if item:
                item_list.append(item)
        return item_list

    def validate_image_size(self, image):
        image_size = os.path.getsize(image.location)
        if image_size < MAX_IMAGE_SIZE:
            return True
        else:
            logger.error(f"Image too large: {image.location}, bytes {image_size}, MAX {MAX_IMAGE_SIZE}")
            return False

    @PLEX_RETRY
    def reload(self, item, force=False, exclude_elements=None):
        is_full = False
        if not force and item.ratingKey in self.cached_items:
            item, is_full = self.cached_items[item.ratingKey]
        try:
            if not is_full or force:
                if exclude_elements:
                    self.item_reload(item, exclude_elements=exclude_elements)
                    # The requested payload is sufficient for its caller, but later stages
                    # may need an excluded element and must be allowed to perform a full reload.
                    self.cached_items[item.ratingKey] = (item, False)
                else:
                    self.item_reload(item)
                    self.cached_items[item.ratingKey] = (item, True)
                # A real reload means this item's data may have changed - drop any cached_item_attr() reads for it so check_filter re-reads fresh values.
                for key in [k for k in self.filter_attr_cache if k[0] == item.ratingKey]:
                    del self.filter_attr_cache[key]
        except (BadRequest, NotFound) as e:
            logger.stacktrace()
            raise Failed(f"Item Failed to Load: {e}")
        return item

    def bulk_reload(self, items, force=False):
        # Pre-warms cached_items via PMS's batched /library/metadata/{ids} endpoint (Probe 2: ~1.68x/item) so later reload()/item_reload() calls become cache hits instead of one request per item.
        with timings.tag_context("item_reload_batch"):
            pending = {}
            for item in items:
                rk = int(item.ratingKey)
                if not force and rk in self.cached_items and self.cached_items[rk][1]:
                    continue
                pending[rk] = item
            if not pending:
                return
            batch_size = 100
            # Grouped by type first, not just chunked - _buildDetailsKey's include/exclude set can differ by class, same reasoning _group_items_by_type already uses for batchMultiEdits.
            for group in self._group_items_by_type(list(pending.values())):
                details_key = group[0]._buildDetailsKey(
                    checkFiles=False,
                    includeAllConcerts=False,
                    includeBandwidths=False,
                    includeChapters=False,
                    includeChildren=False,
                    includeConcerts=False,
                    includeExternalMedia=False,
                    includeExtras=False,
                    includeFields=False,
                    includeGeolocation=False,
                    includeLoudnessRamps=False,
                    includeMarkers=False,
                    includeOnDeck=False,
                    includePopularLeaves=False,
                    includeRelated=False,
                    includeRelatedCount=0,
                    includeReviews=False,
                    includeStations=False,
                )
                query_suffix = details_key.split("?", 1)[1] if "?" in details_key else ""
                keys = [int(i.ratingKey) for i in group]
                for i in range(0, len(keys), batch_size):
                    chunk = keys[i : i + batch_size]
                    id_str = ",".join(str(k) for k in chunk)
                    batch_key = f"/library/metadata/{id_str}" + (f"?{query_suffix}" if query_suffix else "")
                    try:
                        data = self.PlexServer.query(batch_key)
                    except (BadRequest, NotFound):
                        data = None
                    seen = set()
                    if data is not None:
                        for element in data:
                            rk = utils.cast(int, element.attrib.get("ratingKey"))
                            if rk in pending:
                                pending[rk]._invalidateCacheAndLoadData(element)
                                pending[rk]._autoReload = False
                                self.cached_items[rk] = (pending[rk], True)
                                for fk in [k for k in self.filter_attr_cache if k[0] == rk]:
                                    del self.filter_attr_cache[fk]
                                seen.add(rk)
                    # Anything the batch didn't return (dropped invalid key, whole-chunk failure) falls back to the proven single-item path - never silently skipped.
                    for rk in chunk:
                        if rk not in seen:
                            self.item_reload(pending[rk])
                            self.cached_items[rk] = (pending[rk], True)

    def cached_item_attr(self, item, attr):
        # Memoizes a plain item.<attr> read for the rest of the run - safe because reload() above already clears this item's entries the moment a real reload happens, so a cached value is exactly as fresh as reading the attribute directly would be.
        cache_key = (item.ratingKey, attr)
        if cache_key not in self.filter_attr_cache:
            self.filter_attr_cache[cache_key] = getattr(item, attr)
        return self.filter_attr_cache[cache_key]

    def cached_item_subitems(self, item, method_name):
        # Memoizes item.<method_name>() (seasons/episodes/albums/tracks) - same cache/purge contract as cached_item_attr() above. Kometa never adds/removes these itself, so a cached listing is exactly as fresh as a live re-fetch within one run.
        cache_key = (item.ratingKey, method_name)
        if cache_key not in self.filter_attr_cache:
            self.filter_attr_cache[cache_key] = list(getattr(item, method_name)())
        return self.filter_attr_cache[cache_key]

    @PLEX_RETRY
    def edit_query(self, item, edits, advanced=False):
        if advanced:
            item.editAdvanced(**edits)
        else:
            item.edit(**edits)

    @retry(
        stop=stop_after_attempt(3),
        wait=wait_chain(wait_fixed(2), wait_fixed(5)),
        retry=retry_if_exception(_plex_image_upload_retryable),
        retry_error_callback=_plex_image_upload_exhausted,
        before_sleep=_plex_image_upload_before_sleep,
        sleep=_plex_timeout_sleep,
        reraise=True,
    )
    def _upload_image_request(self, method, *, upload_context, **kwargs):
        method(**kwargs)

    @PLEX_RETRY
    def _upload_image(self, item, image):
        upload_success = True
        upload_context = f"{item.title}: {image.attribute} {image.message}"
        try:
            if image.is_url and "theposterdb.com" in image.location:
                now = datetime.now()
                if self.config.tpdb_timer is not None:
                    while self.config.tpdb_timer + timedelta(seconds=6) > now:
                        time.sleep(1)
                        now = datetime.now()
                self.config.tpdb_timer = now
            if image.is_poster and image.is_url:
                self._upload_image_request(item.uploadPoster, upload_context=upload_context, url=image.location)
            elif image.is_poster:
                upload_success = self.validate_image_size(image)
                if upload_success:
                    self._upload_image_request(item.uploadPoster, upload_context=upload_context, filepath=image.location)
            elif image.is_background and image.is_url:
                self._upload_image_request(item.uploadArt, upload_context=upload_context, url=image.location)
            elif image.is_background:
                upload_success = self.validate_image_size(image)
                if upload_success:
                    self._upload_image_request(item.uploadArt, upload_context=upload_context, filepath=image.location)
            elif image.is_square_art and image.is_url:
                self._upload_image_request(item.uploadSquareArt, upload_context=upload_context, url=image.location)
            elif image.is_square_art:
                upload_success = self.validate_image_size(image)
                if upload_success:
                    self._upload_image_request(item.uploadSquareArt, upload_context=upload_context, filepath=image.location)
            elif image.is_url:
                self._upload_image_request(item.uploadLogo, upload_context=upload_context, url=image.location)
            else:
                self._upload_image_request(item.uploadLogo, upload_context=upload_context, filepath=image.location)
            self.reload(item, force=True)
            return upload_success
        # Exhausted gateway failures bypass refresh: no successful upload was confirmed.
        # Preserve refresh for the existing non-gateway BadRequest handling.
        except BadRequest as e:
            item.refresh()
            raise Failed(e)

    @PLEX_RETRY
    def upload_poster(self, item, image, url=False):
        self.require(Capability.UPLOAD_POSTER)
        self._upload_image_request(item.uploadPoster, upload_context=f"{item.title}: poster ({image})", **{"url" if url else "filepath": image})

    @PLEX_RETRY
    def upload_background(self, item, image, url=False):
        self.require(Capability.UPLOAD_BACKDROP)
        self._upload_image_request(item.uploadArt, upload_context=f"{item.title}: background ({image})", **{"url" if url else "filepath": image})

    @PLEX_RETRY
    def upload_logo(self, item, image, url=False):
        self.require(Capability.UPLOAD_LOGO)
        self._upload_image_request(item.uploadLogo, upload_context=f"{item.title}: logo ({image})", **{"url" if url else "filepath": image})

    @PLEX_RETRY
    def upload_square_art(self, item, image, url=False):
        self._upload_image_request(item.uploadSquareArt, upload_context=f"{item.title}: square_art ({image})", **{"url" if url else "filepath": image})

    @PLEX_RETRY
    def get_actor_id(self, name):
        try:
            results = self.Plex.hubSearch(name)
            for result in results:
                if isinstance(result, Role) and result.librarySectionID == self.Plex.key and result.tag == name:
                    return result.id
        except (BadRequest, NotFound, Unauthorized) as e:
            raise Failed(f"Plex Error: Failed to find person ID for '{name}': {e}") from e

    @PLEX_RETRY
    def get_search_key(self, search_name, libtype=None):
        final_search = search_translation[search_name] if search_name in search_translation else search_name
        final_search = show_translation[final_search] if self.is_show and final_search in show_translation else final_search
        if search_name in ["folder_location", "audio_codec"]:
            filter_type = "track" if search_name == "audio_codec" else libtype or self.Plex.TYPE
            if self.is_show and filter_type == "show":
                filter_type = "episode"  # Plex only exposes a folder filter for shows at the episode libtype
            filters = self.Plex.listFilters(filter_type)
            try:
                filter_field = next(
                    f
                    for f in filters
                    if (search_name == "folder_location" and (f.filter == "source" or str(f.title).lower().replace(" ", "_") == "folder_location")) or (search_name == "audio_codec" and str(f.title).lower().replace(" ", "_") == "audio_codec")
                )
            except StopIteration:
                available_filters = [f.filter for f in filters]
                raise NotFound(f'Unknown filter field "{search_name}" for libtype "{filter_type}". Available filters: {available_filters}') from None
            # Prefix so get_tags() resolves against "episode" instead of self.Plex.TYPE ("show")
            return f"episode.{filter_field.filter}" if self.is_show and filter_type == "episode" else filter_field.filter
        return final_search

    def get_search_choices(self, search_name, title=True, name_pairs=False, libtype=None):
        final_search = search_name
        try:
            final_search = self.get_search_key(search_name, libtype=libtype)
            final_search = get_tags_translation[final_search] if final_search in get_tags_translation else final_search
            names = []
            choices = {}
            use_title = title and final_search not in ["contentRating", "audioLanguage", "subtitleLanguage", "resolution"]
            choice_type = "track" if search_name == "folder_location" and getattr(self, "is_music", False) else libtype
            tag_search = f"{choice_type}.{final_search}" if search_name == "folder_location" and choice_type and "." not in final_search else final_search
            for choice in self.get_tags(tag_search):
                if choice.title not in names:  # type: ignore[union-attr]
                    names.append((choice.title, choice.key) if name_pairs else choice.title)  # type: ignore[union-attr]
                value = choice.title if use_title else choice.key  # type: ignore[union-attr]
                choices[choice.title] = value  # type: ignore[union-attr]
                choices[choice.key] = value  # type: ignore[union-attr]
                choices[choice.title.lower()] = value  # type: ignore[union-attr]
                choices[choice.key.lower()] = value  # type: ignore[union-attr]
            return choices, names
        except NotFound:
            logger.debug(f"Search Attribute: {final_search}")
            raise Failed(f"Plex Error: library_search attribute: {search_name} not supported")

    def get_language_search_values(self, search_name, code):
        """Every Plex audioLanguage/subtitleLanguage filter value in this library that matches `code`:
        if `code` is a language name Plex reports or a specific value Plex reports (e.g. "es-419" or
        the 3-letter "spa"), those values are targeted; otherwise every variant that normalizes to it
        as a base ISO 639-1 code is returned (e.g. "es" -> ["es-419", "es-MX", "spa"]). Choices are
        fetched once per library per run and cached."""
        code = str(code).lower() if code else ""
        if search_name not in self._language_choice_cache:
            final_search = search_translation[search_name] if search_name in search_translation else search_name
            final_search = show_translation[final_search] if self.is_show and final_search in show_translation else final_search
            final_search = get_tags_translation[final_search] if final_search in get_tags_translation else final_search
            exact_map = {}
            code_map = {}
            name_map = {}
            names = []
            try:
                for choice in self.get_tags(final_search):
                    key = choice.key.lower()  # type: ignore[union-attr]
                    name = choice.title.lower()  # type: ignore[union-attr]
                    base_code = base_language_code(key)
                    exact_map[key] = choice.key  # type: ignore[union-attr]
                    if choice.key not in code_map.setdefault(base_code, []):  # type: ignore[union-attr]
                        code_map[base_code].append(choice.key)  # type: ignore[union-attr]
                    if choice.key not in name_map.setdefault(name, []):  # type: ignore[union-attr]
                        name_map[name].append(choice.key)  # type: ignore[union-attr]
                    if choice.title not in names:  # type: ignore[union-attr]
                        names.append(choice.title)  # type: ignore[union-attr]
            except NotFound:
                logger.debug(f"Search Attribute: {final_search}")
            self._language_choice_cache[search_name] = (exact_map, code_map, name_map, names)
        exact_map, code_map, name_map, _ = self._language_choice_cache[search_name]
        normalized_code = base_language_code(code)
        if code == normalized_code and code in code_map:
            return code_map[code]
        if code != normalized_code and code in exact_map:
            return [exact_map[code]]
        if code in name_map:
            return name_map[code]
        if len(code) == 3 and code.isalpha():
            return code_map.get(normalized_code, [])
        return []

    def get_language_search_options(self, search_name):
        if search_name not in self._language_choice_cache:
            self.get_language_search_values(search_name, "")
        return self._language_choice_cache[search_name][3]

    @PLEX_RETRY
    def get_tags(self, tag):
        if isinstance(tag, str):
            match = re.match(r"(?:([a-zA-Z]*)\.)?([a-zA-Z]+)", tag)
            if not match:
                raise BadRequest(f"Invalid filter field: {tag}")
            _libtype, tag = match.groups()
            libtype = _libtype or self.Plex.TYPE
            try:
                tag = next(f for f in self.Plex.listFilters(libtype) if f.filter == tag)
            except StopIteration:
                available_filters = [f.filter for f in self.Plex.listFilters(libtype)]
                raise NotFound(f'Unknown filter field "{tag}" for libtype "{libtype}". ' f"Available filters: {available_filters}") from None
        items = self.Plex.findItems(self.Plex._server.query(tag.key), FilterChoice)  # type: ignore[union-attr]
        if tag.key.endswith("/collection?type=4"):  # type: ignore[union-attr]
            keys = [k.key for k in items]  # type: ignore[union-attr]
            keys.extend([k.key for k in self.Plex.findItems(self.Plex._server.query(f"{tag.key[:-1]}3"), FilterChoice)])  # type: ignore[union-attr]
            items = [i for i in self.Plex.findItems(self.Plex._server.query(tag.key[:-7]), FilterChoice) if i.key not in keys]  # type: ignore[union-attr]
        return items

    @PLEX_RETRY
    def _query(self, key, post=False, put=False):
        if post:
            method = self.Plex._server._session.post
        elif put:
            method = self.Plex._server._session.put
        else:
            method = None
        return self.Plex._server.query(key, method=method)

    @property
    def users(self):
        if not self._users:
            users = []
            account = self.account
            if account is None:
                return users
            for user in account.users():
                if user is None:
                    continue
                if self.PlexServer.machineIdentifier in [s.machineIdentifier for s in user.servers]:
                    users.append(user.title)
            self._users = users
        return self._users

    def delete_user_playlist(self, title, user, notify=True):
        try:
            self.delete(self.PlexServer.switchUser(user).playlist(title), notify=notify, delete_message=f"Playlist {title} deleted on User {user}")
        except NotFound as e:
            raise Failed(e)
        except (ConnectionError, ConnectTimeout, ReadTimeout) as e:
            # switchUser() calls plex.tv directly; a transient DNS/network blip there shouldn't crash the whole playlist sync
            raise Failed(f"Plex Error: Unable to reach plex.tv to sync playlist for user {user}: {e}")

    @property
    def account(self):
        if self._account is None:
            self._account = self.PlexServer.myPlexAccount()
        return self._account

    def playlist_report(self):
        playlists = {}

        def scan_user(server, username):
            try:
                for playlist in server.playlists():
                    if isinstance(playlist, Playlist):
                        if playlist.title not in playlists:
                            playlists[playlist.title] = []
                        playlists[playlist.title].append(username)
            except ConnectionError:
                pass

        scan_user(self.PlexServer, self.account.title)
        for user in self.users:
            scan_user(self.PlexServer.switchUser(user), user)
        return playlists

    def manage_recommendations(self):
        return [
            (r.title, r._data.attrib.get("identifier"), r._data.attrib.get("promotedToRecommended"), r._data.attrib.get("promotedToOwnHome"), r._data.attrib.get("promotedToSharedHome"))  # type: ignore[union-attr]
            for r in self.Plex.fetchItems(f"/hubs/sections/{self.Plex.key}/manage")
        ]

    @retry(
        stop=stop_after_attempt(3),
        wait=SAVE_MULTI_EDITS_RETRY_WAIT,
        retry=retry_if_exception_type((ConnectTimeout, ReadTimeout)),
        before_sleep=_plex_timeout_before_sleep,
        retry_error_callback=_plex_timeout_retry_exhausted,
        sleep=_plex_timeout_sleep,
    )
    def _save_multi_edits_with_retry(self):
        pending_edits = getattr(self.Plex, "_edits", None)
        edits = pending_edits.copy() if isinstance(pending_edits, dict) else None
        try:
            self.Plex.saveMultiEdits()
        except (ConnectTimeout, ReadTimeout):
            # PlexAPI clears its internal batch state before the request is sent.
            # If the save times out, restore the pending edits so a retry can reuse them.
            if edits is not None:
                self.Plex._edits = edits
            raise

    def alter_collection(self, items, collection, smart_label_collection=False, add=True):
        maintain_status = True
        locked_items = []
        unlocked_items = []
        if not smart_label_collection and maintain_status and self.agent in ["tv.plex.agents.movie", "tv.plex.agents.series"]:
            for item in items:
                item = self.reload(item)
                if next((f for f in item.fields if f.name == "collection"), None) is not None:
                    locked_items.append(item)
                else:
                    unlocked_items.append(item)
        else:
            locked_items = items

        batch_size = 100
        total_sent = 0
        for _items, locked in [(locked_items, True), (unlocked_items, False)]:
            for i in range(0, len(_items), batch_size) if _items else []:
                chunk = _items[i : i + batch_size]
                logger.ghost(f"{'Adding' if add else 'Removing'} {len(chunk)} items [{total_sent} so far] to{' smart label' if smart_label_collection else ''} collection: {collection.title()} (Locked: {locked})")
                self.Plex.batchMultiEdits(chunk)
                if smart_label_collection:
                    if add:
                        self.Plex.addLabel(collection)
                    else:
                        self.Plex.removeLabel(collection)
                elif add:
                    self.Plex.addCollection(collection, locked=locked)
                else:
                    self.Plex.removeCollection(collection, locked=locked)
                self._save_multi_edits_with_retry()
                total_sent += len(chunk)
            logger.exorcise()

    @staticmethod
    def _group_items_by_type(items):
        # batchMultiEdits() requires every item in one call to share the same Plex object type (mixed show/season raises BadRequest), so group before chunking.
        groups = {}
        order = []
        for item in items:
            item_type = getattr(item, "type", None)
            if item_type not in groups:
                groups[item_type] = []
                order.append(item_type)
            groups[item_type].append(item)
        return [groups[t] for t in order]

    def batch_add_label(self, items, label):
        # Batches an additive-only label across items via batchMultiEdits, same mechanism as alter_collection.
        if not items:
            return
        batch_size = 100
        total_sent = 0
        for group in self._group_items_by_type(items):
            for i in range(0, len(group), batch_size):
                chunk = group[i : i + batch_size]
                logger.ghost(f"Adding label '{label}' to {len(chunk)} items [{total_sent} so far]")
                self.Plex.batchMultiEdits(chunk)
                self.Plex.addLabel(label)
                self._save_multi_edits_with_retry()
                total_sent += len(chunk)
        logger.exorcise()

    @staticmethod
    def tag_diff(current_tags, add_tags=None, remove_tags=None, sync_tags=None):
        # Same diffing logic edit_tags() uses per-item, extracted so callers can batch the result across items.
        _add_tags = add_tags if add_tags else []
        _remove_tags = remove_tags if remove_tags else []
        _sync_tags = sync_tags if sync_tags else []
        _add = [t for t in _add_tags + _sync_tags if t not in current_tags]
        _remove = [t for t in current_tags if (sync_tags is not None and t not in _sync_tags) or t in _remove_tags]
        return _add, _remove

    def batch_edit_tags(self, items, attr, add_tags=None, remove_tags=None, locked=True):
        # Batches label/genre add+remove across items; safe for a heterogeneous batch since Plex's batch edit is additive-per-item on add and targeted on remove.
        if not items or (not add_tags and not remove_tags):
            return
        if attr not in ("label", "genre"):
            raise NotImplementedError(f"batch_edit_tags: unsupported attr '{attr}' (only 'label'/'genre' verified so far)")
        batch_size = 100
        total_sent = 0
        for group in self._group_items_by_type(items):
            for i in range(0, len(group), batch_size):
                chunk = group[i : i + batch_size]
                logger.ghost(f"Batch editing {attr} for {len(chunk)} items [{total_sent} so far]")
                # addLabel/addGenre are only accessible after batchMultiEdits() is called, so access them inline here, not cached earlier.
                self.Plex.batchMultiEdits(chunk)
                if add_tags:
                    if attr == "label":
                        self.Plex.addLabel(list(add_tags), locked=locked)
                    else:
                        self.Plex.addGenre(list(add_tags), locked=locked)
                if remove_tags:
                    if attr == "label":
                        self.Plex.removeLabel(list(remove_tags), locked=locked)
                    else:
                        self.Plex.removeGenre(list(remove_tags), locked=locked)
                self._save_multi_edits_with_retry()
                total_sent += len(chunk)
        logger.exorcise()

    def batch_edit_field(self, items, field, value, locked=True):
        # Batches a single scalar field to the same value across items via batchMultiEdits; only safe when every item in the batch shares one target value (e.g. item_critic/audience/user_rating, which set one value for a whole collection).
        if not items:
            return
        batch_size = 100
        total_sent = 0
        for group in self._group_items_by_type(items):
            for i in range(0, len(group), batch_size):
                chunk = group[i : i + batch_size]
                logger.ghost(f"Batch editing '{field}' for {len(chunk)} items [{total_sent} so far]")
                self.Plex.batchMultiEdits(chunk)
                self.Plex.editField(field, value, locked=locked)
                self._save_multi_edits_with_retry()
                total_sent += len(chunk)
        logger.exorcise()

    def remove_smart_label_for_collection(self, collection):
        # --delete-collections-labels: Smart Label's default label is the collection's own title (see CollectionBuilder.smart_label). Custom smart_label names aren't detectable here, before config is parsed - returns 0, caller no-ops.
        if not self.smart_label_check(collection.title):
            return 0
        labeled_items = self.search(label=collection.title)
        if not labeled_items:
            return 0
        self.batch_edit_tags(labeled_items, "label", remove_tags=[collection.title])
        return len(labeled_items)

    def move_item(self, collection, item, after=None):
        key = f"{collection.key}/items/{item}/move"
        if after:
            key += f"?after={after}"
        self._query(key, put=True)

    def smart_label_check(self, label):
        labels = [la.title for la in self.get_tags("label")]  # type: ignore[union-attr] # noqa
        if label in labels:
            return True
        logger.trace(f"Label not found in Plex. Options: {labels}")
        return False

    def test_smart_filter(self, uri_args):
        logger.debug(f"Smart Collection Test: {uri_args}")
        test_items = self.fetchItems(uri_args)
        if len(test_items) < 1:
            raise Failed(f"Plex Error: No items for smart filter: {uri_args}")

    def _collection_by_title(self, title):
        try:
            return self.get_collection(title, force_search=True, debug=False)
        except Failed:
            return None

    def create_smart_collection(self, title, smart_type, uri_args, ignore_blank_results):
        self.require(Capability.NATIVE_SMART_COLLECTIONS)
        existing_collection = self._collection_by_title(title)
        if existing_collection is not None:
            logger.warning(f"Plex Warning: Collection '{title}' already exists; skipping creation")
            return existing_collection
        if not ignore_blank_results:
            self.test_smart_filter(uri_args)
        args = {"type": smart_type, "title": title, "smart": 1, "sectionId": self.Plex.key, "uri": self.build_smart_filter(uri_args)}
        self._query(f"/library/collections{utils.joinArgs(args)}", post=True)

    def create_smart_playlist(self, title, uri_args):
        self.require(Capability.CREATE_PLAYLIST)
        if not self.is_music:
            raise Failed("Plex Error: Smart playlists are only supported for Music libraries")
        args = {"type": self.Plex.CONTENT_TYPE, "title": title, "smart": 1, "uri": self._smart_playlist_uri(uri_args)}
        self._query(f"/playlists{utils.joinArgs(args)}", post=True)

    @staticmethod
    def smart_playlist_filter(playlist):
        smart_filter = playlist.content
        if not smart_filter or "?" not in smart_filter:
            return None
        return smart_filter[smart_filter.index("?") :]

    def update_smart_playlist(self, playlist, uri_args):
        if not self.is_music:
            raise Failed("Plex Error: Smart playlists are only supported for Music libraries")
        self._query(f"{playlist.key}/items{utils.joinArgs({'uri': self._smart_playlist_uri(uri_args)})}", put=True)

    def _smart_playlist_uri(self, uri_args):
        if str(uri_args).startswith(("http://", "https://")):
            return uri_args
        return f"{self.PlexServer._uriRoot()}/library/sections/{self.Plex.key}/all{uri_args}"

    def create_blank_collection(self, title):
        existing_collection = self._collection_by_title(title)
        if existing_collection is not None:
            logger.warning(f"Plex Warning: Collection '{title}' already exists; skipping creation")
            return existing_collection
        args = {"type": 1 if self.is_movie else 2 if self.is_show else 8, "title": title, "smart": 0, "sectionId": self.Plex.key, "uri": f"{self.PlexServer._uriRoot()}/library/metadata"}
        self._query(f"/library/collections{utils.joinArgs(args)}", post=True)

    def get_smart_filter_from_uri(self, uri):
        smart_filter = parse_qs(urlparse(uri.replace("/#!/", "/")).query)["key"][0]  # noqa
        args = smart_filter[smart_filter.index("?") :]
        smart_type = parse_qs(urlparse(args).query).get("type")
        if not smart_type:
            raise ValueError
        return args, int(smart_type[0])

    def build_smart_filter(self, uri_args):
        return f"{self.PlexServer._uriRoot()}/library/sections/{self.Plex.key}/all{uri_args}"

    def update_smart_collection(self, collection, uri_args):
        self.require(Capability.UPDATE_SMART_FILTER)
        self.test_smart_filter(uri_args)
        self._query(f"/library/collections/{collection.ratingKey}/items{utils.joinArgs({'uri': self.build_smart_filter(uri_args)})}", put=True)

    def smart_filter(self, collection):
        if isinstance(collection, Playlist):
            return self.smart_playlist_filter(collection)
        smart_filter = self.get_collection(collection).content  # type: ignore[union-attr]
        if not smart_filter or "?" not in smart_filter:
            return None
        return smart_filter[smart_filter.index("?") :]

    def collection_visibility(self, collection):
        try:
            attrs = self._query(f"/hubs/sections/{self.Plex.key}/manage?metadataItemId={collection.ratingKey}")[0].attrib
            return {"library": utils.cast(bool, attrs.get("promotedToRecommended", "0")), "home": utils.cast(bool, attrs.get("promotedToOwnHome", "0")), "shared": utils.cast(bool, attrs.get("promotedToSharedHome", "0"))}
        except IndexError:
            return {"library": False, "home": False, "shared": False}

    def collection_visibility_update(self, collection, visibility=None, library=None, home=None, shared=None):
        if visibility is None:
            visibility = self.collection_visibility(collection)
        key = f"/hubs/sections/{self.Plex.key}/manage?metadataItemId={collection.ratingKey}"
        key += f"&promotedToRecommended={1 if (library is None and visibility['library']) or library else 0}"
        key += f"&promotedToOwnHome={1 if (home is None and visibility['home']) or home else 0}"
        key += f"&promotedToSharedHome={1 if (shared is None and visibility['shared']) or shared else 0}"
        self._query(key, post=True)

    def _continue_watching_identifier(self, hubs):
        """Identifier of the hidden Continue Watching row in this manage list, or None when that row is absent.

        Movies use ``movie.inprogress`` (or a ``movie.inprogress.`` id when that is the only form present).
        Shows use ``tv.ondeck``, then ``tv.inprogress`` or a ``tv.inprogress.`` id when On Deck is absent.
        """
        identifiers = [(elem.attrib.get("identifier") or "") for elem in hubs or []]

        def exact_or_prefixed(name):
            if name in identifiers:
                return name
            prefix = f"{name}."
            return next((identifier for identifier in identifiers if identifier.startswith(prefix)), None)

        if self.is_movie:
            return exact_or_prefixed("movie.inprogress")
        if self.is_show:
            if "tv.ondeck" in identifiers:
                return "tv.ondeck"
            return exact_or_prefixed("tv.inprogress")
        return None

    def sort_collection_hubs(self, hub_priorities, auto_sort_hubs, hub_config_order=None, hub_title_sorts=None):
        # Sort hub rows: prioritised (hub_priority set) first by priority then auto_sort_hubs tiebreak, then unprioritised by auto_sort_hubs. Uses raw XML (_query()) — plexapi Hub has no ratingKey.
        logger.separator("Sorting Recommendation Hubs", space=False, border=False)
        logger.info("")

        if self.Plex is None:
            logger.error("Plex Error: No Plex connection available for hub sort")
            return

        hub_config_order = hub_config_order or {}
        hub_title_sorts = hub_title_sorts or {}

        try:
            response = self._query(f"/hubs/sections/{self.Plex.key}/manage")
        except Exception as e:
            logger.error(f"Plex Error: Failed to fetch hub list: {e}")
            return

        # Custom collection hubs: identifier="custom.collection.{sectionKey}.{ratingKey}". Built-in hubs have no trailing numeric ratingKey — skip them.
        hubs = []
        for elem in response or []:
            identifier = elem.attrib.get("identifier", "")
            parts = identifier.split(".")
            if len(parts) < 4 or parts[0] != "custom" or parts[1] != "collection":
                continue
            try:
                rk = int(parts[-1])
            except ValueError:
                continue
            title = elem.attrib.get("title", "")
            hubs.append(
                {
                    "ratingKey": rk,
                    "identifier": identifier,
                    "title": title,
                }
            )

        if not hubs:
            logger.info("No items in hub list, skipping sort")
            return

        # Warn for any collection with hub_priority set but not in the hub list
        hub_rating_keys = {h["ratingKey"] for h in hubs}
        for rk, (priority, name) in hub_priorities.items():
            if rk not in hub_rating_keys:
                logger.warning(f"Plex Warning: hub_priority set on collection '{name}' but it is not promoted to any hub. " f"Ensure visible_library, visible_home, or visible_shared is enabled.")

        # hub_title_sorts is populated in builder.py from plexapi collection objects; falls back to title for unprocessed collections.
        def _sort_key(h, mode):
            rk = h["ratingKey"]
            if mode in ("sort_title", "sort_title.desc"):
                return hub_title_sorts.get(rk) or h["title"]
            elif mode in ("configured", "configured.desc"):
                return hub_config_order.get(rk, 999999)
            else:  # alpha, alpha.desc, or default
                return h["title"]

        # When auto_sort_hubs is not set but hub_priorities are, default unprioritised to alpha order.
        sort_mode = auto_sort_hubs or "alpha"
        reverse = sort_mode.endswith(".desc")

        # Split into prioritised (hub_priority set) and unprioritised
        prioritised = [h for h in hubs if h["ratingKey"] in hub_priorities]
        unprioritised = [h for h in hubs if h["ratingKey"] not in hub_priorities]

        # Sort prioritised: primary by priority value (asc), tiebreak by the same key as auto_sort_hubs (always asc)
        prioritised = sorted(
            prioritised,
            key=lambda h: (hub_priorities[h["ratingKey"]][0], _sort_key(h, sort_mode)),
        )

        # Sort unprioritised by auto_sort_hubs mode
        if sort_mode == "random":
            import random

            random.shuffle(unprioritised)
        else:
            unprioritised = sorted(unprioritised, key=lambda h: _sort_key(h, sort_mode), reverse=reverse)

        sorted_hubs = prioritised + unprioritised

        logger.info(f"Sorting {len(sorted_hubs)} Recommendation Hub(s)")
        # First custom hub is placed after Continue Watching when that hidden row is in the manage list. Later hubs still follow the previous custom hub, including after a failed move.
        previous_identifier = self._continue_watching_identifier(response)
        for h in sorted_hubs:
            try:
                key = f"/hubs/sections/{self.Plex.key}/manage/{h['identifier']}/move"
                if previous_identifier:
                    key += f"?after={previous_identifier}"
                self._query(key, put=True)
                logger.debug(f"Hub Moved: {h['title']}")
            except Exception as e:
                logger.error(f"Plex Error: Failed to move hub '{h['title']}': {e}")
            previous_identifier = h["identifier"]

        logger.info("Recommendation Hub sort complete")
        logger.info("")

    def get_playlist(self, title):
        try:
            return self.PlexServer.playlist(title)
        except NotFound:
            raise Failed(f"Plex Error: Playlist {title} not found")

    def get_playlist_from_users(self, playlist_title):
        for user in self.users:
            try:
                for playlist in self.PlexServer.switchUser(user).playlists():
                    if isinstance(playlist, Playlist) and playlist.title == playlist_title:
                        return playlist
            except ConnectionError:
                pass
        raise Failed(f"Plex Error: Playlist {playlist_title} not found")

    def get_collection(self, data, force_search=False, debug=True):
        if isinstance(data, Collection):
            return data
        elif isinstance(data, int) and not force_search:
            return self.fetchItem(data)
        else:
            title = str(data)
            cols = self.search(title=title, libtype="collection")
            exact_matches = [d for d in cols if str(d.title).casefold() == title.casefold()]
            if not exact_matches and force_search:
                exact_matches = [d for d in self.get_all_collections() if d is not None and str(d.title).casefold() == title.casefold()]
            if exact_matches:
                if len(exact_matches) > 1:
                    logger.warning(f"Plex Warning: Multiple collections found with title '{title}', using the first exact match")
                return exact_matches[0]
            if debug:
                logger.debug("")
                for d in cols:
                    logger.debug(f"Found: {d.title}")
                logger.debug(f"Looking for: {data}")
        raise Failed(f"Plex Error: Collection {data} not found")

    def validate_collections(self, collections):
        valid_collections = []
        for collection in collections:
            try:
                valid_collections.append(self.get_collection(collection))
            except Failed as e:
                logger.error(e)
        if len(valid_collections) == 0:
            raise Failed(f"Collection Error: No valid Plex Collections in {collections}")
        return valid_collections

    def _watchlist(self, filter=None, sort=None, libtype=None, maxresults=None, **kwargs):
        params = {"includeCollections": 1, "includeExternalMedia": 1}

        if not filter:
            filter = "all"
        if sort:
            params["sort"] = sort
        if libtype:
            params["type"] = utils.searchType(libtype)  # type: ignore[attr-defined]

        params.update(kwargs)

        key = f"{self.account.DISCOVER}/library/sections/watchlist/{filter}{utils.joinArgs(params)}"  # type: ignore[attr-defined]
        return self.account._toOnlineMetadata(self.account.fetchItems(key, maxresults=maxresults), **kwargs)

    def get_watchlist(self, sort=None, is_playlist=False):
        if is_playlist:
            libtype = None
        elif self.is_movie:
            libtype = "movie"
        else:
            libtype = "show"
        watchlist = self._watchlist(sort=watchlist_sorts[sort], libtype=libtype)  # type: ignore[index]
        ids = []
        for item in watchlist:
            tmdb_id = []
            tvdb_id = []
            imdb_id = []
            if self.config.Cache:
                cache_id, _, media_type, _ = self.config.Cache.query_guid_map(item.guid)
                if cache_id:
                    ids.extend([(t_id, "tmdb" if "movie" in media_type else "tvdb") for t_id in cache_id])
                    continue
            try:
                fin = False
                for guid_tag in item.guids:
                    url_parsed = urlparse(guid_tag.id)
                    if url_parsed.scheme == "tvdb":
                        if isinstance(item, Show):
                            ids.append((int(url_parsed.netloc), "tvdb"))
                            fin = True
                    elif url_parsed.scheme == "imdb":
                        imdb_id.append(url_parsed.netloc)
                    elif url_parsed.scheme == "tmdb":
                        if isinstance(item, Movie):
                            ids.append((int(url_parsed.netloc), "tmdb"))
                            fin = True
                        tmdb_id.append(int(url_parsed.netloc))
                    if fin:
                        break
                if fin:
                    continue
            except ConnectionError:
                continue
            if imdb_id and not tmdb_id:
                for imdb in imdb_id:
                    tmdb, tmdb_type = self.config.Convert.imdb_to_tmdb(imdb)
                    if tmdb:
                        tmdb_id.append(tmdb)
            if tmdb_id and isinstance(item, Show) and not tvdb_id:
                for tmdb in tmdb_id:
                    tvdb = self.config.Convert.tmdb_to_tvdb(tmdb)
                    if tvdb:
                        tvdb_id.append(tvdb)
            if isinstance(item, Show) and tvdb_id:
                ids.extend([(t_id, "tvdb") for t_id in tvdb_id])
            if isinstance(item, Movie) and tmdb_id:
                ids.extend([(t_id, "tmdb") for t_id in tmdb_id])
        return ids

    def get_rating_keys(self, method, data, is_playlist=False, display=True, target_keys=None):
        items = []
        if method == "plex_rating_key":
            return [(rating_key, "ratingKey") for rating_key in data]
        elif method == "plex_id":
            return [(plex_id, "plex") for plex_id in data]
        elif method == "library_all":
            if getattr(self, "has_schedule_scope", False) and self.is_show and data in ["season", "episode"]:
                logger.info(f"Processing Plex {data.capitalize()}s from Scheduled Shows")
                method_name = f"{data}s"
                for item in self.get_all(target_keys=target_keys):
                    if isinstance(item, Show):
                        items.extend(self.cached_item_subitems(item, method_name))
                    elif isinstance(item, Season) and data == "season":
                        items.append(item)
                    elif isinstance(item, Episode) and data == "episode":
                        items.append(item)
            else:
                logger.info(f"Processing Plex All {data.capitalize()}s")
                items = self.get_all(builder_level=data, target_keys=target_keys)
        elif method in ("plex_watchlist", "server_watchlist"):
            logger.info("Processing Plex Watchlist")
            return self.get_watchlist(sort=data, is_playlist=is_playlist)
        elif method in ("library_pilots", "plex_pilots"):
            logger.info(f"Processing Plex Pilot {data.capitalize()}s")
            items = []
            for item in self.get_all(target_keys=target_keys):
                try:
                    items.append(item.episode(season=1, episode=1))
                except NotFound:
                    logger.warning(f"Plex Warning: {item.title} has no Season 1 Episode 1 ")
        elif method == "library_search":
            if display:
                logger.info(f"Processing {data[1]}")
            logger.trace(data[2])
            items = self.fetchItems(data[2], target_keys=target_keys)
        elif method == "plex_collectionless":
            good_collections = []
            logger.info("Processing Plex Collectionless")
            logger.info("")
            for col in self.get_all_collections():
                keep_collection = True
                for pre in data["exclude_prefix"]:
                    col_title_sort = col.titleSort  # type: ignore[union-attr]
                    if col.title.startswith(pre) or (col_title_sort and col_title_sort.startswith(pre)):  # type: ignore[union-attr]
                        keep_collection = False
                        logger.info(f"Excluded by Prefix Match: {col.title}")  # type: ignore[union-attr]
                        break
                if keep_collection:
                    for ext in data["exclude"]:
                        if col.title == ext or (col_title_sort and col_title_sort == ext):  # type: ignore[union-attr]
                            keep_collection = False
                            logger.info(f"Excluded by Exact Match: {col.title}")  # type: ignore[union-attr]
                            break
                if keep_collection:
                    good_collections.append(col)
            logger.info("")
            logger.info("Collections Not Excluded (Items in these collections are not added to Collectionless)")
            for col in good_collections:
                logger.info(col.title)
            logger.info("")
            # Resolve membership via get_collection_items (handles smart collections) instead of item.collections tags, which Plex never sets for smart collections (#3537)
            protected_keys = set()
            for col in good_collections:
                for member in self.get_collection_items(col, False):
                    protected_keys.add(member.ratingKey)  # type: ignore[union-attr]
            all_items = self.get_all(target_keys=target_keys)
            for i, item in enumerate(all_items, 1):
                logger.ghost(f"Processing: {i}/{len(all_items)} {item.title}")
                if item.ratingKey not in protected_keys:
                    items.append(item)
            logger.info(f"Processed {len(all_items)} {self.type}s")
        else:
            raise Failed(f"Plex Error: Method {method} not supported")
        if not items and target_keys is None and not getattr(self, "has_schedule_scope", False):
            raise NoItemsFound("Plex Error: No Items found in Plex")
        elif not items:
            logger.info("No target item matches search criteria" if target_keys is not None else f"No items in scope for schedule mode {self.schedule_mode}")
            return []
        if not is_playlist:
            self.remember_unscheduled_items(items)
        return [(item.ratingKey, "ratingKey") for item in items]  # type: ignore[union-attr]

    def get_collection_items(self, collection, smart_label_collection):
        if smart_label_collection:
            return self.search(label=collection.title if isinstance(collection, Collection) else str(collection))
        elif isinstance(collection, (Collection, Playlist)):
            if collection.smart:
                smart_filter = self.smart_filter(collection)
                return self.fetchItems(smart_filter) if smart_filter else []
            else:
                return self.query(collection.items)
        else:
            return []

    def get_collection_name_and_items(self, collection, smart_label_collection):
        name = collection.title if isinstance(collection, (Collection, Playlist)) else str(collection)
        return name, self.get_collection_items(collection, smart_label_collection)

    def get_tmdb_from_map(self, item):
        return self.movie_rating_key_map[item.ratingKey] if item.ratingKey in self.movie_rating_key_map else None

    def get_tvdb_from_map(self, item):
        return self.show_rating_key_map[item.ratingKey] if item.ratingKey in self.show_rating_key_map else None

    def get_imdb_from_map(self, item):
        return self.imdb_rating_key_map[item.ratingKey] if item.ratingKey in self.imdb_rating_key_map else None

    def search_item(self, data, year=None, edition=None):
        kwargs = {}
        if year is not None:
            kwargs["year"] = year
        if edition is not None:
            kwargs["editionTitle"] = edition
        return [d for d in self.search(title=str(data), **kwargs) if d.title == data]

    def edit_advance(self, item, edits):
        try:
            self.edit_query(item, edits, advanced=True)
            if "languageOverride" in edits or "useOriginalTitle" in edits:
                self.query(item.refresh)
            return True
        except BadRequest:
            logger.stacktrace()
            return False

    def edit_tags(self, attr, obj, add_tags=None, remove_tags=None, sync_tags=None, do_print=True, locked=True, is_locked=None):
        display = ""
        final = ""
        key = attribute_translation[attr] if attr in attribute_translation else attr
        actual = "similar" if attr == "similar_artist" else attr
        attr_display = attr.replace("_", " ").title()
        if add_tags or remove_tags or sync_tags is not None:
            _add_tags = add_tags if add_tags else []
            _remove_tags = remove_tags if remove_tags else []
            _sync_tags = sync_tags if sync_tags else []
            try:
                obj = self.reload(obj)
                _item_tags = [item_tag.tag for item_tag in getattr(obj, key)]
            except BadRequest:
                _item_tags = []
            _add = [t for t in _add_tags + _sync_tags if t not in _item_tags]
            _remove = [t for t in _item_tags if (sync_tags is not None and t not in _sync_tags) or t in _remove_tags]
            if _add:
                self.tag_edit(obj, actual, _add, locked=locked)
                display += f"+{', +'.join(_add)}"
            if _remove:
                self.tag_edit(obj, actual, _remove, locked=locked, remove=True)
                if display:
                    display += ", "
                display += f"-{', -'.join(_remove)}"
            if is_locked is not None and not display and is_locked != locked:
                self.edit_query(obj, {f"{actual}.locked": 1 if locked else 0})
                display = "Locked" if locked else "Unlocked"
            final = f"{obj.title[:25]:<25} | {attr_display} | {display}" if display else display
            if do_print and final:
                logger.info(final)
        return final[28:] if final else final

    def get_server_image(self, item, image_type="poster"):
        method = {"poster": "posters", "background": "arts", "logo": "logos", "square_art": "squareArts"}[image_type]
        if not hasattr(item, method):
            return None
        choice = next(iter(getattr(item, method)()), None)
        if choice:
            return f"{self.url}{choice.key}&X-Plex-Token={self.token}" if choice.key.startswith("/") else choice.key
        return None

    def image_update(self, item, image, tmdb=None, title=None, poster=True, image_type=None):
        image_type = image_type or ("poster" if poster else "background")
        display_type = {"poster": "Poster", "background": "Background", "logo": "Logo", "square_art": "Square Art"}[image_type]
        text = f"{f'{title} ' if title else ''}{display_type}"
        image_config = getattr(self, f"mass_{image_type}_update")
        attr = image_config["source"]
        lang = image_config.get("language")
        resolved_attr = None
        if isinstance(tmdb, tuple):
            resolved_attr, tmdb = tmdb
            attr = resolved_attr or attr
        if attr == "lock":
            lock_method = {"poster": "lockPoster", "background": "lockArt", "logo": "lockLogo", "square_art": "lockSquareArt"}[image_type]
            if not hasattr(item, lock_method):
                logger.warning(f"{text} | Lock Not Supported")
                return "Lock", "Plex", "Failed"
            lock_method = getattr(item, lock_method)
            self.query(lock_method)
            logger.info(f"{text} | Locked")
            return "Lock", "Plex", "Updated"
        elif attr == "unlock":
            unlock_method = {"poster": "unlockPoster", "background": "unlockArt", "logo": "unlockLogo", "square_art": "unlockSquareArt"}[image_type]
            if not hasattr(item, unlock_method):
                logger.warning(f"{text} | Unlock Not Supported")
                return "Unlock", "Plex", "Failed"
            unlock_method = getattr(item, unlock_method)
            self.query(unlock_method)
            logger.info(f"{text} | Unlocked")
            return "Unlock", "Plex", "Updated"
        else:
            location = "the Assets Directory" if image else ""
            source = "Assets" if image else {"tmdb": "TMDb", "tvdb": "TVDb", "plex": "Plex", "server": "Plex", "ytmusic": "YouTube Music"}.get(attr, str(attr).title())
            image_url = False if image else True
            image = image.location if image else None
            if not image:
                if attr in ["tmdb", "tvdb", "ytmusic", "server", "plex"] and tmdb:
                    image = tmdb
                    source_name = {"tmdb": "TMDb", "tvdb": "TVDb", "ytmusic": "YouTube Music", "server": "Plex", "plex": "Plex"}[attr]
                    source = source_name
                    location = f"{source_name} (language: {lang})" if lang and attr == "tmdb" else source_name
                if not image and attr not in ["tmdb", "tvdb", "ytmusic", "lock", "unlock"]:
                    images_method = {"poster": "posters", "background": "arts", "logo": "logos", "square_art": "squareArts"}[image_type]
                    if not hasattr(item, images_method):
                        logger.warning(f"{text} | Plex Image Type Not Supported")
                        return "Reset", "Plex", "Failed"
                    image = self.get_server_image(item, image_type=image_type)
                    location = "Plex"
            if image:
                updated = True
                if image_type == "poster":
                    try:
                        self.upload_poster(item, image, url=image_url)
                    except (BadRequest, PlexImageUploadError) as e:
                        logger.error(f"Plex Error: Failed to upload poster: {e}")
                        updated = False
                elif image_type == "background":
                    try:
                        self.upload_background(item, image, url=image_url)
                    except (BadRequest, PlexImageUploadError) as e:
                        logger.error(f"Plex Error: Failed to upload background: {e}")
                        updated = False
                elif image_type == "logo":
                    try:
                        self.upload_logo(item, image, url=image_url)
                    except (BadRequest, PlexImageUploadError) as e:
                        logger.error(f"Plex Error: Failed to upload logo: {e}")
                        updated = False
                else:
                    try:
                        self.upload_square_art(item, image, url=image_url)
                    except (BadRequest, PlexImageUploadError) as e:
                        logger.error(f"Plex Error: Failed to upload square art: {e}")
                        updated = False
                if updated:
                    logger.info(f"{text} | Reset from {location}")
                    lock_method = {"poster": "lockPoster", "background": "lockArt", "logo": "lockLogo", "square_art": "lockSquareArt"}[image_type]  # lock the field so it isn't reset again next run
                    if hasattr(item, lock_method):
                        self.query(getattr(item, lock_method))
                if poster and "Overlay" in [la.tag for la in self.item_labels(item)]:
                    logger.info(self.edit_tags("label", item, remove_tags="Overlay", do_print=False))
                    self.cached_items.pop(item.ratingKey, None)
                    for key in [k for k in self.filter_attr_cache if k[0] == item.ratingKey]:
                        del self.filter_attr_cache[key]
                return "Reset", source, "Updated" if updated else "Failed"
            else:
                logger.warning(f"{text} | No Reset Image Found")
                return "Reset", source, "Missing"

    def item_images(self, item, group, alias, initial=False, asset_location=None, asset_directory=None, title=None, image_name=None, folder_name=None, style_data=None):
        if title is None:
            title = item.title
        posters, backgrounds, logos, square_arts = util.get_image_dicts(group, alias)
        if style_data and "url_poster" in style_data and style_data["url_poster"]:
            posters["style_data"] = style_data["url_poster"]
        elif style_data and "tpdb_poster" in style_data and style_data["tpdb_poster"]:
            posters["style_data"] = f"https://theposterdb.com/api/assets/{style_data['tpdb_poster']}"
        if style_data and "url_background" in style_data and style_data["url_background"]:
            backgrounds["style_data"] = style_data["url_background"]
        elif style_data and "tpdb_background" in style_data and style_data["tpdb_background"]:
            backgrounds["style_data"] = f"https://theposterdb.com/api/assets/{style_data['tpdb_background']}"
        if style_data and "url_logo" in style_data and style_data["url_logo"]:
            logos["style_data"] = style_data["url_logo"]
        if style_data and "url_square_art" in style_data and style_data["url_square_art"]:
            square_arts["style_data"] = style_data["url_square_art"]
        try:
            asset_poster, asset_background, asset_logo, asset_square_art, item_dir, folder_name = self.find_item_assets(item, item_asset_directory=asset_location, asset_directory=asset_directory)
            if asset_poster:
                posters["asset_directory"] = asset_poster
            if asset_background:
                backgrounds["asset_directory"] = asset_background
            if asset_logo:
                logos["asset_directory"] = asset_logo
            if asset_square_art:
                square_arts["asset_directory"] = asset_square_art
            if asset_location is None or initial:
                asset_location = item_dir
        except Failed as e:
            logger.warning(e)
        poster = self.pick_image(title, posters, self.prioritize_assets, self.download_url_assets, asset_location, image_name=image_name)
        background = self.pick_image(title, backgrounds, self.prioritize_assets, self.download_url_assets, asset_location, image_type="background", image_name=f"{image_name}_background" if image_name else image_name)
        logo = self.pick_image(title, logos, self.prioritize_assets, self.download_url_assets, asset_location, image_type="logo", image_name=f"{image_name}_logo" if image_name else image_name)
        square_art = self.pick_image(title, square_arts, self.prioritize_assets, self.download_url_assets, asset_location, image_type="square_art", image_name=f"{image_name}_square" if image_name else image_name)
        updated = False
        if poster or background or logo or square_art:
            pu, bu, lu, sau = self.upload_images(item, poster=poster, background=background, logo=logo, square_art=square_art, overlay=True)
            if pu or bu or lu or sau:
                updated = True
        return asset_location, folder_name, updated

    def find_and_upload_assets(self, item, current_labels, asset_directory=None, targeted_update=False):
        item_dir = None
        name = None
        configured_asset_directories = self.asset_directories(item) if asset_directory is None else asset_directory
        try:
            poster, background, logo, square_art, item_dir, name = self.find_item_assets(item, asset_directory=asset_directory)
            has_overlay = "Overlay" in current_labels
            upload_poster = None if has_overlay else poster
            if upload_poster or background or logo or square_art:
                self.upload_images(item, poster=upload_poster, background=background, logo=logo, square_art=square_art)
            if has_overlay and poster:
                logger.info(f"Item: {name} has an Overlay and will be updated when overlays are run")
            elif not poster and not background and not logo and not square_art and self.show_missing_assets:
                searched_directory = item_dir or "', '".join(os.path.abspath(ad) for ad in configured_asset_directories)
                logger.warning(f"Asset Warning: No supported artwork found in the assets folder '{searched_directory}'")
        except Failed as e:
            if self.show_missing_assets:
                logger.warning(e)
        # Not shared with the lookup above, which can create the folder or rename files in it.
        listings = {}
        if (isinstance(item, Show) or getattr(item, "type", None) == "show") and ((self.asset_folders and item_dir) or not self.asset_folders) and not targeted_update:
            missing_seasons = ""
            missing_episodes = ""
            found_season = False
            found_episode = False
            for season in self.query(item.seasons):
                try:
                    season_poster, season_background, season_logo, season_square_art, _, _ = self.find_item_assets(season, item_asset_directory=item_dir, asset_directory=asset_directory, folder_name=name, listings=listings)
                    if season_poster:
                        found_season = True
                    elif self.show_missing_season_assets and season.seasonNumber and season.seasonNumber > 0:
                        paths = self.asset_search_paths(season, item_dir, name, asset_directory)
                        missing_seasons += f"\nMissing Season {season.seasonNumber} Poster [{paths}]"
                    if season_poster or season_background or season_logo or season_square_art:
                        has_season_overlay = self.item_has_overlay(season)
                        self.upload_images(season, poster=None if has_season_overlay else season_poster, background=season_background, logo=season_logo, square_art=season_square_art)
                except Failed as e:
                    if self.show_missing_assets:
                        logger.warning(e)
                for episode in self.query(season.episodes):
                    try:
                        if episode.seasonEpisode:
                            episode_poster, episode_background, episode_logo, episode_square_art, _, _ = self.find_item_assets(episode, item_asset_directory=item_dir, asset_directory=asset_directory, folder_name=name, listings=listings)
                            if episode_poster or episode_background or episode_logo or episode_square_art:
                                found_episode = True
                                has_episode_overlay = self.item_has_overlay(episode)
                                self.upload_images(episode, poster=None if has_episode_overlay else episode_poster, background=episode_background, logo=episode_logo, square_art=episode_square_art)
                            elif self.show_missing_episode_assets:
                                paths = self.asset_search_paths(episode, item_dir, name, asset_directory)
                                missing_episodes += f"\nMissing {episode.seasonEpisode.upper()} Title Card [{paths}]"
                    except Failed as e:
                        if self.show_missing_assets:
                            logger.warning(e)
            if (found_season and missing_seasons) or (found_episode and missing_episodes):
                logger.info(f"Missing Posters for {item.title}{missing_seasons}{missing_episodes}")
        if isinstance(item, Artist):
            missing_assets = ""
            found_album = False
            for album in self.query(item.albums):
                try:
                    album_poster, album_background, _, album_square_art, _, _ = self.find_item_assets(album, item_asset_directory=item_dir, asset_directory=asset_directory, folder_name=name, listings=listings)
                    if album_poster or album_background:
                        found_album = True
                    elif self.show_missing_season_assets:
                        paths = self.asset_search_paths(album, item_dir, name, asset_directory)
                        missing_assets += f"\nMissing Album {album.title} Poster [{paths}]"
                    if album_poster or album_background or album_square_art:
                        self.upload_images(album, poster=album_poster, background=album_background, square_art=album_square_art)
                except Failed as e:
                    if self.show_missing_assets:
                        logger.warning(e)
            if self.show_missing_season_assets and found_album and missing_assets:
                logger.info(f"Missing Album Posters for {item.title}{missing_assets}")

    def asset_directories(self, item):
        if isinstance(item, Collection) and self.collection_asset_directory:
            return self.collection_asset_directory
        return self.asset_directory

    def asset_search_paths(self, item, item_dir=None, folder_name=None, asset_directory=None, folders_only=False):
        """Describe the configured artwork search locations without querying Plex or the filesystem."""
        directories = self.asset_directories(item) if asset_directory is None else asset_directory
        if item_dir:
            directories = [item_dir]
        elif self.asset_folders and folder_name is not None:
            directories = [os.path.join(ad, *(["*"] * depth), folder_name) for ad in directories for depth in range(self.asset_depth + 1)]
        if folders_only:
            return ", ".join(directories)

        if isinstance(item, Season) or getattr(item, "type", None) == "season":
            file_name = f"Season{item.seasonNumber or 0:02}"
        elif not isinstance(item, str) and (isinstance(item, Episode) or getattr(item, "type", None) == "episode"):
            file_name = str(item.seasonEpisode).upper()
        elif isinstance(item, Album):
            file_name = item.title
        else:
            file_name = "poster"
        if not self.asset_folders:
            file_name = folder_name if file_name == "poster" else f"{folder_name}_{file_name}"
        names = ["poster", "cover", "default", "folder", "movie"] if self.asset_folders and file_name == "poster" else [file_name]
        return ", ".join(os.path.join(ad, f"{name}.*") for ad in directories for name in names)

    def find_item_assets(self, item, item_asset_directory=None, asset_directory=None, folder_name=None, read_only=False, listings=None):
        """Resolve an item's asset files; ``read_only`` never creates folders or renames files and reports what a real run would use.

        Lookups that pass the same ``listings`` dict list each folder once and do not see files added in between.
        """
        if listings is None:
            listings = {}
        poster = None
        background = None
        logo = None
        square_art = None

        if asset_directory is None:
            asset_directory = self.asset_directories(item)

        is_top_level = isinstance(item, (Movie, Artist, Show, Collection, Playlist, str)) or getattr(item, "type", None) in ("movie", "show")
        if isinstance(item, Album):
            prefix = f"{item.parentTitle} Album {item.title}'s "
            file_name = item.title
        elif not isinstance(item, str) and (isinstance(item, Season) or getattr(item, "type", None) == "season"):
            prefix = f"{item.parentTitle} Season {item.seasonNumber}'s "
            file_name = f"Season{'0' if not item.seasonNumber or item.seasonNumber < 10 else ''}{item.seasonNumber}"
        elif not isinstance(item, str) and (isinstance(item, Episode) or getattr(item, "type", None) == "episode"):
            prefix = f"{item.grandparentTitle} {str(item.seasonEpisode).upper()}'s "
            file_name = str(item.seasonEpisode).upper()
        else:
            prefix = f"{item if isinstance(item, str) else item.title}'s "
            file_name = "poster"

        if not item_asset_directory:
            if isinstance(item, (Movie, Artist, Album, Show, Episode, Season)) or getattr(item, "type", None) in ("movie", "show", "episode", "season"):
                if isinstance(item, (Episode, Season, Album)) or getattr(item, "type", None) in ("episode", "season"):
                    # Called on the class because Jellyfin, Emby and Silo libraries borrow this method without being Plex objects.
                    starting = Plex.get_parent_item(self, item)
                else:
                    starting = item
                if not starting.locations:  # type: ignore[union-attr]
                    if isinstance(starting, (Movie, Artist, Show)):
                        raise Failed(f"Asset Warning: No video filepath found for {item.title}")
                    folder_name = starting.title
                else:
                    path_test = str(starting.locations[0])  # type: ignore[union-attr]
                    if not os.path.dirname(path_test):
                        path_test = path_test.replace("\\", "/")
                    folder_name = os.path.basename(os.path.dirname(path_test) if isinstance(starting, Movie) or getattr(starting, "type", None) == "movie" else path_test)
            elif isinstance(item, (Collection, Playlist)):
                folder_name = item.title
            else:
                folder_name = item
            folder_name, _ = util.validate_filename(folder_name)

        if not self.asset_folders:
            file_name = folder_name if file_name == "poster" else f"{folder_name}_{file_name}"

        if not item_asset_directory:
            for ad in asset_directory:
                if self.asset_folders:
                    if os.path.isdir(os.path.join(ad, folder_name)):  # type: ignore[arg-type]
                        item_asset_directory = os.path.join(ad, folder_name)  # type: ignore[arg-type]
                    else:
                        for n in range(1, self.asset_depth + 1):
                            new_path = ad
                            for i in range(1, n + 1):
                                new_path = os.path.join(new_path, "*")
                            matches = util.glob_filter(os.path.join(new_path, folder_name))  # type: ignore[arg-type]
                            if len(matches) > 0:
                                item_asset_directory = os.path.abspath(matches[0])
                                break
                else:
                    matches = get_asset_image_matches(ad, file_name, listings)
                    if len(matches) > 0:
                        item_asset_directory = ad
                if item_asset_directory:
                    break
            if not item_asset_directory:
                if self.asset_folders:
                    if self.create_asset_folders and asset_directory and not read_only:
                        item_asset_directory = os.path.join(asset_directory[0], folder_name)  # type: ignore[arg-type]
                        os.makedirs(item_asset_directory, exist_ok=True)
                        logger.warning(f"Asset Warning: Asset Directory Not Found and Created: {item_asset_directory}")
                    else:
                        paths = self.asset_search_paths(item, folder_name=folder_name, asset_directory=asset_directory, folders_only=True)
                        raise Failed(f"Asset Warning: Unable to find asset folder: '{folder_name}' [{paths}]")
                return None, None, None, None, item_asset_directory, folder_name

        if file_name == "poster":
            poster_names = ["poster", "cover", "default", "folder", "movie"]
            background_names = ["background", "art", "backdrop", "fanart"]
            logo_names = ["logo", "clearlogo"]
            square_art_names = ["square", "square_art", "squareArt", "backgroundSquare"]
        else:
            poster_names = [file_name]
            background_names = [f"{file_name}_background", f"{file_name}-art", f"{file_name}-backdrop", f"{file_name}-background", f"{file_name}-fanart"]
            logo_names = [f"{file_name}_logo", f"{file_name}-clearlogo", f"{file_name}-logo"]
            square_art_names = [
                f"{file_name}_square",
                f"{file_name}_square_art",
                f"{file_name}-square",
                f"{file_name}-squareArt",
                f"{file_name}-backgroundSquare",
            ]

        for poster_name in poster_names:
            poster_matches = get_asset_image_matches(item_asset_directory, poster_name, listings)
            if len(poster_matches) > 0:
                poster = ImageData("asset_directory", os.path.abspath(poster_matches[0]), prefix=prefix, is_url=False)
                break

        for background_name in background_names:
            background_matches = get_asset_image_matches(item_asset_directory, background_name, listings)
            if len(background_matches) > 0:
                background = ImageData("asset_directory", os.path.abspath(background_matches[0]), prefix=prefix, image_type="background", is_url=False)
                break

        if not (isinstance(item, (Episode, Season)) or getattr(item, "type", None) in ("episode", "season")):
            for logo_name in logo_names:
                logo_matches = get_asset_image_matches(item_asset_directory, logo_name, listings)
                if len(logo_matches) > 0:
                    logo = ImageData("asset_directory", os.path.abspath(logo_matches[0]), prefix=prefix, image_type="logo", is_url=False)
                    break

            for square_art_name in square_art_names:
                square_art_matches = get_asset_image_matches(item_asset_directory, square_art_name, listings)
                if len(square_art_matches) > 0:
                    square_art = ImageData("asset_directory", os.path.abspath(square_art_matches[0]), prefix=prefix, image_type="square_art", is_url=False)
                    break

        if is_top_level and self.asset_folders and self.dimensional_asset_rename and (not poster or not background):
            for file in [os.path.join(item_asset_directory, name) for name in glob.glob("*.*", root_dir=item_asset_directory)]:
                if file.lower().endswith((".png", ".jpg", ".jpeg", "webp")) and not re.match(r"s\d+e\d+|season\d+", os.path.basename(file).lower()):
                    try:
                        with Image.open(file) as image:
                            _w, _h = image.size
                        if not poster and _h >= _w:
                            new_path = file if read_only else os.path.join(os.path.dirname(file), f"poster{os.path.splitext(file)[1].lower()}")
                            if not read_only:
                                os.rename(file, new_path)
                            poster = ImageData("asset_directory", os.path.abspath(new_path), prefix=prefix, is_url=False)
                        elif not background and _w > _h:
                            new_path = file if read_only else os.path.join(os.path.dirname(file), f"background{os.path.splitext(file)[1].lower()}")
                            if not read_only:
                                os.rename(file, new_path)
                            background = ImageData("asset_directory", os.path.abspath(new_path), prefix=prefix, image_type="background", is_url=False)
                        if poster and background:
                            break
                    except OSError:
                        logger.error(f"Asset Error: Failed to open image: {file}")

        return poster, background, logo, square_art, item_asset_directory, folder_name

    def get_ids(self, item):
        tmdb_id = None
        tvdb_id = None
        imdb_id = None
        if self.config.Cache:
            t_id, i_id, guid_media_type, _ = self.config.Cache.query_guid_map(item.guid)
            if t_id:
                if "movie" in guid_media_type:
                    tmdb_id = t_id[0]
                else:
                    tvdb_id = t_id[0]
            if i_id:
                imdb_id = i_id[0]
        if not tmdb_id and not tvdb_id:
            tmdb_id = self.get_tmdb_from_map(item)
        if not tmdb_id and not tvdb_id and self.is_show:
            tvdb_id = self.get_tvdb_from_map(item)
        if not imdb_id:
            imdb_id = self.get_imdb_from_map(item)
        return tmdb_id, tvdb_id, imdb_id

    def prefetch_mdblist(self, items):
        if self.config.MDBList.limit is not False:
            return
        if logger:
            logger.info("Fetching MDBList ratings...")
        primary_ids = []
        imdb_ids = []
        imdb_by_primary_id = {}
        seen_items = set()
        for item in items:
            item_to_id = self.get_parent_item(item) if isinstance(item, (Season, Episode)) else item
            if item_to_id is None:
                continue
            if item_to_id.ratingKey in seen_items:
                continue
            seen_items.add(item_to_id.ratingKey)
            tmdb_id, tvdb_id, imdb_id = self.get_ids(item_to_id)
            primary_id = tmdb_id if self.is_movie else tvdb_id
            if primary_id:
                primary_ids.append(primary_id)
                if imdb_id:
                    imdb_by_primary_id[primary_id] = imdb_id
            elif imdb_id:
                imdb_ids.append(imdb_id)

        media_type = "movie" if self.is_movie else "show"
        primary_provider = "tmdb" if self.is_movie else "tvdb"
        if primary_ids:
            try:
                primary_results = self.config.MDBList.get_items(primary_provider, media_type, primary_ids)
                imdb_ids.extend(imdb_by_primary_id[primary_id] for primary_id in primary_ids if primary_id not in primary_results and primary_id in imdb_by_primary_id)
            except LimitReached as err:
                logger.debug(err)
                return
            except Failed as err:
                logger.error(str(err))
                imdb_ids.extend(imdb_by_primary_id.values())
        if imdb_ids and self.config.MDBList.limit is False:
            try:
                imdb_results = self.config.MDBList.get_items("imdb", media_type, list(dict.fromkeys(imdb_ids)))
                for primary_id, imdb_id in imdb_by_primary_id.items():
                    if imdb_id in imdb_results:
                        self.config.MDBList.cache_item_alias(primary_provider, media_type, primary_id, imdb_results[imdb_id])
            except LimitReached as err:
                logger.debug(err)
            except Failed as err:
                logger.error(str(err))

    def prefetch_imdb(self, items, ratings=False, genres=False):
        """Batch-load IMDb ratings and genres for items outside the library preload.

        ``get_rating`` and ``get_genres`` only read data already cached. Call this
        before a pass that looks those up per item so the remaining ids share one
        ``POST /ratings`` or ``POST /genre``.
        """
        imdb = getattr(getattr(self, "config", None), "IMDb", None)
        if imdb is None or not items or not (ratings or genres):
            return
        imdb_ids = []
        seen_ids = set()
        seen_items = set()
        for item in items:
            item_to_id = self.get_parent_item(item) if isinstance(item, (Season, Episode)) else item
            if item_to_id is None:
                continue
            rating_key = getattr(item_to_id, "ratingKey", None)
            if rating_key is not None:
                if rating_key in seen_items:
                    continue
                seen_items.add(rating_key)
            _, _, imdb_id = self.get_ids(item_to_id)
            if not imdb_id or imdb_id in seen_ids:
                continue
            seen_ids.add(imdb_id)
            imdb_ids.append(imdb_id)
        if not imdb_ids:
            return
        if ratings:
            try:
                imdb.cache_library_ratings(imdb_ids)
            except Exception as error:
                logger.error(f"IMDb Error: Failed to cache ratings for {self.name}: {error}")
        if genres:
            try:
                imdb.cache_library_genres(imdb_ids)
            except Exception as error:
                logger.error(f"IMDb Error: Failed to cache genres for {self.name}: {error}")

    def get_ratings(self, item):
        ratings = {
            "plex_imdb": None,
            "plex_tmdb": None,
            "plex_tomatoes": None,
            "plex_tomatoesaudience": None,
        }
        for rating in item.ratings:
            if rating.image.startswith("imdb://"):
                ratings["plex_imdb"] = rating.value
            if rating.image.startswith("themoviedb://"):
                ratings["plex_tmdb"] = rating.value
            if rating.image.startswith("rottentomatoes://"):
                # Plex marks each Rotten Tomatoes rating as critic or audience. The icon alone isn't enough:
                # Certified Fresh critic scores use rottentomatoes://image.rating.certified.
                if rating.type in ("critic", "audience"):
                    is_critic = rating.type == "critic"
                else:
                    is_critic = rating.image.endswith(("ripe", "rotten", "certified"))
                if is_critic:
                    ratings["plex_tomatoes"] = rating.value
                else:
                    ratings["plex_tomatoesaudience"] = rating.value
        return ratings

    @staticmethod
    def get_tmdb_episode_id(item):
        try:
            guids = item.guids
        except (AttributeError, ConnectionError, TypeError):
            return None
        for guid_tag in guids:
            try:
                guid = urlparse(guid_tag.id)
                if guid.scheme == "tmdb":
                    return int(guid.netloc)
            except (AttributeError, TypeError, ValueError):
                continue
        return None

    def get_tmdb_episode(self, item, show_tmdb_id):
        episode_id = self.get_tmdb_episode_id(item)
        if episode_id:
            try:
                return self.config.TMDb.get_episode_by_id(show_tmdb_id, episode_id)
            except Failed:
                logger.debug(f"TMDb Episode ID {episode_id} was not found for show {show_tmdb_id}; using positional lookup")
        return self.config.TMDb.get_episode(show_tmdb_id, item.seasonNumber, item.episodeNumber)

    def fetch_overlay_value(self, item, variable_name):
        # Keep missing provider values local to this library's overlay run.
        missing = vars(self).setdefault("_overlay_value_misses", set())
        key = (item.ratingKey, variable_name)
        if key in missing or (str(variable_name).startswith("mdb") and (item.ratingKey, "mdb") in missing):
            return None
        try:
            value = Plex._fetch_overlay_value(self, item, variable_name)
        except MappingConvertError:
            missing.add(key)
            raise
        if value is None:
            missing.add(key)
        return value

    def _fetch_overlay_value(self, item, variable_name):
        # Shared rating fetch for overlay text and value_filter. Returns a normalized 0-10 float or None.
        if str(variable_name).startswith(("jellyfin_", "emby_")):
            raise OverlayError(f"Overlay Error: {variable_name} requires the matching Jellyfin or Emby library")
        if str(variable_name).startswith("silo_"):
            raise OverlayError(f"Overlay Error: {variable_name} requires a Silo library")
        # Reads overlay_value_cache first and returns the cached value if warm, only fetching live on a miss/expiry.
        if self.config.Cache:
            cached_value, expired = self.config.Cache.query_overlay_value_cache(self.overlay_cache_key(item), variable_name)
            if cached_value is not None and not expired:
                if util.is_valid_rating(cached_value):
                    return float(cached_value)
                if logger:
                    logger.warning(f"Overlay Warning: {variable_name} value {cached_value} is invalid; expected a finite value from 0 to 10; skipping")
        found_rating = None
        cacheable = True

        def _scale_rating(value, maximum, factor):
            if util.is_missing_rating(value):
                return None
            if not util.is_valid_rating(value, maximum=maximum):
                if logger:
                    logger.warning(f"Overlay Warning: {variable_name} value {value} is invalid for the provider's 0 to {maximum} scale; expected a finite number; skipping")
                return None
            return float(value) * factor

        item_to_id = self.get_parent_item(item) if isinstance(item, (Season, Episode)) else item
        tmdb_id, tvdb_id, imdb_id = self.get_ids(item_to_id)
        if variable_name == "tmdb_rating":
            _item = self.config.TMDb.get_item(item_to_id, tmdb_id, tvdb_id, imdb_id, is_movie=self.is_movie)
            if _item:
                if isinstance(item, Episode):
                    found_rating = self.get_tmdb_episode(item, _item.tmdb_id).vote_average
                elif isinstance(item, Season):
                    for season in _item.seasons:
                        if item.seasonNumber == season.season_number:
                            found_rating = season.average
                            break
                else:
                    found_rating = _item.vote_average
            else:
                raise MappingConvertError(f"Mapping/Convert Error: No TMDb ID for {item.title} (Guid: {item.guid})")
        elif variable_name == "imdb_rating":
            if isinstance(item, Episode):
                try:
                    found_rating = self.config.IMDb.get_episode_rating(imdb_id, item.seasonNumber, item.episodeNumber, show_ids=self.imdb_map)
                except DatasetUnavailable:
                    # IMDb already logged the failed read once; the overlay is skipped like any missing rating.
                    found_rating = None
            else:
                found_rating = self.config.IMDb.get_rating(imdb_id)
        elif variable_name == "floppy_rating":
            if not getattr(self.config, "Floppy", None):
                raise OverlayError("Overlay Error: Floppy is not configured in your config file")
            floppy_tmdb_id = tmdb_id
            if not self.is_movie and floppy_tmdb_id is None:
                try:
                    floppy_tmdb_id = self.config.TMDb.get_item(item_to_id, tmdb_id, tvdb_id, imdb_id, is_movie=False).tmdb_id
                except Failed:
                    pass
            found_rating = self.config.Floppy.get_overlay_rating(
                "episode" if isinstance(item, Episode) else "movie" if self.is_movie else "tv",
                tmdb_id=floppy_tmdb_id,
                tvdb_id=tvdb_id,
                imdb_id=imdb_id,
                season=item.seasonNumber if isinstance(item, Episode) else None,
                episode=item.episodeNumber if isinstance(item, Episode) else None,
            )
        elif variable_name == "serializd_rating":
            if not self.config.Serializd:
                raise OverlayError("Overlay Error: Serializd is not configured in your config file")
            if not tmdb_id and tvdb_id:
                tmdb_id = self.config.Convert.tvdb_to_tmdb(tvdb_id)
            if not tmdb_id and imdb_id:
                converted_id, converted_type = self.config.Convert.imdb_to_tmdb(imdb_id)
                if converted_type == "show":
                    tmdb_id = converted_id
            if not tmdb_id:
                raise MappingConvertError(f"Mapping/Convert Error: No TMDb ID for {item.title} (Guid: {item.guid})")
            if isinstance(item, Episode):
                found_rating = self.config.Serializd.get_episode_rating(tmdb_id, item.seasonNumber, item.episodeNumber)
            elif self.is_show:
                found_rating = self.config.Serializd.get_show_rating(tmdb_id)
            else:
                raise OverlayError("Overlay Error: Serializd ratings are only available for shows and episodes")
        elif str(variable_name).startswith("mdb"):
            mdb_item = None
            lookup_errors = []
            if self.config.MDBList.limit is False:
                if self.is_show and tvdb_id:
                    try:
                        mdb_item = self.config.MDBList.get_series(tvdb_id)
                    except LimitReached as err:
                        logger.debug(err)
                    except Failed as err:
                        lookup_errors.append(str(err))
                        logger.debug(str(err))
                    except Exception:
                        logger.trace(f"TVDb ID: {tvdb_id}")
                        raise
                if self.is_movie and tmdb_id:
                    try:
                        mdb_item = self.config.MDBList.get_movie(tmdb_id)
                    except LimitReached as err:
                        logger.debug(err)
                    except Failed as err:
                        lookup_errors.append(str(err))
                        logger.debug(str(err))
                    except Exception:
                        logger.trace(f"TMDb ID: {tmdb_id}")
                        raise
                if imdb_id and not mdb_item:
                    try:
                        mdb_item = self.config.MDBList.get_imdb(imdb_id)
                    except LimitReached as err:
                        logger.debug(err)
                    except Failed as err:
                        lookup_errors.append(str(err))
                        logger.debug(str(err))
                    except Exception:
                        logger.trace(f"IMDb ID: {imdb_id}")
                        raise
                if not mdb_item:
                    vars(self).setdefault("_overlay_value_misses", set()).add((item.ratingKey, "mdb"))
                    if lookup_errors:
                        logger.error(f"MDBList lookup failed for {item.title}: {'; '.join(dict.fromkeys(lookup_errors))}")
                    raise MappingConvertError(f"Mapping/Convert Error: No MdbItem for {item.title} (Guid: {item.guid})")
            if mdb_item:
                cacheable = getattr(mdb_item, "ratings_valid", True)
                if variable_name == "mdb_average_rating":
                    found_rating = _scale_rating(mdb_item.average, 100, 0.1)
                elif variable_name == "mdb_imdb_rating":
                    found_rating = mdb_item.imdb_rating if mdb_item.imdb_rating else None
                elif variable_name == "mdb_metacritic_rating":
                    found_rating = _scale_rating(mdb_item.metacritic_rating, 100, 0.1)
                elif variable_name == "mdb_metacriticuser_rating":
                    found_rating = mdb_item.metacriticuser_rating if mdb_item.metacriticuser_rating else None
                elif variable_name == "mdb_trakt_rating":
                    found_rating = _scale_rating(mdb_item.trakt_rating, 100, 0.1)
                elif variable_name == "mdb_tomatoes_rating":
                    found_rating = _scale_rating(mdb_item.tomatoes_rating, 100, 0.1)
                elif variable_name == "mdb_tomatoesaudience_rating":
                    found_rating = _scale_rating(mdb_item.tomatoesaudience_rating, 100, 0.1)
                elif variable_name == "mdb_tmdb_rating":
                    found_rating = _scale_rating(mdb_item.tmdb_rating, 100, 0.1)
                elif variable_name == "mdb_letterboxd_rating":
                    found_rating = _scale_rating(mdb_item.letterboxd_rating, 5, 2)
                elif variable_name == "mdb_myanimelist_rating":
                    found_rating = mdb_item.myanimelist_rating if mdb_item.myanimelist_rating else None
                else:
                    found_rating = _scale_rating(mdb_item.score, 100, 0.1)
        elif str(variable_name).startswith("omdb"):
            if not getattr(self.config, "OMDb", None):
                raise OverlayError("Overlay Error: OMDb is not configured in your config file")
            if self.config.OMDb.limit is not False:
                raise ServiceError("OMDb Error: Daily OMDb Limit Reached")
            elif not imdb_id:
                raise MappingConvertError(f"Mapping/Convert Error: No IMDb ID for {item.title} (Guid: {item.guid})")
            else:
                try:
                    omdb_obj = self.config.OMDb.get_omdb(imdb_id, True)
                    cacheable = getattr(omdb_obj, "ratings_valid", True)
                    if variable_name == "omdb_metascore_rating":
                        found_rating = _scale_rating(omdb_obj.metacritic_rating, 100, 0.1)
                    elif variable_name == "omdb_tomatoes_rating":
                        found_rating = _scale_rating(omdb_obj.rotten_tomatoes, 100, 0.1)
                    else:
                        found_rating = omdb_obj.imdb_rating if omdb_obj.imdb_rating else None
                except Exception:
                    logger.error(f"Cannot retrieve {variable_name} for: {imdb_id}")
                    raise
        elif str(variable_name).startswith(("anidb", "mal")):
            anidb_id = self.config.Convert.ids_to_anidb(self, item.ratingKey, tvdb_id, imdb_id, tmdb_id)
            if str(variable_name).startswith("anidb"):
                if not getattr(self.config, "AniDB", None):
                    raise OverlayError("Overlay Error: AniDB is not configured in your config file")
                if anidb_id:
                    anidb_obj = self.config.AniDB.get_anime(anidb_id)
                    cacheable = getattr(anidb_obj, "ratings_valid", True)
                    if variable_name == "anidb_rating":
                        found_rating = anidb_obj.rating
                    elif variable_name == "anidb_average_rating":
                        found_rating = anidb_obj.average
                    elif variable_name == "anidb_score_rating":
                        found_rating = anidb_obj.score
                else:
                    raise MappingConvertError(f"Mapping/Convert Error: No AniDB ID for {item.title} (Guid: {item.guid})")
            else:
                if not getattr(self.config, "MyAnimeList", None):
                    raise OverlayError("Overlay Error: MyAnimeList is not configured in your config file")
                if item.ratingKey in self.reverse_mal:
                    mal_id = self.reverse_mal[item.ratingKey]
                elif not anidb_id:
                    raise MappingConvertError(f"Mapping/Convert Error:  No AniDB ID to Convert to MyAnimeList ID for {item.title} (Guid: {item.guid})")
                else:
                    try:
                        mal_id = self.config.Convert.anidb_to_mal(anidb_id)
                    except Failed as errr:
                        raise MappingConvertError(f"Mapping/Convert Error:  {errr} of {item.title} (Guid: {item.guid})")
                if mal_id:
                    found_rating = self.config.MyAnimeList.get_anime(mal_id).score
        elif str(variable_name).startswith("plex"):
            ratings = self.get_ratings(item)
            rating_key = variable_name.replace("_rating", "")
            try:
                found_rating = ratings[rating_key]
            except KeyError:
                found_rating = None
        if found_rating is not None:
            if not util.is_valid_rating(found_rating):
                if logger:
                    logger.warning(f"Overlay Warning: {variable_name} value {found_rating} is invalid; expected a finite value from 0 to 10; skipping")
                return None
            found_rating = float(found_rating)
            if self.config.Cache and cacheable:
                self.config.Cache.update_overlay_value_cache(False, self.overlay_cache_key(item), variable_name, found_rating)
        return found_rating

    def get_locked_attributes(self, item, titles=None, year_titles=None, item_type=None):
        if not item_type:
            item_type = self.type
        item = self.reload(item)
        attrs = {}
        match_dict = {}
        fields = {f.name: f for f in item.fields if f.locked}
        if isinstance(item, (Artist, Album, Track)):
            if item.userRating:
                fields["userRating"] = item.userRating
        if isinstance(item, (Movie, Show)) and titles and titles.count(item.title) > 1:  # type: ignore[union-attr,arg-type]
            if year_titles.count(f"{item.title} ({item.year})") > 1:  # type: ignore[union-attr,arg-type]
                match_dict["title"] = item.title
                match_dict["year"] = item.year
                if hasattr(item, "editionTitle") and item.editionTitle:
                    map_key = f"{item.title} ({item.year}) [{item.editionTitle}]"
                    match_dict["edition"] = item.editionTitle
                else:
                    map_key = f"{item.title} ({item.year})"
                    match_dict["blank_edition"] = True
            else:
                map_key = f"{item.title} ({item.year})"
                match_dict["title"] = item.title
                match_dict["year"] = item.year
        elif isinstance(item, (Season, Episode, Track)) and item.index:
            map_key = int(item.index)
        else:
            map_key = item.title

        if "title" in fields:
            attrs["title"] = item.title
            if isinstance(item, (Movie, Show)):
                tmdb_id, tvdb_id, imdb_id = self.get_ids(item)
                tmdb_item = self.config.TMDb.get_item(item, tmdb_id, tvdb_id, imdb_id, is_movie=isinstance(item, Movie))
                if tmdb_item and tmdb_item.title != item.title:
                    match_dict["title"] = [item.title, tmdb_item.title]

        if match_dict:
            attrs["match"] = match_dict

        def check_field(plex_key, kometa_key, var_key=None):
            if plex_key in fields and kometa_key not in self.metadata_backup["exclude"]:
                if not var_key:
                    var_key = plex_key
                if hasattr(item, var_key):
                    plex_value = getattr(item, var_key)
                    if isinstance(plex_value, list):
                        plex_tags = [t.tag for t in plex_value]
                        if len(plex_tags) > 0 or self.metadata_backup["sync_tags"]:
                            attrs[f"{kometa_key}.sync" if self.metadata_backup["sync_tags"] else kometa_key] = None if not plex_tags else plex_tags[0] if len(plex_tags) == 1 else plex_tags
                    elif isinstance(plex_value, datetime):
                        attrs[kometa_key] = datetime.strftime(plex_value, "%Y-%m-%d")
                    else:
                        attrs[kometa_key] = plex_value

        check_field("titleSort", "sort_title")
        check_field("editionTitle", "edition")
        check_field("originalTitle", "original_artist" if self.is_music else "original_title")
        check_field("originallyAvailableAt", "originally_available")
        check_field("contentRating", "content_rating")
        check_field("userRating", "user_rating")
        check_field("audienceRating", "audience_rating")
        check_field("rating", "critic_rating")
        check_field("studio", "record_label" if self.is_music else "studio")
        check_field("tagline", "tagline")
        check_field("summary", "summary")
        check_field("index", "track")
        check_field("parentIndex", "disc")
        check_field("director", "director", var_key="directors")
        check_field("country", "country", var_key="countries")
        check_field("genre", "genre", var_key="genres")
        check_field("writer", "writer", var_key="writers")
        check_field("producer", "producer", var_key="producers")
        check_field("collection", "collection", var_key="collections")
        check_field("label", "label", var_key="labels")
        check_field("mood", "mood", var_key="moods")
        check_field("style", "style", var_key="styles")
        check_field("similar", "similar_artist")
        if item_type in util.advance_tags_to_edit:
            for advance_edit in util.advance_tags_to_edit[item_type]:
                key, options = item_advance_keys[f"item_{advance_edit}"]
                if advance_edit in self.metadata_backup["exclude"] or not hasattr(item, key) or not getattr(item, key):
                    continue
                keys = {v: k for k, v in options.items()}
                attr = getattr(item, key)
                if attr not in keys:
                    logger.error(f"Item {item.title} {advance_edit} {attr} Not Found rating key: {item.ratingKey}")
                elif keys[attr] not in ["default", "all", "never"]:
                    attrs[advance_edit] = keys[attr]

        def _recur(sub, item_type_in=None):
            sub_items = {}
            for sub_item in getattr(item, sub)():
                sub_item_key, sub_item_attrs = self.get_locked_attributes(sub_item, item_type=item_type_in)
                if sub_item_attrs:
                    sub_items[sub_item_key] = sub_item_attrs
            if sub_items:
                attrs[sub] = sub_items

        if isinstance(item, Show):
            _recur("seasons")
        elif isinstance(item, Season):
            _recur("episodes", item_type_in="Season")
        elif isinstance(item, Artist):
            _recur("albums")
        elif isinstance(item, Album):
            _recur("tracks")

        return map_key, attrs

    def get_parent_item(self, item):
        """Return the show or artist of an episode, season or album. An overlay run fetches each parent only once."""
        fetch = getattr(item, "artist" if isinstance(item, Album) else "show")
        # Not read with getattr, because PlexAPI reloads the item from the server when the key is missing.
        parent_key = vars(item).get("grandparentRatingKey" if isinstance(item, Episode) else "parentRatingKey")
        if parent_key is None or self.parent_items is None:
            return fetch()
        if parent_key not in self.parent_items:
            self.parent_items[parent_key] = fetch()
        return self.parent_items[parent_key]

    def get_item_display_title(self, item_to_sort, sort=False):
        # Only fetch the parent (show/artist) when sort needs its titleSort - previously fetched unconditionally and discarded on sort=False (2026-07-27 census: ~2,669 wasted GETs).
        if isinstance(item_to_sort, Album):
            if sort:
                return f"{self.get_parent_item(item_to_sort).titleSort} Album {item_to_sort.titleSort}"
            return f"{item_to_sort.parentTitle} Album {item_to_sort.title}"
        elif isinstance(item_to_sort, Season):
            if sort:
                return f"{self.get_parent_item(item_to_sort).titleSort} Season {item_to_sort.seasonNumber}"
            return f"{item_to_sort.parentTitle} Season {item_to_sort.seasonNumber}"
        elif isinstance(item_to_sort, Episode):
            if sort:
                return f"{self.get_parent_item(item_to_sort).titleSort} {item_to_sort.seasonEpisode.upper()}"
            return f"{item_to_sort.grandparentTitle} {item_to_sort.seasonEpisode.upper()}"
        else:
            return item_to_sort.titleSort if sort else item_to_sort.title

    def split(self, text):
        attribute, modifier = os.path.splitext(str(text).lower())
        if attribute == "item" and modifier == ".label":
            attribute = f"item_{modifier[1:]}"
            modifier = ""
        attribute = method_alias[attribute] if attribute in method_alias else attribute
        modifier = modifier_alias[modifier] if modifier in modifier_alias else modifier

        if attribute == "add_to_arr":
            attribute = "radarr_add_missing" if self.is_movie else "sonarr_add_missing"
        elif attribute in ["arr_tag", "arr_folder"]:
            attribute = f"{'rad' if self.is_movie else 'son'}{attribute}"
        elif attribute in builder.date_attributes and modifier in [".gt", ".gte"]:
            modifier = ".after"
        elif attribute in builder.date_attributes and modifier in [".lt", ".lte"]:
            modifier = ".before"
        final = f"{attribute}{modifier}"
        if text != final:
            logger.warning(f"Collection Warning: {text} attribute will run as {final}")
        return attribute, modifier, final

    def check_filters(self, item, filters_in, current_time):
        already_reloaded = False  # Same item can't change genre/label/collection mid-call, so only the first such filter needs to force a network reload.
        for filter_method, filter_data in filters_in:
            filter_attr, modifier, filter_final = self.split(filter_method)
            tag_filter = filter_attr in ["genre", "label", "collection"]
            if self.check_filter(item, filter_attr, modifier, filter_final, filter_data, current_time, force_reload=tag_filter and not already_reloaded) is False:
                return False
            if tag_filter:
                already_reloaded = True
        return True

    def check_filter(self, item, filter_attr, modifier, filter_final, filter_data, current_time, force_reload=None):
        filter_actual = attribute_translation[filter_attr] if filter_attr in attribute_translation else filter_attr
        if isinstance(item, Movie):
            item_type = "movie"
        elif isinstance(item, Show):
            item_type = "show"
        elif isinstance(item, Season):
            item_type = "season"
        elif isinstance(item, Episode):
            item_type = "episode"
        elif isinstance(item, Artist):
            item_type = "artist"
        elif isinstance(item, Album):
            item_type = "album"
        elif isinstance(item, Track):
            item_type = "track"
        else:
            return True
        if filter_attr not in builder.filters[item_type]:
            return True
        force = filter_attr in ["genre", "label", "collection"] if force_reload is None else force_reload  # Fallback preserves old always-force behavior for any future direct caller that skips check_filters.
        item = self.reload(item, force=force)
        if filter_attr in builder.date_filters:
            if util.is_date_filter(self.cached_item_attr(item, filter_actual), modifier, filter_data, filter_final, current_time):
                return False
        elif filter_attr in builder.string_filters:
            values = []
            if filter_attr == "audio_track_title":
                for media in item.media:
                    for part in media.parts:
                        values.extend([a.extendedDisplayTitle for a in part.audioStreams() if a.extendedDisplayTitle])
            elif filter_attr == "subtitle_track_title":
                for media in item.media:
                    for part in media.parts:
                        values.extend([a.extendedDisplayTitle for a in part.subtitleStreams() if a.extendedDisplayTitle])
            elif filter_attr in ["audio_codec", "audio_profile", "video_codec", "video_profile"]:
                for media in item.media:
                    attr = getattr(media, filter_actual)
                    if attr and attr not in values:
                        values.append(attr)
            elif filter_attr in ["filepath", "folder"]:
                values = [loc for loc in self.cached_item_attr(item, "locations") if loc]
            elif filter_attr == "season_title":
                values = [item.season().title]
            elif filter_attr == "show_title":
                values = [item.show().title]
            else:
                # summary/editionTitle can be written by update_details with no cache eviction anywhere (unlike title/studio/content_rating's operations.py path, which does evict) - read live, not cached, for these two specifically.
                test_value = getattr(item, filter_actual) if filter_actual in ("summary", "editionTitle") else self.cached_item_attr(item, filter_actual)
                values = [test_value] if test_value else []
            if util.is_string_filter(values, modifier, filter_data):
                return False
        elif filter_attr in builder.boolean_filters:
            filter_check = False
            if filter_attr == "has_collection":
                filter_check = len(self.cached_item_attr(item, "collections")) > 0
            elif filter_attr == "has_edition":
                # editionTitle can be written by update_details with no cache eviction anywhere - read live, not cached.
                filter_check = True if item.editionTitle else False
            elif filter_attr == "has_stinger":
                filter_check = False
                if item.ratingKey in self.movie_rating_key_map and self.movie_rating_key_map[item.ratingKey] in self.config.mediastingers:
                    filter_check = True
            elif filter_attr == "has_overlay":
                for label in self.item_labels(item):
                    if label.tag.lower().endswith(" overlay") or label.tag.lower() == "overlay":
                        filter_check = True
                        break
            elif filter_attr == "has_dolby_vision":
                for media in item.media:
                    for part in media.parts:
                        for stream in part.videoStreams():
                            if stream.DOVIPresent:
                                filter_check = True
                                break
            if util.is_boolean_filter(filter_data, filter_check):
                return False
        elif filter_attr == "history":
            item_date = self.cached_item_attr(item, "originallyAvailableAt")
            if item_date is None:
                return False
            elif filter_data == "day":
                if item_date.month != current_time.month or item_date.day != current_time.day:
                    return False
            elif filter_data == "month":
                if item_date.month != current_time.month:
                    return False
            else:
                date_match = False
                for i in range(filter_data):
                    check_date = current_time - timedelta(days=i)
                    if item_date.month == check_date.month and item_date.day == check_date.day:
                        date_match = True
                if date_match is False:
                    return False
        elif filter_attr in ["seasons", "episodes", "albums", "tracks"]:
            if filter_attr == "seasons":
                sub_items = self.cached_item_subitems(item, "seasons")
            elif filter_attr == "albums":
                sub_items = self.cached_item_subitems(item, "albums")
            elif filter_attr == "tracks":
                sub_items = self.cached_item_subitems(item, "tracks")
            else:
                sub_items = self.cached_item_subitems(item, "episodes")
            filters_in = []
            percentage = 60
            count = None
            for sub_atr, sub_data in filter_data.items():
                if sub_atr == "percentage":
                    percentage = sub_data
                elif sub_atr == "count":
                    count = sub_data
                elif sub_atr == "latest":
                    continue
                else:
                    filters_in.append((sub_atr, sub_data))
            if filter_attr == "seasons" and filter_data.get("latest"):
                numbered_seasons = [season for season in sub_items if season.index is not None and season.index > 0]
                if not numbered_seasons or not self.check_filters(max(numbered_seasons, key=lambda season: season.index), filters_in, current_time):
                    return False
            elif count is not None:
                matches = 0
                for sub_item in sub_items:
                    if self.check_filters(sub_item, filters_in, current_time) is True:
                        matches += 1
                        if matches >= count:
                            break
                if matches < count:
                    return False
            else:
                failure_threshold = len(sub_items) * ((100 - percentage) / 100)
                failures = 0
                for sub_item in sub_items:
                    if self.check_filters(sub_item, filters_in, current_time) is False:
                        failures += 1
                    if failures > failure_threshold:
                        return False
        elif (filter_attr != "year" and filter_attr in builder.number_filters) or modifier in [".gt", ".gte", ".lt", ".lte", ".count_gt", ".count_gte", ".count_lt", ".count_lte"]:
            # Media-file properties, including Dolby Vision stream values, can be cached; ratings/tmdb_* stay uncached since update_item_details can write those mid-run.
            cacheable = filter_attr in ("channels", "height", "width", "aspect", "versions", "audio_language", "subtitle_language", "duration", "dovi_level", "dovi_profile")
            cache_key = (item.ratingKey, f"media_number:{filter_attr}")
            if cacheable and cache_key in self.filter_attr_cache:
                test_number = self.filter_attr_cache[cache_key]
            else:
                test_number = []
                if filter_attr in ["channels", "height", "width", "aspect"]:
                    test_number = 0
                    for media in item.media:
                        attr = getattr(media, filter_actual)
                        if attr and attr > test_number:
                            test_number = attr
                elif filter_attr == "stinger_rating":
                    test_number = None
                    if item.ratingKey in self.movie_rating_key_map and self.movie_rating_key_map[item.ratingKey] in self.config.mediastingers:
                        test_number = self.config.mediastingers[self.movie_rating_key_map[item.ratingKey]]
                elif filter_attr == "versions":
                    test_number = len(item.media)
                elif filter_attr in ["dovi_level", "dovi_profile"]:
                    stream_attribute = "DOVILevel" if filter_attr == "dovi_level" else "DOVIProfile"
                    for media in item.media:
                        for part in media.parts:
                            test_number.extend(value for stream in part.videoStreams() if getattr(stream, "DOVIPresent", False) and (value := getattr(stream, stream_attribute, None)) is not None)
                elif filter_attr == "audio_language":
                    for media in item.media:
                        for part in media.parts:
                            test_number.extend([a.language for a in part.audioStreams()])
                elif filter_attr == "subtitle_language":
                    for media in item.media:
                        for part in media.parts:
                            test_number.extend([s.language for s in part.subtitleStreams()])
                elif filter_attr == "duration":
                    test_number = getattr(item, filter_actual)
                    if test_number:
                        test_number /= 60000
                else:
                    test_number = getattr(item, filter_actual)
                if cacheable:
                    self.filter_attr_cache[cache_key] = test_number
            if modifier in [".count_gt", ".count_gte", ".count_lt", ".count_lte"]:
                test_number = len(test_number) if test_number else 0  # type: ignore[arg-type]
                modifier = f".{modifier[7:]}"
            if filter_attr in ["dovi_level", "dovi_profile"]:
                if not isinstance(test_number, list) or not test_number:
                    return False
                if modifier == ".not" and filter_data in test_number:
                    return False
                if modifier != ".not" and all(util.is_number_filter(value, modifier, filter_data) for value in test_number):
                    return False
            elif test_number is None or util.is_number_filter(test_number, modifier, filter_data):
                return False
        else:
            attrs = []
            if filter_attr in ["resolution", "audio_language", "subtitle_language"]:
                for media in item.media:
                    if filter_attr == "resolution":
                        res = str(media.videoResolution) if media.videoResolution else ""
                        # Exact filters are validated to Plex's resolution keys; regex filters use display values.
                        if modifier == ".regex" and res.isdigit():
                            res = f"{res}p"
                        attrs.append(res)
                    for part in media.parts:
                        if filter_attr == "audio_language":
                            for a in part.audioStreams():
                                attrs.extend([a.language, a.languageCode])
                        if filter_attr == "subtitle_language":
                            for s in part.subtitleStreams():
                                attrs.extend([s.language, s.languageCode])
            elif filter_attr in ["content_rating", "year", "rating"]:
                attrs = [getattr(item, filter_actual)]
            elif filter_attr in ["actor", "country", "director", "genre", "label", "producer", "writer", "collection", "network"]:
                # genre/label/collection are covered by check_filters' force-reload above; the other 6 here are never written by Kometa anywhere, so caching is safe for the whole set.
                attrs = [attr.tag for attr in self.cached_item_attr(item, filter_actual)]
            else:
                raise Failed(f"Filter Error: filter: {filter_final} not supported")
            if modifier == ".regex":
                has_match = False
                for reg in filter_data:
                    for name in attrs:
                        if isinstance(name, str):
                            if re.compile(reg).search(name):
                                has_match = True
                if has_match is False:
                    return False
            elif (not list(set(filter_data) & set(attrs)) and modifier == "") or (list(set(filter_data) & set(attrs)) and modifier == ".not"):
                return False
        return True
