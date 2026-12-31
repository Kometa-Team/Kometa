import os
import re
import threading
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime

from modules import lidarr, operations, people_posters, radarr, sonarr, util
from modules.anidb import AniDB
from modules.anilist import AniList
from modules.apprise_notify import AppriseNotify
from modules.cache import Cache
from modules.convert import Convert
from modules.ergast import Ergast
from modules.flicklist import FlickList
from modules.floppy import Floppy
from modules.github import GitHub
from modules.gotify import Gotify
from modules.icheckmovies import ICheckMovies
from modules.imdb import IMDb
from modules.lastfm import LastFM
from modules.letterboxd import Letterboxd
from modules.library_config import expand_libraries
from modules.lidarr import Lidarr
from modules.listrr import Listrr
from modules.mal import OFFICIAL_CLIENT_ID, MyAnimeList
from modules.mdblist import MDBList
from modules.media_server import PlexMediaServer, build_media_server
from modules.mediabrowser import Emby, EmbyMediaServer, Jellyfin, JellyfinMediaServer
from modules.meta import PlaylistFile
from modules.mojo import BoxOfficeMojo
from modules.native_metadata import configure_metadata_operations
from modules.notifiarr import Notifiarr
from modules.ntfy import Ntfy
from modules.omdb import OMDb
from modules.overlays import Overlays
from modules.people_posters import PeoplePosters
from modules.plex import Plex
from modules.radarr import Radarr
from modules.rating_operations import BROWSER_SOURCES, SILO_OPERATIONS, SILO_SOURCES, configure_rating_updates
from modules.seerr import Seerr
from modules.serializd import Serializd
from modules.silo import Silo, SiloMediaServer
from modules.simkl import Simkl
from modules.sonarr import Sonarr
from modules.stevenlu import StevenLu
from modules.tautulli import Tautulli
from modules.tautulli import supports_library as tautulli_supports_library
from modules.textfile import TextFile
from modules.tmdb import TMDb
from modules.tracearr import Tracearr
from modules.tvdb import TVDb
from modules.util import Failed, NotScheduled, NotScheduledRange
from modules.webhooks import Webhooks
from modules.wetrakr import WeTrakr
from modules.yamtrack import YamTrack
from modules.ytmusic import YouTubeMusic

logger = util.logger

mediastingers_url = "https://raw.githubusercontent.com/Kometa-Team/Mediastingers/master/stingers.yml"
run_order_options = {
    "collections": "Represents Collection Updates",
    "metadata": "Represents Metadata Updates",
    "overlays": "Represents Overlay Updates",
    "operations": "Represents Operations Updates",
}
sync_modes = {
    "append": "Only Add Items to the Collection or Playlist",
    "sync": "Add & Remove Items from the Collection or Playlist",
}
filetype_list = {
    "jpg": "Use JPG files for saving Overlays",
    "png": "Use PNG files for saving Overlays",
    "webp_lossy": "Use Lossy WEBP files for saving Overlays",
    "webp_lossless": "Use Lossless WEBP files for saving Overlays",
}
hub_sort_options = {
    "sort_title": "Sort Recommendation Hubs by Collection Sort Title (ascending)",
    "sort_title.desc": "Sort Recommendation Hubs by Collection Sort Title (descending)",
    "alpha": "Sort Recommendation Hubs by Collection Title alphabetically (ascending)",
    "alpha.desc": "Sort Recommendation Hubs by Collection Title alphabetically (descending)",
    "configured": "Sort Recommendation Hubs in the order collections appear in your config files (first to last)",
    "configured.desc": "Sort Recommendation Hubs in the order collections appear in your config files (last to first)",
    "random": "Sort Recommendation Hubs in a random order",
}
# feat/threading experiment toggles (fork-only, not upstream schema) - cache_mode was Experiment A's lock-vs-threadlocal toggle; A1 won the 2026-07-26 bake-off and is now Cache's only behavior, so nothing's left to toggle here.
threading_tmdb_pages_options = {
    "bypass": "Raw-HTTP TMDb discover page fan-out (Experiment B1)",
    "subclass": "tmdbapis subclass page fan-out (Experiment B2)",
    "off": "Sequential TMDb discover pagination (control)",
}
imdb_label_options = {
    "remove": "Remove All IMDb Parental Labels",
    "none": "Add IMDb Parental Labels for None, Mild, Moderate, or Severe",
    "mild": "Add IMDb Parental Labels for Mild, Moderate, or Severe",
    "moderate": "Add IMDb Parental Labels for Moderate or Severe",
    "severe": "Add IMDb Parental Labels for Severe",
}
mass_genre_options = {
    "lock": "Lock Genre",
    "unlock": "Unlock Genre",
    "remove": "Remove and Lock Genre",
    "reset": "Remove and Unlock Genre",
    "tmdb": "Use TMDb Genres",
    "imdb": "Use IMDb Genres",
    "omdb": "Use IMDb Genres through OMDb",
    "tvdb": "Use TVDb Genres",
    "serializd": "Use Serializd Genres (Shows Only)",
    "serializd_nanogenres": "Use Serializd Nanogenres (Shows Only)",
    "serializd_all": "Use Serializd Genres and Nanogenres (Shows Only)",
    "mal": "Use MyAnimeList Genres",
    "mal_all": "Use MyAnimeList Genres including Explicit Genres, Themes and Demographics",
    "anidb": "Use AniDB Main Tags",
    "anidb_3_0": "Use AniDB Main Tags and All 3 Star Tags and above",
    "anidb_2_5": "Use AniDB Main Tags and All 2.5 Star Tags and above",
    "anidb_2_0": "Use AniDB Main Tags and All 2 Star Tags and above",
    "anidb_1_5": "Use AniDB Main Tags and All 1.5 Star Tags and above",
    "anidb_1_0": "Use AniDB Main Tags and All 1 Star Tags and above",
    "anidb_0_5": "Use AniDB Main Tags and All 0.5 Star Tags and above",
}
mass_content_options = {
    "lock": "Lock Rating",
    "unlock": "Unlock Rating",
    "remove": "Remove and Lock Rating",
    "reset": "Remove and Unlock Rating",
    "omdb": "Use IMDb Rating through OMDb",
    "tmdb": "Use TMDb Certification for the TMDb region",
    "mdb": "Use MDBList Rating",
    "mdb_commonsense": "Use Commonsense Rating through MDBList",
    "mdb_commonsense0": "Use Commonsense Rating with Zero Padding through MDBList",
    "mdb_age_rating": "Use MDBList Age Rating",
    "mdb_age_rating0": "Use MDBList Age Rating with Zero Padding",
    "mal": "Use MyAnimeList Rating",
}
mass_collection_content_options = {
    "lock": "Lock Rating",
    "unlock": "Unlock Rating",
    "remove": "Remove and Lock Rating",
    "reset": "Remove and Unlock Rating",
    "highest": "Highest Rating in the collection",
    "lowest": "Lowest Rating in the collection",
    "average": "Highest Rating in the collection",
}
content_rating_default = {1: []}
mass_studio_options = {
    "lock": "Lock Rating",
    "unlock": "Unlock Rating",
    "remove": "Remove and Lock Rating",
    "reset": "Remove and Unlock Rating",
    "tmdb": "Use TMDb Studio",
    "anidb": "Use AniDB Animation Work",
    "mal": "Use MyAnimeList Studio",
}
mass_original_title_options = {
    "tmdb": "Use TMDb Original Title",
    "lock": "Lock Original Title",
    "unlock": "Unlock Original Title",
    "remove": "Remove and Lock Original Title",
    "reset": "Remove and Unlock Original Title",
    "anidb": "Use AniDB Main Title",
    "anidb_official": "Use AniDB Official Title based on the language attribute in the config file",
    "mal": "Use MyAnimeList Main Title",
    "mal_english": "Use MyAnimeList English Title",
    "mal_japanese": "Use MyAnimeList Japanese Title",
}
mass_available_options = {
    "lock": "Lock Originally Available",
    "unlock": "Unlock Originally Available",
    "remove": "Remove and Lock Originally Available",
    "reset": "Remove and Unlock Originally Available",
    "tmdb": "Use TMDb Release",
    "tmdb_premiere": "Use TMDb Premiere Release",
    "tmdb_theatrical": "Use TMDb Theatrical Release",
    "tmdb_theatricallimited": "Use TMDb Theatrical Limited Release",
    "tmdb_digital": "Use TMDb Digital Release",
    "tmdb_physical": "Use TMDb Physical Release",
    "tmdb_tv": "Use TMDb TV Release",
    "omdb": "Use IMDb Release through OMDb",
    "mdb": "Use MDBList Release",
    "mdb_digital": "Use MDBList Digital Release",
    "tvdb": "Use TVDb Release",
    "anidb": "Use AniDB Release",
    "mal": "Use MyAnimeList Release",
}
mass_image_options = {
    "lock": "Lock Image",
    "unlock": "Unlock Image",
    "server": "Use Connected Server Images",
    "plex": "Alias for server",
    "tmdb": "Use TMDb Images",
    "tvdb": "Use TVDb Images",
}
mass_poster_options = {**mass_image_options, "ytmusic": "Use YouTube Music Artist Images (Music Libraries Only)"}
mass_episode_rating_options = {
    "random": "Use Random Rating",
    "lock": "Lock Rating",
    "unlock": "Unlock Rating",
    "remove": "Remove and Lock Rating",
    "reset": "Remove and Unlock Rating",
    "plex_tmdb": "Use TMDB Rating through Plex",
    "plex_imdb": "Use IMDB Rating through Plex",
    "tmdb": "Use TMDb Rating",
    "imdb": "Use IMDb Rating",
    "serializd": "Use Serializd Rating",
    "serializd_user": "Use Serializd User Rating",
    "floppy": "Use Floppy User Rating",
    **SILO_SOURCES,
    **BROWSER_SOURCES,
    "clear": "Clear native rating",
}
mass_rating_options = {
    "clear": "Clear native rating",
    "random": "Use Random Rating",
    "lock": "Lock Rating",
    "unlock": "Unlock Rating",
    "remove": "Remove and Lock Rating",
    "reset": "Remove and Unlock Rating",
    "tmdb": "Use TMDb Rating",
    "imdb": "Use IMDb Rating",
    "flicklist_user": "Use FlickList User Rating",
    "wetrakr_user": "Use WeTrakr User Rating",
    "serializd": "Use Serializd Rating",
    "floppy": "Use Floppy User Rating",
    "omdb": "Use IMDb Rating through OMDb",
    "omdb_metascore": "Use Metacritic Metascore through OMDb",
    "omdb_tomatoes": "Use Rotten Tomatoes Rating through OMDb",
    "plex_imdb": "Use IMDB Rating through Plex",
    "plex_tmdb": "Use TMDB Rating through Plex",
    "plex_tomatoes": "Use Rotten Tomatoes Rating through Plex",
    "plex_tomatoesaudience": "Use Rotten Tomatoes Audience Rating through Plex",
    "mdb": "Use MDBList Score",
    "mdb_average": "Use MDBList Average Score",
    "mdb_imdb": "Use IMDb Rating through MDBList",
    "mdb_metacritic": "Use Metacritic Rating through MDBList",
    "mdb_metacriticuser": "Use Metacritic User Rating through MDBList",
    "mdb_tomatoes": "Use Rotten Tomatoes Rating through MDBList",
    "mdb_tomatoesaudience": "Use Rotten Tomatoes Audience Rating through MDBList",
    "mdb_tmdb": "Use TMDb Rating through MDBList",
    "mdb_letterboxd": "Use Letterboxd Rating through MDBList",
    "mdb_myanimelist": "Use MyAnimeList Rating through MDBList",
    "anidb_rating": "Use AniDB Rating",
    "anidb_average": "Use AniDB Average",
    "anidb_score": "Use AniDB Review Dcore",
    "mal": "Use MyAnimeList Rating",
    **SILO_SOURCES,
    **BROWSER_SOURCES,
}
reset_overlay_options = {"tmdb": "Use the TMDb poster", "server": "Use a poster offered by the library's media server", "plex": "Alias of server"}
library_operations = {
    "assets_for_all": "bool",
    "assets_for_all_collections": "bool",
    "ignore_labels": "list",
    "respect_ignore_ids": "bool",
    "split_duplicates": "bool",
    "sync_watchlist_to_serializd": "bool",
    "update_blank_track_titles": "bool",
    "remove_title_parentheses": "bool",
    "radarr_add_all_existing": "bool",
    "radarr_remove_by_tag": "remove_tags",
    "sonarr_add_all_existing": "bool",
    "sonarr_remove_by_tag": "remove_tags",
    "lidarr_add_all_existing": "bool",
    "lidarr_remove_by_tag": "remove_tags",
    "mass_content_rating_update": mass_content_options,
    "mass_collection_content_rating_update": "dict",
    "mass_genre_update": mass_genre_options,
    "mass_studio_update": mass_studio_options,
    **{operation: {**mass_rating_options, "clear": "Clear native rating"} for operation in SILO_OPERATIONS.values()},
    "mass_audience_rating_update": mass_rating_options,
    "mass_episode_audience_rating_update": mass_episode_rating_options,
    "mass_critic_rating_update": mass_rating_options,
    "mass_episode_critic_rating_update": mass_episode_rating_options,
    "mass_user_rating_update": mass_rating_options,
    "mass_episode_user_rating_update": mass_episode_rating_options,
    "mass_original_title_update": mass_original_title_options,
    "mass_imdb_parental_labels": imdb_label_options,
    "mass_originally_available_update": mass_available_options,
    "mass_added_at_update": mass_available_options,
    "mass_collection_mode": "mass_collection_mode",
    "mass_poster_update": "dict",
    "mass_background_update": "dict",
    "mass_image_update": "dict",
    "mass_metadata_update": "dict",
    "metadata_backup": "dict",
    "unused_assets_report": "dict",
    "delete_collections": "dict",
    "genre_mapper": "dict",
    "content_rating_mapper": "dict",
    "plex_bulk_edit_batch_size": "int",
}


def overlay_poster_sources(attribute, value):
    """Validate a ``reset_overlays`` style attribute, returning its sources in order or None if none are valid."""
    options = "".join(f"\n    {option} ({description})" for option, description in reset_overlay_options.items())
    sources = []
    for option in value if isinstance(value, list) else [value]:
        if option and option in reset_overlay_options:
            # Every library adapter reads "plex" as its own media server.
            source = "plex" if option == "server" else option
            if source not in sources:
                sources.append(source)
        else:
            logger.error(f"Config Error: {attribute} attribute {option} invalid. Options: {options}")
    if not sources:
        logger.error(f"Config Error: No proper {attribute} option found. {value}. Options: {options}")
    return sources or None


def parse_remove_tags(operation, value):
    """Return the tags an item needs to be removed. An unclear value raises Failed, since dropping one tag would match more items."""
    if value is None or value is False or value == [] or (isinstance(value, str) and not value.strip()):
        return []
    tags = [tag.strip() for tag in value.split(",")] if isinstance(value, str) else value
    if not isinstance(tags, list) or not all(isinstance(tag, str) and tag.strip() for tag in tags):
        raise Failed(f"Config Error: {operation} skipped, nothing is removed. Every tag must be non-empty text. Put a number in quotes, write a tag like 'true' as a YAML list with that tag in quotes, and check for missing placeholders and extra commas")
    # A placeholder set to "false" arrives as text, so these words only count as tags in a list.
    unclear = [tag for tag in tags if tag.lower() in ("true", "false", "yes", "no", "on", "off", "none", "null")]
    if isinstance(value, str) and unclear:
        raise Failed(f"Config Error: {operation} skipped, nothing is removed. To use '{unclear[0]}' as a tag, write the tags as a YAML list with that tag in quotes")
    return tags


