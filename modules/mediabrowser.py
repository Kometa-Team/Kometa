"""Jellyfin and Emby media servers.

Both speak the MediaBrowser API. A library selects one with ``server`` on a
``media_servers`` entry of ``type: jellyfin`` or ``type: emby``. Collections are
boxsets. Posters, backdrops, logos, banners, and overlays upload as image bytes,
or the server downloads a URL. Plex smart-filter addresses are not accepted.
"""

import base64
import hashlib
import json
import os
import re
import time
import unicodedata
import uuid
from collections.abc import Iterable
from contextlib import contextmanager
from datetime import datetime, timezone
from types import SimpleNamespace
from typing import Any, cast
from urllib.parse import quote

import requests

from modules import util
from modules.library import Library
from modules.local_search import episode_boolean_values, video_resolution
from modules.local_sort import sort_items, sort_metadata, validate_sort
from modules.media_server import Capability, CapabilityMatrix, MediaServer, ServerSession, log_server_connection, register_media_server
from modules.mediabrowser_search import FIELD_TYPES, SORT_FIELDS, compile_selector, requires_media
from modules.mediabrowser_search import values as search_values
from modules.native_metadata import NativeItemMetadata
from modules.rating_operations import BROWSER_RATING_FIELDS, browser_rating_value
from modules.util import Failed

logger = util.logger

LIBRARY_TYPES = {"movies": "Movie", "movie": "Movie", "tvshows": "Show", "tv": "Show"}
ITEM_TYPES = {"Movie": "movie", "Series": "show", "Season": "season", "Episode": "episode", "BoxSet": "collection", "Playlist": "playlist"}
COLLECTION_FIELDS = "ProviderIds,Overview,Tags,Genres,Studios,SortName,ImageTags,Path,LockedFields,ChildCount,RecursiveItemCount,Settings"
ITEM_FIELDS = (
    "ProviderIds,Genres,Studios,ProductionLocations,People,Overview,Tags,DateCreated,ProductionYear,PremiereDate,"
    "CommunityRating,CriticRating,OfficialRating,ChildCount,RecursiveItemCount,SortName,ImageTags,LockedFields,Path,"
    "OriginalTitle,Taglines,DateLastSaved,Settings"
)
PAGE_SIZE = 200
COLLECTION_BATCH_SIZE = 100
# Jellyfin's DisplayOrder that leaves collection members in the order they were added (10.11.5 and later).
CUSTOM_DISPLAY_ORDER = "Default"
LOCAL_COLLECTION_SORTS = {"title": "SortName", "release": "PremiereDate", "added": "DateCreated", "year": "ProductionYear", "audience_rating": "CommunityRating", "critic_rating": "CriticRating"}
# Scalar collection sorts that can be saved through Jellyfin's insertion order.
DESCENDING_COLLECTION_SORTS = {
    **LOCAL_COLLECTION_SORTS,
    "originally_available": "PremiereDate",
    "duration": "RunTimeTicks",
    "content_rating": "OfficialRating",
    "user_rating": "Rating",
    "plays": "PlayCount",
    "viewed": "LastPlayedDate",
    "progress": "PlaybackPositionTicks",
}
USER_COLLECTION_SORTS = {"user_rating", "plays", "viewed", "progress"}
TEXT_COLLECTION_SORTS = {"title", "release", "originally_available", "added", "content_rating", "viewed"}
IMAGE_TYPES = {"poster": "Primary", "background": "Backdrop", "backdrop": "Backdrop", "logo": "Logo", "banner": "Banner", "square_art": "Thumb"}
CONTENT_TYPES = {".jpg": "image/jpeg", ".jpeg": "image/jpeg", ".png": "image/png", ".webp": "image/webp", ".gif": "image/gif"}
TAG_FIELDS = {"genre": "Genres", "studio": "Studios", "label": "Tags", "labels": "Tags"}
# Emby and Jellyfin store a non-US classification with its country in front, such as "GB-15" or "AU-MA15+"; Kometa's content_rating
# defaults and Plex use "gb/15" (#3932). These values have a country-like prefix but are US ratings or Kometa's own, and stay as they are.
COUNTRY_RATING = re.compile(r"^([A-Za-z]{2})-(.+)$")
COUNTRY_RATING_EXCEPTIONS = {"PG-13", "NC-17", "MA-17"}
# Jellyfin and Emby collections belong to the whole server, not one library, and the server allows only one collection per name (#3920).
# shared: libraries using the same collection name share one collection, and each manages only its own items in it.
# library: each library keeps its own collection, named "<name> (<library>)" and recorded under this ProviderIds key with the library's ID.
COLLECTION_SCOPES = ("shared", "library")
COLLECTION_OWNER_KEY = "KometaLibrary"
LOCK_FIELDS = {"Genres": "Genres", "Studios": "Studios", "Tags": "Tags", "Name": "Name", "Overview": "Overview", "OfficialRating": "OfficialRating"}
# Item fields the server returns but never reads from POST /Items/{id}. Jellyfin 12 can't even deserialize Trickplay on input and answers 500 (#3919).
READ_ONLY_ITEM_FIELDS = frozenset({"Trickplay", "MediaSources", "MediaStreams", "Chapters", "ImageBlurHashes", "UserData"})


def _item_update_body(item):
    """Returns an item DTO without read-only fields or Kometa's own ``_`` keys, for POST /Items/{id}.

    The server replaces every editable field from the body, so editable fields are all kept: leaving one out would clear it.
    """
    return {key: value for key, value in item.items() if key not in READ_ONLY_ITEM_FIELDS and not str(key).startswith("_")}


def _browser_capabilities():
    declared = {capability: _status("full") for capability in Capability}
    details = {
        Capability.GET_COLLECTION_BY_NAME: ("partial", "First title match"),
        Capability.SYNC_COLLECTION: ("partial", "Per item"),
        Capability.NATIVE_SMART_COLLECTIONS: ("none", "No dynamic collection filter"),
        Capability.SMART_COLLECTION_WORKAROUND: ("partial", "Manual boxset rebuilt by builders"),
        Capability.UPDATE_SMART_FILTER: ("none", "No dynamic filter"),
        Capability.TEST_FILTER: ("partial", "Item query"),
        Capability.GET_ALL_ITEMS_NATIVE: ("partial", "MediaBrowser DTO"),
        Capability.SEARCH_RATING: ("partial", "Minimum community or critic rating"),
        Capability.SEARCH_ADDED: ("partial", "DateCreated, newest first"),
        Capability.VALIDATE_FILTER_SYNTAX: ("partial", "By execution"),
        Capability.SEARCH_CHOICES: ("partial", "Genres, studios, and tags"),
        Capability.PARSE_SMART_FILTER: ("none", "Plex smart filter URIs are not accepted"),
        Capability.BUILD_FILTER: ("none", "No Plex filter language"),
        Capability.VALIDATE_FILTER_LOGIC: ("partial", "By execution"),
        Capability.SYNC_TAGS: ("partial", "Tags, genres, and studios"),
        Capability.LOCK_TAG: ("partial", "LockedFields"),
        Capability.SET_USER_RATING: ("full", "UserData rating, 0-10"),
        Capability.SET_CRITIC_RATING: ("partial", "CriticRating field"),
        Capability.UPLOAD_POSTER: ("full", "Primary image bytes or remote URL"),
        Capability.UPLOAD_BACKDROP: ("full", "Backdrop image bytes or remote URL"),
        Capability.UPLOAD_LOGO: ("full", "Logo image bytes or remote URL"),
        Capability.UPLOAD_BANNER: ("full", "Banner and thumb"),
        Capability.UPLOAD_OVERLAY: ("full", "Primary image bytes"),
        Capability.FIND_POSTER_ASSET: ("partial", "Local asset directory"),
        Capability.FIND_BACKDROP_ASSET: ("partial", "Local asset directory"),
        Capability.FIND_LOGO_ASSET: ("partial", "Local asset directory"),
        Capability.VALIDATE_ASSET: ("full", "Local check"),
        Capability.UPLOAD_THEME_SONG: ("none", "No upload endpoint"),
        Capability.UPLOAD_THEME_VIDEO: ("none", "No upload endpoint"),
        Capability.BATCH_TAGS: ("partial", "Per item"),
        Capability.BATCH_RATINGS: ("partial", "Per item"),
        Capability.BATCH_METADATA: ("partial", "Per item"),
        Capability.BUILDER_REPLACE_ITEMS: ("partial", "Diff, no bulk replace"),
        Capability.GET_ACTOR_ID: ("partial", "Person search"),
    }
    for capability, (level, detail) in details.items():
        declared[capability] = _status(level, detail)
    return CapabilityMatrix(declared)


def _status(level, detail=""):
    from modules.media_server import CapabilityStatus, Support

    return CapabilityStatus({"full": Support.FULL, "partial": Support.PARTIAL, "none": Support.NONE}[level], detail)


JELLYFIN_CAPABILITIES = _browser_capabilities()
EMBY_CAPABILITIES = _browser_capabilities()


class JellyfinMediaServer(MediaServer):
    type_name = "jellyfin"
    type_label = "Jellyfin"

    def __init__(self, url, token, timeout=60, verify_ssl=None, db_cache=None, name=None, user_id=None, collection_scope=None):
        super().__init__(url=url, token=token, timeout=timeout, verify_ssl=verify_ssl, db_cache=db_cache, name=name)
        self.user_id = str(user_id).strip() if user_id else None
        scope = "shared" if collection_scope is None else str(collection_scope).strip().lower()
        if scope not in COLLECTION_SCOPES:
            raise Failed(f"Config Error: {self.type_label} collection_scope must be one of {', '.join(COLLECTION_SCOPES)}, not {collection_scope}")
        self.collection_scope = scope

    @property
    def capabilities(self) -> CapabilityMatrix:
        return JELLYFIN_CAPABILITIES

    @classmethod
    def from_config(cls, server_config, name=None, user_id=None):
        timeout = server_config["timeout"] if server_config.get("timeout") is not None else 60
        return cls(
            url=server_config["url"],
            token=server_config["token"],
            timeout=timeout,
            verify_ssl=server_config.get("verify_ssl"),
            name=name,
            user_id=user_id if user_id is not None else server_config.get("user"),
            collection_scope=server_config.get("collection_scope"),
        )


class EmbyMediaServer(JellyfinMediaServer):
    type_name = "emby"
    type_label = "Emby"

    @property
    def capabilities(self) -> CapabilityMatrix:
        return EMBY_CAPABILITIES


