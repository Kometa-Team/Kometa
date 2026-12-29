import re
import time
from datetime import datetime
from typing import Any, cast

from modules import timings, util
from modules.util import Failed

logger = util.logger

apply_tags_translation = {"": "add", "sync": "replace", "remove": "remove"}
builders = ["lidarr_all", "lidarr_taglist"]
monitor_options = ["all", "future", "missing", "existing", "first", "latest", "none"]
monitor_new_albums_options = ["all", "none", "new"]
monitor_descriptions = {
    "all": "All Albums",
    "future": "Future Albums",
    "missing": "Missing Albums",
    "existing": "Existing Albums",
    "first": "First Album",
    "latest": "Latest Album",
    "none": "None",
}
monitor_new_albums_descriptions = {"all": "All Albums", "none": "No New Albums", "new": "New Albums"}
mbid_pattern = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$", re.IGNORECASE)
JsonObject = dict[str, Any]


class Lidarr:

    def __init__(self, requests, cache, library, params):
        self.requests = requests
        self.cache = cache
        self.library = library
        self.url = params["url"].rstrip("/")
        self.token = params["token"]
        self.headers = {"X-Api-Key": self.token}
        logger.secret(self.url)
        logger.secret(self.token)
        timings.registry.register_arr_host(self.url, "lidarr")

        self.add_missing = params["add_missing"]
        self.add_existing = params["add_existing"]
        self.upgrade_existing = params["upgrade_existing"]
        self.monitor_existing = params["monitor_existing"]
        self.root_folder_path = params["root_folder_path"]
        self.monitor = params["monitor"]
        self.monitor_new_albums = params["monitor_new_albums"]
        self.quality_profile = params["quality_profile"]
        self.tag = params["tag"]
        self.search = params["search"]
        self.lidarr_path = params["lidarr_path"] if params["lidarr_path"] and params["plex_path"] else ""
        self.plex_path = params["plex_path"] if params["lidarr_path"] and params["plex_path"] else ""
        self.ignore_cache = params["ignore_cache"]
        self._artist_names = None
        self._pending_new_artists: dict[int, set[str]] = {}
        self._timed_out_post_add_artists: set[int] = set()
        self._post_add_wait_timeout = 60.0
        self._post_add_poll_interval = 1.0

        try:
            self._get_object("/system/status")
            self.profiles = self._get_list("/qualityprofile")
            self.metadata_profiles = self._get_list("/metadataprofile")
            self._validate_root_folder()
            self.quality_profile_id = self._quality_profile_id(self.quality_profile)
            self.metadata_profile_id = self.metadata_profiles[0]["id"]
        except Failed:
            raise
        except Exception as e:
            raise Failed(f"Lidarr Error: {e}") from e

    def _request(self, method, path, allow_not_found=False, **kwargs) -> Any:
        try:
            response = self.requests.session.request(method, f"{self.url}/api/v1{path}", headers=self.headers, timeout=30, **kwargs)
            if allow_not_found and getattr(response, "status_code", None) == 404:
                return None
            response.raise_for_status()
            return response.json() if response.content else None
        except Exception as e:
            if allow_not_found and getattr(getattr(e, "response", None), "status_code", None) == 404:
                return None
            raise Failed(f"Lidarr Error: {e}") from e

    def _get(self, path, params=None) -> Any:
        return self._request("GET", path, params=params)

    def _get_object(self, path, params=None) -> JsonObject:
        data = self._get(path, params=params)
        if not isinstance(data, dict):
            raise Failed(f"Lidarr Error: Expected an object from {path}")
        return cast(JsonObject, data)

    def _get_list(self, path, params=None) -> list[JsonObject]:
        data = self._get(path, params=params)
        if not isinstance(data, list) or not all(isinstance(item, dict) for item in data):
            raise Failed(f"Lidarr Error: Expected a list of objects from {path}")
        return cast(list[JsonObject], data)

    def _get_list_optional(self, path, params=None) -> list[JsonObject] | None:
        data = self._request("GET", path, allow_not_found=True, params=params)
        if data is None:
            return None
        if not isinstance(data, list) or not all(isinstance(item, dict) for item in data):
            raise Failed(f"Lidarr Error: Expected a list of objects from {path}")
        return cast(list[JsonObject], data)

    def _post(self, path, data) -> Any:
        return self._request("POST", path, json=data)

    def _put(self, path, data) -> Any:
        return self._request("PUT", path, json=data)

    def _delete(self, path, data=None) -> Any:
        return self._request("DELETE", path, json=data)

    def _validate_root_folder(self):
        folders = self._get_list("/rootfolder")
        if not any(folder["path"] == self.root_folder_path for folder in folders):
            raise Failed(f"Lidarr Error: Invalid Root Folder: {self.root_folder_path}")

    def _quality_profile_id(self, profile):
        for quality_profile in self.profiles:
            if quality_profile["id"] == profile or quality_profile["name"].casefold() == str(profile).casefold():
                return quality_profile["id"]
        names = [quality_profile["name"] for quality_profile in self.profiles]
        raise Failed(f"Lidarr Error: Invalid Quality Profile: {profile}. Options: {names}")

    def _tag_ids(self, tags, create=True):
        current_tags = self._get_list("/tag")
        labels = {tag["label"].lower(): tag["id"] for tag in current_tags}
        tag_ids = []
        for tag in tags or []:
            label = str(tag).lower()
            if label not in labels and create:
                response = self._post("/tag", {"label": label})
                if not isinstance(response, dict) or "id" not in response:
                    raise Failed("Lidarr Error: Expected a tag object when creating a tag")
                labels[label] = response["id"]
            if label in labels:
                tag_ids.append(labels[label])
        return tag_ids

    def _required_tag_ids(self, tags):
        """IDs for every tag an artist must carry, or None when one is not in Lidarr, so no artist can carry them all."""
        labels = {tag["label"].lower(): tag["id"] for tag in self._get_list("/tag")}
        missing = [str(tag) for tag in tags if str(tag).lower() not in labels]
        if missing:
            logger.warning(f"Lidarr Warning: Tags not found in Lidarr: {', '.join(missing)}")
            return None
        return {labels[str(tag).lower()] for tag in tags}

    @staticmethod
    def valid_mbid(mbid):
        return bool(mbid and mbid_pattern.fullmatch(mbid))

    def all_artists(self) -> list[JsonObject]:
        return self._get_list("/artist")

    def get_artist_name(self, mbid):
        if self._artist_names is None:
            self._artist_names = {artist.get("foreignArtistId"): artist.get("artistName") for artist in self.all_artists()}
        return self._artist_names.get(mbid, "Unknown Artist")

    def _set_album_monitoring(self, artist_id, monitor):
        albums = self._get_list("/album", params={"artistId": artist_id})
        if monitor == "none":
            album_ids = [album["id"] for album in albums]
            monitored = False
        elif monitor == "all":
            album_ids = [album["id"] for album in albums]
            monitored = True
        elif monitor == "future":
            album_ids = [album["id"] for album in albums if album.get("releaseDate", "9999") > datetime.now().strftime("%Y-%m-%d")]
            monitored = True
        elif monitor == "missing":
            album_ids = [album["id"] for album in albums if album.get("statistics", {}).get("trackFileCount", 0) == 0]
            monitored = True
        elif monitor == "existing":
            album_ids = [album["id"] for album in albums if album.get("statistics", {}).get("trackFileCount", 0) > 0]
            monitored = True
        else:
            dated = sorted((album for album in albums if album.get("releaseDate")), key=lambda album: album["releaseDate"])
            album_ids = [dated[0 if monitor == "first" else -1]["id"]] if dated else []
            monitored = True
        all_album_ids = [album["id"] for album in albums]
        if monitor not in ["all", "none"] and all_album_ids:
            self._put("/album/monitor", {"albumIds": all_album_ids, "monitored": False})
        if album_ids:
            self._put("/album/monitor", {"albumIds": album_ids, "monitored": monitored})

    def add_artists(self, artist_mbids, **options):
        """Add or update artists identified by MusicBrainz artist IDs only."""
        root_folder_path = options.get("folder", self.root_folder_path)
        quality_profile_id = self._quality_profile_id(options.get("quality", self.quality_profile))
        monitored = options.get("monitor", self.monitor)
        monitor_new_albums = options.get("monitor_new_albums", self.monitor_new_albums)
        tags = self._tag_ids(options.get("tag", self.tag))
        search = options.get("search", self.search)
        upgrade_existing = options.get("upgrade_existing", self.upgrade_existing)
        monitor_existing = options.get("monitor_existing", self.monitor_existing)
        existing = {artist.get("foreignArtistId"): artist for artist in self.all_artists()}
        added = []

        for artist_data in artist_mbids:
            mbid, plex_artist_name = artist_data if isinstance(artist_data, tuple) else (artist_data, None)
            if not self.valid_mbid(mbid):
                logger.warning(f"Lidarr Warning: Invalid MusicBrainz Artist ID: {mbid}")
                continue
            if self.cache and not self.ignore_cache and self.cache.query_lidarr_adds(mbid, self.library.original_mapping_name):
                artist_name = existing.get(mbid, {}).get("artistName") or plex_artist_name or "Unknown Artist"
                logger.info(f"Skipped In Cache | {artist_name} (MBID: {mbid})")
                continue
            if mbid in existing:
                artist = existing[mbid]
                changes = {}
                if upgrade_existing and artist.get("qualityProfileId") != quality_profile_id:
                    changes["qualityProfileId"] = quality_profile_id
                if monitor_existing and artist.get("monitored") != (monitored != "none"):
                    changes["monitored"] = monitored != "none"
                if monitor_existing and artist.get("monitorNewItems") != monitor_new_albums:
                    changes["monitorNewItems"] = monitor_new_albums
                if changes:
                    artist.update(changes)
                    self._put(f"/artist/{artist['id']}", artist)
                if monitor_existing:
                    self._set_album_monitoring(artist["id"], monitored)
                    logger.info(f"Updated in Lidarr | {artist['artistName']}")
                else:
                    logger.info(f"Already in Lidarr | {artist['artistName']}")
                if self.cache:
                    self.cache.update_lidarr_adds(mbid, self.library.original_mapping_name)
                continue

            lookup = self._get_list("/artist/lookup", params={"term": f"lidarr:{mbid}"})
            if not lookup:
                logger.warning(f"Lidarr Warning: MusicBrainz Artist ID not found: {mbid}")
                continue
            artist = lookup[0]
            artist.update(
                {
                    "qualityProfileId": quality_profile_id,
                    "metadataProfileId": artist.get("metadataProfileId") or self.metadata_profile_id,
                    "rootFolderPath": root_folder_path,
                    "monitored": monitored != "none",
                    "monitorNewItems": monitor_new_albums,
                    "tags": tags,
                    "addOptions": {"monitor": monitored, "searchForMissingAlbums": search},
                }
            )
            self._post("/artist", artist)
            added.append(mbid)
            if self.cache:
                self.cache.update_lidarr_adds(mbid, self.library.original_mapping_name)
            logger.info(f"Added to Lidarr | {artist['artistName']}")
        return added

    @staticmethod
    def _pending_post_add_albums(artist: JsonObject) -> set[str] | None:
        add_options = artist.get("addOptions")
        if not isinstance(add_options, dict) or not add_options:
            return None
        raw_albums = add_options.get("albumsToMonitor")
        albums = {str(item).lower() for item in raw_albums if item} if isinstance(raw_albums, list) else set()
        monitor = str(add_options.get("monitor") or "unknown").lower()
        if not albums and monitor == "unknown":
            return None
        return albums

    def _wait_for_artist_post_add(self, artist_id: int, artist_name: str) -> JsonObject:
        if artist_id in self._timed_out_post_add_artists:
            raise Failed(f"Lidarr artist post-add refresh is still pending for {artist_name}; skipping album to retry on next run")
        deadline = time.monotonic() + self._post_add_wait_timeout
        while True:
            refreshed = self._get_object(f"/artist/{artist_id}")
            if self._pending_post_add_albums(refreshed) is None:
                self._pending_new_artists.pop(artist_id, None)
                self._timed_out_post_add_artists.discard(artist_id)
                refreshed.pop("addOptions", None)
                return refreshed
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                self._timed_out_post_add_artists.add(artist_id)
                raise Failed(f"Lidarr artist post-add refresh is still pending for {artist_name}; skipping album to retry on next run")
            time.sleep(min(self._post_add_poll_interval, remaining))

    def _resolve_album_lookups(self, album_mbids) -> list[JsonObject]:
        seen_mbids: set[str] = set()
        resolved_albums: list[JsonObject] = []

        for album_data in album_mbids:
            mbid, label = album_data if isinstance(album_data, tuple) else (album_data, None)
            if not self.valid_mbid(mbid):
                if not mbid:
                    target = f" for {label}" if label else ""
                    logger.warning(f"Lidarr Warning: Missing MusicBrainz Album ID{target}")
                else:
                    logger.warning(f"Lidarr Warning: Invalid MusicBrainz Album ID: {mbid}")
                continue
            normalized_mbid = str(mbid).lower()
            if normalized_mbid in seen_mbids:
                continue
            seen_mbids.add(normalized_mbid)

            cache_key = f"album:{normalized_mbid}"
            if self.cache and not self.ignore_cache and self.cache.query_lidarr_adds(cache_key, self.library.original_mapping_name):
                logger.info(f"Skipped In Cache | {label or mbid} (MBID: {mbid})")
                continue

            try:
                lookup = self._get_list_optional("/album/lookup", params={"term": f"lidarr:{mbid}"})
                if not lookup:
                    logger.warning(f"Lidarr Warning: MusicBrainz Album ID not found: {mbid}")
                    continue

                album = next((entry for entry in lookup if str(entry.get("foreignAlbumId", "")).lower() == normalized_mbid), lookup[0])
                lookup_album_mbid = str(album.get("foreignAlbumId") or "").lower()
                if not lookup_album_mbid:
                    logger.warning(f"Lidarr Warning: Album metadata unavailable for Album ID: {mbid}")
                    continue
                album_title = album.get("title") or label or lookup_album_mbid
                artist_info = album.get("artist") if isinstance(album.get("artist"), dict) else None
                artist_mbid = artist_info.get("foreignArtistId") if artist_info else None
                lookup_artist_id = album.get("artistId") or (artist_info.get("id") if artist_info else None)
                resolved_albums.append(
                    {
                        "mbid": mbid,
                        "label": label,
                        "cache_key": cache_key,
                        "album": album,
                        "lookup_album_mbid": lookup_album_mbid,
                        "album_title": album_title,
                        "artist_info": artist_info,
                        "artist_mbid": artist_mbid,
                        "lookup_artist_id": lookup_artist_id,
                    }
                )
            except Failed as error:
                logger.error(f"Lidarr Album Error | {label or mbid}: {error}")

        return resolved_albums

    def _record_album_added(
        self,
        added: list[str],
        added_album_mbids: set[str],
        lookup_album_mbid: str,
        cache_key: str,
        action: str,
        artist_name: str,
        album_title: str,
    ) -> None:
        added.append(lookup_album_mbid)
        added_album_mbids.add(lookup_album_mbid)
        logger.info(f"{action} | {artist_name} - {album_title}")
        if self.cache:
            self.cache.update_lidarr_adds(cache_key, self.library.original_mapping_name)

    def _add_album_for_existing_artist(
        self,
        entry: JsonObject,
        existing_artist: JsonObject,
        existing_by_mbid: dict[str, JsonObject],
        existing_by_id: dict[int, JsonObject],
        newly_added_in_call: set[int],
        added: list[str],
        added_album_mbids: set[str],
        search: bool,
    ) -> None:
        cache_key = entry["cache_key"]
        album = entry["album"]
        lookup_album_mbid = entry["lookup_album_mbid"]
        album_title = entry["album_title"]
        artist_info = entry["artist_info"]
        artist_mbid = entry["artist_mbid"]
        artist_id = int(existing_artist["id"])
        artist_name = str(existing_artist.get("artistName") or (artist_info.get("artistName") if artist_info else None) or "Unknown Artist")

        if lookup_album_mbid in added_album_mbids:
            logger.info(f"Already Monitored in Lidarr | {artist_name} - {album_title}")
            if self.cache:
                self.cache.update_lidarr_adds(cache_key, self.library.original_mapping_name)
            return

        pending_albums = self._pending_post_add_albums(existing_artist)
        in_call_pending = self._pending_new_artists.get(artist_id) if artist_id in newly_added_in_call else None
        if pending_albums is not None or in_call_pending is not None:
            covered = (pending_albums or set()) | self._pending_new_artists.get(artist_id, set())
            if lookup_album_mbid not in covered:
                existing_artist = self._wait_for_artist_post_add(artist_id, artist_name)
                artist_name = str(existing_artist.get("artistName") or artist_name)
                existing_by_id[artist_id] = existing_artist
                if artist_mbid:
                    existing_by_mbid[str(artist_mbid).lower()] = existing_artist
                refreshed_mbid = existing_artist.get("foreignArtistId")
                if refreshed_mbid:
                    existing_by_mbid[str(refreshed_mbid).lower()] = existing_artist
                newly_added_in_call.discard(artist_id)
                pending_albums = None
        else:
            self._pending_new_artists.pop(artist_id, None)
            self._timed_out_post_add_artists.discard(artist_id)

        artist_albums = self._get_list("/album", params={"artistId": artist_id})
        target_album = next((item for item in artist_albums if str(item.get("foreignAlbumId", "")).lower() == lookup_album_mbid), None)
        target_album_id = target_album.get("id") if target_album else None
        if target_album_id is not None:
            if target_album and target_album.get("monitored") is True:
                if artist_id in newly_added_in_call and lookup_album_mbid in self._pending_new_artists.get(artist_id, set()):
                    if search:
                        self._post("/command", {"name": "AlbumSearch", "albumIds": [target_album_id]})
                    self._record_album_added(added, added_album_mbids, lookup_album_mbid, cache_key, "Monitored Album in Lidarr", artist_name, album_title)
                else:
                    logger.info(f"Already Monitored in Lidarr | {artist_name} - {album_title}")
                    if self.cache:
                        self.cache.update_lidarr_adds(cache_key, self.library.original_mapping_name)
            else:
                self._put("/album/monitor", {"albumIds": [target_album_id], "monitored": True})
                if search:
                    self._post("/command", {"name": "AlbumSearch", "albumIds": [target_album_id]})
                self._record_album_added(added, added_album_mbids, lookup_album_mbid, cache_key, "Monitored Album in Lidarr", artist_name, album_title)
            return

        artist_copy = dict(existing_artist)
        artist_copy.pop("addOptions", None)
        album_payload = dict(album)
        album_payload["monitored"] = True
        album_payload["addOptions"] = {"searchForNewAlbum": bool(search)}
        album_payload["artist"] = artist_copy
        album_payload["artistId"] = artist_id

        try:
            created_album = self._post("/album", album_payload)
        except Failed:
            if artist_id not in newly_added_in_call and pending_albums is None:
                raise
            refreshed_albums = self._get_list("/album", params={"artistId": artist_id})
            refreshed_target = next((item for item in refreshed_albums if str(item.get("foreignAlbumId", "")).lower() == lookup_album_mbid), None)
            refreshed_target_id = refreshed_target.get("id") if refreshed_target else None
            if refreshed_target_id is None:
                raise
            if refreshed_target and refreshed_target.get("monitored") is not True:
                self._put("/album/monitor", {"albumIds": [refreshed_target_id], "monitored": True})
            if search:
                self._post("/command", {"name": "AlbumSearch", "albumIds": [refreshed_target_id]})
            self._record_album_added(added, added_album_mbids, lookup_album_mbid, cache_key, "Monitored Album in Lidarr", artist_name, album_title)
            return

        if not isinstance(created_album, dict) or created_album.get("id") is None:
            raise Failed("Lidarr Error: Expected an album object when adding an album")

        self._record_album_added(added, added_album_mbids, lookup_album_mbid, cache_key, "Added Album to Lidarr", artist_name, album_title)

    def _add_album_for_new_artist(
        self,
        entry: JsonObject,
        remaining_albums: list[JsonObject],
        existing_by_mbid: dict[str, JsonObject],
        existing_by_id: dict[int, JsonObject],
        newly_added_in_call: set[int],
        added: list[str],
        added_album_mbids: set[str],
        root_folder_path: str,
        quality_profile_id: int,
        tags: list[int] | None,
        tag_option: Any,
        search: bool,
    ) -> tuple[list[int] | None, bool]:
        mbid = entry["mbid"]
        cache_key = entry["cache_key"]
        album = entry["album"]
        lookup_album_mbid = entry["lookup_album_mbid"]
        album_title = entry["album_title"]
        artist_info = entry["artist_info"]
        artist_mbid = entry["artist_mbid"]

        artist_payload: JsonObject | None = None
        if artist_info and artist_info.get("foreignArtistId") and artist_info.get("artistName"):
            artist_payload = dict(artist_info)
        elif self.valid_mbid(artist_mbid):
            artist_lookup = self._get_list_optional("/artist/lookup", params={"term": f"lidarr:{artist_mbid}"})
            if artist_lookup:
                artist_payload = dict(artist_lookup[0])
        if not artist_payload or not artist_payload.get("foreignArtistId") or not artist_payload.get("artistName"):
            logger.warning(f"Lidarr Warning: Artist metadata unavailable for Album ID: {mbid}")
            return tags, False

        resolved_artist_mbid = str(artist_payload["foreignArtistId"]).lower()
        albums_to_monitor = list(
            dict.fromkeys(
                [
                    lookup_album_mbid,
                    *(other["lookup_album_mbid"] for other in remaining_albums if other["artist_mbid"] and str(other["artist_mbid"]).lower() == resolved_artist_mbid),
                ]
            )
        )

        if tags is None:
            tags = self._tag_ids(tag_option)
        artist_payload.update(
            {
                "qualityProfileId": quality_profile_id,
                "metadataProfileId": artist_payload.get("metadataProfileId") or self.metadata_profile_id,
                "rootFolderPath": root_folder_path,
                "monitored": True,
                "monitorNewItems": "none",
                "tags": tags,
                "addOptions": {"albumsToMonitor": albums_to_monitor, "searchForMissingAlbums": False},
            }
        )
        album_payload = dict(album)
        album_payload["monitored"] = True
        album_payload["addOptions"] = {"searchForNewAlbum": bool(search)}
        album_payload["artist"] = artist_payload
        artist_name = str(artist_payload.get("artistName") or "Unknown Artist")

        created_album = self._post("/album", album_payload)
        if not isinstance(created_album, dict) or created_album.get("id") is None:
            raise Failed("Lidarr Error: Expected an album object when adding an album")

        reset_existing = False
        created_artist_info = created_album.get("artist") if isinstance(created_album.get("artist"), dict) else None
        created_artist_id = created_album.get("artistId") or (created_artist_info.get("id") if created_artist_info else None)
        if isinstance(created_artist_id, int) and created_artist_id > 0:
            created_artist = dict(artist_payload)
            if created_artist_info:
                created_artist.update({k: v for k, v in created_artist_info.items() if v is not None})
            created_artist.pop("addOptions", None)
            created_artist["id"] = created_artist_id
            artist_name = str(created_artist.get("artistName") or artist_name)
            created_mbid = str(created_artist.get("foreignArtistId") or artist_payload["foreignArtistId"]).lower()
            existing_by_mbid[resolved_artist_mbid] = created_artist
            existing_by_mbid[created_mbid] = created_artist
            existing_by_id[created_artist_id] = created_artist
            self._pending_new_artists[created_artist_id] = set(albums_to_monitor)
            newly_added_in_call.add(created_artist_id)
        else:
            reset_existing = True

        self._record_album_added(added, added_album_mbids, lookup_album_mbid, cache_key, "Added Album to Lidarr", artist_name, album_title)
        return tags, reset_existing

    def add_albums(self, album_mbids, **options):
        """Add or monitor individual albums identified by MusicBrainz album IDs."""
        root_folder_path = options.get("folder", self.root_folder_path)
        quality_profile_id = self._quality_profile_id(options.get("quality", self.quality_profile))
        search = bool(options.get("search", self.search))
        tag_option = options.get("tag", self.tag)
        resolved_albums = self._resolve_album_lookups(album_mbids)

        tags: list[int] | None = None
        existing_by_mbid: dict[str, JsonObject] | None = None
        existing_by_id: dict[int, JsonObject] = {}
        newly_added_in_call: set[int] = set()
        added_album_mbids: set[str] = set()
        added: list[str] = []

        for idx, entry in enumerate(resolved_albums):
            mbid = entry["mbid"]
            label = entry["label"]
            artist_mbid = entry["artist_mbid"]
            lookup_artist_id = entry["lookup_artist_id"]

            try:
                if existing_by_mbid is None:
                    all_existing = self.all_artists()
                    existing_by_mbid = {str(a["foreignArtistId"]).lower(): a for a in all_existing if a.get("foreignArtistId")}
                    existing_by_id = {int(a["id"]): a for a in all_existing if a.get("id") is not None}

                existing_artist = existing_by_mbid.get(str(artist_mbid).lower()) if artist_mbid else None
                if existing_artist is None and isinstance(lookup_artist_id, int) and lookup_artist_id > 0:
                    existing_artist = existing_by_id.get(lookup_artist_id)

                if existing_artist is not None:
                    self._add_album_for_existing_artist(
                        entry,
                        existing_artist,
                        existing_by_mbid,
                        existing_by_id,
                        newly_added_in_call,
                        added,
                        added_album_mbids,
                        search,
                    )
                    continue

                tags, reset_existing = self._add_album_for_new_artist(
                    entry,
                    resolved_albums[idx + 1 :],
                    existing_by_mbid,
                    existing_by_id,
                    newly_added_in_call,
                    added,
                    added_album_mbids,
                    root_folder_path,
                    quality_profile_id,
                    tags,
                    tag_option,
                    search,
                )
                if reset_existing:
                    existing_by_mbid = None
                    existing_by_id = {}
            except Failed as error:
                logger.error(f"Lidarr Album Error | {label or mbid}: {error}")
        return added

    def edit_tags(self, artist_mbids, tags, apply_tags):
        tag_ids = self._tag_ids(tags)
        artist_lookup = {artist.get("foreignArtistId"): artist for artist in self.all_artists()}
        for mbid in artist_mbids:
            artist = artist_lookup.get(mbid)
            if not artist:
                logger.warning(f"MusicBrainz Artist ID Not in Lidarr | {mbid}")
                continue
            existing_tags = artist.get("tags", [])
            if apply_tags_translation[apply_tags] == "add":
                artist["tags"] = list(dict.fromkeys([*existing_tags, *tag_ids]))
            elif apply_tags_translation[apply_tags] == "remove":
                artist["tags"] = [tag for tag in existing_tags if tag not in tag_ids]
            else:
                artist["tags"] = tag_ids
            self._put(f"/artist/{artist['id']}", artist)

    def remove_all_with_tags(self, tags):
        wanted_tags = self._required_tag_ids(tags)
        if not wanted_tags:
            return
        for artist in self.all_artists():
            if wanted_tags.issubset(set(artist.get("tags", []))):
                self._delete(f"/artist/{artist['id']}", {"deleteFiles": False, "addImportListExclusion": False})
                logger.info(f"Removed from Lidarr | {artist['artistName']}")

    def get_mbid_ids(self, method, data):
        allowed = set()
        if method == "lidarr_taglist" and data:
            allowed = self._required_tag_ids(data)
            if allowed is None:
                return []
        ids = []
        artists = self.all_artists()
        self._artist_names = {artist.get("foreignArtistId"): artist.get("artistName") for artist in artists}
        for artist in artists:
            if method == "lidarr_all" or (method == "lidarr_taglist" and ((not data and not artist.get("tags")) or (data and allowed.issubset(set(artist.get("tags", [])))))):
                mbid = artist.get("foreignArtistId")
                if self.valid_mbid(mbid):
                    ids.append((mbid, "mbid"))
        return ids