class ConfigFile:
    def __init__(self, in_request, default_dir, attrs, secrets):
        logger.info("Locating config...")
        config_file = attrs["config_file"]
        if config_file and os.path.exists(config_file):
            self.config_path = os.path.abspath(config_file)
        elif config_file and not os.path.exists(config_file):
            raise Failed(f"Config Error: config not found at {os.path.abspath(config_file)}")
        elif os.path.exists(os.path.join(default_dir, "config.yml")):
            self.config_path = os.path.abspath(os.path.join(default_dir, "config.yml"))
        else:
            raise Failed(f"Config Error: config not found at {os.path.abspath(default_dir)}")
        logger.info(f"Using {self.config_path} as config")
        logger.clear_errors()

        self._mediastingers = None
        self.Requests = in_request
        self.default_dir = default_dir
        self.secrets = secrets
        self.read_only = attrs["read_only"] if "read_only" in attrs else False
        self.no_missing = attrs["no_missing"] if "no_missing" in attrs else None
        self.no_report = attrs["no_report"] if "no_report" in attrs else None
        self.ignore_schedules = attrs["ignore_schedules"] if "ignore_schedules" in attrs else False
        self.runtime_mode = attrs.get("mode")
        self.start_time = attrs["time_obj"]
        self.run_hour = datetime.strptime(attrs["time"], "%H:%M").hour
        self.requested_collections = None
        if "collections" in attrs and attrs["collections"]:
            self.requested_collections = [s.strip() for s in attrs["collections"].split("|")]
        self.requested_libraries = None
        if "libraries" in attrs and attrs["libraries"]:
            self.requested_libraries = [s.strip() for s in attrs["libraries"].split("|")]
        self.requested_servers = [name.strip() for name in attrs["servers"].split("|")] if attrs.get("servers") is not None else None
        self.requested_server_types = attrs.get("server_types") or None
        self.requested_files = None
        # (file path, builder name) pairs already warned about this run, so each file reports a deprecated builder name once.
        self.deprecated_builder_warnings = set()
        if "files" in attrs and attrs["files"]:
            self.requested_files = []
            for s in attrs["files"].split("|"):
                s = s.strip()
                if s:
                    if s.endswith(".yml"):
                        self.requested_files.append(s[:-4])
                    elif s.endswith(".yaml"):
                        self.requested_files.append(s[:-5])
                    else:
                        self.requested_files.append(s)
        self.collection_only = attrs["collection_only"] if "collection_only" in attrs else False
        self.metadata_only = attrs["metadata_only"] if "metadata_only" in attrs else False
        self.operations_only = attrs["operations_only"] if "operations_only" in attrs else False
        self.overlays_only = attrs["overlays_only"] if "overlays_only" in attrs else False
        self.env_plex_url = attrs["plex_url"] if "plex_url" in attrs else ""
        self.env_plex_token = attrs["plex_token"] if "plex_token" in attrs else ""
        self.tpdb_timer = None
        current_time = datetime.now()

        with open(self.config_path, encoding="utf-8") as fp:
            logger.separator("Redacted Config", space=False, border=False, debug=True)
            for line in fp.readlines():
                logger.debug(
                    re.sub(
                        r"(token|client.*|url|api_*key|secret|error|delete|run_start|run_end|version|changes|username|password): .+",
                        r"\1: (redacted)",
                        line.strip("\r\n"),
                    )
                )
            logger.debug("")

        self.data = self.Requests.file_yaml(self.config_path).data
        self.Seerr = None
        self.seerr_config = None

        def replace_attr(all_data, in_attr, par):
            if "settings" not in all_data:
                all_data["settings"] = {}
            if par in all_data and all_data[par] and in_attr in all_data[par] and in_attr not in all_data["settings"]:
                all_data["settings"][in_attr] = all_data[par][in_attr]
                del all_data[par][in_attr]

        if "libraries" not in self.data:
            self.data["libraries"] = {}
        if "settings" not in self.data:
            self.data["settings"] = {}
        if "tmdb" not in self.data:
            self.data["tmdb"] = {}
        replace_attr(self.data, "cache", "cache")
        replace_attr(self.data, "cache_expiration", "cache")
        if "config" in self.data:
            del self.data["cache"]
        replace_attr(self.data, "asset_directory", "plex")
        replace_attr(self.data, "sync_mode", "plex")
        replace_attr(self.data, "show_unmanaged", "plex")
        replace_attr(self.data, "show_filtered", "plex")
        replace_attr(self.data, "show_unfiltered", "plex")
        replace_attr(self.data, "show_missing", "plex")
        replace_attr(self.data, "save_missing", "plex")
        if self.data["libraries"]:
            for library in self.data["libraries"]:

                if not self.data["libraries"][library]:
                    continue

                def fail_on_definition(found_this):
                    raise Failed(f"The '{library}' library config contains {found_this} definitions. These belong in external YAML files, not in the config.yml.")

                if "collections" in self.data["libraries"][library]:
                    fail_on_definition("collections")
                if "dynamic_collections" in self.data["libraries"][library]:
                    fail_on_definition("dynamic_collections")
                if "metadata" in self.data["libraries"][library]:
                    fail_on_definition("metadata")
                if "overlays" in self.data["libraries"][library]:
                    fail_on_definition("overlays")
                if "templates" in self.data["libraries"][library]:
                    fail_on_definition("templates")
                if "playlists" in self.data["libraries"][library]:
                    fail_on_definition("playlists")

                if "metadata_path" in self.data["libraries"][library]:
                    logger.warning("Config Warning: metadata_path has been deprecated and split into collection_files and metadata_files, Please visit the wiki to learn more about this transition.")
                    path_dict = self.data["libraries"][library].pop("metadata_path")
                    if "collection_files" not in self.data["libraries"][library]:
                        self.data["libraries"][library]["collection_files"] = path_dict
                    if "metadata_files" not in self.data["libraries"][library]:
                        self.data["libraries"][library]["metadata_files"] = path_dict
                if "overlay_path" in self.data["libraries"][library]:
                    logger.warning("Config Warning: overlay_path has been deprecated in favor of overlay_files, Please visit the wiki to learn more about this transition.")
                    self.data["libraries"][library]["overlay_files"] = self.data["libraries"][library].pop("overlay_path")
                if "radarr_add_all" in self.data["libraries"][library]:
                    self.data["libraries"][library]["radarr_add_all_existing"] = self.data["libraries"][library].pop("radarr_add_all")
                if "sonarr_add_all" in self.data["libraries"][library]:
                    self.data["libraries"][library]["sonarr_add_all_existing"] = self.data["libraries"][library].pop("sonarr_add_all")
                if "lidarr_add_all" in self.data["libraries"][library]:
                    self.data["libraries"][library]["lidarr_add_all_existing"] = self.data["libraries"][library].pop("lidarr_add_all")
                if "plex" in self.data["libraries"][library] and self.data["libraries"][library]["plex"]:
                    replace_attr(self.data["libraries"][library], "asset_directory", "plex")
                    replace_attr(self.data["libraries"][library], "sync_mode", "plex")
                    replace_attr(self.data["libraries"][library], "show_unmanaged", "plex")
                    replace_attr(self.data["libraries"][library], "show_filtered", "plex")
                    replace_attr(self.data["libraries"][library], "show_unfiltered", "plex")
                    replace_attr(self.data["libraries"][library], "show_missing", "plex")
                    replace_attr(self.data["libraries"][library], "save_missing", "plex")
                if "settings" in self.data["libraries"][library] and self.data["libraries"][library]["settings"]:
                    if "collection_minimum" in self.data["libraries"][library]["settings"]:
                        self.data["libraries"][library]["settings"]["minimum_items"] = self.data["libraries"][library]["settings"].pop("collection_minimum")
                    if "save_missing" in self.data["libraries"][library]["settings"]:
                        self.data["libraries"][library]["settings"]["save_report"] = self.data["libraries"][library]["settings"].pop("save_missing")
                if "radarr" in self.data["libraries"][library] and self.data["libraries"][library]["radarr"]:
                    if "monitor" in self.data["libraries"][library]["radarr"] and isinstance(self.data["libraries"][library]["radarr"]["monitor"], bool):
                        self.data["libraries"][library]["radarr"]["monitor"] = True if self.data["libraries"][library]["radarr"]["monitor"] else False
                    if "add" in self.data["libraries"][library]["radarr"]:
                        self.data["libraries"][library]["radarr"]["add_missing"] = self.data["libraries"][library]["radarr"].pop("add")
                if "sonarr" in self.data["libraries"][library] and self.data["libraries"][library]["sonarr"]:
                    if "add" in self.data["libraries"][library]["sonarr"]:
                        self.data["libraries"][library]["sonarr"]["add_missing"] = self.data["libraries"][library]["sonarr"].pop("add")
                if "lidarr" in self.data["libraries"][library] and self.data["libraries"][library]["lidarr"]:
                    if "add" in self.data["libraries"][library]["lidarr"]:
                        self.data["libraries"][library]["lidarr"]["add_missing"] = self.data["libraries"][library]["lidarr"].pop("add")
                if "operations" in self.data["libraries"][library] and self.data["libraries"][library]["operations"]:
                    if "radarr_add_all" in self.data["libraries"][library]["operations"]:
                        self.data["libraries"][library]["operations"]["radarr_add_all_existing"] = self.data["libraries"][library]["operations"].pop("radarr_add_all")
                    if "sonarr_add_all" in self.data["libraries"][library]["operations"]:
                        self.data["libraries"][library]["operations"]["sonarr_add_all_existing"] = self.data["libraries"][library]["operations"].pop("sonarr_add_all")
                    if "lidarr_add_all" in self.data["libraries"][library]["operations"]:
                        self.data["libraries"][library]["operations"]["lidarr_add_all_existing"] = self.data["libraries"][library]["operations"].pop("lidarr_add_all")
                    if "mass_imdb_parental_labels" in self.data["libraries"][library]["operations"] and self.data["libraries"][library]["operations"]["mass_imdb_parental_labels"]:
                        if self.data["libraries"][library]["operations"]["mass_imdb_parental_labels"] == "with_none":
                            self.data["libraries"][library]["operations"]["mass_imdb_parental_labels"] = "none"
                        elif self.data["libraries"][library]["operations"]["mass_imdb_parental_labels"] == "without_none":
                            self.data["libraries"][library]["operations"]["mass_imdb_parental_labels"] = "mild"
                if "webhooks" in self.data["libraries"][library] and self.data["libraries"][library]["webhooks"] and "collection_changes" not in self.data["libraries"][library]["webhooks"]:
                    changes = []

                    def hooks(hook_attr):
                        if hook_attr in self.data["libraries"][library]["webhooks"]:
                            changes.extend([w for w in util.get_list(self.data["libraries"][library]["webhooks"].pop(hook_attr), split=False, return_none=False) if w not in changes])

                    hooks("collection_creation")
                    hooks("collection_addition")
                    hooks("collection_removal")
                    hooks("collection_changes")
                    self.data["libraries"][library]["webhooks"]["changes"] = None if not changes else changes if len(changes) > 1 else changes[0]
        if "libraries" in self.data:
            self.data["libraries"] = self.data.pop("libraries")
        if "playlist_files" in self.data:
            self.data["playlist_files"] = self.data.pop("playlist_files")
        if "settings" in self.data:
            temp = self.data.pop("settings")
            if "collection_minimum" in temp:
                temp["minimum_items"] = temp.pop("collection_minimum")
            if "playlist_sync_to_user" in temp:
                temp["playlist_sync_to_users"] = temp.pop("playlist_sync_to_user")
            if "save_missing" in temp:
                temp["save_report"] = temp.pop("save_missing")
            self.data["settings"] = temp
        if "webhooks" in self.data:
            temp = self.data.pop("webhooks")
            if "changes" not in temp:
                changes = []

                def hooks(hook_attr):
                    if hook_attr in temp:
                        items = util.get_list(temp.pop(hook_attr), split=False)
                        if items:
                            changes.extend([w for w in items if w not in changes])

                hooks("collection_creation")
                hooks("collection_addition")
                hooks("collection_removal")
                hooks("collection_changes")
                temp["changes"] = None if not changes else changes if len(changes) > 1 else changes[0]
            self.data["webhooks"] = temp
        if "github" in self.data:
            self.data["github"] = self.data.pop("github")
        if "people_posters" in self.data:
            self.data["people_posters"] = self.data.pop("people_posters")
        if "plex" in self.data:
            self.data["plex"] = self.data.pop("plex")
        if "tmdb" in self.data:
            self.data["tmdb"] = self.data.pop("tmdb")
        if "tautulli" in self.data:
            self.data["tautulli"] = self.data.pop("tautulli")
        if "tracearr" in self.data:
            self.data["tracearr"] = self.data.pop("tracearr")
        if "omdb" in self.data:
            self.data["omdb"] = self.data.pop("omdb")
        if "mdblist" in self.data:
            self.data["mdblist"] = self.data.pop("mdblist")
        if "notifiarr" in self.data:
            self.data["notifiarr"] = self.data.pop("notifiarr")
        if "gotify" in self.data:
            self.data["gotify"] = self.data.pop("gotify")
        if "ntfy" in self.data:
            self.data["ntfy"] = self.data.pop("ntfy")
        if "apprise" in self.data:
            self.data["apprise"] = self.data.pop("apprise")
        if "anidb" in self.data:
            self.data["anidb"] = self.data.pop("anidb")
        if "radarr" in self.data:
            if "monitor" in self.data["radarr"] and isinstance(self.data["radarr"]["monitor"], bool):
                self.data["radarr"]["monitor"] = True if self.data["radarr"]["monitor"] else False
            temp = self.data.pop("radarr")
            if temp and "add" in temp:
                temp["add_missing"] = temp.pop("add")
            self.data["radarr"] = temp
        if "sonarr" in self.data:
            temp = self.data.pop("sonarr")
            if temp and "add" in temp:
                temp["add_missing"] = temp.pop("add")
            self.data["sonarr"] = temp
        if "lidarr" in self.data:
            temp = self.data.pop("lidarr")
            if temp and "add" in temp:
                temp["add_missing"] = temp.pop("add")
            self.data["lidarr"] = temp
        if "mal" in self.data:
            self.data["mal"] = self.data.pop("mal")

        def check_next(next_data):
            if isinstance(next_data, dict):
                return {k: check_next(v) if k != "template_variables" else v for k, v in next_data.items()}
            elif isinstance(next_data, list):
                return [check_next(d) for d in next_data]
            else:
                for secret, secret_value in secrets.items():
                    for test in [secret, secret.upper().replace("-", "_")]:
                        if f"<<{test}>>" in str(next_data):
                            return str(next_data).replace(f"<<{test}>>", secret_value)
                if str(next_data).startswith("<<") and str(next_data).endswith(">>"):
                    return None
                return next_data

        self.data = check_next(self.data)
        self.data, trakt_found = util.remove_trakt(self.data)
        if trakt_found:
            logger.error(util.TRAKT_REMOVAL_MESSAGE)

        def check_for_attribute(
            data,
            attribute,
            parent=None,
            test_list=None,
            translations=None,
            default=None,
            do_print=True,
            default_is_none=False,
            req_default=False,
            var_type="str",
            throw=False,
            save=True,
            int_min=0,
            int_max=None,
        ):
            endline = ""
            if parent is not None:
                if data and parent in data:
                    data = data[parent]
                else:
                    data = None
                    do_print = False
                    save = False
            final_value = data[attribute] if data and attribute in data else None
            if var_type == "asset_paths" and not isinstance(final_value, dict):
                var_type = "list_path"
            if translations and final_value in translations:
                final_value = translations[final_value]
            if self.read_only:
                save = False
            text = f"{attribute} attribute" if parent is None else f"{parent} sub-attribute {attribute}"
            if data is None or attribute not in data:
                message = f"{text} not found"
                if parent and save is True:
                    yaml = self.Requests.file_yaml(self.config_path)
                    endline = f"\n{parent} sub-attribute {attribute} added to config"
                    if parent not in yaml.data or not yaml.data[parent]:
                        yaml.data[parent] = {attribute: default}
                    elif attribute not in yaml.data[parent]:
                        yaml.data[parent][attribute] = default
                    else:
                        endline = ""
                    yaml.save()
                if default_is_none and var_type in ["list", "int_list", "lower_list", "list_path", "asset_paths"]:
                    return default if default else []
            elif final_value is None:
                if default_is_none and var_type in ["list", "int_list", "lower_list", "list_path", "asset_paths"]:
                    return default if default else []
                elif default_is_none:
                    return None
                else:
                    message = f"{text} is blank"
            elif var_type == "url":
                if final_value.endswith(("\\", "/")):
                    return final_value[:-1]
                else:
                    return final_value
            elif var_type == "bool":
                if isinstance(final_value, bool):
                    return final_value
                else:
                    message = f"{text} must be either true or false"
            elif var_type == "int":
                if isinstance(final_value, int) and final_value >= int_min and (not int_max or final_value <= int_max):
                    return final_value
                else:
                    message = f"{text} must an integer greater than or equal to {int_min}{f' and less than or equal to {int_max}'}"
            elif var_type == "path":
                if os.path.exists(os.path.abspath(final_value)):
                    return final_value
                else:
                    message = f"Path {os.path.abspath(final_value)} does not exist"
            elif var_type in ["list", "lower_list", "int_list"]:
                output_list = []
                for output_item in util.get_list(
                    final_value,
                    lower=var_type == "lower_list",
                    split=var_type != "list",
                    int_list=var_type == "int_list",
                ):
                    if output_item not in output_list:
                        output_list.append(output_item)
                failed_items = [o for o in output_list if o not in test_list] if test_list else []
                if failed_items:
                    message = f"{text}: {', '.join(failed_items)} is an invalid input"
                else:
                    return output_list
            elif var_type == "asset_paths":
                return util.asset_directory_paths(final_value)
            elif var_type == "list_path":
                temp_list = []
                warning_message = ""
                for p in util.get_list(final_value, split=False):
                    if os.path.exists(os.path.abspath(p)):
                        temp_list.append(p)
                    else:
                        if len(warning_message) > 0:
                            warning_message += "\n"
                        warning_message += f"Config Warning: Path does not exist: {os.path.abspath(p)}"
                if do_print and warning_message:
                    logger.warning(warning_message)
                if len(temp_list) > 0:
                    return temp_list
                else:
                    message = "No Paths exist"
            elif test_list is None or final_value in test_list:
                return final_value
            else:
                message = f"{text}: {final_value} is an invalid input"
            if var_type == "path" and default and os.path.exists(os.path.abspath(default)):
                return default
            elif var_type == "path" and default:
                if final_value:
                    message = f"neither {final_value} or the default path {default} could be found"
                else:
                    message = f"no {text} found and the default path {default} could not be found"
                default = None
            if default is not None or default_is_none:
                if default and attribute in {"token", "apikey", "api_key", "client_secret", "password"}:
                    logger.secret(default)
                    message = message + " using (redacted) as default"
                else:
                    message = message + f" using {default} as default"
            message = message + endline
            if req_default and default is None:
                raise Failed(f"Config Error: {attribute} attribute must be set under {parent} globally or under this specific Library")
            options = ""
            if test_list:
                for test_option, test_description in test_list.items():
                    if len(options) > 0:
                        options = f"{options}\n"
                    options = f"{options}    {test_option} ({test_description})"
            if (default is None and not default_is_none) or throw:
                if len(options) > 0:
                    message = message + "\n" + options
                raise Failed(f"Config Error: {message}")
            if do_print:
                logger.warning(f"Config Warning: {message}")
                if final_value and test_list is not None and final_value not in test_list:
                    logger.warning(options)
            return default

        def parse_mass_image_operation(input_dict, image_type, allow_tmdb=False, allow_tvdb=False, allow_show_levels=False, allow_ytmusic=False):
            image_config = input_dict.get(image_type)
            if not image_config:
                return None
            if not isinstance(image_config, dict):
                image_config = {"source": image_config}
            base_options = mass_poster_options if allow_ytmusic else mass_image_options
            options = {k: v for k, v in base_options.items() if (allow_tmdb or k != "tmdb") and (allow_tvdb or k != "tvdb")}
            _language = check_for_attribute(image_config, "language", default_is_none=True, do_print=False, save=False)
            if _language is not None:
                _language = str(_language).lower()
                if self.TMDb and _language not in self.TMDb.TMDb._iso_639_1:
                    raise Failed(f"Config Error: mass_image_update {image_type} language {_language} is not a valid ISO 639-1 language code")
            if isinstance(image_config.get("source"), list):
                sources = check_for_attribute(image_config, "source", test_list=options, var_type="lower_list", default_is_none=True, save=False)
                source = sources[0] if sources else None
            else:
                source = check_for_attribute(image_config, "source", test_list=options, default_is_none=True, save=False)
                sources = [source] if source else []
            if allow_ytmusic and "ytmusic" in sources and not self.YouTubeMusic:
                raise Failed("Config Error: poster source ytmusic requires a working YouTube Music connection")
            parsed = {
                "source": source,
                "sources": sources,
                "language": _language,
                "ignore_locked": check_for_attribute(image_config, "ignore_locked", var_type="bool", default=False, do_print=False, save=False),
                "ignore_overlays": check_for_attribute(image_config, "ignore_overlays", var_type="bool", default=False, do_print=False, save=False),
            }
            if allow_show_levels:
                parsed["seasons"] = check_for_attribute(image_config, "seasons", var_type="bool", default=True, do_print=False, save=False)
                parsed["episodes"] = check_for_attribute(image_config, "episodes", var_type="bool", default=True, do_print=False, save=False)
            return parsed

        def expand_mass_metadata_operation(config_op, input_dict):
            if not input_dict or not isinstance(input_dict, dict):
                raise Failed("Config Error: mass_metadata_update must be a dictionary")
            supported = {"original_title", "studio", "originally_available", "added_at", "backup", "collections", "genre", "content_rating", "labels", "ratings", "poster", "background", "logo", "square_art", "squart_art"}
            unknown = set(input_dict) - supported
            if unknown:
                raise Failed(f"Config Error: mass_metadata_update options not supported: {sorted(unknown)}")
            base_op = dict(config_op)
            base_op.pop("mass_metadata_update", None)
            base_schedule = base_op.pop("schedule", None)
            output_ops = []

            def get_schedule(input_value, inherited_schedule=None):
                if isinstance(input_value, dict) and "schedule" in input_value:
                    return input_value["schedule"]
                return inherited_schedule

            def get_source(input_value):
                if isinstance(input_value, dict) and "source" in input_value:
                    return input_value["source"]
                return input_value

            def add_expanded(new_key, old_key, value, output_op):
                if old_key in output_op:
                    logger.warning(f"Config Warning: Operation {new_key} ignored because {old_key} is already scheduled")
                else:
                    output_op[old_key] = value

            def add_operation(new_key, expanded_values, schedule=None):
                output_op = {}
                schedule = schedule if schedule is not None else base_schedule
                if schedule is not None:
                    output_op["schedule"] = schedule
                for old_key, value in expanded_values.items():
                    add_expanded(new_key, old_key, value, output_op)
                output_ops.append(output_op)

            if base_op:
                if base_schedule is not None:
                    base_op["schedule"] = base_schedule
                output_ops.append(base_op)

            direct_aliases = {
                "original_title": "mass_original_title_update",
                "studio": "mass_studio_update",
                "originally_available": "mass_originally_available_update",
                "added_at": "mass_added_at_update",
            }
            for new_key, old_key in direct_aliases.items():
                if new_key in input_dict:
                    input_value = input_dict[new_key]
                    add_operation(new_key, {old_key: get_source(input_value)}, schedule=get_schedule(input_value))

            if "backup" in input_dict:
                backup_config = input_dict["backup"]
                if isinstance(backup_config, dict):
                    backup_config = {k: v for k, v in backup_config.items() if k != "schedule"}
                add_operation("backup", {"metadata_backup": backup_config}, schedule=get_schedule(input_dict["backup"]))

            if "collections" in input_dict:
                collections_config = input_dict["collections"]
                collections_schedule = get_schedule(collections_config)
                if isinstance(collections_config, dict):
                    if "mode" in collections_config:
                        add_operation("collections.mode", {"mass_collection_mode": collections_config["mode"]}, schedule=collections_schedule)
                else:
                    add_operation("collections", {"mass_collection_mode": collections_config}, schedule=collections_schedule)

            if "genre" in input_dict:
                genre_config = input_dict["genre"]
                genre_schedule = get_schedule(genre_config)
                expanded_values = {}
                if isinstance(genre_config, dict):
                    if "mappings" in genre_config:
                        expanded_values["genre_mapper"] = genre_config["mappings"]
                    if "source" in genre_config:
                        expanded_values["mass_genre_update"] = genre_config["source"]
                    else:
                        genre_updates = [k for k in genre_config if k not in ["mappings", "schedule"]]
                        if genre_updates:
                            expanded_values["mass_genre_update"] = genre_updates
                else:
                    expanded_values["mass_genre_update"] = genre_config
                if expanded_values:
                    add_operation("genre", expanded_values, schedule=genre_schedule)

            if "content_rating" in input_dict:
                content_rating_config = input_dict["content_rating"]
                content_rating_schedule = get_schedule(content_rating_config)
                expanded_values = {}
                if isinstance(content_rating_config, dict):
                    if "mappings" in content_rating_config:
                        expanded_values["content_rating_mapper"] = content_rating_config["mappings"]
                    if "source" in content_rating_config:
                        expanded_values["mass_content_rating_update"] = content_rating_config["source"]
                    else:
                        content_rating_updates = [k for k in content_rating_config if k not in ["mappings", "schedule"]]
                        if content_rating_updates:
                            expanded_values["mass_content_rating_update"] = content_rating_updates
                else:
                    expanded_values["mass_content_rating_update"] = content_rating_config
                if expanded_values:
                    add_operation("content_rating", expanded_values, schedule=content_rating_schedule)

            if "labels" in input_dict:
                labels_config = input_dict["labels"]
                labels_schedule = get_schedule(labels_config)
                if isinstance(labels_config, dict):
                    if "severity" in labels_config:
                        add_operation("labels.severity", {"mass_imdb_parental_labels": labels_config["severity"]}, schedule=labels_schedule)
                else:
                    add_operation("labels", {"mass_imdb_parental_labels": labels_config}, schedule=labels_schedule)

            if "ratings" in input_dict:
                ratings_config = input_dict["ratings"]
                if not isinstance(ratings_config, dict):
                    raise Failed("Config Error: mass_metadata_update ratings must be a dictionary")
                ratings_schedule = get_schedule(ratings_config)
                ratings_aliases = {
                    "audience": "mass_audience_rating_update",
                    "critic": "mass_critic_rating_update",
                    "user": "mass_user_rating_update",
                    "episode_audience": "mass_episode_audience_rating_update",
                    "episode_critic": "mass_episode_critic_rating_update",
                    "episode_user": "mass_episode_user_rating_update",
                }
                ratings_aliases.update(SILO_OPERATIONS)
                unknown = set(ratings_config) - set(ratings_aliases) - {"schedule"}
                if unknown:
                    raise Failed(f"Config Error: Unsupported rating targets: {sorted(unknown)}")
                for new_key, old_key in ratings_aliases.items():
                    if new_key in ratings_config:
                        input_value = ratings_config[new_key]
                        add_operation(f"ratings.{new_key}", {old_key: get_source(input_value)}, schedule=get_schedule(input_value, inherited_schedule=ratings_schedule))

            for image_key in ["poster", "background", "logo", "square_art", "squart_art"]:
                if image_key in input_dict:
                    image_config = input_dict[image_key]
                    if isinstance(image_config, dict):
                        image_config = {k: v for k, v in image_config.items() if k != "schedule"}
                    add_operation(image_key, {"mass_image_update": {image_key: image_config}}, schedule=get_schedule(input_dict[image_key]))
            return output_ops

        settings_block = self.data.get("settings") if isinstance(self.data.get("settings"), dict) else None
        threading_settings = settings_block.get("threading") if settings_block and isinstance(settings_block.get("threading"), dict) else {}

        self.general = {
            "run_order": check_for_attribute(
                self.data,
                "run_order",
                parent="settings",
                var_type="lower_list",
                test_list=run_order_options,
                default=["operations", "metadata", "collections", "overlays"],
            ),
            "cache": check_for_attribute(self.data, "cache", parent="settings", var_type="bool", default=True),
            "cache_expiration": check_for_attribute(self.data, "cache_expiration", parent="settings", var_type="int", default=60, int_min=1),
            "threading": {
                # settings.threading is two levels deep (past check_for_attribute's single `parent` support), so read it as its own sub-dict; do_print=False throughout so an unconfigured run stays silent.
                # Phase 2 (2026-07-30): workers/prefetch_collection_children now default to the bake-off-validated posture - an absent block behaves like the proven-fast config, not workers:1.
                "workers": check_for_attribute(threading_settings, "workers", var_type="int", default=4, int_min=1, save=False, do_print=False),
                "tmdb_pages": check_for_attribute(threading_settings, "tmdb_pages", default="off", test_list=threading_tmdb_pages_options, save=False, do_print=False),
                "parallel_sources": check_for_attribute(threading_settings, "parallel_sources", var_type="bool", default=False, save=False, do_print=False),
                # Confirmed ~2.7-3.0% wall-time win at workers:4, no further gain at workers:8 (overnight churn-loop A/B, see perf-results-log.md) - defaults on.
                "prefetch_collection_children": check_for_attribute(threading_settings, "prefetch_collection_children", var_type="bool", default=True, save=False, do_print=False),
            },
            "asset_directory": check_for_attribute(self.data, "asset_directory", parent="settings", var_type="asset_paths", default_is_none=True),
            "asset_folders": check_for_attribute(self.data, "asset_folders", parent="settings", var_type="bool", default=True),
            "asset_depth": check_for_attribute(self.data, "asset_depth", parent="settings", var_type="int", default=0),
            "create_asset_folders": check_for_attribute(self.data, "create_asset_folders", parent="settings", var_type="bool", default=False),
            "prioritize_assets": check_for_attribute(self.data, "prioritize_assets", parent="settings", var_type="bool", default=False),
            "dimensional_asset_rename": check_for_attribute(self.data, "dimensional_asset_rename", parent="settings", var_type="bool", default=False),
            "download_url_assets": check_for_attribute(self.data, "download_url_assets", parent="settings", var_type="bool", default=False),
            "show_missing_assets": check_for_attribute(self.data, "show_missing_assets", parent="settings", var_type="bool", default=True),
            "show_missing_season_assets": check_for_attribute(self.data, "show_missing_season_assets", parent="settings", var_type="bool", default=False),
            "show_missing_episode_assets": check_for_attribute(self.data, "show_missing_episode_assets", parent="settings", var_type="bool", default=False),
            "show_asset_not_needed": check_for_attribute(self.data, "show_asset_not_needed", parent="settings", var_type="bool", default=True),
            "sync_mode": check_for_attribute(self.data, "sync_mode", parent="settings", default="append", test_list=sync_modes),
            "allow_smart_fallback": check_for_attribute(self.data, "allow_smart_fallback", parent="settings", var_type="bool", default=True),
            "default_collection_order": check_for_attribute(self.data, "default_collection_order", parent="settings", default_is_none=True),
            "minimum_items": check_for_attribute(self.data, "minimum_items", parent="settings", var_type="int", default=1),
            "item_refresh_delay": check_for_attribute(self.data, "item_refresh_delay", parent="settings", var_type="int", default=0),
            "delete_below_minimum": check_for_attribute(self.data, "delete_below_minimum", parent="settings", var_type="bool", default=False),
            "delete_not_scheduled": check_for_attribute(self.data, "delete_not_scheduled", parent="settings", var_type="bool", default=False),
            "auto_sort_hubs": check_for_attribute(self.data, "auto_sort_hubs", parent="settings", test_list=hub_sort_options, default_is_none=True),
            "run_again_delay": check_for_attribute(self.data, "run_again_delay", parent="settings", var_type="int", default=0),
            "missing_only_released": check_for_attribute(self.data, "missing_only_released", parent="settings", var_type="bool", default=False),
            "only_filter_missing": check_for_attribute(self.data, "only_filter_missing", parent="settings", var_type="bool", default=False),
            "show_unmanaged": check_for_attribute(self.data, "show_unmanaged", parent="settings", var_type="bool", default=True),
            "show_unconfigured": check_for_attribute(self.data, "show_unconfigured", parent="settings", var_type="bool", default=True),
            "show_filtered": check_for_attribute(self.data, "show_filtered", parent="settings", var_type="bool", default=False),
            "show_unfiltered": check_for_attribute(self.data, "show_unfiltered", parent="settings", var_type="bool", default=False),
            "show_options": check_for_attribute(self.data, "show_options", parent="settings", var_type="bool", default=False),
            "show_missing": check_for_attribute(self.data, "show_missing", parent="settings", var_type="bool", default=True),
            "save_report": check_for_attribute(self.data, "save_report", parent="settings", var_type="bool", default=False),
            "tvdb_language": check_for_attribute(self.data, "tvdb_language", parent="settings", default="default"),
            "ignore_ids": check_for_attribute(self.data, "ignore_ids", parent="settings", var_type="int_list", default_is_none=True),
            "ignore_imdb_ids": check_for_attribute(self.data, "ignore_imdb_ids", parent="settings", var_type="lower_list", default_is_none=True),
            "playlist_sync_to_users": check_for_attribute(self.data, "playlist_sync_to_users", parent="settings", default_is_none=True),
            "playlist_exclude_users": check_for_attribute(self.data, "playlist_exclude_users", parent="settings", default_is_none=True),
            "playlist_report": check_for_attribute(self.data, "playlist_report", parent="settings", var_type="bool", default=True),
            "verify_ssl": check_for_attribute(self.data, "verify_ssl", parent="settings", var_type="bool", default=True, save=False),
            "custom_repo": check_for_attribute(self.data, "custom_repo", parent="settings", default_is_none=True),
            "overlay_artwork_filetype": check_for_attribute(
                self.data,
                "overlay_artwork_filetype",
                parent="settings",
                test_list=filetype_list,
                translations={"webp": "webp_lossy"},
                default="webp_lossy",
            ),
            "overlay_artwork_quality": check_for_attribute(
                self.data,
                "overlay_artwork_quality",
                parent="settings",
                var_type="int",
                default=90,
                int_min=1,
                int_max=100,
            ),
            "assets_for_all": check_for_attribute(
                self.data,
                "assets_for_all",
                parent="settings",
                var_type="bool",
                default=False,
                save=False,
                do_print=False,
            ),
            "assets_for_all_collections": check_for_attribute(
                self.data,
                "assets_for_all_collections",
                parent="settings",
                var_type="bool",
                default=False,
                save=False,
                do_print=False,
            ),
        }
        # feat/threading: created only when workers>1, torn down alongside Cache.close() in kometa.py's run cleanup - never a module-level singleton, never outlives this Config/run.
        self.thread_pool = ThreadPoolExecutor(max_workers=self.general["threading"]["workers"]) if self.general["threading"]["workers"] > 1 else None
        # Experiment C: one lock per service, lazily created (double-checked locking - meta-lock only guards dict mutation, not the service call).
        self.service_locks = {}
        self._service_locks_meta_lock = threading.Lock()
        self.custom_repo = None
        if self.general["custom_repo"]:
            repo = self.general["custom_repo"]
            if "https://github.com/" in repo:
                repo = repo.replace("https://github.com/", "https://raw.githubusercontent.com/").replace("/tree/", "/")
                if not repo.endswith("/"):
                    repo += "/"
            self.custom_repo = repo

        if not self.general["verify_ssl"]:
            self.Requests.no_verify_ssl()

        add_operations = True if "operations" not in self.general["run_order"] else False
        add_metadata = True if "metadata" not in self.general["run_order"] else False
        add_collection = True if "collections" not in self.general["run_order"] else False
        add_overlays = True if "overlays" not in self.general["run_order"] else False
        if add_operations or add_metadata or add_collection or add_overlays:
            new_run_order = []
            for run_order in self.general["run_order"]:
                if add_operations and not new_run_order:
                    new_run_order.append("operations")
                    if add_metadata:
                        new_run_order.append("metadata")
                        if add_collection:
                            new_run_order.append("collections")
                new_run_order.append(run_order)
                if add_metadata and run_order == "operations":
                    new_run_order.append("metadata")
                if add_collection and (run_order == "metadata" or (run_order == "operations" and add_metadata)):
                    new_run_order.append("collections")
            if add_overlays:
                new_run_order.append("overlays")
            self.general["run_order"] = new_run_order

            config_yaml = self.Requests.file_yaml(self.config_path)
            if "settings" not in config_yaml.data or not config_yaml.data["settings"]:
                config_yaml.data["settings"] = {}
            config_yaml.data["settings"]["run_order"] = new_run_order
            config_yaml.save()

        if self.general["cache"]:
            logger.separator()
            self.Cache = Cache(self.config_path, self.general["cache_expiration"])
        else:
            self.Cache = None

        self.GitHub = GitHub(self.Requests, {"token": check_for_attribute(self.data, "token", parent="github", default_is_none=True)})

        try:
            self.PeoplePosters = PeoplePosters(
                self.Requests,
                self.GitHub,
                self.Cache,
                self.default_dir,
                {
                    "original_repo": check_for_attribute(self.data, "original_repo", parent="people_posters", default=people_posters.DEFAULT_ORIGINAL_REPO),
                    "transparent_repo": check_for_attribute(self.data, "transparent_repo", parent="people_posters", default=people_posters.DEFAULT_TRANSPARENT_REPO),
                    "branch": check_for_attribute(self.data, "branch", parent="people_posters", default_is_none=True),
                    "prune_days": check_for_attribute(self.data, "prune_days", parent="people_posters", var_type="int", default=people_posters.DEFAULT_PRUNE_DAYS),
                    "render_limit": check_for_attribute(self.data, "render_limit", parent="people_posters", var_type="int", default=people_posters.DEFAULT_RENDER_LIMIT),
                },
            )
        except Failed as e:
            logger.error(e)
            self.PeoplePosters = None

        logger.separator()

        self.NotifiarrFactory = None
        if "notifiarr" in self.data:
            logger.info("Connecting to Notifiarr...")
            try:
                self.NotifiarrFactory = Notifiarr(self.Requests, {"apikey": check_for_attribute(self.data, "apikey", parent="notifiarr", throw=True)})
            except Failed as e:
                if str(e).endswith("is blank"):
                    logger.warning(e)
                else:
                    logger.stacktrace()
                    logger.error(e)
            logger.info(f"Notifiarr Connection {'Failed' if self.NotifiarrFactory is None else 'Successful'}")
        else:
            logger.info("notifiarr attribute not found")

        self.GotifyFactory = None
        if "gotify" in self.data:
            logger.info("Connecting to Gotify...")
            try:
                self.GotifyFactory = Gotify(
                    self.Requests,
                    {
                        "url": check_for_attribute(self.data, "url", parent="gotify", throw=True),
                        "token": check_for_attribute(self.data, "token", parent="gotify", throw=True),
                    },
                )
            except Failed as e:
                if str(e).endswith("is blank"):
                    logger.warning(e)
                else:
                    logger.stacktrace()
                    logger.error(e)
            logger.info(f"Gotify Connection {'Failed' if self.GotifyFactory is None else 'Successful'}")
        else:
            logger.info("gotify attribute not found")

        self.NtfyFactory = None
        if "ntfy" in self.data:
            logger.info("Connecting to ntfy...")
            try:
                self.NtfyFactory = Ntfy(
                    self.Requests,
                    {
                        "url": check_for_attribute(self.data, "url", parent="ntfy", throw=True),
                        "token": check_for_attribute(self.data, "token", parent="ntfy", throw=True),
                        "topic": check_for_attribute(self.data, "topic", parent="ntfy", throw=True),
                    },
                )
            except Failed as e:
                if str(e).endswith("is blank"):
                    logger.warning(e)
                else:
                    logger.stacktrace()
                    logger.error(e)
            logger.info(f"ntfy Configuration {'Failed' if self.NtfyFactory is None else 'Successful'}")
        else:
            logger.info("ntfy attribute not found")

        self.AppriseFactory = None
        if "apprise" in self.data:
            logger.info("Connecting to Apprise...")
            try:
                self.AppriseFactory = AppriseNotify(
                    self.Requests,
                    {"config": check_for_attribute(self.data, "config", parent="apprise", throw=True)},
                )
            except Failed as e:
                if str(e).endswith("is blank"):
                    logger.warning(e)
                else:
                    logger.stacktrace()
                    logger.error(e)
            logger.info(f"Apprise Connection {'Failed' if self.AppriseFactory is None else 'Successful'}")
        else:
            logger.info("apprise attribute not found")

        self.webhooks = {
            "error": check_for_attribute(self.data, "error", parent="webhooks", var_type="list", default_is_none=True),
            "version": check_for_attribute(self.data, "version", parent="webhooks", var_type="list", default_is_none=True),
            "run_start": check_for_attribute(self.data, "run_start", parent="webhooks", var_type="list", default_is_none=True),
            "run_end": check_for_attribute(self.data, "run_end", parent="webhooks", var_type="list", default_is_none=True),
            "changes": check_for_attribute(self.data, "changes", parent="webhooks", var_type="list", default_is_none=True),
            "delete": check_for_attribute(self.data, "delete", parent="webhooks", var_type="list", default_is_none=True),
        }
        self.Webhooks = Webhooks(self, self.webhooks, notifiarr=self.NotifiarrFactory, gotify=self.GotifyFactory, ntfy=self.NtfyFactory, apprise=self.AppriseFactory)
        try:
            self.Webhooks.start_time_hooks(self.start_time)
            if self.Requests.has_new_version():
                self.Webhooks.version_hooks()
        except Failed as e:
            logger.stacktrace()
            logger.error(f"Webhooks Error: {e}")

        logger.save_errors = True
        logger.separator()

        if self.data.get("seerr"):
            logger.info("Connecting to Seerr...")
            try:
                self.seerr_config = {
                    "url": check_for_attribute(self.data, "url", parent="seerr", var_type="url", throw=True),
                    "apikey": check_for_attribute(self.data, "apikey", parent="seerr", throw=True),
                }
                self.Seerr = Seerr(self.Requests, self.seerr_config)
            except Failed as e:
                logger.error(e)
            logger.info(f"Seerr Configuration {'Failed' if self.Seerr is None else 'Successful'}")
        else:
            logger.info("seerr attribute not found")

        try:
            self.TMDb = None
            if "tmdb" in self.data:
                logger.info("Connecting to TMDb...")
                self.TMDb = TMDb(
                    self,
                    {
                        "apikey": check_for_attribute(self.data, "apikey", parent="tmdb", throw=True),
                        "language": check_for_attribute(self.data, "language", parent="tmdb", default="en"),
                        "expiration": check_for_attribute(self.data, "cache_expiration", parent="tmdb", var_type="int", default=60, int_min=1),
                    },
                )
                regions = {k.upper(): v for k, v in self.TMDb.iso_3166_1.items()}
                region = check_for_attribute(self.data, "region", parent="tmdb", test_list=regions, default_is_none=True)
                self.TMDb.region = str(region).upper() if region else region
                logger.info(f"TMDb Connection {'Failed' if self.TMDb is None else 'Successful'}")
            else:
                raise Failed("Config Error: tmdb attribute not found")

            logger.separator()

            self.OMDb = None
            if "omdb" in self.data:
                logger.info("Connecting to OMDb...")
                try:
                    self.OMDb = OMDb(
                        self.Requests,
                        self.Cache,
                        {
                            "apikey": check_for_attribute(self.data, "apikey", parent="omdb", throw=True),
                            "expiration": check_for_attribute(self.data, "cache_expiration", parent="omdb", var_type="int", default=60, int_min=1),
                        },
                    )
                except Failed as e:
                    if str(e).endswith("is blank"):
                        logger.warning(e)
                    else:
                        logger.error(e)
                logger.info(f"OMDb Connection {'Failed' if self.OMDb is None else 'Successful'}")
            else:
                logger.info("omdb attribute not found")

            logger.separator()

            self.LastFM = None
            if "lastfm" in self.data:
                logger.info("Connecting to Last.fm...")
                try:
                    lastfm_connector = LastFM(check_for_attribute(self.data, "apikey", parent="lastfm", throw=True, save=False))
                    lastfm_connector.validate_connection()
                    self.LastFM = lastfm_connector
                except Failed as e:
                    logger.error(e)
                logger.info(f"Last.fm Connection {'Failed' if self.LastFM is None else 'Successful'}")
            else:
                logger.info("lastfm attribute not found")

            logger.separator()

            self.YouTubeMusic = None
            logger.info("Connecting to YouTube Music (Public Mode)...")
            try:
                self.YouTubeMusic = YouTubeMusic()
            except Failed as e:
                logger.error(e)
            logger.info(f"YouTube Music Connection {'Failed' if self.YouTubeMusic is None else 'Successful (Public Mode)'}")

            logger.separator()

            self.MDBList = MDBList(self.Requests, self.Cache)
            if "mdblist" in self.data:
                logger.info("Connecting to MDBList...")
                try:
                    self.MDBList.add_key(
                        check_for_attribute(self.data, "apikey", parent="mdblist", throw=True),
                        check_for_attribute(self.data, "cache_expiration", parent="mdblist", var_type="int", default=60, int_min=1),
                    )
                    logger.info("MDBList Connection Successful")
                except Failed as e:
                    if str(e).endswith("is blank"):
                        logger.warning(e)
                    else:
                        logger.error(e)
                    logger.info("MDBList Connection Failed")
            else:
                logger.info("mdblist attribute not found")

            logger.separator()

            self.MyAnimeList = None
            if "mal" in self.data:
                logger.info("Connecting to My Anime List...")
                try:
                    mal_client_id = check_for_attribute(self.data, "client_id", parent="mal", throw=True)
                    if mal_client_id == OFFICIAL_CLIENT_ID:
                        # The utilities "Use Kometa App" block omits client_secret. Do not fail, and do not write client_secret: null.
                        mal_client_secret = check_for_attribute(self.data, "client_secret", parent="mal", default_is_none=True, save=False, do_print=False)
                    else:
                        mal_client_secret = check_for_attribute(self.data, "client_secret", parent="mal", throw=True)
                    self.MyAnimeList = MyAnimeList(
                        self.Requests,
                        self.Cache,
                        self.read_only,
                        {
                            "client_id": mal_client_id,
                            "client_secret": mal_client_secret,
                            "localhost_url": check_for_attribute(self.data, "localhost_url", parent="mal", default_is_none=True),
                            "cache_expiration": check_for_attribute(self.data, "cache_expiration", parent="mal", var_type="int", default=60, int_min=1),
                            "config_path": self.config_path,
                            "authorization": (self.data["mal"]["authorization"] if "authorization" in self.data["mal"] else None),
                        },
                    )
                except Failed as e:
                    if str(e).endswith("is blank"):
                        logger.warning(e)
                    else:
                        logger.error(e)
                logger.info(f"My Anime List Connection {'Failed' if self.MyAnimeList is None else 'Successful'}")
            else:
                logger.info("mal attribute not found")

            if "anidb" in self.data:
                logger.separator()
                logger.info("Connecting to AniDB...")

                self.AniDB = AniDB(
                    self.Requests,
                    self.Cache,
                    {
                        "language": check_for_attribute(self.data, "language", parent="anidb", default="en"),
                        "enable_mature": check_for_attribute(self.data, "enable_mature", parent="anidb", default=False),
                    },
                )

                try:
                    self.AniDB.authorize(check_for_attribute(self.data, "cache_expiration", parent="anidb", var_type="int", default=60, int_min=1))
                except Failed as e:
                    if str(e).endswith("is blank"):
                        logger.warning(e)
                    else:
                        logger.error(e)
                logger.info(f"AniDB API Connection {'Successful' if self.AniDB.is_authorized else 'Failed'}")

            logger.separator()

            self.playlist_names = []
            self.playlist_files = []
            # Playlist files scheduled out of this run, loaded only so their names are known.
            self.unscheduled_playlist_files = []
            # Playlist files whose names are unknown this run.
            self.incomplete_playlist_files = []
            if "playlist_files" not in self.data:
                logger.info("playlist_files attribute not found")
            elif not self.data["playlist_files"]:
                logger.info("playlist_files attribute is blank")
            else:
                logger.info("")
                logger.info("Reading in Playlist Files")
                files, had_scheduled = util.load_files(
                    self.data["playlist_files"],
                    "playlist_files",
                    schedule=(current_time, self.run_hour, self.ignore_schedules),
                )
                if not files and not had_scheduled:
                    raise Failed("Config Error: No Paths Found for playlist_files")
                if had_scheduled:
                    # Like configured collection files: read the names of files scheduled out of this run without running them.
                    all_files, _ = util.load_files(self.data["playlist_files"], "playlist_files")
                    for file_type, playlist_file, temp_vars, asset_directory in [entry for entry in all_files if entry not in files]:
                        try:
                            self.unscheduled_playlist_files.append(PlaylistFile(self, file_type, playlist_file, temp_vars, asset_directory))
                        except (Failed, NotScheduled):
                            self.incomplete_playlist_files.append(str(playlist_file))
                for file_type, playlist_file, temp_vars, asset_directory in files:
                    try:
                        playlist_obj = PlaylistFile(self, file_type, playlist_file, temp_vars, asset_directory)
                        self.playlist_names.extend([p for p in playlist_obj.playlists])
                        self.playlist_files.append(playlist_obj)
                    except Failed as e:
                        logger.info("Playlist File Failed To Load")
                        logger.error(e)
                        self.incomplete_playlist_files.append(str(playlist_file))
                    except NotScheduled as e:
                        logger.info("")
                        logger.separator(f"Skipping {e} Playlist File")
                        self.incomplete_playlist_files.append(str(playlist_file))

            self.TVDb = TVDb(self.Requests, self.Cache, self.general["tvdb_language"], self.general["cache_expiration"])
            self.IMDb = IMDb(self.Requests, self.Cache, self.default_dir)
            self.Convert = Convert(self.Requests, self.Cache, self.TMDb)
            self.AniList = AniList(self.Requests)
            self.ICheckMovies = ICheckMovies(self.Requests)
            self.Letterboxd = Letterboxd(self.Requests, self.Cache)
            self.BoxOfficeMojo = BoxOfficeMojo(self.Requests, self.Cache)
            self.StevenLu = StevenLu(self.Requests)
            self.Simkl = Simkl(
                self.Requests,
                self.Cache,
                read_only=self.read_only,
                config_path=self.config_path,
                authorization=self.data.get("simkl"),
            )
            self.Serializd = None
            if "serializd" in self.data:
                logger.info("Connecting to Serializd...")
                try:
                    self.Serializd = Serializd(
                        check_for_attribute(self.data, "email", parent="serializd", throw=True),
                        check_for_attribute(self.data, "password", parent="serializd", throw=True),
                        timeout=check_for_attribute(self.data, "timeout", parent="serializd", var_type="int", default=60, int_min=1),
                    )
                except Failed as e:
                    if str(e).endswith("is blank"):
                        logger.warning(e)
                    else:
                        logger.error(e)
                logger.info(f"Serializd Connection {'Failed' if self.Serializd is None else 'Successful'}")
            else:
                logger.info("serializd attribute not found")
            self.TextFile = TextFile(self.Requests)
            self.Ergast = Ergast(self.Requests, self.Cache)
            self.Floppy = None
            if "floppy" in self.data:
                logger.info("Connecting to Floppy...")
                try:
                    floppy_obj = Floppy(
                        self.Requests,
                        {
                            "url": check_for_attribute(self.data, "url", parent="floppy", throw=True),
                            "token": check_for_attribute(self.data, "token", parent="floppy", default_is_none=True),
                        },
                    )
                    floppy_obj.test_connection()
                    self.Floppy = floppy_obj
                except Failed as e:
                    if str(e).endswith("is blank"):
                        logger.warning(e)
                    else:
                        logger.error(e)
                logger.info(f"Floppy Connection {'Failed' if self.Floppy is None else 'Successful'}")
            else:
                logger.info("floppy attribute not found")

            logger.separator()
            self.YamTrack = None
            if "yamtrack" in self.data:
                logger.info("Connecting to YamTrack...")
                try:
                    yamtrack_obj = YamTrack(
                        self.Requests,
                        {
                            "url": check_for_attribute(self.data, "url", parent="yamtrack", throw=True),
                            "username": check_for_attribute(self.data, "username", parent="yamtrack", throw=True),
                            "password": check_for_attribute(self.data, "password", parent="yamtrack", throw=True),
                        },
                    )
                    yamtrack_obj.test_connection()
                    self.YamTrack = yamtrack_obj
                except Failed as e:
                    if str(e).endswith("is blank"):
                        logger.warning(e)
                    else:
                        logger.error(e)
                logger.info(f"YamTrack Connection {'Failed' if self.YamTrack is None else 'Successful'}")
            else:
                logger.info("yamtrack attribute not found")

            logger.separator()

            self.FlickList = None
            if "flicklist" in self.data:
                logger.info("Connecting to FlickList...")
                try:
                    flicklist_obj = FlickList(
                        self.Requests,
                        self.read_only,
                        {"api_key": check_for_attribute(self.data, "api_key", parent="flicklist", throw=True)},
                    )
                    flicklist_obj.test_connection()
                    self.FlickList = flicklist_obj
                except Failed as e:
                    if str(e).endswith("is blank"):
                        logger.warning(e)
                    else:
                        logger.error(e)
                logger.info(f"FlickList Connection {'Failed' if self.FlickList is None else 'Successful'}")
            else:
                logger.info("flicklist attribute not found")

            logger.separator()

            self.Listrr = None
            if "listrr" in self.data:
                logger.info("Connecting to Listrr...")
                try:
                    apikey = check_for_attribute(self.data, "apikey", parent="listrr", throw=True)
                    if isinstance(apikey, str):
                        apikey = apikey.strip()
                        if not apikey:
                            raise Failed("Config Error: listrr sub-attribute apikey is blank")
                    listrr_obj = Listrr(self.Requests, apikey)
                    listrr_obj.test_connection()
                    self.Listrr = listrr_obj
                except Failed as e:
                    if str(e).endswith("is blank"):
                        logger.warning(e)
                    else:
                        logger.error(e)
                logger.info(f"Listrr Connection {'Failed' if self.Listrr is None else 'Successful'}")
            else:
                logger.info("listrr attribute not found")

            logger.separator()

            self.WeTrakr = None
            if "wetrakr" in self.data:
                logger.info("Connecting to WeTrakr...")
                try:
                    wetrakr_obj = WeTrakr(
                        self.Requests,
                        self.read_only,
                        {
                            "client_id": check_for_attribute(self.data, "client_id", parent="wetrakr", default_is_none=True),
                            "config_path": self.config_path,
                            "authorization": (self.data["wetrakr"]["authorization"] if "authorization" in self.data["wetrakr"] else None),
                        },
                    )
                    wetrakr_obj.test_connection()
                    self.WeTrakr = wetrakr_obj
                except Failed as e:
                    if str(e).endswith("is blank"):
                        logger.warning(e)
                    else:
                        logger.error(e)
                logger.info(f"WeTrakr Connection {'Failed' if self.WeTrakr is None else 'Successful'}")
            else:
                logger.info("wetrakr attribute not found")

            logger.separator()

            logger.info("Connecting to Libraries...")

            self.general["plex"] = {
                "url": check_for_attribute(self.data, "url", parent="plex", var_type="url", default_is_none=True),
                "token": check_for_attribute(self.data, "token", parent="plex", default_is_none=True),
                "timeout": check_for_attribute(self.data, "timeout", parent="plex", var_type="int", default=60),
                "verify_ssl": check_for_attribute(self.data, "verify_ssl", parent="plex", var_type="bool", default_is_none=True),
                "db_cache": check_for_attribute(self.data, "db_cache", parent="plex", var_type="int", default_is_none=True),
            }
            for attr in ["clean_bundles", "empty_trash", "optimize"]:
                if not isinstance(self.data.get("plex"), dict):
                    # No global plex block, as in a config whose libraries all use media_servers: nothing to check or warn about (#3936).
                    self.general["plex"][attr] = False
                    continue
                try:
                    self.general["plex"][attr] = check_for_attribute(self.data, attr, parent="plex", var_type="bool", default=False, throw=True)
                except Failed as e:
                    if "plex" in self.data and attr in self.data["plex"] and self.data["plex"][attr]:
                        self.general["plex"][attr] = self.data["plex"][attr]
                    else:
                        self.general["plex"][attr] = False
                        logger.warning(str(e).replace("Error", "Warning"))
            self.general["radarr"] = {
                "url": check_for_attribute(self.data, "url", parent="radarr", var_type="url", default_is_none=True),
                "token": check_for_attribute(self.data, "token", parent="radarr", default_is_none=True),
                "add_missing": check_for_attribute(self.data, "add_missing", parent="radarr", var_type="bool", default=False),
                "add_existing": check_for_attribute(self.data, "add_existing", parent="radarr", var_type="bool", default=False),
                "upgrade_existing": check_for_attribute(self.data, "upgrade_existing", parent="radarr", var_type="bool", default=False),
                "monitor_existing": check_for_attribute(self.data, "monitor_existing", parent="radarr", var_type="bool", default=False),
                "ignore_cache": check_for_attribute(self.data, "ignore_cache", parent="radarr", var_type="bool", default=False),
                "root_folder_path": check_for_attribute(self.data, "root_folder_path", parent="radarr", default_is_none=True),
                "monitor": check_for_attribute(self.data, "monitor", parent="radarr", var_type="bool", default=True),
                "availability": check_for_attribute(
                    self.data,
                    "availability",
                    parent="radarr",
                    test_list=radarr.availability_descriptions,
                    default="announced",
                ),
                "quality_profile": check_for_attribute(self.data, "quality_profile", parent="radarr", default_is_none=True),
                "tag": check_for_attribute(self.data, "tag", parent="radarr", var_type="lower_list", default_is_none=True),
                "search": check_for_attribute(self.data, "search", parent="radarr", var_type="bool", default=False),
                "radarr_path": check_for_attribute(self.data, "radarr_path", parent="radarr", default_is_none=True),
                "plex_path": check_for_attribute(self.data, "plex_path", parent="radarr", default_is_none=True),
            }
            self.general["sonarr"] = {
                "url": check_for_attribute(self.data, "url", parent="sonarr", var_type="url", default_is_none=True),
                "token": check_for_attribute(self.data, "token", parent="sonarr", default_is_none=True),
                "add_missing": check_for_attribute(self.data, "add_missing", parent="sonarr", var_type="bool", default=False),
                "add_existing": check_for_attribute(self.data, "add_existing", parent="sonarr", var_type="bool", default=False),
                "upgrade_existing": check_for_attribute(self.data, "upgrade_existing", parent="sonarr", var_type="bool", default=False),
                "monitor_existing": check_for_attribute(self.data, "monitor_existing", parent="sonarr", var_type="bool", default=False),
                "ignore_cache": check_for_attribute(self.data, "ignore_cache", parent="sonarr", var_type="bool", default=False),
                "root_folder_path": check_for_attribute(self.data, "root_folder_path", parent="sonarr", default_is_none=True),
                "monitor": check_for_attribute(self.data, "monitor", parent="sonarr", test_list=sonarr.monitor_descriptions, default="all"),
                "quality_profile": check_for_attribute(self.data, "quality_profile", parent="sonarr", default_is_none=True),
                "language_profile": check_for_attribute(self.data, "language_profile", parent="sonarr", default_is_none=True),
                "series_type": check_for_attribute(
                    self.data,
                    "series_type",
                    parent="sonarr",
                    test_list=sonarr.series_type_descriptions,
                    default="standard",
                ),
                "season_folder": check_for_attribute(self.data, "season_folder", parent="sonarr", var_type="bool", default=True),
                "tag": check_for_attribute(self.data, "tag", parent="sonarr", var_type="lower_list", default_is_none=True),
                "search": check_for_attribute(self.data, "search", parent="sonarr", var_type="bool", default=False),
                "cutoff_search": check_for_attribute(self.data, "cutoff_search", parent="sonarr", var_type="bool", default=False),
                "sonarr_path": check_for_attribute(self.data, "sonarr_path", parent="sonarr", default_is_none=True),
                "plex_path": check_for_attribute(self.data, "plex_path", parent="sonarr", default_is_none=True),
            }
            self.general["lidarr"] = {
                "url": check_for_attribute(self.data, "url", parent="lidarr", var_type="url", default_is_none=True),
                "token": check_for_attribute(self.data, "token", parent="lidarr", default_is_none=True),
                "add_missing": check_for_attribute(self.data, "add_missing", parent="lidarr", var_type="bool", default=False),
                "add_existing": check_for_attribute(self.data, "add_existing", parent="lidarr", var_type="bool", default=False),
                "upgrade_existing": check_for_attribute(self.data, "upgrade_existing", parent="lidarr", var_type="bool", default=False),
                "monitor_existing": check_for_attribute(self.data, "monitor_existing", parent="lidarr", var_type="bool", default=False),
                "ignore_cache": check_for_attribute(self.data, "ignore_cache", parent="lidarr", var_type="bool", default=False),
                "root_folder_path": check_for_attribute(self.data, "root_folder_path", parent="lidarr", default_is_none=True),
                "monitor": check_for_attribute(self.data, "monitor", parent="lidarr", test_list=lidarr.monitor_descriptions, default="all"),
                "monitor_new_albums": check_for_attribute(self.data, "monitor_new_albums", parent="lidarr", test_list=lidarr.monitor_new_albums_descriptions, default="all"),
                "quality_profile": check_for_attribute(self.data, "quality_profile", parent="lidarr", default_is_none=True),
                "tag": check_for_attribute(self.data, "tag", parent="lidarr", var_type="lower_list", default_is_none=True),
                "search": check_for_attribute(self.data, "search", parent="lidarr", var_type="bool", default=False),
                "lidarr_path": check_for_attribute(self.data, "lidarr_path", parent="lidarr", default_is_none=True),
                "plex_path": check_for_attribute(self.data, "plex_path", parent="lidarr", default_is_none=True),
            }
            self.general["tautulli"] = {
                "url": check_for_attribute(self.data, "url", parent="tautulli", var_type="url", default_is_none=True),
                "apikey": check_for_attribute(self.data, "apikey", parent="tautulli", default_is_none=True),
            }
            self.general["tracearr"] = {
                "url": check_for_attribute(self.data, "url", parent="tracearr", var_type="url", default_is_none=True),
                "apikey": check_for_attribute(self.data, "apikey", parent="tracearr", default_is_none=True),
                "server_id": check_for_attribute(self.data, "server_id", parent="tracearr", default_is_none=True),
            }

            self.media_servers = {}
            raw_servers = self.data.get("media_servers") if isinstance(self.data, dict) else None
            if raw_servers is not None:
                if not isinstance(raw_servers, dict) or not raw_servers:
                    raise Failed("Config Error: media_servers must be a dictionary of named servers")
                for server_name, server_data in raw_servers.items():
                    self.media_servers[str(server_name)] = build_media_server(str(server_name), server_data)

            self.libraries = []
            # Libraries whose connection failed; reports that must see every library check this.
            self.failed_libraries = []
            self.run_libraries = []
            self.server_filtered_libraries = set()
            libs = check_for_attribute(self.data, "libraries", throw=True)

            for library_name, lib in expand_libraries(libs, self.media_servers, self.requested_libraries, self.requested_servers, self.requested_server_types, server_filtered_libraries=self.server_filtered_libraries):
                params = {o: None for o in library_operations}
                params["mass_logo_update"] = None
                params["mass_square_art_update"] = None
                params["mapping_name"] = str(library_name)
                params["silo_shelves"] = check_for_attribute(lib, "silo_shelves", var_type="bool", default=False, do_print=False, save=False)
                params["name"] = str(lib["library_name"]) if lib and "library_name" in lib and lib["library_name"] else str(library_name)
                display_name = f"{params['name']} ({params['mapping_name']})" if lib and "library_name" in lib and lib["library_name"] else params["mapping_name"]

                logger.separator(f"{display_name} Configuration")
                logger.info("")
                logger.info(f"Connecting to {display_name} Library...")

                params["run_order"] = check_for_attribute(
                    lib,
                    "run_order",
                    parent="settings",
                    var_type="lower_list",
                    default=self.general["run_order"],
                    do_print=False,
                    save=False,
                )
                global_items, global_collections = util.resolve_asset_directories(self.general["asset_directory"], None)
                configured_assets = check_for_attribute(lib, "asset_directory", parent="settings", var_type="asset_paths", default_is_none=True, do_print=False, save=False)
                params["asset_directory"], params["collection_asset_directory"] = util.resolve_asset_directories(configured_assets, None, global_items, global_collections)
                if isinstance(self.general["asset_directory"], dict) or isinstance(configured_assets, dict):
                    # Log roots once, after the Plex library type is known.
                    params["defer_asset_directory_logging"] = True
                params["asset_folders"] = check_for_attribute(
                    lib,
                    "asset_folders",
                    parent="settings",
                    var_type="bool",
                    default=self.general["asset_folders"],
                    do_print=False,
                    save=False,
                )
                params["asset_depth"] = check_for_attribute(
                    lib,
                    "asset_depth",
                    parent="settings",
                    var_type="int",
                    default=self.general["asset_depth"],
                    do_print=False,
                    save=False,
                )
                params["sync_mode"] = check_for_attribute(
                    lib,
                    "sync_mode",
                    parent="settings",
                    test_list=sync_modes,
                    default=self.general["sync_mode"],
                    do_print=False,
                    save=False,
                )
                params["default_collection_order"] = check_for_attribute(
                    lib,
                    "default_collection_order",
                    parent="settings",
                    default=self.general["default_collection_order"],
                    default_is_none=True,
                    do_print=False,
                    save=False,
                )
                params["show_unmanaged"] = check_for_attribute(
                    lib,
                    "show_unmanaged",
                    parent="settings",
                    var_type="bool",
                    default=self.general["show_unmanaged"],
                    do_print=False,
                    save=False,
                )
                params["show_unconfigured"] = check_for_attribute(
                    lib,
                    "show_unconfigured",
                    parent="settings",
                    var_type="bool",
                    default=self.general["show_unconfigured"],
                    do_print=False,
                    save=False,
                )
                params["show_filtered"] = check_for_attribute(
                    lib,
                    "show_filtered",
                    parent="settings",
                    var_type="bool",
                    default=self.general["show_filtered"],
                    do_print=False,
                    save=False,
                )
                params["show_unfiltered"] = check_for_attribute(
                    lib,
                    "show_unfiltered",
                    parent="settings",
                    var_type="bool",
                    default=self.general["show_unfiltered"],
                    do_print=False,
                    save=False,
                )
                params["show_options"] = check_for_attribute(
                    lib,
                    "show_options",
                    parent="settings",
                    var_type="bool",
                    default=self.general["show_options"],
                    do_print=False,
                    save=False,
                )
                params["show_missing"] = check_for_attribute(
                    lib,
                    "show_missing",
                    parent="settings",
                    var_type="bool",
                    default=self.general["show_missing"],
                    do_print=False,
                    save=False,
                )
                params["show_missing_assets"] = check_for_attribute(
                    lib,
                    "show_missing_assets",
                    parent="settings",
                    var_type="bool",
                    default=self.general["show_missing_assets"],
                    do_print=False,
                    save=False,
                )
                params["save_report"] = check_for_attribute(
                    lib,
                    "save_report",
                    parent="settings",
                    var_type="bool",
                    default=self.general["save_report"],
                    do_print=False,
                    save=False,
                )
                params["missing_only_released"] = check_for_attribute(
                    lib,
                    "missing_only_released",
                    parent="settings",
                    var_type="bool",
                    default=self.general["missing_only_released"],
                    do_print=False,
                    save=False,
                )
                params["only_filter_missing"] = check_for_attribute(
                    lib,
                    "only_filter_missing",
                    parent="settings",
                    var_type="bool",
                    default=self.general["only_filter_missing"],
                    do_print=False,
                    save=False,
                )
                params["create_asset_folders"] = check_for_attribute(
                    lib,
                    "create_asset_folders",
                    parent="settings",
                    var_type="bool",
                    default=self.general["create_asset_folders"],
                    do_print=False,
                    save=False,
                )
                params["dimensional_asset_rename"] = check_for_attribute(
                    lib,
                    "dimensional_asset_rename",
                    parent="settings",
                    var_type="bool",
                    default=self.general["dimensional_asset_rename"],
                    do_print=False,
                    save=False,
                )
                params["prioritize_assets"] = check_for_attribute(
                    lib,
                    "prioritize_assets",
                    parent="settings",
                    var_type="bool",
                    default=self.general["prioritize_assets"],
                    do_print=False,
                    save=False,
                )
                params["download_url_assets"] = check_for_attribute(
                    lib,
                    "download_url_assets",
                    parent="settings",
                    var_type="bool",
                    default=self.general["download_url_assets"],
                    do_print=False,
                    save=False,
                )
                params["show_missing_season_assets"] = check_for_attribute(
                    lib,
                    "show_missing_season_assets",
                    parent="settings",
                    var_type="bool",
                    default=self.general["show_missing_season_assets"],
                    do_print=False,
                    save=False,
                )
                params["show_missing_episode_assets"] = check_for_attribute(
                    lib,
                    "show_missing_episode_assets",
                    parent="settings",
                    var_type="bool",
                    default=self.general["show_missing_episode_assets"],
                    do_print=False,
                    save=False,
                )
                params["show_asset_not_needed"] = check_for_attribute(
                    lib,
                    "show_asset_not_needed",
                    parent="settings",
                    var_type="bool",
                    default=self.general["show_asset_not_needed"],
                    do_print=False,
                    save=False,
                )
                params["allow_smart_fallback"] = check_for_attribute(lib, "allow_smart_fallback", parent="settings", var_type="bool", default=self.general["allow_smart_fallback"], do_print=False, save=False)
                params["minimum_items"] = check_for_attribute(
                    lib,
                    "minimum_items",
                    parent="settings",
                    var_type="int",
                    default=self.general["minimum_items"],
                    do_print=False,
                    save=False,
                )
                params["item_refresh_delay"] = check_for_attribute(
                    lib,
                    "item_refresh_delay",
                    parent="settings",
                    var_type="int",
                    default=self.general["item_refresh_delay"],
                    do_print=False,
                    save=False,
                )
                params["delete_below_minimum"] = check_for_attribute(
                    lib,
                    "delete_below_minimum",
                    parent="settings",
                    var_type="bool",
                    default=self.general["delete_below_minimum"],
                    do_print=False,
                    save=False,
                )
                params["delete_not_scheduled"] = check_for_attribute(
                    lib,
                    "delete_not_scheduled",
                    parent="settings",
                    var_type="bool",
                    default=self.general["delete_not_scheduled"],
                    do_print=False,
                    save=False,
                )
                params["auto_sort_hubs"] = check_for_attribute(
                    lib,
                    "auto_sort_hubs",
                    parent="settings",
                    test_list=hub_sort_options,
                    default=self.general["auto_sort_hubs"],
                    default_is_none=True,
                    do_print=False,
                    save=False,
                )
                params["ignore_ids"] = check_for_attribute(
                    lib,
                    "ignore_ids",
                    parent="settings",
                    var_type="int_list",
                    default_is_none=True,
                    do_print=False,
                    save=False,
                )
                params["ignore_ids"].extend([i for i in self.general["ignore_ids"] if i not in params["ignore_ids"]])
                params["ignore_imdb_ids"] = check_for_attribute(
                    lib,
                    "ignore_imdb_ids",
                    parent="settings",
                    var_type="lower_list",
                    default_is_none=True,
                    do_print=False,
                    save=False,
                )
                params["ignore_imdb_ids"].extend([i for i in self.general["ignore_imdb_ids"] if i not in params["ignore_imdb_ids"]])
                params["overlay_artwork_filetype"] = check_for_attribute(
                    lib,
                    "overlay_artwork_filetype",
                    parent="settings",
                    test_list=filetype_list,
                    translations={"webp": "webp_lossy"},
                    default=self.general["overlay_artwork_filetype"],
                    do_print=False,
                    save=False,
                )
                params["overlay_artwork_quality"] = check_for_attribute(
                    lib,
                    "overlay_artwork_quality",
                    parent="settings",
                    var_type="int",
                    default=self.general["overlay_artwork_quality"],
                    default_is_none=True,
                    int_min=1,
                    int_max=100,
                    do_print=False,
                    save=False,
                )
                params["changes_webhooks"] = check_for_attribute(
                    lib,
                    "changes",
                    parent="webhooks",
                    var_type="list",
                    default=self.webhooks["changes"],
                    do_print=False,
                    save=False,
                    default_is_none=True,
                )
                params["report_path"] = None
                if lib and "report_path" in lib and lib["report_path"]:
                    if os.path.exists(os.path.dirname(os.path.abspath(lib["report_path"]))):
                        params["report_path"] = lib["report_path"]
                    else:
                        logger.error(f"Config Error: Folder {os.path.dirname(os.path.abspath(lib['report_path']))} does not exist")
                if lib and "operations" in lib and lib["operations"]:
                    final_operations = {}
                    logger.separator("Operation Configuration", space=False, border=False)
                    config_ops = util.parse("Config", "operations", lib["operations"], datatype="listdict")
                    expanded_config_ops = []
                    for config_op in config_ops:
                        if "mass_metadata_update" in config_op:
                            try:
                                expanded_config_ops.extend(expand_mass_metadata_operation(config_op, config_op["mass_metadata_update"]))
                            except Failed as e:
                                logger.error(e)
                        else:
                            expanded_config_ops.append(config_op)
                    config_ops = expanded_config_ops
                    op_size = len(config_ops)
                    for i, config_op in enumerate(config_ops, 1):
                        logger.info("")
                        logger.info(f"Operation {i}/{op_size}")
                        for k, v in config_op.items():
                            logger.info(f"    {k}: {v}")
                        if "schedule" in config_op and not self.ignore_schedules:
                            if not config_op["schedule"]:
                                logger.error("Config Error: schedule attribute is blank")
                            else:
                                try:
                                    util.schedule_check("schedule", config_op["schedule"], current_time, self.run_hour)
                                except NotScheduled:
                                    logger.info(f"Skipping Operation Not Scheduled for {config_op['schedule']}")
                                    continue
                        if "delete_collections" not in config_op and ("delete_unmanaged_collections" in config_op or "delete_collections_with_less" in config_op):
                            config_op["delete_collections"] = {}
                            if "delete_unmanaged_collections" in config_op:
                                config_op["delete_collections"]["unmanaged"] = check_for_attribute(
                                    config_op,
                                    "delete_unmanaged_collections",
                                    var_type="bool",
                                    default=False,
                                    save=False,
                                )
                            if "delete_collections_with_less" in config_op:
                                config_op["delete_collections"]["less"] = check_for_attribute(
                                    config_op,
                                    "delete_collections_with_less",
                                    var_type="int",
                                    default_is_none=True,
                                    save=False,
                                )
                        section_final = {}
                        for op, data_type in library_operations.items():
                            if op not in config_op:
                                continue
                            if op == "mass_imdb_parental_labels":
                                section_final[op] = check_for_attribute(config_op, op, test_list=data_type, default_is_none=True, save=False)
                            elif isinstance(data_type, dict):
                                try:
                                    if not config_op[op] and not (op.endswith("rating_update") and isinstance(config_op[op], (int, float)) and not isinstance(config_op[op], bool) and config_op[op] == 0):
                                        raise Failed("is blank")
                                    input_list = config_op[op] if isinstance(config_op[op], list) else [config_op[op]]
                                    final_list = []
                                    for list_attr in input_list:
                                        if not list_attr and not (op.endswith("rating_update") and isinstance(list_attr, (int, float)) and not isinstance(list_attr, bool) and list_attr == 0):
                                            raise Failed("has a blank value")
                                        if op.endswith("rating_update") and isinstance(list_attr, bool):
                                            raise Failed("requires a rating source or number, not a boolean")
                                        if str(list_attr).lower() in data_type:
                                            final_list.append(str(list_attr).lower())
                                        elif op in [
                                            "mass_content_rating_update",
                                            "mass_studio_update",
                                            "mass_original_title_update",
                                        ]:
                                            final_list.append(str(list_attr))
                                        elif op == "mass_genre_update":
                                            final_list.append(list_attr if isinstance(list_attr, list) else [list_attr])
                                        elif op in ["mass_originally_available_update", "mass_added_at_update"]:
                                            final_list.append(util.validate_date(list_attr))
                                        elif op.endswith("rating_update"):
                                            if str(list_attr).lower() in util.RETIRED_TRAKT_RATING_VALUES:
                                                raise Failed(util.TRAKT_REMOVAL_MESSAGE)
                                            rating = util.check_int(list_attr, datatype="float", minimum=0, maximum=10, throw=True)
                                            if rating is None:
                                                raise Failed("requires a finite rating between 0 and 10")
                                            final_list.append(rating)
                                        else:
                                            raise Failed(f"has an invalid value: {list_attr}")
                                    section_final[op] = final_list
                                except Failed as e:
                                    logger.error(f"Config Error: {op} {e}")
                            elif op == "mass_collection_mode":
                                section_final[op] = util.check_collection_mode(config_op[op])
                            elif op == "unused_assets_report":
                                report_input = {} if config_op[op] is True else config_op[op]
                                if report_input is False or report_input is None:
                                    continue
                                if not isinstance(report_input, dict):
                                    logger.error("Config Error: unused_assets_report must be true or a dictionary with a path attribute")
                                    continue
                                report_path = report_input.get("path") or os.path.join(default_dir, f"{str(library_name)}_Unused_Assets.yml")
                                report_folder = os.path.dirname(os.path.abspath(report_path))
                                if not os.path.isdir(report_folder):
                                    logger.error(f"Config Error: unused_assets_report folder {report_folder} does not exist")
                                    continue
                                section_final[op] = {"path": report_path}
                            elif data_type == "dict":
                                input_dict = config_op[op]
                                if (
                                    op
                                    in [
                                        "mass_poster_update",
                                        "mass_background_update",
                                        "mass_collection_content_rating_update",
                                    ]
                                    and input_dict
                                    and not isinstance(input_dict, dict)
                                ):
                                    input_dict = {"source": input_dict}

                                if not input_dict or not isinstance(input_dict, dict):
                                    raise Failed(f"Config Error: {op} must be a dictionary")
                                elif op in ["mass_poster_update", "mass_background_update"]:
                                    source_options = mass_poster_options if op in ("mass_poster_update", "mass_background_update") else mass_image_options
                                    _language = check_for_attribute(input_dict, "language", default_is_none=True, save=False)
                                    if _language is not None:
                                        _language = str(_language).lower()
                                        if self.TMDb and _language not in self.TMDb.TMDb._iso_639_1:
                                            raise Failed(f"Config Error: {op} language {_language} is not a valid ISO 639-1 language code")
                                    if isinstance(input_dict.get("source"), list):
                                        sources = check_for_attribute(input_dict, "source", test_list=source_options, var_type="lower_list", default_is_none=True, save=False)
                                        source = sources[0] if sources else None
                                    else:
                                        source = check_for_attribute(
                                            input_dict,
                                            "source",
                                            test_list=source_options,
                                            default_is_none=True,
                                            save=False,
                                        )
                                        sources = [source] if source else []
                                    if op in ("mass_poster_update", "mass_background_update") and "ytmusic" in sources and not self.YouTubeMusic:
                                        raise Failed("Config Error: mass_poster_update source ytmusic requires a working YouTube Music connection")
                                    section_final[op] = {
                                        "source": source,
                                        "sources": sources,
                                        "language": _language,
                                        "seasons": check_for_attribute(input_dict, "seasons", var_type="bool", default=True, save=False),
                                        "episodes": check_for_attribute(input_dict, "episodes", var_type="bool", default=True, save=False),
                                        "ignore_locked": check_for_attribute(input_dict, "ignore_locked", var_type="bool", default=False, save=False),
                                        "ignore_overlays": check_for_attribute(input_dict, "ignore_overlays", var_type="bool", default=False, save=False),
                                    }
                                elif op == "mass_image_update":
                                    poster_update = parse_mass_image_operation(input_dict, "poster", allow_tmdb=True, allow_tvdb=True, allow_show_levels=True, allow_ytmusic=True)
                                    background_update = parse_mass_image_operation(input_dict, "background", allow_tmdb=True, allow_tvdb=True, allow_show_levels=True, allow_ytmusic=True)
                                    logo_update = parse_mass_image_operation(input_dict, "logo", allow_tmdb=True, allow_tvdb=True)
                                    square_art_update = parse_mass_image_operation(input_dict, "square_art", allow_tmdb=False, allow_tvdb=True)
                                    if "squart_art" in input_dict and "square_art" not in input_dict:
                                        square_art_update = parse_mass_image_operation(input_dict, "squart_art", allow_tmdb=False, allow_tvdb=True)
                                    if poster_update:
                                        section_final["mass_poster_update"] = poster_update
                                    if background_update:
                                        section_final["mass_background_update"] = background_update
                                    if logo_update:
                                        section_final["mass_logo_update"] = logo_update
                                    if square_art_update:
                                        section_final["mass_square_art_update"] = square_art_update
                                elif op == "metadata_backup":
                                    default_path = os.path.join(default_dir, f"{str(library_name)}_Metadata_Backup.yml")
                                    if "path" not in input_dict:
                                        logger.warning(f"Config Warning: path attribute not found. Using the default value: {default_path}")
                                    elif "path" in input_dict and not input_dict["path"]:
                                        logger.warning(f"Config Warning: path attribute not found. Using the default value: {default_path}")
                                    else:
                                        default_path = input_dict["path"]
                                    section_final[op] = {
                                        "path": default_path,
                                        "exclude": check_for_attribute(
                                            input_dict,
                                            "exclude",
                                            var_type="lower_list",
                                            default_is_none=True,
                                            save=False,
                                        ),
                                        "sync_tags": check_for_attribute(input_dict, "sync_tags", var_type="bool", default=False, save=False),
                                        "add_blank_entries": check_for_attribute(input_dict, "add_blank_entries", var_type="bool", default=True, save=False),
                                    }
                                elif "mapper" in op:
                                    section_final[op] = {}
                                    for old_value, new_value in input_dict.items():
                                        if not old_value:
                                            logger.warning("Config Warning: The key cannot be empty")
                                        elif new_value and str(old_value) == str(new_value):
                                            logger.warning(f"Config Warning: {op} value '{new_value}' ignored as it cannot be mapped to itself")
                                        else:
                                            section_final[op][str(old_value)] = str(new_value) if new_value else None  # noqa
                                elif op == "delete_collections":
                                    section_final[op] = {
                                        "managed": check_for_attribute(input_dict, "managed", var_type="bool", default_is_none=True, save=False),
                                        "configured": check_for_attribute(input_dict, "configured", var_type="bool", default_is_none=True, save=False),
                                        "less": (
                                            "all"
                                            if str(input_dict.get("less", "")).lower() == "all"
                                            else check_for_attribute(
                                                input_dict,
                                                "less",
                                                var_type="int",
                                                default_is_none=True,
                                                save=False,
                                                int_min=1,
                                            )
                                        ),
                                        "ignore_empty_smart_collections": check_for_attribute(
                                            input_dict,
                                            "ignore_empty_smart_collections",
                                            var_type="bool",
                                            default=True,
                                            save=False,
                                        ),
                                    }
                                elif op == "mass_collection_content_rating_update":
                                    section_final[op] = {
                                        "source": check_for_attribute(
                                            input_dict,
                                            "source",
                                            test_list=mass_collection_content_options,
                                            default_is_none=True,
                                            save=False,
                                        ),
                                        "ranking": check_for_attribute(
                                            input_dict,
                                            "ranking",
                                            var_type="list",
                                            default=content_rating_default,
                                            save=False,
                                        ),
                                    }
                            elif data_type == "remove_tags":
                                try:
                                    section_final[op] = parse_remove_tags(op, config_op[op])
                                except Failed as e:
                                    logger.error(e)
                                    section_final[op] = []
                            else:
                                section_final[op] = check_for_attribute(config_op, op, var_type=data_type, default=False, save=False)

                        for k, v in section_final.items():
                            if k not in final_operations:
                                final_operations[k] = v
                            else:
                                logger.warning(f"Config Warning: Operation {k} already scheduled")
                    for k, v in final_operations.items():
                        params[k] = v

                for mass_key in operations.meta_operations:
                    if not params[mass_key]:
                        continue
                    sources = params[mass_key]["source"] if isinstance(params[mass_key], dict) else params[mass_key]
                    if not isinstance(sources, list):
                        sources = [sources]
                    try:
                        for source in sources:
                            if source and source == "omdb" and self.OMDb is None:
                                raise Failed(f"{source} without a successful OMDb Connection")
                            if source and str(source).startswith("mdb") and not self.MDBList.has_key:
                                raise Failed(f"{source} without a successful MDBList Connection")
                            if source and str(source).startswith("anidb") and not self.AniDB.is_authorized:
                                raise Failed(f"{source} without a successful AniDB Connection")
                            if source and str(source).startswith("mal") and self.MyAnimeList is None:
                                raise Failed(f"{source} without a successful MyAnimeList Connection")
                    except Failed as e:
                        logger.error(f"Config Error: {mass_key} cannot use {e}")
                        params[mass_key] = None

                lib_vars = {}
                if lib and "template_variables" in lib and lib["template_variables"] and isinstance(lib["template_variables"], dict):
                    lib_vars = lib["template_variables"]

                params["collection_files"] = []
                params["configured_collection_files"] = []
                try:
                    if lib and "collection_files" in lib:
                        logger.info("")
                        logger.info("Reading in Collection Files")
                        if not lib["collection_files"]:
                            raise Failed("Config Error: collection_files attribute is blank")
                        files, had_scheduled = util.load_files(
                            lib["collection_files"],
                            "collection_files",
                            schedule=(current_time, self.run_hour, self.ignore_schedules),
                            lib_vars=lib_vars,
                        )
                        configured_files = files
                        if had_scheduled:
                            configured_files, _ = util.load_files(
                                lib["collection_files"],
                                "collection_files",
                                lib_vars=lib_vars,
                            )
                        params["configured_collection_files"] = configured_files
                        if files:
                            params["collection_files"] = files
                        elif not had_scheduled:
                            raise Failed("Config Error: No Paths Found for collection_files")
                except Failed as e:
                    logger.error(e)

                params["metadata_files"] = []
                try:
                    if lib and "metadata_files" in lib:
                        logger.info("")
                        logger.info("Reading in Metadata Files")
                        if not lib["metadata_files"]:
                            raise Failed("Config Error: metadata_files attribute is blank")
                        files, had_scheduled = util.load_files(
                            lib["metadata_files"],
                            "metadata_files",
                            schedule=(current_time, self.run_hour, self.ignore_schedules),
                            lib_vars=lib_vars,
                        )
                        if files:
                            params["metadata_files"] = files
                        elif not had_scheduled:
                            raise Failed("Config Error: No Paths Found for metadata_files")
                except Failed as e:
                    logger.error(e)
                params["default_dir"] = default_dir

                params["skip_library"] = False
                params["schedule_mode"] = self.runtime_mode or "full"
                if lib and "schedule" in lib and not self.requested_libraries and not self.requested_servers and not self.ignore_schedules and not self.runtime_mode:
                    if not lib["schedule"]:
                        logger.error("Config Error: schedule attribute is blank")
                    else:
                        logger.debug(f"Value: {lib['schedule']}")
                        schedule_entries = util.get_list(lib["schedule"], split=False)
                        if any(isinstance(entry, dict) for entry in schedule_entries):
                            schedule_modes = []
                            for entry in schedule_entries:
                                if not isinstance(entry, dict) or set(entry) != {"schedule", "mode"}:
                                    logger.error("Config Error: each library schedule mode must contain schedule and mode attributes")
                                    continue
                                schedule = entry["schedule"]
                                mode = entry["mode"]
                                if not isinstance(schedule, str):
                                    logger.error("Config Error: library schedule mode schedule must be a string")
                                    continue
                                if not isinstance(mode, str):
                                    logger.error(f"Config Error: schedule mode for {schedule} must be a string")
                                    continue
                                schedule_modes.append((schedule, mode.lower()))
                            if not schedule_modes:
                                params["skip_library"] = True
                            else:
                                for schedule, mode in schedule_modes:
                                    try:
                                        util.schedule_check("schedule", schedule, current_time, self.run_hour)
                                        params["schedule_mode"] = mode
                                        break
                                    except NotScheduled:
                                        continue
                                else:
                                    params["skip_library"] = True
                        else:
                            try:
                                util.schedule_check("schedule", lib["schedule"], current_time, self.run_hour)
                            except NotScheduled:
                                params["skip_library"] = True

                old_reset = None
                old_schedule = None
                params["overlay_files"] = []
                params["remove_overlays"] = False
                params["reapply_overlays"] = False
                params["reset_overlays"] = None
                params["replace_overlaid_posters"] = None
                if lib and "overlay_files" in lib:
                    try:
                        logger.info("")
                        logger.info("Reading in Overlay Files")
                        if not lib["overlay_files"]:
                            raise Failed("Config Error: overlay_files attribute is blank")
                        files, _ = util.load_files(lib["overlay_files"], "overlay_files", lib_vars=lib_vars)
                        for file in util.get_list(lib["overlay_files"], split=False):
                            if isinstance(file, dict):
                                if ("remove_overlays" in file and file["remove_overlays"] is True) or ("remove_overlay" in file and file["remove_overlay"] is True) or ("revert_overlays" in file and file["revert_overlays"] is True):
                                    logger.warning("Config Warning: remove_overlays under overlay_files is deprecated it now goes directly under the library attribute.")
                                    params["remove_overlays"] = True
                                if ("reapply_overlays" in file and file["reapply_overlays"] is True) or ("reapply_overlay" in file and file["reapply_overlay"] is True):
                                    logger.warning("Config Warning: reapply_overlays under overlay_files is deprecated it now goes directly under the library attribute.")
                                    params["reapply_overlays"] = True
                                if "reset_overlays" in file or "reset_overlay" in file:
                                    attr = f"reset_overlay{'s' if 'reset_overlays' in file else ''}"
                                    logger.warning("Config Warning: reset_overlays under overlay_files is deprecated it now goes directly under the library attribute.")
                                    old_reset = file[attr]
                                if "schedule" in file and file["schedule"]:
                                    logger.warning("Config Warning: schedule under overlay_files is deprecated it now goes directly under the library attribute as schedule_overlays.")
                                    old_schedule = file["schedule"]
                        params["overlay_files"] = files
                    except Failed as e:
                        logger.error(e)

                if lib:
                    if ("remove_overlays" in lib and lib["remove_overlays"] is True) or ("remove_overlay" in lib and lib["remove_overlay"] is True) or ("revert_overlays" in lib and lib["revert_overlays"] is True):
                        params["remove_overlays"] = True
                    if ("reapply_overlays" in lib and lib["reapply_overlays"] is True) or ("reapply_overlay" in lib and lib["reapply_overlay"] is True):
                        params["reapply_overlays"] = True
                    if "reset_overlays" in lib or "reset_overlay" in lib:
                        attr = f"reset_overlay{'s' if 'reset_overlays' in lib else ''}"
                        old_reset = lib[attr]
                    for attribute, value in (("reset_overlays", old_reset), ("replace_overlaid_posters", lib.get("replace_overlaid_posters"))):
                        if value is not None:
                            params[attribute] = overlay_poster_sources(attribute, value)
                    if "schedule_overlays" in lib or "schedule_overlay" in lib:
                        attr = f"schedule_overlay{'s' if 'schedule_overlays' in lib else ''}"
                        old_schedule = lib[attr]
                    if old_schedule is not None:
                        logger.debug(f"Value: {old_schedule}")
                        err = None
                        try:
                            util.schedule_check("schedule_overlays", old_schedule, current_time, self.run_hour)
                        except NotScheduledRange as e:
                            err = e
                        except NotScheduled as e:
                            if not self.ignore_schedules:
                                err = e
                        if err:
                            logger.info("")
                            logger.info(f"Overlay Schedule:{err}\n\nOverlays not scheduled to run")
                            params["overlay_files"] = []
                            params["remove_overlays"] = False

                if lib and "overlay_files" in lib and not params["overlay_files"] and params["remove_overlays"] is False and params["reset_overlays"] is False:
                    logger.error("Config Error: No Paths Found for overlay_files")

                params["image_files"] = []
                try:
                    if lib and "image_files" in lib:
                        if not lib["image_files"]:
                            raise Failed("Config Error: image_files attribute is blank")
                        files, _ = util.load_files(lib["image_files"], "image_files")
                        if not files:
                            raise Failed("Config Error: No Paths Found for image_files")
                        params["image_files"] = files
                except Failed as e:
                    logger.error(e)

                try:
                    logger.info("")
                    server_name = str(lib["server"]) if lib and lib.get("server") else None
                    named_server = None
                    if server_name:
                        if server_name not in self.media_servers:
                            raise Failed(f"Config Error: Library {display_name} server '{server_name}' is not defined in media_servers")
                        named_server = self.media_servers[server_name]
                    configure_rating_updates(params, named_server.type_name if named_server else "plex", logger)
                    configure_metadata_operations(params, named_server.type_name if named_server else "plex", logger)
                    if isinstance(named_server, SiloMediaServer):
                        logger.separator("Silo Configuration", space=False, border=False)
                        params["server"] = named_server
                        library = Silo(self, params)
                    elif isinstance(named_server, (JellyfinMediaServer, EmbyMediaServer)):
                        logger.separator(f"{named_server.type_label} Configuration", space=False, border=False)
                        params["server"] = named_server
                        library = Emby(self, params) if isinstance(named_server, EmbyMediaServer) else Jellyfin(self, params)
                    else:
                        logger.separator("Plex Configuration", space=False, border=False)
                        plex_defaults = dict(self.general["plex"])
                        if isinstance(named_server, PlexMediaServer):
                            for attr in ("url", "token", "timeout", "verify_ssl", "db_cache", "clean_bundles", "empty_trash", "optimize"):
                                value = getattr(named_server, attr, None)
                                if value is not None:
                                    plex_defaults[attr] = value
                        params["plex"] = {
                            "url": check_for_attribute(
                                lib,
                                "url",
                                parent="plex",
                                var_type="url",
                                default=plex_defaults["url"],
                                req_default=True,
                                save=False,
                            ),
                            "token": check_for_attribute(
                                lib,
                                "token",
                                parent="plex",
                                default=plex_defaults["token"],
                                req_default=True,
                                save=False,
                            ),
                            "timeout": check_for_attribute(
                                lib,
                                "timeout",
                                parent="plex",
                                var_type="int",
                                default=plex_defaults["timeout"],
                                save=False,
                            ),
                            "verify_ssl": check_for_attribute(
                                lib,
                                "verify_ssl",
                                parent="plex",
                                var_type="bool",
                                default=plex_defaults["verify_ssl"],
                                default_is_none=True,
                                save=False,
                            ),
                            "db_cache": check_for_attribute(
                                lib,
                                "db_cache",
                                parent="plex",
                                var_type="int",
                                default=plex_defaults["db_cache"],
                                default_is_none=True,
                                save=False,
                            ),
                        }
                        for attr in ["clean_bundles", "empty_trash", "optimize"]:
                            try:
                                params["plex"][attr] = check_for_attribute(lib, attr, parent="plex", var_type="bool", save=False, throw=True)
                            except Failed:
                                # A library's own plex block wins, then its media_servers entry, then the global plex block.
                                test_attr = lib["plex"][attr] if "plex" in lib and attr in lib["plex"] and lib["plex"][attr] else plex_defaults[attr]
                                if test_attr is not True and test_attr is not False:
                                    params["plex"][attr] = False
                                    try:
                                        util.schedule_check(attr, test_attr, current_time, self.run_hour)
                                        params["plex"][attr] = True
                                    except NotScheduled:
                                        logger.info(f"Skipping Operation Not Scheduled for {test_attr}")
                                else:
                                    params["plex"][attr] = test_attr

                        if params["plex"]["url"].lower() == "env":
                            params["plex"]["url"] = self.env_plex_url
                        if params["plex"]["token"].lower() == "env":
                            params["plex"]["token"] = self.env_plex_token
                        if isinstance(named_server, PlexMediaServer):
                            for attr in ("url", "token", "timeout", "verify_ssl", "db_cache"):
                                value = getattr(named_server, attr)
                                if value is not None:
                                    params["plex"][attr] = value
                            params["server"] = named_server
                        else:
                            params["server"] = PlexMediaServer.from_config(params["plex"])
                        library = Plex(self, params)
                    library.Seerr = self.Seerr
                    if lib and "seerr" in lib:
                        try:
                            seerr_params = {
                                "url": check_for_attribute(
                                    lib,
                                    "url",
                                    parent="seerr",
                                    var_type="url",
                                    default=self.seerr_config["url"] if self.seerr_config else None,
                                    req_default=True,
                                    save=False,
                                ),
                                "apikey": check_for_attribute(
                                    lib,
                                    "apikey",
                                    parent="seerr",
                                    default=self.seerr_config["apikey"] if self.seerr_config else None,
                                    req_default=True,
                                    save=False,
                                ),
                            }
                            library.Seerr = self.Seerr if self.seerr_config == seerr_params else Seerr(self.Requests, seerr_params)
                            logger.info(f"{display_name} library's Seerr Configuration Successful")
                        except Failed as e:
                            library.Seerr = None
                            logger.error(e)
                            logger.info(f"{display_name} library's Seerr Configuration Failed")
                    global_items, global_collections = util.resolve_asset_directories(self.general["asset_directory"], library.type)
                    library.asset_directory, library.collection_asset_directory = util.resolve_asset_directories(configured_assets, library.type, global_items, global_collections)
                    if isinstance(self.general["asset_directory"], dict) or isinstance(configured_assets, dict):
                        for directory in library.asset_directory:
                            logger.info(f"Using Asset Directory: {directory}")
                        for directory in library.collection_asset_directory:
                            logger.info(f"Using Collection Asset Directory: {directory}")
                    logger.info("")
                    logger.info(f"{display_name} Library Connection Successful")
                    logger.info("")
                    logger.separator("Scanning Files", space=False, border=False)
                    library.scan_files(self.operations_only, self.overlays_only, self.collection_only, self.metadata_only)
                    if not library.collection_files and not library.metadata_files and not library.overlay_files and not library.library_operation and not library.images_files and not self.playlist_files:
                        raise Failed("Config Error: No valid collection file, metadata file, overlay file, image file, playlist file, or library operations found")
                except Failed as e:
                    logger.stacktrace()
                    logger.error(e)
                    logger.info("")
                    logger.info(f"{display_name} Library Connection Failed")
                    self.failed_libraries.append(display_name)
                    continue

                if self.general["radarr"]["url"] or (lib and "radarr" in lib):
                    logger.info("")
                    logger.separator("Radarr Configuration", space=False, border=False)
                    logger.info("")
                    logger.info(f"Connecting to {display_name} library's Radarr...")
                    logger.info("")
                    try:
                        library.Radarr = Radarr(
                            self.Requests,
                            self.Cache,
                            library,
                            {
                                "url": check_for_attribute(
                                    lib,
                                    "url",
                                    parent="radarr",
                                    var_type="url",
                                    default=self.general["radarr"]["url"],
                                    req_default=True,
                                    save=False,
                                ),
                                "token": check_for_attribute(
                                    lib,
                                    "token",
                                    parent="radarr",
                                    default=self.general["radarr"]["token"],
                                    req_default=True,
                                    save=False,
                                ),
                                "add_missing": check_for_attribute(
                                    lib,
                                    "add_missing",
                                    parent="radarr",
                                    var_type="bool",
                                    default=self.general["radarr"]["add_missing"],
                                    save=False,
                                ),
                                "add_existing": check_for_attribute(
                                    lib,
                                    "add_existing",
                                    parent="radarr",
                                    var_type="bool",
                                    default=self.general["radarr"]["add_existing"],
                                    save=False,
                                ),
                                "upgrade_existing": check_for_attribute(
                                    lib,
                                    "upgrade_existing",
                                    parent="radarr",
                                    var_type="bool",
                                    default=self.general["radarr"]["upgrade_existing"],
                                    save=False,
                                ),
                                "monitor_existing": check_for_attribute(
                                    lib,
                                    "monitor_existing",
                                    parent="radarr",
                                    var_type="bool",
                                    default=self.general["radarr"]["monitor_existing"],
                                    save=False,
                                ),
                                "ignore_cache": check_for_attribute(
                                    lib,
                                    "ignore_cache",
                                    parent="radarr",
                                    var_type="bool",
                                    default=self.general["radarr"]["ignore_cache"],
                                    save=False,
                                ),
                                "root_folder_path": check_for_attribute(
                                    lib,
                                    "root_folder_path",
                                    parent="radarr",
                                    default=self.general["radarr"]["root_folder_path"],
                                    req_default=True,
                                    save=False,
                                ),
                                "monitor": check_for_attribute(
                                    lib,
                                    "monitor",
                                    parent="radarr",
                                    var_type="bool",
                                    default=self.general["radarr"]["monitor"],
                                    save=False,
                                ),
                                "availability": check_for_attribute(
                                    lib,
                                    "availability",
                                    parent="radarr",
                                    test_list=radarr.availability_descriptions,
                                    default=self.general["radarr"]["availability"],
                                    save=False,
                                ),
                                "quality_profile": check_for_attribute(
                                    lib,
                                    "quality_profile",
                                    parent="radarr",
                                    default=self.general["radarr"]["quality_profile"],
                                    req_default=True,
                                    save=False,
                                ),
                                "tag": check_for_attribute(
                                    lib,
                                    "tag",
                                    parent="radarr",
                                    var_type="lower_list",
                                    default=self.general["radarr"]["tag"],
                                    default_is_none=True,
                                    save=False,
                                ),
                                "search": check_for_attribute(
                                    lib,
                                    "search",
                                    parent="radarr",
                                    var_type="bool",
                                    default=self.general["radarr"]["search"],
                                    save=False,
                                ),
                                "radarr_path": check_for_attribute(
                                    lib,
                                    "radarr_path",
                                    parent="radarr",
                                    default=self.general["radarr"]["radarr_path"],
                                    default_is_none=True,
                                    save=False,
                                ),
                                "plex_path": check_for_attribute(
                                    lib,
                                    "plex_path",
                                    parent="radarr",
                                    default=self.general["radarr"]["plex_path"],
                                    default_is_none=True,
                                    save=False,
                                ),
                            },
                        )
                    except Failed as e:
                        logger.stacktrace()
                        logger.error(e)
                        logger.info("")
                    logger.info(f"{display_name} library's Radarr Connection {'Failed' if library.Radarr is None else 'Successful'}")

                if self.general["sonarr"]["url"] or (lib and "sonarr" in lib):
                    logger.info("")
                    logger.separator("Sonarr Configuration", space=False, border=False)
                    logger.info("")
                    logger.info(f"Connecting to {display_name} library's Sonarr...")
                    logger.info("")
                    try:
                        library.Sonarr = Sonarr(
                            self.Requests,
                            self.Cache,
                            library,
                            {
                                "url": check_for_attribute(
                                    lib,
                                    "url",
                                    parent="sonarr",
                                    var_type="url",
                                    default=self.general["sonarr"]["url"],
                                    req_default=True,
                                    save=False,
                                ),
                                "token": check_for_attribute(
                                    lib,
                                    "token",
                                    parent="sonarr",
                                    default=self.general["sonarr"]["token"],
                                    req_default=True,
                                    save=False,
                                ),
                                "add_missing": check_for_attribute(
                                    lib,
                                    "add_missing",
                                    parent="sonarr",
                                    var_type="bool",
                                    default=self.general["sonarr"]["add_missing"],
                                    save=False,
                                ),
                                "add_existing": check_for_attribute(
                                    lib,
                                    "add_existing",
                                    parent="sonarr",
                                    var_type="bool",
                                    default=self.general["sonarr"]["add_existing"],
                                    save=False,
                                ),
                                "upgrade_existing": check_for_attribute(
                                    lib,
                                    "upgrade_existing",
                                    parent="sonarr",
                                    var_type="bool",
                                    default=self.general["sonarr"]["upgrade_existing"],
                                    save=False,
                                ),
                                "monitor_existing": check_for_attribute(
                                    lib,
                                    "monitor_existing",
                                    parent="sonarr",
                                    var_type="bool",
                                    default=self.general["sonarr"]["monitor_existing"],
                                    save=False,
                                ),
                                "ignore_cache": check_for_attribute(
                                    lib,
                                    "ignore_cache",
                                    parent="sonarr",
                                    var_type="bool",
                                    default=self.general["sonarr"]["ignore_cache"],
                                    save=False,
                                ),
                                "root_folder_path": check_for_attribute(
                                    lib,
                                    "root_folder_path",
                                    parent="sonarr",
                                    default=self.general["sonarr"]["root_folder_path"],
                                    req_default=True,
                                    save=False,
                                ),
                                "monitor": check_for_attribute(
                                    lib,
                                    "monitor",
                                    parent="sonarr",
                                    test_list=sonarr.monitor_descriptions,
                                    default=self.general["sonarr"]["monitor"],
                                    save=False,
                                ),
                                "quality_profile": check_for_attribute(
                                    lib,
                                    "quality_profile",
                                    parent="sonarr",
                                    default=self.general["sonarr"]["quality_profile"],
                                    req_default=True,
                                    save=False,
                                ),
                                "language_profile": (
                                    check_for_attribute(
                                        lib,
                                        "language_profile",
                                        parent="sonarr",
                                        default=self.general["sonarr"]["language_profile"],
                                        save=False,
                                    )
                                    if self.general["sonarr"]["language_profile"]
                                    else check_for_attribute(lib, "language_profile", parent="sonarr", default_is_none=True, save=False)
                                ),
                                "series_type": check_for_attribute(
                                    lib,
                                    "series_type",
                                    parent="sonarr",
                                    test_list=sonarr.series_type_descriptions,
                                    default=self.general["sonarr"]["series_type"],
                                    save=False,
                                ),
                                "season_folder": check_for_attribute(
                                    lib,
                                    "season_folder",
                                    parent="sonarr",
                                    var_type="bool",
                                    default=self.general["sonarr"]["season_folder"],
                                    save=False,
                                ),
                                "tag": check_for_attribute(
                                    lib,
                                    "tag",
                                    parent="sonarr",
                                    var_type="lower_list",
                                    default=self.general["sonarr"]["tag"],
                                    default_is_none=True,
                                    save=False,
                                ),
                                "search": check_for_attribute(
                                    lib,
                                    "search",
                                    parent="sonarr",
                                    var_type="bool",
                                    default=self.general["sonarr"]["search"],
                                    save=False,
                                ),
                                "cutoff_search": check_for_attribute(
                                    lib,
                                    "cutoff_search",
                                    parent="sonarr",
                                    var_type="bool",
                                    default=self.general["sonarr"]["cutoff_search"],
                                    save=False,
                                ),
                                "sonarr_path": check_for_attribute(
                                    lib,
                                    "sonarr_path",
                                    parent="sonarr",
                                    default=self.general["sonarr"]["sonarr_path"],
                                    default_is_none=True,
                                    save=False,
                                ),
                                "plex_path": check_for_attribute(
                                    lib,
                                    "plex_path",
                                    parent="sonarr",
                                    default=self.general["sonarr"]["plex_path"],
                                    default_is_none=True,
                                    save=False,
                                ),
                            },
                        )
                    except Failed as e:
                        logger.stacktrace()
                        logger.error(e)
                        logger.info("")
                    logger.info(f"{display_name} library's Sonarr Connection {'Failed' if library.Sonarr is None else 'Successful'}")

                if self.general["lidarr"]["url"] or (lib and "lidarr" in lib):
                    logger.info("")
                    logger.separator("Lidarr Configuration", space=False, border=False)
                    logger.info("")
                    logger.info(f"Connecting to {display_name} library's Lidarr...")
                    logger.info("")
                    try:
                        library.Lidarr = Lidarr(
                            self.Requests,
                            self.Cache,
                            library,
                            {
                                "url": check_for_attribute(lib, "url", parent="lidarr", var_type="url", default=self.general["lidarr"]["url"], req_default=True, save=False),
                                "token": check_for_attribute(lib, "token", parent="lidarr", default=self.general["lidarr"]["token"], req_default=True, save=False),
                                "add_missing": check_for_attribute(lib, "add_missing", parent="lidarr", var_type="bool", default=self.general["lidarr"]["add_missing"], save=False),
                                "add_existing": check_for_attribute(lib, "add_existing", parent="lidarr", var_type="bool", default=self.general["lidarr"]["add_existing"], save=False),
                                "upgrade_existing": check_for_attribute(lib, "upgrade_existing", parent="lidarr", var_type="bool", default=self.general["lidarr"]["upgrade_existing"], save=False),
                                "monitor_existing": check_for_attribute(lib, "monitor_existing", parent="lidarr", var_type="bool", default=self.general["lidarr"]["monitor_existing"], save=False),
                                "ignore_cache": check_for_attribute(lib, "ignore_cache", parent="lidarr", var_type="bool", default=self.general["lidarr"]["ignore_cache"], save=False),
                                "root_folder_path": check_for_attribute(lib, "root_folder_path", parent="lidarr", default=self.general["lidarr"]["root_folder_path"], req_default=True, save=False),
                                "monitor": check_for_attribute(lib, "monitor", parent="lidarr", test_list=lidarr.monitor_descriptions, default=self.general["lidarr"]["monitor"], save=False),
                                "monitor_new_albums": check_for_attribute(lib, "monitor_new_albums", parent="lidarr", test_list=lidarr.monitor_new_albums_descriptions, default=self.general["lidarr"]["monitor_new_albums"], save=False),
                                "quality_profile": check_for_attribute(lib, "quality_profile", parent="lidarr", default=self.general["lidarr"]["quality_profile"], req_default=True, save=False),
                                "tag": check_for_attribute(lib, "tag", parent="lidarr", var_type="lower_list", default=self.general["lidarr"]["tag"], default_is_none=True, save=False),
                                "search": check_for_attribute(lib, "search", parent="lidarr", var_type="bool", default=self.general["lidarr"]["search"], save=False),
                                "lidarr_path": check_for_attribute(lib, "lidarr_path", parent="lidarr", default=self.general["lidarr"]["lidarr_path"], default_is_none=True, save=False),
                                "plex_path": check_for_attribute(lib, "plex_path", parent="lidarr", default=self.general["lidarr"]["plex_path"], default_is_none=True, save=False),
                            },
                        )
                    except Failed as e:
                        logger.stacktrace()
                        logger.error(e)
                        logger.info("")
                    logger.info(f"{display_name} library's Lidarr Connection {'Failed' if library.Lidarr is None else 'Successful'}")

                if (self.general["tautulli"]["url"] or (lib and "tautulli" in lib)) and not tautulli_supports_library(library):
                    logger.warning(f"Tautulli Warning: Skipping Tautulli for {display_name}; Tautulli only supports Plex libraries")
                elif self.general["tautulli"]["url"] or (lib and "tautulli" in lib):
                    logger.info("")
                    logger.separator("Tautulli Configuration", space=False, border=False)
                    logger.info("")
                    logger.info(f"Connecting to {display_name} library's Tautulli...")
                    logger.info("")
                    try:
                        library.Tautulli = Tautulli(
                            self.Requests,
                            library,
                            {
                                "url": check_for_attribute(
                                    lib,
                                    "url",
                                    parent="tautulli",
                                    var_type="url",
                                    default=self.general["tautulli"]["url"],
                                    req_default=True,
                                    save=False,
                                ),
                                "apikey": check_for_attribute(
                                    lib,
                                    "apikey",
                                    parent="tautulli",
                                    default=self.general["tautulli"]["apikey"],
                                    req_default=True,
                                    save=False,
                                ),
                                "server_id": check_for_attribute(
                                    lib,
                                    "server_id",
                                    parent="tracearr",
                                    default=self.general["tracearr"]["server_id"],
                                    default_is_none=True,
                                    save=False,
                                ),
                            },
                        )
                    except Failed as e:
                        logger.stacktrace()
                        logger.error(e)
                        logger.info("")
                    logger.info(f"{display_name} library's Tautulli Connection {'Failed' if library.Tautulli is None else 'Successful'}")

                if self.general["tracearr"]["url"] or (lib and "tracearr" in lib):
                    logger.info("")
                    logger.separator("Tracearr Configuration", space=False, border=False)
                    logger.info("")
                    logger.info(f"Connecting to {display_name} library's Tracearr...")
                    logger.info("")
                    try:
                        library.Tracearr = Tracearr(
                            self.Requests,
                            library,
                            {
                                "url": check_for_attribute(
                                    lib,
                                    "url",
                                    parent="tracearr",
                                    var_type="url",
                                    default=self.general["tracearr"]["url"],
                                    req_default=True,
                                    save=False,
                                ),
                                "apikey": check_for_attribute(
                                    lib,
                                    "apikey",
                                    parent="tracearr",
                                    default=self.general["tracearr"]["apikey"],
                                    req_default=True,
                                    save=False,
                                ),
                            },
                        )
                    except Failed as e:
                        logger.stacktrace()
                        logger.error(e)
                        logger.info("")
                    logger.info(f"{display_name} library's Tracearr Connection {'Failed' if library.Tracearr is None else 'Successful'}")

                library.Webhooks = Webhooks(self, {}, library=library, notifiarr=self.NotifiarrFactory, gotify=self.GotifyFactory, ntfy=self.NtfyFactory, apprise=self.AppriseFactory)
                library.Overlays = Overlays(self, library)

                logger.info("")
                self.libraries.append(library)

            logger.separator()

            self.library_map = {_l.original_mapping_name: _l for _l in self.libraries}

            if len(self.libraries) > 0:
                logger.info(f"{len(self.libraries)} Library Connection{'s' if len(self.libraries) > 1 else ''} Successful")
            else:
                raise Failed("Config Error: No libraries were found in config")

            logger.separator()

            if logger.saved_errors:
                self.notify(logger.saved_errors)
        except Exception as e:
            logger.stacktrace()
            self.notify(logger.saved_errors + [e])
            logger.save_errors = False
            logger.clear_errors()
            raise

    def get_service_lock(self, key):
        """Returns the shared Lock for a given service key (see builder.py's gather_ids), creating it on first use. Safe to call from any thread - the meta-lock only guards the moment a new key is added, never the caller's actual work."""
        lock = self.service_locks.get(key)
        if lock is None:
            with self._service_locks_meta_lock:
                lock = self.service_locks.get(key)
                if lock is None:
                    lock = threading.Lock()
                    self.service_locks[key] = lock
        return lock

    def forget_lists(self):
        """Make the next use of a TMDb or IMDb list load it again. New dicts instead of clear(), so a load still running in a background thread can't leave its outdated result behind."""
        if self.TMDb:
            self.TMDb.loaded_lists = {}
        self.IMDb.loaded_lists = {}

    def thread_map(self, items, fn):
        """Run fn(item) for each item, in parallel on self.thread_pool if threading is enabled, sequentially otherwise. Returns results in input order; raises the first exception in input order once every item has finished."""
        if self.thread_pool is None:
            return [fn(item) for item in items]
        futures = [self.thread_pool.submit(fn, item) for item in items]
        results = [None] * len(futures)
        first_exception = None
        for i, future in enumerate(futures):
            try:
                results[i] = future.result()
            except Exception as e:
                if first_exception is None:
                    first_exception = e
        if first_exception is not None:
            raise first_exception
        return results

    def notify(self, text, server=None, library=None, collection=None, playlist=None, critical=True):
        for error in util.get_list(text, split=False, return_none=False) or []:
            try:
                self.Webhooks.error_hooks(logger.redact(error), server=server, library=library, collection=collection, playlist=playlist, critical=critical)
            except Failed as e:
                logger.stacktrace()
                logger.error(f"Webhooks Error: {e}")

    def notify_delete(self, message, server=None, library=None):
        try:
            self.Webhooks.delete_hooks(message, server=server, library=library)
        except Failed as e:
            logger.stacktrace()
            logger.error(f"Webhooks Error: {e}")

    @property
    def mediastingers(self):
        if self._mediastingers is None:
            self._mediastingers = self.Requests.get_yaml(mediastingers_url)
        return self._mediastingers