class MediaBrowserClient:
    """HTTP client for one Jellyfin or Emby server. The token is an API key."""

    def __init__(self, server, session=None):
        self.server = server
        self.base = str(server.url).rstrip("/")
        self.user_id = server.user_id
        self.session = session or ServerSession(self.base, server.type_label)
        self.session.headers["X-Emby-Token"] = server.token
        if server.type_name == "jellyfin":
            # Jellyfin 12 no longer reads X-Emby-Token by default; it takes the key from the Authorization header.
            self.session.headers["Authorization"] = f'MediaBrowser Token="{server.token}"'
        self.session.headers["Accept"] = "application/json"
        if server.verify_ssl is False:
            self.session.verify = False

    def _invalidate_persistent_catalogs(self):
        for cache, scope in getattr(self, "_persistent_catalog_caches", {}).values():
            cache.invalidate_native_responses(scope)

    def request(self, method, path, params=None, json_body=None, data=None, headers=None, retry_safe=False, recover=None):
        method = method.upper()
        parts = path.strip("/").split("/")
        item_write = len(parts) == 2 and parts[0] == "Items" and method in ("POST", "DELETE")
        membership_write = len(parts) == 3 and parts[0] == "Collections" and parts[2] == "Items" and method in ("POST", "DELETE")
        retry_safe = retry_safe or method in ("GET", "HEAD") or item_write or membership_write or recover is not None
        connection_failed = False
        request_log = logger.debug if getattr(logger, "log_requests", False) is True else logger.trace
        diagnostic_params = {key: value for key, value in (params or {}).items() if key in ("parentId", "includeItemTypes", "startIndex", "limit", "recursive", "fields", "tags", "enableUserData")}
        for attempt in range(3):
            started = time.monotonic()
            request_log(f"{self.server.type_label} Request: {method} {path} | attempt {attempt + 1}/3 | timeout {self.server.timeout}s | {diagnostic_params}")
            try:
                response = self.session.request(method, f"{self.base}/{path.lstrip('/')}", params=params, json=json_body, data=data, headers=headers, timeout=self.server.timeout)
                request_log(f"{self.server.type_label} Response: {method} {path} | HTTP {response.status_code} | {time.monotonic() - started:.2f}s")
                if method in ("GET", "HEAD") and response.status_code in (502, 503, 504, 520, 521, 522, 523, 524) and attempt < 2:
                    delay = 2**attempt
                    logger.warning(f"{self.server.type_label} Warning: {method} {path} returned {response.status_code}; retrying in {delay} seconds ({attempt + 1}/2)")
                    time.sleep(delay)
                    continue
                break
            except requests.RequestException as error:
                request_log(f"{self.server.type_label} Request failed: {method} {path} | {type(error).__name__} | {time.monotonic() - started:.2f}s")
                transient = isinstance(error, (requests.ConnectionError, requests.Timeout, requests.exceptions.ChunkedEncodingError)) and not isinstance(error, requests.exceptions.SSLError)
                if not retry_safe or not transient or attempt == 2:
                    raise Failed(f"{self.server.type_label} Error: {method} {path} failed: {error}") from error
                delay = 2**attempt
                logger.warning(f"{self.server.type_label} Warning: {method} {path} connection failed; retrying in {delay} seconds ({attempt + 1}/2)")
                time.sleep(delay)
                connection_failed = True
                if recover is not None:
                    recovered = recover()
                    if recovered is not None:
                        return recovered
        if connection_failed and method == "DELETE" and item_write and response.status_code == 404:
            if parts[1] not in getattr(self, "_non_media_item_ids", set()):
                self._invalidate_persistent_catalogs()
            return None
        if response.status_code >= 400:
            detail = (getattr(response, "text", "") or "").strip().replace("\n", " ")[:300]
            raise Failed(f"{self.server.type_label} Error: {method} {path} returned {response.status_code}{f': {detail}' if detail else ''}")
        non_media = parts[0] == "Items" and len(parts) > 1 and parts[1] in getattr(self, "_non_media_item_ids", set())
        if method not in ("GET", "HEAD") and parts[0] in ("Items", "Videos", "Users", "UserItems", "Library") and not non_media:
            image_write = parts[0] == "Items" and len(parts) >= 3 and parts[2] in ("Images", "RemoteImages")
            user_item_id = parts[1] if parts[0] == "UserItems" and len(parts) == 3 and parts[2] == "UserData" else parts[3] if parts[0] == "Users" and len(parts) == 5 and parts[2] == "Items" and parts[4] == "UserData" else None
            metadata_write = method == "POST" and item_write and isinstance(json_body, dict)
            user_write = method == "POST" and user_item_id is not None and isinstance(json_body, dict)
            if image_write or metadata_write or user_write:
                item_id = user_item_id if user_write else parts[1]
                for cache, scope in getattr(self, "_persistent_catalog_caches", {}).values():
                    if image_write:
                        cache.delete_native_response(scope, f"item:{item_id}")
                    else:
                        patch: dict[str, Any] = {"UserData": json_body} if user_write else dict(json_body or {})
                        pending = getattr(self, "_pending_cache_patches", None)
                        if pending is None:
                            cache.patch_native_item(scope, item_id, patch)
                        else:
                            entry = pending.setdefault((id(cache), scope), (cache, {}))[1]
                            previous = entry.setdefault(str(item_id), {})
                            if "UserData" in patch:
                                patch = {**patch, "UserData": {**(previous.get("UserData") or {}), **patch["UserData"]}}
                            previous.update(patch)
                            if getattr(self, "_batch_overlay_removal", False) and len(entry) >= 100:
                                self._flush_cache_patches()
            else:
                self._invalidate_persistent_catalogs()
        if response.status_code == 204 or not response.content:
            return None
        if response.content[:1] in (b"{", b"["):
            try:
                payload = response.json()
                records = [payload, *(payload.get("Items") or [])] if isinstance(payload, dict) else payload if isinstance(payload, list) else []
                for record in records:
                    if isinstance(record, dict) and record.get("Type") in ("BoxSet", "Playlist") and record.get("Id"):
                        vars(self).setdefault("_non_media_item_ids", set()).add(str(record["Id"]))
                        if record.get("Type") == "BoxSet":
                            vars(self).setdefault("_collection_item_ids", set()).add(str(record["Id"]))
                return payload
            except ValueError as error:
                raise Failed(f"{self.server.type_label} Error: {method} {path} did not return JSON") from error
        return None

    def ensure_user(self):
        if self.user_id:
            return self.user_id
        users = self.request("GET", "/Users") or []
        admins = [user for user in users if (user.get("Policy") or {}).get("IsAdministrator")]
        chosen = (admins or users or [None])[0]
        if not chosen or not chosen.get("Id"):
            raise Failed(f"{self.server.type_label} Error: No user found. Set user under media_servers")
        self.user_id = chosen["Id"]
        self.server.user_id = self.user_id
        return self.user_id

    def virtual_folders(self):
        return self.request("GET", "/Library/VirtualFolders") or []

    def server_info(self):
        data = self.request("GET", "/System/Info") or {}
        os_name = data.get("OperatingSystemDisplayName") or data.get("OperatingSystem")
        if os_name in ("Unix", "Linux", "Windows"):
            os_name = data.get("OperatingSystem") or os_name
        return {"name": data.get("ServerName"), "version": data.get("Version"), "os": os_name, "os_version": data.get("OperatingSystemVersion")}

    def items(self, params, limit=None, one_page=False, progress=None, page_cache=None):
        self.ensure_user()
        query = {"userId": self.user_id, "fields": ITEM_FIELDS, "recursive": "true", "enableUserData": "true"}
        if self.server.type_name == "jellyfin":
            # Jellyfin's "Group movies/shows into collections" display settings otherwise replace grouped items with their BoxSet (#4138).
            query["collapseBoxSetItems"] = "false"
        query.update({key: value for key, value in (params or {}).items() if value is not None})
        # Series DTOs can require per-show episode/user aggregation. Keep rich
        # series pages below gateway/read timeouts even in modest libraries.
        default_page_size = 20 if "Series" in str(query.get("includeItemTypes", "")).split(",") else 200
        page_size = int(limit or query.get("limit") or default_page_size)
        start = int(query.get("startIndex") or 0)
        query.pop("limit", None)
        query.pop("startIndex", None)
        rows = []
        while True:
            query["startIndex"] = start
            query["limit"] = page_size
            resource = f"{page_cache[2]}:{start}:{page_size}" if page_cache else None
            data = page_cache[0].query_native_response(page_cache[1], resource) if page_cache else None
            if not isinstance(data, dict):
                data = self.request("GET", "/Items", params=dict(query)) or {}
                if page_cache and isinstance(data.get("Items"), list):
                    page_cache[0].update_native_response(page_cache[1], resource, data)
            else:
                logger.trace(f"{self.server.type_label} Cache: reused /Items page at {start} (limit {page_size})")
            batch = data.get("Items") or []
            if one_page:
                return batch
            rows.extend(batch)
            total = data.get("TotalRecordCount", start + len(batch))
            start += len(batch)
            if progress is not None:
                progress(len(rows), total)
            if not batch or start >= total or (limit and len(rows) >= limit):
                return rows[:limit] if limit else rows

    def get_item(self, item_id):
        if self.server.type_name == "jellyfin" and str(item_id) in getattr(self, "_collection_item_ids", set()):
            return self.get_collection_item(item_id, fields=ITEM_FIELDS)
        if self.server.type_name == "emby":
            user_id = self.ensure_user()
            return self.request("GET", f"/Users/{_path_id(user_id)}/Items/{_path_id(item_id)}") or {}
        params = {"userId": self.user_id} if self.user_id else None
        return self.request("GET", f"/Items/{_path_id(item_id)}", params=params) or {}

    def get_collection_item(self, item_id, fields=COLLECTION_FIELDS):
        if self.server.type_name != "jellyfin":
            return self.get_item(item_id)
        # The single-item endpoint aggregates playback state for box sets.
        # Use an ID-filtered listing so Jellyfin can skip that expensive work.
        rows = self.items({"ids": str(item_id), "fields": fields, "enableUserData": "false"}, limit=1)
        if not rows:
            raise util.CollectionNotFound(f"{self.server.type_label} Error: Collection {item_id} not found")
        return rows[0]

    def update_item(self, item_id, fields, current=None):
        queue = getattr(self, "_metadata_write_queue", None)
        if queue is not None:
            entry = queue.setdefault(str(item_id), {})
            current = {**(entry.get("metadata") or current or self.get_item(item_id)), **fields}
            current["Id"] = str(item_id)
            entry["metadata"] = current
            return current
        current = self.get_item(item_id)
        current.update(fields)
        current["Id"] = str(item_id)
        self.request("POST", f"/Items/{_path_id(item_id)}", json_body=_item_update_body(current))
        return current

    def update_user_data(self, item_id, fields, current=None):
        self.ensure_user()
        if self.server.type_name == "jellyfin" and "Rating" in fields and fields["Rating"] is None:
            raise Failed("Jellyfin Error: Clearing numeric personal ratings is not supported; the server ignores null Rating values")
        queue = getattr(self, "_metadata_write_queue", None)
        if queue is not None:
            entry = queue.setdefault(str(item_id), {})
            if current is None:
                current = entry.get("metadata", {}).get("UserData")
                if current is None:
                    current = self.get_item(item_id).get("UserData") or {}
            current = {**(entry.get("user") or current), **fields}
            entry["user"] = current
            return current
        current = dict((self.get_item(item_id).get("UserData") or {}))
        current.update(fields)
        if self.server.type_name == "emby":
            self.request("POST", f"/Users/{_path_id(self.user_id)}/Items/{_path_id(item_id)}/UserData", json_body=current)
        else:
            self.request("POST", f"/UserItems/{_path_id(item_id)}/UserData", params={"userId": self.user_id}, json_body=current)
        return current

    def _flush_cache_patches(self):
        pending = self._pending_cache_patches or {}
        self._pending_cache_patches = {}
        for (_cache_id, scope), (cache, updates) in pending.items():
            cache.patch_native_items(scope, updates)

    @contextmanager
    def batch_overlay_removal(self):
        # Keep server writes synchronous so backups are only deleted after
        # restoration succeeds, while amortizing catalog serialization.
        if getattr(self, "_pending_cache_patches", None) is not None:
            yield
            return
        self._pending_cache_patches = {}
        self._batch_overlay_removal = True
        try:
            yield
        finally:
            try:
                self._flush_cache_patches()
            finally:
                self._pending_cache_patches = None
                self._batch_overlay_removal = False

    @contextmanager
    def batch_metadata_updates(self):
        if getattr(self, "_metadata_write_queue", None) is not None:
            raise Failed(f"{self.server.type_label} Error: Metadata update batch is already active")
        self._metadata_write_queue = {}
        try:
            yield
            queue = self._metadata_write_queue
            self._metadata_write_queue = None
            self._pending_cache_patches = {}
            total = len(queue)
            started = last_progress = time.monotonic()
            failures = 0
            logger.info(f"{self.server.type_label} Metadata Updates: applying {total} items sequentially (combined fields per item)")
            try:
                for index, (item_id, edits) in enumerate(queue.items(), 1):
                    for kind in ("metadata", "user"):
                        if kind not in edits:
                            continue
                        payload = edits[kind]
                        try:
                            if kind == "metadata":
                                self.request("POST", f"/Items/{_path_id(item_id)}", json_body=_item_update_body(payload))
                            elif self.server.type_name == "emby":
                                self.request("POST", f"/Users/{_path_id(self.ensure_user())}/Items/{_path_id(item_id)}/UserData", json_body=payload)
                            else:
                                self.request("POST", f"/UserItems/{_path_id(item_id)}/UserData", params={"userId": self.ensure_user()}, json_body=payload)
                        except Failed as error:
                            failures += 1
                            logger.error(f"{self.server.type_label} Metadata Error: {item_id}: {error}")
                    now = time.monotonic()
                    if index % 100 == 0 or index == total:
                        self._flush_cache_patches()
                    if index % 100 == 0 or now - last_progress >= 10 or index == total:
                        elapsed = now - started
                        logger.info(f"{self.server.type_label} Metadata Updates: {index}/{total} items | {elapsed:.1f}s | {failures} failed requests")
                        last_progress = now
            finally:
                try:
                    self._flush_cache_patches()
                finally:
                    self._pending_cache_patches = None
        finally:
            self._metadata_write_queue = None

    def split_versions(self, item_id):
        self.request("DELETE", f"/Videos/{_path_id(item_id)}/AlternateSources", retry_safe=True)

    def refresh_item(self, item_id):
        self.request("POST", f"/Items/{_path_id(item_id)}/Refresh", params={"metadataRefreshMode": "FullRefresh", "imageRefreshMode": "FullRefresh"})

    def delete_item(self, item_id):
        self.request("DELETE", f"/Items/{_path_id(item_id)}")

    def create_collection(self, name, item_ids=None, parent_id=None):
        ids = list(item_ids or [])
        params = {"name": name}
        if self.server.type_name == "jellyfin":
            params["isLocked"] = "true"
        if parent_id:
            params["parentId"] = parent_id
        if ids:
            params["ids"] = ",".join(str(item_id) for item_id in ids[:COLLECTION_BATCH_SIZE])

        def recover():
            matches = [row for row in self.items({"includeItemTypes": "BoxSet", "searchTerm": name}) if str(row.get("Name", "")).casefold() == name.casefold() and row.get("Id")]
            if len(matches) > 1:
                raise Failed(f"{self.server.type_label} Error: Collection creation response was lost and multiple collections match '{name}'; cannot safely recover")
            if matches:
                logger.warning(f"{self.server.type_label} Warning: Recovered collection '{name}' after a lost creation response")
                return {"Id": matches[0]["Id"]}
            return None

        created = self.request("POST", "/Collections", params=params, recover=recover) or {}
        if len(ids) > COLLECTION_BATCH_SIZE:
            if not created.get("Id"):
                raise Failed(f"{self.server.type_label} Error: Collection creation returned no ID for remaining members")
            self.add_collection_items(created["Id"], ids[COLLECTION_BATCH_SIZE:])
        return created

    def add_collection_items(self, collection_id, item_ids):
        self._change_collection_items("POST", collection_id, item_ids)

    def remove_collection_items(self, collection_id, item_ids):
        self._change_collection_items("DELETE", collection_id, item_ids)

    def _change_collection_items(self, method, collection_id, item_ids):
        ids = list(item_ids)
        for start in range(0, len(ids), COLLECTION_BATCH_SIZE):
            self.request(method, f"/Collections/{_path_id(collection_id)}/Items", params={"ids": ",".join(str(item_id) for item_id in ids[start : start + COLLECTION_BATCH_SIZE])})

    def create_playlist(self, name, item_ids=None):
        self.ensure_user()
        params = {"name": name, "userId": self.user_id}
        if item_ids:
            params["ids"] = ",".join(str(item_id) for item_id in item_ids)
        return self.request("POST", "/Playlists", params=params) or {}

    def add_playlist_items(self, playlist_id, item_ids):
        self.ensure_user()
        self.request("POST", f"/Playlists/{_path_id(playlist_id)}/Items", params={"ids": ",".join(str(item_id) for item_id in item_ids), "userId": self.user_id})

    def playlist_entries(self, playlist_id):
        self.ensure_user()
        data = self.request("GET", f"/Playlists/{_path_id(playlist_id)}/Items", params={"userId": self.user_id, "fields": ITEM_FIELDS}) or {}
        return data.get("Items") or []

    def remove_playlist_entries(self, playlist_id, entry_ids):
        self.request("DELETE", f"/Playlists/{_path_id(playlist_id)}/Items", params={"entryIds": ",".join(str(entry_id) for entry_id in entry_ids)})

    def upload_image(self, item_id, image_type, content, content_type):
        # Both servers decode the request body from base64 before reading the image.
        self.request("POST", f"/Items/{_path_id(item_id)}/Images/{image_type}", data=base64.b64encode(content), headers={"Content-Type": content_type}, retry_safe=image_type in ("Primary", "Logo", "Banner", "Thumb"))

    def download_remote_image(self, item_id, image_type, image_url):
        recover = None
        if image_type == "Backdrop":

            def snapshot():
                images = self.request("GET", f"/Items/{_path_id(item_id)}/Images")
                if not isinstance(images, list) or any(not isinstance(image, dict) or not image.get("ImageType") for image in images):
                    raise Failed(f"{self.server.type_label} Error: Cannot verify backdrop images for item {item_id}; download not retried")
                return sorted(json.dumps(image, sort_keys=True) for image in images if image["ImageType"] == "Backdrop")

            before = snapshot()

            def recover_backdrop():
                if snapshot() != before:
                    # The list cannot prove that this particular URL succeeded
                    # (another client may have changed it). Never append again.
                    raise Failed(f"{self.server.type_label} Error: Backdrop images changed after interrupted download for item {item_id}; result uncertain, download not retried to avoid duplicates")
                return None

            recover = recover_backdrop

        self.request("POST", f"/Items/{_path_id(item_id)}/RemoteImages/Download", params={"type": image_type, "imageUrl": image_url}, retry_safe=image_type in ("Primary", "Logo", "Banner", "Thumb"), recover=recover)


