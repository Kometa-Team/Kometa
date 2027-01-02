import bisect
import hashlib
import json
import os
import re
import time
from concurrent.futures import Future, wait
from datetime import datetime, timedelta
from functools import wraps

from arrapi import ArrException
from dateutil.relativedelta import relativedelta
from plexapi.audio import Album, Artist, Track
from plexapi.collection import Collection
from plexapi.exceptions import BadRequest, NotFound
from plexapi.video import Episode, Movie, Season, Show
from tmdbapis import TMDbException
from tmdbapis.tmdb import discover_movie_sort_options, discover_tv_sort_options

from modules import (
    anidb,
    anilist,
    apple_chart,
    flicklist,
    floppy,
    icheckmovies,
    imdb,
    lastfm,
    letterboxd,
    lidarr,
    listrr,
    mal,
    mdblist,
    mojo,
    people_posters,
    plex,
    radarr,
    seerr,
    serializd,
    simkl,
    sonarr,
    spotify_chart,
    stevenlu,
    tautulli,
    textfile,
    timings,
    tmdb,
    tracearr,
    trackfile,
    tvdb,
    util,
    wetrakr,
    yamtrack,
    ytmusic,
)
from modules.overlay import Overlay, rating_sources
from modules.poster import KometaImage
from modules.request import quote
from modules.util import BuilderValidationError, Deleted, Failed, FilterFailed, ImageNotFound, MappingConvertError, NonExisting, NotScheduled, NotScheduledRange, ServiceError

logger = util.logger

mdb_list_arr_types = {"radarr_taglist": "tmdb", "sonarr_taglist": "tmdb_show"}
lastfm_track_builders = ("lastfm_user_top_tracks", "lastfm_user_loved_tracks", "lastfm_user_recent_tracks", "lastfm_chart_top_tracks")
ytmusic_track_builders = ("ytmusic_list", *spotify_chart.builders)


def _is_media_item(item, types):
    """Recognize native Plex objects and supported media server adapters."""
    if isinstance(item, types):
        return True
    # Import lazily because the adapters depend on Library during startup.
    from modules.mediabrowser import MediaBrowserItem
    from modules.silo import SiloItem

    classes = types if isinstance(types, tuple) else (types,)
    levels = {cls.__name__.lower() for cls in classes}
    return isinstance(item, (SiloItem, MediaBrowserItem)) and item.type in levels


def _article_last(title):
    """Move a leading English article to the end for <<title>> in sort_title: "The Mummy" -> "Mummy, The"."""
    for article in ("The", "A", "An"):
        if title.startswith(f"{article} ") and title[len(article) :].strip():
            return f"{title[len(article):].strip()}, {article}"
    return title


def _items_to_move(items, current_items):
    """Return the indexes of ``items`` that have to move so the collection ends up in the order of ``items``.

    The items that are already in the right order relative to each other (the longest run of
    increasing current positions) stay where they are, so a new item in a 600-item list costs
    one move instead of moving every item after it.

    Returns ``None`` when the minimal set can't be worked out safely: an item appears twice
    (playlists allow that) or the collection holds items that aren't in ``items``. The caller
    then falls back to comparing position by position.
    """
    keys = [item.ratingKey for item in items]
    current_keys = [item.ratingKey for item in current_items]
    if len(set(keys)) != len(keys) or len(set(current_keys)) != len(current_keys) or not set(current_keys) <= set(keys):
        return None
    current_position = {key: position for position, key in enumerate(current_keys)}
    tail_positions = []
    tail_indexes = []
    previous_index = [-1] * len(keys)
    for index, key in enumerate(keys):
        position = current_position.get(key)
        if position is None:
            continue
        length = bisect.bisect_left(tail_positions, position)
        previous_index[index] = tail_indexes[length - 1] if length else -1
        if length == len(tail_positions):
            tail_positions.append(position)
            tail_indexes.append(index)
        else:
            tail_positions[length] = position
            tail_indexes[length] = index
    keep = set()
    index = tail_indexes[-1] if tail_indexes else -1
    while index != -1:
        keep.add(index)
        index = previous_index[index]
    return {index for index in range(len(keys)) if index not in keep}


def _default_music_level(methods, data=None):
    data = data or {}
    for method in ("apple_chart", "itunes_chart"):
        if method in methods:
            chart = data.get(methods[method])
            if isinstance(chart, dict) and str(chart.get("type", "track")).lower() == "album":
                return "album"
            return "track"
    if "lastfm_user_top_albums" in methods:
        return "album"
    if "tautulli_top" in methods or "tautulli_watched" in methods:
        return "album"
    if any(method in methods for method in (*lastfm_track_builders, *ytmusic_track_builders, *textfile.builders, *trackfile.builders, "plex_id", "plex_rating_key")):
        return "track"
    return "artist"


_lastfm_music_level = _default_music_level


# Builders whose ids can differ between libraries: they return rating keys, or use the library's own Radarr, Sonarr or Lidarr.
library_specific_builders = (
    anidb.builders
    + anilist.builders
    + mal.builders
    + tautulli.builders
    + tracearr.builders
    + radarr.builders
    + sonarr.builders
    + lidarr.builders
    + lastfm.builders
    + ytmusic.builders
    + spotify_chart.builders
    + apple_chart.builders
    + ["yamtrack_tracked", "floppy_tracked"]
    + trackfile.builders
)


def is_library_method(method):
    return "plex" in method or method in library_builders


def _service_lock_key(method):
    # Experiment C: classifies method into a lock bucket, mirroring gather_ids' dispatch below; unrecognized methods fall into "other" so they're always locked.
    if is_library_method(method):
        return "plex"
    if "tautulli" in method:
        return "tautulli"
    if "tracearr" in method:
        return "tracearr"
    if "anidb" in method:
        return "anidb"
    if "anilist" in method:
        return "anilist"
    if "mal" in method:
        return "mal"
    if "lastfm" in method:
        return "lastfm"
    if "ytmusic" in method:
        return "ytmusic"
    if "tvdb" in method:
        return "tvdb"
    if "imdb" in method:
        return "imdb"
    if "icheckmovies" in method:
        return "icheckmovies"
    if "letterboxd" in method:
        return "letterboxd"
    if method in textfile.builders:
        return "textfile"
    if method in trackfile.builders:
        return "trackfile"
    if "stevenlu" in method:
        return "stevenlu"
    if "mojo" in method:
        return "mojo"
    if "mdblist" in method:
        return "mdblist"
    if "simkl" in method:
        return "simkl"
    if "tmdb" in method:
        return "tmdb"
    if "yamtrack" in method:
        return "yamtrack"
    if "serializd" in method:
        return "serializd"
    if "floppy" in method:
        return "floppy"
    if "radarr" in method:
        return "radarr"
    if "seerr" in method:
        return "seerr"
    if "sonarr" in method:
        return "sonarr"
    if "listrr" in method:
        return "listrr"
    return "other"


def _writes_list(func):
    """Forget the loaded TMDb and IMDb lists after func, even if it failed halfway: Kometa may have changed one of them, or a list that feeds one."""

    @wraps(func)
    def wrapper(self, *args, **kwargs):
        try:
            return func(self, *args, **kwargs)
        finally:
            self.config.forget_lists()

    return wrapper


def prefetch_gather_ids(config, builder):
    """Submits non-Plex gather_ids calls to the shared pool, aligned with builder.builders; Plex pairs get None (main-thread only) and so does everything if threading is off."""
    pairs = builder.builders
    if config.thread_pool is None or not config.general["threading"]["parallel_sources"]:
        return [None] * len(pairs)
    return [None if is_library_method(method) else config.thread_pool.submit(builder.gather_ids, method, value) for method, value in pairs]


advance_new_agent = ["item_metadata_language", "item_use_original_title"]
advance_show = [
    "item_episode_sorting",
    "item_keep_episodes",
    "item_delete_episodes",
    "item_season_display",
]
library_builders = ["library_all", "library_search", "library_pilots", "server_watchlist"]
native_all_builders = ["jellyfin_all", "emby_all", "silo_all"]
# Older names that still work. plex_all, plex_search, and plex_pilots are renamed when a definition is read;
# the server-named *_all builders keep their own name until _plex has checked the library's server.
deprecated_builders = {"plex_all": "library_all", "plex_search": "library_search", "plex_pilots": "library_pilots", "jellyfin_all": "library_all", "emby_all": "library_all", "silo_all": "library_all"}
renamed_builders = {"plex_all": "library_all", "plex_search": "library_search", "plex_pilots": "library_pilots"}
all_builders = (
    anidb.builders
    + anilist.builders
    + floppy.builders
    + icheckmovies.builders
    + imdb.builders
    + letterboxd.builders
    + mal.builders
    + mojo.builders
    + plex.builders
    + library_builders
    + native_all_builders
    + stevenlu.builders
    + tautulli.builders
    + tracearr.builders
    + textfile.builders
    + tmdb.builders
    + tvdb.builders
    + yamtrack.builders
    + serializd.builders
    + mdblist.builders
    + simkl.builders
    + radarr.builders
    + seerr.builders
    + sonarr.builders
    + lidarr.builders
    + lastfm.builders
    + ytmusic.builders
    + spotify_chart.builders
    + apple_chart.builders
    + trackfile.builders
    + flicklist.builders
    + listrr.builders
    + wetrakr.builders
)
show_only_builders = [
    *serializd.builders,
    "tmdb_network",
    "tmdb_show",
    "tmdb_show_details",
    "tvdb_show",
    "tvdb_show_details",
    "tmdb_airing_today",
    "tmdb_on_the_air",
    "library_pilots",
    "builder_level",
    "item_tmdb_season_titles",
    "sonarr_all",
    "sonarr_taglist",
    "flicklist_up_next",
    "flicklist_tracked",
]
movie_only_builders = [
    "letterboxd_list",
    "letterboxd_list_details",
    *letterboxd.semantic_builders,
    "letterboxd_user_films",
    "letterboxd_user_films_details",
    "letterboxd_user_reviews",
    "letterboxd_user_reviews_details",
    "icheckmovies_list",
    "icheckmovies_list_details",
    "stevenlu_popular",
    "tmdb_collection",
    "tmdb_collection_details",
    "tmdb_movie",
    "tmdb_movie_details",
    "tmdb_now_playing",
    "tvdb_movie",
    "tvdb_movie_details",
    "tmdb_upcoming",
    "radarr_all",
    "radarr_taglist",
    "mojo_world",
    "mojo_domestic",
    "mojo_international",
    "mojo_record",
    "mojo_all_time",
    "mojo_never",
]
music_only_builders = ["item_album_sorting", *lidarr.builders, "lidarr_add_missing", *lastfm.builders, *ytmusic.builders, *spotify_chart.builders, *apple_chart.builders, *trackfile.builders]
summary_details = [
    "summary",
    "tmdb_summary",
    "tmdb_description",
    "tmdb_biography",
    "tvdb_summary",
    "tvdb_description",
    "yamtrack_description",
    "floppy_description",
    "letterboxd_description",
    "icheckmovies_description",
    "flicklist_description",
    "wetrakr_description",
]
poster_details = ["url_poster", "tmdb_poster", "tmdb_profile", "tvdb_poster", "file_poster", "people_poster"]
background_details = ["url_background", "tmdb_background", "tvdb_background", "file_background"]
logo_details = ["url_logo", "file_logo"]
square_art_details = ["url_square_art", "file_square_art"]
boolean_details = [
    "show_filtered",
    "show_unfiltered",
    "show_missing",
    "save_report",
    "missing_only_released",
    "only_filter_missing",
    "delete_below_minimum",
    "asset_folders",
    "create_asset_folders",
]
scheduled_boolean = ["visible_library", "visible_home", "visible_shared"]
string_details = ["sort_title", "content_rating", "name_mapping", "silo_shelf"]
ignored_details = [
    "asset_directory",
    "smart_filter",
    "smart_label",
    "smart_url",
    "run_again",
    "schedule",
    "sync_mode",
    "template",
    "variables",
    "test",
    "suppress_overlays",
    "delete_not_scheduled",
    "tmdb_person",
    "build_collection",
    "collection_order",
    "builder_level",
    "overlay",
    "kometa_poster",
    "pmm_poster",
    "validate_builders",
    "libraries",
    "sync_to_users",
    "exclude_users",
    "collection_name",
    "playlist_name",
    "name",
    "limit",
    "blank_collection",
    "allowed_library_types",
    "run_definition",
    "delete_playlist",
    "ignore_blank_results",
    "only_run_on_create",
    "delete_collections_named",
    "tmdb_person_offset",
    "append_label",
    "key_name",
    "translation_key",
    "translation_prefix",
    "tmdb_birthday",
    "tmdb_deathday",
    "hub_priority",
]
details = (
    [
        "ignore_ids",
        "ignore_imdb_ids",
        "server_preroll",
        "changes_webhooks",
        "collection_filtering",
        "collection_mode",
        "url_theme",
        "file_theme",
        "minimum_items",
        "label",
        "album_sorting",
        "cache_builders",
        "tmdb_region",
        "default_percent",
    ]
    + boolean_details
    + scheduled_boolean
    + string_details
)
collectionless_details = ["collection_order", "plex_collectionless", "label", "label_sync_mode", "test", "item_label"] + poster_details + background_details + logo_details + square_art_details + summary_details + string_details + all_builders
item_false_details = ["item_lock_background", "item_lock_poster", "item_lock_square_art", "item_lock_title"]
item_bool_details = [
    "item_tmdb_season_titles",
    "revert_overlay",
    "item_assets",
    "item_refresh",
    "item_analyze",
] + item_false_details
item_details = (
    [
        "item_critic_rating",
        "item_audience_rating",
        "item_user_rating",
        "non_item_remove_label",
        "item_label",
        "item_genre",
        "item_edition",
        "item_radarr_tag",
        "item_sonarr_tag",
        "item_refresh_delay",
    ]
    + item_bool_details
    + list(plex.item_advance_keys.keys())
)
none_details = [
    "label.sync",
    "item_label.sync",
    "item_genre.sync",
    "radarr_taglist",
    "sonarr_taglist",
    "lidarr_taglist",
    "item_edition",
    "item_critic_rating",
    "item_audience_rating",
    "item_user_rating",
    "flicklist_watchlist",
    "flicklist_favorites",
    "flicklist_watched",
    "flicklist_up_next",
    "flicklist_tracked",
    "flicklist_ratings",
    "wetrakr_favorites",
    "wetrakr_tracking",
    "wetrakr_ratings",
]
none_builders = [
    "radarr_taglist",
    "sonarr_taglist",
    "lidarr_taglist",
    "flicklist_watchlist",
    "flicklist_favorites",
    "flicklist_watched",
    "flicklist_up_next",
    "flicklist_tracked",
    "flicklist_ratings",
    "wetrakr_favorites",
    "wetrakr_tracking",
    "wetrakr_ratings",
]
radarr_details = [
    "radarr_add_missing",
    "radarr_add_existing",
    "radarr_upgrade_existing",
    "radarr_monitor_existing",
    "radarr_folder",
    "radarr_root_folder_path",
    "radarr_monitor",
    "radarr_search",
    "radarr_availability",
    "radarr_minimum_availability",
    "radarr_quality",
    "radarr_quality_profile",
    "radarr_tag",
    "radarr_tags",
    "item_radarr_tag",
    "radarr_ignore_cache",
]
sonarr_details = [
    "sonarr_add_missing",
    "sonarr_add_existing",
    "sonarr_upgrade_existing",
    "sonarr_monitor_existing",
    "sonarr_folder",
    "sonarr_root_folder_path",
    "sonarr_monitor",
    "sonarr_language",
    "sonarr_language_profile",
    "sonarr_series",
    "sonarr_series_type",
    "sonarr_quality",
    "sonarr_quality_profile",
    "sonarr_season",
    "sonarr_season_folder",
    "sonarr_search",
    "sonarr_cutoff_search",
    "sonarr_tag",
    "sonarr_tags",
    "item_sonarr_tag",
    "sonarr_ignore_cache",
]
seerr_details = ["seerr_add_missing", "seerr_add_existing", "seerr_instance", "seerr_overrides"]
lidarr_details = ["lidarr_add_missing"]
album_details = ["non_item_remove_label", "item_album_sorting"]
sub_filters = [
    "filepath",
    "audio_track_title",
    "subtitle_track_title",
    "resolution",
    "audio_language",
    "subtitle_language",
    "has_dolby_vision",
    "dovi_level",
    "dovi_profile",
    "channels",
    "height",
    "width",
    "aspect",
    "audio_codec",
    "audio_profile",
    "video_codec",
    "video_profile",
    "versions",
]
filters_by_type = {
    "movie_show_season_episode_artist_album_track": [
        "title",
        "summary",
        "collection",
        "has_collection",
        "added",
        "last_played",
        "user_rating",
        "plays",
        "filepath",
        "label",
        "audio_track_title",
        "subtitle_track_title",
        "audio_codec",
        "versions",
    ],
    "movie_show_season_episode_album_track": ["year"],
    "movie_show_season_episode_artist_album": ["has_overlay"],
    "movie_show_season_episode": [
        "resolution",
        "audio_language",
        "subtitle_language",
        "has_dolby_vision",
        "dovi_level",
        "dovi_profile",
        "channels",
        "height",
        "width",
        "aspect",
        "audio_profile",
        "video_codec",
        "video_profile",
    ],
    "movie_show_episode_album": ["release", "critic_rating", "history"],
    "movie_show_episode_track": ["duration"],
    "movie_show_artist_album": ["genre"],
    "movie_show_episode": ["actor", "content_rating", "audience_rating"],
    "movie_show": [
        "studio",
        "original_language",
        "tmdb_vote_count",
        "tmdb_vote_average",
        "tmdb_year",
        "tmdb_genre",
        "tmdb_title",
        "tmdb_keyword",
        "imdb_keyword",
        "edition",
        "has_edition",
    ],
    "movie_episode": ["director", "producer", "writer"],
    "movie_artist": ["country"],
    "show_artist": ["folder"],
    "show_season": ["episodes"],
    "season_episode": ["show_title"],
    "artist_album": ["tracks"],
    "movie": ["stinger_rating", "has_stinger"],
    "show": [
        "seasons",
        "tmdb_status",
        "tmdb_type",
        "origin_country",
        "network",
        "first_episode_aired",
        "last_episode_aired",
        "last_episode_aired_or_never",
        "tvdb_title",
        "tvdb_status",
        "tvdb_genre",
    ],
    "episode": ["season_title"],
    "artist": ["albums"],
    "album": ["record_label"],
}
filters = {
    "movie": [item for check, sub in filters_by_type.items() for item in sub if "movie" in check],
    "show": [item for check, sub in filters_by_type.items() for item in sub if "show" in check],
    "season": [item for check, sub in filters_by_type.items() for item in sub if "season" in check],
    "episode": [item for check, sub in filters_by_type.items() for item in sub if "episode" in check],
    "artist": [item for check, sub in filters_by_type.items() for item in sub if "artist" in check],
    "album": [item for check, sub in filters_by_type.items() for item in sub if "album" in check],
    "track": [item for check, sub in filters_by_type.items() for item in sub if "track" in check],
}
tmdb_filters = [
    "original_language",
    "origin_country",
    "tmdb_vote_count",
    "tmdb_vote_average",
    "tmdb_year",
    "tmdb_keyword",
    "tmdb_genre",
    "first_episode_aired",
    "last_episode_aired",
    "last_episode_aired_or_never",
    "tmdb_status",
    "tmdb_type",
    "tmdb_title",
]
tvdb_filters = ["tvdb_title", "tvdb_status", "tvdb_genre"]
imdb_filters = ["imdb_keyword"]
string_filters = [
    "title",
    "season_title",
    "show_title",
    "summary",
    "studio",
    "edition",
    "record_label",
    "folder",
    "filepath",
    "audio_track_title",
    "subtitle_track_title",
    "tmdb_title",
    "audio_codec",
    "audio_profile",
    "video_codec",
    "video_profile",
    "tvdb_title",
    "tvdb_status",
]
string_modifiers = ["", ".not", ".is", ".isnot", ".begins", ".ends", ".regex"]
tag_filters = [
    "actor",
    "collection",
    "content_rating",
    "country",
    "director",
    "network",
    "genre",
    "label",
    "producer",
    "year",
    "origin_country",
    "writer",
    "resolution",
    "audio_language",
    "subtitle_language",
    "tmdb_keyword",
    "tmdb_genre",
    "imdb_keyword",
    "tvdb_genre",
]
tag_modifiers = ["", ".not", ".regex", ".count_gt", ".count_gte", ".count_lt", ".count_lte"]
boolean_filters = ["has_collection", "has_edition", "has_overlay", "has_dolby_vision", "has_stinger"]
date_filters = [
    "release",
    "added",
    "last_played",
    "first_episode_aired",
    "last_episode_aired",
    "last_episode_aired_or_never",
]
date_modifiers = ["", ".not", ".before", ".after", ".regex"]
number_filters = [
    "year",
    "tmdb_year",
    "critic_rating",
    "audience_rating",
    "user_rating",
    "tmdb_vote_count",
    "tmdb_vote_average",
    "plays",
    "duration",
    "channels",
    "height",
    "width",
    "aspect",
    "versions",
    "dovi_level",
    "dovi_profile",
    "stinger_rating",
]
number_modifiers = ["", ".not", ".gt", ".gte", ".lt", ".lte"]
special_filters = [
    "history",
    "episodes",
    "seasons",
    "albums",
    "tracks",
    "original_language",
    "original_language.not",
    "tmdb_status",
    "tmdb_status.not",
    "tmdb_type",
    "tmdb_type.not",
]
all_filters = (
    boolean_filters
    + special_filters
    + [f"{f}{m}" for f in string_filters for m in string_modifiers]
    + [f"{f}{m}" for f in tag_filters for m in tag_modifiers]
    + [f"{f}{m}" for f in date_filters for m in date_modifiers]
    + [f"{f}{m}" for f in number_filters for m in number_modifiers]
)
date_attributes = plex.date_attributes + ["first_episode_aired", "last_episode_aired", "last_episode_aired_or_never"]
year_attributes = plex.year_attributes + ["tmdb_year"]
number_attributes = plex.number_attributes + ["channels", "height", "width", "tmdb_vote_count", "stinger_rating", "dovi_level", "dovi_profile"]
tag_attributes = plex.tag_attributes
string_attributes = plex.string_attributes + string_filters
float_attributes = plex.float_attributes + ["aspect", "tmdb_vote_average"]
boolean_attributes = plex.boolean_attributes + boolean_filters
smart_invalid = ["collection_order", "builder_level"]
smart_only = ["collection_filtering"]
smart_url_invalid = (
    [
        "filters",
        "run_again",
        "sync_mode",
        "show_filtered",
        "show_unfiltered",
        "show_missing",
        "save_report",
        "smart_label",
    ]
    + radarr_details
    + sonarr_details
    + seerr_details
    + lidarr_details
)
custom_sort_builders = [
    *lastfm.builders,
    *ytmusic.builders,
    *spotify_chart.builders,
    *apple_chart.builders,
    *trackfile.builders,
    "library_search",
    "plex_watchlist",
    "server_watchlist",
    "library_pilots",
    "tmdb_list",
    "tmdb_popular",
    "tmdb_now_playing",
    "tmdb_top_rated",
    "tmdb_trending_daily",
    "tmdb_trending_weekly",
    "tmdb_discover",
    "text",
    "text_file",
    "tvdb_list",
    "imdb_chart",
    "imdb_list",
    "imdb_award",
    "imdb_search",
    "imdb_watchlist",
    "stevenlu_popular",
    "tmdb_upcoming",
    "tmdb_airing_today",
    "tmdb_on_the_air",
    "mdblist_streaming",
    "mdblist_watchlist",
    "mdblist_userlist",
    "floppy_list",
    "floppy_list_details",
    "floppy_tracked",
    "yamtrack_list",
    "yamtrack_tracked",
    "tracearr_history",
    "tracearr_popular",
    "tracearr_watched",
    "tracearr_trending",
    "tracearr_rewatched",
    "tracearr_completed",
    "tracearr_binged",
    "tracearr_transcoded",
    "tracearr_watch_time",
    "tracearr_in_progress",
    "tracearr_watched_media",
    *tautulli.builders,
    "mdblist_list",
    "mdblist_watchlist",
    "letterboxd_list",
    *letterboxd.semantic_builders,
    "icheckmovies_list",
    "anilist_top_rated",
    "anilist_popular",
    "anilist_trending",
    "anilist_search",
    "anilist_userlist",
    "mal_all",
    "mal_airing",
    "mal_upcoming",
    "mal_tv",
    "mal_movie",
    "mal_ova",
    "mal_special",
    "mal_search",
    "mal_popular",
    "mal_favorite",
    "mal_suggested",
    "mal_userlist",
    "mal_season",
    "mal_genre",
    "mal_studio",
    "mojo_world",
    "mojo_domestic",
    "mojo_international",
    "mojo_record",
    "mojo_all_time",
    "mojo_never",
    "anidb_tag",
    "anidb_tag_name",
    "simkl_trending",
    "simkl_dvd",
    "flicklist_list",
    "listrr_list",
    "listrr_list_details",
    "flicklist_user_lists",
    "flicklist_watchlist",
    "flicklist_favorites",
    "flicklist_up_next",
    "wetrakr_list",
    "wetrakr_user_lists",
    "wetrakr_favorites",
]
episode_parts_only = ["library_pilots"]
overlay_only = ["overlay", "suppress_overlays", "value_filter"]
overlay_attributes = (
    [
        "filters",
        "limit",
        "show_missing",
        "save_report",
        "missing_only_released",
        "minimum_items",
        "cache_builders",
        "tmdb_region",
        "default_percent",
    ]
    + all_builders
    + overlay_only
)
parts_collection_valid = (
    [
        "filters",
        "value_filter",
        "library_all",
        *native_all_builders,
        "library_search",
        "plex_id",
        "plex_rating_key",
        "text",
        "text_file",
        "lastfm_user_top_albums",
        "lastfm_user_top_tracks",
        "lastfm_user_loved_tracks",
        "lastfm_user_recent_tracks",
        "lastfm_user_tags",
        "lastfm_tag_charts",
        "lastfm_chart_top_tracks",
        *tautulli.music_builders,
        *ytmusic.builders,
        *spotify_chart.builders,
        *apple_chart.builders,
        *trackfile.builders,
        "collection_filtering",
        "collection_mode",
        "label",
        "visible_library",
        "limit",
        "visible_home",
        "visible_shared",
        "show_missing",
        "save_report",
        "missing_only_released",
        "server_preroll",
        "changes_webhooks",
        "item_lock_background",
        "item_lock_poster",
        "item_lock_square_art",
        "item_lock_title",
        "item_refresh",
        "item_refresh_delay",
        "imdb_list",
        "imdb_search",
        "mdblist_list",
        "mdblist_list_details",
        "mdblist_watchlist",
        "mdblist_userlist",
        "flicklist_list",
        "flicklist_list_details",
        "flicklist_user_lists",
        "wetrakr_list",
        "wetrakr_list_details",
        "wetrakr_user_lists",
        "floppy_list",
        "floppy_list_details",
        "floppy_tracked",
        "cache_builders",
        "url_theme",
        "file_theme",
        "item_label",
        "default_percent",
        "non_item_remove_label",
        "item_analyze",
        "sync_to_mdb_list",
        "sync_to_flicklist_list",
        "sync_to_wetrakr_list",
        "list_export",
    ]
    + episode_parts_only
    + summary_details
    + poster_details
    + background_details
    + logo_details
    + square_art_details
    + string_details
    + lidarr_details
)
playlist_attributes = (
    [
        "smart_filter",
        "smart_label",
        "smart_url",
        "filters",
        "name_mapping",
        "show_filtered",
        "show_unfiltered",
        "show_missing",
        "save_report",
        "allowed_library_types",
        "run_definition",
        "missing_only_released",
        "only_filter_missing",
        "delete_below_minimum",
        "ignore_ids",
        "ignore_imdb_ids",
        "server_preroll",
        "changes_webhooks",
        "minimum_items",
        "cache_builders",
        "default_percent",
    ]
    + custom_sort_builders
    + lidarr.builders
    + ["library_all", "plex_id", "plex_rating_key"]
    + native_all_builders
    + tautulli.music_builders
    + summary_details
    + poster_details
    + radarr_details
    + sonarr_details
    + seerr_details
)
music_attributes = (
    [
        "smart_filter",
        "smart_label",
        "smart_url",
        "asset_directory",
        "non_item_remove_label",
        "item_label",
        "collection_filtering",
        "item_lock_background",
        "item_lock_poster",
        "item_lock_square_art",
        "item_lock_title",
        "item_assets",
        "item_refresh",
        "item_refresh_delay",
        "library_search",
        "library_all",
        "plex_id",
        "plex_rating_key",
        *native_all_builders,
        "filters",
    ]
    + details
    + summary_details
    + poster_details
    + background_details
    + logo_details
    + square_art_details
    + textfile.builders
    + lidarr.builders
    + lidarr_details
    + lastfm.builders
    + ytmusic.builders
    + spotify_chart.builders
    + apple_chart.builders
    + trackfile.builders
    + tautulli.music_builders
)


class CollectionBuilder:
    @staticmethod
    def _check_smart_fallback(library, method, collection_name):
        if getattr(library, "allow_smart_fallback", True) is False:
            # The collection runner logs NonExisting as a warning and marks the
            # definition Ignored. Exit before looking up or changing a collection.
            name = f" {collection_name}" if collection_name else ""
            raise NonExisting(f"{library.server.type_label} Warning: Skipping collection{name} in {library.name}: {method} requires an ordinary collection fallback and allow_smart_fallback is false")

    @staticmethod
    def _adapt_local_smart_filter(library, data, methods, collection_name=None):
        from modules.media_server import MediaServer

        server = getattr(library, "server", None)
        if not isinstance(server, MediaServer) or server.type_name not in ("silo", "jellyfin", "emby") or "smart_filter" not in methods:
            return
        if "run_definition" in methods:
            allowed = util.get_list(data[methods["run_definition"]], lower=True) or []
            if allowed and all(value in ("movie", "show") for value in allowed) and library.type.lower() not in allowed:
                raise NotScheduled("Skipped because run_definition library_type doesn't match")
        definition = data[methods["smart_filter"]]
        if server.type_name == "silo" and library.can_use_native_filter(definition):
            return
        CollectionBuilder._check_smart_fallback(library, "smart_filter", collection_name)
        try:
            library.validate_collection_search(definition)
        except Failed as error:
            raise BuilderValidationError(f"Collection Error: smart_filter is not supported by {server.display_name} with these conditions; use a builder-based collection. {error}") from error
        if "library_search" in methods:
            raise BuilderValidationError("Collection Error: Cannot combine smart_filter with library_search")
        data["library_search"] = {"local_collection_search": definition}
        methods["library_search"] = "library_search"
        if server.type_name in ("jellyfin", "emby") and "sync_mode" not in methods:
            data["sync_mode"] = "sync"
            methods["sync_mode"] = "sync_mode"
        if "collection_order" not in methods:
            if server.type_name == "silo":
                data["collection_order"] = "custom"
            else:
                sort_by = definition.get("sort_by", "title.asc")
                data["collection_order"] = sort_by if isinstance(sort_by, str) and sort_by in library.collection_order_options else "alpha"
            methods["collection_order"] = "collection_order"
        del data[methods.pop("smart_filter")]
        logger.info(f"{server.type_label}: Rebuilding smart_filter as an ordinary collection using local metadata")

    @staticmethod
    def _roll_up_local_search(builder_level, built):
        search = built[2] if isinstance(built, tuple) and len(built) > 2 else None
        definition = search.get("local_collection_search") if isinstance(search, dict) else None
        if builder_level == "show" and isinstance(search, dict) and isinstance(definition, dict) and definition.get("type") in ("episode", "episodes", "season", "seasons"):
            return (*built[:2], {**search, "parent_level": "show"})
        return built

    @staticmethod
    def _adapt_list_smart_label(library, data, methods, collection_name=None):
        from modules.media_server import MediaServer

        server = getattr(library, "server", None)
        if not isinstance(server, MediaServer) or server.type_name not in ("silo", "jellyfin", "emby") or "smart_label" not in methods:
            return
        CollectionBuilder._check_smart_fallback(library, "smart_label", collection_name)
        definition = data[methods["smart_label"]]
        if isinstance(definition, str):
            definition = {"sort_by": definition, "all": {"label": "<<smart_label>>"}}
        if not isinstance(definition, dict) or set(definition) - {"all", "sort_by", "limit"} or definition.get("all") != {"label": "<<smart_label>>"}:
            raise BuilderValidationError(f"{server.type_label} Error: smart_label is not supported with these conditions; use a builder-based collection instead")
        if not any(method in all_builders and method not in plex.builders for method in methods):
            raise BuilderValidationError(f"{server.type_label} Error: smart_label requires a list builder to create an ordinary collection without smart labels")
        for source, target in (("sort_by", "collection_order"), ("limit", "limit")):
            if source in definition and target not in methods:
                data[target] = definition[source]
                methods[target] = target
        del data[methods.pop("smart_label")]
        logger.info(f"{server.type_label}: Using an ordinary list-driven collection instead of smart labels")

    @staticmethod
    def _validate_smart_server(library, methods):
        from modules.media_server import Capability, MediaServer

        server = getattr(library, "server", None)
        if not isinstance(server, MediaServer):
            return
        for method in ("smart_filter", "smart_url", "smart_label"):
            if method not in methods:
                continue
            capability = Capability.PARSE_SMART_FILTER if method == "smart_label" else Capability.NATIVE_SMART_COLLECTIONS
            try:
                server.require(capability)
            except Failed as error:
                raise BuilderValidationError(f"Collection Error: {method} is not supported by {server.display_name}. Use a builder-based collection rebuilt on each Kometa run instead. {error}") from error

    @staticmethod
    def _playlist_libraries(config, data, methods):
        if "libraries" in methods:
            if not data[methods["libraries"]]:
                raise BuilderValidationError("Playlist Error: 'libraries' attribute is blank")
            return util.get_list(data[methods["libraries"]])
        libraries = [library.original_mapping_name for library in config.run_libraries]
        if not libraries:
            raise BuilderValidationError("Playlist Error: No libraries were processed this run to use as the playlist default")
        return libraries

    def _warn_smart_playlist_album_tracks(self):
        if self.music_playlist_smart and not getattr(self, "smart_playlist_album_warning", False):
            logger.warning("Playlist Warning: Smart Playlists do not support albums; the underlying tracks have been added instead")
            self.smart_playlist_album_warning = True

    @staticmethod
    def _rename_deprecated_builders(data, type_label):
        """Returns the definition with deprecated builder names renamed and the deprecated builder names it uses."""
        if not isinstance(data, dict):
            return data, []
        deprecated = [str(key).lower() for key in data if str(key).lower() in deprecated_builders]
        keys = {str(key).lower() for key in data}
        for name in deprecated:
            canonical = deprecated_builders[name]
            if canonical in keys:
                raise BuilderValidationError(f"{type_label} Error: {name} and {canonical} can't be used together; {name} is the deprecated name for {canonical}")
        if not any(name in renamed_builders for name in deprecated):
            return data, deprecated
        renamed = {}
        for key, value in data.items():
            new = renamed_builders.get(str(key).lower())
            if new is None:
                renamed[key] = value
            else:
                renamed[new] = value
        return renamed, deprecated

    def _warn_deprecated_builders(self, deprecated):
        warned = getattr(self.config, "deprecated_builder_warnings", None)
        path = getattr(self.metadata, "path", None)
        for name in deprecated:
            if isinstance(warned, set):
                if (path, name) in warned:
                    continue
                warned.add((path, name))
            where = f"{self.mapping_name} in {path}" if path else self.mapping_name
            logger.warning(f"{self.Type} Warning: {name} is deprecated; use {deprecated_builders[name]} instead. Found in {where}; later uses in the same file aren't reported.")

    def __init__(self, config, metadata, name, data, library=None, overlay=None, extra=None, music_playlist=False):
        self.config = config
        self.metadata = metadata
        self.mapping_name = name
        self.data = data
        cached_ids = self.data.pop("cached_tmdb_collection_ids", None) if isinstance(self.data, dict) else None
        self.cached_tmdb_collection_ids = {int(cid) for cid in cached_ids} if cached_ids else set()
        self.library = library
        self.libraries = []
        self.summaries = {}
        self.is_playlist = False
        self.music_playlist = music_playlist
        data, deprecated = self._rename_deprecated_builders(data, "Playlist" if library is None or music_playlist else "Overlay" if overlay else "Collection")
        self.data = data
        methods = {m.lower(): m for m in self.data}
        self.music_playlist_smart = self.music_playlist and any(method in methods for method in ["smart_filter", "smart_label", "smart_url"])
        self.smart_playlist_album_warning = False
        self.smart_url_builder = False
        if self.music_playlist_smart and sum(method in methods for method in ["smart_filter", "smart_label", "smart_url"]) > 1:
            raise BuilderValidationError("Playlist Error: Use only one of smart_filter, smart_label, or smart_url in a music playlist")
        self.playlist = library is None or music_playlist
        self.overlay = overlay
        if self.playlist:
            self.type = "playlist"
        elif self.overlay:
            self.type = "overlay"
        else:
            self.type = "collection"
        self.Type = self.type.capitalize()
        # Templates may supply explicit settings that take precedence over smart-filter defaults.
        defer_smart_filter = "template" in methods and "smart_filter" in methods and getattr(getattr(library, "server", None), "type_name", None) in ("jellyfin", "emby")
        if library is not None and not self.overlay and not defer_smart_filter:
            self._adapt_local_smart_filter(library, self.data, methods, self.mapping_name)
            self._adapt_list_smart_label(library, self.data, methods, self.mapping_name)
            self._validate_smart_server(library, methods)

        logger.separator(f"{self.mapping_name} {self.Type}{f' in {self.library.name}' if self.library else ''}")
        logger.info("")
        if extra:
            logger.info(extra)
            logger.info("")

        if f"{self.type}_name" in methods:
            logger.warning(f"Config Warning: Running {self.type}_name as name")
            self.data["name"] = self.data[methods[f"{self.type}_name"]]
            methods["name"] = "name"

        if "template" in methods:
            logger.separator("Building Definition From Templates", space=False, border=False)
            logger.debug("")
            named_templates = []
            if self.data[methods["template"]] is None:
                raise BuilderValidationError(f"{self.Type} Error: 'template' attribute is blank")
            for original_variables in util.get_list(self.data[methods["template"]], split=False):
                if not isinstance(original_variables, dict):
                    raise BuilderValidationError(f"{self.Type} Error: 'template' attribute is not a dictionary")
                elif "name" not in original_variables:
                    raise BuilderValidationError(f"{self.Type} Error: template sub-attribute 'name' is required")
                elif not original_variables["name"]:
                    raise BuilderValidationError(f"{self.Type} Error: template sub-attribute 'name' cannot be blank")
                named_templates.append(original_variables["name"])
            if not self.playlist and not self.overlay and "separator" in named_templates:
                from modules.silo import SiloMediaServer

                if isinstance(getattr(self.library, "server", None), SiloMediaServer):
                    raise NotScheduled("Skipped: Silo does not support collection separators because collections have no sort titles")
            logger.debug(f"Templates Called: {', '.join(named_templates)}")
            logger.debug("")
            new_variables = {}
            if "variables" in methods:
                logger.debug("")
                logger.debug("Validating Method: variables")
                if not isinstance(self.data[methods["variables"]], dict):
                    raise BuilderValidationError(f"{self.Type} Error: variables must be a dictionary (key: value pairs)")
                logger.trace(self.data[methods["variables"]])
                new_variables = self.data[methods["variables"]]
            name = self.data[methods["name"]] if "name" in methods else None
            new_attributes = self.metadata.apply_template(name, self.mapping_name, self.data, self.data[methods["template"]], new_variables)
            for attr in new_attributes:
                key = str(attr).lower()
                # An old builder name from a template is renamed too; as with any key, the definition's own value wins.
                target = renamed_builders.get(key, attr)
                if deprecated_builders.get(key, key) not in {deprecated_builders.get(name, name) for name in methods}:
                    if key in deprecated_builders and key not in deprecated:
                        deprecated.append(key)
                    self.data[target] = new_attributes[attr]
                    methods[str(target).lower()] = target
        self._warn_deprecated_builders(deprecated)

        self._inherit_silo_shelf(methods)

        if library is not None and not self.overlay:
            self._adapt_local_smart_filter(library, self.data, methods, self.mapping_name)
            self._adapt_list_smart_label(library, self.data, methods, self.mapping_name)
            self._validate_smart_server(library, methods)

        logger.separator(f"Validating {self.mapping_name} Attributes", space=False, border=False)

        self.builder_language = self.metadata.language
        if "language" in methods:
            logger.debug("")
            logger.debug("Validating Method: language")
            if not self.data[methods["language"]]:
                raise BuilderValidationError(f"{self.Type} Error: 'language' attribute is blank")
            logger.debug(f"Value: {self.data[methods['language']]}")
            if str(self.data[methods["language"]]).lower() not in self.config.GitHub.translation_keys:
                logger.warning(f"Config Error: Language: {str(self.data[methods['language']]).lower()} Not Found using {self.builder_language}. Options: {', '.join(self.config.GitHub.translation_keys)}")
            else:
                self.builder_language = str(self.data[methods["language"]]).lower()

        self.name = None
        if "name" in methods:
            logger.debug("")
            logger.debug("Validating Method: name")
            if not self.data[methods["name"]]:
                raise BuilderValidationError(f"{self.Type} Error: 'name' attribute is blank")
            logger.debug(f"Value: {self.data[methods['name']]}")
            self.name = str(self.data[methods["name"]])

        english = None
        translations = None

        self.limit = 0
        if "limit" in methods:
            logger.debug("")
            logger.debug("Validating Method: limit")
            if not self.data[methods["limit"]]:
                raise BuilderValidationError(f"{self.Type} Error: 'limit' attribute is blank")
            self.limit = util.parse(self.Type, "limit", self.data[methods["limit"]], datatype="int", minimum=1)

        self.hub_priority = None
        if "hub_priority" in methods:
            logger.debug("")
            logger.debug("Validating Method: hub_priority")
            logger.debug(f"Value: {self.data[methods['hub_priority']]}")
            if not self.data[methods["hub_priority"]] and self.data[methods["hub_priority"]] != 0:
                raise Failed(f"{self.Type} Error: hub_priority attribute is blank")
            self.hub_priority = util.parse(self.Type, "hub_priority", self.data[methods["hub_priority"]], datatype="int", minimum=1)

        def translated_key_name(key_name):
            if self.builder_language != "en":
                for key, value in english["key_names"].items():
                    if key_name == value:
                        return translations["key_names"].get(key, key_name)
            return key_name

        en_key = None
        trans_key = None
        if "key_name" in methods:
            english = self.config.GitHub.translation_yaml("en")
            translations = self.config.GitHub.translation_yaml(self.builder_language)
            logger.debug("")
            logger.debug("Validating Method: key_name")
            if not self.data[methods["key_name"]]:
                raise BuilderValidationError(f"{self.Type} Error: 'key_name' attribute is blank")
            en_key = str(self.data[methods["key_name"]])
            trans_key = translated_key_name(en_key)
            logger.debug(f"Value: {trans_key}")
        self.key_name = trans_key

        en_name = None
        en_summary = None
        trans_name = None
        trans_summary = None
        if "translation_key" in methods:
            if not english:
                english = self.config.GitHub.translation_yaml("en")
            if not translations:
                translations = self.config.GitHub.translation_yaml(self.builder_language)
            logger.debug("")
            logger.debug("Validating Method: translation_key")
            if not self.data[methods["translation_key"]]:
                raise BuilderValidationError(f"{self.Type} Error: 'translation_key' attribute is blank")
            logger.debug(f"Value: {self.data[methods['translation_key']]}")
            translation_key = str(self.data[methods["translation_key"]])
            if translation_key not in english["collections"]:
                raise BuilderValidationError(f"{self.Type} Error: translation_key '{translation_key}' is invalid")

            en_name = english["collections"][translation_key]["name"]
            en_summary = english["collections"][translation_key]["summary"]
            if translation_key in translations["collections"]:
                if "name" in translations["collections"][translation_key]:
                    trans_name = translations["collections"][translation_key]["name"]
                if "summary" in translations["collections"][translation_key]:
                    trans_summary = translations["collections"][translation_key]["summary"]
            if "translation_prefix" in methods and self.data[methods["translation_prefix"]]:
                logger.debug("")
                logger.debug("Validating Method: translation_prefix")
                logger.debug(f"Value: {self.data[methods['translation_prefix']]}")
                en_name = f"{self.data[methods['translation_prefix']]}{en_name}"
                trans_name = f"{self.data[methods['translation_prefix']]}{trans_name}"

        delete_names = util.parse(self.Type, "delete_collections_named", self.data, datatype="list", methods=methods) if "delete_collections_named" in methods else []
        if self.name or en_name or trans_name or any(isinstance(entry, dict) for entry in delete_names):
            if not english:
                english = self.config.GitHub.translation_yaml("en")
            if not translations:
                translations = self.config.GitHub.translation_yaml(self.builder_language)
            lib_type = self.library.type.lower() if self.library else "item"
            en_vars = {k: v[lib_type] for k, v in english["variables"].items() if lib_type in v and v[lib_type]}
            trans_vars = {k: v[lib_type] for k, v in translations["variables"].items() if lib_type in v and v[lib_type]}
            for k, v in en_vars.items():
                if k not in trans_vars:
                    trans_vars[k] = v

            def apply_vars(input_str, var_set, var_key, var_limit):
                input_str = str(input_str)
                if "<<library_type>>" in input_str:
                    input_str = input_str.replace("<<library_type>>", "<<library_translation>>")
                if "<<library_typeU>>" in input_str:
                    input_str = input_str.replace("<<library_typeU>>", "<<library_translationU>>")
                for ik, iv in var_set.items():
                    if f"<<{ik}>>" in input_str:
                        input_str = input_str.replace(f"<<{ik}>>", str(iv))
                    if f"<<{ik}U>>" in input_str:
                        input_str = input_str.replace(f"<<{ik}U>>", str(iv).capitalize())
                if var_key and "<<key_name>>" in input_str:
                    input_str = input_str.replace("<<key_name>>", str(var_key))
                if var_limit and "<<limit>>" in input_str:
                    input_str = input_str.replace("<<limit>>", str(var_limit))
                return input_str

            # Explicit entries reuse existing name translations for legacy keys, translation keys, or prefixes.
            # Plain strings remain exact names, including user-defined values.
            if "delete_collections_named" in methods:
                resolved_names = []
                for entry in delete_names:
                    if isinstance(entry, dict):
                        if set(entry) - {"key_name", "translation_key", "translation_prefix"} or not ({"key_name", "translation_key"} & set(entry)):
                            raise BuilderValidationError(f"{self.Type} Error: delete_collections_named entries require key_name or translation_key, with an optional translation_prefix")
                        for attribute in ["key_name", "translation_key"]:
                            if attribute in entry and (not isinstance(entry[attribute], str) or not entry[attribute].strip()):
                                raise BuilderValidationError(f"{self.Type} Error: delete_collections_named {attribute} must be a nonblank string")
                        if "translation_prefix" in entry and not isinstance(entry["translation_prefix"], str):
                            raise BuilderValidationError(f"{self.Type} Error: delete_collections_named translation_prefix must be a string")
                        legacy_translation = entry.get("translation_key", self.data.get(methods.get("translation_key")))
                        if not legacy_translation or legacy_translation not in english["collections"]:
                            raise BuilderValidationError(f"{self.Type} Error: delete_collections_named entries require a translation_key present in the English translations")
                        legacy_key = entry.get("key_name", en_key)
                        prefix = entry.get("translation_prefix", self.data.get(methods.get("translation_prefix")) or "")
                        for language, variables, key_name in [(english, en_vars, legacy_key), (translations, trans_vars, translated_key_name(legacy_key))]:
                            pattern = language["collections"].get(legacy_translation, {}).get("name")
                            if pattern:
                                resolved = apply_vars(f"{prefix}{pattern}", variables, key_name, self.limit)
                                if resolved not in resolved_names:
                                    resolved_names.append(resolved)
                    else:
                        resolved_names.append(entry)
                self.data[methods["delete_collections_named"]] = resolved_names

            if self.name:
                self.name = apply_vars(self.name, trans_vars, trans_key, self.limit)
            if en_name:
                en_name = apply_vars(en_name, en_vars, en_key, self.limit)
            if trans_name:
                trans_name = apply_vars(trans_name, trans_vars, trans_key, self.limit)
            if en_summary:
                en_summary = apply_vars(en_summary, en_vars, en_key, self.limit)
            if trans_summary:
                trans_summary = apply_vars(trans_summary, trans_vars, trans_key, self.limit)

            delete_cols = []
            if (self.name and self.name != en_name) or (not self.name and trans_name and en_name != trans_name):
                delete_cols.append(en_name)
            if self.name and self.name != trans_name and en_name != trans_name:
                delete_cols.append(trans_name)

            if delete_cols:
                if "delete_collections_named" not in methods:
                    self.data["delete_collections_named"] = delete_cols
                    methods["delete_collections_named"] = "delete_collections_named"
                elif not self.data[methods["delete_collections_named"]]:
                    self.data[methods["delete_collections_named"]] = delete_cols
                elif not isinstance(self.data[methods["delete_collections_named"]], list):
                    if self.data[methods["delete_collections_named"]] not in delete_cols:
                        delete_cols.append(self.data[methods["delete_collections_named"]])
                    self.data[methods["delete_collections_named"]] = delete_cols
                else:
                    self.data[methods["delete_collections_named"]].extend([d for d in delete_cols if d not in self.data[methods["delete_collections_named"]]])

            if not self.name:
                self.name = trans_name or en_name or self.mapping_name
            logger.info(f"Final Name: {self.name}")
            if en_summary or trans_summary:
                self.summaries["translation"] = trans_summary if trans_summary else en_summary

        if not self.name:
            self.name = self.mapping_name

        if self.library and not self.playlist and self.name not in self.library.collections:
            self.library.collections.append(self.name)

        if self.playlist:
            logger.debug("")
            logger.debug("Validating Method: libraries")
            if self.music_playlist:
                if not self.library.is_music:
                    raise BuilderValidationError("Playlist Error: music_playlists can only be used with a Music library")
                self.libraries.append(self.library)
            else:
                playlist_libraries = self._playlist_libraries(config, self.data, methods)
                logger.debug(f"Value: {', '.join(playlist_libraries)}")
                server_filtered = getattr(config, "server_filtered_libraries", ())
                for pl_library in playlist_libraries:
                    if str(pl_library) not in config.library_map and str(pl_library) not in server_filtered:
                        raise BuilderValidationError(f"Playlist Error: Library '{pl_library}' not defined. Libraries must be defined within `libraries` section of Configuration File to be usable with playlists")
                filtered = [str(name) for name in playlist_libraries if str(name) not in config.library_map and str(name) in server_filtered]
                if filtered:
                    raise NotScheduled(f"Skipped playlist because required libraries were excluded by server filters: {', '.join(filtered)}")
                self.libraries.extend(config.library_map[str(name)] for name in playlist_libraries)
            self.library = self.libraries[0]
            for playlist_library in self.libraries:
                self._validate_smart_server(playlist_library, methods)

        # An overlay never builds a collection (build_collection is always False below), so skip
        # looking one up: a missed title search falls back to listing every collection in the library.
        if self.overlay:
            self.obj = None
        else:
            try:
                self.obj = self.library.get_playlist(self.name) if self.playlist else self.library.get_collection(self.name, force_search=True)
            except Failed as error:
                if not self.playlist and getattr(getattr(self.library, "server", None), "type_name", None) in ("jellyfin", "emby") and not isinstance(error, util.CollectionNotFound):
                    raise BuilderValidationError(f"Collection Error: Could not determine whether '{self.name}' exists: {error}") from error
                self.obj = None

        self.only_run_on_create = False
        if "only_run_on_create" in methods and not self.playlist:
            logger.debug("")
            logger.debug("Validating Method: only_run_on_create")
            logger.debug(f"Value: {data[methods['only_run_on_create']]}")
            self.only_run_on_create = util.parse(self.Type, "only_run_on_create", self.data, datatype="bool", methods=methods, default=False)
        if self.obj is not None and self.only_run_on_create:
            raise NotScheduled("Skipped because only_run_on_create is True and the collection already exists")

        if "allowed_library_types" in methods and "run_definition" not in methods:
            logger.warning(f"{self.Type} Warning: allowed_library_types will run as run_definition")
            methods["run_definition"] = methods["allowed_library_types"]

        if "run_definition" in methods:
            logger.debug("")
            logger.debug("Validating Method: run_definition")
            if self.data[methods["run_definition"]] is None:
                raise NotScheduled("Skipped because run_definition has no value")
            logger.debug(f"Value: {self.data[methods['run_definition']]}")
            valid_options = ["true", "false"] + plex.library_types
            for library_type in util.get_list(self.data[methods["run_definition"]], lower=True):
                if library_type not in valid_options:
                    raise BuilderValidationError(f"{self.Type} Error: '{library_type}' is invalid. Options: true, false, {', '.join(plex.library_types)}")
                elif library_type == "false":
                    raise NotScheduled("Skipped because run_definition is false")
                elif library_type != "true" and self.library and library_type != self.library.Plex.type:
                    raise NotScheduled(f"Skipped because run_definition library_type: {library_type} doesn't match")

        if self.playlist:
            self.builder_level = "item"
        elif self.library.is_show:
            self.builder_level = "show"
        elif self.library.is_music:
            self.builder_level = "artist"
        else:
            self.builder_level = "movie"
        level = None
        for level_attr in ["builder_level", "collection_level", "overlay_level"]:
            if level_attr in methods:
                level = self.data[methods[level_attr]]
                if level_attr != "builder_level":
                    logger.warning(f"Collection Warning: {level_attr} attribute will run as builder_level")
                break

        if level and not self.library.is_movie:
            logger.debug("")
            logger.debug("Validating Method: builder_level")
            if level is None:
                logger.error(f"{self.Type} Error: builder_level attribute is blank")
            else:
                logger.debug(f"Value: {level}")
                level = level.lower()
                if (self.library.is_show and level in plex.builder_level_show_options) or (self.library.is_music and level in plex.builder_level_music_options):
                    self.builder_level = level
                elif self.library.is_music and level == "artist":
                    self.builder_level = level
                elif (self.library.is_show and level != "show") or (self.library.is_music and level != "artist"):
                    if self.library.is_show:
                        options = "\n    season (Collection at the Season Level)\n    episode (Collection at the Episode Level)"
                    else:
                        options = "\n    album (Collection at the Album Level)\n    track (Collection at the Track Level)"
                    raise BuilderValidationError(f"{self.Type} Error: builder_level '{self.data[methods['builder_level']]}' is invalid. Options: {options}")
        elif self._is_music_only_builder():
            self.builder_level = _default_music_level(methods, self.data)
        if self.music_playlist_smart and self.library.is_music and self.builder_level == "album":
            self._warn_smart_playlist_album_tracks()
        self.parts_collection = self.builder_level in plex.builder_level_options

        self.posters = {}
        self.backgrounds = {}
        self.logos = {}
        self.square_arts = {}
        for attribute in ("kometa_poster", "pmm_poster"):
            if attribute in methods:
                logger.error(f"{self.Type} Error: {attribute} is not supported and will be ignored. Use file_poster, url_poster, or an asset directory instead.")

        if self.overlay:
            if "overlay" in methods:
                overlay_data = data[methods["overlay"]]
            else:
                overlay_data = str(self.mapping_name)
                logger.warning(f"{self.Type} Warning: No overlay attribute using mapping name {self.mapping_name} as the overlay name")
            suppress = []
            if "suppress_overlays" in methods:
                logger.debug("")
                logger.debug("Validating Method: suppress_overlays")
                logger.debug(f"Value: {data[methods['suppress_overlays']]}")
                if data[methods["suppress_overlays"]]:
                    suppress = util.get_list(data[methods["suppress_overlays"]])
                else:
                    logger.error("Overlay Error: suppress_overlays attribute is blank")
            self.overlay = Overlay(config, library, metadata, str(self.mapping_name), overlay_data, suppress, self.builder_level)

        self.sync_to_users = None
        self.exclude_users = None
        self.valid_users = []
        if self.playlist:
            if self.music_playlist_smart:
                self.sync_to_users = None
                self.exclude_users = None
            else:
                if "sync_to_users" in methods or "sync_to_user" in methods:
                    s_attr = f"sync_to_user{'s' if 'sync_to_users' in methods else ''}"
                    logger.debug("")
                    logger.debug(f"Validating Method: {s_attr}")
                    logger.debug(f"Value: {self.data[methods[s_attr]]}")
                    self.sync_to_users = self.data[methods[s_attr]]
                else:
                    self.sync_to_users = config.general["playlist_sync_to_users"]
                    logger.info(f"Playlist Warning: sync_to_users attribute not found defaulting to playlist_sync_to_users: {self.sync_to_users}")

                if "exclude_users" in methods or "exclude_user" in methods:
                    s_attr = f"exclude_user{'s' if 'exclude_users' in methods else ''}"
                    logger.debug("")
                    logger.debug(f"Validating Method: {s_attr}")
                    logger.debug(f"Value: {self.data[methods[s_attr]]}")
                    self.exclude_users = self.data[methods[s_attr]]
                elif config.general["playlist_exclude_users"]:
                    self.exclude_users = config.general["playlist_exclude_users"]
                    logger.info(f"Playlist Warning: exclude_users attribute not found defaulting to playlist_exclude_users: {self.exclude_users}")

                self._resolve_playlist_users()

            if "delete_playlist" in methods:
                logger.debug("")
                logger.debug("Validating Method: delete_playlist")
                logger.debug(f"Value: {data[methods['delete_playlist']]}")
                if util.parse(self.Type, "delete_playlist", self.data, datatype="bool", methods=methods, default=False):
                    for getter in [self.library.get_playlist, self.library.get_playlist_from_users]:
                        try:
                            self.obj = getter(self.name)
                            break
                        except Failed as e:
                            logger.error(e)
                    raise Deleted(self.delete())
        else:
            self.libraries.append(self.library)

        file_items, _ = util.resolve_asset_directories(metadata.asset_directory, self.library.type)
        self.asset_directory = file_items or self.library.asset_directory
        self._resolve_collection_asset_directory(metadata, methods)

        self.language = self.library.Plex.language
        self.details = {
            "show_filtered": self.library.show_filtered,
            "show_unfiltered": self.library.show_unfiltered,
            "show_options": self.library.show_options,
            "show_missing": self.library.show_missing,
            "save_report": self.library.save_report,
            "missing_only_released": self.library.missing_only_released,
            "only_filter_missing": False if self.overlay else self.library.only_filter_missing,
            "asset_folders": self.library.asset_folders,
            "create_asset_folders": self.library.create_asset_folders,
            "delete_below_minimum": self.library.delete_below_minimum,
            "delete_not_scheduled": self.library.delete_not_scheduled,
            "changes_webhooks": self.library.changes_webhooks,
            "cache_builders": 0,
        }
        if self.library.mass_collection_mode:
            self.details["collection_mode"] = self.library.mass_collection_mode
        self.item_details = {}
        self.radarr_details = {}
        self.sonarr_details = {}
        self.lidarr_details = {}
        self.seerr_details = {"add_missing": False, "add_existing": False, "instance": "standard", "overrides": {}}
        self.missing_movies = []
        self.missing_shows = []
        self.missing_artists = []
        self.missing_albums = []
        self.missing_tracks = []
        self.missing_parts = []
        self.added_to_radarr = []
        self.added_to_sonarr = []
        self.builders = []
        self.spotify_chart_order = {}
        self.filters = []
        self.value_filters = []
        self.has_tmdb_filters = False
        self.has_imdb_filters = False
        self.found_items = []
        self.found_item_keys = set()
        self.filtered_items = []
        self.filtered_keys = {}
        self.run_again_movies = []
        self.run_again_shows = []
        self.notification_additions = []
        self.notification_removals = []
        self.items = []
        # The existing Plex collection, until this run changes its items or their order. PlexAPI keeps the items that were read through it.
        self.unchanged_obj = None
        self._remove_item_map = {}
        self.schedule = ""
        self.beginning_count = 0
        self.default_percent = 50
        self.minimum = self.library.minimum_items
        self.tmdb_region = None
        self.ignore_ids = [i for i in self.library.ignore_ids]
        self.ignore_imdb_ids = [i for i in self.library.ignore_imdb_ids]
        self.server_preroll = None
        self.current_time = datetime.now()
        self.current_year = self.current_time.year
        self.url_theme = None
        self.file_theme = None
        self.sync_to_mdb_list = None
        self.mdb_list_arr_ids = None
        self.mdb_list_arr_removal_types = set()
        self.sync_to_flicklist_list = None
        self.sync_missing_to_flicklist_list = False
        self.sync_to_wetrakr_list = None
        self.sync_missing_to_wetrakr_list = False
        self.list_export = None
        self.collection_poster = None
        self.collection_square_art = None
        self.collection_background = None
        self.collection_logo = None
        self.exists = False
        self.created = False
        self.deleted = False

        if self.playlist:
            server_check = None
            for pl_library in self.libraries:
                if server_check:
                    if pl_library.PlexServer.machineIdentifier != server_check:
                        raise Failed("Playlist Error: All defined libraries must be on the same server")
                else:
                    server_check = pl_library.PlexServer.machineIdentifier

        self.ignore_blank_results = False
        if "ignore_blank_results" in methods and not self.playlist:
            logger.debug("")
            logger.debug("Validating Method: ignore_blank_results")
            logger.debug(f"Value: {data[methods['ignore_blank_results']]}")
            self.ignore_blank_results = util.parse(self.Type, "ignore_blank_results", self.data, datatype="bool", methods=methods, default=False)

        self.smart_filter_details = ""
        self.smart_label_url = None
        self.smart_label = {"sort_by": "random", "all": {"label": [self.name]}}
        self.smart_label_collection = False
        if "smart_label" in methods and not self.playlist and not self.overlay and not self.library.is_music:
            logger.debug("")
            logger.debug("Validating Method: smart_label")
            self.smart_label_collection = True
            if not self.data[methods["smart_label"]]:
                logger.warning(f"{self.Type} Error: smart_label attribute is blank defaulting to random")
            else:
                logger.debug(f"Value: {self.data[methods['smart_label']]}")
                if isinstance(self.data[methods["smart_label"]], dict):
                    _data, replaced = util.replace_label(self.name, self.data[methods["smart_label"]])
                    if not replaced:
                        raise BuilderValidationError("Config Error: <<smart_label>> not found in the smart_label attribute data")
                    self.smart_label = _data
                elif (self.library.is_movie and str(self.data[methods["smart_label"]]).lower() in plex.movie_sorts) or (self.library.is_show and str(self.data[methods["smart_label"]]).lower() in plex.show_sorts):
                    self.smart_label["sort_by"] = str(self.data[methods["smart_label"]]).lower()
                else:
                    logger.warning(f"{self.Type} Error: smart_label attribute '{self.data[methods['smart_label']]}' is invalid, defaulting to random")
        if self.smart_label_collection and self.library.smart_label_check(self.name):
            try:
                _, self.smart_filter_details, self.smart_label_url = self.build_filter("smart_label", self.smart_label, default_sort="random")
            except FilterFailed as e:
                if self.ignore_blank_results:
                    raise
                else:
                    raise Failed(str(e))

        if "delete_not_scheduled" in methods and not self.overlay:
            logger.debug("")
            logger.debug("Validating Method: delete_not_scheduled")
            logger.debug(f"Value: {data[methods['delete_not_scheduled']]}")
            self.details["delete_not_scheduled"] = util.parse(self.Type, "delete_not_scheduled", self.data, datatype="bool", methods=methods, default=False)

        if "schedule" in methods and not self.config.requested_collections and not self.overlay:
            logger.debug("")
            logger.debug("Validating Method: schedule")
            if not self.data[methods["schedule"]]:
                raise Failed(f"{self.Type} Error: schedule attribute is blank")
            else:
                logger.debug(f"Value: {self.data[methods['schedule']]}")
                err = None
                try:
                    util.schedule_check("schedule", self.data[methods["schedule"]], self.current_time, self.config.run_hour, object_exists=self.obj is not None)
                except NotScheduledRange as e:
                    err = e
                except NotScheduled as e:
                    if not self.config.ignore_schedules:
                        err = e
                if err:
                    suffix = self._delete_not_scheduled() if self.details["delete_not_scheduled"] else ""
                    raise NotScheduled(f"{err}\n\n{self.Type} {self.name} not scheduled to run{suffix}")

        if "delete_collections_named" in methods and not self.overlay and not self.playlist:
            logger.debug("")
            logger.debug("Validating Method: delete_collections_named")
            logger.debug(f"Value: {data[methods['delete_collections_named']]}")
            self._delete_collections_named(util.parse(self.Type, "delete_collections_named", self.data, datatype="strlist", methods=methods))

        self.collectionless = "plex_collectionless" in methods and not self.playlist and not self.overlay

        self.validate_builders = True
        if "validate_builders" in methods and not self.overlay:
            logger.debug("")
            logger.debug("Validating Method: validate_builders")
            logger.debug(f"Value: {data[methods['validate_builders']]}")
            self.validate_builders = util.parse(self.Type, "validate_builders", self.data, datatype="bool", methods=methods, default=True)

        self.run_again = False
        if "run_again" in methods and not self.overlay:
            logger.debug("")
            logger.debug("Validating Method: run_again")
            logger.debug(f"Value: {data[methods['run_again']]}")
            self.run_again = util.parse(self.Type, "run_again", self.data, datatype="bool", methods=methods, default=False)

        self.build_collection = False if self.overlay else True
        if "build_collection" in methods and not self.playlist and not self.overlay:
            logger.debug("")
            logger.debug("Validating Method: build_collection")
            logger.debug(f"Value: {data[methods['build_collection']]}")
            self.build_collection = util.parse(self.Type, "build_collection", self.data, datatype="bool", methods=methods, default=True)

        self.blank_collection = False
        if "blank_collection" in methods and not self.playlist and not self.overlay:
            logger.debug("")
            logger.debug("Validating Method: blank_collection")
            logger.debug(f"Value: {data[methods['blank_collection']]}")
            self.blank_collection = util.parse(self.Type, "blank_collection", self.data, datatype="bool", methods=methods, default=False)

        self.sync = self.library.sync_mode == "sync" and self.type != "overlay"
        if "sync_mode" in methods and not self.overlay:
            logger.debug("")
            logger.debug("Validating Method: sync_mode")
            if not self.data[methods["sync_mode"]]:
                logger.warning(f"Collection Warning: sync_mode attribute is blank using general: {self.library.sync_mode}")
            else:
                logger.debug(f"Value: {self.data[methods['sync_mode']]}")
                if self.data[methods["sync_mode"]].lower() not in ["append", "sync"]:
                    logger.warning(f"Collection Warning: {self.data[methods['sync_mode']]} sync_mode invalid using general: {self.library.sync_mode}")
                else:
                    self.sync = self.data[methods["sync_mode"]].lower() == "sync"

        self.tmdb_person_offset = 0
        if "tmdb_person_offset" in methods:
            logger.debug("")
            logger.debug("Validating Method: tmdb_person_offset")
            logger.debug(f"Value: {data[methods['tmdb_person_offset']]}")
            self.tmdb_person_offset = util.parse(self.Type, "tmdb_person_offset", self.data, datatype="int", methods=methods, default=0, minimum=0)

        self.tmdb_birthday = None
        if "tmdb_birthday" in methods:
            logger.debug("")
            logger.debug("Validating Method: tmdb_birthday")
            logger.debug(f"Value: {data[methods['tmdb_birthday']]}")
            if not self.data[methods["tmdb_birthday"]]:
                raise BuilderValidationError(f"{self.Type} Error: 'tmdb_birthday' attribute is blank")
            parsed_birthday = util.parse(self.Type, "tmdb_birthday", self.data, datatype="dict", methods=methods)
            parsed_methods = {m.lower(): m for m in parsed_birthday}
            self.tmdb_birthday = {
                "before": util.parse(self.Type, "before", parsed_birthday, datatype="int", methods=parsed_methods, minimum=0, default=0),
                "after": util.parse(self.Type, "after", parsed_birthday, datatype="int", methods=parsed_methods, minimum=0, default=0),
                "this_month": util.parse(self.Type, "this_month", parsed_birthday, datatype="bool", methods=parsed_methods, default=False),
            }

        self.tmdb_deathday = None
        if "tmdb_deathday" in methods:
            logger.debug("")
            logger.debug("Validating Method: tmdb_deathday")
            logger.debug(f"Value: {data[methods['tmdb_deathday']]}")
            if not self.data[methods["tmdb_deathday"]]:
                raise BuilderValidationError(f"{self.Type} Error: 'tmdb_deathday' attribute is blank")
            parsed_deathday = util.parse(self.Type, "tmdb_deathday", self.data, datatype="dict", methods=methods)
            parsed_methods = {m.lower(): m for m in parsed_deathday}
            self.tmdb_deathday = {
                "before": util.parse(self.Type, "before", parsed_deathday, datatype="int", methods=parsed_methods, minimum=0, default=0),
                "after": util.parse(self.Type, "after", parsed_deathday, datatype="int", methods=parsed_methods, minimum=0, default=0),
                "this_month": util.parse(self.Type, "this_month", parsed_deathday, datatype="bool", methods=parsed_methods, default=False),
            }

        first_person = None
        self.tmdb_person_birthday = None
        self.tmdb_person_deathday = None
        if "tmdb_person" in methods:
            logger.debug("")
            logger.debug("Validating Method: tmdb_person")
            if not self.data[methods["tmdb_person"]]:
                raise BuilderValidationError(f"{self.Type} Error: 'tmdb_person' attribute is blank")
            else:
                logger.debug(f"Value: {self.data[methods['tmdb_person']]}")
                valid_names = []
                for tmdb_person in util.get_list(self.data[methods["tmdb_person"]]):
                    try:
                        if not first_person:
                            first_person = tmdb_person
                        # Added logic to allow names like "50 Cent" to be passed as a string rather than it passing "50" as the ID to use.
                        if tmdb_person.isdigit():
                            person = self.config.TMDb.get_person(int(tmdb_person))
                        else:
                            results = self.config.TMDb.search_people(tmdb_person)
                            if not results:
                                raise Failed(f"TMDb Error: No results for '{tmdb_person}'")
                            result_index = len(results) - 1 if self.tmdb_person_offset >= len(results) else self.tmdb_person_offset
                            person = results[result_index]
                        valid_names.append(person.name)
                        if person.biography:
                            self.summaries["tmdb_person"] = person.biography
                        if person.profile_url:
                            self.posters["tmdb_person"] = person.profile_url
                        if person.birthday and not self.tmdb_person_birthday:
                            self.tmdb_person_birthday = person.birthday
                        if person.deathday and not self.tmdb_person_deathday:
                            self.tmdb_person_deathday = person.deathday
                    except Failed as e:
                        if str(e).startswith("TMDb Error"):
                            logger.error(e)
                        else:
                            try:
                                results = self.config.TMDb.search_people(tmdb_person)
                                if results:
                                    result_index = len(results) - 1 if self.tmdb_person_offset >= len(results) else self.tmdb_person_offset
                                    valid_names.append(tmdb_person)
                                    if results[result_index].biography:
                                        self.summaries["tmdb_person"] = results[result_index].biography
                                    if results[result_index].profile_url:
                                        self.posters["tmdb_person"] = results[result_index].profile_url
                                    if results[result_index].birthday and not self.tmdb_person_birthday:
                                        self.tmdb_person_birthday = results[result_index].birthday
                                    if results[result_index].deathday and not self.tmdb_person_deathday:
                                        self.tmdb_person_deathday = results[result_index].deathday
                            except Failed as ee:
                                logger.error(ee)
                if len(valid_names) > 0:
                    self.details["tmdb_person"] = valid_names
                else:
                    tmdb_people = util.get_list(self.data[methods["tmdb_person"]])
                    tmdb_people_text = ", ".join(tmdb_people)
                    raise BuilderValidationError(f"{self.Type} Error: Could not find person '{tmdb_people_text}' in TMDb")

        for attr in ["tmdb_birthday", "tmdb_deathday"]:
            tmdb_day = getattr(self, attr)
            tmdb_person_day = getattr(self, attr.replace("_", "_person_"))
            if tmdb_day:
                if "tmdb_person" not in methods:
                    raise NotScheduled(f"Skipped because tmdb_person is required when using {attr}")
                if not tmdb_person_day:
                    raise NotScheduled(f"Skipped because No {attr[5:]} was found for {first_person}")
                now = datetime(self.current_time.year, self.current_time.month, self.current_time.day)

                try:
                    delta = datetime(now.year, tmdb_person_day.month, tmdb_person_day.day)
                except ValueError:
                    delta = datetime(now.year, tmdb_person_day.month, 28)

                before_delta = delta
                after_delta = delta
                if delta < now:
                    try:
                        before_delta = datetime(now.year + 1, tmdb_person_day.month, tmdb_person_day.day)
                    except ValueError:
                        before_delta = datetime(now.year + 1, tmdb_person_day.month, 28)
                elif delta > now:
                    try:
                        after_delta = datetime(now.year - 1, tmdb_person_day.month, tmdb_person_day.day)
                    except ValueError:
                        after_delta = datetime(now.year - 1, tmdb_person_day.month, 28)
                days_after = (now - after_delta).days
                days_before = (before_delta - now).days
                msg = ""
                if tmdb_day["this_month"]:
                    if now.month != tmdb_person_day.month:
                        msg = f"Skipped because {attr[5:]} Month: {tmdb_person_day.month} is not {now.month}"
                elif days_before > tmdb_day["before"] and days_after > tmdb_day["after"]:
                    msg = f"Skipped because days until {tmdb_person_day.month}/{tmdb_person_day.day}: {days_before} > {tmdb_day['before']} and days after {tmdb_person_day.month}/{tmdb_person_day.day}: {days_after} > {tmdb_day['after']}"
                if msg:
                    suffix = self._delete_not_scheduled() if self.details["delete_not_scheduled"] else ""
                    raise NotScheduled(f"{msg}{suffix}")

        self.smart_url = None
        self.smart_type_key = None
        self.smart_filter_result_type = None
        if "smart_url" in methods and (not self.playlist or self.music_playlist) and not self.overlay:
            logger.debug("")
            logger.debug("Validating Method: smart_url")
            if not self.data[methods["smart_url"]]:
                raise BuilderValidationError(f"{self.Type} Error: 'smart_url' attribute is blank")
            else:
                logger.debug(f"Value: {self.data[methods['smart_url']]}")
                try:
                    self.smart_url, self.smart_type_key = self.library.get_smart_filter_from_uri(self.data[methods["smart_url"]])
                    self.smart_url_builder = True
                    if self.music_playlist_smart and self.smart_type_key == plex.sort_types["album"][1]:
                        self._warn_smart_playlist_album_tracks()
                except ValueError:
                    raise BuilderValidationError(f"{self.Type} Error: 'smart_url' attribute is incorrectly formatted")

        if "smart_filter" in methods and (not self.playlist or self.music_playlist) and not self.overlay:
            try:
                self.smart_type_key, self.smart_filter_details, self.smart_url = self.build_filter("smart_filter", self.data[methods["smart_filter"]], display=True, default_sort="random")
            except FilterFailed as e:
                if self.ignore_blank_results:
                    raise
                else:
                    raise Failed(str(e))

        if "smart_label" in methods and self.music_playlist:
            self.smart_label = {"sort_by": "random", "all": {"label": [self.name]}}
            label_data = self.data[methods["smart_label"]]
            if isinstance(label_data, dict):
                self.smart_label = label_data
                if "label" in self.smart_label:
                    _data, replaced = util.replace_label(self.name, self.smart_label)
                    if not replaced:
                        raise BuilderValidationError("Playlist Error: <<smart_label>> not found in the smart_label attribute data")
                    self.smart_label = _data
            elif isinstance(label_data, str) and label_data.lower() in plex.sort_types["track"][2]:
                self.smart_label["sort_by"] = label_data.lower()
            elif label_data:
                logger.warning(f"Playlist Warning: smart_label '{label_data}' is invalid, defaulting to random sort and the playlist name label")
            self.smart_type_key, self.smart_filter_details, self.smart_url = self.build_filter("smart_label", self.smart_label, display=True, default_sort="random")

        if self.collectionless:
            for x in ["smart_label", "smart_filter", "smart_url"]:
                if x in methods:
                    self.collectionless = False
                    logger.info("")
                    logger.warning(f"{self.Type} Error: {x} is not compatible with plex_collectionless removing plex_collectionless")

        if self.run_again and self.smart_url:
            self.run_again = False
            logger.info("")
            logger.warning(f"{self.Type} Error: 'smart_filter' is not compatible with 'run_again', ignoring run_again")

        if self.smart_url and self.smart_label_collection:
            raise BuilderValidationError(f"{self.Type} Error: 'smart_filter' is not compatible with 'smart_label'")

        if self.parts_collection and self.smart_url_builder:
            raise BuilderValidationError(f"{self.Type} Error: 'smart_url' is not compatible with builder_level '{self.builder_level}'")

        self.smart = bool(self.smart_url) or self.smart_label_collection
        if self.music_playlist_smart:
            self.minimum = 0
            self.build_collection = True

        test_sort = None
        if "collection_order" in methods and not self.playlist and self.build_collection:
            if self.data[methods["collection_order"]] is None:
                raise BuilderValidationError(f"{self.Type} Warning: 'collection_order' attribute is blank")
            else:
                test_sort = self.data[methods["collection_order"]]
        elif "collection_order" not in methods and not self.playlist and not self.blank_collection and self.build_collection and self.library.default_collection_order and not self.smart:
            test_sort = self.library.default_collection_order
            logger.info("")
            logger.warning(f"{self.Type} Warning: collection_order not found using library default_collection_order: {test_sort}")
        self.custom_sort = "custom" if self.playlist else None
        if test_sort:
            if self.smart:
                raise BuilderValidationError(f"{self.Type} Error: 'collection_order' does not work with Smart Collections")
            logger.debug("")
            logger.debug("Validating Method: collection_order")
            logger.debug(f"Value: {test_sort}")
            if test_sort in plex.collection_order_options + ["custom.asc", "custom.desc"]:
                self.details["collection_order"] = test_sort.split(".")[0]
                if test_sort.startswith("custom") and self.build_collection:
                    self.custom_sort = test_sort
            else:
                sort_type = self.builder_level
                if sort_type == "item":
                    if self.library.is_show:
                        sort_type = "show"
                    elif self.library.is_music:
                        sort_type = "artist"
                    else:
                        sort_type = "movie"
                _, _, sorts = plex.sort_types[sort_type]
                if not isinstance(test_sort, list):
                    test_sort = [test_sort]
                self.custom_sort = []
                for ts in test_sort:
                    if ts not in sorts:
                        raise BuilderValidationError(f"{self.Type} Error: collection_order '{ts}' is invalid. Options: {', '.join(sorts)}")
                    self.custom_sort.append(ts)
            if test_sort not in plex.collection_order_options + ["custom.asc", "custom.desc"] and not self.custom_sort:
                ex_str = f"{self.Type} Error: {test_sort} collection_order invalid\n"
                ex_str += "    release (Order Collection by release dates)\n"
                ex_str += "    alpha (Order Collection Alphabetically)\n"
                ex_str += "    custom.asc/custom.desc (Custom Order Collection)\n"
                ex_str += "    Other sorting options can be found at https://github.com/Kometa-Team/Kometa/wiki/Smart-Builders#sort-options"

                raise Failed(ex_str)

        if self.smart:
            self.custom_sort = None

        for method_key, method_data in self.data.items():
            if method_key.lower() in ignored_details:
                continue
            logger.debug("")
            method_name, method_mod, method_final = self.library.split(method_key)
            if method_name in ignored_details:
                continue
            logger.debug(f"Validating Method: {method_key}")
            logger.debug(f"Value: {method_data}")
            try:
                if self.music_playlist_smart and method_name in ["smart_filter", "smart_label", "smart_url"]:
                    continue
                if method_data is None and method_name in all_builders + plex.searches and method_final not in none_builders:
                    raise BuilderValidationError(f"{self.Type} Error: '{method_final}' attribute is blank")
                elif method_data is None and method_final not in none_details:
                    logger.warning(f"Collection Warning: '{method_final}' attribute is blank")
                elif self.playlist and method_name not in playlist_attributes:
                    raise BuilderValidationError(f"{self.Type} Error: '{method_final}' attribute not compatible with playlists")
                elif self.playlist and not self.music_playlist and method_name in ["smart_filter", "smart_label", "smart_url"]:
                    raise BuilderValidationError(f"{self.Type} Error: '{method_final}' is only supported for music_playlists")
                elif self.music_playlist_smart and method_name in all_builders:
                    raise BuilderValidationError(f"Playlist Error: A music smart playlist cannot combine {method_final} with its smart filter")
                elif self.music_playlist_smart and method_name in ["build_collection", "minimum_items", "delete_below_minimum", "ignore_blank_results", "collection_order"]:
                    raise BuilderValidationError(f"Playlist Error: '{method_final}' is not supported for smart playlists")
                elif not self.config.FlickList and "flicklist" in method_name:
                    raise ServiceError(f"{self.Type} Error: '{method_final}' requires FlickList to be configured")
                elif self.config.Listrr is None and "listrr" in method_name:
                    raise ServiceError(f"{self.Type} Error: '{method_final}' requires Listrr to be configured")
                elif not self.config.WeTrakr and "wetrakr" in method_name:
                    raise ServiceError(f"{self.Type} Error: '{method_final}' requires WeTrakr to be configured")
                elif not self.library.Seerr and "seerr" in method_name:
                    raise ServiceError(f"{self.Type} Error: '{method_final}' requires Seerr to be configured")
                elif not self.library.Radarr and "radarr" in method_name:
                    raise ServiceError(f"{self.Type} Error: '{method_final}' requires Radarr to be configured")
                elif not self.library.Sonarr and "sonarr" in method_name:
                    raise ServiceError(f"{self.Type} Error: '{method_final}' requires Sonarr to be configured")
                elif not self.library.Lidarr and "lidarr" in method_name:
                    raise ServiceError(f"{self.Type} Error: '{method_final}' requires Lidarr to be configured")
                elif not self.config.LastFM and method_name in lastfm.builders:
                    raise ServiceError(f"{self.Type} Error: '{method_final}' requires Last.fm to be configured")
                elif not self.config.YouTubeMusic and method_name in ytmusic.builders:
                    raise ServiceError(f"{self.Type} Error: '{method_final}' requires YouTube Music to be configured")
                elif method_name in tautulli.builders and not tautulli.supports_library(self.library):
                    raise ServiceError(f"{self.Type} Error: '{method_final}' only supports Plex libraries; it cannot be used with {self.library.server.display_name}")
                elif not self.library.Tautulli and "tautulli" in method_name:
                    raise ServiceError(f"{self.Type} Error: '{method_final}' requires Tautulli to be configured")
                elif "tracearr" in method_name and not any(pl_library.Tracearr for pl_library in self.libraries):
                    raise ServiceError(f"{self.Type} Error: '{method_final}' requires Tracearr to be configured")
                elif not self.config.MyAnimeList and "mal" in method_name:
                    raise ServiceError(f"{self.Type} Error: '{method_final}'requires MyAnimeList to be configured")
                elif self.library.is_movie and method_name in show_only_builders:
                    raise BuilderValidationError(f"{self.Type} Error: '{method_final}' attribute only allowed for Show libraries")
                elif not self.playlist and self.library.is_movie and method_name == "tracearr_binged":
                    raise BuilderValidationError(f"{self.Type} Error: '{method_final}' attribute only allowed for Show libraries or playlists")
                elif not self.playlist and method_name == "tracearr_in_progress":
                    raise BuilderValidationError(f"{self.Type} Error: '{method_final}' attribute only allowed for playlists")
                elif self.library.is_show and method_name in movie_only_builders:
                    raise BuilderValidationError(f"{self.Type} Error: '{method_final}' attribute only allowed for Movie libraries")
                elif self.library.is_show and method_name in plex.movie_only_searches:
                    raise BuilderValidationError(f"{self.Type} Error: '{method_final}' plex search only allowed for Movie libraries")
                elif self.library.is_movie and method_name in plex.show_only_searches:
                    raise BuilderValidationError(f"{self.Type} Error: '{method_final}' plex search only allowed for Show libraries")
                elif self.library.is_music and method_name not in music_attributes:
                    raise BuilderValidationError(f"{self.Type} Error: '{method_final}' attribute not allowed for Music libraries")
                elif self.library.is_music and method_name in album_details and self.builder_level != "album":
                    raise BuilderValidationError(f"{self.Type} Error: '{method_final}' attribute only allowed for Album collections")
                elif not self.library.is_music and method_name in music_only_builders:
                    raise BuilderValidationError(f"{self.Type} Error: '{method_final}' attribute only allowed for Music libraries")
                elif not self.playlist and self.builder_level != "episode" and method_name in episode_parts_only:
                    raise BuilderValidationError(f"{self.Type} Error: '{method_final}' attribute only allowed with collection level 'episode'")
                elif self.parts_collection and method_name not in parts_collection_valid:
                    raise BuilderValidationError(f"{self.Type} Error: '{method_final}' attribute not allowed with collection level '{self.builder_level.capitalize()}'")
                elif self.smart and method_name in smart_invalid:
                    raise BuilderValidationError(f"{self.Type} Error: '{method_final}' attribute only allowed with non-smart collections")
                elif not self.smart and method_name in smart_only:
                    raise BuilderValidationError(f"{self.Type} Error: '{method_final}' attribute only allowed with smart collections")
                elif self.collectionless and method_name not in collectionless_details:
                    raise BuilderValidationError(f"{self.Type} Error: '{method_final}' attribute not allowed for 'collectionless' collection")
                elif self.smart_url_builder and method_name in all_builders + smart_url_invalid:
                    raise BuilderValidationError(f"{self.Type} Error: '{method_final}' builder not allowed when using 'smart_filter'")
                elif not self.overlay and method_name in overlay_only:
                    raise BuilderValidationError(f"{self.Type} Error: '{method_final}' attribute only allowed in an Overlay File")
                elif self.overlay and method_name not in overlay_attributes:
                    raise BuilderValidationError(f"{self.Type} Error: '{method_final}' attribute not allowed in an Overlay File")
                elif method_name in summary_details:
                    self._summary(method_name, method_data)
                elif method_name in poster_details:
                    self._poster(method_name, method_data)
                elif method_name in background_details:
                    self._background(method_name, method_data)
                elif method_name in logo_details:
                    self._logo(method_name, method_data)
                elif method_name in square_art_details:
                    self._square_art(method_name, method_data)
                elif method_name in details:
                    self._details(method_name, method_data, method_final, methods)
                elif method_name in item_details:
                    self._item_details(method_name, method_data, method_mod, method_final, methods)
                elif method_name in radarr_details or method_name in radarr.builders:
                    self._radarr(method_name, method_data)
                elif method_name in sonarr_details or method_name in sonarr.builders:
                    self._sonarr(method_name, method_data)
                elif method_name in seerr_details or method_name in seerr.builders:
                    self._seerr(method_name, method_data)
                elif method_name in lidarr_details or method_name in lidarr.builders:
                    self._lidarr(method_name, method_data)
                elif method_name in lastfm.builders:
                    self._lastfm(method_name, method_data)
                elif method_name in ytmusic.builders:
                    self._ytmusic(method_name, method_data)
                elif method_name in spotify_chart.builders:
                    self.builders.append((method_name, spotify_chart.SpotifyChart.validate(method_data)))
                elif method_name in apple_chart.builders:
                    self.builders.append((method_name, apple_chart.validate(method_name, method_data)))
                elif method_name in anidb.builders:
                    self._anidb(method_name, method_data)
                elif method_name in anilist.builders:
                    self._anilist(method_name, method_data)
                elif method_name in icheckmovies.builders:
                    self._icheckmovies(method_name, method_data)
                elif method_name in letterboxd.builders:
                    self._letterboxd(method_name, method_data)
                elif method_name in imdb.builders:
                    self._imdb(method_name, method_data)
                elif method_name in mal.builders:
                    self._mal(method_name, method_data)
                elif method_name in mojo.builders:
                    self._mojo(method_name, method_data)
                elif method_name in plex.builders + library_builders + native_all_builders or method_final in plex.searches:
                    self._plex(method_name, method_data)
                elif method_name in stevenlu.builders:
                    self._stevenlu(method_name, method_data)
                elif method_name in textfile.builders:
                    self._textfile(method_name, method_data)
                elif method_name in trackfile.builders:
                    self._trackfile(method_name, method_data)
                elif method_name in tautulli.builders:
                    self._tautulli(method_name, method_data)
                elif method_name in tracearr.builders:
                    self._tracearr(method_name, method_data)
                elif method_name in tmdb.builders:
                    self._tmdb(method_name, method_data)
                elif method_name == "list_export":
                    self._list_export(method_data)
                elif method_name == "sync_to_mdb_list":
                    self._sync_to_mdb_list(method_data)
                elif method_name in yamtrack.builders:
                    self._yamtrack(method_name, method_data)
                elif method_name in flicklist.builders or method_name in [
                    "sync_to_flicklist_list",
                    "sync_missing_to_flicklist_list",
                ]:
                    self._flicklist(method_name, method_data)
                elif method_name in listrr.builders:
                    self._listrr(method_name, method_data)
                elif method_name in wetrakr.builders or method_name in [
                    "sync_to_wetrakr_list",
                    "sync_missing_to_wetrakr_list",
                ]:
                    self._wetrakr(method_name, method_data)
                elif method_name in serializd.builders:
                    self._serializd(method_name, method_data)
                elif method_name in floppy.builders:
                    self._floppy(method_name, method_data)
                elif method_name in tvdb.builders:
                    self._tvdb(method_name, method_data)
                elif method_name in mdblist.builders:
                    self._mdblist(method_name, method_data)
                elif method_name in simkl.builders:
                    self._simkl(method_name, method_data)
                elif method_name == "filters":
                    self._filters(method_name, method_data)
                elif method_name == "value_filter":
                    self._value_filter(method_name, method_data)
                else:
                    raise BuilderValidationError(f"{self.Type} Error: '{method_final}' attribute is invalid")
            except tmdb.NotFound as e:
                # A TMDb resource referenced here (e.g. a collection) has been
                # deleted upstream. When the ID came from one of Kometa's own
                # defaults (e.g. the franchise default auto-discovers tmdb_collection
                # IDs from the library) or from a cached movie row, this is not
                # user-actionable: skip the collection quietly instead of failing
                # it and firing a webhook error notification. IDs in user-authored
                # files still raise.
                if self.metadata.type == "Default" or getattr(e, "from_cache", False):
                    raise NonExisting(e)
                if self.validate_builders:
                    raise
                else:
                    logger.error(e)
            except Failed as e:
                if self.validate_builders:
                    raise
                else:
                    logger.error(e)

        if "append_label" in methods and not self.playlist and not self.overlay:
            logger.debug("")
            logger.debug("Validating Method: append_label")
            logger.debug(f"Value: {data[methods['append_label']]}")
            append_labels = util.get_list(data[methods["append_label"]])
            if "label.sync" in self.details:
                self.details["label.sync"].extend(append_labels)
            elif "label" in self.details:
                self.details["label"].extend(append_labels)
            else:
                self.details["label"] = append_labels

        if not self.server_preroll and not self.smart_url and not self.blank_collection and len(self.builders) == 0:
            if not self.music_playlist_smart:
                raise BuilderValidationError(f"{self.Type} Error: No builders were found")

        if self.blank_collection and len(self.builders) > 0:
            raise BuilderValidationError(f"{self.Type} Error: No builders allowed with blank_collection")

        if not isinstance(self.custom_sort, list) and self.custom_sort and (len(self.builders) > 1 or self.builders[0][0] not in custom_sort_builders):
            raise BuilderValidationError(
                f"{self.Type} Error: " + ("Playlists" if self.playlist else "collection_order: custom") + (f" can only be used with a single builder per {self.type}" if len(self.builders) > 1 else f" cannot be used with {self.builders[0][0]}")
            )

        if "add_missing" not in self.radarr_details:
            self.radarr_details["add_missing"] = self.library.Radarr.add_missing if self.library.Radarr else False
        if "add_existing" not in self.radarr_details:
            self.radarr_details["add_existing"] = self.library.Radarr.add_existing if self.library.Radarr else False
        if "upgrade_existing" not in self.radarr_details:
            self.radarr_details["upgrade_existing"] = self.library.Radarr.upgrade_existing if self.library.Radarr else False
        if "monitor_existing" not in self.radarr_details:
            self.radarr_details["monitor_existing"] = self.library.Radarr.monitor_existing if self.library.Radarr else False

        if "add_missing" not in self.sonarr_details:
            self.sonarr_details["add_missing"] = self.library.Sonarr.add_missing if self.library.Sonarr else False
        if "add_existing" not in self.sonarr_details:
            self.sonarr_details["add_existing"] = self.library.Sonarr.add_existing if self.library.Sonarr else False
        if "upgrade_existing" not in self.sonarr_details:
            self.sonarr_details["upgrade_existing"] = self.library.Sonarr.upgrade_existing if self.library.Sonarr else False
        if "monitor_existing" not in self.sonarr_details:
            self.sonarr_details["monitor_existing"] = self.library.Sonarr.monitor_existing if self.library.Sonarr else False

        if self.smart_url or self.collectionless or self.library.is_music:
            self.radarr_details["add_missing"] = False
            self.radarr_details["add_existing"] = False
            self.sonarr_details["add_missing"] = False
            self.sonarr_details["add_existing"] = False

        lidarr_conn = getattr(self.library, "Lidarr", None)
        if "add_missing" not in self.lidarr_details:
            self.lidarr_details["add_missing"] = lidarr_conn.add_missing if lidarr_conn else False
        if self.smart_url or self.collectionless or self.playlist or not self.library.is_music or self.builder_level != "album":
            self.lidarr_details["add_missing"] = False

        if (self.radarr_details["add_existing"] or self.sonarr_details["add_existing"]) and not self.parts_collection:
            self.item_details["add_existing"] = True
        if (self.radarr_details["upgrade_existing"] or self.sonarr_details["upgrade_existing"]) and not self.parts_collection:
            self.item_details["upgrade_existing"] = True
        if (self.radarr_details["monitor_existing"] or self.sonarr_details["monitor_existing"]) and not self.parts_collection:
            self.item_details["monitor_existing"] = True

        if self.collectionless:
            self.details["collection_mode"] = "hide"
            self.sync = True

        if self.smart_url:
            self.sync = False
        if self.music_playlist_smart:
            self.sync = False

        self.do_report = not self.config.no_report and (self.details["save_report"])
        self.do_missing = not self.config.no_missing and (
            self.details["show_missing"]
            or self.do_report
            or (self.library.Radarr and self.radarr_details["add_missing"])
            or (self.library.Sonarr and self.sonarr_details["add_missing"])
            or self.seerr_details["add_missing"]
            or bool(lidarr_conn and self.lidarr_details["add_missing"])
        )
        if self.build_collection or self.music_playlist_smart:
            if self.obj is not None and ((self.smart and not self.obj.smart) or (not self.smart and self.obj.smart)):
                logger.info("")
                logger.error(f"{self.Type} Error: Converting {self.obj.title} to a {'smart' if self.smart else 'normal'} {'playlist' if self.playlist else 'collection'}")
                self.library.delete(self.obj)
                self.obj = None
            if self.smart:
                check_url = self.smart_url if self.smart_url else self.smart_label_url
                if self.music_playlist:
                    check_filter = check_url[check_url.index("?") :] if check_url and "?" in check_url else check_url
                    if self.obj is not None and check_filter != self.library.smart_playlist_filter(self.obj):
                        self.library.update_smart_playlist(self.obj, check_url)
                        logger.info(f"Metadata: Smart Playlist updated to {check_url}")
                    if check_url:
                        self.beginning_count = self._music_playlist_result_count(check_url)
                    if self.obj is not None:
                        self.exists = True
                else:
                    self.update_smart_filter(check_url)
                    self.beginning_count = len(self.library.fetchItems(check_url)) if check_url else 0
            if self.obj is not None:
                self.exists = True
                if isinstance(self.obj, Collection) and not self.smart:
                    self.unchanged_obj = self.obj
                if (self.sync or self.playlist) and not self.music_playlist_smart:
                    self._remove_item_map = self._resolve_remove_item_map()
                if not self.smart and not self.music_playlist_smart:
                    self.beginning_count = len(self.remove_item_map) if self.playlist else self._collection_child_count(self.obj)
        else:
            self.obj = None
            if self.sync:
                logger.warning(f"{self.Type} Error: Sync Mode can only be append when using build_collection: false")
                self.sync = False
            self.run_again = False
        logger.info("")
        logger.info("Validation Successful")

    def _summary(self, method_name, method_data):
        if method_name == "summary":
            self.summaries[method_name] = str(method_data).replace("<<key_name>>", self.key_name) if self.key_name else method_data
        elif method_name == "tmdb_summary":
            self.summaries[method_name] = self.config.TMDb.get_movie_show_or_collection(util.regex_first_int(method_data, "TMDb ID"), self.library.is_movie).overview
        elif method_name == "tmdb_description":
            self.summaries[method_name] = self.config.TMDb.get_list(util.regex_first_int(method_data, "TMDb List ID")).description
        elif method_name == "tmdb_biography":
            self.summaries[method_name] = self.config.TMDb.get_person(util.regex_first_int(method_data, "TMDb Person ID")).biography
        elif method_name == "tvdb_summary":
            try:
                self.summaries[method_name] = self.config.TVDb.get_tvdb_obj(method_data, is_movie=self.library.is_movie).summary
            except tvdb.NotFound as e:
                logger.debug(e)
            except tvdb.CircuitOpen:
                pass
            except tvdb.Unavailable as e:
                logger.warning(e)
        elif method_name == "tvdb_description":
            summary, _ = self.config.TVDb.get_list_description(method_data)
            if summary:
                self.summaries[method_name] = summary
        elif method_name == "flicklist_description":
            try:
                self.summaries[method_name] = self.config.FlickList.list_description(self.config.FlickList._parse_list_id(method_data))
            except Failed as e:
                logger.error(f"FlickList Error: List description not found: {e}")
        elif method_name == "wetrakr_description":
            try:
                self.summaries[method_name] = self.config.WeTrakr.list_description(self.config.WeTrakr._parse_list_id(method_data))
            except Failed as e:
                logger.error(f"WeTrakr Error: List description not found: {e}")
        elif method_name == "letterboxd_description":
            self.summaries[method_name] = self.config.Letterboxd.get_list_description(method_data, self.language)
        elif method_name == "icheckmovies_description":
            self.summaries[method_name] = self.config.ICheckMovies.get_list_description(method_data, self.language)

    def _poster(self, method_name, method_data):
        if method_name == "url_poster":
            try:
                generated = getattr(self.config, "PeoplePosters", None) and people_posters.legacy_spec(method_data)
                if not generated and not method_data.startswith("https://theposterdb.com/api/assets/"):
                    self.config.Requests.get_image(method_data, validate_only=True)
                self.posters[method_name] = method_data
            except ImageNotFound:
                logger.warning(f"{self.Type} Warning: No Poster Found at {method_data}")
            except Failed as e:
                logger.warning(f"{self.Type} Warning: Poster validation failed at {method_data}: {e}. Trying another available poster source.")
        elif method_name == "tmdb_list_poster":
            self.posters[method_name] = self.config.TMDb.get_list(util.regex_first_int(method_data, "TMDb List ID")).poster_url
        elif method_name == "tvdb_list_poster":
            _, poster = self.config.TVDb.get_list_description(method_data)
            if poster:
                self.posters[method_name] = poster
        elif method_name == "tmdb_poster":
            self.posters[method_name] = self.config.TMDb.get_movie_show_or_collection(util.regex_first_int(method_data, "TMDb ID"), self.library.is_movie).poster_url
        elif method_name == "tmdb_profile":
            self.posters[method_name] = self.config.TMDb.get_person(util.regex_first_int(method_data, "TMDb Person ID")).profile_url
        elif method_name == "tvdb_poster":
            try:
                self.posters[method_name] = f"{self.config.TVDb.get_tvdb_obj(method_data, is_movie=self.library.is_movie).poster_url}"
            except tvdb.NotFound as e:
                logger.debug(e)
            except tvdb.CircuitOpen:
                pass
            except tvdb.Unavailable as e:
                logger.warning(e)
        elif method_name == "file_poster":
            if os.path.exists(os.path.abspath(method_data)):
                self.posters[method_name] = os.path.abspath(method_data)
            else:
                logger.error(f"{self.Type} Error: Poster Path Does Not Exist: {os.path.abspath(method_data)}")
        elif method_name == "people_poster":
            self.posters[method_name] = people_posters.parse_spec(method_data, source=self.Type)

    def _background(self, method_name, method_data):
        if method_name == "url_background":
            try:
                self.config.Requests.get_image(method_data, validate_only=True)
                self.backgrounds[method_name] = method_data
            except Failed:
                logger.warning(f"{self.Type} Warning: No Background Found at {method_data}")
        elif method_name == "tmdb_background":
            self.backgrounds[method_name] = self.config.TMDb.get_movie_show_or_collection(util.regex_first_int(method_data, "TMDb ID"), self.library.is_movie).backdrop_url
        elif method_name == "tvdb_background":
            try:
                self.posters[method_name] = f"{self.config.TVDb.get_tvdb_obj(method_data, is_movie=self.library.is_movie).background_url}"
            except tvdb.NotFound as e:
                logger.debug(e)
            except tvdb.CircuitOpen:
                pass
            except tvdb.Unavailable as e:
                logger.warning(e)
        elif method_name == "file_background":
            if os.path.exists(os.path.abspath(method_data)):
                self.backgrounds[method_name] = os.path.abspath(method_data)
            else:
                logger.error(f"{self.Type} Error: Background Path Does Not Exist: {os.path.abspath(method_data)}")

    def _logo(self, method_name, method_data):
        if method_name == "url_logo":
            try:
                self.config.Requests.get_image(method_data, validate_only=True)
                self.logos[method_name] = method_data
            except Failed:
                logger.warning(f"{self.Type} Warning: No Logo Found at {method_data}")
        elif method_name == "file_logo":
            if os.path.exists(os.path.abspath(method_data)):
                self.logos[method_name] = os.path.abspath(method_data)
            else:
                logger.error(f"{self.Type} Error: Logo Path Does Not Exist: {os.path.abspath(method_data)}")

    def _square_art(self, method_name, method_data):
        if method_name == "url_square_art":
            try:
                self.config.Requests.get_image(method_data, validate_only=True)
                self.square_arts[method_name] = method_data
            except Failed:
                logger.warning(f"{self.Type} Warning: No Square Art Found at {method_data}")
        elif method_name == "file_square_art":
            if os.path.exists(os.path.abspath(method_data)):
                self.square_arts[method_name] = os.path.abspath(method_data)
            else:
                logger.error(f"{self.Type} Error: Square Art Path Does Not Exist: {os.path.abspath(method_data)}")

    def _inherit_silo_shelf(self, methods):
        if not self.playlist and not self.overlay and "silo_shelf" not in methods:
            default_shelf = getattr(self.metadata, "silo_default_shelf", None)
            if isinstance(default_shelf, str) and default_shelf:
                self.data["silo_shelf"] = default_shelf
                methods["silo_shelf"] = "silo_shelf"

    def _details(self, method_name, method_data, method_final, methods):
        if method_name == "url_theme":
            self.url_theme = method_data
        elif method_name == "file_theme":
            if os.path.exists(os.path.abspath(method_data)):
                self.file_theme = os.path.abspath(method_data)
            else:
                logger.error(f"{self.Type} Error: Theme Path Does Not Exist: {os.path.abspath(method_data)}")
        elif method_name == "tmdb_region":
            self.tmdb_region = util.parse(self.Type, method_name, method_data, options=self.config.TMDb.iso_3166_1)
        elif method_name == "collection_mode":
            try:
                self.details[method_name] = util.check_collection_mode(method_data)
            except Failed as e:
                logger.error(e)
        elif method_name == "collection_filtering":
            if method_data and str(method_data).lower() in plex.collection_filtering_options:
                self.details[method_name] = str(method_data).lower()
            else:
                logger.error(f"Config Error: {method_data} collection_filtering invalid\n    admin (Always the server admin user)\n    user (User currently viewing the content)")
        elif method_name == "minimum_items":
            self.minimum = util.parse(self.Type, method_name, method_data, datatype="int", minimum=1)
        elif method_name == "cache_builders":
            self.details[method_name] = util.parse(self.Type, method_name, method_data, datatype="int", minimum=0)
        elif method_name == "default_percent":
            self.default_percent = util.parse(self.Type, method_name, method_data, datatype="int", minimum=1, maximum=100)
        elif method_name == "server_preroll":
            if isinstance(method_data, list):
                self.server_preroll = ";".join([(",".join([str(v) for v in md if v]) if isinstance(md, list) else str(md)) for md in method_data if md])
            else:
                self.server_preroll = util.parse(self.Type, method_name, method_data)
        elif method_name == "ignore_ids":
            self.ignore_ids.extend(util.parse(self.Type, method_name, method_data, datatype="intlist"))
        elif method_name == "ignore_imdb_ids":
            self.ignore_imdb_ids.extend(util.parse(self.Type, method_name, method_data, datatype="list"))
        elif method_name == "label":
            if "label" in methods and "label.sync" in methods:
                raise BuilderValidationError(f"{self.Type} Error: Cannot use label and label.sync together")
            if "label.remove" in methods and "label.sync" in methods:
                raise BuilderValidationError(f"{self.Type} Error: Cannot use label.remove and label.sync together")
            if method_final == "label" and "label_sync_mode" in methods and self.data[methods["label_sync_mode"]] == "sync":
                self.details["label.sync"] = util.get_list(method_data) if method_data else []
            else:
                self.details[method_final] = util.get_list(method_data) if method_data else []
        elif method_name == "changes_webhooks":
            self.details[method_name] = util.parse(self.Type, method_name, method_data, datatype="list") if method_data else None
        elif method_name in scheduled_boolean:
            if isinstance(method_data, bool):
                self.details[method_name] = method_data
            elif isinstance(method_data, (int, float)):
                self.details[method_name] = method_data > 0
            elif str(method_data).lower() in ["t", "true"]:
                self.details[method_name] = True
            elif str(method_data).lower() in ["f", "false"]:
                self.details[method_name] = False
            else:
                try:
                    util.schedule_check(
                        method_name,
                        util.parse(self.Type, method_name, method_data),
                        self.current_time,
                        self.config.run_hour,
                    )
                    self.details[method_name] = True
                except NotScheduled:
                    self.details[method_name] = False
        elif method_name in boolean_details:
            default = self.details[method_name] if method_name in self.details else None
            self.details[method_name] = util.parse(self.Type, method_name, method_data, datatype="bool", default=default)
        elif method_name in string_details:
            if method_name == "silo_shelf":
                if self.playlist or self.overlay or not isinstance(method_data, str) or not method_data.strip():
                    raise BuilderValidationError("Collection Error: silo_shelf must be a nonempty string on a collection")
                if getattr(getattr(self.library, "server", None), "type_name", "plex") != "silo":
                    logger.warning("Collection Warning: silo_shelf only applies to Silo; skipping")
                    return
                method_data = method_data.strip()
                section = getattr(getattr(self, "metadata", None), "silo_default_shelf_section", None)
                if isinstance(section, int) and not isinstance(section, bool):
                    self.details["_silo_shelf_section"] = section
            self.details[method_name] = str(method_data)

    def _item_details(self, method_name, method_data, method_mod, method_final, methods):
        if method_name == "item_label":
            if "item_label" in methods and "item_label.sync" in methods:
                raise BuilderValidationError(f"{self.Type} Error: Cannot use item_label and item_label.sync together")
            if "item_label.remove" in methods and "item_label.sync" in methods:
                raise BuilderValidationError(f"{self.Type} Error: Cannot use item_label.remove and item_label.sync together")
            self.item_details[method_final] = util.get_list(method_data) if method_data else []
        if method_name == "item_genre":
            if "item_genre" in methods and "item_genre.sync" in methods:
                raise BuilderValidationError(f"{self.Type} Error: Cannot use item_genre and item_genre.sync together")
            if "item_genre.remove" in methods and "item_genre.sync" in methods:
                raise BuilderValidationError(f"{self.Type} Error: Cannot use item_genre.remove and item_genre.sync together")
            self.item_details[method_final] = util.get_list(method_data) if method_data else []
        elif method_name == "item_edition":
            if not self.library.plex_pass:
                logger.warning("Plex Warning: Plex Pass is required to edit Edition")
            else:
                self.item_details[method_final] = str(method_data) if method_data else ""  # noqa
        elif method_name in ["item_critic_rating", "item_audience_rating", "item_user_rating"]:
            self.item_details[method_final] = util.parse(self.Type, method_name, method_data, datatype="float", minimum=0, maximum=10) if method_data is not None else None
        elif method_name == "non_item_remove_label":
            if not method_data:
                raise BuilderValidationError(f"{self.Type} Error: non_item_remove_label is blank")
            self.item_details[method_final] = util.get_list(method_data)
        elif method_name in ["item_radarr_tag", "item_sonarr_tag"]:
            if method_name in methods and f"{method_name}.sync" in methods:
                raise BuilderValidationError(f"{self.Type} Error: Cannot use {method_name} and {method_name}.sync together")
            if f"{method_name}.remove" in methods and f"{method_name}.sync" in methods:
                raise BuilderValidationError(f"{self.Type} Error: Cannot use {method_name}.remove and {method_name}.sync together")
            if method_name in methods and f"{method_name}.remove" in methods:
                raise BuilderValidationError(f"{self.Type} Error: Cannot use {method_name} and {method_name}.remove together")
            self.item_details[method_name] = util.get_list(method_data, lower=True)
            self.item_details["apply_tags"] = method_mod[1:] if method_mod else ""
        elif method_name == "item_refresh_delay":
            self.item_details[method_name] = util.parse(self.Type, method_name, method_data, datatype="int", default=0, minimum=0)
        elif method_name in item_bool_details:
            if util.parse(self.Type, method_name, method_data, datatype="bool", default=False):
                self.item_details[method_name] = True
            elif method_name in item_false_details:
                self.item_details[method_name] = False
        elif method_name in plex.item_advance_keys:
            key, options = plex.item_advance_keys[method_name]
            if method_name in advance_new_agent and self.library.agent not in plex.new_plex_agents:
                logger.error(f"Metadata Error: {method_name} attribute only works for with the New Plex Movie Agent and New Plex TV Agent")
            elif method_name in advance_show and not self.library.is_show:
                logger.error(f"Metadata Error: {method_name} attribute only works for show libraries")
            elif str(method_data).lower() not in options:
                logger.error(f"Metadata Error: {method_data} {method_name} attribute invalid")
            else:
                self.item_details[method_name] = str(method_data).lower()  # noqa

    def _radarr(self, method_name, method_data):
        if method_name in [
            "radarr_add_missing",
            "radarr_add_existing",
            "radarr_upgrade_existing",
            "radarr_monitor_existing",
            "radarr_search",
            "radarr_monitor",
            "radarr_ignore_cache",
        ]:
            self.radarr_details[method_name[7:]] = util.parse(self.Type, method_name, method_data, datatype="bool")
        elif method_name in ["radarr_folder", "radarr_root_folder_path"]:
            self.radarr_details["folder"] = method_data
        elif method_name in ["radarr_availability", "radarr_minimum_availability"]:
            if str(method_data).lower() in radarr.availability_translation:
                self.radarr_details["availability"] = str(method_data).lower()
            else:
                raise BuilderValidationError(f"{self.Type} Error: {method_name} attribute must be either announced, cinemas, released or db")
        elif method_name in ["radarr_quality", "radarr_quality_profile"]:
            self.radarr_details["quality"] = method_data
        elif method_name in ["radarr_tag", "radarr_tags"]:
            self.radarr_details["tag"] = util.get_list(method_data, lower=True)
        elif method_name == "radarr_taglist":
            self.builders.append((method_name, util.get_list(method_data, lower=True, return_none=False)))
        elif method_name == "radarr_all":
            self.builders.append((method_name, True))

    def _sonarr(self, method_name, method_data):
        if method_name in [
            "sonarr_add_missing",
            "sonarr_add_existing",
            "sonarr_upgrade_existing",
            "sonarr_monitor_existing",
            "sonarr_search",
            "sonarr_cutoff_search",
            "sonarr_ignore_cache",
        ]:
            self.sonarr_details[method_name[7:]] = util.parse(self.Type, method_name, method_data, datatype="bool")
        elif method_name in ["sonarr_season", "sonarr_season_folder"]:
            self.sonarr_details["season"] = method_data
        elif method_name in ["sonarr_folder", "sonarr_root_folder_path"]:
            self.sonarr_details["folder"] = method_data
        elif method_name in ["sonarr_quality", "sonarr_quality_profile"]:
            self.sonarr_details["quality"] = method_data
        elif method_name in ["sonarr_language", "sonarr_language_profile"]:
            self.sonarr_details["language"] = method_data
        elif method_name == "sonarr_monitor":
            if str(method_data).lower() in sonarr.monitor_translation:
                self.sonarr_details["monitor"] = str(method_data).lower()
            else:
                raise Failed(f"{self.Type} Error: {method_name} attribute must be either all, future, missing, existing, pilot, first, latest or none")
        elif method_name in ["sonarr_series", "sonarr_series_type"]:
            if str(method_data).lower() in sonarr.series_types:
                self.sonarr_details["series"] = str(method_data).lower()
            else:
                raise Failed(f"{self.Type} Error: {method_name} attribute must be either standard, daily, or anime")
        elif method_name in ["sonarr_tag", "sonarr_tags"]:
            self.sonarr_details["tag"] = util.get_list(method_data, lower=True)
        elif method_name == "sonarr_taglist":
            self.builders.append((method_name, util.get_list(method_data, lower=True, return_none=False)))
        elif method_name == "sonarr_all":
            self.builders.append((method_name, True))

    def _seerr(self, method_name, method_data):
        if self.library.is_music:
            raise BuilderValidationError(f"{self.Type} Error: Seerr requests are only supported for movie and show collections")
        if method_name == "seerr_add_missing":
            self.seerr_details["add_missing"] = util.parse(self.Type, method_name, method_data, datatype="bool")
        elif method_name == "seerr_add_existing":
            self.seerr_details["add_existing"] = util.parse(self.Type, method_name, method_data, datatype="bool")
        elif method_name == "seerr_instance":
            instance = str(method_data).lower()
            if instance not in ["standard", "4k", "both"]:
                raise BuilderValidationError(f"{self.Type} Error: seerr_instance must be standard, 4k, or both")
            self.seerr_details["instance"] = instance
        elif method_name == "seerr_overrides":
            if not isinstance(method_data, dict):
                raise BuilderValidationError(f"{self.Type} Error: seerr_overrides must be a dictionary")
            overrides = {}
            for tier, options in method_data.items():
                tier = str(tier).lower()
                if tier not in ["standard", "4k"] or not isinstance(options, dict):
                    raise BuilderValidationError(f"{self.Type} Error: seerr_overrides keys must be standard or 4k, each with a dictionary of options")
                options = {str(key).lower(): value for key, value in options.items()}
                invalid = set(options) - {"server_id", "quality_profile", "root_folder"}
                if invalid:
                    raise BuilderValidationError(f"{self.Type} Error: Unsupported seerr_overrides option(s): {', '.join(sorted(invalid))}")
                tier_options = {}
                if "server_id" in options:
                    if isinstance(options["server_id"], bool):
                        raise BuilderValidationError(f"{self.Type} Error: seerr_overrides {tier} server_id must be an integer greater than 0")
                    try:
                        server_id = int(options["server_id"])
                    except (TypeError, ValueError):
                        raise BuilderValidationError(f"{self.Type} Error: seerr_overrides {tier} server_id must be an integer greater than 0")
                    if server_id < 1:
                        raise BuilderValidationError(f"{self.Type} Error: seerr_overrides {tier} server_id must be an integer greater than 0")
                    tier_options["server_id"] = server_id
                if "quality_profile" in options:
                    profile = options["quality_profile"]
                    if isinstance(profile, bool):
                        raise BuilderValidationError(f"{self.Type} Error: seerr_overrides {tier} quality_profile must be a positive ID or non-blank name")
                    try:
                        profile = int(profile)
                    except (TypeError, ValueError):
                        profile = str(profile).strip()
                    if isinstance(profile, int) and profile < 1 or isinstance(profile, str) and not profile:
                        raise BuilderValidationError(f"{self.Type} Error: seerr_overrides {tier} quality_profile must be a positive ID or non-blank name")
                    tier_options["quality_profile"] = profile
                if "root_folder" in options:
                    root_folder = str(options["root_folder"]).strip()
                    if not root_folder:
                        raise BuilderValidationError(f"{self.Type} Error: seerr_overrides {tier} root_folder cannot be blank")
                    tier_options["root_folder"] = root_folder
                overrides[tier] = tier_options
            self.seerr_details["overrides"] = overrides
        elif method_name == "seerr_requests":
            if util.parse(self.Type, method_name, method_data, datatype="bool"):
                self.builders.append((method_name, True))

    def _send_seerr_requests(self, items, media_type):
        if not items:
            return
        instance = self.seerr_details["instance"]
        is4k_values = [False, True] if instance == "both" else [instance == "4k"]
        submitted = 0
        logger.info("")
        logger.separator("Sending Missing Requests to Seerr", space=False, border=False)
        for title, item_id in items:
            media_id = item_id
            tvdb_id = None
            if media_type == "tv":
                tvdb_id = item_id
                try:
                    media_id = self.config.Convert.tvdb_to_tmdb(tvdb_id, fail=True)
                except Failed as error:
                    logger.error(f"Seerr Error: Unable to resolve TMDb ID for {title} (TVDb: {tvdb_id}): {error}")
                    continue
            for is4k in is4k_values:
                instance_name = "4K" if is4k else "Standard"
                try:
                    tier = "4k" if is4k else "standard"
                    result = self.library.Seerr.request(media_type, media_id, is4k=is4k, tvdb_id=tvdb_id, overrides=self.seerr_details["overrides"].get(tier))
                    if isinstance(result, dict) and result.get("_kometa_status") == "duplicate":
                        logger.info(f"Seerr {instance_name} Request Already Exists | {title}: {result.get('message', '')}")
                        continue
                    if isinstance(result, dict) and result.get("_kometa_status") == "skipped":
                        logger.info(f"Seerr {instance_name} Request Skipped | {title}: {result.get('message', '')}")
                        continue
                    logger.info(f"Requested via Seerr | {media_id:<7} | {title} | {instance_name}")
                    submitted += 1
                except Failed as error:
                    logger.error(f"Seerr {instance_name} Request Failed | {title}: {error}")
        if submitted:
            label = "Movie" if media_type == "movie" else "Series"
            logger.info(f"{submitted} {label} request{'s' if submitted != 1 else ''} submitted to Seerr")

    def _lidarr(self, method_name, method_data):
        if not self.library.Lidarr:
            raise BuilderValidationError(f"{self.Type} Error: Lidarr must be configured to use {method_name}")
        if method_name == "lidarr_add_missing":
            self.lidarr_details["add_missing"] = util.parse(self.Type, method_name, method_data, datatype="bool")
        elif method_name == "lidarr_taglist":
            self.builders.append((method_name, util.get_list(method_data, lower=True, return_none=False)))
        elif method_name == "lidarr_all":
            self.builders.append((method_name, True))

    def _lastfm(self, method_name, method_data):
        if method_name not in ("lastfm_user_tags", "lastfm_tag_charts"):
            expected_level = "album" if method_name == "lastfm_user_top_albums" else "track" if method_name in lastfm_track_builders else "artist"
            if self.builder_level != expected_level:
                raise BuilderValidationError(f"{self.Type} Error: {method_name} only supports {expected_level}-level collections")
        if method_name in ("lastfm_chart_top_artists", "lastfm_chart_top_tracks"):
            if isinstance(method_data, dict):
                methods = {str(k).lower(): k for k in method_data}
                if set(methods) != {"limit"}:
                    raise BuilderValidationError(f"{self.Type} Error: {method_name} only supports the limit option")
                limit = util.parse(self.Type, "limit", method_data, methods=methods, parent=method_name, datatype="int", minimum=1, maximum=1000)
            else:
                limit = util.parse(self.Type, method_name, method_data, datatype="int", minimum=1, maximum=1000)
            self.builders.append((method_name, {"limit": limit}))
            return
        entries = method_data if isinstance(method_data, list) else [method_data]
        for entry in entries:
            if isinstance(entry, str):
                entry = {"tag": entry} if method_name == "lastfm_tag_charts" else {"username": entry}
            if not isinstance(entry, dict):
                raise BuilderValidationError(f"{self.Type} Error: {method_name} must be a username or dictionary")
            methods = {str(k).lower(): k for k in entry}
            allowed = {"tag", "limit"} if method_name == "lastfm_tag_charts" else {"username", "limit"}
            if method_name == "lastfm_user_tags":
                allowed.add("tag")
            elif method_name.startswith("lastfm_user_top_"):
                allowed.add("period")
            elif method_name == "lastfm_user_recent_tracks":
                allowed.update(("from", "to"))
            unknown = set(methods) - allowed
            if unknown:
                raise BuilderValidationError(f"{self.Type} Error: {method_name} has unsupported options: {', '.join(sorted(unknown))}")
            limit = util.parse(self.Type, "limit", entry, methods=methods, parent=method_name, datatype="int", default=50, minimum=1, maximum=1000)
            value = {"limit": limit}
            if method_name != "lastfm_tag_charts":
                username = util.parse(self.Type, "username", entry, methods=methods, parent=method_name)
                if not str(username).strip():
                    raise BuilderValidationError(f"{self.Type} Error: {method_name} username is blank")
                value["username"] = username
            if method_name in ("lastfm_user_tags", "lastfm_tag_charts"):
                tag = util.parse(self.Type, "tag", entry, methods=methods, parent=method_name)
                if not str(tag).strip():
                    raise BuilderValidationError(f"{self.Type} Error: {method_name} tag is blank")
                value.update({"tag": tag, "level": self.builder_level})
            if method_name.startswith("lastfm_user_top_"):
                value["period"] = str(util.parse(self.Type, "period", entry, methods=methods, parent=method_name, default="overall", options=lastfm.periods)).lower()
            elif method_name == "lastfm_user_recent_tracks":
                for option in ("from", "to"):
                    if option in methods:
                        value[option] = util.parse(self.Type, option, entry, methods=methods, parent=method_name, datatype="int", minimum=1)
                if "from" in value and "to" in value and value["from"] > value["to"]:
                    raise BuilderValidationError(f"{self.Type} Error: {method_name} from must be before to")
            self.builders.append((method_name, value))

    def _ytmusic(self, method_name, method_data):
        if method_name == "ytmusic_list":
            if self.builder_level != "track":
                raise BuilderValidationError(f"{self.Type} Error: {method_name} only supports track-level collections")
        elif method_name == "ytmusic_top_artists":
            if self.builder_level != "artist":
                raise BuilderValidationError(f"{self.Type} Error: {method_name} only supports artist-level collections")

        if method_name == "ytmusic_list":
            entries = method_data if isinstance(method_data, list) else [method_data]
            for entry in entries:
                if isinstance(entry, dict):
                    methods = {str(k).lower(): k for k in entry}
                    if "playlist" not in methods:
                        raise BuilderValidationError(f"{self.Type} Error: {method_name} requires a playlist")
                    limit = util.parse(self.Type, "limit", entry, methods=methods, parent=method_name, datatype="int", minimum=1) if "limit" in methods else None
                    pid = ytmusic.playlist_id(entry[methods["playlist"]])
                    val = {"playlist": pid}
                    if limit:
                        val["limit"] = limit
                    self.builders.append((method_name, val))
                else:
                    pid = ytmusic.playlist_id(entry)
                    self.builders.append((method_name, pid))
                if getattr(self, "config", None) and getattr(self.config, "YouTubeMusic", None):
                    summary, poster = self.config.YouTubeMusic.playlist_metadata(pid)
                    if summary and "ytmusic_list" not in self.summaries:
                        self.summaries["ytmusic_list"] = summary
                    if poster and "ytmusic_list" not in self.posters:
                        self.posters["ytmusic_list"] = poster

        elif method_name == "ytmusic_top_artists":
            entries = method_data if isinstance(method_data, list) else [method_data]
            for entry in entries:
                if isinstance(entry, bool) or entry == "global":
                    self.builders.append((method_name, "ZZ"))
                elif isinstance(entry, str):
                    code = entry.upper()
                    if code not in ytmusic.countries:
                        raise BuilderValidationError(f"{self.Type} Error: country '{entry}' is invalid")
                    self.builders.append((method_name, code))
                elif isinstance(entry, dict):
                    methods = {str(k).lower(): k for k in entry}
                    country = util.parse(self.Type, "country", entry, methods=methods, parent=method_name, default="ZZ")
                    code = str(country).upper()
                    if code not in ytmusic.countries:
                        raise BuilderValidationError(f"{self.Type} Error: country '{country}' is invalid")
                    self.builders.append((method_name, code))
                else:
                    raise BuilderValidationError(f"{self.Type} Error: {method_name} must be a boolean, country code, or dictionary")

    def _anidb(self, method_name, method_data):
        if method_name in ["anidb_id", "anidb_relation"]:
            for anidb_id in self.config.AniDB.validate_anidb_ids(method_data):
                self.builders.append((method_name, anidb_id))
        elif method_name in ["anidb_tag", "anidb_tag_name"]:
            self.builders.append((method_name, method_data))

    def _anilist(self, method_name, method_data):
        if method_name in ["anilist_id", "anilist_relations", "anilist_studio"]:
            for anilist_id in self.config.AniList.validate_anilist_ids(method_data, studio=method_name == "anilist_studio"):
                self.builders.append((method_name, anilist_id))
        elif method_name in ["anilist_popular", "anilist_trending", "anilist_top_rated"]:
            self.builders.append((method_name, util.parse(self.Type, method_name, method_data, datatype="int", default=10)))
        elif method_name == "anilist_userlist":
            for dict_data in util.parse(self.Type, method_name, method_data, datatype="listdict"):
                dict_methods = {dm.lower(): dm for dm in dict_data}
                new_dictionary = {
                    "username": util.parse(self.Type, "username", dict_data, methods=dict_methods, parent=method_name),
                    "list_name": util.parse(self.Type, "list_name", dict_data, methods=dict_methods, parent=method_name),
                    "sort_by": util.parse(
                        self.Type,
                        "sort_by",
                        dict_data,
                        methods=dict_methods,
                        parent=method_name,
                        default="score",
                        options=anilist.userlist_sort_options,
                    ),
                }
                score_dict = {}
                for search_method, search_data in dict_data.items():
                    search_attr, modifier = os.path.splitext(str(search_method).lower())
                    if search_attr == "score" and modifier in [".gt", ".gte", ".lt", ".lte"]:
                        score = util.parse(
                            self.Type,
                            search_method,
                            dict_data,
                            methods=dict_methods,
                            datatype="int",
                            default=-1,
                            minimum=0,
                            maximum=10,
                            parent=method_name,
                        )
                        if score > -1:
                            score_dict[modifier] = score
                    elif search_attr not in ["username", "list_name", "sort_by"]:
                        raise BuilderValidationError(f"{self.Type} Error: {method_name} {search_method} attribute not supported")
                new_dictionary["score"] = score_dict
                self.builders.append((method_name, self.config.AniList.validate_userlist(new_dictionary)))
        elif method_name == "anilist_search":
            if self.current_time.month in [1, 2, 3]:
                current_season = "winter"
            elif self.current_time.month in [4, 5, 6]:
                current_season = "spring"
            elif self.current_time.month in [7, 8, 9]:
                current_season = "summer"
            else:
                current_season = "fall"
            default_year = self.current_year
            for dict_data in util.parse(self.Type, method_name, method_data, datatype="listdict"):
                dict_methods = {dm.lower(): dm for dm in dict_data}
                new_dictionary = {}
                for search_method, search_data in dict_data.items():
                    lower_method = str(search_method).lower()
                    search_attr, modifier = os.path.splitext(lower_method)
                    if lower_method not in anilist.searches:
                        raise BuilderValidationError(f"{self.Type} Error: {method_name} {search_method} attribute not supported")
                    elif search_attr == "season":
                        new_dictionary[search_attr] = util.parse(
                            self.Type,
                            search_attr,
                            search_data,
                            parent=method_name,
                            default=current_season,
                            options=util.seasons,
                        )
                        if new_dictionary[search_attr] == "current":
                            new_dictionary[search_attr] = current_season
                        if "year" not in dict_methods:
                            logger.warning(f"Collection Warning: {method_name} year attribute not found using this year: {default_year} by default")
                            new_dictionary["year"] = default_year
                    elif search_attr == "year":
                        new_dictionary[search_attr] = util.parse(
                            self.Type,
                            search_attr,
                            search_data,
                            datatype="int",
                            parent=method_name,
                            default=default_year,
                            minimum=1917,
                            maximum=default_year + 1,
                        )
                    elif search_data is None:
                        raise BuilderValidationError(f"{self.Type} Error: {method_name} {search_method} attribute is blank")
                    elif search_attr == "adult":
                        new_dictionary[search_attr] = util.parse(self.Type, search_attr, search_data, datatype="bool", parent=method_name)
                    elif search_attr == "country":
                        new_dictionary[search_attr] = util.parse(self.Type, search_attr, search_data, options=anilist.country_codes, parent=method_name)
                    elif search_attr == "source":
                        new_dictionary[search_attr] = util.parse(self.Type, search_attr, search_data, options=anilist.media_source, parent=method_name)
                    elif search_attr in ["episodes", "duration", "score", "popularity"]:
                        new_dictionary[lower_method] = util.parse(self.Type, search_method, search_data, datatype="int", parent=method_name)
                    elif search_attr in ["format", "status", "genre", "tag", "tag_category"]:
                        new_dictionary[lower_method] = self.config.AniList.validate(search_attr.replace("_", " ").title(), util.parse(self.Type, search_method, search_data))
                    elif search_attr in ["start", "end"]:
                        new_dictionary[lower_method] = util.parse(
                            self.Type,
                            search_attr,
                            search_data,
                            datatype="date",
                            parent=method_name,
                            date_return="%m/%d/%Y",
                        )
                    elif search_attr == "min_tag_percent":
                        new_dictionary[search_attr] = util.parse(
                            self.Type,
                            search_attr,
                            search_data,
                            datatype="int",
                            parent=method_name,
                            minimum=0,
                            maximum=100,
                        )
                    elif search_attr == "search":
                        new_dictionary[search_attr] = str(search_data)
                    elif lower_method not in ["sort_by", "limit"]:
                        raise BuilderValidationError(f"{self.Type} Error: {method_name} {search_method} attribute not supported")
                if len(new_dictionary) == 0:
                    raise BuilderValidationError(f"{self.Type} Error: {method_name} must have at least one valid search option")
                new_dictionary["sort_by"] = util.parse(
                    self.Type,
                    "sort_by",
                    dict_data,
                    methods=dict_methods,
                    parent=method_name,
                    default="score",
                    options=anilist.sort_options,
                )
                new_dictionary["limit"] = util.parse(self.Type, "limit", dict_data, datatype="int", methods=dict_methods, default=0, parent=method_name)
                self.builders.append((method_name, new_dictionary))

    def _icheckmovies(self, method_name, method_data):
        if method_name.startswith("icheckmovies_list"):
            icheckmovies_lists = self.config.ICheckMovies.validate_icheckmovies_lists(method_data)
            for icheckmovies_list in icheckmovies_lists:
                self.builders.append(("icheckmovies_list", icheckmovies_list))
            if method_name.endswith("_details"):
                self.summaries[method_name] = self.config.ICheckMovies.get_list_description(icheckmovies_lists[0])

    def _imdb(self, method_name, method_data):
        if method_name == "imdb_id":
            for value in util.get_list(method_data) or []:
                if str(value).startswith("tt"):
                    self.builders.append((method_name, value))
                else:
                    raise BuilderValidationError(f"{self.Type} Error: imdb_id {value} must begin with tt")
        elif method_name in ["imdb_list", "imdb_watchlist"]:
            for imdb_dict in self.config.IMDb.validate_imdb(self.Type, method_name, method_data):
                self.builders.append((method_name, imdb_dict))
        elif method_name == "imdb_chart":
            for value in util.get_list(method_data) or []:
                _chart = imdb.movie_charts if self.library.is_movie else imdb.show_charts
                if value not in _chart:
                    raise BuilderValidationError(f"{self.Type} Error: Chart '{value}' is invalid. Options:  {', '.join(_chart)}")
                self.builders.append((method_name, value))
        elif method_name == "imdb_award":
            for dict_data in util.parse(self.Type, method_name, method_data, datatype="listdict"):
                dict_methods = {dm.lower(): dm for dm in dict_data}
                event_id = util.parse(
                    self.Type,
                    "event_id",
                    dict_data,
                    parent=method_name,
                    methods=dict_methods,
                    regex=(r"(ev\d+)", "ev0000003"),
                )
                git_event, year_options = self.config.IMDb.get_event_years(event_id)
                if not year_options:
                    raise BuilderValidationError(f"{self.Type} Error: imdb_award event_id attribute: No event found at {imdb.base_url}/event/{event_id}")
                if "event_year" not in dict_methods:
                    raise BuilderValidationError(f"{self.Type} Error: imdb_award event_year attribute not found")
                og_year = dict_data[dict_methods["event_year"]]
                if not og_year:
                    raise BuilderValidationError(f"{self.Type} Error: imdb_award event_year attribute is blank")
                if og_year in ["all", "latest"]:
                    event_year = og_year
                elif not isinstance(og_year, list) and "-" in str(og_year)[1:] and (len(str(og_year)) > 6 or str(og_year).startswith("-") or "--" in str(og_year)):
                    try:
                        first_neg = False
                        second_neg = False
                        if str(og_year)[0] == "-":
                            first_neg = True
                            og_year = str(og_year)[1:]
                        if "--" in str(og_year):
                            second_neg = True
                            og_year = str(og_year).replace("--", "-")
                        min_year, max_year = og_year.split("-")
                        if first_neg:
                            min_year = self.current_year - int(min_year)
                        else:
                            min_year = int(min_year)
                        if second_neg:
                            max_year = self.current_year - int(max_year)
                        elif max_year == "current":
                            max_year = None
                        else:
                            max_year = int(max_year)
                        event_year = []
                        for option in year_options:
                            check = int(option.split("-")[0] if "-" in option else option)
                            if check >= min_year and (max_year is None or check <= max_year):
                                event_year.append(option)
                    except ValueError:
                        raise BuilderValidationError(f"{self.Type} Error: imdb_award event_year attribute invalid: {og_year}")
                elif str(og_year).startswith("-"):
                    event_year = [str(self.current_year + int(og_year))]  # type: ignore[arg-type]
                    if event_year[0] not in year_options:
                        raise BuilderValidationError(f"{self.Type} Error: imdb_award event_year attribute not an option: {event_year[0]}. Event Options: [{', '.join(year_options)}]")
                else:
                    event_year = util.parse(self.Type, "event_year", og_year, parent=method_name, datatype="strlist", options=year_options)
                if (event_year == "all" or len(event_year) > 1) and not git_event:
                    raise BuilderValidationError(f"{self.Type} Error: Only specific events work when using multiple years. Event Options: [{', '.join([k for k in self.config.IMDb.git_events_validation])}]")
                award_filters = []
                if "award_filter" in dict_methods:
                    if not dict_data[dict_methods["award_filter"]]:
                        raise BuilderValidationError(f"{self.Type} Error: imdb_award award_filter attribute is blank")
                    award_filters = util.parse(self.Type, "award_filter", dict_data[dict_methods["award_filter"]], datatype="lowerlist")

                category_filters = []
                if "category_filter" in dict_methods:
                    if not dict_data[dict_methods["category_filter"]]:
                        raise BuilderValidationError(f"{self.Type} Error: imdb_award category_filter attribute is blank")
                    category_filters = util.parse(self.Type, "category_filter", dict_data[dict_methods["category_filter"]], datatype="lowerlist")

                final_category = []
                final_awards = []
                if award_filters or category_filters:
                    award_names, category_names = self.config.IMDb.get_event_names(
                        event_id,
                        (year_options[:1] if event_year == "latest" else year_options if event_year == "all" else event_year),
                    )

                    invalid_awards = []
                    invalid_categories = []

                    for award_filter in award_filters:
                        if award_filter in award_names:
                            final_awards.append(award_filter)
                        else:
                            invalid_awards.append(award_filter)

                    for category_filter in category_filters:
                        if category_filter in category_names:
                            final_category.append(category_filter)
                        else:
                            invalid_categories.append(category_filter)

                    if award_filters and not final_awards:
                        raise BuilderValidationError(f"{self.Type} Error: imdb_award award_filter attribute invalid: " f"none of the provided award_filter values exist: [{', '.join(award_filters)}]. " f"Valid Award Options: [{', '.join(award_names)}]")

                    if category_filters and not final_category:
                        raise BuilderValidationError(
                            f"{self.Type} Error: imdb_award category_filter attribute invalid: " f"none of the provided category_filter values exist: [{', '.join(category_filters)}]. " f"Valid Category Options: [{', '.join(category_names)}]"
                        )

                    for invalid_award in invalid_awards:
                        logger.warning(f"{self.Type} Warning: imdb_award award_filter attribute invalid: " f"{invalid_award} not found and will be ignored")

                    for invalid_category in invalid_categories:
                        logger.warning(f"{self.Type} Warning: imdb_award category_filter attribute invalid: " f"{invalid_category} not found and will be ignored")

                self.builders.append(
                    (
                        method_name,
                        {
                            "event_id": event_id,
                            "event_year": event_year,
                            "award_filter": final_awards if final_awards else None,
                            "category_filter": final_category if final_category else None,
                            "winning": util.parse(
                                self.Type,
                                "winning",
                                dict_data,
                                parent=method_name,
                                methods=dict_methods,
                                datatype="bool",
                                default=False,
                            ),
                        },
                    )
                )
        elif method_name == "imdb_search":
            for dict_data in util.parse(self.Type, method_name, method_data, datatype="listdict"):
                dict_methods = {dm.lower(): dm for dm in dict_data}
                new_dictionary = {
                    "limit": util.parse(
                        self.Type,
                        "limit",
                        dict_data,
                        datatype="int",
                        methods=dict_methods,
                        minimum=0,
                        default=100,
                        parent=method_name,
                    )
                }
                for search_method, search_data in dict_data.items():
                    lower_method = str(search_method).lower()
                    search_attr, modifier = os.path.splitext(lower_method)
                    if search_data is None:
                        raise BuilderValidationError(f"{self.Type} Error: {method_name} {search_method} attribute is blank")
                    elif lower_method not in imdb.imdb_search_attributes:
                        raise BuilderValidationError(f"{self.Type} Error: {method_name} {search_method} attribute not supported")
                    elif search_attr == "sort_by":
                        new_dictionary[lower_method] = util.parse(self.Type, search_method, search_data, parent=method_name, options=imdb.sort_options)
                    elif search_attr == "title":
                        new_dictionary[lower_method] = util.parse(self.Type, search_method, search_data, parent=method_name)
                    elif search_attr == "type":
                        new_dictionary[lower_method] = util.parse(
                            self.Type,
                            search_method,
                            search_data,
                            datatype="lowerlist",
                            parent=method_name,
                            options=imdb.title_type_options,
                        )
                    elif search_attr == "topic":
                        new_dictionary[lower_method] = util.parse(
                            self.Type,
                            search_method,
                            search_data,
                            datatype="lowerlist",
                            parent=method_name,
                            options=imdb.topic_options,
                        )
                    elif search_attr == "release":
                        new_dictionary[lower_method] = util.parse(
                            self.Type,
                            search_method,
                            search_data,
                            datatype="date",
                            parent=method_name,
                            date_return="%Y-%m-%d",
                        )
                    elif search_attr == "rating":
                        new_dictionary[lower_method] = util.parse(
                            self.Type,
                            search_method,
                            search_data,
                            datatype="float",
                            parent=method_name,
                            minimum=0.1,  # type: ignore[arg-type]
                            maximum=10,
                        )
                    elif search_attr in ["votes", "imdb_top", "imdb_bottom", "popularity", "runtime"]:
                        new_dictionary[lower_method] = util.parse(self.Type, search_method, search_data, datatype="int", parent=method_name, minimum=0)
                    elif search_attr == "genre":
                        new_dictionary[lower_method] = util.parse(
                            self.Type,
                            search_method,
                            search_data,
                            datatype="lowerlist",
                            parent=method_name,
                            options=imdb.genre_options,
                        )
                    elif search_attr == "event":
                        events = []
                        for event in util.parse(self.Type, search_method, search_data, datatype="lowerlist", parent=method_name):
                            if event in imdb.event_options:
                                events.append(event)
                            else:
                                res = re.search(r"(ev\d+)", event)
                                if res:
                                    events.append(res.group(1))
                                else:
                                    raise BuilderValidationError(f"{method_name} {search_method} attribute: {search_data} must match pattern ev\\d+ e.g. ev0000292 or be one of {', '.join([e for e in imdb.event_options])}")
                        if events:
                            new_dictionary[lower_method] = events
                    elif search_attr == "interests":
                        interests = []
                        interest_options = self.config.IMDb.interest_options
                        for interest in util.parse(self.Type, search_method, search_data, datatype="lowerlist", parent=method_name):
                            if interest in interest_options:
                                interests.append(interest)
                            else:
                                res = re.search(r"(in\d+)", interest)
                                if res:
                                    interests.append(res.group(1))
                                else:
                                    raise BuilderValidationError(f"{method_name} {search_method} attribute: {search_data} must match pattern ev\\d+ e.g. in0000092 or be one of {', '.join([e for e in interest_options])}")
                        if interests:
                            new_dictionary[lower_method] = interests
                    elif search_attr == "company":
                        companies = []
                        for company in util.parse(self.Type, search_method, search_data, datatype="lowerlist", parent=method_name):
                            if company in imdb.company_options:
                                companies.append(company)
                            else:
                                res = re.search(r"(co\d+)", company)
                                if res:
                                    companies.append(res.group(1))
                                else:
                                    raise BuilderValidationError(f"{method_name} {search_method} attribute: {search_data} must match pattern co\\d+ e.g. co0098836 or be one of {', '.join([e for e in imdb.company_options])}")
                        if companies:
                            new_dictionary[lower_method] = companies
                    elif search_attr == "content_rating":
                        final_list = []
                        for content in util.get_list(search_data) or []:
                            if content:
                                final_dict = {"region": "US", "rating": None}
                                if not isinstance(content, dict):
                                    final_dict["rating"] = str(content)
                                else:
                                    if "rating" not in content or not content["rating"]:
                                        raise BuilderValidationError(f"{method_name} {search_method} attribute: rating attribute is required")
                                    final_dict["rating"] = str(content["rating"])
                                    if "region" not in content or not content["region"]:
                                        logger.warning(f"{method_name} {search_method} attribute: region attribute not found defaulting to 'US'")
                                    elif len(str(content["region"])) != 2:
                                        logger.warning(f"{method_name} {search_method} attribute: region attribute: {str(content['region'])} must be only 2 characters defaulting to 'US'")
                                    else:
                                        final_dict["region"] = str(content["region"]).upper()
                                final_list.append(final_dict)
                        if final_list:
                            new_dictionary[lower_method] = final_list
                    elif search_attr == "country":
                        countries = []
                        for country in util.parse(self.Type, search_method, search_data, datatype="upperlist", parent=method_name):
                            if country:
                                if len(str(country)) != 2:
                                    raise BuilderValidationError(f"{method_name} {search_method} attribute: {country} must be only 2 characters i.e. 'US'")
                                countries.append(str(country))
                        if countries:
                            new_dictionary[lower_method] = countries
                    elif search_attr in [
                        "keyword",
                        "language",
                        "alternate_version",
                        "crazy_credit",
                        "location",
                        "goof",
                        "plot",
                        "quote",
                        "soundtrack",
                        "trivia",
                        "character",
                    ]:
                        new_dictionary[lower_method] = util.parse(self.Type, search_method, search_data, datatype="lowerlist", parent=method_name)
                    elif search_attr == "cast":
                        casts = []
                        for cast in util.parse(self.Type, search_method, search_data, datatype="lowerlist", parent=method_name):
                            res = re.search(r"(nm\d+)", cast)
                            if res:
                                casts.append(res.group(1))
                            else:
                                raise BuilderValidationError(f"{method_name} {search_method} attribute: {search_data} must match pattern nm\\d+ e.g. nm00988366")
                        if casts:
                            new_dictionary[lower_method] = casts
                    elif search_attr == "series":
                        series = []
                        for show in util.parse(self.Type, search_method, search_data, datatype="lowerlist", parent=method_name):
                            res = re.search(r"(tt\d+)", show)
                            if res:
                                series.append(res.group(1))
                            else:
                                raise BuilderValidationError(f"{method_name} {search_method} attribute: {search_data} must match pattern tt\\d+ e.g. tt00988366")
                        if series:
                            new_dictionary[lower_method] = series
                    elif search_attr == "list":
                        lists = []
                        for new_list in util.parse(self.Type, search_method, search_data, datatype="lowerlist", parent=method_name):
                            res = re.search(r"(ls\d+)", new_list)
                            if res:
                                lists.append(res.group(1))
                            else:
                                raise BuilderValidationError(f"{method_name} {search_method} attribute: {search_data} must match pattern ls\\d+ e.g. ls000024621")
                        if lists:
                            new_dictionary[lower_method] = lists
                    elif search_attr == "adult":
                        if util.parse(self.Type, search_method, search_data, datatype="bool", parent=method_name):
                            new_dictionary[lower_method] = True
                    elif search_attr != "limit":
                        raise BuilderValidationError(f"{self.Type} Error: {method_name} {search_method} attribute not supported")
                if len(new_dictionary) > 1:
                    self.builders.append((method_name, new_dictionary))
                else:
                    raise BuilderValidationError(f"{self.Type} Error: {method_name} had no valid fields")

    def _letterboxd(self, method_name, method_data):
        if method_name.startswith("letterboxd_list"):
            letterboxd_lists = self.config.Letterboxd.validate_letterboxd_lists(self.Type, method_data, self.language)
            for letterboxd_list in letterboxd_lists:
                self.builders.append(("letterboxd_list", letterboxd_list))
            if method_name.endswith("_details"):
                self.summaries[method_name] = self.config.Letterboxd.get_list_description(letterboxd_lists[0]["url"], self.language)
        elif method_name in letterboxd.semantic_builders:
            for letterboxd_list in self.config.Letterboxd.validate_letterboxd_builder(self.Type, method_name, method_data, self.language):
                self.builders.append((method_name, letterboxd_list))
        elif method_name.startswith("letterboxd_user_films"):
            page_type = "films"
            # If method_data is a list, check for shared parameters at collection level
            if isinstance(method_data, list) and all(isinstance(item, str) for item in method_data):
                # Check if there are shared parameters in collection data
                methods = {m.lower(): m for m in self.data}
                shared_params = {}
                for param in ["min_rating", "limit", "note", "year", "sort_by", "incremental"]:
                    if param in methods:
                        param_key = methods[param]
                        if param_key in self.data:
                            shared_params[param] = self.data[param_key]
                # If we found shared params, convert list to dict format
                if shared_params:
                    method_data = {"usernames": method_data}
                    method_data.update(shared_params)
            letterboxd_pages = self.config.Letterboxd.validate_letterboxd_user_pages(self.Type, method_data, page_type, self.language)
            for letterboxd_page in letterboxd_pages:
                self.builders.append(("letterboxd_user_films", letterboxd_page))
            if method_name.endswith("_details"):
                # For user pages, we don't have a description like lists do, so we'll leave it empty
                pass
        elif method_name.startswith("letterboxd_user_reviews"):
            page_type = "reviews"
            # If method_data is a list, check for shared parameters at collection level
            if isinstance(method_data, list) and all(isinstance(item, str) for item in method_data):
                # Check if there are shared parameters in collection data
                methods = {m.lower(): m for m in self.data}
                shared_params = {}
                for param in ["min_rating", "limit", "note", "year", "sort_by", "incremental"]:
                    if param in methods:
                        param_key = methods[param]
                        if param_key in self.data:
                            shared_params[param] = self.data[param_key]
                # If we found shared params, convert list to dict format
                if shared_params:
                    method_data = {"usernames": method_data}
                    method_data.update(shared_params)
            letterboxd_pages = self.config.Letterboxd.validate_letterboxd_user_pages(self.Type, method_data, page_type, self.language)
            for letterboxd_page in letterboxd_pages:
                self.builders.append(("letterboxd_user_reviews", letterboxd_page))
            if method_name.endswith("_details"):
                # For user pages, we don't have a description like lists do, so we'll leave it empty
                pass

    def _mal(self, method_name, method_data):
        if method_name == "mal_id":
            for mal_id in util.get_int_list(method_data, "MyAnimeList ID"):
                self.builders.append((method_name, mal_id))
        elif method_name in [
            "mal_all",
            "mal_airing",
            "mal_upcoming",
            "mal_tv",
            "mal_ova",
            "mal_movie",
            "mal_special",
            "mal_popular",
            "mal_favorite",
            "mal_suggested",
        ]:
            self.builders.append(
                (
                    method_name,
                    util.parse(
                        self.Type,
                        method_name,
                        method_data,
                        datatype="int",
                        default=10,
                        maximum=100 if method_name == "mal_suggested" else 500,
                    ),
                )
            )
        elif method_name in ["mal_season", "mal_userlist", "mal_search"]:
            for dict_data in util.parse(self.Type, method_name, method_data, datatype="listdict"):
                dict_methods = {dm.lower(): dm for dm in dict_data}
                if method_name == "mal_season":
                    if self.current_time.month in [1, 2, 3]:
                        default_season = "winter"
                    elif self.current_time.month in [4, 5, 6]:
                        default_season = "spring"
                    elif self.current_time.month in [7, 8, 9]:
                        default_season = "summer"
                    else:
                        default_season = "fall"
                    season = util.parse(
                        self.Type,
                        "season",
                        dict_data,
                        methods=dict_methods,
                        parent=method_name,
                        default=default_season,
                        options=util.seasons,
                    )
                    if season == "current":
                        season = default_season
                    self.builders.append(
                        (
                            method_name,
                            {
                                "season": season,
                                "sort_by": util.parse(
                                    self.Type,
                                    "sort_by",
                                    dict_data,
                                    methods=dict_methods,
                                    parent=method_name,
                                    default="members",
                                    options=mal.season_sort_options,
                                    translation=mal.season_sort_translation,
                                ),
                                "year": util.parse(
                                    self.Type,
                                    "year",
                                    dict_data,
                                    datatype="int",
                                    methods=dict_methods,
                                    default=self.current_year,
                                    parent=method_name,
                                    minimum=1917,
                                    maximum=self.current_year + 1,
                                ),
                                "limit": util.parse(
                                    self.Type,
                                    "limit",
                                    dict_data,
                                    datatype="int",
                                    methods=dict_methods,
                                    default=100,
                                    parent=method_name,
                                    maximum=500,
                                ),
                                "starting_only": util.parse(
                                    self.Type,
                                    "starting_only",
                                    dict_data,
                                    datatype="bool",
                                    methods=dict_methods,
                                    default=False,
                                    parent=method_name,
                                ),
                            },
                        )
                    )
                elif method_name == "mal_userlist":
                    self.builders.append(
                        (
                            method_name,
                            {
                                "username": util.parse(self.Type, "username", dict_data, methods=dict_methods, parent=method_name),
                                "status": util.parse(
                                    self.Type,
                                    "status",
                                    dict_data,
                                    methods=dict_methods,
                                    parent=method_name,
                                    default="all",
                                    options=mal.userlist_status,
                                ),
                                "sort_by": util.parse(
                                    self.Type,
                                    "sort_by",
                                    dict_data,
                                    methods=dict_methods,
                                    parent=method_name,
                                    default="score",
                                    options=mal.userlist_sort_options,
                                    translation=mal.userlist_sort_translation,
                                ),
                                "limit": util.parse(
                                    self.Type,
                                    "limit",
                                    dict_data,
                                    datatype="int",
                                    methods=dict_methods,
                                    default=100,
                                    parent=method_name,
                                    maximum=1000,
                                ),
                            },
                        )
                    )
                elif method_name == "mal_search":
                    final_attributes = {}
                    final_text = "MyAnimeList Search"
                    if "sort_by" in dict_methods:
                        sort = util.parse(
                            self.Type,
                            "sort_by",
                            dict_data,
                            methods=dict_methods,
                            parent=method_name,
                            options=mal.search_combos,
                        )
                        sort_type, sort_direction = sort.split(".")
                        final_text += f"\nSorted By: {sort}"
                        final_attributes["order_by"] = sort_type
                        final_attributes["sort"] = sort_direction
                    limit = 0
                    if "limit" in dict_methods:
                        limit = util.parse(
                            self.Type,
                            "limit",
                            dict_data,
                            datatype="int",
                            default=0,
                            methods=dict_methods,
                            parent=method_name,
                        )
                        final_text += f"\nLimit: {limit if limit else 'None'}"
                    if "query" in dict_methods:
                        final_attributes["q"] = util.parse(self.Type, "query", dict_data, methods=dict_methods, parent=method_name)
                        final_text += f"\nQuery: {final_attributes['q']}"
                    if "prefix" in dict_methods:
                        final_attributes["letter"] = util.parse(self.Type, "prefix", dict_data, methods=dict_methods, parent=method_name)
                        final_text += f"\nPrefix: {final_attributes['letter']}"
                    if "type" in dict_methods:
                        final_attributes["type"] = util.parse(
                            self.Type,
                            "type",
                            dict_data,
                            methods=dict_methods,
                            parent=method_name,
                            options=mal.search_types,
                        )
                        final_text += f"\nType: {final_attributes['type']}"
                    if "status" in dict_methods:
                        final_attributes["status"] = util.parse(
                            self.Type,
                            "status",
                            dict_data,
                            methods=dict_methods,
                            parent=method_name,
                            options=mal.search_status,
                        )
                        final_text += f"\nStatus: {final_attributes['status']}"
                    if "genre" in dict_methods:
                        genre_str = str(util.parse(self.Type, "genre", dict_data, methods=dict_methods, parent=method_name))
                        out_text, out_ints = util.parse_and_or(self.Type, "Genre", genre_str, self.config.MyAnimeList.genres)
                        final_text += f"\nGenre: {out_text}"
                        final_attributes["genres"] = out_ints
                    if "genre.not" in dict_methods:
                        genre_str = str(util.parse(self.Type, "genre.not", dict_data, methods=dict_methods, parent=method_name))
                        out_text, out_ints = util.parse_and_or(self.Type, "Genre", genre_str, self.config.MyAnimeList.genres)
                        final_text += f"\nNot Genre: {out_text}"
                        final_attributes["genres_exclude"] = out_ints
                    if "studio" in dict_methods:
                        studio_str = str(util.parse(self.Type, "studio", dict_data, methods=dict_methods, parent=method_name))
                        out_text, out_ints = util.parse_and_or(self.Type, "Studio", studio_str, self.config.MyAnimeList.studios)
                        final_text += f"\nStudio: {out_text}"
                        final_attributes["producers"] = out_ints
                    if "content_rating" in dict_methods:
                        final_attributes["rating"] = util.parse(
                            self.Type,
                            "content_rating",
                            dict_data,
                            methods=dict_methods,
                            parent=method_name,
                            options=mal.search_ratings,
                        )
                        final_text += f"\nContent Rating: {final_attributes['rating']}"
                    if "score.gte" in dict_methods:
                        final_attributes["min_score"] = util.parse(
                            self.Type,
                            "score.gte",
                            dict_data,
                            datatype="float",
                            methods=dict_methods,
                            parent=method_name,
                            minimum=0,
                            maximum=10,
                        )
                        final_text += f"\nScore Greater Than or Equal: {final_attributes['min_score']}"
                    elif "score.gt" in dict_methods:
                        original_score = util.parse(
                            self.Type,
                            "score.gt",
                            dict_data,
                            datatype="float",
                            methods=dict_methods,
                            parent=method_name,
                            minimum=0,
                            maximum=10,
                        )
                        final_attributes["min_score"] = original_score + 0.01
                        final_text += f"\nScore Greater Than: {original_score}"
                    if "score.lte" in dict_methods:
                        final_attributes["max_score"] = util.parse(
                            self.Type,
                            "score.lte",
                            dict_data,
                            datatype="float",
                            methods=dict_methods,
                            parent=method_name,
                            minimum=0,
                            maximum=10,
                        )
                        final_text += f"\nScore Less Than or Equal: {final_attributes['max_score']}"
                    elif "score.lt" in dict_methods:
                        original_score = util.parse(
                            self.Type,
                            "score.lt",
                            dict_data,
                            datatype="float",
                            methods=dict_methods,
                            parent=method_name,
                            minimum=0,
                            maximum=10,
                        )
                        final_attributes["max_score"] = original_score - 0.01
                        final_text += f"\nScore Less Than: {original_score}"
                    if "min_score" in final_attributes and "max_score" in final_attributes and final_attributes["max_score"] <= final_attributes["min_score"]:
                        raise BuilderValidationError(f"{self.Type} Error: mal_search score.lte/score.lt attribute must be greater than score.gte/score.gt")
                    if "sfw" in dict_methods:
                        sfw = util.parse(self.Type, "sfw", dict_data, datatype="bool", methods=dict_methods, parent=method_name)
                        if sfw:
                            final_attributes["sfw"] = 1
                            final_text += f"\nSafe for Work: {final_attributes['sfw']}"
                    if not final_attributes:
                        raise BuilderValidationError(f"{self.Type} Error: no mal_search attributes found")
                    self.builders.append((method_name, (final_attributes, final_text, limit)))
        elif method_name in ["mal_genre", "mal_studio"]:
            logger.warning(f"Config Warning: {method_name} will run as a mal_search")
            item_list = util.parse(self.Type, method_name[4:], method_data, datatype="commalist")
            all_items = self.config.MyAnimeList.genres if method_name == "mal_genre" else self.config.MyAnimeList.studios
            final_items = [str(all_items[i]) for i in item_list if i in all_items]
            final_text = f"MyAnimeList Search\n{method_name[4:].capitalize()}: {' or '.join([str(all_items[i]) for i in final_items])}"
            self.builders.append(
                (
                    "mal_search",
                    ({"genres" if method_name == "mal_genre" else "producers": ",".join(final_items)}, final_text, 0),
                )
            )

    def _mojo(self, method_name, method_data):
        for dict_data in util.parse(self.Type, method_name, method_data, datatype="listdict"):
            dict_methods = {dm.lower(): dm for dm in dict_data}
            final = {}
            if method_name == "mojo_record":
                final["chart"] = util.parse(self.Type, "chart", dict_data, methods=dict_methods, parent=method_name, options=mojo.top_options)
            elif method_name == "mojo_world":
                if "year" not in dict_methods:
                    raise BuilderValidationError(f"{self.Type} Error: {method_name} year attribute not found")
                og_year = dict_data[dict_methods["year"]]
                if not og_year:
                    raise BuilderValidationError(f"{self.Type} Error: {method_name} year attribute is blank")
                if og_year == "current":
                    final["year"] = str(self.current_year)  # noqa
                elif str(og_year).startswith("current-"):
                    try:
                        final["year"] = str(self.current_year - int(og_year.split("-")[1]))  # noqa
                        if final["year"] not in mojo.year_options:
                            raise BuilderValidationError(f"{self.Type} Error: {method_name} year attribute final value must be 1977 or greater: {og_year}")
                    except ValueError:
                        raise BuilderValidationError(f"{self.Type} Error: {method_name} year attribute invalid: {og_year}")
                else:
                    final["year"] = util.parse(
                        self.Type,
                        "year",
                        dict_data,
                        methods=dict_methods,
                        parent=method_name,
                        options=mojo.year_options,
                    )
            elif method_name == "mojo_all_time":
                final["chart"] = util.parse(self.Type, "chart", dict_data, methods=dict_methods, parent=method_name, options=mojo.chart_options)
                final["content_rating_filter"] = (
                    util.parse(
                        self.Type,
                        "content_rating_filter",
                        dict_data,
                        methods=dict_methods,
                        parent=method_name,
                        options=mojo.content_rating_options,
                    )
                    if "content_rating_filter" in dict_methods
                    else None
                )
            elif method_name == "mojo_never":
                final["chart"] = util.parse(
                    self.Type,
                    "chart",
                    dict_data,
                    methods=dict_methods,
                    parent=method_name,
                    default="domestic",
                    options=self.config.BoxOfficeMojo.never_options,
                )
                final["never"] = (
                    str(
                        util.parse(
                            self.Type,
                            "never",
                            dict_data,
                            methods=dict_methods,
                            parent=method_name,
                            default="1",
                            options=mojo.never_in_options,
                        )
                    )
                    if "never" in dict_methods
                    else "1"
                )
            elif method_name in ["mojo_domestic", "mojo_international"]:
                dome = method_name == "mojo_domestic"
                final["range"] = util.parse(
                    self.Type,
                    "range",
                    dict_data,
                    methods=dict_methods,
                    parent=method_name,
                    options=mojo.dome_range_options if dome else mojo.intl_range_options,
                ).lower()
                if not dome:
                    final["chart"] = util.parse(
                        self.Type,
                        "chart",
                        dict_data,
                        methods=dict_methods,
                        parent=method_name,
                        default="international",
                        options=self.config.BoxOfficeMojo.intl_options,
                    )
                chart_date = self.current_time
                year_is_current = False
                if final["range"] != "daily":
                    _m = "range_data" if final["range"] == "yearly" and "year" not in dict_methods and "range_data" in dict_methods else "year"
                    if _m not in dict_methods:
                        raise BuilderValidationError(f"{self.Type} Error: {method_name} {_m} attribute not found")
                    og_year = dict_data[dict_methods[_m]]
                    if not og_year:
                        raise BuilderValidationError(f"{self.Type} Error: {method_name} {_m} attribute is blank")
                    year_text = str(og_year).strip().lower()
                    if year_text.startswith("current-"):
                        try:
                            chart_date = self.current_time - relativedelta(years=int(year_text.split("-")[1]))
                        except (ValueError, OverflowError):
                            raise BuilderValidationError(f"{self.Type} Error: {method_name} {_m} attribute invalid: {og_year}")
                    else:
                        _y = str(
                            util.parse(
                                self.Type,
                                _m,
                                dict_data,
                                methods=dict_methods,
                                parent=method_name,
                                default="current",
                                options=mojo.year_options,
                            )
                        ).lower()
                        year_is_current = _y == "current"
                        if not year_is_current:
                            chart_date = self.current_time - relativedelta(years=self.current_time.year - int(_y))
                if final["range"] != "yearly":
                    if "range_data" not in dict_methods:
                        raise BuilderValidationError(f"{self.Type} Error: {method_name} range_data attribute not found")
                    og_data = dict_data[dict_methods["range_data"]]
                    if not og_data:
                        raise BuilderValidationError(f"{self.Type} Error: {method_name} range_data attribute is blank")
                    period = str(og_data).strip().lower()

                    if final["range"] == "holiday":
                        final["range_data"] = util.parse(
                            self.Type,
                            "range_data",
                            dict_data,
                            methods=dict_methods,
                            parent=method_name,
                            options=mojo.holiday_options,
                        ).lower()
                    elif final["range"] == "daily":
                        if period.startswith(("current", "today")):
                            offset = re.fullmatch(r"(?:current|today)(?:\s*-\s*([0-9]+))?", period)
                            try:
                                if offset is None:
                                    raise ValueError
                                final["range_data"] = datetime.strftime(self.current_time - timedelta(days=int(offset.group(1) or 0)), "%Y-%m-%d")  # noqa
                            except (ValueError, OverflowError):
                                raise BuilderValidationError(f"{self.Type} Error: {method_name} range_data attribute invalid: {og_data}")
                        else:
                            try:
                                final["range_data"] = util.validate_date(re.sub(r"^(\d{1,2})-(\d{1,2})-(\d{4})$", r"\1/\2/\3", period), return_as="%Y-%m-%d")
                            except Failed:
                                final["range_data"] = datetime.strftime(self.current_time, "%Y-%m-%d")  # noqa
                                logger.warning(f"{self.Type} Warning: {method_name} range_data attribute {og_data} must match pattern MM-DD-YYYY, MM/DD/YYYY, or YYYY-MM-DD (e.g. 12-25-2020) using {final['range_data']} as default")
                    elif final["range"] in ["weekend", "weekly"]:
                        if period.startswith("current-"):
                            try:
                                final_date = chart_date - timedelta(weeks=int(period.split("-")[1]))
                                final_iso = final_date.isocalendar()
                                final["range_data"] = final_iso.week
                                final["year"] = final_iso.year
                            except (ValueError, OverflowError):
                                raise BuilderValidationError(f"{self.Type} Error: {method_name} range_data attribute invalid: {og_data}")
                        else:
                            _v = str(
                                util.parse(
                                    self.Type,
                                    "range_data",
                                    dict_data,
                                    methods=dict_methods,
                                    parent=method_name,
                                    default="current",
                                    options=["current"] + [str(i) for i in range(1, 54)],
                                )
                            ).lower()
                            current_iso = chart_date.isocalendar()
                            if _v == "current":
                                final["range_data"] = current_iso.week
                                final["year"] = current_iso.year
                            else:
                                final["range_data"] = int(_v)
                                # In early January the ISO year can still be last year, and the new year has no charts yet
                                final["year"] = min(chart_date.year, current_iso.year) if year_is_current else chart_date.year
                    elif final["range"] == "monthly":
                        if period.startswith("current-"):
                            try:
                                final_date = chart_date - relativedelta(months=int(period.split("-")[1]))
                                final["range_data"] = util.pretty_months[final_date.month].lower()
                                final["year"] = final_date.year
                            except (ValueError, OverflowError):
                                raise BuilderValidationError(f"{self.Type} Error: {method_name} range_data attribute invalid: {og_data}")
                        else:
                            _v = str(
                                util.parse(
                                    self.Type,
                                    "range_data",
                                    dict_data,
                                    methods=dict_methods,
                                    parent=method_name,
                                    default="current",
                                    options=["current"] + [k for k in util.lower_months],
                                )
                            ).lower()
                            final["range_data"] = util.pretty_months[chart_date.month].lower() if _v == "current" else _v
                    elif final["range"] == "quarterly":
                        if period.startswith("current-"):
                            try:
                                final_date = chart_date - relativedelta(months=int(period.split("-")[1]) * 3)
                                final["range_data"] = mojo.quarters[final_date.month]
                                final["year"] = final_date.year
                            except (ValueError, OverflowError):
                                raise BuilderValidationError(f"{self.Type} Error: {method_name} range_data attribute invalid: {og_data}")
                        else:
                            _v = str(
                                util.parse(
                                    self.Type,
                                    "range_data",
                                    dict_data,
                                    methods=dict_methods,
                                    parent=method_name,
                                    default="current",
                                    options=mojo.quarter_options,
                                )
                            ).lower()
                            final["range_data"] = mojo.quarters[chart_date.month] if _v == "current" else _v
                    elif final["range"] == "season":
                        _v = str(
                            util.parse(
                                self.Type,
                                "range_data",
                                dict_data,
                                methods=dict_methods,
                                parent=method_name,
                                default="current",
                                options=mojo.season_options,
                            )
                        ).lower()
                        final["range_data"] = mojo.seasons[chart_date.month] if _v == "current" else _v
                else:
                    final["range_data"] = chart_date.year
                if "year" not in final:
                    final["year"] = chart_date.year
                if final["year"] < 1977:
                    raise BuilderValidationError(f"{self.Type} Error: {method_name} attribute final date value must be on year 1977 or greater: {final['year']}")

            final["limit"] = (
                util.parse(
                    self.Type,
                    "limit",
                    dict_data,
                    methods=dict_methods,
                    parent=method_name,
                    default=0,
                    datatype="int",
                    maximum=1000,
                )
                if "limit" in dict_methods
                else 0
            )
            self.builders.append((method_name, final))

    def _plex(self, method_name, method_data):
        if method_name in native_all_builders:
            expected = method_name.removesuffix("_all")
            actual = getattr(getattr(self.library, "server", None), "type_name", "plex")
            if actual != expected:
                raise BuilderValidationError(f"{self.Type} Error: {method_name} requires a {expected} library; this library uses {actual}")
            method_name = "library_all"
        if method_name in ["plex_id", "plex_rating_key"]:
            values = util.get_list(method_data, split=False, return_none=False)
            if not values:
                raise BuilderValidationError(f"{self.Type} Error: {method_name} attribute is blank")
            normalized = []
            for value in values:
                value = str(value).strip().lower()
                if method_name == "plex_rating_key":
                    if not value.isdigit():
                        raise BuilderValidationError(f"{self.Type} Error: {method_name} attribute must be a numeric Plex rating key: {value}")
                    normalized.append(int(value))
                elif textfile.plex_guid_pattern.match(value) or textfile.plex_id_pattern.match(value):
                    normalized.append(value)
                else:
                    raise BuilderValidationError(f"{self.Type} Error: {method_name} attribute must be a Plex metadata ID or GUID: {value}")
            self.builders.append((method_name, normalized))
        elif method_name in ["library_all", "library_pilots"]:
            self.builders.append((method_name, self.builder_level))
        elif method_name in ("plex_watchlist", "server_watchlist"):
            if method_data not in plex.watchlist_sorts:
                logger.warning(f"{self.Type} Warning: Watchlist sort: {method_data} invalid defaulting to added.asc")
            self.builders.append((method_name, method_data if method_data in plex.watchlist_sorts else "added.asc"))
        elif method_name in ["library_search", "plex_collectionless"]:
            for dict_data in util.parse(self.Type, method_name, method_data, datatype="listdict"):
                dict_methods = {dm.lower(): dm for dm in dict_data}
                if method_name == "library_search":
                    try:
                        built = self.build_filter("library_search", dict_data) if self.music_playlist or not self.playlist else dict_data
                        self.builders.append((method_name, self._roll_up_local_search(self.builder_level, built)))
                    except FilterFailed as e:
                        if self.ignore_blank_results:
                            raise
                        else:
                            raise Failed(str(e))
                elif method_name == "plex_collectionless":
                    prefix_list = util.parse(self.Type, "exclude_prefix", dict_data, datatype="list", methods=dict_methods) if "exclude_prefix" in dict_methods else []
                    exact_list = util.parse(self.Type, "exclude", dict_data, datatype="list", methods=dict_methods) if "exclude" in dict_methods else []
                    if len(prefix_list) == 0 and len(exact_list) == 0:
                        raise BuilderValidationError(f"{self.Type} Error: you must have at least one exclusion")
                    exact_list.append(self.name)
                    self.builders.append((method_name, {"exclude_prefix": prefix_list, "exclude": exact_list}))
        else:
            try:
                self.builders.append(("library_search", self.build_filter("library_search", {"any": {method_name: method_data}})))
            except FilterFailed as e:
                if self.ignore_blank_results:
                    raise
                else:
                    raise Failed(str(e))

    def _stevenlu(self, method_name, method_data):
        if method_name == "stevenlu_popular":
            self.builders.append((method_name, util.parse(self.Type, method_name, method_data, "bool")))

    def _textfile(self, method_name, method_data):
        if method_name == "text_file":
            text_file_paths = self.config.TextFile.validate_file(method_data)
            self.builders.append((method_name, text_file_paths[0] if len(text_file_paths) == 1 else text_file_paths))
        elif method_name == "text":
            self.builders.append((method_name, self.config.TextFile.validate_text(method_data)))

    def _trackfile(self, method_name, method_data):
        if self.builder_level != "track":
            raise BuilderValidationError(f"{self.Type} Error: {method_name} only supports track-level collections")
        paths = trackfile.validate_file(method_data)
        self.builders.append((method_name, paths[0] if len(paths) == 1 else paths))

    def _mdblist(self, method_name, method_data):
        if method_name == "mdblist_streaming":
            self.builders.append((method_name, self.config.MDBList.validate_mdblist_streaming(self.Type, method_data)))
        elif method_name == "mdblist_watchlist":
            self.builders.append((method_name, self.config.MDBList.validate_mdblist_watchlist(self.Type, method_data)))
        elif method_name == "mdblist_userlist":
            for userlist in self.config.MDBList.validate_mdblist_userlist(self.Type, method_data):
                self.builders.append((method_name, userlist))
        else:
            mdb_lists = self.config.MDBList.validate_mdblist_lists(self.Type, method_data)
            for mdb_dict in mdb_lists:
                self.builders.append(("mdblist_list", mdb_dict))
            if method_name == "mdblist_list_details" and mdb_lists:
                try:
                    description = self.config.MDBList.list_description(mdb_lists[0])
                    if description:
                        self.summaries[method_name] = description
                except mdblist.MDBListLimitReached:
                    raise
                except Failed as e:
                    logger.error(f"MDBList Error: List description not found: {e}")

    def _simkl(self, method_name, method_data):
        self.builders.append((method_name, self.config.Simkl.validate_simkl_dict(self.Type, method_name, method_data)))

    def _tautulli(self, method_name, method_data):
        tautulli.require_plex(self.library)
        for dict_data in util.parse(self.Type, method_name, method_data, datatype="listdict"):
            dict_methods = {dm.lower(): dm for dm in dict_data}
            final_dict = {
                "list_type": tautulli.builder_types[method_name],
                "list_days": util.parse(
                    self.Type,
                    "list_days",
                    dict_data,
                    datatype="int",
                    methods=dict_methods,
                    default=30,
                    parent=method_name,
                ),
                "list_size": util.parse(
                    self.Type,
                    "list_size",
                    dict_data,
                    datatype="int",
                    methods=dict_methods,
                    default=10,
                    parent=method_name,
                ),
                "list_minimum": (
                    util.parse(
                        self.Type,
                        "list_minimum",
                        dict_data,
                        datatype="int",
                        methods=dict_methods,
                        minimum=0,
                        default=0,
                        parent=method_name,
                    )
                    if "list_minimum" in dict_methods
                    else 0
                ),
                "builder_level": ("track" if self.playlist else self.builder_level) if self.library.is_music else None,
            }
            buff = final_dict["list_size"] * 3
            if self.library.Tautulli.has_section:
                buff = 0
            elif "list_buffer" in dict_methods:
                buff = util.parse(
                    self.Type,
                    "list_buffer",
                    dict_data,
                    datatype="int",
                    methods=dict_methods,
                    default=buff,
                    parent=method_name,
                )
            final_dict["list_buffer"] = buff
            self.builders.append((method_name, final_dict))

    def _tracearr(self, method_name, method_data):
        for dict_data in util.parse(self.Type, method_name, method_data, datatype="listdict"):
            dict_methods = {dm.lower(): dm for dm in dict_data}
            list_type = method_name.replace("tracearr_", "", 1)
            if list_type == "watched_media":
                final_dict = {
                    "list_type": list_type,
                    "list_size": util.parse(self.Type, "list_size", dict_data, datatype="int", methods=dict_methods, minimum=1, default=10, parent=method_name),
                    "list_days": util.parse(self.Type, "list_days", dict_data, datatype="int", methods=dict_methods, minimum=1, parent=method_name) if "list_days" in dict_methods else None,
                    "min_state": util.parse(self.Type, "min_state", dict_data, methods=dict_methods, options=tracearr.watched_states, default="watched", parent=method_name),
                    "user": util.parse(self.Type, "user", dict_data, methods=dict_methods, parent=method_name) if "user" in dict_methods else None,
                    "builder_level": self.builder_level,
                }
                self.builders.append((method_name, final_dict))
                continue
            final_dict = {
                "list_type": list_type,
                "list_days": util.parse(
                    self.Type,
                    "list_days",
                    dict_data,
                    datatype="int",
                    methods=dict_methods,
                    minimum=1,
                    default=30,
                    parent=method_name,
                ),
                "list_size": util.parse(
                    self.Type,
                    "list_size",
                    dict_data,
                    datatype="int",
                    methods=dict_methods,
                    minimum=1,
                    default=10,
                    parent=method_name,
                ),
                "list_minimum": util.parse(
                    self.Type,
                    "list_minimum",
                    dict_data,
                    datatype="int",
                    methods=dict_methods,
                    minimum=0,
                    default=0,
                    parent=method_name,
                ),
            }
            optional_attributes = {
                "user": {},
                "watched": {"datatype": "bool"},
                "transcode": {"datatype": "bool"},
                "video_decision": {"options": tracearr.decisions},
                "audio_decision": {"options": tracearr.decisions},
                "transcode_reason": {},
                "subtitle_decision": {},
                "platform": {},
                "device": {},
                "resolution": {},
                "source_video_codec": {},
                "source_audio_codec": {},
                "genre": {},
            }
            for attribute, parse_options in optional_attributes.items():
                final_dict[attribute] = util.parse(self.Type, attribute, dict_data, methods=dict_methods, parent=method_name, **parse_options) if attribute in dict_methods else None
            final_dict["minimum_progress"] = (
                util.parse(self.Type, "minimum_progress", dict_data, datatype="float", methods=dict_methods, minimum=0, maximum=100, parent=method_name) if "minimum_progress" in dict_methods else 1 if list_type == "in_progress" else None
            )
            final_dict["maximum_progress"] = (
                util.parse(self.Type, "maximum_progress", dict_data, datatype="float", methods=dict_methods, minimum=0, maximum=100, parent=method_name) if "maximum_progress" in dict_methods else 84 if list_type == "in_progress" else None
            )
            if final_dict["minimum_progress"] is not None and final_dict["maximum_progress"] is not None and final_dict["minimum_progress"] > final_dict["maximum_progress"]:
                raise Failed(f"{self.Type} Error: {method_name} minimum_progress cannot be greater than maximum_progress")
            if list_type == "in_progress":
                if not final_dict["user"]:
                    raise Failed(f"{self.Type} Error: {method_name} requires user")
                final_dict["watched"] = False
            self.builders.append((method_name, final_dict))

    def _tmdb(self, method_name, method_data):
        if method_name == "tmdb_discover":
            for dict_data in util.parse(self.Type, method_name, method_data, datatype="listdict"):
                dict_methods = {dm.lower(): dm for dm in dict_data}
                new_dictionary = {
                    "limit": util.parse(
                        self.Type,
                        "limit",
                        dict_data,
                        datatype="int",
                        methods=dict_methods,
                        minimum=0,
                        default=100,
                        parent=method_name,
                    )
                }
                for discover_method, discover_data in dict_data.items():
                    lower_method = str(discover_method).lower()
                    discover_attr, modifier = os.path.splitext(lower_method)
                    if discover_data is None:
                        raise BuilderValidationError(f"{self.Type} Error: {method_name} {discover_method} attribute is blank")
                    elif discover_method.lower() not in tmdb.discover_all:
                        raise BuilderValidationError(f"{self.Type} Error: {method_name} {discover_method} attribute not supported")
                    elif self.library.is_movie and discover_attr in tmdb.discover_tv_only:
                        raise BuilderValidationError(f"{self.Type} Error: {method_name} {discover_method} attribute only works for show libraries")
                    elif self.library.is_show and discover_attr in tmdb.discover_movie_only:
                        raise BuilderValidationError(f"{self.Type} Error: {method_name} {discover_method} attribute only works for movie libraries")
                    elif discover_attr == "region":
                        new_dictionary[discover_attr] = util.parse(
                            self.Type,
                            discover_method,
                            discover_data.upper(),
                            parent=method_name,
                            regex=("^[A-Z]{2}$", "US"),
                        )
                    elif discover_attr == "sort_by":
                        options = discover_movie_sort_options if self.library.is_movie else discover_tv_sort_options
                        new_dictionary[lower_method] = util.parse(self.Type, discover_method, discover_data, parent=method_name, options=options)
                    elif discover_attr == "certification_country":
                        if "certification" in dict_data or "certification.lte" in dict_data or "certification.gte" in dict_data:
                            new_dictionary[lower_method] = discover_data
                        else:
                            raise BuilderValidationError(f"{self.Type} Error: {method_name} {discover_attr} attribute: must be used with either certification, certification.lte, or certification.gte")
                    elif discover_attr == "certification":
                        if "certification_country" in dict_data:
                            new_dictionary[lower_method] = discover_data
                        else:
                            raise BuilderValidationError(f"{self.Type} Error: {method_name} {discover_method} attribute: must be used with certification_country")
                    elif discover_attr == "watch_region":
                        if "with_watch_providers" in dict_data or "without_watch_providers" in dict_data or "with_watch_monetization_types" in dict_data:
                            new_dictionary[lower_method] = discover_data.upper()
                        else:
                            raise BuilderValidationError(f"{self.Type} Error: {method_name} {discover_method} attribute: must be used with either with_watch_providers, without_watch_providers, or with_watch_monetization_types")
                    elif discover_attr == "with_watch_monetization_types":
                        if "watch_region" in dict_data:
                            new_dictionary[lower_method] = discover_data
                        else:
                            raise BuilderValidationError(f"{self.Type} Error: {method_name} {discover_method} attribute: must be used with watch_region")
                    elif discover_attr in tmdb.discover_booleans:
                        new_dictionary[lower_method] = util.parse(self.Type, discover_method, discover_data, datatype="bool", parent=method_name)
                    elif discover_attr == "vote_average":
                        new_dictionary[lower_method] = util.parse(self.Type, discover_method, discover_data, datatype="float", parent=method_name)
                    elif discover_attr == "with_status":
                        new_dictionary[lower_method] = util.parse(
                            self.Type,
                            discover_method,
                            discover_data,
                            datatype="int",
                            parent=method_name,
                            minimum=0,
                            maximum=5,
                        )
                    elif discover_attr == "with_type":
                        new_dictionary[lower_method] = util.parse(
                            self.Type,
                            discover_method,
                            discover_data,
                            datatype="int",
                            parent=method_name,
                            minimum=0,
                            maximum=6,
                        )
                    elif discover_attr in tmdb.discover_dates:
                        new_dictionary[lower_method] = util.parse(
                            self.Type,
                            discover_method,
                            discover_data,
                            datatype="date",
                            parent=method_name,
                            date_return="%m/%d/%Y",
                        )
                    elif discover_attr in tmdb.discover_years:
                        new_dictionary[lower_method] = util.parse(
                            self.Type,
                            discover_method,
                            discover_data,
                            datatype="int",
                            parent=method_name,
                            minimum=1800,
                            maximum=self.current_year + 1,
                        )
                    elif discover_attr in tmdb.discover_ints:
                        new_dictionary[lower_method] = util.parse(self.Type, discover_method, discover_data, datatype="int", parent=method_name)
                    elif discover_attr in tmdb.discover_strings:
                        new_dictionary[lower_method] = discover_data
                    elif discover_attr != "limit":
                        raise BuilderValidationError(f"{self.Type} Error: {method_name} {discover_method} attribute not supported")
                if len(new_dictionary) > 1:
                    self.builders.append((method_name, new_dictionary))
                else:
                    raise BuilderValidationError(f"{self.Type} Error: {method_name} had no valid fields")
        elif method_name in tmdb.int_builders:
            self.builders.append((method_name, util.parse(self.Type, method_name, method_data, datatype="int", default=10)))
        else:
            cached_collection_ids = getattr(self, "cached_tmdb_collection_ids", None) if method_name.startswith("tmdb_collection") else None
            if cached_collection_ids:
                values = self.config.TMDb.validate_tmdb_ids(method_data, method_name, cached_collection_ids=cached_collection_ids)
            else:
                values = self.config.TMDb.validate_tmdb_ids(method_data, method_name)
            if method_name in tmdb.details_builders:
                if method_name.startswith(("tmdb_collection", "tmdb_movie", "tmdb_show")):
                    item = self.config.TMDb.get_movie_show_or_collection(values[0], self.library.is_movie)
                    if item.overview:
                        self.summaries[method_name] = item.overview
                    if item.backdrop_url:
                        self.backgrounds[method_name] = item.backdrop_url
                    if item.poster_url:
                        self.posters[method_name] = item.poster_url
                elif method_name.startswith(("tmdb_actor", "tmdb_crew", "tmdb_director", "tmdb_producer", "tmdb_writer")):
                    item = self.config.TMDb.get_person(values[0])
                    if item.biography:
                        self.summaries[method_name] = item.biography
                    if item.profile_path:
                        self.posters[method_name] = item.profile_url
                elif method_name.startswith("tmdb_list"):
                    item = self.config.TMDb.get_list(values[0])
                    if item.description:
                        self.summaries[method_name] = item.description
                    if item.poster_url:
                        self.posters[method_name] = item.poster_url
            for value in values:
                self.builders.append((method_name[:-8] if method_name in tmdb.details_builders else method_name, value))

    def _sync_to_mdb_list(self, method_data):
        if isinstance(method_data, dict):
            name = method_data.get("name")
            mode = str(method_data.get("mode", "sync")).lower()
        else:
            name, mode = method_data, "sync"
        if not name:
            raise BuilderValidationError(f"{self.Type} Error: sync_to_mdb_list requires a name")
        if mode not in ("sync", "append"):
            raise BuilderValidationError(f"{self.Type} Error: sync_to_mdb_list mode must be sync or append")
        self.sync_to_mdb_list = {"name": str(name), "mode": mode}

    def _list_export(self, method_data):
        if not isinstance(method_data, dict):
            raise BuilderValidationError(f"{self.Type} Error: list_export requires source, name, and optional mode")
        unknown = set(method_data) - {"source", "name", "mode"}
        if unknown:
            raise BuilderValidationError(f"{self.Type} Error: list_export has unknown attributes: {', '.join(sorted(unknown))}")
        source = str(method_data.get("source") or "").strip().lower()
        name = method_data.get("name")
        mode = str(method_data.get("mode", "sync")).strip().lower()
        if source not in ("mdblist", "flicklist", "wetrakr", "tmdb", "floppy"):
            raise BuilderValidationError(f"{self.Type} Error: list_export source must be mdblist, flicklist, wetrakr, tmdb, or floppy")
        if isinstance(name, bool) or not isinstance(name, (str, int)) or not str(name).strip():
            raise BuilderValidationError(f"{self.Type} Error: list_export name must be a list name or id")
        if mode not in ("sync", "append"):
            raise BuilderValidationError(f"{self.Type} Error: list_export mode must be sync or append")
        if getattr(self.config, {"mdblist": "MDBList", "flicklist": "FlickList", "wetrakr": "WeTrakr", "tmdb": "TMDb", "floppy": "Floppy"}[source], None) is None:
            raise ServiceError(f"{self.Type} Error: list_export source {source} is not configured")
        self.list_export = {"source": source, "name": name, "mode": mode}

    def _yamtrack(self, method_name, method_data):
        if self.config.YamTrack is None:
            raise BuilderValidationError(f"{self.Type} Error: yamtrack attribute not found in config")
        if method_name == "yamtrack_tracked":
            self.builders.append((method_name, self.config.YamTrack.validate_tracked(self.Type, method_data, self.library.is_movie if not self.playlist else None)))
            return
        yamtrack_lists = self.config.YamTrack.validate_lists(self.Type, method_data)
        for yamtrack_list in yamtrack_lists:
            self.builders.append(("yamtrack_list", yamtrack_list))
        if method_name.endswith("_details"):
            description = self.config.YamTrack.list_description(yamtrack_lists[0])
            if description:
                self.summaries[method_name] = description

    def _flicklist(self, method_name, method_data):
        if self.config.FlickList is None:
            raise BuilderValidationError(f"{self.Type} Error: flicklist attribute not found in config")
        if method_name in ("flicklist_list", "flicklist_list_details"):
            flicklist_lists = self.config.FlickList.validate_lists(self.Type, method_data)
            for flicklist_list in flicklist_lists:
                self.builders.append(("flicklist_list", flicklist_list))
            if method_name.endswith("_details"):
                try:
                    description = self.config.FlickList.list_description(flicklist_lists[0])
                    if description:
                        self.summaries[method_name] = description
                except Failed as e:
                    logger.error(f"FlickList Error: List description not found: {e}")
        elif method_name == "flicklist_user_lists":
            username = self.config.FlickList.validate_username(self.Type, method_data)
            self.builders.append((method_name, username))
        elif method_name in ("flicklist_watchlist", "flicklist_favorites", "flicklist_watched", "flicklist_tracked"):
            if self.config.FlickList.validate_flag(self.Type, method_name, method_data):
                self.builders.append((method_name, True))
        elif method_name == "flicklist_up_next":
            self.builders.append((method_name, self.config.FlickList.validate_up_next(self.Type, method_data)))
        elif method_name == "flicklist_ratings":
            self.builders.append((method_name, self.config.FlickList.validate_ratings(self.Type, method_data)))
        elif method_name == "sync_to_flicklist_list":
            if isinstance(method_data, dict) or not str(method_data).strip():
                raise BuilderValidationError(f"{self.Type} Error: sync_to_flicklist_list requires a list id or name")
            self.sync_to_flicklist_list = method_data
        elif method_name == "sync_missing_to_flicklist_list":
            self.sync_missing_to_flicklist_list = util.parse(self.Type, method_name, method_data, datatype="bool", default=False)

    def _listrr(self, method_name, method_data):
        if self.config.Listrr is None:
            raise BuilderValidationError(f"{self.Type} Error: listrr attribute not found in config")
        listrr_lists = self.config.Listrr.validate_lists(self.Type, method_data)
        self.builders.append(("listrr_list", listrr_lists))
        if method_name == "listrr_list_details":
            try:
                description = self.config.Listrr.list_description(listrr_lists[0]["list_id"])
                if description:
                    self.summaries[method_name] = description
            except Failed as e:
                logger.error(f"Listrr Error: List description not found: {e}")

    def _wetrakr(self, method_name, method_data):
        if self.config.WeTrakr is None:
            raise BuilderValidationError(f"{self.Type} Error: wetrakr attribute not found in config")
        if method_name in ("wetrakr_list", "wetrakr_list_details"):
            wetrakr_lists = self.config.WeTrakr.validate_lists(self.Type, method_data)
            for wetrakr_list in wetrakr_lists:
                self.builders.append(("wetrakr_list", wetrakr_list))
            if method_name.endswith("_details"):
                try:
                    description = self.config.WeTrakr.list_description(wetrakr_lists[0])
                    if description:
                        self.summaries[method_name] = description
                except Failed as e:
                    logger.error(f"WeTrakr Error: List description not found: {e}")
        elif method_name == "wetrakr_user_lists":
            user_id = self.config.WeTrakr.validate_user_id(self.Type, method_data)
            self.builders.append((method_name, user_id))
        elif method_name == "wetrakr_favorites":
            if self.config.WeTrakr.validate_flag(self.Type, method_name, method_data):
                self.builders.append((method_name, True))
        elif method_name == "wetrakr_tracking":
            self.builders.append((method_name, self.config.WeTrakr.validate_tracking(self.Type, method_data)))
        elif method_name == "wetrakr_ratings":
            self.builders.append((method_name, self.config.WeTrakr.validate_ratings(self.Type, method_data)))
        elif method_name == "sync_to_wetrakr_list":
            if isinstance(method_data, dict) or not str(method_data).strip():
                raise BuilderValidationError(f"{self.Type} Error: sync_to_wetrakr_list requires a list id or name")
            self.sync_to_wetrakr_list = method_data
        elif method_name == "sync_missing_to_wetrakr_list":
            self.sync_missing_to_wetrakr_list = util.parse(self.Type, method_name, method_data, datatype="bool", default=False)

    def _serializd(self, method_name, method_data):
        if self.config.Serializd is None:
            raise BuilderValidationError(f"{self.Type} Error: serializd attribute not found in config")
        for value in self.config.Serializd.validate_builder(method_name, method_data):
            self.builders.append((method_name, value))

    def _floppy(self, method_name, method_data):
        if self.config.Floppy is None:
            raise BuilderValidationError(f"{self.Type} Error: floppy attribute not found in config")
        if method_name == "floppy_tracked":
            self.builders.append((method_name, self.config.Floppy.validate_tracked(self.Type, method_data, self.library.is_movie if not self.playlist else None)))
            return
        for floppy_list in self.config.Floppy.validate_lists(self.Type, method_data):
            self.builders.append(("floppy_list", floppy_list))
            if method_name.endswith("_details") or floppy_list["sync_tags"]:
                description, tags = self.config.Floppy.get_list_details(floppy_list)
                if method_name.endswith("_details") and description:
                    self.summaries[method_name] = description
                if floppy_list["sync_tags"] and tags:
                    item_labels = self.item_details.setdefault("item_label", [])
                    item_labels.extend(tag for tag in tags if tag not in item_labels)

    def _tvdb(self, method_name, method_data):
        values = util.get_list(method_data) or []
        if method_name.endswith("_details"):
            if method_name.startswith(("tvdb_movie", "tvdb_show")):
                try:
                    item = self.config.TVDb.get_tvdb_obj(values[0], is_movie=method_name.startswith("tvdb_movie"))
                    if item.summary:
                        self.summaries[method_name] = item.summary
                    if item.background_url:
                        self.backgrounds[method_name] = item.background_url
                    if item.poster_url:
                        self.posters[method_name] = item.poster_url
                except tvdb.NotFound as e:
                    logger.debug(e)
                except tvdb.CircuitOpen:
                    pass
                except tvdb.Unavailable as e:
                    logger.warning(e)
            elif method_name.startswith("tvdb_list"):
                description, poster = self.config.TVDb.get_list_description(values[0])
                if description:
                    self.summaries[method_name] = description
                if poster:
                    self.posters[method_name] = poster
        for value in values:
            self.builders.append((method_name[:-8] if method_name.endswith("_details") else method_name, value))

    def _filters(self, method_name, method_data):
        for dict_data in util.parse(self.Type, method_name, method_data, datatype="listdict"):
            dict_methods = {dm.lower(): dm for dm in dict_data}
            current_filters = []
            validate = True
            if "validate" in dict_methods:
                if dict_data[dict_methods["validate"]] is None:
                    raise BuilderValidationError(f"{self.Type} Error: validate filter attribute is blank")
                if not isinstance(dict_data[dict_methods["validate"]], bool):
                    raise BuilderValidationError(f"{self.Type} Error: validate filter attribute must be either true or false")
                validate = dict_data.pop(dict_methods["validate"])
            for filter_method, filter_data in dict_data.items():
                filter_attr, modifier, filter_final = self.library.split(filter_method)
                if filter_attr in getattr(self.library, "local_filter_fields", {}):
                    try:
                        final_data = self.library.validate_local_filter(filter_final, filter_data)
                    except Failed as error:
                        if validate:
                            raise
                        logger.error(error)
                        continue
                    if self.builder_level in ("show", "season") and filter_attr in sub_filters:
                        current_filters.append(("episodes", {filter_final: final_data, "percentage": self.default_percent}))
                    else:
                        current_filters.append((filter_final, final_data))
                    continue
                if isinstance(getattr(self.library, "local_filter_fields", None), dict) and filter_attr not in tmdb_filters + tvdb_filters + imdb_filters:
                    message = f"{self.Type} Error: {self.library.server.type_label} does not provide filter field {filter_final}"
                    if validate:
                        raise BuilderValidationError(message)
                    logger.error(message)
                    continue
                message = None
                if filter_final not in all_filters:
                    message = f"{self.Type} Error: {filter_final} is not a valid filter attribute"
                elif self.builder_level in filters and filter_attr not in filters[self.builder_level]:
                    message = f"{self.Type} Error: {filter_final} is not a valid {self.builder_level} filter attribute"
                elif filter_final is None:
                    message = f"{self.Type} Error: {filter_final} filter attribute is blank"
                else:
                    try:
                        final_data = self.validate_attribute(filter_attr, modifier, f"{filter_final} filter", filter_data, validate)
                    except FilterFailed as e:
                        raise Failed(e)
                    if self.builder_level in ["show", "season", "artist", "album"] and filter_attr in sub_filters:
                        current_filters.append(
                            (
                                "episodes" if self.builder_level in ["show", "season"] else "tracks",
                                {filter_final: final_data, "percentage": self.default_percent},
                            )
                        )
                    else:
                        current_filters.append((filter_final, final_data))
                if message:
                    if validate:
                        raise Failed(message)
                    else:
                        logger.error(message)
            if current_filters:
                self.filters.append(current_filters)
        self.has_tmdb_filters = any([str(k).split(".")[0] in tmdb_filters for f in self.filters for k, v in f])
        self.has_imdb_filters = any([str(k).split(".")[0] in imdb_filters for f in self.filters for k, v in f])

    def _value_filter(self, method_name, method_data):
        # Post-filter (AND) on a runtime-fetched value, e.g. {mdb_tomatoes_rating.gte: 6.0}. Thresholds use the normalized 0-10 scale.
        if not isinstance(method_data, dict):
            raise BuilderValidationError(f"{self.Type} Error: {method_name} must be a dictionary")
        comparators = ["gte", "gt", "lt", "lte"]
        for key, value in method_data.items():
            parts = str(key).split(".")
            comparator = parts[-1]
            variable_name = ".".join(parts[:-1])
            if not variable_name:
                raise BuilderValidationError(f"{self.Type} Error: {method_name} attribute '{key}' is missing a variable name")
            if comparator not in comparators:
                raise BuilderValidationError(f"{self.Type} Error: {method_name} comparator '{comparator}' is invalid. Options: {', '.join(comparators)}")
            if variable_name not in rating_sources:
                raise BuilderValidationError(f"{self.Type} Error: {method_name} variable '{variable_name}' is not a supported value_filter variable")
            try:
                threshold = float(value)
            except (TypeError, ValueError):
                raise BuilderValidationError(f"{self.Type} Error: {method_name} threshold '{value}' for '{key}' must be a number")
            self.value_filters.append((variable_name, comparator, threshold))

    def _filter_seerr_ids(self, ids):
        if self.library.is_movie:
            library_map = self.library.movie_map
        elif self.library.is_show:
            library_map = self.library.show_map
        else:
            return []
        filtered = []
        for item_id, id_type in ids:
            parsed_id = seerr._parse_positive_int(item_id)
            if parsed_id is not None and parsed_id in library_map:
                filtered.append((parsed_id, id_type))
        return filtered

    def _list_cache_type(self, method):
        """Name a cached builder result after the place it comes from, so only external lists are shared between libraries."""
        if method in seerr.builders:
            return f"{self.library.Seerr.cache_key}:{self.library.type}:{method}"
        if not is_library_method(method) and method not in library_specific_builders:
            return f"{self.library.type}:{method}"
        sources = []
        for library in self.libraries:
            server = library.server
            server_id = library.PlexServer.machineIdentifier if server.type_name == "plex" else server.url
            user = [server.token, getattr(server, "profile_id", None), getattr(server, "user_id", None)]
            service = next((getattr(library, name) for name in ("Radarr", "Sonarr", "Lidarr", "Tautulli", "Tracearr") if name.lower() in method), None)
            connection = [getattr(service, name, None) for name in ("url", "token", "apikey", "server_id")]
            sources.append([server.type_name, server_id, library.Plex.key, user, connection])
        # Hashed, because it contains tokens. Rows from before the hash are never read again.
        source = hashlib.sha256(json.dumps(sources).encode("utf-8")).hexdigest()[:16]
        return f"{source}:{'Playlist' if self.playlist else self.library.type}:{method}"

    def _is_limited_by_schedule(self, method, value):
        """Whether this run only gets part of the result, because the builder finds its items through a library in a limited schedule mode."""
        if method in lastfm.builders or method in ytmusic.builders:
            # Only artists are looked up within the limit, albums and tracks are always looked up in the whole library.
            limited = method.endswith("_top_artists") or (isinstance(value, dict) and value.get("level", "track") not in ("album", "track"))
        else:
            limited = is_library_method(method) or (method in tracearr.builders and method != "tracearr_watched_media")
        return limited and any(library.has_schedule_scope for library in self.libraries)

    @timings.timed("gather_ids", source_arg=0)
    def gather_ids(self, method, value, target_keys=None):
        expired = None
        list_key = None
        cache_method = ""
        # Library builders only return the target items, which must not replace or come from the whole result. Other builders ignore target_keys.
        limited_to_targets = target_keys is not None and is_library_method(method)
        use_cache = self.config.Cache and self.details["cache_builders"] and not limited_to_targets and not (method in seerr.builders and not self.library.Seerr)
        if use_cache:
            cache_method = self._list_cache_type(method)
            list_key, expired = self.config.Cache.query_list_cache(cache_method, str(value), self.details["cache_builders"])
            if list_key and expired is False:
                logger.info(f"Builder: {method} loaded from Cache")
                cached_ids = self.config.Cache.query_list_ids(list_key)
                return self._filter_seerr_ids(cached_ids) if method in seerr.builders else cached_ids
        # Experiment C: serializes gather_ids calls per service - tmdbapis' shared _api.response isn't thread-safe, assume others are too until audited.
        with self.config.get_service_lock(_service_lock_key(method)):
            if is_library_method(method):
                ids = self.library.get_rating_keys(method, value, self.playlist, target_keys=target_keys)
            elif "tautulli" in method:
                ids = self.library.Tautulli.get_rating_keys(value, self.playlist)
            elif "tracearr" in method:
                if self.playlist:
                    ids = []
                    connectors = {}
                    for pl_library in self.libraries:
                        connector = pl_library.Tracearr
                        if not connector:
                            continue
                        server_key = (connector.api, connector.server_id)
                        connectors[server_key] = connector
                    if len(connectors) > 1:
                        raise Failed("Tracearr Error: Playlist builders can only combine libraries from one Plex server")
                    for connector in connectors.values():
                        machine_id = connector.library.PlexServer.machineIdentifier
                        server_libraries = [library for library in self.libraries if library.PlexServer.machineIdentifier == machine_id]
                        ids.extend(connector.get_rating_keys(value, is_playlist=True, libraries=server_libraries))
                else:
                    ids = self.library.Tracearr.get_rating_keys(value)
            elif "anidb" in method:
                anidb_ids = self.config.AniDB.get_anidb_ids(method, value)
                ids = self.config.Convert.anidb_to_ids(anidb_ids, self.library)
            elif "anilist" in method:
                anilist_ids = self.config.AniList.get_anilist_ids(method, value)
                ids = self.config.Convert.anilist_to_ids(anilist_ids, self.library)
            elif "mal" in method:
                mal_ids = self.config.MyAnimeList.get_mal_ids(method, value)
                ids = self.config.Convert.myanimelist_to_ids(mal_ids, self.library)
            elif "tvdb" in method:
                ids = self.config.TVDb.get_tvdb_ids(method, value)
            elif "imdb" in method:
                ids = self.config.IMDb.get_imdb_ids(method, value, self.language)
            elif "icheckmovies" in method:
                ids = self.config.ICheckMovies.get_imdb_ids(method, value)
            elif "letterboxd" in method:
                ids = self.config.Letterboxd.get_tmdb_ids(method, value, self.language)
            elif method == "text_file":
                # is_movie: True=movie-only, False=show-only, None=playlist mode (both) - get_ids must handle all three.
                if self._is_music_only_builder():
                    ids = self.config.TextFile.get_ids(value, None, is_music=True)
                else:
                    ids = self.config.TextFile.get_ids(value, self.library.is_movie if not self.playlist else None)
            elif method == "text":
                if self._is_music_only_builder():
                    ids = self.config.TextFile.get_text_ids(value, None, is_music=True)
                else:
                    ids = self.config.TextFile.get_text_ids(value, self.library.is_movie if not self.playlist else None)
            elif method in trackfile.builders:
                ids = trackfile.get_rating_keys(value, self.library)
            elif "stevenlu" in method:
                ids = self.config.StevenLu.get_imdb_ids(method, value)
            elif "mojo" in method:
                ids = self.config.BoxOfficeMojo.get_imdb_ids(method, value)
            elif "mdblist" in method:
                # is_movie=None = playlist mode; must return BOTH movie and show entries (e.g. (id, "tmdb") + (id, "tmdb_show")).
                ids = self.config.MDBList.get_tmdb_ids(
                    method,
                    value,
                    self.library.is_movie if not self.playlist else None,
                    is_episode=self.builder_level == "episode",
                )
            elif "simkl" in method:
                # is_movie=None = playlist mode; must return BOTH movie and show entries (e.g. (id, "tmdb") + (id, "tmdb_show")).
                ids = self.config.Simkl.get_simkl_ids(method, value, self.library.is_movie if not self.playlist else None)
            elif "tmdb" in method:
                ids = self.config.TMDb.get_tmdb_ids(method, value, self.library.is_movie, self.tmdb_region)
            elif "yamtrack" in method:
                if method == "yamtrack_tracked":
                    ids, mal_ids = self.config.YamTrack.get_tracked_ids(value, self.library.is_movie if not self.playlist else None)
                    if mal_ids:
                        ids.extend(self.config.Convert.myanimelist_to_ids(mal_ids, self.library))
                else:
                    ids = self.config.YamTrack.get_ids(method, value, self.library.is_movie if not self.playlist else None)
            elif "flicklist" in method:
                # is_movie=None = playlist mode; must return BOTH movie and show entries.
                ids = self.config.FlickList.get_flicklist_ids(method, value, self.library.is_movie if not self.playlist else None, builder_level=self.builder_level)
            elif "listrr" in method:
                ids = self.config.Listrr.get_listrr_ids(method, value, self.library.is_movie if not self.playlist else None)
            elif "wetrakr" in method:
                # is_movie=None = playlist mode; must return BOTH movie and show entries.
                ids = self.config.WeTrakr.get_wetrakr_ids(method, value, self.library.is_movie if not self.playlist else None, builder_level=self.builder_level)
            elif "serializd" in method:
                ids = self.config.Serializd.get_builder_ids(method, value)
            elif "floppy" in method:
                if method == "floppy_tracked":
                    ids, mal_ids = self.config.Floppy.get_tracked_ids(value, self.library.is_movie if not self.playlist else None, builder_level=self.builder_level)
                    if mal_ids:
                        ids.extend(self.config.Convert.myanimelist_to_ids(mal_ids, self.library))
                else:
                    ids = self.config.Floppy.get_ids(value, self.library.is_movie if not self.playlist else None, is_episode=self.builder_level == "episode", builder_level=self.builder_level)
            elif "radarr" in method:
                ids = self.library.Radarr.get_tmdb_ids(method, value)
            elif "sonarr" in method:
                ids = self.library.Sonarr.get_tvdb_ids(method, value)
            elif "lidarr" in method:
                ids = self.library.Lidarr.get_mbid_ids(method, value)
            elif method in seerr.builders:
                if not self.library.Seerr:
                    raise ServiceError(f"{self.Type} Error: '{method}' requires Seerr to be configured")
                if self.library.is_movie:
                    ids = self.library.Seerr.list_requests("movie")
                elif self.library.is_show:
                    ids = self.library.Seerr.list_requests("tv")
                else:
                    ids = []
            elif method in lastfm.builders:
                ids = self.config.LastFM.get_rating_keys(method, value, self.library)
            elif method in ytmusic.builders:
                if method == "ytmusic_list":
                    ids = self.config.YouTubeMusic.get_rating_keys(value, self.library)
                elif method == "ytmusic_top_artists":
                    ids = self.config.YouTubeMusic.get_top_artists(value, self.library)
            elif method in spotify_chart.builders:
                spotify_builder = spotify_chart.SpotifyChart()
                ids = spotify_builder.get_rating_keys(value, self.library)
                self.spotify_chart_order.update(spotify_builder.chart_order)
            elif method in apple_chart.builders:
                chart_builder = apple_chart.MusicChart(method)
                ids = chart_builder.get_rating_keys(value, self.library)
                self.spotify_chart_order.update(chart_builder.chart_order)
            else:
                ids = []
                logger.error(f"{self.Type} Error: {method} method not supported")
        if use_cache and ids and not self._is_limited_by_schedule(method, value):
            if list_key:
                self.config.Cache.delete_list_ids(list_key)
            list_key = self.config.Cache.update_list_cache(cache_method, str(value), expired, self.details["cache_builders"])
            self.config.Cache.update_list_ids(list_key, ids)
        if method in seerr.builders:
            ids = self._filter_seerr_ids(ids)
        if getattr(self, "sync_to_mdb_list", None) and method in mdb_list_arr_types:
            if self.mdb_list_arr_ids is None:
                self.mdb_list_arr_ids = []
            self.mdb_list_arr_ids.extend(ids)
            self.mdb_list_arr_removal_types.add(mdb_list_arr_types[method])
        return ids

    def _is_music_only_builder(self):
        libraries = self.libraries or ([self.library] if self.library else [])
        return bool(libraries) and all(getattr(pl_library, "is_music", False) for pl_library in libraries)

    def _find_plex_keys(self, input_id):
        plex_id = str(input_id).lower()
        for pl_library in self.libraries:
            if plex_id in pl_library.plex_map:
                return pl_library.plex_map[plex_id]
            if getattr(pl_library, "is_show", False):
                if plex_id.startswith("plex://show/"):
                    pl_library.ensure_plex_map("show")
                    if plex_id in pl_library.plex_map:
                        return pl_library.plex_map[plex_id]
                if plex_id.startswith("plex://episode/") or self.builder_level == "episode" or self.playlist:
                    pl_library.ensure_plex_map("episode")
                    if plex_id in pl_library.plex_map:
                        return pl_library.plex_map[plex_id]
            elif getattr(pl_library, "is_music", False):
                music_level = None
                if plex_id.startswith("plex://artist/"):
                    music_level = "artist"
                elif plex_id.startswith("plex://album/"):
                    music_level = "album"
                elif plex_id.startswith("plex://track/"):
                    music_level = "track"
                elif textfile.plex_id_pattern.match(plex_id) and self.builder_level in ("artist", "album", "track"):
                    music_level = self.builder_level
                if music_level:
                    pl_library.ensure_plex_map(music_level)
                    if plex_id in pl_library.plex_map:
                        return pl_library.plex_map[plex_id]
        return None

    def _log_missing_part(self, input_label, missing_text):
        self.missing_parts.append(missing_text)
        logger.warning(f"{self.Type} Warning: {input_label} -> {missing_text}")

    def _log_episode_count(self, total_ids, expanded_total=None, unique_total=None):
        if self.builder_level != "episode":
            return
        if expanded_total is not None:
            logger.info(f"{expanded_total} Episode{'s' if expanded_total != 1 else ''} Expanded from {total_ids} ID{'s' if total_ids != 1 else ''}")
        if unique_total is not None:
            logger.info(f"{unique_total} Unique Episode{'s' if unique_total != 1 else ''} Kept")

    def _rating_key_is_ignored(self, rating_key):
        try:
            rating_key = int(rating_key)
        except (TypeError, ValueError):
            return False
        for pl_library in self.libraries:
            for ignored_id in self.ignore_imdb_ids:
                if rating_key in getattr(pl_library, "imdb_map", {}).get(ignored_id, []):
                    return True
            for ignored_id in self.ignore_ids:
                if rating_key in getattr(pl_library, "movie_map", {}).get(ignored_id, []):
                    return True
                if rating_key in getattr(pl_library, "show_map", {}).get(ignored_id, []):
                    return True
        return False

    def _fetch_scheduled_item(self, rating_key):
        """Load an item, except when it is already known to be out of the schedule scope: then return it as cached, or None if only its key is known."""
        cached_item = self.library.cached_items.get(rating_key)
        if cached_item and not self.library.is_scheduled_item(cached_item[0]):
            return cached_item[0]
        if not cached_item and rating_key in getattr(self.library, "unscheduled_item_keys", ()):
            return None
        return self.library.fetch_item(rating_key)

    @timings.timed("filter_and_save_items")
    def filter_and_save_items(self, ids):
        total_ids = len(ids)
        items = []
        scoped = not self.playlist and getattr(getattr(self, "library", None), "has_schedule_scope", False) is True
        music_artist_matcher = None
        music_matchers = {}

        def get_music_matcher(level):
            if level not in music_matchers:
                music_matchers[level] = plex.MusicMatcher(self.libraries, level)
            return music_matchers[level]

        if len(ids) > 0:
            logger.debug("")
            logger.debug(f"{total_ids} IDs Found")
            logger.trace(f"IDs: {ids}")
            logger.debug("")
            prefetch_items = getattr(getattr(self, "library", None), "prefetch_items", None)
            if callable(prefetch_items):
                unscheduled = self.library.unscheduled_item_keys if scoped else ()
                prefetch_items([int(rk) for rk, id_type in ids if id_type == "ratingKey" and str(rk).isdecimal() and int(rk) not in unscheduled and not self._rating_key_is_ignored(rk)])
            for i, input_data in enumerate(ids, 1):
                try:
                    input_id, id_type = input_data
                    logger.ghost(f"Parsing ID {i}/{total_ids}")
                    rating_keys = []
                    if id_type == "ratingKey":
                        server = getattr(self.library, "server", None)
                        rating_keys = input_id if getattr(server, "type_name", None) in ("silo", "jellyfin", "emby") else int(input_id)
                    elif id_type in ("lastfm_missing", "lastfm_album_missing", "music_missing") and self.library.is_music:
                        if self.do_missing:
                            missing_item = json.loads(input_id)
                            level = missing_item.get("level", "artist" if id_type == "lastfm_missing" else "album")
                            self._record_missing_music(level, missing_item)
                        continue
                    elif id_type == "imdb":
                        if input_id not in self.ignore_imdb_ids:
                            found = False
                            for pl_library in self.libraries:
                                if input_id in pl_library.imdb_map:
                                    found = True
                                    rating_keys = pl_library.imdb_map[input_id]
                                    break
                            if not found:
                                try:
                                    _id, tmdb_type = self.config.Convert.imdb_to_tmdb(input_id, fail=True)
                                    if tmdb_type == "episode" and (self.builder_level == "episode" or self.playlist):
                                        try:
                                            tmdb_id, season_num, episode_num = _id.split("_")
                                            tvdb_id = self.config.Convert.tmdb_to_tvdb(tmdb_id, fail=True)
                                            tvdb_id = int(tvdb_id)
                                        except Failed as e:
                                            try:
                                                if not self.config.OMDb:
                                                    raise Failed("")
                                                if self.config.OMDb.limit:
                                                    raise Failed(" and OMDb limit reached.")
                                                omdb_item = self.config.OMDb.get_omdb(input_id)
                                                tvdb_id = omdb_item.series_id
                                                season_num = omdb_item.season_num
                                                episode_num = omdb_item.episode_num
                                                if not tvdb_id or not season_num or not episode_num:
                                                    raise Failed(f" and OMDb metadata lookup Failed for IMDb ID: {input_id}")
                                            except Failed as ee:
                                                logger.error(f"{e}{ee}")
                                                continue
                                        for pl_library in self.libraries:
                                            if tvdb_id in pl_library.show_map:
                                                found = True
                                                show_item = pl_library.fetch_item(pl_library.show_map[tvdb_id][0])
                                                try:
                                                    items.append(show_item.episode(season=int(season_num), episode=int(episode_num)))
                                                except NotFound:
                                                    self._log_missing_part(f"imdb:{input_id}", f"{show_item.title} Season: {season_num} Episode: {episode_num} Missing")
                                                break
                                        if not found and tvdb_id not in self.missing_shows and self.do_missing:
                                            self.missing_shows.append(tvdb_id)
                                    elif tmdb_type == "movie" and self.do_missing and _id not in self.missing_movies:
                                        self.missing_movies.append(_id)
                                    elif tmdb_type in ["show", "episode"]:
                                        if tmdb_type == "episode":
                                            tmdb_id, _, _ = _id.split("_")
                                        else:
                                            tmdb_id = _id
                                        tvdb_id = self.config.Convert.tmdb_to_tvdb(tmdb_id, fail=True)
                                        if tvdb_id not in self.ignore_ids:
                                            found_keys = None
                                            for pl_library in self.libraries:
                                                if tvdb_id in pl_library.show_map:
                                                    found_keys = pl_library.show_map[tvdb_id]
                                                    break
                                            if found_keys:
                                                rating_keys = found_keys
                                            elif self.do_missing and tvdb_id not in self.missing_shows:
                                                self.missing_shows.append(tvdb_id)
                                except Failed as e:
                                    logger.warning(e)
                                    continue
                    elif id_type == "plex":
                        found_keys = self._find_plex_keys(input_id)
                        if found_keys:
                            rating_keys = found_keys
                        else:
                            logger.warning(f"{self.Type} Warning: Plex ID: {input_id} not found in the defined libraries")
                            continue
                    elif id_type == "mbid" and self.library.is_music:
                        if music_artist_matcher is None:
                            music_artist_matcher = plex.MusicMatcher(self.libraries, "artist")
                        artist_name = self.library.Lidarr.get_artist_name(input_id)
                        artist, reason = music_artist_matcher.match(mbid=input_id, artist=artist_name if artist_name != "Unknown Artist" else None)
                        if artist is None:
                            if self.do_missing:
                                self._record_missing_music("artist", {"name": artist_name, "mbid": input_id, "reason": reason})
                            continue
                        rating_keys = artist.ratingKey
                    elif id_type == "music_mbid" and self._is_music_only_builder():
                        music_level = self.builder_level if self.builder_level in ("artist", "album", "track") else "track"
                        match, reason = get_music_matcher(music_level).match(mbid=input_id)
                        if match is None:
                            logger.warning(f"{self.Type} Warning: Music MBID: {input_id} skipped ({reason})")
                            if music_level == "album" and self.do_missing:
                                self._record_missing_music("album", {"name": input_id, "mbid": input_id, "reason": reason})
                            continue
                        rating_keys = match.ratingKey
                    elif id_type == "music_track" and self._is_music_only_builder():
                        track_info = json.loads(input_id) if isinstance(input_id, str) else input_id
                        artist_name = track_info["artist"]
                        album_name = track_info["album"]
                        track_name = track_info["title"]
                        track, reason = get_music_matcher("track").match(artist=artist_name, album=album_name, track=track_name)
                        if track is None:
                            logger.warning(f"{self.Type} Warning: Music Track: {artist_name} - {album_name} - {track_name} skipped ({reason})")
                            continue
                        rating_keys = track.ratingKey
                    elif id_type == "tmdb" and not self.parts_collection:
                        if not isinstance(input_id, list):
                            input_id = [input_id]
                        for in_id in input_id:
                            in_id = int(in_id)
                            if in_id not in self.ignore_ids:
                                found = False
                                for pl_library in self.libraries:
                                    if in_id in pl_library.movie_map:
                                        found = True
                                        rating_keys = pl_library.movie_map[in_id]
                                        break
                                if not found and in_id not in self.missing_movies:
                                    self.missing_movies.append(in_id)
                    elif id_type == "number" and not self.parts_collection:
                        input_id = int(input_id)
                        movie_keys = None
                        show_keys = None
                        for pl_library in self.libraries:
                            if movie_keys is None and input_id in pl_library.movie_map:
                                movie_keys = pl_library.movie_map[input_id]
                            if show_keys is None and input_id in pl_library.show_map:
                                show_keys = pl_library.show_map[input_id]
                        if movie_keys and not show_keys:
                            rating_keys = movie_keys
                        elif show_keys and not movie_keys:
                            rating_keys = show_keys
                        elif movie_keys and show_keys:
                            logger.warning(f"{self.Type} Warning: Numeric ID: {input_id} is ambiguous across movie and show libraries")
                            continue
                        else:
                            logger.warning(f"{self.Type} Warning: Numeric ID: {input_id} not found in the defined libraries")
                            continue
                    elif id_type in ["tvdb_season", "tmdb_season"] and (self.builder_level in ["season", "episode"] or self.playlist):
                        show_id, season_num = input_id.split("_")
                        if id_type == "tmdb_season":
                            try:
                                tvdb_id = self.config.Convert.tmdb_to_tvdb(int(show_id), fail=True)
                            except Failed as e:
                                logger.warning(e)
                                continue
                        else:
                            tvdb_id = int(show_id)
                        found = False
                        for pl_library in self.libraries:
                            if tvdb_id in pl_library.show_map:
                                found = True
                                show_item = pl_library.fetch_item(pl_library.show_map[tvdb_id][0])
                                try:
                                    season_obj = show_item.season(season=int(season_num))
                                    if self.playlist or self.builder_level == "episode":
                                        items.extend(pl_library.cached_item_subitems(season_obj, "episodes"))
                                    else:
                                        items.append(season_obj)
                                except NotFound:
                                    self._log_missing_part(f"{id_type}:{input_id}", f"{show_item.title} Season: {season_num} Missing")
                                break
                        if not found and tvdb_id not in self.missing_shows:
                            self.missing_shows.append(tvdb_id)
                    elif id_type == "tvdb_episode" and (self.builder_level == "episode" or self.playlist):
                        tvdb_id, season_num, episode_num = input_id.split("_")
                        tvdb_id = int(tvdb_id)
                        found = False
                        for pl_library in self.libraries:
                            if tvdb_id in pl_library.show_map:
                                found = True
                                show_item = pl_library.fetch_item(pl_library.show_map[tvdb_id][0])
                                try:
                                    items.append(show_item.episode(season=int(season_num), episode=int(episode_num)))
                                except NotFound:
                                    self._log_missing_part(f"tvdb_episode:{input_id}", f"{show_item.title} Season: {season_num} Episode: {episode_num} Missing")
                        if not found and tvdb_id not in self.missing_shows and self.do_missing:
                            self.missing_shows.append(tvdb_id)
                    elif id_type == "tmdb_episode" and (self.builder_level == "episode" or self.playlist):
                        tmdb_id, season_num, episode_num = input_id.split("_")
                        try:
                            tvdb_id = self.config.Convert.tmdb_to_tvdb(int(tmdb_id), fail=True)
                        except Failed as e:
                            logger.warning(e)
                            continue
                        found = False
                        for pl_library in self.libraries:
                            if tvdb_id in pl_library.show_map:
                                found = True
                                show_item = pl_library.fetch_item(pl_library.show_map[tvdb_id][0])
                                try:
                                    items.append(show_item.episode(season=int(season_num), episode=int(episode_num)))
                                except NotFound:
                                    self._log_missing_part(f"tmdb_episode:{input_id}", f"{show_item.title} Season: {season_num} Episode: {episode_num} Missing")
                        if not found and tvdb_id not in self.missing_shows and self.do_missing:
                            self.missing_shows.append(tvdb_id)
                    elif id_type in ["tvdb", "tmdb_show", "tvdb_season", "tvdb_episode"]:
                        tvdb_season = None
                        if id_type == "tmdb_show":
                            try:
                                tvdb_id = self.config.Convert.tmdb_to_tvdb(input_id, fail=True)
                            except Failed as e:
                                logger.warning(e)
                                continue
                        elif id_type == "tvdb_season":
                            tvdb_id, tvdb_season = input_id.split("_")
                            tvdb_id = int(tvdb_id)
                            tvdb_season = int(tvdb_season)
                        elif id_type == "tvdb_episode":
                            tvdb_id, _, _ = input_id.split("_")
                            tvdb_id = int(tvdb_id)
                        else:
                            tvdb_id = int(input_id)
                        if tvdb_id not in self.ignore_ids:
                            found_keys = None
                            for pl_library in self.libraries:
                                if tvdb_id in pl_library.show_map:
                                    found_keys = pl_library.show_map[tvdb_id]
                                    break
                            if not found_keys and tvdb_id not in self.missing_shows:
                                self.missing_shows.append(tvdb_id)
                            if found_keys:
                                if self.parts_collection:
                                    rating_keys = []
                                    for rk in found_keys:
                                        try:
                                            item = self.library.fetch_item(rk)
                                            subitems = []
                                            if self.builder_level == "episode" and _is_media_item(item, Show):
                                                if tvdb_season is not None:
                                                    item = item.season(season=tvdb_season)
                                                subitems = self.library.cached_item_subitems(item, "episodes")
                                            elif self.builder_level == "season" and _is_media_item(item, Show):
                                                subitems = self.library.cached_item_subitems(item, "seasons")
                                            if scoped:
                                                self.library.remember_unscheduled_items(subitems)
                                            rating_keys.extend([k.ratingKey for k in subitems])
                                        except Failed as e:
                                            logger.error(e)
                                else:
                                    rating_keys = found_keys
                    else:
                        continue
                    if not isinstance(rating_keys, list):
                        rating_keys = [rating_keys]
                    for rk in rating_keys:
                        if self._rating_key_is_ignored(rk):
                            continue
                        try:
                            item = self._fetch_scheduled_item(rk) if scoped else self.library.fetch_item(rk)
                            if scoped and item is None:
                                # Keeps the item counts below the same as if it had been loaded and dropped.
                                items.append(None)
                            elif self.playlist and _is_media_item(item, (Show, Season)):
                                items.extend(self.library.cached_item_subitems(item, "episodes"))
                            elif self.builder_level == "movie" and not _is_media_item(item, Movie):
                                logger.info(f"Item: {item} is not an Movie")
                            elif self.builder_level == "show" and not _is_media_item(item, Show):
                                logger.info(f"Item: {item} is not an Show")
                            elif self.builder_level == "episode" and not _is_media_item(item, Episode):
                                logger.info(f"Item: {item} is not an Episode")
                            elif self.builder_level == "season" and not _is_media_item(item, Season):
                                logger.info(f"Item: {item} is not a Season")
                            elif self.builder_level == "artist" and not _is_media_item(item, Artist):
                                logger.info(f"Item: {item} is not an Artist")
                            elif self.builder_level == "album" and not _is_media_item(item, Album):
                                logger.info(f"Item: {item} is not an Album")
                            elif self.builder_level == "track" and not _is_media_item(item, Track):
                                logger.info(f"Item: {item} is not a Track")
                            else:
                                items.append(item)
                        except Failed as e:
                            logger.error(e)
                except Exception as e:
                    logger.stacktrace()
                    logger.error(e)
                    logger.info(input_data)
            logger.exorcise()
        self._log_episode_count(total_ids, expanded_total=len(items))
        if not items:
            self._log_episode_count(total_ids, unique_total=0)
            return None
        name = self.obj.title if self.obj is not None else self.name
        total = len(items)
        max_length = len(str(total))
        found_before = len(self.found_items)
        # PlexPartialObject equality compares metadata keys. Reuse the index
        # across builder entries; the ordered list remains the source of output.
        found_item_keys = self.found_item_keys
        if self.filters and (self.details["show_filtered"] is True or self.details["show_unfiltered"] is True):
            logger.info("")
            logger.info("Filtering Builders:")
        filtered_items = []
        mdb_value_filters = any(variable_name.startswith("mdb") for variable_name, _, _ in self.value_filters)
        imdb_value_filters = any(variable_name == "imdb_rating" for variable_name, _, _ in self.value_filters)
        standard_filter_results = {}
        if mdb_value_filters or imdb_value_filters:
            value_filter_items = []
            for i, item in enumerate(items, 1):
                if not _is_media_item(item, (Movie, Show, Season, Episode, Artist, Album, Track)) or item.key in found_item_keys or item.ratingKey in self.filtered_keys:
                    continue
                if scoped and not self.library.is_scheduled_item(item):
                    continue
                passed = self.check_filters(item, f"{(' ' * (max_length - len(str(i))))}{i}/{total}")
                standard_filter_results[item.ratingKey] = passed
                if passed:
                    value_filter_items.append(item)
            if mdb_value_filters:
                self._prefetch_mdblist_value_filters(value_filter_items)
            if imdb_value_filters:
                self._prefetch_imdb_value_filters(value_filter_items)
        for i, item in enumerate(items, 1):
            if scoped and item is None:
                continue
            if not _is_media_item(item, (Movie, Show, Season, Episode, Artist, Album, Track)):
                logger.error(f"{self.Type} Error: Item: {item} is an invalid type")
                continue
            if scoped and not self.library.is_scheduled_item(item):
                continue
            if item.key not in found_item_keys:
                if item.ratingKey in self.filtered_keys:
                    if self.details["show_filtered"] is True:
                        logger.info(f"{name} {self.Type} | X | {self.filtered_keys[item.ratingKey]}")
                else:
                    current_title = util.item_title(item)
                    standard_filters_passed = standard_filter_results[item.ratingKey] if mdb_value_filters or imdb_value_filters else self.check_filters(item, f"{(' ' * (max_length - len(str(i))))}{i}/{total}")
                    if standard_filters_passed and self.check_value_filter(item):
                        self.found_items.append(item)
                        found_item_keys.add(item.key)
                        if self.details["show_unfiltered"] is True:
                            logger.info(f"{name} {self.Type} | = | {current_title}")
                    else:
                        filtered_items.append(item)
                        self.filtered_keys[item.ratingKey] = current_title
                        if self.details["show_filtered"] is True:
                            logger.info(f"{name} {self.Type} | X | {current_title}")
        self._log_episode_count(total_ids, unique_total=len(self.found_items) - found_before)
        if self.do_report and filtered_items:
            self.library.add_filtered(
                self.name,
                [(i.title, self.library.get_id_from_maps(i.ratingKey)) for i in filtered_items],
                self.library.is_movie,
            )

    @timings.timed("build_filter")
    def build_filter(self, method, plex_filter, display=False, default_sort=None):
        local_search = getattr(getattr(self, "library", None), "build_local_search", None)
        native_builder = getattr(getattr(self, "library", None), "build_native_filter", None)

        def resolve_people(group):
            if not isinstance(group, dict):
                return group
            resolved = {}
            for key, value in group.items():
                if key in ("all", "any", "local_collection_search"):
                    value = [resolve_people(entry) for entry in value] if isinstance(value, list) else resolve_people(value)
                elif key.partition(".")[0] in ("actor", "director", "writer", "producer"):
                    names = getattr(self, "details", {}).get("tmdb_person", [])
                    if names:
                        values = value if isinstance(value, list) else [value]
                        value = [name for entry in values for name in (names if isinstance(entry, str) and entry.casefold() == "tmdb" else [entry])]
                resolved[key] = value
            return resolved

        if method == "library_search" and callable(local_search):
            definition = resolve_people(plex_filter)
            if self.builder_level in ("season", "episode") and isinstance(definition, dict):
                if isinstance(definition.get("local_collection_search"), dict):
                    definition = {**definition, "local_collection_search": {"type": self.builder_level, **definition["local_collection_search"]}}
                else:
                    definition = {"type": self.builder_level, **definition}
            return local_search(definition)
        if method == "smart_filter" and callable(native_builder):
            return native_builder(resolve_people(plex_filter), default_sort=default_sort)
        if display:
            logger.info("")
            logger.info(f"Validating Method: {method}")
        if plex_filter is None:
            raise BuilderValidationError(f"{self.Type} Error: {method} attribute is blank")
        if not isinstance(plex_filter, dict):
            raise BuilderValidationError(f"{self.Type} Error: {method} must be a dictionary: {plex_filter}")
        server = getattr(getattr(self, "library", None), "server", None)
        if method == "library_search" and server is not None and server.type_name in ("silo", "jellyfin", "emby"):
            raise BuilderValidationError(f"{self.Type} Error: library_search expressions are not supported by {server.display_name}; this definition requires native search translation before it can run on this server")
        if display:
            logger.debug(f"Value: {plex_filter}")

        filter_alias = {m.lower(): m for m in plex_filter}

        if "any" in filter_alias and "all" in filter_alias:
            raise BuilderValidationError(f"{self.Type} Error: Cannot have more than one base")

        if self.builder_level == "item" or self.music_playlist:
            if "type" in filter_alias:
                if plex_filter[filter_alias["type"]] is None:
                    raise BuilderValidationError(f"{self.Type} Error: type attribute is blank")
                if plex_filter[filter_alias["type"]] not in plex.sort_types:
                    raise BuilderValidationError(f"{self.Type} Error: type '{plex_filter[filter_alias['type']]}' is invalid. Options: {', '.join(plex.sort_types)}")
                sort_type = plex_filter[filter_alias["type"]]
            elif self.music_playlist and self.library.is_music:
                sort_type = "track"
            elif self.library.is_show:
                sort_type = "show"
            elif self.library.is_music:
                sort_type = "artist"
            else:
                sort_type = "movie"
        else:
            sort_type = self.builder_level

        if self.music_playlist and sort_type not in ["artist", "album", "track"]:
            raise BuilderValidationError(f"{self.Type} Error: Music playlist smart filters must use type 'artist', 'album', or 'track'")
        if self.music_playlist_smart and sort_type == "album" and display:
            self._warn_smart_playlist_album_tracks()

        ms = method.split("_")
        filter_details = f"{ms[0].capitalize()} {sort_type.capitalize()} {ms[1].capitalize()}\n"
        type_default_sort, type_key, sorts = plex.sort_types[sort_type]
        if self.music_playlist_smart:
            # Music smart playlists contain tracks even when their rules target artist- or album-level metadata.
            type_key = plex.sort_types["track"][1]

        sort = []
        if "sort_by" in filter_alias:
            test_sorts = plex_filter[filter_alias["sort_by"]]
            if test_sorts is None:
                raise BuilderValidationError(f"{self.Type} Error: sort_by attribute is blank")
            if not isinstance(test_sorts, list):
                test_sorts = [test_sorts]
            for test_sort in test_sorts:
                if test_sort not in sorts:
                    raise BuilderValidationError(f"{self.Type} Error: sort_by '{test_sort}' is invalid. Options: {', '.join(sorts)}")
                sort.append(test_sort)
        if not sort:
            sort.append(default_sort if default_sort else type_default_sort)
        filter_details += f"Sort By: {sort}\n"

        limit = None
        if "limit" in filter_alias:
            if plex_filter[filter_alias["limit"]] is None:
                raise BuilderValidationError(f"{self.Type} Error: limit attribute is blank")
            elif str(plex_filter[filter_alias["limit"]]).lower() == "all":
                filter_details += "Limit: all\n"
            else:
                try:
                    if int(plex_filter[filter_alias["limit"]]) < 1:
                        raise ValueError
                    else:
                        limit = int(plex_filter[filter_alias["limit"]])
                        filter_details += f"Limit: {limit}\n"
                except ValueError:
                    raise BuilderValidationError(f"{self.Type} Error: limit attribute must be an integer greater than 0")

        validate = True
        if "validate" in filter_alias:
            if plex_filter[filter_alias["validate"]] is None:
                raise BuilderValidationError(f"{self.Type} Error: validate attribute is blank")
            if not isinstance(plex_filter[filter_alias["validate"]], bool):
                raise BuilderValidationError(f"{self.Type} Error: validate attribute must be either true or false")
            validate = plex_filter[filter_alias["validate"]]
            filter_details += f"Validate: {validate}\n"

        def _filter(filter_dict, is_all=True, level=1):
            output = ""
            display_out = f"\n{'  ' * level}Match {'all' if is_all else 'any'} of the following:"
            level += 1
            indent = f"\n{'  ' * level}"
            conjunction = f"{'and' if is_all else 'or'}=1&"
            for _key, _data in filter_dict.items():
                attr, modifier, final_attr = self.library.split(_key)
                if self.library.is_music and attr == "label":
                    attr = f"{sort_type}_label"
                    final_attr = f"{attr}{modifier}"

                def build_url_arg(arg, mod=None, arg_s=None, mod_s=None):
                    if attr in ["hdr10plus", "atmos"]:
                        available_filters = {f.filter for f in self.library.Plex.listFilters(sort_type)}
                        candidates = (f"episode.{attr}", attr) if sort_type in ["show", "season"] else (attr, f"episode.{attr}")
                        arg_key = next((key for key in candidates if key in available_filters), None)
                        if arg_key is None:
                            raise BuilderValidationError(f"{self.Type} Error: {method} attribute '{attr}' is not supported by Plex for {sort_type} searches")
                    elif self.library.is_music and attr in ["year", "unmatched", "trash", "record_label"]:
                        arg_key = {"year": "album.year", "unmatched": "artist.unmatched", "trash": "track.trash", "record_label": "album.studio"}[attr]
                    else:
                        arg_key = self.library.get_search_key(attr, libtype=sort_type) if attr in ["folder_location", "audio_codec"] else plex.search_translation[attr] if attr in plex.search_translation else attr
                    arg_key = plex.show_translation[arg_key] if self.library.is_show and arg_key in plex.show_translation else arg_key
                    if mod is None:
                        mod = plex.modifier_translation[modifier] if modifier in plex.modifier_translation else modifier
                    if attr == "audio_codec" and modifier == ".is":
                        mod = ""
                    if arg_s is None:
                        arg_s = arg
                    if attr in plex.string_attributes and modifier in ["", ".not"]:
                        mod_s = "does not contain" if modifier == ".not" else "contains"
                    elif mod_s is None:
                        mod_s = util.mod_displays[modifier]
                    param_s = plex.search_display[attr] if attr in plex.search_display else attr.title().replace("_", " ")
                    display_line = f"{indent}{param_s} {mod_s} {arg_s}"
                    return f"{arg_key}{mod}={arg}&", display_line

                error = None
                if final_attr not in plex.searches and not final_attr.startswith(("any", "all")):
                    error = f"{self.Type} Error: {method} attribute '{final_attr}' is not valid"
                elif self.library.is_show and final_attr in plex.movie_only_searches:
                    error = f"{self.Type} Error: {method} attribute '{final_attr}' only works for movie libraries"
                elif self.library.is_movie and final_attr in plex.show_only_searches:
                    error = f"{self.Type} Error: {method} attribute '{final_attr}' only works for show libraries"
                elif self.library.is_music and final_attr not in plex.music_searches + plex.shared_music_searches + (plex.track_only_searches if sort_type == "track" else []) + ["all", "any"]:
                    error = f"{self.Type} Error: {method} attribute '{final_attr}' does not work for music libraries"
                elif not self.library.is_music and final_attr in plex.music_searches:
                    error = f"{self.Type} Error: {method} attribute '{final_attr}' only works for music libraries"
                elif attr == "watched_episode_count" and sort_type != "show":
                    error = f"{self.Type} Error: {method} attribute '{final_attr}' only works for show level searches"
                elif _data is not False and _data != 0 and not _data:
                    error = f"{self.Type} Error: {method} attribute '{final_attr}' is blank"
                else:
                    if final_attr.startswith(("any", "all")):
                        dicts = util.get_list(_data) or []
                        results = ""
                        display_add = ""
                        for dict_data in dicts:
                            if not isinstance(dict_data, dict):
                                raise BuilderValidationError(f"{self.Type} Error: {attr} must be either a dictionary or list of dictionaries")
                            inside_filter, inside_display = _filter(dict_data, is_all=attr == "all", level=level)
                            if len(inside_filter) > 0:
                                display_add += inside_display
                                results += f"{conjunction if len(results) > 0 else ''}push=1&{inside_filter}pop=1&"
                    else:
                        validation = self.validate_attribute(attr, modifier, final_attr, _data, validate, plex_search=True, plex_search_type=sort_type)
                        if validation is not False and validation != 0 and not validation:
                            continue
                        elif attr in plex.date_attributes and modifier in ["", ".not", ".last", ".notlast"]:
                            is_not_last = modifier in [".not", ".notlast"]
                            last_text = "is not in the last" if is_not_last else "is in the last"
                            last_mod = "%3C%3C" if is_not_last else "%3E%3E"
                            search_mod = validation[-1]  # type: ignore[index]
                            if search_mod == "o":
                                validation = f"{validation[:-1]}mon"  # type: ignore[index]
                            results, display_add = build_url_arg(
                                f"-{validation}",
                                mod=last_mod,
                                arg_s=f"{validation} {plex.date_sub_mods[search_mod]}",
                                mod_s=last_text,
                            )
                        elif attr == "duration" and modifier in [".gt", ".gte", ".lt", ".lte"]:
                            results, display_add = build_url_arg(validation * 60000)
                        elif modifier == ".rated":
                            results, display_add = build_url_arg(-1, mod="!" if validation else "", arg_s="Rated", mod_s="is" if validation else "is not")
                        elif attr in plex.boolean_attributes:
                            bool_mod = "" if validation else "!"
                            bool_arg = "true" if validation else "false"
                            results, display_add = build_url_arg(1, mod=bool_mod, arg_s=bool_arg, mod_s="is")
                        elif (attr in plex.tag_attributes + plex.string_attributes + plex.year_attributes) and modifier in ["", ".is", ".isnot", ".not", ".begins", ".ends", ".regex"]:
                            if not isinstance(validation, list):
                                # Number-style year comparisons such as year.is return one integer, same as year.gt.
                                results, display_add = build_url_arg(validation)
                            else:
                                results = ""
                                display_add = ""
                                for og_value, result in validation:  # type: ignore[misc]
                                    if isinstance(result, list):
                                        # Same-language locale variants: OR them (AND their negations, De Morgan style) in their own sub-block instead of the outer all/any conjunction, since an item only ever matches one variant.
                                        sub_conjunction = "and=1&" if modifier in [".not", ".isnot"] else "or=1&"
                                        sub_results = ""
                                        sub_display = ""
                                        for variant in result:
                                            built_arg = build_url_arg(quote(str(variant)) if attr in plex.string_attributes else variant, arg_s=og_value)
                                            if not sub_display:
                                                sub_display = built_arg[1]
                                            sub_results += f"{sub_conjunction if len(sub_results) > 0 else ''}{built_arg[0]}"
                                        display_add += sub_display
                                        results += f"{conjunction if len(results) > 0 else ''}push=1&{sub_results}pop=1&"
                                    else:
                                        built_arg = build_url_arg(quote(str(result)) if attr in plex.string_attributes else result, arg_s=og_value)
                                        display_add += built_arg[1]
                                        results += f"{conjunction if len(results) > 0 else ''}{built_arg[0]}"
                        else:
                            results, display_add = build_url_arg(validation)
                    display_out += display_add
                    output += f"{conjunction if len(output) > 0 else ''}{results}"
                if error:
                    if validate:
                        raise BuilderValidationError(error)
                    else:
                        logger.error(error)
                        continue
            return output, display_out

        if "any" not in filter_alias and "all" not in filter_alias:
            base_dict = {}
            any_dicts = []
            for alias_key, alias_value in filter_alias.items():
                _, _, final = self.library.split(alias_key)
                if final in plex.and_searches:
                    base_dict[alias_value[:-4]] = plex_filter[alias_value]
                elif final in plex.or_searches:
                    any_dicts.append({alias_value: plex_filter[alias_value]})
                elif final in plex.searches:
                    base_dict[alias_value] = plex_filter[alias_value]
            if len(any_dicts) > 0:
                base_dict["any"] = any_dicts
            base_all = True
            if len(base_dict) == 0:
                raise BuilderValidationError(f"{self.Type} Error: Must have either any or all as a base for {method}")
        else:
            base = "all" if "all" in filter_alias else "any"
            base_all = base == "all"
            if plex_filter[filter_alias[base]] is None:
                raise BuilderValidationError(f"{self.Type} Error: {base} attribute is blank")
            if not isinstance(plex_filter[filter_alias[base]], dict):
                raise BuilderValidationError(f"{self.Type} Error: {base} must be a dictionary: {plex_filter[filter_alias[base]]}")
            base_dict = plex_filter[filter_alias[base]]
        built_filter, filter_text = _filter(base_dict, is_all=base_all)
        if self.music_playlist_smart:
            if "artist." in built_filter:
                self.smart_filter_result_type = "artist"
            elif "album." in built_filter:
                self.smart_filter_result_type = "album"
            else:
                self.smart_filter_result_type = sort_type
        filter_details = f"{filter_details}Filter:{filter_text}"
        if len(built_filter) > 0:
            final_filter = built_filter[:-1] if base_all else f"push=1&{built_filter}pop=1"
            filter_url = f"?type={type_key}&{f'limit={limit}&' if limit else ''}sort={'%2C'.join([sorts[s] for s in sort])}&{final_filter}"
        else:
            raise FilterFailed(f"{self.Type} Error: No Plex Filter Created")

        if display:
            logger.debug(f"Smart URL: {filter_url}")
        return type_key, filter_details, filter_url

    def validate_attribute(self, attribute, modifier, final, data, validate, plex_search=False, plex_search_type=None):
        def smart_pair(list_to_pair):
            return [(t, t) for t in list_to_pair] if plex_search else list_to_pair

        if not plex_search and getattr(getattr(getattr(self, "library", None), "server", None), "type_name", None) in ("silo", "jellyfin", "emby"):
            from modules.local_search import FIELDS, compile_selector

            if attribute in FIELDS:
                compile_selector({f"{attribute}{modifier}": data}, self.library.server.type_name)
                return util.validate_regex(data, self.Type, validate=validate) if modifier == ".regex" else data
        if attribute in tag_attributes and modifier in [".regex"]:
            _, names = self.library.get_search_choices(attribute, title=not plex_search, name_pairs=True, libtype=plex_search_type)
            valid_list = []
            used = []
            for reg in util.validate_regex(data, self.Type, validate=validate):
                for name, key in names:
                    if plex_search:
                        if name not in used and re.compile(reg).search(name):
                            used.append(name)
                            valid_list.append((name, key))
                    else:
                        if re.compile(reg).search(name):
                            valid_list.append(reg)
                            break
            if not valid_list:
                error = f"Plex Error: {attribute}: No matches found with regex pattern {data}"
                if self.details["show_options"]:
                    error += f"\nOptions: {names}"
                if validate:
                    raise Failed(error)
                else:
                    logger.error(error)
            return valid_list
        elif modifier == ".regex" and attribute != "imdb_keyword":
            return util.validate_regex(data, self.Type, validate=validate)
        elif attribute in string_attributes and modifier in ["", ".not", ".is", ".isnot", ".begins", ".ends"]:
            return smart_pair(util.get_list(data, split=False))
        elif attribute in year_attributes and modifier in ["", ".not", ".gt", ".gte", ".lt", ".lte"]:

            def _parse_year(value, minimum: int | None = None):
                if attribute in ["decade", "album_decade"] and str(value).lower().endswith("s"):
                    value = str(value)[:-1]
                return util.parse(self.Type, final, value, datatype="int", minimum=minimum)  # pyright: ignore[reportArgumentType]  # parse supports None as an unbounded minimum.

            if modifier in ["", ".not"]:
                final_years = []
                values = util.get_list(data) or []
                for value in values:
                    if str(value).startswith("current_year"):
                        year_values = str(value).split("-")
                        try:
                            final_years.append(datetime.now().year - (0 if len(year_values) == 1 else int(year_values[1].strip())))
                        except ValueError:
                            raise BuilderValidationError(f"{self.Type} Error: {final} attribute modifier invalid '{year_values[1]}'")
                    else:
                        final_years.append(_parse_year(value))
                return smart_pair(final_years)
            else:
                if str(data).startswith("current_year"):
                    year_values = str(data).split("-")
                    try:
                        return datetime.now().year - (0 if len(year_values) == 1 else int(year_values[1].strip()))
                    except ValueError:
                        raise BuilderValidationError(f"{self.Type} Error: {final} attribute modifier invalid '{year_values[1]}'")
                return _parse_year(data, minimum=0)
        elif (attribute in number_attributes and modifier in ["", ".is", ".isnot", ".not", ".gt", ".gte", ".lt", ".lte"]) or (attribute in tag_attributes and modifier in [".count_gt", ".count_gte", ".count_lt", ".count_lte"]):
            if attribute in ["dovi_level", "dovi_profile"]:
                valid_values = set(range(1, 14)) if attribute == "dovi_level" else {5, 7, 8, 9, 10, 20}
                value = util.parse(self.Type, final, data, datatype="int", minimum=1)
                if value not in valid_values:
                    raise BuilderValidationError(f"{self.Type} Error: {final} must be one of: {', '.join(str(v) for v in sorted(valid_values))}")
                return value
            return util.parse(self.Type, final, data, datatype="int", minimum=None if attribute == "stinger_rating" else 0)  # pyright: ignore[reportArgumentType]  # parse/check_int support None bounds; the default infers int.
        elif attribute == "origin_country":
            return util.get_list(data, upper=True)
        elif attribute in ["original_language", "tmdb_keyword"]:
            return util.get_list(data, lower=True)
        elif attribute in ["tmdb_genre", "tvdb_genre"]:
            return util.get_list(data)
        elif attribute == "history":
            try:
                return util.parse(self.Type, final, data, datatype="int", maximum=30)
            except Failed:
                if str(data).lower() in ["day", "month"]:
                    return data.lower()
                else:
                    raise BuilderValidationError(f"{self.Type} Error: history attribute invalid: {data} must be a number between 1-30, day, or month")
        elif attribute == "tmdb_type":
            return util.parse(self.Type, final, data, datatype="commalist", options=[v for k, v in tmdb.discover_types.items()])
        elif attribute == "tmdb_status":
            return util.parse(self.Type, final, data, datatype="commalist", options=[v for k, v in tmdb.discover_status.items()])
        elif attribute == "imdb_keyword":
            new_dictionary: dict = {"minimum_votes": 0, "minimum_relevant": 0, "minimum_percentage": 0}
            if isinstance(data, dict) and "keyword" not in data:
                raise BuilderValidationError(f"{self.Type} Error: imdb_keyword requires the keyword attribute")
            elif isinstance(data, dict):
                dict_methods = {dm.lower(): dm for dm in data}
                for option, maximum in (("minimum_votes", None), ("minimum_relevant", None), ("minimum_percentage", 100)):
                    if option in dict_methods:
                        new_dictionary[option] = util.parse(self.Type, option, data, methods=dict_methods, parent=attribute, datatype="int", minimum=0, maximum=maximum)
                data = data["keyword"]
            if modifier == ".regex":
                new_dictionary["keywords"] = util.validate_regex(data, self.Type, validate=validate)
            else:
                new_dictionary["keywords"] = util.parse(self.Type, final, data, datatype="lowerlist")
            return new_dictionary
        elif attribute in tag_attributes and modifier in ["", ".not"]:
            if attribute in plex.tmdb_attributes:
                final_values = []
                for value in util.get_list(data) or []:
                    if value.lower() == "tmdb" and "tmdb_person" in self.details:
                        for name in self.details["tmdb_person"]:
                            final_values.append(name)
                    else:
                        final_values.append(value)
            else:
                final_values = util.get_list(data, trim=False) or []
            is_plex_search_language = plex_search and attribute in ("audio_language", "subtitle_language")
            search_choices, names = ({}, []) if is_plex_search_language else self.library.get_search_choices(attribute, title=not plex_search, libtype=plex_search_type)
            valid_list = []
            for fvalue in final_values:
                if is_plex_search_language:
                    variants = self.library.get_language_search_values(attribute, str(fvalue).lower())
                    if variants:
                        valid_list.append((fvalue, variants[0] if len(variants) == 1 else variants))
                        continue
                    names = self.library.get_language_search_options(attribute)
                elif str(fvalue) in search_choices or str(fvalue).lower() in search_choices:
                    valid_value = search_choices[str(fvalue) if str(fvalue) in search_choices else str(fvalue).lower()]
                    valid_list.append((fvalue, valid_value) if plex_search else valid_value)
                    continue
                actor_id = None
                if attribute in ["actor", "director", "producer", "writer"]:
                    actor_id = self.library.get_actor_id(fvalue)
                    if actor_id:
                        if plex_search:
                            valid_list.append((fvalue, actor_id))
                        else:
                            valid_list.append(actor_id)
                if not actor_id:
                    error = f"Plex Error: {attribute}: {fvalue} not found"
                    if attribute == "collection" and modifier == ".not" and not plex_search:
                        logger.warning(f"Plex Warning: collection: {fvalue} not found; ignoring this collection exclusion")
                        continue
                    if self.details["show_options"]:
                        error += f"\nOptions: {names}"
                    if validate:
                        raise FilterFailed(error)
                    elif not self.ignore_blank_results:
                        logger.error(error)
            return valid_list
        elif attribute in date_attributes and modifier in [".before", ".after"]:
            try:
                return util.validate_date(util.resolve_relative_date(data), return_as="%Y-%m-%d")
            except Failed as e:
                raise Failed(f"{self.Type} Error: {final}: {e}")
        elif attribute in date_attributes and modifier in ["", ".not", ".last", ".notlast"]:
            search_mod = "d"
            if plex_search and data:
                duration = str(data).lower().strip()
                duration_modifiers = [
                    ("months", "o"),
                    ("month", "o"),
                    ("seconds", "s"),
                    ("second", "s"),
                    ("minutes", "m"),
                    ("minute", "m"),
                    ("hours", "h"),
                    ("hour", "h"),
                    ("days", "d"),
                    ("day", "d"),
                    ("weeks", "w"),
                    ("week", "w"),
                    ("years", "y"),
                    ("year", "y"),
                    ("min", "m"),
                    ("mon", "o"),
                    ("s", "s"),
                    ("h", "h"),
                    ("d", "d"),
                    ("w", "w"),
                    ("m", "o"),
                    ("o", "o"),
                    ("y", "y"),
                ]
                for suffix, modifier_value in duration_modifiers:
                    if duration.endswith(suffix):
                        search_mod = modifier_value
                        duration = duration[: -len(suffix)].strip()
                        break
                data = duration
            search_data = util.parse(self.Type, final, data, datatype="int", minimum=0)
            return f"{search_data}{search_mod}" if plex_search else search_data
        elif attribute in float_attributes and modifier in ["", ".not", ".is", ".isnot", ".gt", ".gte", ".lt", ".lte"]:
            return util.parse(self.Type, final, data, datatype="float", minimum=0, maximum=None if attribute == "duration" else 10)
        elif attribute in boolean_attributes or (attribute in float_attributes and modifier in [".rated"]):
            return util.parse(self.Type, attribute, data, datatype="bool")
        elif attribute in ["seasons", "episodes", "albums", "tracks"]:
            if isinstance(data, dict) and data:
                has_percentage = "percentage" in data
                has_count = "count" in data
                has_latest = "latest" in data
                latest = util.parse(self.Type, "latest", data["latest"], datatype="bool") if has_latest and attribute == "seasons" else False

                if has_latest and attribute != "seasons":
                    raise BuilderValidationError(f"{self.Type} Error: latest is only valid in the seasons filter")
                if latest and (has_percentage or has_count):
                    raise BuilderValidationError(f"{self.Type} Error: Cannot use latest with percentage or count in {attribute} filter.")

                if has_percentage and has_count:
                    raise BuilderValidationError(f"{self.Type} Error: Cannot use both percentage and count in {attribute} filter. Please use one or the other.")

                percentage = None
                count = None

                if has_count:
                    if data["count"] is None:
                        logger.warning(f"{self.Type} Warning: count filter attribute is blank")
                    else:
                        maybe = util.check_num(data["count"])
                        if maybe < 1:  # type: ignore[operator]
                            logger.warning(f"{self.Type} Warning: count filter attribute must be a number 1 or greater")
                        else:
                            count = maybe
                elif has_percentage:
                    if data["percentage"] is None:
                        logger.warning(f"{self.Type} Warning: percentage filter attribute is blank using {self.default_percent} as default")
                        percentage = self.default_percent
                    else:
                        maybe = util.check_num(data["percentage"])
                        if maybe < 0 or maybe > 100:  # type: ignore[operator]
                            logger.warning(f"{self.Type} Warning: percentage filter attribute must be a number 0-100 using {self.default_percent} as default")
                            percentage = self.default_percent
                        else:
                            percentage = maybe
                elif not latest:
                    # Default to percentage if neither is specified
                    percentage = self.default_percent

                final_filters = {}
                if latest:
                    final_filters["latest"] = True
                elif count is not None:
                    final_filters["count"] = count
                else:
                    final_filters["percentage"] = percentage

                for filter_method, filter_data in data.items():
                    filter_attr, filter_modifier, filter_final = self.library.split(filter_method)
                    message = None
                    if filter_final in ["percentage", "count", "latest"]:
                        continue
                    if filter_final not in all_filters:
                        message = f"{self.Type} Error: {filter_final} is not a valid filter attribute"
                    elif filter_attr not in filters[attribute[:-1]] or filter_attr in [
                        "seasons",
                        "episodes",
                        "albums",
                        "tracks",
                    ]:
                        message = f"{self.Type} Error: {filter_final} is not a valid {attribute[:-1]} filter attribute"
                    elif filter_final is None:
                        message = f"{self.Type} Error: {filter_final} filter attribute is blank"
                    else:
                        final_filters[filter_final] = self.validate_attribute(filter_attr, filter_modifier, f"{attribute} {filter_final} filter", filter_data, validate)
                    if message:
                        if validate:
                            raise Failed(message)
                        else:
                            logger.error(message)
                if not final_filters:
                    raise BuilderValidationError(f"{self.Type} Error: no filters found under {attribute}")
                return final_filters
            else:
                raise BuilderValidationError(f"{self.Type} Error: {final} attribute must be a dictionary")
        else:
            raise BuilderValidationError(f"{self.Type} Error: {final} attribute not supported")

    @timings.timed("add_to_collection")
    def add_to_collection(self):
        logger.info("")
        logger.separator(f"Adding to {self.name} {self.Type}", space=False, border=False)
        logger.info("")
        if isinstance(self._remove_item_map, Future):
            # A background read that ends after items were added below would make sync_collection() remove them again. PlexAPI also keeps what it read.
            wait([self._remove_item_map])
        name, collection_items = self.library.get_collection_name_and_items(self.obj if self.obj is not None else self.name, self.smart_label_collection)
        collection_item_keys = {ci.ratingKey for ci in collection_items}
        total = self.limit if self.limit and len(self.found_items) > self.limit else len(self.found_items)
        spacing = len(str(total)) * 2 + 1
        amount_added = 0
        amount_unchanged = 0
        items_added = []
        for i, item in enumerate(self.found_items, 1):
            if self.limit and amount_added + self.beginning_count - len([r for _, r in self.remove_item_map.items() if r is not None]) >= self.limit:
                logger.info(f"{self.Type} Limit reached")
                self.found_items = self.found_items[: i - 1]
                self.found_item_keys = {item.key for item in self.found_items}
                break
            current_operation = "=" if item.ratingKey in collection_item_keys else "+"
            number_text = f"{i}/{total}"
            logger.info(f"{number_text:>{spacing}} | {name} {self.Type} | {current_operation} | {util.item_title(item)}")
            if item.ratingKey in collection_item_keys:
                self.remove_item_map[item.ratingKey] = None
                amount_unchanged += 1
            else:
                items_added.append(item)
                amount_added += 1
                if self.details["changes_webhooks"]:
                    self.notification_additions.append(util.item_set(item, self.library.get_id_from_maps(item.ratingKey)))
        if self.playlist and items_added and self.obj is None:
            self.obj = self.library.create_playlist(self.name, items_added)
            logger.info("")
            logger.info(f"Playlist: {self.name} created")
        elif self.playlist and items_added:
            self.obj.addItems(items_added)  # type: ignore[union-attr]
        elif items_added:
            self.unchanged_obj = None
            self.library.alter_collection(items_added, name, smart_label_collection=self.smart_label_collection)
        if self.do_report and items_added:
            self.library.add_additions(
                self.name,
                [(f"{i.title} ({i.year})" if i.year else i.title, self.library.get_id_from_maps(i.ratingKey)) for i in items_added],
                self.library.is_movie,
            )
        logger.exorcise()
        logger.info("")
        item_label = f"{self.builder_level.capitalize()}{'s' if total > 1 else ''}"
        logger.info(f"{total} {item_label} Processed {amount_added} {item_label} Added")
        return amount_added, amount_unchanged

    @timings.timed("sync_collection")
    def sync_collection(self):
        amount_removed = 0
        items_removed = []
        items = [item for _, item in self.remove_item_map.items() if item is not None]
        if items:
            logger.info("")
            logger.separator(f"Removed from {self.name} {self.Type}", space=False, border=False)
            logger.info("")
            total = len(items)
            spacing = len(str(total)) * 2 + 1
            for i, item in enumerate(items, 1):
                number_text = f"{i}/{total}"
                logger.info(f"{number_text:>{spacing}} | {self.name} {self.Type} | - | {util.item_title(item)}")
                items_removed.append(item)
                amount_removed += 1
                if self.details["changes_webhooks"]:
                    self.notification_removals.append(util.item_set(item, self.library.get_id_from_maps(item.ratingKey)))
            if self.playlist and items_removed:
                self.library.item_reload(self.obj)
                self.obj.removeItems(items_removed)  # type: ignore[union-attr]
            elif items_removed:
                self.unchanged_obj = None
                self.library.alter_collection(items_removed, self.name, smart_label_collection=self.smart_label_collection, add=False)
            if self.do_report and items_removed:
                self.library.add_removed(
                    self.name,
                    [(f"{i.title} ({i.year})" if i.year else i.title, self.library.get_id_from_maps(i.ratingKey)) for i in items_removed],
                    self.library.is_movie,
                )
            logger.info("")
            logger.info(f"{amount_removed} {self.builder_level.capitalize()}{'s' if amount_removed == 1 else ''} Removed")
        return amount_removed

    def check_tmdb_filters(self, tmdb_item, filters_in, is_movie):
        for filter_method, filter_data in filters_in:
            filter_attr, modifier, filter_final = self.library.split(filter_method)
            if self.config.TMDb.item_filter(tmdb_item, filter_attr, modifier, filter_final, filter_data, is_movie, self.current_time) is False:
                return False
        return True

    def check_tvdb_filters(self, tvdb_item, filters_in):
        for filter_method, filter_data in filters_in:
            filter_attr, modifier, filter_final = self.library.split(filter_method)
            if self.config.TVDb.item_filter(tvdb_item, filter_attr, modifier, filter_final, filter_data) is False:
                return False
        return True

    def check_imdb_filters(self, imdb_info, filters_in):
        for filter_method, filter_data in filters_in:
            filter_attr, modifier, filter_final = self.library.split(filter_method)
            if self.config.IMDb.item_filter(imdb_info, filter_attr, modifier, filter_final, filter_data) is False:
                return False
        return True

    def check_missing_filters(self, item_id, is_movie, tmdb_item=None, check_released=False):
        imdb_info = None
        if self.has_tmdb_filters or self.has_imdb_filters or check_released:
            try:
                if tmdb_item is None:
                    if is_movie:
                        tmdb_item = self.config.TMDb.get_movie(item_id)
                    else:
                        tmdb_item = self.config.TMDb.get_show(self.config.Convert.tvdb_to_tmdb(item_id, fail=True))
            except Failed:
                return False
            if self.has_imdb_filters and tmdb_item and tmdb_item.imdb_id:
                try:
                    imdb_info = self.config.IMDb.keywords(tmdb_item.imdb_id, self.language)
                except Failed as e:
                    logger.error(e)
                    return False
        if check_released:
            date_to_check = tmdb_item.release_date if is_movie else tmdb_item.first_air_date  # type: ignore[union-attr]
            if not date_to_check or date_to_check > self.current_time:
                return False
        final_return = True
        if self.has_tmdb_filters or self.has_imdb_filters:
            final_return = False
            for filter_list in self.filters:
                tmdb_f = []
                imdb_f = []
                for k, v in filter_list:
                    if k.split(".")[0] in tmdb_filters:
                        tmdb_f.append((k, v))
                    elif k.split(".")[0] in imdb_filters:
                        imdb_f.append((k, v))
                or_result = True
                if tmdb_f:
                    if not tmdb_item or self.check_tmdb_filters(tmdb_item, tmdb_f, is_movie) is False:
                        or_result = False
                if imdb_f:
                    if not imdb_info or self.check_imdb_filters(imdb_info, imdb_f) is False:
                        or_result = False
                if or_result:
                    final_return = True
        return final_return

    def check_filters(self, item, display):
        final_return = True
        if self.filters and not self.details["only_filter_missing"]:
            logger.ghost(f"Filtering {display} {item.title}")
            item = self.library.reload(item)
            final_return = False
            tmdb_item = None
            tvdb_item = None
            imdb_info = None
            for filter_list in self.filters:
                tmdb_f = []
                tvdb_f = []
                imdb_f = []
                plex_f = []
                for k, v in filter_list:
                    if k.split(".")[0] in tmdb_filters:
                        tmdb_f.append((k, v))
                    elif k.split(".")[0] in tvdb_filters:
                        tvdb_f.append((k, v))
                    elif k.split(".")[0] in imdb_filters:
                        imdb_f.append((k, v))
                    else:
                        plex_f.append((k, v))
                or_result = True
                if tmdb_f:
                    if not tmdb_item and _is_media_item(item, (Movie, Show)):
                        # Jellyfin, Emby and Silo shows usually carry their TMDb ID, which avoids a TVDb-to-TMDb conversion that can fail.
                        native_show_tmdb_id = None if isinstance(item, (Movie, Show)) or self.library.is_movie else getattr(item, "tmdb_id", None)
                        if item.ratingKey not in self.library.movie_rating_key_map and item.ratingKey not in self.library.show_rating_key_map and not native_show_tmdb_id:
                            logger.warning(f"Filter Error: No {'TMDb' if self.library.is_movie else 'TVDb'} ID found for {item.title}")
                            or_result = False
                        else:
                            try:
                                if item.ratingKey in self.library.movie_rating_key_map:
                                    tmdb_item = self.config.TMDb.get_movie(self.library.movie_rating_key_map[item.ratingKey])
                                elif native_show_tmdb_id:
                                    tmdb_item = self.config.TMDb.get_show(native_show_tmdb_id)
                                else:
                                    tmdb_item = self.config.TMDb.get_show(
                                        self.config.Convert.tvdb_to_tmdb(self.library.show_rating_key_map[item.ratingKey], fail=True),
                                    )
                            except tmdb.NotFound as e:
                                logger.debug(e)
                                or_result = False
                            except Failed as e:
                                logger.error(e)
                                or_result = False
                    if not tmdb_item or self.check_tmdb_filters(tmdb_item, tmdb_f, item.ratingKey in self.library.movie_rating_key_map) is False:
                        or_result = False
                if tvdb_f:
                    if not tvdb_item and _is_media_item(item, Show):
                        if item.ratingKey not in self.library.show_rating_key_map:
                            logger.warning(f"Filter Error: No TVDb ID found for {item.title}")
                            or_result = False
                        else:
                            try:
                                tvdb_item = self.config.TVDb.get_tvdb_obj(self.library.show_rating_key_map[item.ratingKey])
                            except tvdb.NotFound as e:
                                logger.debug(e)
                                or_result = False
                            except tvdb.CircuitOpen:
                                or_result = False
                            except tvdb.Unavailable as e:
                                logger.warning(e)
                                or_result = False
                            except Failed as e:
                                logger.error(e)
                                or_result = False
                    if not tvdb_item or self.check_tvdb_filters(tvdb_item, tvdb_f) is False:
                        or_result = False
                if imdb_f:
                    if not imdb_info and _is_media_item(item, (Movie, Show)):
                        if item.ratingKey not in self.library.imdb_rating_key_map:
                            logger.warning(f"Filter Error: No IMDb ID found for {item.title}")
                            or_result = False
                        else:
                            try:
                                imdb_info = self.config.IMDb.keywords(self.library.imdb_rating_key_map[item.ratingKey], self.language)
                            except Failed as e:
                                logger.error(e)
                                or_result = False
                    if not imdb_info or self.check_imdb_filters(imdb_info, imdb_f) is False:
                        or_result = False
                if plex_f and self.library.check_filters(item, plex_f, self.current_time) is False:
                    or_result = False
                if or_result:
                    final_return = True
        return final_return

    def check_value_filter(self, item):
        # AND post-filter on runtime-fetched values (counterpart to library_search for non-Plex values). Excludes the item on any failed/missing/unmet condition.
        if not self.value_filters:
            return True
        passed = True
        logged_missing = set()
        for variable_name, comparator, threshold in self.value_filters:
            try:
                value = self.library.fetch_overlay_value(item, variable_name)
            except Failed as e:
                logger.trace(f"Value Filter: {e}")
                passed = False
                continue
            if value is None:
                if variable_name not in logged_missing:
                    logger.trace(f"Value Filter: No '{variable_name}' found for {item.title}")
                    logged_missing.add(variable_name)
                passed = False
                continue
            if comparator == "gte" and not value >= threshold:
                passed = False
            elif comparator == "gt" and not value > threshold:
                passed = False
            elif comparator == "lt" and not value < threshold:
                passed = False
            elif comparator == "lte" and not value <= threshold:
                passed = False
        for var in sorted(logged_missing):
            logger.warning(f"Overlay Warning: No '{var}' found for '{item.title}'")
        return passed

    def _prefetch_mdblist_value_filters(self, items):
        if getattr(getattr(self.config, "MDBList", None), "limit", False) is not False:
            return
        variables = sorted({variable_name for variable_name, _, _ in self.value_filters if variable_name.startswith("mdb")})
        if not variables:
            return
        pending = []
        for item in items:
            if self.config.Cache:
                needs_fetch = False
                for variable in variables:
                    cached_value, expired = self.config.Cache.query_overlay_value_cache(self.library.overlay_cache_key(item), variable)
                    if cached_value is None or expired:
                        needs_fetch = True
                        break
                if not needs_fetch:
                    continue
            pending.append(item)
        if pending:
            self.library.prefetch_mdblist(pending)

    def _prefetch_imdb_value_filters(self, items):
        """Batch IMDb ratings for value-filter items that were not in the library preload."""
        pending = []
        for item in items:
            if self.config.Cache:
                cached_value, expired = self.config.Cache.query_overlay_value_cache(item.ratingKey, "imdb_rating")
                if cached_value is not None and not expired:
                    continue
            pending.append(item)
        if pending:
            self.library.prefetch_imdb(pending, ratings=True)

    def display_filters(self):
        if self.filters:
            for filter_list in self.filters:
                logger.info("")
                for filter_key, filter_value in filter_list:
                    logger.info(f"Collection Filter {filter_key}: {filter_value}")

    def _record_missing_music(self, level, item):
        if level not in ("artist", "album", "track"):
            raise ValueError(f"Unsupported music level: {level}")
        missing = getattr(self, f"missing_{level}s")
        if item not in missing:
            missing.append(item)

    def _report_missing_music(self):
        for level, label in (("artist", "Artist"), ("album", "Album"), ("track", "Track")):
            missing = getattr(self, f"missing_{level}s", [])
            if not missing:
                continue
            title_keys = {"artist": ("name",), "album": ("artist", "name"), "track": ("artist", "album", "name")}[level]
            log_title_keys = ("artist", "name") if level == "track" else title_keys
            if self.details["show_missing"] is True:
                logger.info("")
                logger.separator(f"Missing {label}s from Library: {self.library.name}", space=False, border=False)
                logger.info("")
            report_items = []
            for index, item in enumerate(missing, 1):
                name = " - ".join(str(item[key]) for key in title_keys if item.get(key))
                mbid = item.get("mbid") or None
                report_items.append((name, mbid))
                if self.details["show_missing"] is True:
                    reason = " [Ambiguous Plex match]" if item.get("reason") == "ambiguous" else ""
                    log_name = " - ".join(str(item[key]) for key in log_title_keys if item.get(key))
                    logger.info(f"{index}/{len(missing)} {self.name} {self.Type} | ? | {log_name}{reason}")
            logger.info("")
            logger.info(f"{len(missing)} {label}{'s' if len(missing) != 1 else ''} Missing")
            if self.do_report:
                self.library.add_missing(self.name, report_items, False, is_music=True if level == "artist" else level)

    def _add_missing_music_to_lidarr(self):
        lidarr_conn = getattr(self.library, "Lidarr", None)
        lidarr_details = getattr(self, "lidarr_details", None)
        add_missing = lidarr_details.get("add_missing", False) if lidarr_details is not None else getattr(lidarr_conn, "add_missing", False)
        if not lidarr_conn or not add_missing:
            return
        if getattr(self, "smart_url", None) or getattr(self, "collectionless", False) or getattr(self, "playlist", False):
            return
        albums = []
        for item in getattr(self, "missing_albums", []):
            if item.get("reason") == "ambiguous":
                continue
            label = " - ".join(str(item[key]) for key in ("artist", "name") if item.get(key))
            albums.append((item.get("mbid") or None, label or None))
        if albums:
            try:
                lidarr_conn.add_albums(albums)
            except Failed as e:
                logger.error(e)

    def run_missing(self):
        added_to_radarr = 0
        added_to_sonarr = 0
        i = 0
        total_ids = len(self.missing_movies)
        if len(self.missing_movies) > 0 and (self.library.is_movie or self.is_playlist):
            if self.details["show_missing"] is True:
                logger.info("")
                logger.separator(f"Missing Movies from Library: {self.library.name}", space=False, border=False)
                logger.info("")
            missing_movies_with_names = []
            filtered_movies_with_names = []
            for missing_id in self.missing_movies:
                i += 1
                movie = self._safe_tmdb_lookup(self.config.TMDb.get_movie, missing_id, "movie")
                if movie is None:
                    continue
                current_title = f"{movie.title} ({movie.release_date.year})" if movie.release_date else movie.title
                if self.check_missing_filters(missing_id, True, tmdb_item=movie, check_released=self.details["missing_only_released"]):
                    missing_movies_with_names.append((current_title, missing_id))
                    if self.details["show_missing"] is True:
                        logger.info(f"{i}/{total_ids} {self.name} {self.Type} | ? | {current_title} (TMDb: {missing_id})")
                    else:
                        logger.ghost(f"Parsing ID {i}/{total_ids}")
                else:
                    filtered_movies_with_names.append((current_title, missing_id))
                    if self.details["show_filtered"] is True and self.details["show_missing"] is True:
                        logger.info(f"{i}/{total_ids} {self.name} {self.Type} | ? | {current_title} (TMDb: {missing_id})")
                    else:
                        logger.ghost(f"Parsing ID {i}/{total_ids}")
            logger.info("")
            logger.info(f"{len(missing_movies_with_names)} Movie{'s' if len(missing_movies_with_names) > 1 else ''} Missing")
            if len(missing_movies_with_names) > 0:
                if self.do_report:
                    self.library.add_missing(self.name, missing_movies_with_names, True)
                if self.run_again or (self.library.Radarr and (self.radarr_details["add_missing"] or "item_radarr_tag" in self.item_details)) or self.seerr_details["add_missing"]:
                    missing_tmdb_ids = [missing_id for title, missing_id in missing_movies_with_names]
                    if self.library.Radarr:
                        if self.radarr_details["add_missing"]:
                            try:
                                added = self.library.Radarr.add_tmdb(missing_tmdb_ids, **self.radarr_details)
                                self.added_to_radarr.extend([{"title": movie.title, "id": movie.tmdbId} for movie in added])
                                added_to_radarr += len(added)
                            except Failed as e:
                                logger.error(e)
                            except ArrException as e:
                                logger.stacktrace()
                                logger.error(f"Arr Error: {e}")
                        if "item_radarr_tag" in self.item_details:
                            try:
                                self.library.Radarr.edit_tags(
                                    missing_tmdb_ids,
                                    self.item_details["item_radarr_tag"],
                                    self.item_details["apply_tags"],
                                )
                            except Failed as e:
                                logger.error(e)
                            except ArrException as e:
                                logger.stacktrace()
                                logger.error(f"Arr Error: {e}")
                    if self.seerr_details["add_missing"]:
                        self._send_seerr_requests(missing_movies_with_names, "movie")
                    if self.run_again:
                        self.run_again_movies.extend(missing_tmdb_ids)
            if len(filtered_movies_with_names) > 0 and self.do_report:
                self.library.add_filtered(self.name, filtered_movies_with_names, True)
        i = 0
        total_ids = len(self.missing_shows)
        if len(self.missing_shows) > 0 and (self.library.is_show or self.is_playlist):
            if self.details["show_missing"] is True:
                logger.info("")
                logger.separator(f"Missing Shows from Library: {self.name}", space=False, border=False)
                logger.info("")
            missing_shows_with_names = []
            filtered_shows_with_names = []
            for missing_id in self.missing_shows:
                i += 1
                try:
                    title = self.config.TVDb.get_tvdb_obj(missing_id).title
                except tvdb.NotFound as e:
                    # TVDb ID is stale (e.g. TMDb still points at a series TVDb no longer has); not user-actionable, log quietly
                    logger.debug(e)
                    continue
                except tvdb.CircuitOpen:
                    break
                except tvdb.Unavailable as e:
                    # TVDb didn't return usable content in time; not a confirmed absence, may resolve on a later run
                    logger.warning(e)
                    continue
                except Failed as e:
                    logger.error(e)
                    continue
                if self.check_missing_filters(missing_id, False, check_released=self.details["missing_only_released"]):
                    missing_shows_with_names.append((title, missing_id))
                    if self.details["show_missing"] is True:
                        logger.info(f"{i}/{total_ids} {self.name} {self.Type} | ? | {title} (TVDb: {missing_id})")
                    else:
                        logger.ghost(f"Parsing ID {i}/{total_ids}")
                else:
                    filtered_shows_with_names.append((title, missing_id))
                    if self.details["show_filtered"] is True and self.details["show_missing"] is True:
                        logger.info(f"{i}/{total_ids} {self.name} {self.Type} | ? | {title} (TVDb: {missing_id})")
                    else:
                        logger.ghost(f"Parsing ID {i}/{total_ids}")
            logger.info("")
            logger.info(f"{len(missing_shows_with_names)} Show{'s' if len(missing_shows_with_names) > 1 else ''} Missing")
            if len(missing_shows_with_names) > 0:
                if self.do_report:
                    self.library.add_missing(self.name, missing_shows_with_names, False)
                if self.run_again or (self.library.Sonarr and (self.sonarr_details["add_missing"] or "item_sonarr_tag" in self.item_details)) or self.seerr_details["add_missing"]:
                    missing_tvdb_ids = [missing_id for title, missing_id in missing_shows_with_names]
                    if self.library.Sonarr:
                        if self.sonarr_details["add_missing"]:
                            try:
                                added = self.library.Sonarr.add_tvdb(missing_tvdb_ids, **self.sonarr_details)
                                self.added_to_sonarr.extend([{"title": show.title, "id": show.tvdbId} for show in added])
                                added_to_sonarr += len(added)
                            except Failed as e:
                                logger.error(e)
                            except ArrException as e:
                                logger.stacktrace()
                                logger.error(f"Arr Error: {e}")
                        if "item_sonarr_tag" in self.item_details:
                            try:
                                self.library.Sonarr.edit_tags(
                                    missing_tvdb_ids,
                                    self.item_details["item_sonarr_tag"],
                                    self.item_details["apply_tags"],
                                )
                            except Failed as e:
                                logger.error(e)
                            except ArrException as e:
                                logger.stacktrace()
                                logger.error(f"Arr Error: {e}")
                    if self.seerr_details["add_missing"]:
                        self._send_seerr_requests(missing_shows_with_names, "tv")
                    if self.run_again:
                        self.run_again_shows.extend(missing_tvdb_ids)
            if len(filtered_shows_with_names) > 0 and self.do_report:
                self.library.add_filtered(self.name, filtered_shows_with_names, False)
        if len(self.missing_parts) > 0 and self.library.is_show:
            if self.details["show_missing"] is True:
                for missing in self.missing_parts:
                    logger.info(f"{self.name} {self.Type} | ? | {missing}")
            if self.do_report:
                self.library.add_missing(self.name, self.missing_parts, False)
        if self.library.is_music:
            self._report_missing_music()
            self._add_missing_music_to_lidarr()
        if getattr(self, "seerr_details", {}).get("add_existing", False):
            existing_movies = []
            existing_shows = []
            for item in self.found_items:
                media_type = "movie" if _is_media_item(item, Movie) else "tv" if _is_media_item(item, Show) else None
                if media_type is None:
                    continue
                id_map_name = "movie_rating_key_map" if media_type == "movie" else "show_rating_key_map"
                media_id = None
                matches = []
                for pl_library in self.libraries:
                    id_map = getattr(pl_library, id_map_name, {})
                    if item.ratingKey not in id_map:
                        continue
                    cached_item = pl_library.cached_items.get(item.ratingKey)
                    if cached_item and cached_item[0] is item:
                        media_id = id_map[item.ratingKey]
                        break
                    matches.append(id_map[item.ratingKey])
                if media_id is None and len(matches) == 1:
                    media_id = matches[0]
                if media_id is None:
                    logger.warning(f"Seerr Warning: Unable to resolve {media_type} ID for existing item {util.item_title(item)}")
                    continue
                entry = (util.item_title(item), media_id)
                (existing_movies if media_type == "movie" else existing_shows).append(entry)
            if existing_movies:
                self._send_seerr_requests(existing_movies, "movie")
            if existing_shows:
                self._send_seerr_requests(existing_shows, "tv")
        return added_to_radarr, added_to_sonarr

    @timings.timed("load_collection_items")
    def load_collection_items(self):
        if self.music_playlist_smart:
            self.items = []
        elif self.build_collection and self.obj is not None:
            self.items = self.library.get_collection_items(self.obj if self.unchanged_obj is None else self.unchanged_obj, self.smart_label_collection)
            self.unchanged_obj = None
        elif not self.build_collection:
            logger.info("")
            logger.separator(f"Items Found for {self.name} {self.Type}", space=False, border=False)
            logger.info("")
            self.items = self.found_items
        if not self.items and self.mdb_list_arr_ids is None:
            raise Failed(f"Plex Error: No {self.Type} items found")

    def _music_playlist_result_count(self, filter_url):
        result_type = self.smart_filter_result_type
        if result_type is None:
            if "artist." in filter_url or "unmatched=" in filter_url:
                result_type = "artist"
            elif "album." in filter_url:
                result_type = "album"
            else:
                result_type = "track"
        result_type_key = plex.sort_types[result_type][1]
        query_parts = filter_url.split("?", 1)
        if len(query_parts) == 2:
            query = "&".join(f"type={result_type_key}" if part.startswith("type=") else part for part in query_parts[1].split("&"))
            filter_url = f"?{query}"
        return len(self.library.fetchItems(filter_url))

    def _safe_tmdb_lookup(self, getter, tmdb_id, item_type):
        try:
            return getter(tmdb_id)
        except Failed as e:
            logger.error(e)
        except TMDbException as e:
            logger.warning(f"TMDb Warning: unable to load {item_type} TMDb ID {tmdb_id}; skipping item: {e}")

    def _batch_item_label_edits(self, label_edits):
        # Thin wrapper kept for call-site compatibility with upstream #3435; grouping logic now shared with genre via _batch_item_tag_edits.
        self._batch_item_tag_edits("label", label_edits)

    def _batch_item_tag_edits(self, attr, tag_edits):
        # Same per-library/per-type grouping upstream #3435 built for labels, generalized so genre batching gets the same mixed-library/mixed-type safety.
        libraries = []
        for library in self.libraries or [self.library]:
            if all(library is not current for current in libraries):
                libraries.append(library)

        for operation, edits in tag_edits.items():
            remove = operation == "remove"
            for tag, items in edits.items():
                grouped_items = {}
                fallback_items = []
                for item in items:
                    section_id = getattr(item, "librarySectionID", None)
                    item_type = getattr(item, "type", None)
                    matching_library_index = None
                    if len(libraries) == 1 and section_id is None:
                        matching_library_index = 0
                    else:
                        for library_index, library in enumerate(libraries):
                            if str(getattr(library.Plex, "key", "")) == str(section_id):
                                matching_library_index = library_index
                                break
                    if matching_library_index is not None:
                        grouped_items.setdefault((matching_library_index, item_type), []).append(item)
                    else:
                        fallback_items.append(item)

                for (library_index, _), edit_items in grouped_items.items():
                    library = libraries[library_index]
                    batch_size = library.plex_bulk_edit_batch_size or len(edit_items)
                    logger.info(f"Plex {attr.title()} Update: {'Removing' if remove else 'Adding'} {tag} {'from' if remove else 'to'} {len(edit_items)} Item{'s' if len(edit_items) != 1 else ''}")
                    for i in range(0, len(edit_items), batch_size):
                        batch_items = edit_items[i : i + batch_size]
                        library.Plex.batchMultiEdits(batch_items)
                        library.Plex.editTags(attr, tag, remove=remove)
                        library._save_multi_edits_with_retry()
                        for item in batch_items:
                            library.cached_items.pop(item.ratingKey, None)

                for item in fallback_items:
                    logger.warning(f"Plex Warning: Unable to batch {attr} update for {util.item_title(item)}; using an individual edit")
                    self.library.tag_edit(item, attr, tag, remove=remove)
                    for library in libraries:
                        library.cached_items.pop(item.ratingKey, None)

    def _batch_item_field_edits(self, field_edits):
        # Same per-library/per-type grouping as _batch_item_tag_edits, for the single-value fields (item_critic/audience/user_rating) gains-clean batches.
        libraries = []
        for library in self.libraries or [self.library]:
            if all(library is not current for current in libraries):
                libraries.append(library)

        for plex_attr, (value, items) in field_edits.items():
            grouped_items = {}
            fallback_items = []
            for item in items:
                section_id = getattr(item, "librarySectionID", None)
                item_type = getattr(item, "type", None)
                matching_library_index = None
                if len(libraries) == 1 and section_id is None:
                    matching_library_index = 0
                else:
                    for library_index, library in enumerate(libraries):
                        if str(getattr(library.Plex, "key", "")) == str(section_id):
                            matching_library_index = library_index
                            break
                if matching_library_index is not None:
                    grouped_items.setdefault((matching_library_index, item_type), []).append(item)
                else:
                    fallback_items.append(item)

            for (library_index, _), edit_items in grouped_items.items():
                library = libraries[library_index]
                batch_size = library.plex_bulk_edit_batch_size or len(edit_items)
                logger.info(f"Plex Field Update: Setting {plex_attr} to {value} for {len(edit_items)} Item{'s' if len(edit_items) != 1 else ''}")
                for i in range(0, len(edit_items), batch_size):
                    batch_items = edit_items[i : i + batch_size]
                    library.Plex.batchMultiEdits(batch_items)
                    library.Plex.editField(plex_attr, value)
                    library._save_multi_edits_with_retry()
                    for item in batch_items:
                        library.cached_items.pop(item.ratingKey, None)

            for item in fallback_items:
                logger.warning(f"Plex Warning: Unable to batch field update for {util.item_title(item)}; using an individual edit")
                item.editField(plex_attr, value)
                for library in libraries:
                    library.cached_items.pop(item.ratingKey, None)

    def update_item_details(self):
        logger.info("")
        logger.separator(f"Updating Metadata of the Items in {self.name} {self.Type}", space=False, border=False)
        logger.info("")

        silo = getattr(getattr(self.library, "server", None), "type_name", None) == "silo"
        if silo:
            for attribute in ("item_label", "item_label.remove", "item_label.sync", "non_item_remove_label"):
                if attribute in self.item_details:
                    logger.warning(f"Silo Warning: {attribute} is not supported by this server; skipping")
                    self.item_details.pop(attribute)

        add_tags = self.item_details["item_label"] if "item_label" in self.item_details else None
        remove_tags = self.item_details["item_label.remove"] if "item_label.remove" in self.item_details else None
        sync_tags = self.item_details["item_label.sync"] if "item_label.sync" in self.item_details else None

        add_genres = self.item_details["item_genre"] if "item_genre" in self.item_details else None
        remove_genres = self.item_details["item_genre.remove"] if "item_genre.remove" in self.item_details else None
        sync_genres = self.item_details["item_genre.sync"] if "item_genre.sync" in self.item_details else None

        label_edits = {"add": {}, "remove": {}}
        genre_edits = {"add": {}, "remove": {}}
        if "non_item_remove_label" in self.item_details:
            rk_compare = {item.ratingKey for item in self.items}
            for non_item in self.library.search(label=self.item_details["non_item_remove_label"], libtype=self.builder_level):
                if non_item.ratingKey not in rk_compare:
                    non_item = self.library.reload(non_item)
                    current_labels = [label.tag for label in self.library.item_labels(non_item)]
                    non_item_remove_tags = [tag for tag in current_labels if tag in self.item_details["non_item_remove_label"]]
                    for tag in non_item_remove_tags:
                        label_edits["remove"].setdefault(tag, []).append(non_item)
                    if non_item_remove_tags:
                        logger.info(f"{non_item.title[:25]:<25} | Label | -{', -'.join(non_item_remove_tags)}")

        tmdb_paths = []
        tvdb_paths = []
        # Label/genre edits for every item are deferred and batched once after the loop instead of one edit_tags() call per item.
        # item_critic/audience/user_rating each set one fixed value for the whole collection, so items needing the change can be batched the same way.
        rating_targets = {}
        for _rating in ["item_critic_rating", "item_audience_rating", "item_user_rating"]:
            if _rating in self.item_details:
                rating_targets[plex.attribute_translation[_rating[5:]]] = (_rating, self.item_details[_rating])
        rating_batch_items = {}
        for item in self.items:
            item = self.library.reload(item)
            current_labels = (["Overlay"] if self.library.item_has_overlay(item) else []) if silo else [la.tag for la in self.library.item_labels(item)]
            if "item_assets" in self.item_details and self.asset_directory and "Overlay" not in current_labels:
                self.library.find_and_upload_assets(item, current_labels, asset_directory=self.asset_directory)
            if add_tags or remove_tags or sync_tags is not None:
                item_add_tags = [tag for tag in (add_tags or []) + (sync_tags or []) if tag not in current_labels]
                item_remove_tags = [tag for tag in current_labels if (sync_tags is not None and tag not in (sync_tags or [])) or tag in (remove_tags or [])]
                for operation, tags in [("add", item_add_tags), ("remove", item_remove_tags)]:
                    for tag in tags:
                        label_edits[operation].setdefault(tag, []).append(item)
                display = []
                if item_add_tags:
                    display.append(f"+{', +'.join(item_add_tags)}")
                if item_remove_tags:
                    display.append(f"-{', -'.join(item_remove_tags)}")
                if display:
                    logger.info(f"{item.title[:25]:<25} | Label | {', '.join(display)}")

            if add_genres or remove_genres or sync_genres is not None:
                current_genres = [ge.tag for ge in getattr(item, "genres", [])]
                item_add_genres = [tag for tag in (add_genres or []) + (sync_genres or []) if tag not in current_genres]
                item_remove_genres = [tag for tag in current_genres if (sync_genres is not None and tag not in (sync_genres or [])) or tag in (remove_genres or [])]
                for operation, tags in [("add", item_add_genres), ("remove", item_remove_genres)]:
                    for tag in tags:
                        genre_edits[operation].setdefault(tag, []).append(item)
                display = []
                if item_add_genres:
                    display.append(f"+{', +'.join(item_add_genres)}")
                if item_remove_genres:
                    display.append(f"-{', -'.join(item_remove_genres)}")
                if display:
                    logger.info(f"{item.title[:25]:<25} | Genre | {', '.join(display)}")
            if "item_edition" in self.item_details and getattr(item, "editionTitle", None) != self.item_details["item_edition"]:
                if hasattr(item, "editEditionTitle"):
                    try:
                        self.library.query_data(item.editEditionTitle, self.item_details["item_edition"])
                        logger.info(f"{item.title[:25]:<25} | Edition | {self.item_details['item_edition']}")
                    except BadRequest as e:
                        logger.error(f"Plex Error: Edition update failed for {item.title}: {e}")
                else:
                    logger.error(f"Plex Error: Edition cannot be edited on {item.title}")

            for plex_attr, (_rating, target_rating) in rating_targets.items():
                current_rating = getattr(item, plex_attr)
                if current_rating != target_rating:
                    rating_batch_items.setdefault(plex_attr, []).append(item)
                    logger.info(f"{item.title[:25]:<25} | {_rating[5:].replace('_', ' ').title()} | {target_rating}")

            path = None
            if (
                "item_radarr_tag" in self.item_details
                or self.radarr_details["add_existing"]
                or self.radarr_details["upgrade_existing"]
                or self.radarr_details["monitor_existing"]
                or "item_sonarr_tag" in self.item_details
                or self.sonarr_details["add_existing"]
                or self.sonarr_details["upgrade_existing"]
                or self.sonarr_details["monitor_existing"]
            ):
                if item.locations:
                    if self.library.is_movie:
                        path = util.media_dirname(item.locations[0])
                    elif self.library.is_show:
                        path = str(item.locations[0])
                if not path:
                    logger.error(f"Plex Error: No location found for {item.title}: {item.locations}")
            if path and self.library.Radarr and item.ratingKey in self.library.movie_rating_key_map:
                path = path.replace(self.library.Radarr.plex_path, self.library.Radarr.radarr_path)
                path = path[:-1] if path.endswith(("/", "\\")) else path
                tmdb_paths.append((self.library.movie_rating_key_map[item.ratingKey], path))
            if path and self.library.Sonarr and item.ratingKey in self.library.show_rating_key_map:
                path = path.replace(self.library.Sonarr.plex_path, self.library.Sonarr.sonarr_path)
                path = path[:-1] if path.endswith(("/", "\\")) else path
                tvdb_paths.append((self.library.show_rating_key_map[item.ratingKey], path))
            if any([mn in plex.item_advance_keys for mn in self.item_details]) and hasattr(item, "preferences"):
                advance_edits = {}
                prefs = [p.id for p in item.preferences()]
                for method_name, method_data in self.item_details.items():
                    if method_name in plex.item_advance_keys:
                        key, options = plex.item_advance_keys[method_name]
                        if key in prefs and getattr(item, key) != options[method_data]:
                            advance_edits[key] = options[method_data]
                if advance_edits:
                    logger.debug(f"Metadata Update: {advance_edits}")
                    if self.library.edit_advance(item, advance_edits):
                        logger.info(f"{item.title} Advanced Metadata Update Successful")
                    else:
                        logger.error(f"{item.title} Advanced Metadata Update Failed")

            if "item_tmdb_season_titles" in self.item_details and item.ratingKey in self.library.show_rating_key_map:
                tmdb_id = self.config.Convert.tvdb_to_tmdb(self.library.show_rating_key_map[item.ratingKey])
                tmdb_show = self._safe_tmdb_lookup(self.config.TMDb.get_show, tmdb_id, "show")
                if tmdb_show:
                    names = {s.season_number: s.name for s in tmdb_show.seasons}
                    for season in self.library.query(item.seasons):
                        if season.index in names and season.title != names[season.index]:
                            season.editTitle(names[season.index])

            # Locking should come before refreshing since refreshing can change metadata (i.e. if specified to both lock
            # background/poster and also refreshing, assume that the item background/poster should be kept)
            if "item_lock_background" in self.item_details:
                self.library.query(item.lockArt if self.item_details["item_lock_background"] else item.unlockArt)
            if "item_lock_poster" in self.item_details:
                self.library.query(item.lockPoster if self.item_details["item_lock_poster"] else item.unlockPoster)
            if "item_lock_square_art" in self.item_details:
                self.library.query(item.lockSquareArt if self.item_details["item_lock_square_art"] else item.unlockSquareArt)
            if "item_lock_title" in self.item_details:
                self.library.edit_query(item, {"title.locked": 1 if self.item_details["item_lock_title"] else 0})
            if "item_refresh" in self.item_details:
                delay = self.item_details["item_refresh_delay"] if "item_refresh_delay" in self.item_details else self.library.item_refresh_delay
                if delay > 0:
                    time.sleep(delay)
                self.library.query(item.refresh)

            if "item_analyze" in self.item_details:
                logger.info(f"Executing Analyze on {item.title}")
                item.analyze()

        self._batch_item_label_edits(label_edits)
        self._batch_item_tag_edits("genre", genre_edits)
        field_edits = {plex_attr: (rating_targets[plex_attr][1], batch_items) for plex_attr, batch_items in rating_batch_items.items() if batch_items}
        if field_edits:
            self._batch_item_field_edits(field_edits)

        if self.library.Radarr and tmdb_paths:
            try:
                if "item_radarr_tag" in self.item_details:
                    self.library.Radarr.edit_tags(
                        [t[0] if isinstance(t, tuple) else t for t in tmdb_paths],
                        self.item_details["item_radarr_tag"],
                        self.item_details["apply_tags"],
                    )
                if self.radarr_details["add_existing"] or self.radarr_details["upgrade_existing"] or self.radarr_details["monitor_existing"]:
                    added = self.library.Radarr.add_tmdb(tmdb_paths, **self.radarr_details)
                    self.added_to_radarr.extend([{"title": movie.title, "id": movie.tmdbId} for movie in added])
            except Failed as e:
                logger.error(e)
            except ArrException as e:
                logger.stacktrace()
                logger.error(f"Arr Error: {e}")

        if self.library.Sonarr and tvdb_paths:
            try:
                if "item_sonarr_tag" in self.item_details:
                    self.library.Sonarr.edit_tags(
                        [t[0] if isinstance(t, tuple) else t for t in tvdb_paths],
                        self.item_details["item_sonarr_tag"],
                        self.item_details["apply_tags"],
                    )
                if self.sonarr_details["add_existing"] or self.sonarr_details["upgrade_existing"] or self.sonarr_details["monitor_existing"]:
                    added = self.library.Sonarr.add_tvdb(tvdb_paths, **self.sonarr_details)
                    self.added_to_sonarr.extend([{"title": show.title, "id": show.tvdbId} for show in added])
            except Failed as e:
                logger.error(e)
            except ArrException as e:
                logger.stacktrace()
                logger.error(f"Arr Error: {e}")

    @property
    def remove_item_map(self):
        # Resolves the deferred thread_pool fetch (see __init__) on first real use - usually already done by the time add_to_collection() reaches it.
        if isinstance(self._remove_item_map, Future):
            self._remove_item_map = self._remove_item_map.result()
        return self._remove_item_map

    @remove_item_map.setter
    def remove_item_map(self, value):
        self._remove_item_map = value

    def _resolve_remove_item_map(self):
        # Playlists need len() below so they fetch eagerly; sync collections don't need this until add_to_collection(), so it's deferred to thread_pool when prefetch_collection_children is enabled - see remove_item_map property.
        if not self.playlist and self.config.thread_pool is not None and self.config.general["threading"]["prefetch_collection_children"]:
            obj, smart_label_collection = self.obj, self.smart_label_collection
            return self.config.thread_pool.submit(lambda: {i.ratingKey: i for i in self.library.get_collection_items(obj, smart_label_collection)})
        return {i.ratingKey: i for i in self.library.get_collection_items(self.obj, self.smart_label_collection)}

    @staticmethod
    def _collection_child_count(obj):
        # Plex returns None for childCount on genuinely-empty separator collections - treat as 0, not a TypeError (builder.py fix, 2026-07-30).
        return obj.childCount or 0

    def update_smart_filter(self, check_url):
        # An unresolved filter URL is never a valid target for an existing collection: a smart_label collection whose
        # label isn't currently in Plex resolves to None, and build_smart_filter() turns that into the bogus
        # `.../allNone` URI, wiping the collection's real filter (builder.py fix, 2026-10-06).
        if self.obj is None or check_url is None:
            return
        if check_url != self.library.smart_filter(self.obj):
            self.library.update_smart_collection(self.obj, check_url)
            logger.info(f"Metadata: Smart Collection updated to {check_url}")

    @timings.timed("load_collection")
    def load_collection(self):
        if self.obj is None and self.music_playlist_smart:
            self.library.create_smart_playlist(self.name, self.smart_url)
            logger.debug(f"Smart Playlist Created: {self.smart_url}")
        elif self.obj is None and self.smart_url:
            self.library.create_smart_collection(self.name, self.smart_type_key, self.smart_url, self.ignore_blank_results)
            logger.debug(f"Smart Collection Created: {self.smart_url}")
        elif self.obj is None and self.blank_collection:
            self.library.create_blank_collection(self.name)
        elif self.smart_label_collection:
            try:
                if not self.library.smart_label_check(self.name):
                    raise Failed
                smart_type, _, self.smart_url = self.build_filter("smart_label", self.smart_label, default_sort="random")
                if self.obj is None:
                    self.library.create_smart_collection(self.name, smart_type, self.smart_url, self.ignore_blank_results)
            except Failed:
                raise Failed(f"{self.Type} Error: Label: {self.name} was not added to any items in the Library")
        self.obj = self.library.get_playlist(self.name) if self.playlist else self.library.get_collection(self.name, force_search=True)
        if self.unchanged_obj is not None and self.unchanged_obj.ratingKey != self.obj.ratingKey:
            self.unchanged_obj = None  # Another collection with the same name
        if not self.exists:
            self.created = True

    @timings.timed("update_details")
    def update_details(self):
        updated_details = []
        logger.info("")
        logger.separator(f"Updating Metadata of {self.name} {self.Type}", space=False, border=False)
        logger.info("")
        if "summary" in self.summaries:
            summary = ("summary", self.summaries["summary"])
        elif "translation" in self.summaries:
            summary = ("translation", self.summaries["translation"])
        elif "ytmusic_list" in self.summaries:
            summary = ("ytmusic_list", self.summaries["ytmusic_list"])
        elif "tmdb_description" in self.summaries:
            summary = ("tmdb_description", self.summaries["tmdb_description"])
        elif "tvdb_description" in self.summaries:
            summary = ("tvdb_description", self.summaries["tvdb_description"])
        elif "letterboxd_description" in self.summaries:
            summary = ("letterboxd_description", self.summaries["letterboxd_description"])
        elif "tmdb_summary" in self.summaries:
            summary = ("tmdb_summary", self.summaries["tmdb_summary"])
        elif "tvdb_summary" in self.summaries:
            summary = ("tvdb_summary", self.summaries["tvdb_summary"])
        elif "tmdb_biography" in self.summaries:
            summary = ("tmdb_biography", self.summaries["tmdb_biography"])
        elif "tmdb_person" in self.summaries:
            summary = ("tmdb_person", self.summaries["tmdb_person"])
        elif "tmdb_collection_details" in self.summaries:
            summary = ("tmdb_collection_details", self.summaries["tmdb_collection_details"])
        elif "yamtrack_list_details" in self.summaries:
            summary = ("yamtrack_list_details", self.summaries["yamtrack_list_details"])
        elif "mdblist_list_details" in self.summaries:
            summary = ("mdblist_list_details", self.summaries["mdblist_list_details"])
        elif "flicklist_list_details" in self.summaries:
            summary = ("flicklist_list_details", self.summaries["flicklist_list_details"])
        elif "listrr_list_details" in self.summaries:
            summary = ("listrr_list_details", self.summaries["listrr_list_details"])
        elif "wetrakr_list_details" in self.summaries:
            summary = ("wetrakr_list_details", self.summaries["wetrakr_list_details"])
        elif "floppy_list_details" in self.summaries:
            summary = ("floppy_list_details", self.summaries["floppy_list_details"])
        elif "tmdb_list_details" in self.summaries:
            summary = ("tmdb_list_details", self.summaries["tmdb_list_details"])
        elif "tvdb_list_details" in self.summaries:
            summary = ("tvdb_list_details", self.summaries["tvdb_list_details"])
        elif "letterboxd_list_details" in self.summaries:
            summary = ("letterboxd_list_details", self.summaries["letterboxd_list_details"])
        elif "icheckmovies_list_details" in self.summaries:
            summary = ("icheckmovies_list_details", self.summaries["icheckmovies_list_details"])
        elif "tmdb_actor_details" in self.summaries:
            summary = ("tmdb_actor_details", self.summaries["tmdb_actor_details"])
        elif "tmdb_crew_details" in self.summaries:
            summary = ("tmdb_crew_details", self.summaries["tmdb_crew_details"])
        elif "tmdb_director_details" in self.summaries:
            summary = ("tmdb_director_details", self.summaries["tmdb_director_details"])
        elif "tmdb_producer_details" in self.summaries:
            summary = ("tmdb_producer_details", self.summaries["tmdb_producer_details"])
        elif "tmdb_writer_details" in self.summaries:
            summary = ("tmdb_writer_details", self.summaries["tmdb_writer_details"])
        elif "tmdb_movie_details" in self.summaries:
            summary = ("tmdb_movie_details", self.summaries["tmdb_movie_details"])
        elif "tvdb_movie_details" in self.summaries:
            summary = ("tvdb_movie_details", self.summaries["tvdb_movie_details"])
        elif "tvdb_show_details" in self.summaries:
            summary = ("tvdb_show_details", self.summaries["tvdb_show_details"])
        elif "tmdb_show_details" in self.summaries:
            summary = ("tmdb_show_details", self.summaries["tmdb_show_details"])
        else:
            summary = (None, None)

        if self.playlist:
            if summary[1]:
                if str(summary[1]) != str(self.obj.summary):  # type: ignore[union-attr]
                    try:
                        self.obj.editSummary(str(summary[1]))  # type: ignore[union-attr]
                        logger.info(f"Summary ({summary[0]}) | {summary[1]:<25}")
                        logger.info("Metadata: Update Completed")
                        updated_details.append("Metadata")
                    except NotFound:
                        logger.error("Metadata: Failed to Update Please delete the collection and run again")
                    logger.info("")
        elif callable(getattr(self.library, "update_collection_details", None)):
            updated_details.extend(self.library.update_collection_details(self.obj, summary[1], self.details))
        else:
            self.library.item_reload(self.obj)
            # self.obj.batchEdits()
            batch_display = "Collection Metadata Edits"
            if summary[1] and str(summary[1]) != str(self.obj.summary):  # type: ignore[union-attr]
                self.obj.editSummary(summary[1])  # type: ignore[union-attr]
                batch_display += f"\nSummary ({summary[0]}) | {summary[1]:<25}"

            if "sort_title" in self.details:
                new_sort_title = str(self.details["sort_title"])
                if "<<title>>" in new_sort_title:
                    new_sort_title = new_sort_title.replace("<<title>>", _article_last(str(self.name)))
                if new_sort_title != str(self.obj.titleSort):  # type: ignore[union-attr]
                    self.obj.editSortTitle(new_sort_title)  # type: ignore[union-attr]
                    batch_display += f"\nSort Title | {new_sort_title}"

            if "content_rating" in self.details and str(self.details["content_rating"]) != str(self.obj.contentRating):  # type: ignore[union-attr]
                self.obj.editContentRating(self.details["content_rating"])  # type: ignore[union-attr]
                batch_display += f"\nContent Rating | {self.details['content_rating']}"

            add_tags = self.details["label"] if "label" in self.details else []
            remove_tags = self.details["label.remove"] if "label.remove" in self.details else None
            sync_tags = self.details["label.sync"] if "label.sync" in self.details else None
            if sync_tags:
                sync_tags.append("Kometa")
            else:
                add_tags.append("Kometa")
            tag_results = self.library.edit_tags("label", self.obj, add_tags=add_tags, remove_tags=remove_tags, sync_tags=sync_tags, do_print=False)
            if tag_results:
                batch_display += f"\n{tag_results}"

            logger.info(batch_display)
            if len(batch_display) > 25:
                try:
                    # self.obj.saveEdits()
                    logger.info("Metadata: Update Completed")
                    updated_details.append("Metadata")
                except NotFound:
                    logger.error("Metadata: Failed to Update Please delete the collection and run again")
                logger.info("")

            advance_update = False
            if "collection_mode" in self.details:
                if (self.blank_collection and self.created) or int(self.obj.collectionMode) not in plex.collection_mode_keys or plex.collection_mode_keys[int(self.obj.collectionMode)] != self.details["collection_mode"]:  # type: ignore[union-attr]
                    if self.blank_collection and self.created:
                        self.library.collection_mode_query(self.obj, "hide")
                        logger.info("Collection Mode | hide")
                        self.library.collection_mode_query(self.obj, "default")
                        logger.info("Collection Mode | default")
                    self.library.collection_mode_query(self.obj, self.details["collection_mode"])
                    logger.info(f"Collection Mode | {self.details['collection_mode']}")
                    advance_update = True

            if "collection_filtering" in self.details:
                try:
                    self.library.edit_query(
                        self.obj,
                        {"collectionFilterBasedOnUser": 0 if self.details["collection_filtering"] == "admin" else 1},
                        advanced=True,
                    )
                    advance_update = True
                except NotFound:
                    logger.error("Collection Error: collection_filtering requires a more recent version of Plex Media Server")

            if "collection_order" in self.details:
                if int(self.obj.collectionSort) not in plex.collection_order_keys or plex.collection_order_keys[int(self.obj.collectionSort)] != self.details["collection_order"]:  # type: ignore[union-attr]
                    self.unchanged_obj = None
                    if self.library.collection_order_query(self.obj, self.details["collection_order"]) is not False:
                        logger.info(f"Collection Order | {self.details['collection_order']}")
                        advance_update = True

            if "visible_library" in self.details or "visible_home" in self.details or "visible_shared" in self.details:
                visibility = self.library.collection_visibility(self.obj)
                visible_library = None
                visible_home = None
                visible_shared = None

                if "visible_library" in self.details and self.details["visible_library"] != visibility["library"]:
                    visible_library = self.details["visible_library"]

                if "visible_home" in self.details and self.details["visible_home"] != visibility["home"]:
                    visible_home = self.details["visible_home"]

                if "visible_shared" in self.details and self.details["visible_shared"] != visibility["shared"]:
                    visible_shared = self.details["visible_shared"]

                if visible_library is not None or visible_home is not None or visible_shared is not None:
                    self.library.collection_visibility_update(
                        self.obj,
                        visibility=visibility,
                        library=visible_library,
                        home=visible_home,
                        shared=visible_shared,
                    )
                    advance_update = True
                    logger.info("Collection Visibility Updated")

            if self.obj is not None and self.library and not self.playlist and not self.overlay:
                rk = self.obj.ratingKey
                if self.details.get("visible_library") or self.details.get("visible_home") or self.details.get("visible_shared"):
                    if rk not in self.library.hub_config_order:
                        self.library.hub_config_order[rk] = len(self.library.hub_config_order)
                    self.library.hub_title_sorts[rk] = getattr(self.obj, "titleSort", None) or self.name
                if self.hub_priority is not None:
                    self.library.hub_priorities[rk] = (self.hub_priority, self.name)
                    logger.debug(f"Hub Priority | {self.hub_priority}")

            if advance_update and "Metadata" not in updated_details:
                updated_details.append("Metadata")

        asset_location, asset_name = self._load_collection_assets()
        if self.mapping_name in self.library.collection_images or self.name in self.library.collection_images:
            style_data = self.library.collection_images[self.mapping_name if self.mapping_name in self.library.collection_images else self.name]
            if style_data and "url_poster" in style_data and style_data["url_poster"]:
                self.posters["style_data"] = style_data["url_poster"]
            elif style_data and "tpdb_poster" in style_data and style_data["tpdb_poster"]:
                self.posters["style_data"] = f"https://theposterdb.com/api/assets/{style_data['tpdb_poster']}"
            if style_data and "url_background" in style_data and style_data["url_background"]:
                self.backgrounds["style_data"] = style_data["url_background"]
            elif style_data and "tpdb_background" in style_data and style_data["tpdb_background"]:
                self.backgrounds["style_data"] = f"https://theposterdb.com/api/assets/{style_data['tpdb_background']}"
            if style_data and "url_logo" in style_data and style_data["url_logo"]:
                self.logos["style_data"] = style_data["url_logo"]
            if style_data and "url_square_art" in style_data and style_data["url_square_art"]:
                self.square_arts["style_data"] = style_data["url_square_art"]

        self._pick_collection_artwork(asset_location, asset_name)

        clean_temp = False
        if isinstance(self.collection_poster, KometaImage):
            clean_temp = True
            item_vars = {"title": self.name, "titleU": self.name.upper(), "titleL": self.name.lower()}  # type: ignore[union-attr]
            self.collection_poster = self.collection_poster.save(item_vars)

        if self.collection_poster or self.collection_background or self.collection_logo or self.collection_square_art:
            pu, bu, lu, sau = self.library.upload_images(self.obj, poster=self.collection_poster, background=self.collection_background, logo=self.collection_logo, square_art=self.collection_square_art)
            if pu or bu or lu or sau:
                updated_details.append("Image")

        if clean_temp:
            code_base = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
            posters_dir = os.path.join(code_base, "defaults", "posters")
            for filename in os.listdir(posters_dir):
                if "temp" in filename:
                    os.remove(os.path.join(posters_dir, filename))

        if self.url_theme:  # TODO: cache theme path to not constantly upload
            self.library.upload_theme(self.obj, url=self.url_theme)
        elif self.file_theme:
            self.library.upload_theme(self.obj, filepath=self.file_theme)
        return updated_details

    @timings.timed("sort_collection")
    def sort_collection(self):
        if getattr(getattr(self, "library", None), "has_schedule_scope", False) is True:
            logger.info("Skipping Collection Item Sorting because the library schedule mode is scoped")
            return
        logger.info("")
        logger.separator(f"Sorting {self.name} {self.Type}", space=False, border=False)
        logger.info("")
        if not self.playlist and getattr(self.library, "supports_collection_item_order", True) is False:
            logger.warning(f"Collection Warning: Custom item ordering is not supported by {self.library.server.display_name}; skipping sorting for {self.name}")
            return
        if self.music_playlist_smart:
            logger.info("Plex manages the order of smart playlist results")
            return
        found_items = self.found_items
        if not isinstance(self.custom_sort, list) and any(method in (*spotify_chart.builders, *apple_chart.builders) for method, _ in self.builders) and self.details.get("collection_order") in ("custom", "custom.desc"):
            # Chart builders don't return items in rank order, so put them in chart order before any server sorts them.
            found_items = sorted(found_items, key=lambda item: self.spotify_chart_order.get(item.ratingKey, float("inf")))
        native_sort = getattr(self.library, "sort_collection_items", None)
        if not self.playlist and callable(native_sort):
            native_sort(self.obj, found_items, self.custom_sort)
            return
        if not isinstance(self.custom_sort, list):
            items = found_items[::-1] if self.custom_sort == "custom.desc" else found_items
        else:
            plex_search = {"sort_by": self.custom_sort}
            if self.builder_level in ["season", "episode"]:
                plex_search["type"] = f"{self.builder_level}s"  # type: ignore[assignment]
                plex_search["any"] = {f"{self.builder_level}_collection": [self.name]}  # type: ignore[assignment] # noqa
            else:
                plex_search["any"] = {"collection": [self.name]}  # type: ignore[assignment]
            try:
                search_data = self.build_filter("library_search", plex_search)
            except FilterFailed as e:
                if self.ignore_blank_results:
                    raise
                else:
                    raise Failed(str(e))
            items = self.library.fetchItems(search_data[2])
        if self.playlist and self.obj is not None:
            # update_item_details() left plexapi's cached playlistItemIDs as None
            self.library.query(self.obj.reload)
        total_items = len(items)
        to_move = _items_to_move(items, self.items)
        previous = None
        sort_edit = False
        moved = False
        for i, item in enumerate(items, 0):
            try:
                if to_move is not None:
                    needs_move = i in to_move
                else:
                    needs_move = len(self.items) <= i or item.ratingKey != self.items[i].ratingKey
                if needs_move:
                    text = f"after {util.item_title(previous)}" if previous else "to the beginning"
                    self.library.moveItem(self.obj, item, previous)
                    logger.info(f"({i + 1}/{total_items}) Moving {util.item_title(item)} {text}")
                    sort_edit = True
                    moved = True
                previous = item
            except Failed:
                logger.error(f"Failed to Move {util.item_title(item)}")
                sort_edit = True
        if moved and self.playlist and self.obj is not None:
            # moveItem() leaves that same cache holding the pre-move order
            self.library.query(self.obj.reload)
        if not sort_edit:
            logger.info("No Sorting Required")

    def _tracker_sync_ids(self, service, include_missing, items=None):
        """Provider-agnostic walk of items into (ids_block, media_type) pairs for a tracker list sync - movies/shows only.
        service names the tracker in the skip-count warning; include_missing extends the result with this collection's missing movies/shows."""
        current_ids = []
        skipped_seasons_and_episodes = 0
        for item in self.items if items is None else items:
            for pl_library in self.libraries:
                new_id = None
                if _is_media_item(item, Movie) and item.ratingKey in pl_library.movie_rating_key_map:
                    new_id = ({"tmdb": pl_library.movie_rating_key_map[item.ratingKey]}, "movie")
                elif _is_media_item(item, Show) and item.ratingKey in pl_library.show_rating_key_map:
                    new_id = ({"tvdb": pl_library.show_rating_key_map[item.ratingKey]}, "show")
                elif isinstance(item, (Season, Episode)):
                    skipped_seasons_and_episodes += 1
                    break
                if new_id:
                    current_ids.append(new_id)
                    break
        if skipped_seasons_and_episodes:
            logger.warning(f"{service} Warning: Skipped {skipped_seasons_and_episodes} season/episode item(s); {service} lists hold movies and shows only")
        if include_missing:
            current_ids.extend([({"tmdb": mm}, "movie") for mm in self.missing_movies])
            current_ids.extend([({"tvdb": ms}, "show") for ms in self.missing_shows])
        return current_ids

    @_writes_list
    def sync_flicklist_list(self):
        logger.info("")
        logger.separator(f"Syncing {self.name} {self.Type} to FlickList List {self.sync_to_flicklist_list}", space=False, border=False)
        logger.info("")
        if self.obj is not None:
            self.library.item_reload(self.obj)
        self.load_collection_items()
        self.config.FlickList.sync_list(self.config.Convert, self.sync_to_flicklist_list, self._tracker_sync_ids("FlickList", self.sync_missing_to_flicklist_list))

    @_writes_list
    def sync_wetrakr_list(self):
        logger.info("")
        logger.separator(f"Syncing {self.name} {self.Type} to WeTrakr List {self.sync_to_wetrakr_list}", space=False, border=False)
        logger.info("")
        if self.obj is not None:
            self.library.item_reload(self.obj)
        self.load_collection_items()
        self.config.WeTrakr.sync_list(self.config.Convert, self.sync_to_wetrakr_list, self._tracker_sync_ids("WeTrakr", self.sync_missing_to_wetrakr_list))

    @_writes_list
    def sync_mdb_list(self):
        if not self.sync_to_mdb_list:
            return
        logger.separator(f"Syncing {self.name} {self.Type} to MDBList {self.sync_to_mdb_list['name']}", space=False, border=False)
        if self.mdb_list_arr_ids is not None:
            logger.info("Using Radarr/Sonarr tag-list results as the MDBList sync source")
            self.config.MDBList.sync_list(
                self.sync_to_mdb_list["name"],
                self._get_mdb_list_arr_ids(),
                self.sync_to_mdb_list["mode"],
                removal_types=self.mdb_list_arr_removal_types,
            )
            return
        if self.obj is not None:
            self.library.item_reload(self.obj)
        self.load_collection_items()
        current_ids = []
        for item in self.items:
            for pl_library in self.libraries:
                if _is_media_item(item, Movie) and item.ratingKey in pl_library.movie_rating_key_map:
                    current_ids.append((pl_library.movie_rating_key_map[item.ratingKey], "tmdb"))
                    break
                if _is_media_item(item, Show) and item.ratingKey in pl_library.show_rating_key_map:
                    try:
                        tmdb_id = self.config.Convert.tvdb_to_tmdb(pl_library.show_rating_key_map[item.ratingKey], fail=True)
                    except MappingConvertError as e:
                        logger.warning(f"MDBList Warning: Skipping {item.title}: {e}")
                        break
                    current_ids.append((tmdb_id, "tmdb_show"))
                    break
        self.config.MDBList.sync_list(self.sync_to_mdb_list["name"], current_ids, self.sync_to_mdb_list["mode"])

    @_writes_list
    def export_list(self):
        """Export the successfully gathered builder results, even when the result is empty."""
        if self.list_export is None:
            raise Failed(f"{self.Type} Error: list_export is not configured")
        source = self.list_export["source"]
        name = self.list_export["name"]
        mode = self.list_export["mode"]
        logger.info(f"Exporting '{self.name}' {self.Type} to {source}")
        if source in ("mdblist", "tmdb", "floppy"):
            if self.mdb_list_arr_ids is not None:
                ids = self._get_mdb_list_arr_ids()
                getattr(self.config, {"mdblist": "MDBList", "tmdb": "TMDb", "floppy": "Floppy"}[source]).sync_list(name, ids, mode)
                return
            ids = []
            for item in self.found_items:
                for pl_library in self.libraries:
                    if _is_media_item(item, Movie) and item.ratingKey in pl_library.movie_rating_key_map:
                        ids.append((pl_library.movie_rating_key_map[item.ratingKey], "tmdb"))
                        break
                    if _is_media_item(item, Show) and item.ratingKey in pl_library.show_rating_key_map:
                        try:
                            tmdb_id = self.config.Convert.tvdb_to_tmdb(pl_library.show_rating_key_map[item.ratingKey], fail=True)
                        except MappingConvertError as e:
                            logger.warning(f"{source.upper()} Warning: Skipping {item.title}: {e}")
                            break
                        ids.append((tmdb_id, "tmdb_show"))
                        break
            getattr(self.config, {"mdblist": "MDBList", "tmdb": "TMDb", "floppy": "Floppy"}[source]).sync_list(name, ids, mode)
        else:
            ids = self._tracker_sync_ids(source.title(), False, items=self.found_items)
            getattr(self.config, "FlickList" if source == "flicklist" else "WeTrakr").sync_list(self.config.Convert, name, ids, mode=mode)

    def _get_mdb_list_arr_ids(self):
        current_ids = []
        for item_id, item_type in self.mdb_list_arr_ids or []:
            if item_type == "tmdb":
                current_ids.append((item_id, "tmdb"))
            elif item_type == "tvdb":
                try:
                    current_ids.append((self.config.Convert.tvdb_to_tmdb(item_id, fail=True), "tmdb_show"))
                except MappingConvertError as e:
                    logger.warning(f"MDBList Warning: Skipping TVDb ID {item_id}: {e}")
        return list(dict.fromkeys(current_ids))

    def _delete_not_scheduled(self):
        """Deletes the collection or playlist for delete_not_scheduled and returns how to end the "not scheduled" message."""
        try:
            self.obj = self.library.get_playlist(self.name) if self.playlist else self.library.get_collection(self.name, force_search=True)
        except Failed:
            return " and could not be found to delete"
        try:
            logger.info(self.delete())
        except Failed as e:
            # Reported apart from "not found": the server refused the delete, and its reason is the useful part.
            logger.error(e)
            return " but could not be deleted"
        self.deleted = True
        return " and was deleted"

    def _delete_collections_named(self, names):
        for del_col in names:
            if self.name and del_col.casefold() == self.name.casefold():
                continue
            try:
                del_obj = self.library.get_collection(del_col, force_search=True)
                # False: a Jellyfin or Emby collection kept for another library's items (collection_scope: shared), which delete_collection logs.
                if self.library.delete_collection(del_obj) is not False:
                    logger.info(f"Collection: {del_obj.title} deleted")
            except Failed as e:
                if str(e).startswith("Plex Error: Failed to delete"):
                    logger.error(e)

    def delete(self):
        title = self.obj.title if self.obj is not None else self.name
        if self.playlist:
            output = f"Deleting {self.Type} {title}"
        elif self.obj is not None:
            output = f"{self.Type} {self.obj.title} deleted"
            if self.smart_label_collection:
                for item in self.library.search(label=self.name, libtype=self.builder_level):
                    self.library.edit_tags("label", item, remove_tags=self.name)
        else:
            output = ""

        if self.playlist:
            for user in self.valid_users:
                try:
                    if user == self.library.account.username:
                        _ = self.library.get_playlist(title)  # Verify if this playlist exists in Admin to avoid log confusion
                        self.library.delete(self.obj)
                    else:
                        self.library.delete_user_playlist(title, user)
                    output += f"\nPlaylist deleted on User {user}"
                except Failed:
                    output += f"\nPlaylist not found on User {user}"
        elif self.obj is not None:
            if self.library.delete_collection(self.obj) is False:
                # A Jellyfin or Emby collection shared with other libraries keeps their items (collection_scope: shared).
                return f"{self.Type} {self.obj.title} kept because other libraries still have items in it"
        if self.obj is not None:
            self.deleted = True
        return output

    def _load_collection_assets(self):
        asset_location = None
        asset_name = None
        if self.collection_asset_directory:
            name_mapping = self.name
            if "name_mapping" in self.details:
                if self.details["name_mapping"]:
                    name_mapping = self.details["name_mapping"]
                else:
                    logger.error(f"{self.Type} Error: name_mapping attribute is blank")
            try:
                asset_poster, asset_background, asset_logo, asset_square_art, asset_location, _ = self.library.find_item_assets(name_mapping, asset_directory=self.collection_asset_directory)
                if self.collection_assets_configured and not self.library.asset_folders:
                    asset_location = asset_location or self.collection_asset_directory[0]
                    asset_name, _ = util.validate_filename(name_mapping)
                if asset_poster:
                    self.posters["asset_directory"] = asset_poster
                if asset_background:
                    self.backgrounds["asset_directory"] = asset_background
                if asset_logo:
                    self.logos["asset_directory"] = asset_logo
                if asset_square_art:
                    self.square_arts["asset_directory"] = asset_square_art
            except Failed as e:
                if self.library.asset_folders and (self.library.show_missing_assets or self.library.create_asset_folders):
                    logger.warning(e)
        return asset_location, asset_name

    def _pick_collection_artwork(self, asset_location, asset_name=None):
        if self.obj is None:
            return
        for image_type, images in [("poster", self.posters), ("background", self.backgrounds), ("logo", self.logos), ("square_art", self.square_arts)]:
            image_name = None if asset_name is None else (asset_name if image_type == "poster" else f"{asset_name}_{image_type}")
            image = self.library.pick_image(
                self.obj.title,
                images,
                self.library.prioritize_assets,
                self.library.download_url_assets,
                asset_location,
                image_type=image_type,
                image_name=image_name,
            )
            setattr(self, f"collection_{image_type}", image)

    def _resolve_collection_asset_directory(self, metadata, methods):
        self.collection_asset_directory = self.asset_directory
        self.collection_assets_configured = False
        if self.playlist or self.overlay:
            return
        configured = metadata.collection_asset_directory or ([] if metadata.asset_directory and not metadata.asset_directory_is_mapping else self.library.collection_asset_directory)
        self.collection_assets_configured = bool(configured)
        self.collection_asset_directory = configured or self.asset_directory
        if "asset_directory" in methods:
            value = util.asset_directory_paths(self.data[methods["asset_directory"]], self.Type)
            items, collections = util.resolve_asset_directories(value, self.library.type)
            override = collections or items
            if override:
                self.collection_asset_directory = override
                self.collection_assets_configured = True

    def _resolve_playlist_users(self):
        from modules.media_server import MediaServer

        self.exclude_users = (util.get_list(self.exclude_users) or []) if self.exclude_users else []
        if not self.sync_to_users and not self.exclude_users:
            return

        server = getattr(self.library, "server", None)
        if isinstance(server, MediaServer) and server.type_name != "plex":
            logger.warning(f"Playlist Warning: sync_to_users and exclude_users are only supported on Plex and will be ignored on {server.type_label}. The playlist will use the configured server user")
            self.sync_to_users = None
            self.exclude_users = []
            self.valid_users = []
            return

        plex_users = self.library.users + [self.library.account.username]
        for user in self.exclude_users:
            if user not in plex_users:
                raise Failed(f"Playlist Error: User: {user} not found in plex\nOptions: {plex_users}")

        if self.sync_to_users:
            if str(self.sync_to_users) == "all":
                self.valid_users = [p for p in plex_users if p not in self.exclude_users]
            else:
                user_list = self.sync_to_users if isinstance(self.sync_to_users, list) else (util.get_list(self.sync_to_users) or [])
                for user in user_list:
                    if user not in plex_users:
                        raise Failed(f"Playlist Error: User: {user} not found in plex\nOptions: {plex_users}")
                    if user not in self.exclude_users:
                        self.valid_users.append(user)

    def sync_playlist(self):
        if self.obj is not None and self.valid_users:
            logger.info("")
            logger.separator("Syncing Playlist to Users", space=False, border=False)
            logger.info("")
            for user in self.valid_users:
                try:
                    self.library.delete_user_playlist(self.obj.title, user, notify=False)
                except Failed:
                    pass
                if user != self.library.account.username:
                    self.obj.copyToUser(user).editSummary(summary=self.obj.summary).reload()
                    logger.info(f"Playlist: {self.name} synced to {user}")

    def exclude_admin_from_playlist(self):
        if self.obj is not None and (self.exclude_users and self.library.account.username in self.exclude_users):
            logger.info("")
            logger.separator("Excluding Admin from Playlist", space=False, border=False)
            logger.info("")
            try:
                self.library.delete(self.obj)
                logger.info(f"Playlist: {self.name} deleted on User {self.library.account.username}")
            except Failed:
                logger.info(f"Playlist: {self.name} not found on User {self.library.account.username}")

    def send_notifications(self, playlist=False):
        if self.obj is not None and not self.deleted and self.details["changes_webhooks"] and (self.created or len(self.notification_additions) > 0 or len(self.notification_removals) > 0):
            self.library.item_reload(self.obj)
            try:
                self.library.Webhooks.collection_hooks(
                    self.details["changes_webhooks"],
                    self.obj,
                    poster_url=(self.collection_poster.location if self.collection_poster and self.collection_poster.is_url else None),
                    background_url=(self.collection_background.location if self.collection_background and self.collection_background.is_url else None),
                    created=self.created,
                    additions=self.notification_additions,
                    removals=self.notification_removals,
                    radarr=self.added_to_radarr,
                    sonarr=self.added_to_sonarr,
                    playlist=playlist,
                )
            except Failed as e:
                logger.stacktrace()
                logger.error(f"Webhooks Error: {e}")

    def run_collections_again(self):
        self.obj = self.library.get_collection(self.name, force_search=True)
        name, collection_items = self.library.get_collection_name_and_items(self.obj, self.smart_label_collection)
        collection_item_keys = {ci.ratingKey for ci in collection_items}
        self.created = False
        rating_keys = []
        amount_added = 0
        self.notification_additions = []
        self.added_to_radarr = []
        self.added_to_sonarr = []
        for mm in self.run_again_movies:
            if mm in self.library.movie_map:
                rating_keys.extend(self.library.movie_map[mm])
        if self.library.is_show:
            for sm in self.run_again_shows:
                if sm in self.library.show_map:
                    rating_keys.extend(self.library.show_map[sm])
        if len(rating_keys) > 0:
            for rating_key in rating_keys:
                try:
                    current = self.library.fetch_item(int(rating_key))
                except Failed as e:
                    logger.error(e)
                    continue
                if current.ratingKey in collection_item_keys:
                    logger.info(f"{name} {self.Type} | = | {util.item_title(current)}")
                else:
                    self.library.alter_collection(current, name, smart_label_collection=self.smart_label_collection)
                    amount_added += 1
                    logger.info(f"{name} {self.Type} | + | {util.item_title(current)}")
                    if self.library.is_movie and current.ratingKey in self.library.movie_rating_key_map:
                        add_id = self.library.movie_rating_key_map[current.ratingKey]
                    elif self.library.is_show and current.ratingKey in self.library.show_rating_key_map:
                        add_id = self.library.show_rating_key_map[current.ratingKey]
                    else:
                        add_id = None
                    self.notification_additions.append(util.item_set(current, add_id))
            self.send_notifications()
            logger.info(f"{len(rating_keys)} {self.builder_level.capitalize()}{'s' if len(rating_keys) > 1 else ''} Processed")

        if len(self.run_again_movies) > 0:
            logger.info("")
            for missing_id in self.run_again_movies:
                if missing_id not in self.library.movie_map:
                    movie = self._safe_tmdb_lookup(self.config.TMDb.get_movie, missing_id, "movie")
                    if movie is None:
                        continue
                    if self.details["show_missing"] is True:
                        current_title = f"{movie.title} ({movie.release_date.year})" if movie.release_date else movie.title
                        logger.info(f"{name} {self.Type} | ? | {current_title} (TMDb: {missing_id})")
            logger.info("")
            logger.info(f"{len(self.run_again_movies)} Movie{'s' if len(self.run_again_movies) > 1 else ''} Missing")

        if len(self.run_again_shows) > 0 and self.library.is_show:
            logger.info("")
            for missing_id in self.run_again_shows:
                if missing_id not in self.library.show_map:
                    try:
                        title = self.config.TVDb.get_tvdb_obj(missing_id).title
                    except tvdb.NotFound as e:
                        logger.debug(e)
                        continue
                    except tvdb.CircuitOpen:
                        break
                    except tvdb.Unavailable as e:
                        logger.warning(e)
                        continue
                    except Failed as e:
                        logger.error(e)
                        continue
                    if self.details["show_missing"] is True:
                        logger.info(f"{name} {self.Type} | ? | {title} (TVDb: {missing_id})")
            logger.info(f"{len(self.run_again_shows)} Show{'s' if len(self.run_again_shows) > 1 else ''} Missing")

        return amount_added