class _Tag:
    def __init__(self, tag):
        self.tag = tag


class MediaBrowserItem(NativeItemMetadata):
    library: "MediaBrowser"

    def split(self):
        return self.library.split_item_versions(self)

    def __init__(self, data, library):
        self.library = library
        self.data = {}
        self.apply(data or {})

    def apply(self, data):
        if data:
            self.data.update(data)
        self.ratingKey = self.data.get("Id")
        self.key = self.ratingKey
        self.title = self.data.get("Name") or ""
        self.year = self.data.get("ProductionYear")
        runtime_ticks = self.data.get("RunTimeTicks")
        self.duration = runtime_ticks // 10000 if isinstance(runtime_ticks, (int, float)) else None
        raw_type = str(self.data.get("Type") or "")
        self.type = ITEM_TYPES.get(raw_type, raw_type.lower())
        self.guid = f"{self.library.server.type_name}://{self.ratingKey}"
        self.summary = self.data.get("Overview") or ""
        self.titleSort = self.data.get("ForcedSortName") or self.data.get("SortName") or self.title
        self.contentRating = self.data.get("OfficialRating")
        self.userRating = (self.data.get("UserData") or {}).get("Rating")
        self.audienceRating = self.data.get("CommunityRating")
        self.rating = browser_rating_value(self.library, self, f"{self.library.server.type_name}_critic")
        providers = self.data.get("ProviderIds") or {}
        self.tmdb_id = _numeric_id(_provider(providers, "Tmdb", "TMDb", "tmdb"))
        self.tvdb_id = _numeric_id(_provider(providers, "Tvdb", "TVDb", "tvdb"))
        self.imdb_id = util.normalize_imdb_id(_provider(providers, "Imdb", "IMDb", "imdb"))
        self.genres = list(self.data.get("Genres") or [])
        self.studios = [str(studio["Name"]) for studio in (self.data.get("Studios") or []) if isinstance(studio, dict) and studio.get("Name")]
        self.tags = list(self.data.get("Tags") or [tag.get("Name") if isinstance(tag, dict) else tag for tag in self.data.get("TagItems") or []])
        for role, types in {"actors": {"actor", "gueststar"}, "directors": {"director"}, "writers": {"writer"}, "producers": {"producer", "executiveproducer"}}.items():
            people = []
            seen = set()
            for person in self.data.get("People") or []:
                if not isinstance(person, dict) or str(person.get("Type") or "").replace(" ", "").casefold() not in types:
                    continue
                name = str(person.get("Name") or "").strip()
                if name and name.casefold() not in seen:
                    seen.add(name.casefold())
                    people.append(SimpleNamespace(id=person.get("Id") or f"name:{name.casefold()}", tag=name))
            setattr(self, role, people)
        self.childCount = self.data.get("ChildCount") or self.data.get("RecursiveItemCount") or 0
        self.smart = False
        self.collectionMode = -1
        self.collectionSort = {"PremiereDate": 0, "SortName": 1, CUSTOM_DISPLAY_ORDER: 2}.get(self.data.get("DisplayOrder") or "", -1)
        self.locations = [source["Path"] for source in self.data.get("MediaSources") or [] if source.get("Path")] or ([self.data["Path"]] if self.data.get("Path") else [])
        self.posterUrl = self.library.find_poster_url(self)
        self.thumb = self.posterUrl

    def seasons(self):
        return self.library.list_children(self, "Season")

    def episodes(self):
        return self.library.list_children(self, "Episode")

    def editSummary(self, summary):
        self.library.client.update_item(self.ratingKey, {"Overview": summary})
        self.summary = summary

    def editSortTitle(self, sort_title):
        fields = {"ForcedSortName": sort_title}
        if self.library.server.type_name == "emby":
            # Emby's editor writes both; retaining an empty/stale forced value
            # can otherwise override the new SortName during the update.
            fields["SortName"] = sort_title
            fields["LockedFields"] = list(dict.fromkeys([*(self.data.get("LockedFields") or []), "SortName"]))
        self.data.update(self.library.client.update_item(self.ratingKey, fields))
        self.titleSort = sort_title
        if self.library.server.type_name == "emby":
            stored = self.library.client.get_item(self.ratingKey)
            actual = stored.get("ForcedSortName") or stored.get("SortName")
            self.apply(stored)

            def sort_key(value):
                return "".join(character for character in unicodedata.normalize("NFD", value) if not unicodedata.combining(character)).casefold()

            if not isinstance(actual, str) or sort_key(actual) != sort_key(sort_title):
                raise Failed(f"Emby Error: Sort title for '{self.title}' was not retained: requested '{sort_title}', server returned '{actual}'")

    def editContentRating(self, rating):
        self.library.client.update_item(self.ratingKey, {"OfficialRating": rating})
        self.contentRating = rating

    def editTitle(self, title):
        self.apply(self.library.client.update_item(self.ratingKey, {"Name": title}))


class MediaBrowserCollection(MediaBrowserItem):
    def apply(self, data):
        super().apply(data)
        # With collection_scope: library, this library's collections are named "<name> (<library>)" on the server, but Kometa matches, reports and
        # compares them by the configured name.
        library = self.library
        if getattr(library, "collection_scope", None) == "library" and library._collection_owner(self) == str(library.library_id):
            suffix = library._library_suffix()
            if self.title.endswith(suffix):
                self.title = self.title[: -len(suffix)]

    @property
    def childCount(self):
        """The number of items in the collection; with ``collection_scope: shared``, only the running library's items (#3920).

        The builder's ``minimum_items`` check and the ``delete_collections`` ``less`` condition read this, so they count what this library manages.
        """
        library = self.library
        if getattr(library, "collection_scope", None) != "shared" or not self.ratingKey:
            return self._server_child_count
        if getattr(self, "_library_child_count", None) is None:
            self._library_child_count = len(library._library_member_ids(library._collection_member_rows(self)))
        return self._library_child_count

    @childCount.setter
    def childCount(self, value):
        self._server_child_count = value
        self._library_child_count = None


class MediaBrowserPlaylist(MediaBrowserItem):
    def addItems(self, items):
        self.library.require(Capability.ADD_PLAYLIST_ITEMS)
        self.library.client.add_playlist_items(self.ratingKey, [_item_id(item) for item in items])

    def removeItems(self, items):
        self.library.require(Capability.REMOVE_PLAYLIST_ITEMS)
        wanted = {_item_id(item) for item in items}
        entry_ids = []
        for entry in self.library.client.playlist_entries(self.ratingKey):
            if entry.get("Id") in wanted or entry.get("PlaylistItemId") in wanted:
                entry_ids.append(entry.get("PlaylistItemId") or entry.get("Id"))
        if entry_ids:
            self.library.client.remove_playlist_entries(self.ratingKey, entry_ids)


class MediaBrowser(Library):
    server: JellyfinMediaServer | EmbyMediaServer

    server_class = JellyfinMediaServer
    overlay_backup_fallback = True
    overlay_requires_fresh_metadata = True

    def __init__(self, config, params, client=None):
        super().__init__(config, params)
        server = self.server
        if not isinstance(server, self.server_class):
            raise Failed(f"{self.server_class.type_label} Error: Library is not connected to a {self.server_class.type_label} server")
        self.url = server.url
        self.token = server.token
        self.timeout = server.timeout
        logger.secret(self.url)
        logger.secret(self.token)
        self.client = client or MediaBrowserClient(server)
        self.session = self.client.session
        self.client.ensure_user()
        record = select_library(self.client.virtual_folders(), params["name"], server.type_label)
        self.library_record = record
        self.library_id = record.get("ItemId")
        self.type = kometa_library_type(record.get("CollectionType"), server.type_label)
        self.is_movie = self.type == "Movie"
        self.is_show = self.type == "Show"
        self.is_music = False
        self.is_other = False
        self.Plex = _BrowserSection(self.type.lower(), "en", self.library_id, record.get("Name"), server.type_label)
        self.agent = server.type_name
        self.scanner = server.type_name
        self._all_items = []
        self.users = []
        log_server_connection(logger, server, self.client.server_info)
        logger.info(f"Connected to library {params['name']}")
        logger.info(f"Type: {self.type}")

    def _server(self) -> JellyfinMediaServer:
        server = self.server
        if not isinstance(server, JellyfinMediaServer):
            raise Failed(f"{self.server_class.type_label} Error: Library is not connected to a {self.server_class.type_label} server")
        return server

    def notify(self, text, collection=None, critical=True):
        self.config.notify(text, server=self._server().display_name, library=self.name, collection=collection, critical=critical)

    def notify_delete(self, message, playlist=False):
        self.config.notify_delete(message, server=self._server().display_name, library=self.name)

    def _image_type(self, image_type, poster=True):
        if image_type in IMAGE_TYPES:
            return IMAGE_TYPES[image_type]
        if poster and image_type in (None, "poster"):
            return "Primary"
        raise Failed(f"{self._server().type_label} Error: Image type {image_type or 'banner'} is not supported")

    def _apply_image(self, item, image_type, image, url=False):
        item_id = _item_id(item)
        location = image.location if hasattr(image, "location") and hasattr(image, "is_url") else image
        remote = image.is_url if hasattr(image, "is_url") and hasattr(image, "location") else url
        if not remote and isinstance(location, str) and location.startswith(("http://", "https://")):
            remote = True
        if remote:
            if not isinstance(location, str) or not location.startswith(("http://", "https://")):
                raise Failed(f"{self._server().type_label} Error: Image URL is missing")
            self.client.download_remote_image(item_id, image_type, location)
            return
        path = os.fspath(location)
        if not os.path.isfile(path):
            raise Failed(f"{self._server().type_label} Error: Image file not found: {path}")
        content_type = CONTENT_TYPES.get(os.path.splitext(path)[1].lower(), "image/jpeg")
        with open(path, "rb") as handle:
            self.client.upload_image(item_id, image_type, handle.read(), content_type)

    def poster_cache_is_valid(self, item):
        return bool((item.data.get("ImageTags") or {}).get("Primary"))

    def _upload_image(self, item, image):
        self.require(Capability.UPLOAD_OVERLAY)
        if image.is_poster:
            image_type = "Primary"
        elif image.is_background:
            image_type = "Backdrop"
        elif image.is_logo:
            image_type = "Logo"
        else:
            raise Failed(f"{self._server().type_label} Error: This overlay image is not supported")
        self._apply_image(item, image_type, image)
        return True

    def upload_poster(self, item, image, url=False):
        self.require(Capability.UPLOAD_POSTER)
        self._apply_image(item, "Primary", image, url=url)
        return True

    def upload_background(self, item, image, url=False):
        self.require(Capability.UPLOAD_BACKDROP)
        self._apply_image(item, "Backdrop", image, url=url)
        return True

    def upload_logo(self, item, image, url=False):
        self.require(Capability.UPLOAD_LOGO)
        self._apply_image(item, "Logo", image, url=url)
        return True

    def get_server_image(self, item, image_type="poster"):
        kind = self._image_type(image_type)
        result = self.client.request("GET", f"/Items/{_path_id(_item_id(item))}/RemoteImages", params={"type": kind, "limit": 20})
        choices = (result.get("Images") or []) if isinstance(result, dict) else []
        return next((entry["Url"] for entry in choices if entry.get("Url") and entry.get("Type", kind) == kind), None)

    def image_update(self, item, image, tmdb=None, title=None, poster=True, image_type=None):
        image_type = image_type or ("poster" if poster else "background")
        display_type = {"poster": "Poster", "background": "Background", "backdrop": "Background", "logo": "Logo", "banner": "Banner", "square_art": "Square Art"}.get(image_type, str(image_type).replace("_", " ").title())
        text = f"{f'{title} ' if title else ''}{display_type}"
        if image is None and isinstance(tmdb, tuple) and tmdb[0] in ("lock", "unlock"):
            action = "Lock" if tmdb[0] == "lock" else "Unlock"
            logger.warning(f"{text} | {action} Not Supported")
            return action, self._server().type_label, "Failed"
        kind = self._image_type(image_type, poster=poster)
        capability = {"Primary": Capability.UPLOAD_POSTER, "Backdrop": Capability.UPLOAD_BACKDROP, "Logo": Capability.UPLOAD_LOGO, "Banner": Capability.UPLOAD_BANNER, "Thumb": Capability.UPLOAD_BANNER}[kind]
        self.require(capability)
        source = "URL"
        candidate = tmdb
        if image is not None:
            source = "URL" if (getattr(image, "is_url", False) or (isinstance(image, str) and str(image).startswith(("http://", "https://")))) else "Assets"
            candidate = image
        elif isinstance(tmdb, tuple):
            source = {"tmdb": "TMDb", "tvdb": "TVDb", "trakt": "Trakt"}.get(tmdb[0], str(tmdb[0] or "URL"))
            candidate = tmdb[1]
        if image is None and isinstance(tmdb, tuple) and tmdb[0] in ("server", "plex"):
            source = self._server().type_label
            candidate = tmdb[1] or self.get_server_image(item, image_type=image_type)
        if candidate is None or (isinstance(candidate, str) and not candidate):
            logger.warning(f"{text} | No Image URL")
            return "Reset", source, "Missing"
        self._apply_image(item, kind, candidate)
        if kind == "Primary":
            self.record_poster_reset(item)
        logger.info(f"{text} | Set from {source}")
        return "Reset", source, "Updated"

    def batch_metadata_updates(self):
        return self.client.batch_metadata_updates()

    def batch_overlay_removal(self):
        return self.client.batch_overlay_removal()

    def reload(self, item, force=False, exclude_elements=None):
        # Plex XML element exclusions do not apply to native JSON item reads.
        cached = getattr(self, "_search_details", {}).get(item.ratingKey)
        if cached is not None and not force:
            item.apply(cached.data)
            return item
        self.require(Capability.RELOAD_ITEM_FORCE if force else Capability.RELOAD_ITEM)
        item.apply(self.client.get_collection_item(item.ratingKey) if isinstance(item, MediaBrowserCollection) else self._item_detail(item.ratingKey, force=force))
        vars(self).setdefault("_media_details_loaded", set()).add(item.ratingKey)
        vars(self).setdefault("_search_details", {})[item.ratingKey] = item
        return item

    def item_reload(self, item, exclude_elements=None):
        return self.reload(item)

    def bulk_reload(self, items, force=False):
        for item in items:
            self.reload(item, force=force)

    def refresh_overlay_poster(self, item):
        # Image uploads return no identity. Read the new Primary tag before
        # the overlay engine saves its poster comparison record.
        self.reload(item, force=True)
        vars(self).setdefault("_reset_posters", set()).discard(str(item.ratingKey))

    def get_legacy_overlay_labels(self):
        # Plex's historical '<name> Overlay' labels are not MediaBrowser tags.
        return []

    def batch_add_label(self, items, label):
        failures = 0
        for item in items:
            if label not in item.tags:
                try:
                    self.edit_tags("label", item, add_tags=[label], do_print=False)
                except Failed as error:
                    failures += 1
                    logger.error(f"{self.server.type_label} Error: Could not add the {label} label to {self.get_item_display_title(item)}: {error}")
        if failures:
            logger.warning(f"{self.server.type_label} Warning: {failures} items didn't get the {label} label")

    def get_item_display_title(self, item, sort=False):
        title = item.titleSort if sort else item.title
        if item.type == "season":
            series = item.data.get("SeriesName") or ""
            number = item.data.get("IndexNumber")
            return f"{series} Season {number}".strip() if number is not None else f"{series} {title}".strip()
        if item.type == "episode":
            series = item.data.get("SeriesName") or ""
            season = item.data.get("ParentIndexNumber") or 0
            episode = item.data.get("IndexNumber") or 0
            return f"{series} S{season:02}E{episode:02}".strip()
        return title

    def edit_tags(self, attr, obj, add_tags=None, remove_tags=None, sync_tags=None, do_print=True, locked=True, is_locked=None):
        field = TAG_FIELDS.get(attr)
        if field is None:
            logger.warning(f"{self._server().type_label} Warning: Metadata attribute {attr} is not supported; skipping")
            return
        self.require(Capability.SYNC_TAGS if sync_tags is not None else Capability.ADD_TAG if add_tags else Capability.REMOVE_TAG)
        current = list(getattr(obj, "tags" if field == "Tags" else "genres" if field == "Genres" else "studios", None) or [])
        if sync_tags is not None:
            updated = list(sync_tags)
        else:
            updated = [tag for tag in current if tag not in (remove_tags or [])]
            updated.extend(tag for tag in (add_tags or []) if tag not in updated)
        payload = {"Studios": [{"Name": name} for name in updated]} if field == "Studios" else {field: updated}
        if field == "Tags" and self.server.type_name == "emby":
            payload["TagItems"] = updated
        if locked and field in LOCK_FIELDS:
            locked_fields = list(obj.data.get("LockedFields") or [])
            if LOCK_FIELDS[field] not in locked_fields:
                locked_fields.append(LOCK_FIELDS[field])
            payload["LockedFields"] = locked_fields
        self.client.update_item(obj.ratingKey, payload)
        obj.data.update(payload)
        if field == "Tags":
            obj.tags = updated
        elif field == "Genres":
            obj.genres = updated
        else:
            obj.studios = updated
        display = ", ".join(updated)
        if do_print and display:
            logger.info(display)
        return display

    def item_labels(self, item):
        self.require(Capability.GET_ITEM_LABELS)
        return [_Tag(tag) for tag in (getattr(item, "tags", None) or [])]

    def find_poster_url(self, item):
        tags = item.data.get("ImageTags") or {}
        if not tags.get("Primary"):
            return None
        return f"{self.url}/Items/{item.ratingKey}/Images/Primary?tag={quote(str(tags['Primary']))}"

    def overlay_poster_location(self, item):
        poster = self.find_poster_url(item)
        return f"mediabrowser-artwork-v1:{poster}" if poster else None

    def item_posters(self, item, providers=None):
        if providers == []:
            poster = self.find_poster_url(item)
            if not poster:
                return None
            if str(item.ratingKey) in vars(self).get("_reset_posters", set()):
                return poster
            cache = getattr(self.config, "Cache", None)
            table = getattr(self, "image_table_name", None)
            if cache and table:
                previous, compare = cache.query_overlay_poster(item.ratingKey, f"{table}_overlays")
                identity = self.overlay_poster_location(item)
                if previous and not previous.startswith("mediabrowser-artwork-v1:"):
                    # Nightly recorded the pre-upload tag. Adopt the current tag
                    # without downloading artwork that may already be overlaid.
                    cache.update_overlay_poster(item.ratingKey, f"{table}_overlays", identity, compare)
                    return None
                if previous and previous != identity:
                    return poster
            return None
        poster = self._original_poster_url(item, providers)
        if not poster and (providers is None or "plex" in providers):
            # The current poster is only an original if it doesn't carry Kometa's overlay marker.
            current = self.find_poster_url(item)
            if current:
                try:
                    self.check_image_for_overlay(current, os.path.join(self.overlay_backup, "temp"), remove=True)
                    poster = current
                except Failed as e:
                    logger.trace(e)
        if not poster:
            raise Failed(f"{self.server.type_label} Error: No poster without overlays found on {self.server.type_label} or TMDb")
        return poster

    def overlay_bitrates(self, item):
        rates = []
        for source in item.media_sources() or []:
            value = source.get("Bitrate")
            if value is None or isinstance(value, bool):
                continue
            try:
                rates.append(float(value) / 1000)
            except (TypeError, ValueError):
                continue
        return rates

    def overlay_version_count(self, item):
        sources = item.media_sources()
        return len(sources) if sources is not None else None

    def split_item_versions(self, item):
        if item.type not in ("movie", "episode", "video"):
            raise Failed(f"{self.server.type_label} Error: Version splitting is not supported for {item.type}")
        self.reload(item, force=True)
        sources = item.data.get("MediaSources")
        if not isinstance(sources, list) or len(sources) < 2:
            logger.info(f"{item.title} | No alternate versions to split; skipping")
            return False
        self.client.split_versions(item.ratingKey)
        self._all_items = []
        for name in ("_search_details", "_media_details_loaded", "_collection_search_memberships", "_catalog_items_by_type", "_filter_episode_indexes", "_filter_episode_children_cache"):
            vars(self).pop(name, None)
        self.filter_attr_cache.clear()

    def get_tmdb_episode(self, item, show_tmdb_id):
        if item.tmdb_id:
            try:
                return self.config.TMDb.get_episode_by_id(show_tmdb_id, item.tmdb_id)
            except Failed:
                logger.debug(f"TMDb Episode ID {item.tmdb_id} was not found for show {show_tmdb_id}; using positional lookup")
        return self.config.TMDb.get_episode(show_tmdb_id, item.seasonNumber, item.episodeNumber)

    def fetch_overlay_value(self, item, variable_name):
        source = variable_name.removesuffix("_rating")
        if source in BROWSER_RATING_FIELDS:
            return browser_rating_value(self, item, source)
        return super().fetch_overlay_value(item, variable_name)

    def _persistent_catalog_cache(self):
        from modules.cache import Cache

        cache = getattr(getattr(self, "config", None), "Cache", None)
        if not isinstance(cache, Cache):
            return None, None
        user_id = self.client.ensure_user()
        principal = hashlib.sha256(str(self.server.token).encode()).hexdigest()
        scope = json.dumps(["browser_catalog_v1", self.server.type_name, self.client.base, principal, user_id, self.library_id])
        registrations = self.client.__dict__.setdefault("_persistent_catalog_caches", {})
        registrations[(id(cache), scope)] = (cache, scope)
        return cache, scope

    def _item_detail(self, item_id, force=False):
        cache, scope = self._persistent_catalog_cache()
        resource = f"item:{item_id}"
        detail = cache.query_native_response(scope, resource) if cache and not force else None
        if not isinstance(detail, dict):
            detail = self.client.get_item(item_id)
            if cache and isinstance(detail, dict):
                cache.update_native_response(scope, resource, detail)
        return detail

    def get_all(self, builder_level=None, load=False, ignore_schedule_scope=False, target_keys=None):
        self.require(Capability.GET_ALL_ITEMS)
        if target_keys is not None:
            return [self.fetch_item(key) for key in target_keys]
        include = _include_type(self, builder_level)
        label = "Shows" if include == "Series" else f"{include}s"
        catalogs = vars(self).setdefault("_catalog_items_by_type", {})
        if load:
            vars(self).pop("_filter_episode_indexes", None)
            vars(self).pop("_filter_episode_children_cache", None)
        if load and not builder_level:
            catalogs.clear()
        if not load and include in catalogs:
            return list(catalogs[include])
        if not builder_level and self._all_items and not load:
            catalogs[include] = list(self._all_items)
            return list(self._all_items)
        cache, scope = self._persistent_catalog_cache()
        resource = f"catalog:{include}"
        rows = cache.query_native_response(scope, resource) if cache and not load else None
        if isinstance(rows, list):
            # Cached metadata is useful across runs, but library membership must
            # come from the server. Counts alone miss same-size replacements.
            current = self.client.items({"parentId": self.library_id, "includeItemTypes": include, "recursive": "true", "fields": "", "enableUserData": "false", "enableImages": "false", "limit": 1000})
            current_by_id = {str(row["Id"]): row for row in current}
            cached_by_id = {str(row["Id"]): row for row in rows}
            added = current_by_id.keys() - cached_by_id.keys()
            removed = cached_by_id.keys() - current_by_id.keys()
            if added or removed:
                logger.info(f"{self.server.type_label} {label} library membership changed; refreshing cached catalog ({len(added)} added, {len(removed)} removed)")
                for action, identities, catalog in (("Added", added, current_by_id), ("Removed", removed, cached_by_id)):
                    for identity in sorted(identities):
                        row = catalog[identity]
                        title = row.get("Name") or "Unknown title"
                        if include == "Episode":
                            series = row.get("SeriesName") or "Unknown show"
                            season = row.get("ParentIndexNumber")
                            episode = row.get("IndexNumber")
                            number = f"S{season:02}E{episode:02}" if season is not None and episode is not None else "Unknown episode number"
                            title = f"{series} {number}: {title}"
                        elif include == "Season":
                            title = f"{row.get('SeriesName') or 'Unknown show'}: {title}"
                        logger.info(f"{action} {include}: {title} [ID: {identity}]")
                if cache:
                    cache.delete_native_response(scope, resource, descendants=True)
                rows = None
        if isinstance(rows, list):
            items = [self._wrap(row) for row in rows]
            catalogs[include] = list(items)
            if not builder_level:
                self._all_items = list(items)
            logger.info(f"Loaded {len(items)} {label} from persistent {self.server.type_label} cache")
            return list(items)
        logger.info(f"Loading All {label} from {self.server.type_label} Library: {self.name}")

        def progress(count, total):
            logger.info(f"Loaded: {count}/{total}")

        page_cache = None
        if cache:
            manifest_resource = f"{resource}:pages"
            # A previous partial scan has no trustworthy membership snapshot.
            # Restart it so removed items cannot survive in checkpoint pages.
            cache.delete_native_response(scope, manifest_resource, descendants=True)
            manifest = {"generation": uuid.uuid4().hex}
            cache.update_native_response(scope, manifest_resource, manifest)
            if load:
                cache.delete_native_response(scope, resource)
            page_cache = (cache, scope, f"{manifest_resource}:{manifest['generation']}")
        rows = self.client.items({"parentId": self.library_id, "includeItemTypes": include, "recursive": "true"}, progress=progress, page_cache=page_cache)
        items = [self._wrap(row) for row in rows]
        if cache:
            cache.update_native_response(scope, resource, rows)
            cache.delete_native_response(scope, manifest_resource, descendants=True)
        logger.info(f"Loaded {len(items)} {label}")
        catalogs[include] = list(items)
        if not builder_level:
            self._all_items = list(items)
        return items

    def get_items_added_since(self, builder_level, cutoff):
        self.require(Capability.SEARCH_ADDED)
        include = _include_type(self, builder_level)
        rows = []
        start = 0
        page_size = 20 if include == "Series" else PAGE_SIZE
        while True:
            batch = self.client.items(
                {"parentId": self.library_id, "includeItemTypes": include, "sortBy": "DateCreated", "sortOrder": "Descending", "startIndex": start, "limit": page_size},
                limit=page_size,
                one_page=True,
            )
            if not batch:
                break
            stop = False
            for row in batch:
                added = _parse_date(row.get("DateCreated"))
                added_cutoff = _as_utc(cutoff)
                if added is not None and added_cutoff is not None and added < added_cutoff:
                    stop = True
                    break
                rows.append(row)
            if stop or len(batch) < page_size:
                break
            start += len(batch)
        logger.info(f"Loaded {len(rows)} {self.type}s Added Since {cutoff.date() if hasattr(cutoff, 'date') else cutoff}")
        return [self._wrap(row) for row in rows]

    def cached_item_subitems(self, item, method_name):
        cache_key = (item.ratingKey, method_name)
        if cache_key not in self.filter_attr_cache:
            method = getattr(item, method_name, None)
            subitems = method() if callable(method) else []
            self.filter_attr_cache[cache_key] = list(subitems) if isinstance(subitems, Iterable) and not isinstance(subitems, (str, bytes)) else []
        return self.filter_attr_cache[cache_key]

    def get_ids(self, item):
        self.require(Capability.GET_PROVIDER_IDS)
        if not item.tmdb_id and not item.tvdb_id and not item.imdb_id:
            item.apply(self._item_detail(item.ratingKey))
        return item.tmdb_id, item.tvdb_id, item.imdb_id

    def list_children(self, item, include_type):
        rows = self.client.items({"parentId": item.ratingKey, "includeItemTypes": include_type, "recursive": "true" if include_type == "Episode" and item.type == "show" else "false"})
        return [self._wrap(row) for row in rows]

    def map_guids(self, items):
        for item in items:
            key = item.ratingKey
            if self.is_movie and item.tmdb_id:
                self.movie_rating_key_map[key] = item.tmdb_id
                _remember(item.tmdb_id, key, self.movie_map)
            if self.is_show and item.tvdb_id:
                self.show_rating_key_map[key] = item.tvdb_id
                _remember(item.tvdb_id, key, self.show_map)
            if item.imdb_id:
                self.imdb_rating_key_map[key] = item.imdb_id
                _remember(item.imdb_id, key, self.imdb_map)
        self.plex_map_levels.update({self.type, self.type.lower()})
        logger.info("")
        logger.info(f"Processed {len(items)} {self.type}s")

    def search(self, title=None, sort=None, maxresults=None, libtype=None, **kwargs):
        self.require(Capability.SEARCH_TITLE if title else Capability.SEARCH_FULL_TEXT)
        params = {"parentId": self.library_id, "recursive": "true", "includeItemTypes": _include_type(self, libtype)}
        if title:
            params["searchTerm"] = title
        if kwargs.get("label") or kwargs.get("labels"):
            self.require(Capability.GET_ITEM_LABELS)
            params["tags"] = kwargs.get("label") or kwargs.get("labels")
        if kwargs.get("genre"):
            params["genres"] = kwargs["genre"]
        if kwargs.get("year"):
            params["years"] = kwargs["year"]
        if kwargs.get("actor"):
            params["person"] = kwargs["actor"]
        predicate = compile_selector({"duplicate": kwargs["duplicate"]}, self.server.type_label) if "duplicate" in kwargs else None
        if predicate is not None:
            params["fields"] = f"{ITEM_FIELDS},MediaSources"
        rows = self.client.items(params, limit=maxresults)
        items = [self._wrap(row) for row in rows]
        if predicate is not None:
            logger.info(f"Checking {len(items)} {self.server.type_label} items for duplicate versions")
            matches = []
            try:
                for index, item in enumerate(items, 1):
                    logger.ghost(f"Checking versions: {index}/{len(items)} {item.title}")
                    if not isinstance(item.data.get("MediaSources"), list):
                        self.reload(item, force=True)
                    if predicate(self._search_metadata(item)):
                        matches.append(item)
            finally:
                logger.exorcise()
            logger.info(f"Version filter matched {len(matches)}/{len(items)} items")
            return matches
        return items

    def fetch_item(self, item):
        if isinstance(item, MediaBrowserItem):
            return self.reload(item)
        return self.reload(self._wrap({"Id": item}))

    def asset_directories(self, item):
        if isinstance(item, (MediaBrowserCollection, MediaBrowserPlaylist)) and self.collection_asset_directory:
            return self.collection_asset_directory
        return self.asset_directory

    def asset_search_paths(self, item, item_dir=None, folder_name=None, asset_directory=None, folders_only=False):
        from modules.plex import Plex

        name = item if isinstance(item, (str, MediaBrowserItem)) else item.title
        return Plex.asset_search_paths(cast("Plex", self), name, item_dir=item_dir, folder_name=folder_name, asset_directory=asset_directory, folders_only=folders_only)

    def find_item_assets(self, item, item_asset_directory=None, asset_directory=None, folder_name=None, read_only=False, listings=None):
        # Reuse the filesystem resolver by title; this makes no Plex requests.
        from modules.plex import Plex

        directories = self.asset_directories(item) if asset_directory is None else asset_directory
        name = item if isinstance(item, (str, MediaBrowserItem)) else item.title
        return Plex.find_item_assets(cast("Plex", self), name, item_asset_directory=item_asset_directory, asset_directory=directories, folder_name=folder_name, read_only=read_only, listings=listings)

    @property
    def collection_scope(self):
        return getattr(self.server, "collection_scope", "shared")

    def _library_member_ids(self, rows):
        """Returns the IDs of the collection members in ``rows`` that belong to this library.

        A Jellyfin or Emby collection can hold items from every library on the server. Movies and shows are matched against this library's items, and
        seasons and episodes by their show, because Jellyfin ignores ``parentId`` when an ``ids`` filter is given.
        """
        own = vars(self).get("_library_item_ids")
        if own is None:
            own = self._library_item_ids = {str(item.ratingKey) for item in self.get_all()}
        return {str(row["Id"]) for row in rows if row.get("Id") and (str(row["Id"]) in own or str(row.get("SeriesId") or "") in own)}

    def _collection_member_rows(self, collection):
        return self.client.items({"parentId": collection.ratingKey, "recursive": "false"})

    def collection_belongs_to_other_libraries(self, collection):
        """With ``collection_scope: shared``, whether every member of ``collection`` is another library's item.

        Library operations such as ``delete_collections``, ``show_unconfigured`` and ``assets_for_all_collections`` skip these collections, as do
        dynamic collections with ``sync: true``: each library on the server lists every collection. An empty collection belongs to no library and
        is not skipped. Reads the collection's members, one request per call. If they can't be read, the collection is treated as another
        library's, so nothing is deleted or changed on a guess.
        """
        if self.collection_scope != "shared" or not isinstance(collection, MediaBrowserCollection) or not collection.ratingKey:
            return False
        try:
            rows = self._collection_member_rows(collection)
        except Failed as e:
            logger.warning(f"{self._server().type_label} Warning: Skipping collection {collection.title}; its items could not be read. {e}")
            return True
        if rows and not self._library_member_ids(rows):
            logger.debug(f"Skipping collection {collection.title}; it only holds items from other libraries")
            return True
        return False

    @staticmethod
    def _collection_owner(collection):
        # Emby stores provider ID keys case-insensitively and can return this one as "kometalibrary".
        owner = next((value for key, value in (collection.data.get("ProviderIds") or {}).items() if str(key).casefold() == COLLECTION_OWNER_KEY.casefold()), None)
        return str(owner) if owner else None

    def _scoped_collections(self, collections):
        """With ``collection_scope: library``, hides collections that belong to another library."""
        if self.collection_scope != "library":
            return collections
        return [collection for collection in collections if self._collection_owner(collection) in (None, str(self.library_id))]

    def _library_suffix(self):
        return f" ({self.name})"

    def _server_collection_name(self, title):
        """The collection's name on the server: ``<name> (<library>)`` with ``collection_scope: library``, because the server allows one collection per name."""
        return f"{title}{self._library_suffix()}" if self.collection_scope == "library" else title

    def _claim_collection(self, collection):
        provider_ids = {key: value for key, value in (collection.data.get("ProviderIds") or {}).items() if str(key).casefold() != COLLECTION_OWNER_KEY.casefold()}
        provider_ids[COLLECTION_OWNER_KEY] = str(self.library_id)
        collection.apply(self.client.update_item(collection.ratingKey, {"ProviderIds": provider_ids}))
        return collection

    def get_collection(self, data, force_search=False, debug=True):
        self.require(Capability.GET_COLLECTION_BY_NAME)
        if isinstance(data, MediaBrowserCollection):
            return data
        title = data if isinstance(data, str) else str(getattr(data, "title", data))
        # force_search selects Plex's lookup strategy; native lookups share
        # the current collection catalog, including negative results.
        collections = self._scoped_collections(self._collections())
        if self.collection_scope == "library":
            name = self._server_collection_name(title).casefold()
            matches = [collection for collection in collections if str(collection.data.get("Name") or "").casefold() == name]
            # A collection named for this library that a person made or an older run left unmarked becomes this library's.
            matches = [collection if self._collection_owner(collection) else self._claim_collection(collection) for collection in matches]
        else:
            matches = [collection for collection in collections if str(collection.title).casefold() == title.casefold()]
        if not matches and self.server.type_name == "jellyfin":
            # Providers can rename unlocked boxsets while their original folder
            # names survive. Recover only an unambiguous exact folder match.
            folder = f"{self._server_collection_name(title)} [boxset]".casefold()
            renamed = [collection for collection in collections if str(collection.data.get("Path") or "").replace("\\", "/").rstrip("/").rsplit("/", 1)[-1].casefold() == folder]
            if len(renamed) > 1:
                raise Failed(f"Jellyfin Error: Multiple renamed collections match the original folder for '{title}'; cannot safely recover")
            if renamed:
                collection = renamed[0]
                logger.warning(f"Jellyfin Warning: Restoring collection '{collection.title}' to '{title}' using its original folder name and locking metadata")
                owner = {COLLECTION_OWNER_KEY: self._collection_owner(collection)} if self._collection_owner(collection) else {}
                collection.apply(self.client.update_item(collection.ratingKey, {"Name": self._server_collection_name(title), "LockData": True, "ProviderIds": owner}))
                matches = [collection]
        if not matches:
            if debug:
                logger.debug(f"Looking for: {data}")
            raise util.CollectionNotFound(f"{self._server().type_label} Error: Collection {data} not found")
        if len(matches) > 1:
            logger.warning(f"{self._server().type_label} Warning: Multiple collections found with title '{title}', using the first exact match")
        return matches[0]

    def get_collection_items(self, collection, smart_label_collection):
        if smart_label_collection:
            self.require(Capability.GET_ITEM_LABELS)
            return self.search(label=collection.title if isinstance(collection, MediaBrowserCollection) else str(collection))
        if isinstance(collection, MediaBrowserPlaylist):
            return [self._wrap(row) for row in self.client.playlist_entries(collection.ratingKey)]
        if isinstance(collection, MediaBrowserCollection):
            self.require(Capability.GET_COLLECTION_ITEMS)
            rows = self._collection_member_rows(collection)
            if self.collection_scope == "shared":
                # Other libraries' items in a shared collection are theirs to sync, so this library never sees or removes them.
                own = self._library_member_ids(rows)
                rows = [row for row in rows if str(row.get("Id")) in own]
            return [self._wrap(row) for row in rows]
        return []

    def get_collection_name_and_items(self, collection, smart_label_collection):
        if isinstance(collection, (MediaBrowserCollection, MediaBrowserPlaylist)):
            return collection.title, self.get_collection_items(collection, smart_label_collection)
        return str(collection), []

    def create_blank_collection(self, title):
        self.require(Capability.CREATE_COLLECTION)
        try:
            return self.get_collection(title, debug=False)
        except util.CollectionNotFound:
            pass
        if self.server.type_name == "emby":
            raise Failed(
                "Emby Error: A new collection requires initial members. For separator collections, set "
                "placeholder_imdb_id, placeholder_tmdb_movie, or placeholder_tvdb_show under template_variables "
                "to an item present in this library (for example, placeholder_imdb_id: tt0068646). Otherwise, "
                "use a builder-based collection."
            )
        name = self._server_collection_name(title)
        created = self.client.create_collection(name, parent_id=self.library_id)
        collection = self._wrap_collection(self.client.get_item(created.get("Id")) or {"Id": created.get("Id"), "Name": name, "Type": "BoxSet"})
        if self.collection_scope == "library" and collection.ratingKey:
            self._claim_collection(collection)
        self._add_to_collection_catalog(collection)
        return collection

    def _add_to_collection_catalog(self, collection):
        # Adds a new collection to the loaded listing. Dropping the listing instead would make the next lookup
        # reload every collection with its item count, which on a large server takes about a minute per new collection.
        catalog = self.__dict__.get("_collection_catalog")
        if catalog is None:
            return
        if not collection.ratingKey:
            vars(self).pop("_collection_catalog", None)
        elif all(existing.ratingKey != collection.ratingKey for existing in catalog):
            catalog.append(collection)

    def alter_collection(self, items, collection, smart_label_collection=False, add=True):
        if smart_label_collection:
            self.require(Capability.ADD_TAG if add else Capability.REMOVE_TAG)
            for item in items:
                self.edit_tags("label", item, add_tags=[str(collection)] if add else None, remove_tags=None if add else [str(collection)], do_print=False, locked=False)
            return
        self.require(Capability.ADD_COLLECTION_ITEMS if add else Capability.REMOVE_COLLECTION_ITEMS)
        ids = [_item_id(item) for item in items]
        if not ids:
            return
        vars(self).pop("_collection_search_memberships", None)
        if add and isinstance(collection, str) and self.server.type_name == "emby":
            try:
                target = self.get_collection(collection, debug=False)
            except util.CollectionNotFound:
                self.require(Capability.CREATE_COLLECTION)
                # Emby creates the boxset with its initial members, without a
                # movie-library parent. These IDs must not be added twice.
                created = self.client.create_collection(self._server_collection_name(collection), item_ids=ids)
                if self.collection_scope == "library" and created.get("Id"):
                    self.client.update_item(created["Id"], {"ProviderIds": {COLLECTION_OWNER_KEY: str(self.library_id)}})
                if "_collection_catalog" in self.__dict__:
                    row = self.client.get_item(created["Id"]) if created.get("Id") else None
                    if row:
                        self._add_to_collection_catalog(self._wrap_collection(row))
                    else:
                        vars(self).pop("_collection_catalog", None)
                return
        else:
            target = self.create_blank_collection(collection) if add and isinstance(collection, str) else self._collection(collection)
        for item in items:
            logger.ghost(f"{'Adding' if add else 'Removing'} {getattr(item, 'title', _item_id(item))} collection: {target.title}")
        if add:
            self.client.add_collection_items(target.ratingKey, ids)
        else:
            self.client.remove_collection_items(target.ratingKey, ids)
        logger.exorcise()

    def delete(self, obj, notify=True, delete_message=None):
        vars(self).pop("_collection_search_memberships", None)
        if isinstance(obj, MediaBrowserPlaylist):
            self.require(Capability.DELETE_PLAYLIST)
            label = "Playlist"
        elif isinstance(obj, MediaBrowserCollection):
            self.require(Capability.DELETE_COLLECTION)
            label = "Collection"
        else:
            self.require(Capability.DELETE_ITEM)
            label = "Item"
        if isinstance(obj, MediaBrowserCollection) and self.collection_scope == "shared":
            rows = self._collection_member_rows(obj)
            own = self._library_member_ids(rows)
            if len(own) < len(rows):
                # Other libraries still have items in this shared collection, so only this library's items leave it. Returns False so
                # callers don't report the collection as deleted.
                if own:
                    self.client.remove_collection_items(obj.ratingKey, sorted(own))
                vars(self).pop("_collection_catalog", None)
                logger.info(f"{label} {obj.title} kept because {len(rows) - len(own)} items from other libraries remain; removed {len(own)} items from {self.name}")
                return False
        self.client.delete_item(obj.ratingKey)
        if isinstance(obj, MediaBrowserCollection):
            vars(self).pop("_collection_catalog", None)
            self.stats["deleted"] += 1
        if notify:
            self.notify_delete(delete_message or f"{label} {obj.title} deleted")
        return obj

    def delete_collection(self, obj, notify=True, delete_message=None):
        return self.delete(obj, notify=notify, delete_message=delete_message)

    def create_smart_collection(self, title, smart_type, uri_args, ignore_blank_results):
        self.require(Capability.NATIVE_SMART_COLLECTIONS)

    def update_smart_collection(self, collection, uri_args):
        self.require(Capability.UPDATE_SMART_FILTER)

    def create_playlist(self, name, items=None):
        self.require(Capability.CREATE_PLAYLIST)
        created = self.client.create_playlist(name, [_item_id(item) for item in (items or [])])
        playlist_id = created.get("Id")
        return self._wrap_playlist(self.client.get_item(playlist_id) or {"Id": playlist_id, "Name": name, "Type": "Playlist"})

    def get_playlist(self, title):
        self.require(Capability.GET_PLAYLIST)
        matches = [playlist for playlist in self._playlists() if str(playlist.title).casefold() == str(title).casefold()]
        if not matches:
            raise Failed(f"{self._server().type_label} Error: Playlist {title} not found")
        return matches[0]

    def get_playlist_from_users(self, playlist_title):
        return self.get_playlist(playlist_title)

    def create_smart_playlist(self, title, uri_args):
        self.require(Capability.NATIVE_SMART_COLLECTIONS)

    def update_smart_playlist(self, playlist, uri_args):
        self.require(Capability.UPDATE_SMART_FILTER)

    def smart_label_check(self, label):
        self.require(Capability.GET_ITEM_LABELS)
        return bool(self.search(label=label, maxresults=1))

    def fetchItems(self, uri_args):
        if isinstance(uri_args, dict) and "local_collection_search" in uri_args:
            definition = uri_args["local_collection_search"]
            predicate = self.validate_collection_search(definition)
            scope = definition.get("type")
            builder_level = {"episode": "episode", "episodes": "episode", "season": "season", "seasons": "season"}.get(scope)
            items = [
                item
                for item in self._local_search_items(
                    builder_level=builder_level,
                    require_media=self._search_requires_media(definition),
                    require_sources=self._search_requires_sources(sort_metadata(definition, "position_seconds")),
                    require_collections=self._search_requires_collections(definition),
                )
                if predicate(self._search_metadata(item))
            ]
            ordered = sort_items(items, definition.get("sort_by", "title.asc"), FIELD_TYPES, self._local_sort_values, self._filter_episode_children, lambda episode: self.episode_state_values(episode, "episode_unplayed"), "position_seconds")
            if uri_args.get("parent_level") == "show":
                shows = {str(show.ratingKey): show for show in self.get_all()}
                parents = {}
                for item in ordered:
                    show = shows.get(str(item.data.get("SeriesId")))
                    if show is not None:
                        parents.setdefault(show.ratingKey, show)
                ordered = list(parents.values())
            return ordered[: definition.get("limit")]
        if isinstance(uri_args, dict) and "local_metadata_search" in uri_args:
            predicate = compile_selector(uri_args["local_metadata_search"], self.server.type_label)
            return [
                item
                for item in self._local_search_items(
                    require_media=self._search_requires_media(uri_args["local_metadata_search"]),
                    require_sources=self._search_requires_sources(uri_args["local_metadata_search"]),
                    require_collections=self._search_requires_collections(uri_args["local_metadata_search"]),
                )
                if predicate(self._search_metadata(item))
            ]
        self.require(Capability.PARSE_SMART_FILTER)
        return []

    def _local_sort_values(self, item, field, load=False):
        if field == "title":
            return [item.data.get("ForcedSortName") or item.data.get("SortName") or item.title]
        found = search_values(self._search_metadata(item), field)
        loaded = vars(self).setdefault("_sort_details_loaded", set())
        if load and not found and item.ratingKey not in loaded:
            item.apply(self._item_detail(item.ratingKey))
            loaded.add(item.ratingKey)
            found = search_values(self._search_metadata(item), field)
        return found

    def build_local_search(self, definition):
        if isinstance(definition, dict) and "local_collection_search" in definition:
            self.validate_collection_search(definition["local_collection_search"])
            return None, f"{self.server.type_label} locally rebuilt collection", definition
        if isinstance(definition, dict) and any(key in definition for key in ("sort_by", "limit", "type")):
            self.validate_collection_search(definition)
            return None, f"{self.server.type_label} local metadata search", {"local_collection_search": definition}
        compile_selector(definition, self.server.type_label)
        return None, f"{self.server.type_label} local metadata search", {"local_metadata_search": definition}

    def validate_collection_search(self, definition):
        if not isinstance(definition, dict) or set(definition) - {"all", "any", "sort_by", "limit", "type", "validate"}:
            raise Failed(f"{self.server.type_label} Error: Unsupported smart_filter options")
        if "validate" in definition and not isinstance(definition["validate"], bool):
            raise Failed(f"{self.server.type_label} Error: validate must be a boolean")
        scope = definition.get("type")
        if scope and scope not in (("movie", "movies") if self.is_movie else ("show", "shows", "series", "episode", "episodes", "season", "seasons")):
            raise Failed(f"{self.server.type_label} Error: smart_filter type {scope} is not supported for this library")
        level = {"episodes": "episode", "seasons": "season", "shows": "show", "series": "show", "movies": "movie"}.get(scope, scope) if scope else "movie" if self.is_movie else "show"
        validate_sort(definition.get("sort_by", "title.asc"), SORT_FIELDS, level, self.server.type_label)
        if "limit" in definition and (isinstance(definition["limit"], bool) or not isinstance(definition["limit"], int) or definition["limit"] <= 0):
            raise Failed(f"{self.server.type_label} Error: smart_filter limit must be a positive integer")
        return compile_selector({key: value for key, value in definition.items() if key in ("all", "any")}, self.server.type_label)

    @staticmethod
    def _search_requires_media(definition):
        return requires_media(definition) or (isinstance(definition, dict) and requires_media(sort_metadata(definition, "position_seconds")))

    @staticmethod
    def _search_requires_sources(definition):
        if isinstance(definition, list):
            return any(MediaBrowser._search_requires_sources(group) for group in definition)
        if isinstance(definition, dict):
            return any(key.partition(".")[0] in ("duplicate", "versions") or key == "sort_by" and str(value).partition(".")[0] == "versions" or (key in ("all", "any") and MediaBrowser._search_requires_sources(value)) for key, value in definition.items())
        return False

    @staticmethod
    def _search_requires_collections(definition):
        if isinstance(definition, list):
            return any(MediaBrowser._search_requires_collections(group) for group in definition)
        if isinstance(definition, dict):
            return any(key.partition(".")[0] == "collection" or (key in ("all", "any") and MediaBrowser._search_requires_collections(value)) for key, value in definition.items())
        return False

    def _search_collection_names(self):
        cached = vars(self).get("_collection_search_memberships")
        if cached is None:
            cached = {}
            collections = self.get_all_collections()
            for index, collection in enumerate(collections, 1):
                logger.ghost(f"Loading collection membership: {index}/{len(collections)} {collection.title}")
                for member in self.get_collection_items(collection, False):
                    cached.setdefault(member.ratingKey, []).append(collection.title)
            logger.exorcise()
            self._collection_search_memberships = cached
        return cached

    def _local_search_items(self, builder_level=None, require_media=True, require_sources=False, require_collections=False):
        if not hasattr(self, "_search_details"):
            self._search_details = {}
        if not hasattr(self, "_media_details_loaded"):
            self._media_details_loaded = set()
        logger.info(f"Loading {self.server.type_label} catalog for local search")
        items = self.get_all(builder_level=builder_level) if builder_level else self.get_all()
        memberships = self._search_collection_names() if require_collections else None
        total = len(items)
        logger.info(f"Scanning {total} {self.server.type_label} items for local search{' (loading media details as needed)' if require_media else ' (catalog metadata)'}")
        try:
            for index, item in enumerate(items, 1):
                cache_key = item.ratingKey
                item = self._search_details.get(cache_key, item)
                logger.ghost(f"Scanning: {index}/{total} {item.title}")
                if require_media and cache_key not in self._media_details_loaded and "MediaSources" not in item.data and (require_sources or "MediaStreams" not in item.data):
                    item.apply(self._item_detail(item.ratingKey))
                    self._media_details_loaded.add(cache_key)
                if memberships is not None:
                    item.data["_kometa_collections"] = memberships.get(item.ratingKey, [])
                self._search_details[cache_key] = item
                if index % PAGE_SIZE == 0:
                    logger.info(f"Scanned: {index}/{total}")
                yield item
        finally:
            logger.exorcise()
        logger.info(f"Scanned: {total}/{total}")

    @staticmethod
    def _search_metadata(item):
        versions = []
        for source in item.data.get("MediaSources") or [item.data]:
            streams = source.get("MediaStreams") or item.data.get("MediaStreams") or []
            video = next((stream for stream in streams if stream.get("Type") == "Video"), {})
            width = video.get("Width") or 0
            height = video.get("Height") or 0
            resolution = video_resolution(width, height)
            video_range = video.get("VideoRangeType") or video.get("VideoRange")
            version = {"file_path": source.get("Path") or item.data.get("Path"), "resolution": resolution, "edition_raw": item.data.get("EditionName")}
            for stream_type, field in (("Audio", "audio_tracks"), ("Subtitle", "subtitle_tracks")):
                version[field] = [{"language": stream["Language"].strip().lower()} for stream in streams if stream.get("Type") == stream_type and isinstance(stream.get("Language"), str) and stream["Language"].strip()]
            aspect = video.get("AspectRatio") or source.get("AspectRatio")
            try:
                parts = str(aspect).replace("/", ":").split(":")
                ratio = float(parts[0]) / float(parts[1]) if len(parts) == 2 else float(aspect)
            except (TypeError, ValueError, ZeroDivisionError):
                ratio = width / height if width and height else None
            if ratio is not None and ratio > 0:
                version["aspect"] = round(ratio, 2)
            if video_range is not None and str(video_range).upper() not in ("UNKNOWN", ""):
                version["hdr"] = str(video_range).upper() != "SDR"
                version["dolby_vision"] = str(video_range).lower().startswith(("dovi", "dolby"))
            if video.get("DvProfile") is not None:
                version["dolby_vision"] = bool(video["DvProfile"])
            versions.append(version)
        return SimpleNamespace(
            original=item,
            data={
                "native": item.data,
                "title": item.title,
                "duplicate": len(item.data["MediaSources"]) > 1 if isinstance(item.data.get("MediaSources"), list) else None,
                "year": item.year,
                # Both forms, so filters written either way match (#3932).
                "content_rating": list(dict.fromkeys(rating for rating in (plex_content_rating(item.contentRating), item.contentRating) if rating)),
                "genres": item.genres,
                "studios": item.studios,
                "countries": item.data.get("ProductionLocations") or [],
                "versions": versions,
                "release": item.data.get("PremiereDate"),
                "added": item.data.get("DateCreated"),
                **{role: [person.tag for person in getattr(item, f"{role}s", [])] for role in ("actor", "director", "writer", "producer")},
            },
        )

    def get_rating_keys(self, method, data, is_playlist=False, target_keys=None):
        if method == f"{self.server.type_name}_all":
            method = "library_all"
        if method == "server_watchlist":
            raise Failed(f"{self.server.type_label} Error: server_watchlist is unsupported; this server has no native watchlist API")
        if method == "library_search":
            items = self.fetchItems(data[2])
        elif method == "library_all":
            if data not in ("movie", "show", "item", "season", "episode") or data in ("season", "episode") and not self.is_show:
                raise Failed(f"{self.server.type_label} Error: Local builder library_all level {data} is not supported for this library")
            if target_keys is not None:
                # Target keys can mix shows, seasons and episodes, and get_all() fetches them regardless of level.
                items = [item for item in self.get_all(target_keys=target_keys) if data == "item" or item.type == data]
            else:
                items = self.get_all(builder_level=data) if data in ("season", "episode") else self.get_all()
        elif method == "library_pilots":
            if not self.is_show:
                raise Failed(f"{self.server.type_label} Error: library_pilots requires a show library")
            items = []
            for show in self.get_all(target_keys=target_keys):
                if show.type != "show":
                    continue
                season = next((candidate for candidate in self.cached_item_subitems(show, "seasons") if str(candidate.data.get("IndexNumber")) == "1"), None)
                episode = next((candidate for candidate in self.cached_item_subitems(season, "episodes") if str(candidate.data.get("IndexNumber")) == "1"), None) if season else None
                if episode:
                    items.append(episode)
                else:
                    logger.warning(f"{self.server.type_label} Warning: {show.title} has no Season 1 Episode 1")
        else:
            raise Failed(f"{self.server.type_label} Error: Unsupported local builder: {method}")
        return [(item.ratingKey, "ratingKey") for item in items if target_keys is None or item.ratingKey in target_keys]

    def get_tags(self, tag):
        """Discover dynamic collection keys from this library's native metadata."""
        if tag in ("year", "decade"):
            years = {int(item.year) for item in self.get_all() if not isinstance(item.year, bool) and str(item.year).isascii() and str(item.year).isdecimal() and 1 <= int(item.year) <= 9999}
            if tag == "decade":
                return [SimpleNamespace(key=str(year), title=f"{year}s") for year in sorted({year // 10 * 10 for year in years})]
            return [SimpleNamespace(key=str(year), title=str(year)) for year in sorted(years)]
        if tag in ("resolution", "episode.resolution"):
            names = set()
            for item in self._local_search_items(builder_level="episode" if tag.startswith("episode.") else None):
                for version in self._search_metadata(item).data["versions"]:
                    resolution = version.get("resolution")
                    if resolution:
                        names.add({"2160p": "4k", "4320p": "8k", "1440p": "2k"}.get(resolution, resolution.removesuffix("p")))
            return [SimpleNamespace(key=name, title=name) for name in sorted(names)]
        language_fields = {"audioLanguage": "audio_language", "audio_language": "audio_language", "subtitleLanguage": "subtitle_language", "subtitle_language": "subtitle_language"}
        language_tag = tag.removeprefix("episode.")
        if language_tag in language_fields:
            from modules.local_search import values

            field = language_fields[language_tag]
            names = {name for item in self._local_search_items(builder_level="episode" if tag.startswith("episode.") else None) for name in values(self._search_metadata(item), field)}
            return [SimpleNamespace(key=name, title=name) for name in sorted(names)]
        fields = {"contentRating": "contentRating", "content_rating": "contentRating", "genre": "genres", "studio": "studios", "country": "countries"}
        if tag == "network" and self.server.type_name == "jellyfin" and self.is_show:
            fields["network"] = "studios"
        field = fields.get(tag)
        if field is None:
            raise Failed(f"{self.server.type_label} Error: Dynamic collection tag '{tag}' is not supported; supported tags: genre, studio, country, content_rating, audio_language, subtitle_language, resolution, year, decade")
        names = set()
        for item in self.get_all():
            values = (item.data.get("ProductionLocations") or []) if field == "countries" else getattr(item, field, [])
            for name in [values] if isinstance(values, str) else values or []:
                if isinstance(name, str) and name.strip():
                    names.add(plex_content_rating(name) if field == "contentRating" else name.strip())
        return [SimpleNamespace(key=name, title=name) for name in sorted(names, key=lambda name: (name.casefold(), name))]

    local_filter_fields = FIELD_TYPES

    @staticmethod
    def validate_local_filter(name, value):
        if name == "episodes" and isinstance(value, dict):
            percentage = value.get("percentage", 50)
            if isinstance(percentage, bool) or not isinstance(percentage, (int, float)) or not 0 <= percentage <= 100:
                raise Failed("Media server Error: Episode filter percentage must be between 0 and 100")
            compile_selector({key: data for key, data in value.items() if key != "percentage"})
        else:
            compile_selector({name: value})
        return value

    def episode_state_values(self, item, field):
        episodes = [item] if item.type == "episode" else self._filter_episode_children(item)
        native_field = {"unplayed_episodes": "unplayed", "episode_unplayed": "unplayed", "episode_progress": "progress", "episode_unmatched": "unmatched"}[field]
        samples = []
        loaded = vars(self).setdefault("_episode_state_details", {})
        for episode in episodes:
            if episode.ratingKey not in loaded:
                loaded[episode.ratingKey] = self._item_detail(episode.ratingKey, force=True)
            episode.apply(loaded[episode.ratingKey])
            sample = search_values(self._search_metadata(episode), native_field)
            samples.append(sample)
        return episode_boolean_values(samples, aggregate=field == "unplayed_episodes")

    def episode_duplicate_values(self, item):
        episodes = [item] if item.type == "episode" else self._filter_episode_children(item) if item.type in ("show", "season") else []
        values = []
        for episode in episodes:
            if not isinstance(episode.data.get("MediaSources"), list):
                # Full details share the same persistent cache as other media
                # filters; never infer "not duplicate" from a partial catalog.
                episode.apply(self._item_detail(episode.ratingKey))
            sources = episode.data.get("MediaSources")
            if isinstance(sources, list):
                values.append(len(sources) > 1)
        return values

    def child_media_values(self, item, field):
        found = []
        for episode in self._filter_episode_children(item):
            if "MediaSources" not in episode.data and "MediaStreams" not in episode.data:
                episode.apply(self._item_detail(episode.ratingKey))
            found.extend(search_values(self._search_metadata(episode), field))
        return found

    def _filter_episode_children(self, item):
        parent_field = "SeasonId" if item.type == "season" else "SeriesId"
        indexes = vars(self).setdefault("_filter_episode_indexes", {})
        if parent_field not in indexes:
            episodes = self.get_all(builder_level="episode")
            if all(episode.data.get(parent_field) is not None for episode in episodes):
                index = {}
                for episode in episodes:
                    index.setdefault(str(episode.data[parent_field]), []).append(episode)
                indexes[parent_field] = index
            else:
                indexes[parent_field] = None
        index = indexes[parent_field]
        if index is not None:
            return index.get(str(item.ratingKey), [])
        # Some server versions omit ancestry in catalog rows. Preserve exact
        # parent selection and cache that response instead of guessing ancestry.
        children = vars(self).setdefault("_filter_episode_children_cache", {})
        if item.ratingKey not in children:
            cache, scope = self._persistent_catalog_cache()
            resource = f"episodes:{item.ratingKey}"
            rows = cache.query_native_response(scope, resource) if cache else None
            if not isinstance(rows, list):
                rows = self.client.items({"parentId": item.ratingKey, "includeItemTypes": "Episode", "recursive": "true"})
                if cache:
                    cache.update_native_response(scope, resource, rows)
            children[item.ratingKey] = [self._wrap(row) for row in rows]
        return children[item.ratingKey]

    def check_filters(self, item, filters_in, current_time):
        for key, value in filters_in:
            if key == "episodes" and isinstance(value, dict):
                definition = {name: data for name, data in value.items() if name != "percentage"}
                predicate = compile_selector(definition, self.server.type_label, current_time)
                children = self._filter_episode_children(item)
                matched = 0
                for number, child in enumerate(children, 1):
                    logger.ghost(f"Filtering {item.title} episodes: {number}/{len(children)}")
                    child = vars(self).get("_search_details", {}).get(child.ratingKey, child)
                    loaded = vars(self).get("_media_details_loaded", set())
                    if requires_media(definition) and child.ratingKey not in loaded and "MediaSources" not in child.data and (self._search_requires_sources(definition) or "MediaStreams" not in child.data):
                        child = self.reload(child)
                    matched += bool(predicate(self._search_metadata(child)))
                if not children or matched / len(children) * 100 < float(value.get("percentage", 50)):
                    return False
            else:
                definition = {key: value}
                loaded = vars(self).setdefault("_media_details_loaded", set())
                if requires_media(definition) and item.ratingKey not in loaded and "MediaSources" not in item.data and (self._search_requires_sources(definition) or "MediaStreams" not in item.data):
                    item.apply(self._item_detail(item.ratingKey))
                    loaded.add(item.ratingKey)
                    vars(self).setdefault("_search_details", {})[item.ratingKey] = item
                if self._search_requires_collections(definition):
                    item.data["_kometa_collections"] = self._search_collection_names().get(item.ratingKey, [])
                if not compile_selector(definition, self.server.type_label, current_time)(self._search_metadata(item)):
                    return False
        return True

    def set_user_rating(self, item, rating):
        self.require(Capability.SET_USER_RATING)
        self.client.update_user_data(_item_id(item), {"Rating": rating})

    def set_critic_rating(self, item, rating):
        self.require(Capability.SET_CRITIC_RATING)
        self.client.update_item(_item_id(item), {"CriticRating": rating})

    def query(self, method):
        return method()

    def query_data(self, method, data):
        return method(data)

    def collection_mode_query(self, collection, data):
        logger.warning(f"{self._server().type_label} collections do not use Plex collection mode ({data})")

    @property
    def collection_order_options(self):
        fields = {"release": "PremiereDate", "alpha": "SortName", "release.asc": "PremiereDate", "title.asc": "SortName"}
        if self.server.type_name == "jellyfin":
            fields.update({"added.asc": "DateCreated", "year.asc": "ProductionYear", "duration.asc": "Runtime", "content_rating.asc": "OfficialRating"})
        return fields

    def collection_order_query(self, collection, data):
        if data in ("custom", "custom.asc", "custom.desc"):
            return False
        if self._descending_collection_sort(data):
            self.sort_collection_items(collection, [], [data])
            return False
        display_order = self.collection_order_options.get(data)
        if display_order is None:
            logger.warning(f"{self._server().type_label} Warning: Collection order {data} is not supported; keeping the server's display order")
            return False
        if collection.data.get("DisplayOrder") == display_order:
            return False
        payload = self.client.update_item(collection.ratingKey, {"DisplayOrder": display_order})
        collection.apply(payload)
        return True

    def sort_collection_items(self, collection, items, order):
        if isinstance(order, list) and len(order) == 1:
            field = self._descending_collection_sort(order[0])
            if field:
                rows = self._collection_member_rows(collection)
                if self.collection_scope == "shared":
                    own = self._library_member_ids(rows)
                    rows = [row for row in rows if str(row.get("Id")) in own]

                def value(row):
                    if field == "title":
                        return row.get("ForcedSortName") or row.get("SortName") or row.get("Name")
                    source = (row.get("UserData") or {}) if field in USER_COLLECTION_SORTS else row
                    return source.get(DESCENDING_COLLECTION_SORTS[field])

                known = [row for row in rows if value(row) is not None]
                missing = [row for row in rows if value(row) is None]
                known.sort(key=lambda row: str(value(row)).casefold() if field in TEXT_COLLECTION_SORTS else float(cast("str | int | float", value(row))), reverse=True)
                self._custom_order_collection(collection, [MediaBrowserItem(row, self) for row in known + missing])
                return
            if self.collection_order_query(collection, order[0]):
                logger.info(f"Collection display order updated: {order[0]}")
            return
        if order in ("custom", "custom.asc", "custom.desc") and self.server.type_name == "jellyfin":
            self._custom_order_collection(collection, items, reverse=order == "custom.desc")
            return
        logger.warning(f"Collection Warning: Custom item ordering is not supported by {self.server.display_name}; keeping the server's display order")

    def _descending_collection_sort(self, order):
        field, _, direction = str(order).rpartition(".")
        return field if self.server.type_name == "jellyfin" and direction == "desc" and field in DESCENDING_COLLECTION_SORTS else None

    def _collection_member_ids(self, collection):
        rows = self.client.items({"parentId": collection.ratingKey, "recursive": "false", "fields": "ParentId", "enableUserData": "false"})
        return list(dict.fromkeys(str(row["Id"]) for row in rows if row.get("Id")))

    def _custom_order_collection(self, collection, items, reverse=False):
        # Jellyfin keeps collection members in the order they were added and shows them that way when DisplayOrder is "Default".
        # It has no endpoint to move a member, so members out of place are removed and added back, which appends them in order.
        if getattr(self.client, "_metadata_write_queue", None) is not None:
            logger.warning("Jellyfin Warning: Custom collection ordering can't run during a metadata update batch; keeping the server's display order")
            return
        if collection.data.get("DisplayOrder") != CUSTOM_DISPLAY_ORDER:
            collection.apply(self.client.update_item(collection.ratingKey, {"DisplayOrder": CUSTOM_DISPLAY_ORDER}))
            logger.info("Collection display order updated: custom")
        rows = self._collection_member_rows(collection)
        current = list(dict.fromkeys(str(row["Id"]) for row in rows if row.get("Id")))
        members = set(current)
        ordered = [key for key in dict.fromkeys(str(item.ratingKey) for item in (list(reversed(items)) if reverse else items)) if key in members]
        placed = set(ordered)
        # This library's members the run didn't return (append mode) follow in their current order.
        others = set()
        if self.collection_scope == "shared" and len(placed) < len(current):
            others = {key for key in current if key not in placed} - self._library_member_ids(rows)
        ordered.extend(key for key in current if key not in placed and key not in others)
        # In a shared collection, other libraries' members keep their places and this library's members fill the rest in order,
        # so libraries that order the same collection don't move each other's items on every run.
        slots = iter(ordered)
        desired = [key if key in others else next(slots) for key in current]
        moved = _members_to_move(current, desired)
        if not moved:
            logger.info("Collection items are already in custom order")
            return
        logger.info(f"Moving {len(moved)} of {len(desired)} collection items to apply the custom order")
        self.client.remove_collection_items(collection.ratingKey, moved)
        try:
            self.client.add_collection_items(collection.ratingKey, moved)
        except Failed as error:
            raise Failed(f"Jellyfin Error: {len(moved)} items were removed from {collection.title} to reorder it and could not be added back: {error}") from error
        if self._collection_member_ids(collection) != desired:
            logger.warning(f"Jellyfin Warning: The server didn't keep the custom order for {collection.title}; custom ordering needs Jellyfin 10.11.5 or later")

    def collection_visibility(self, collection):
        return {"library": True, "home": True, "shared": True}

    def collection_visibility_update(self, collection, visibility=None, library=None, home=None, shared=None):
        logger.warning(f"{self._server().type_label} collections do not use Plex visibility")

    def edit_query(self, item, edits, advanced=False):
        logger.warning(f"{self._server().type_label} does not apply Plex edit keys")

    def split(self, text):
        from modules.plex import Plex

        return Plex.split(self, text)  # type: ignore[arg-type]  # split only reads library fields such as is_movie

    def get_all_collections(self, label=None, load=False, include_counts=True):
        if load:
            vars(self).pop("_collection_catalog", None)
        collections = self._scoped_collections(self._collections() if include_counts else self._collections(include_counts=False))
        if label is None:
            return collections
        return [collection for collection in collections if str(label) in list(getattr(collection, "tags", None) or [])]

    def _collections(self, include_counts: bool = True) -> list[MediaBrowserCollection]:
        self.require(Capability.GET_ALL_COLLECTIONS)
        # A listing loaded without item counts cannot answer a request that needs them: collection operations load
        # that listing, then the collections step needs the item count of each existing collection.
        if "_collection_catalog" not in self.__dict__ or (include_counts and not self.__dict__.get("_collection_catalog_include_counts")):
            fields = COLLECTION_FIELDS if include_counts else ",".join(field for field in COLLECTION_FIELDS.split(",") if field not in ("ChildCount", "RecursiveItemCount"))
            self._collection_catalog = [self._wrap_collection(row) for row in self.client.items({"includeItemTypes": "BoxSet", "recursive": "true", "limit": 20, "fields": fields, "enableUserData": "false"})]
            self._collection_catalog_include_counts = include_counts
        return list(self._collection_catalog)

    def _playlists(self):
        self.require(Capability.GET_PLAYLIST)
        return [self._wrap_playlist(row) for row in self.client.items({"includeItemTypes": "Playlist", "recursive": "true"})]

    def _collection(self, collection):
        if isinstance(collection, MediaBrowserCollection):
            return collection
        return self.get_collection(collection)

    def _wrap(self, row):
        if row.get("Type") == "BoxSet":
            return self._wrap_collection(row)
        if row.get("Type") == "Playlist":
            return self._wrap_playlist(row)
        return MediaBrowserItem(row, self)

    def _wrap_collection(self, row):
        row = dict(row)
        row["Type"] = "BoxSet"
        if row.get("Id"):
            self.client.__dict__.setdefault("_collection_item_ids", set()).add(str(row["Id"]))
        return MediaBrowserCollection(row, self)

    def _wrap_playlist(self, row):
        row = dict(row)
        row["Type"] = "Playlist"
        return MediaBrowserPlaylist(row, self)


class Jellyfin(MediaBrowser):
    server_class = JellyfinMediaServer


class Emby(MediaBrowser):
    server_class = EmbyMediaServer


class _BrowserSection:
    """Attributes collection setup reads from ``library.Plex``."""

    def __init__(self, library_type, language, key, title, product):
        self.type = library_type
        self.TYPE = library_type
        self.language = language
        self.key = key
        self.title = title
        self.product = product

    def __getattr__(self, name):
        raise Failed(f"{self.product} Error: Plex library attribute '{name}' is not available on a {self.product} library")


def select_library(folders, name, product):
    match = next((folder for folder in folders if folder.get("Name") == name), None)
    if match is None:
        options = [folder.get("Name") for folder in folders]
        raise Failed(f"{product} Error: Library '{name}' not found. Options: {options}")
    kometa_library_type(match.get("CollectionType"), product)
    return match


def kometa_library_type(collection_type, product):
    mapped = LIBRARY_TYPES.get(str(collection_type or "").lower())
    if mapped is None:
        raise Failed(f"{product} Error: Library type '{collection_type}' is not movies or tvshows")
    return mapped


def _members_to_move(current, desired):
    """The members to remove and add back, in order, so a collection in ``current`` order ends up in ``desired`` order.

    Added members go to the end, so only the longest leading run of ``desired`` that is already in order can stay; everything after it moves.
    """
    position = {key: index for index, key in enumerate(current)}
    last = -1
    for index, key in enumerate(desired):
        if position[key] < last:
            return desired[index:]
        last = position[key]
    return []


def _path_id(value):
    return quote(str(value), safe="")


def plex_content_rating(rating):
    """Returns a stored classification in the form the content_rating defaults use: "GB-15" becomes "gb/15" and the German "FSK-16" becomes "de/16".

    US ratings such as "PG-13" and "TV-MA", and values without a country, are returned unchanged.
    """
    if not isinstance(rating, str):
        return rating
    value = rating.strip()
    if value.upper().startswith("FSK-") and len(value) > 4:
        return f"de/{value[4:]}"
    match = COUNTRY_RATING.match(value)
    if not match or value.upper() in COUNTRY_RATING_EXCEPTIONS or match.group(1).upper() == "TV":
        return value
    return f"{match.group(1).lower()}/{match.group(2)}"


def _item_id(item):
    return getattr(item, "ratingKey", item)


def _provider(providers, *keys):
    if not isinstance(providers, dict):
        return None
    folded = {str(key).lower(): value for key, value in providers.items()}
    for key in keys:
        if folded.get(key.lower()):
            return folded[key.lower()]
    return None


def _numeric_id(value):
    if value is None or value == "":
        return None
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def _remember(external_id, rating_key, dict_map):
    current = dict_map.get(external_id)
    if current is None:
        dict_map[external_id] = [rating_key]
    elif rating_key not in current:
        current.append(rating_key)


def _include_type(library, builder_level):
    if builder_level in ("movie", "Movie"):
        return "Movie"
    if builder_level in ("show", "series", "Show"):
        return "Series"
    if builder_level in ("season", "Season"):
        return "Season"
    if builder_level in ("episode", "Episode"):
        return "Episode"
    return "Movie" if library.is_movie else "Series"


def _parse_date(value):
    if not value:
        return None
    text = str(value).replace("Z", "+00:00")
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed


def _as_utc(value):
    if not isinstance(value, datetime):
        return None
    if value.tzinfo is None:
        return value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc)


register_media_server(JellyfinMediaServer)
register_media_server(EmbyMediaServer)
