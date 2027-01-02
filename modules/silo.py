"""Silo media server client and library.

Silo is a media server peer of Plex. Kometa talks to its native ``/api/v2`` API.
Collection membership is addressed with the catalog content id. Poster, backdrop,
logo, and overlay images use remote URLs or direct multipart uploads. Labels, item deletion, and playlists are refused
through the capability matrix.
"""

import hashlib
import json
import mimetypes
import os
import re
import time
from collections.abc import Iterable
from copy import deepcopy
from datetime import timedelta
from threading import Lock
from types import SimpleNamespace
from typing import TypeVar, cast
from urllib.parse import parse_qs, quote, urljoin, urlsplit

import requests

from modules import util
from modules.library import Library
from modules.local_search import episode_boolean_values, video_resolution
from modules.local_sort import sort_items, sort_metadata, validate_sort
from modules.media_server import Capability, CapabilityMatrix, MediaServer, ServerSession, log_server_connection, parse_collection_scope, register_media_server
from modules.native_metadata import NativeItemMetadata
from modules.silo_search import FIELD_TYPES, SORT_FIELDS, compile_selector, requires_details
from modules.silo_search import values as search_values
from modules.silo_sections import CollectionVisibility
from modules.util import BuilderValidationError, CollectionNotFound, Failed, OverlayError

logger = util.logger

LIBRARY_TYPES = {"movies": "Movie", "series": "Show"}
TAG_FIELDS = {"genre": "genres", "studio": "studios", "network": "networks", "country": "countries"}
PERSON_FIELDS = {"actor", "director", "writer", "producer"}
REQUEST_INTERVAL = 0.5
# What Silo stores as the limit of a smart collection that has none.
UNLIMITED_ITEMS = 10_000_000
_REQUEST_PACERS = {}
_REQUEST_PACERS_LOCK = Lock()
ARTWORK_KINDS = {"poster": "poster", "background": "backdrop", "backdrop": "backdrop", "logo": "logo"}
IMAGE_SOURCES = {"tmdb": "TMDb", "tvdb": "TVDb", "trakt": "Trakt", "ytmusic": "YouTube Music"}


class SiloHTTPError(Failed):
    def __init__(self, message, status_code):
        super().__init__(message)
        self.status_code = status_code


def _resolution_value(value):
    value = str(value).strip().lower()
    value = {"4k": "2160p", "uhd": "2160p", "8k": "4320p", "2k": "1440p"}.get(value, value)
    return f"{value}p" if value.isascii() and value.isdecimal() else value


def _artwork_url_expired(url):
    """Signed artwork URLs have a lifetime independent of the metadata cache."""
    if not isinstance(url, str):
        return False
    query = parse_qs(urlsplit(url).query)
    if "sig" not in query or "exp" not in query:
        return False
    try:
        return int(query["exp"][0]) <= time.time() + 60
    except (ValueError, OverflowError):
        return True


def _poster_identity(url):
    if not url:
        return None
    parsed = urlsplit(url)
    # Signed URLs and different render sizes refer to the same artwork revision.
    revision = re.search(r"\.([a-f0-9]{64})\.[^/]+$", parsed.path)
    if revision:
        return f"{parsed.netloc}{parsed.path.rsplit('/', 1)[0]}/{revision[1]}"
    return parsed._replace(query="", fragment="").geturl()


def api_base(url):
    base = str(url).strip().rstrip("/")
    if base.endswith("/api/v2"):
        return base
    return f"{base}/api/v2"


def kometa_library_type(silo_type):
    mapped = LIBRARY_TYPES.get(str(silo_type or ""))
    if mapped is None:
        raise Failed(f"Silo Error: Library type '{silo_type}' is not movies or series")
    return mapped


def select_silo_library(libraries, name):
    match = next((library for library in libraries if library.get("name") == name), None)
    if match is None:
        options = [library.get("name") for library in libraries]
        raise Failed(f"Silo Error: Library '{name}' not found. Options: {options}")
    kometa_library_type(match.get("type"))
    return match


class SiloMediaServer(MediaServer):
    type_name = "silo"
    type_label = "Silo"

    def __init__(self, url, token, timeout=60, verify_ssl=None, db_cache=None, name=None, profile_id=None, pace_requests=False, profile_name=None, collection_scope=None):
        super().__init__(url=url, token=token, timeout=timeout, verify_ssl=verify_ssl, db_cache=db_cache, name=name)
        self.profile_id = profile_id
        if profile_name is not None and (not isinstance(profile_name, str) or not profile_name.strip()):
            raise Failed("Config Error: Silo profile_name must be a nonempty string")
        if profile_id and profile_name:
            raise Failed("Config Error: Set only one of Silo profile_id or profile_name")
        self.profile_name = profile_name.strip() if profile_name else None
        if not isinstance(pace_requests, bool):
            raise Failed("Config Error: Silo pace_requests must be a boolean")
        self.pace_requests = pace_requests
        # Unlike Jellyfin and Emby, Silo allows the same name in each library, so libraries keep their own collections unless told to share.
        self.collection_scope = parse_collection_scope(collection_scope, self.type_label, default="library")

    @property
    def capabilities(self) -> CapabilityMatrix:
        return SILO_CAPABILITIES

    @classmethod
    def from_config(cls, silo_config, name=None, profile_id=None):
        timeout = silo_config["timeout"] if "timeout" in silo_config and silo_config["timeout"] is not None else 60
        return cls(
            url=silo_config["url"],
            token=silo_config["token"],
            timeout=timeout,
            verify_ssl=silo_config.get("verify_ssl"),
            name=name,
            profile_id=profile_id if profile_id is not None else silo_config.get("profile_id"),
            pace_requests=silo_config.get("pace_requests", False),
            profile_name=silo_config.get("profile_name"),
            collection_scope=silo_config.get("collection_scope"),
        )


class _RequestPacer:
    def __init__(self):
        self.lock = Lock()
        self.last_request_at = None

    def wait(self):
        with self.lock:
            now = time.monotonic()
            if self.last_request_at is not None:
                delay = REQUEST_INTERVAL - (now - self.last_request_at)
                if delay > 0:
                    time.sleep(delay)
            self.last_request_at = time.monotonic()
            return self.last_request_at


class SiloClient:
    """HTTP client for one Silo server. The token is a bearer session token or API key."""

    def __init__(self, server, session=None):
        self.server = server
        self.base = api_base(server.url)
        self.session = session or ServerSession(self.base, server.type_label)
        self.session.headers["Authorization"] = f"Bearer {server.token}"
        self.session.headers["Accept"] = "application/json"
        if server.profile_id:
            self.session.headers["X-Profile-Id"] = str(server.profile_id)
        if server.verify_ssl is False:
            self.session.verify = False
        self._listing_profiles = False
        self._collection_snapshots = {}
        parsed = urlsplit(self.base)
        server_key = parsed._replace(scheme=parsed.scheme.lower(), netloc=parsed.netloc.lower()).geturl()
        self._request_pacer = None
        if server.pace_requests:
            with _REQUEST_PACERS_LOCK:
                self._request_pacer = _REQUEST_PACERS.setdefault(server_key, _RequestPacer())
        if server.profile_name and not server.profile_id:
            profiles = self._items("GET", "/profiles")
            matches = {str(profile["id"]) for profile in profiles if profile.get("id") is not None and str(profile.get("name") or "").strip().casefold() == server.profile_name.casefold()}
            if len(matches) != 1:
                detail = "not found" if not matches else "ambiguous"
                raise Failed(f"Silo Error: Profile name '{server.profile_name}' is {detail}. Use profile_id to select a specific profile. Available profiles: {_format_profiles(profiles) or 'none'}")
            server.profile_id = matches.pop()
            self.session.headers["X-Profile-Id"] = server.profile_id

    def request(self, method, path, params=None, json_body=None, headers=None, files=None):
        for attempt in range(6):
            if self._request_pacer is not None:
                self._request_pacer.wait()
            try:
                response = self.session.request(method, f"{self.base}/{path.lstrip('/')}", params=params, json=json_body, files=files, headers=headers, timeout=self.server.timeout)
            except requests.RequestException as error:
                raise Failed(f"Silo Error: {method} {path} failed: {error}") from error
            if response.status_code != 429 or attempt == 5:
                break
            delay = util.wait_for_retry_after_header.parse(response.headers.get("Retry-After"))
            if delay is None:
                delay = min(2**attempt, 10)
            logger.trace(f"Silo rate limit: {method} {path}; retrying in {delay:g} seconds ({attempt + 1}/5)")
            time.sleep(delay)
        if response.status_code >= 400:
            detail = _response_detail(response)
            if _profile_not_found(response):
                detail = self._missing_profile_detail()
            elif len(detail) > 300:
                detail = detail[:300]
            message = f"Silo Error: {method} {path} returned {response.status_code}{f': {detail}' if detail else ''}"
            if response.status_code == 404 and method.upper() == "GET" and re.fullmatch(r"/admin/collections/[^/]+", path):
                raise CollectionNotFound(message)
            if response.status_code in (409, 412):
                raise SiloHTTPError(message, response.status_code)
            raise Failed(message)
        if method.upper() in ("POST", "PATCH", "PUT", "DELETE") and path.startswith(("/admin/items/", "/ratings/")):
            for cache, scope in getattr(self, "_persistent_catalog_caches", {}).values():
                cache.invalidate_silo_responses(scope)
        if response.status_code == 204 or not response.content:
            return None, response.headers
        try:
            return response.json(), response.headers
        except ValueError as error:
            raise Failed(f"Silo Error: {method} {path} did not return JSON") from error

    def _pages(self, method, path, params=None, json_body=None):
        query = dict(params or {})
        body = dict(json_body or {})
        while True:
            if method == "GET":
                data, _headers = self.request("GET", path, params=query)
            else:
                data, _headers = self.request(method, path, params=query, json_body=body)
            if isinstance(data, list):
                yield data, len(data)
                return
            page_items = (data or {}).get("items") or []
            total = (data or {}).get("total") if isinstance(data, dict) else None
            yield page_items, total if isinstance(total, int) else None
            page = (data or {}).get("page") or {}
            cursor = page.get("next_cursor")
            if not page.get("has_more") or not cursor:
                return
            if method == "GET":
                query["cursor"] = cursor
            else:
                body["cursor"] = cursor

    def _items(self, method, path, params=None, json_body=None):
        items = []
        for page_items, _total in self._pages(method, path, params=params, json_body=json_body):
            items.extend(page_items)
        return items

    def list_libraries(self):
        return self._items("GET", "/libraries")

    def check_compatibility(self):
        """Require the December 1, 2026 upload contract, not a diagnostic SHA."""
        if getattr(self, "_compatibility_checked", False):
            return
        requirement = "Silo Error: Kometa requires Silo with December 1, 2026 episode image upload support (PR #5717, commit 4db29099b) or later. Upgrade Silo and rerun Kometa."
        try:
            contract, _headers = self.request("GET", "/openapi.json")
            if not isinstance(contract, dict):
                raise ValueError("Missing API contract")
            schema = contract["paths"]["/api/v2/admin/items/{id}/images/upload"]["post"]["requestBody"]["content"]["multipart/form-data"]["schema"]
            if "$ref" in schema:
                reference = schema["$ref"]
                if not reference.startswith("#/components/schemas/"):
                    raise ValueError("Unsupported upload schema reference")
                schema = contract["components"]["schemas"][reference.removeprefix("#/components/schemas/")]
            image_types = schema["properties"]["type"]["enum"]
            if not isinstance(image_types, list) or not {"poster", "backdrop", "logo", "still"}.issubset(image_types) or "image" not in schema["properties"]:
                raise ValueError("Missing required image upload support")
        except (Failed, KeyError, TypeError, ValueError, AttributeError) as error:
            raise Failed(f"{requirement} Could not verify the required image upload API: {error}") from error
        self._compatibility_checked = True

    def server_info(self):
        data, _ = self.request("GET", "/system/info")
        return {"name": self.server.display_name, "version": (data or {}).get("server_version")}

    def _missing_profile_detail(self):
        configured = self.server.profile_id
        detail = "Profile not found"
        if configured:
            detail += f" for profile_id '{configured}'"
        if self._listing_profiles:
            return detail
        choices = self._profile_choices()
        if choices:
            return f"{detail}. Available users and profiles: {choices}"
        return f"{detail}. Available users and profiles could not be listed"

    def _profile_choices(self):
        """List users and profiles without the profile header that Silo just rejected."""
        self._listing_profiles = True
        saved = self.session.headers.pop("X-Profile-Id", None)
        try:
            try:
                users = self._items("GET", "/admin/users")
            except Failed:
                users = None
            if users:
                return _format_user_profiles(self, users)
            return _format_account_profiles(self)
        finally:
            self._listing_profiles = False
            if saved is not None:
                self.session.headers["X-Profile-Id"] = saved

    def list_collections(self, library_id=None):
        """Lists a library's collections, or every collection on the server without ``library_id``."""
        return self._items("GET", "/admin/collections", params={"library_id": library_id} if library_id else None)

    def list_shelves(self, library_id):
        return self._items("GET", f"/admin/libraries/{_path_id(library_id)}/collection-groups")

    def create_shelf(self, library_id, name):
        data, _ = self.request("POST", f"/admin/libraries/{_path_id(library_id)}/collection-groups", json_body={"name": name, "default_sort_mode": "name_asc"})
        return data

    def place_on_shelf(self, library_id, shelf_id, collection_id):
        path = f"/admin/collection-groups/{_path_id(shelf_id)}/collections/order"
        query = {"library_id": library_id}
        order, headers = self.request("GET", path, params=query)
        if not isinstance(order, dict) or order.get("has_more") or not isinstance(order.get("ordered_ids"), list):
            raise Failed("Silo Error: Cannot place collection on shelf without its complete current order")
        ids = order["ordered_ids"]
        if str(collection_id) in [str(value) for value in ids]:
            return False
        etag = headers.get("ETag") or headers.get("Etag")
        if not etag:
            raise Failed("Silo Error: Shelf order response has no ETag; refusing to overwrite shelf membership")
        self.request("PUT", path, params={**query, "move_omitted": "reject"}, json_body={"ordered_ids": [*ids, collection_id]}, headers={"If-Match": etag})
        return True

    def order_shelves(self, library_id, sections):
        path = f"/admin/libraries/{_path_id(library_id)}/collection-groups/order"
        order, headers = self.request("GET", path)
        if not isinstance(order, dict) or order.get("has_more") or not isinstance(order.get("ordered_ids"), list):
            raise Failed("Silo Error: Cannot sort shelves without their complete current order")
        ids = order["ordered_ids"]
        if not set(sections).issubset(ids):
            raise Failed("Silo Error: Managed shelf missing from current order; rerun to refresh it")
        managed = sorted((shelf_id for shelf_id in ids if shelf_id in sections), key=lambda shelf_id: sections[shelf_id])
        remaining = [shelf_id for shelf_id in ids if shelf_id not in sections]
        names = {"ungrouped": "No heading"}
        if any(shelf_id not in names for shelf_id in remaining):
            # Read names after the order's validator so concurrent renames also
            # invalidate the guarded write below.
            for shelf in self.list_shelves(library_id):
                if isinstance(shelf.get("name"), str) and shelf["name"].strip():
                    names[shelf["id"]] = shelf["name"]
        if any(shelf_id not in names for shelf_id in remaining):
            raise Failed("Silo Error: Shelf name missing from current listing; refusing to sort shelves")
        desired = managed + sorted(remaining, key=lambda shelf_id: (names[shelf_id].casefold(), names[shelf_id], shelf_id))
        if desired == ids:
            return False
        etag = headers.get("ETag") or headers.get("Etag")
        if not etag:
            raise Failed("Silo Error: Shelf order response has no ETag; refusing to overwrite shelf order")
        self.request("PUT", path, json_body={"ordered_ids": desired}, headers={"If-Match": etag})
        return True

    def get_collection(self, collection_id):
        for attempt in range(3):
            try:
                data, headers = self.request("GET", f"/admin/collections/{_path_id(collection_id)}")
            except SiloHTTPError as error:
                if error.status_code != 409 or attempt == 2:
                    raise
                logger.debug(f"Silo collection {collection_id} changed during read; fetching again ({attempt + 1}/2)")
                time.sleep(0.25 * (attempt + 1))
                continue
            etag = headers.get("ETag") or headers.get("Etag")
            self._collection_snapshots[str(collection_id)] = (deepcopy(data), etag)
            return data, etag
        raise Failed(f"Silo Error: Could not read a stable collection {collection_id}")

    def create_collection(self, payload):
        data, headers = self.request("POST", "/admin/collections", json_body=payload)
        return data, headers.get("ETag") or headers.get("Etag")

    def update_collection(self, collection_id, payload, etag):
        snapshot = self._collection_snapshots.get(str(collection_id))
        try:
            data, headers = self.request("PATCH", f"/admin/collections/{_path_id(collection_id)}", json_body=payload, headers={"If-Match": etag or "*"})
        except SiloHTTPError as error:
            if error.status_code != 412 or not etag or etag == "*" or not snapshot or snapshot[1] != etag or not isinstance(snapshot[0], dict):
                raise
            current, fresh_etag = self.get_collection(collection_id)
            if not isinstance(current, dict) or not fresh_etag or fresh_etag == "*":
                raise error
            pending = {}
            for field, desired in payload.items():
                if current.get(field) == desired:
                    continue
                if current.get(field) != snapshot[0].get(field):
                    # Another writer edited the same field. Preserve their edit and
                    # surface the original conflict instead of forcing our value.
                    raise error
                pending[field] = desired
            if not pending:
                return current, fresh_etag
            logger.debug(f"Silo collection {collection_id} revision changed; retrying unchanged fields against its current ETag")
            data, headers = self.request("PATCH", f"/admin/collections/{_path_id(collection_id)}", json_body=pending, headers={"If-Match": fresh_etag})
        return data, headers.get("ETag") or headers.get("Etag")

    def delete_collection(self, collection_id, etag):
        self.request("DELETE", f"/admin/collections/{_path_id(collection_id)}", headers={"If-Match": etag or "*"})

    def collection_items(self, collection_id):
        return self._items("GET", f"/admin/collections/{_path_id(collection_id)}/items")

    def add_collection_item(self, collection_id, content_id, position=0):
        path = f"/admin/collections/{_path_id(collection_id)}/items/{_path_id(content_id)}"
        data, _headers = self.request("PUT", path, json_body={"position": position})
        return data

    def remove_collection_item(self, collection_id, content_id):
        path = f"/admin/collections/{_path_id(collection_id)}/items/{_path_id(content_id)}"
        self.request("DELETE", path)

    def browse(self, library_id, media_type=None, query=None, limit=200):
        items = []
        for page_items, _total in self.catalog_pages(library_id, media_type=media_type, query=query, limit=limit):
            items.extend(page_items)
        return items

    def catalog_pages(self, library_id, media_type=None, query=None, limit=200):
        params = {"source": "query", "library_id": library_id, "limit": min(limit or 200, 200)}
        if media_type:
            params["type"] = media_type
        if query:
            params["q"] = query
        return self._pages("GET", "/catalog", params=params)

    def query(self, library_id, query_definition, limit=100):
        body = {"library_id": library_id, "limit": min(limit or 100, 100), "groups": _query_groups(query_definition)}
        if isinstance(query_definition, dict):
            body["match"] = query_definition.get("match", "all")
            if query_definition.get("media_scope"):
                body["type"] = query_definition["media_scope"]
            if query_definition.get("sort"):
                body["sort"] = query_definition["sort"]["field"]
                body["order"] = query_definition["sort"]["order"]
            if query_definition.get("limit"):
                body["query_limit"] = query_definition["limit"]
        return self._items("POST", "/catalog/query", json_body=body)

    def preview(self, query_definition, limit=20):
        data, _headers = self.request("POST", "/admin/collections/preview", json_body={"query_definition": _query_document(query_definition), "limit": limit})
        if isinstance(data, dict):
            return data.get("items") or []
        return data or []

    def get_item(self, content_id, library_id=None):
        params = {"library_id": library_id} if library_id else None
        data, _headers = self.request("GET", f"/catalog/items/{_path_id(content_id)}", params=params)
        return data or {}

    def update_metadata(self, content_id, fields):
        data, _headers = self.request("PATCH", f"/admin/items/{_path_id(content_id)}/metadata", json_body=fields)
        return data

    def refresh_metadata(self, content_id):
        self.request("POST", f"/admin/items/{_path_id(content_id)}/refresh-metadata", json_body={"mode": "quick"})

    def set_user_rating(self, content_id, value):
        self.request("DELETE" if value is None else "PUT", f"/ratings/{_path_id(content_id)}", json_body=None if value is None else {"rating": value})

    def apply_item_image(self, content_id, kind, source_url):
        self.request("POST", f"/admin/items/{_path_id(content_id)}/images/apply", json_body={"type": kind, "original_url": source_url})

    def set_collection_artwork(self, collection_id, kind, source_url):
        self.request("PUT", f"/admin/collections/{_path_id(collection_id)}/{kind}", files={"source_url": (None, source_url)})


class SiloCollection:
    def __init__(self, data, etag=None, library=None):
        self.data = {}
        self.etag = None
        self.library = library
        self.apply(data, etag=etag)

    def apply(self, data, etag=None):
        if data:
            self.data.update(data)
        self.id = self.data.get("id")
        self.ratingKey = self.id
        self.title = self.data.get("title") or self.data.get("name") or ""
        if etag:
            self.etag = etag
        self.smart = self.data.get("collection_type") == "smart"
        self.summary = self.data.get("description") or ""

    @property
    def library_ids(self):
        """The libraries the collection is attached to."""
        return [str(value) for value in self.data.get("library_ids") or [self.data.get("library_id")] if value]

    @property
    def childCount(self):
        """The number of items in the collection; in one shared with other libraries, only the running library's items."""
        total = self.data.get("item_count") or 0
        if self.library is None or not self.library.shares_collection(self):
            return total
        try:
            return self.library.shared_collection_count(self)
        except Failed as e:
            logger.warning(f"Silo Warning: Could not count this library's items in {self.title}; using the collection's total of {total}. {e}")
            return total


class SiloItem(NativeItemMetadata):
    library: "Silo"

    def __init__(self, data, library):
        self.library = library
        self.data = {}
        self.apply(data or {})

    @property
    def posterUrl(self):
        # Refresh at use time too: a long run or cached detail can outlive a URL.
        if _artwork_url_expired(self.poster_url):
            self.library.reload(self, force=True)
        return self.poster_url

    def apply(self, data):
        if data:
            self.data.update(data)
        if hasattr(type(self.library), "_scope_item_data"):
            self.data = self.library._scope_item_data(self.data)
        self.content_id = self.data.get("content_id") or self.data.get("media_item_id")
        self.media_item_id = self.data.get("media_item_id") or self.content_id
        self.ratingKey = self.content_id
        self.key = self.content_id
        self.title = self.data.get("title") or ""
        self.year = self.data.get("year")
        self.type = {"series": "show"}.get(self.data.get("type") or "", self.data.get("type") or "")
        self.guid = f"silo://{self.content_id}"
        self.summary = self.data.get("overview") or self.data.get("description") or ""
        self.contentRating = self.data.get("content_rating")
        self.rating = next(iter(search_values(self, "critic_rating")), None)
        self.audienceRating = next(iter(search_values(self, "audience_rating")), None)
        self.userRating = self.data.get("user_rating")
        poster_url = self.data.get("poster_url")
        self.poster_url = urljoin(f"{self.library.client.server.url.rstrip('/')}/", poster_url) if poster_url else None
        self.thumb = self.poster_url
        self.tmdb_id = _numeric_id(self.data.get("tmdb_id"))
        self.tvdb_id = _numeric_id(self.data.get("tvdb_id"))
        self.imdb_id = util.normalize_imdb_id(self.data.get("imdb_id"))
        self.locations = [version["file_path"] for version in self.data.get("versions") or [] if version.get("file_path")]
        if self.type == "show":
            self.locations = list(self.data.get("folder_paths") or [])
        self.genres = list(self.data.get("genres") or [])
        self.studios = list(self.data.get("studios") or [])
        self.networks = list(self.data.get("networks") or [])
        self.countries = list(self.data.get("countries") or [])
        self.actors = self._people(self.data.get("cast") or [])
        crew = self.data.get("crew") or []
        for role, jobs in {
            "directors": {"director"},
            "writers": {"writer", "screenplay", "story", "screenwriter"},
            "producers": {"producer", "executive producer", "co-producer", "associate producer"},
        }.items():
            setattr(self, role, self._people([credit for credit in crew if isinstance(credit, dict) and str(credit.get("job") or "").strip().casefold() in jobs]))

    @property
    def duration(self):
        seconds = next(iter(search_values(self, "duration_seconds")), None)
        if seconds is None or isinstance(seconds, bool):
            return None
        try:
            milliseconds = int(float(seconds) * 1000)
        except (TypeError, ValueError, OverflowError):
            return None
        return milliseconds if milliseconds >= 0 else None

    def seasons(self):
        return self.library.list_seasons(self)

    def episodes(self):
        if self.type == "season":
            return self.library.list_episodes(self)
        return [episode for season in self.seasons() for episode in season.episodes()]

    @staticmethod
    def _people(credits):
        people = []
        seen = set()
        for credit in credits:
            if not isinstance(credit, dict):
                continue
            name = credit.get("name")
            if not isinstance(name, str) or not name.strip():
                continue
            name = name.strip()
            identity = name.casefold()
            if identity in seen:
                continue
            seen.add(identity)
            people.append(SimpleNamespace(id=credit.get("person_id") or f"name:{identity}", tag=name))
        return people


_SiloReloadItem = TypeVar("_SiloReloadItem", SiloItem, SiloCollection)


class Silo(Library):
    server: SiloMediaServer

    uses_overlay_labels = False
    overlay_requires_fresh_metadata = True

    def __init__(self, config, params, client=None):
        super().__init__(config, params)
        server = self.server
        if not isinstance(server, SiloMediaServer):
            raise Failed("Silo Error: Library is not connected to a Silo server")
        self.url = server.url
        self.token = server.token
        self.timeout = server.timeout
        logger.secret(self.url)
        logger.secret(self.token)
        self.client = client or SiloClient(server)
        self.session = self.client.session
        self.client.check_compatibility()
        record = select_silo_library(self.client.list_libraries(), params["name"])
        self.silo_library = record
        self.library_id = record.get("id")
        self.type = kometa_library_type(record.get("type"))
        self.is_movie = self.type == "Movie"
        self.is_show = self.type == "Show"
        self.is_music = False
        self.is_other = False
        language = record.get("metadata_language") or "en"
        self.Plex = _SiloSection(self.type.lower(), language, self.library_id, record.get("name"))
        self.agent = "silo"
        self.scanner = "silo"
        self._all_items = []
        log_server_connection(logger, server, self.client.server_info)
        logger.info(f"Connected to library {params['name']}")
        logger.info(f"Type: {self.type}")

    def _scope_item_data(self, data):
        """A Silo content ID may have file versions in several libraries."""
        result = dict(data)
        roots = (getattr(self, "silo_library", None) or {}).get("paths") or []

        def normalized(path):
            path = str(path or "").replace("\\", "/").rstrip("/")
            return path.casefold() if re.match(r"^[A-Za-z]:/", path) or path.startswith("//") else path

        roots = [normalized(root) for root in roots if root]
        versions = []
        for version in data.get("versions") or []:
            path = normalized(version.get("file_path"))
            if roots and not any(path == root or path.startswith(f"{root}/") for root in roots):
                continue
            version = dict(version)
            track = next(iter(version.get("video_tracks") or []), {})
            resolution = video_resolution(track.get("width"), track.get("height"))
            if resolution:
                version["resolution"] = resolution
            versions.append(version)
        if "versions" in data:
            result["versions"] = versions
        if roots:
            # This summary can describe versions from another library. Technical
            # filters use scoped versions or aggregate this library's episodes.
            result.pop("overlay_summary", None)
        return result

    def child_media_values(self, item, field):
        series_id = item.data.get("series_id") if item.type == "season" else item.content_id
        if series_id is None:
            return []
        index = vars(self).get("_episode_media_index")
        if index is None:
            index = {}
            for episode in self.get_all(builder_level="episode"):
                parent = episode.data.get("series_id")
                if parent is not None:
                    index.setdefault((str(parent), None), []).append(episode)
                    index.setdefault((str(parent), episode.seasonNumber), []).append(episode)
            self._episode_media_index = index
        found = []
        key = (str(series_id), item.seasonNumber if item.type == "season" else None)
        for episode in index.get(key, []):
            if "versions" not in episode.data:
                self.reload(episode)
            found.extend(search_values(episode, field))
        return found

    def _silo(self):
        server = self.server
        if not isinstance(server, SiloMediaServer):
            raise Failed("Silo Error: Library is not connected to a Silo server")
        return server

    def notify(self, text, collection=None, critical=True):
        self.config.notify(text, server=self._silo().display_name, library=self.name, collection=collection, critical=critical)

    def notify_delete(self, message, playlist=False):
        self.config.notify_delete(message, server=self._silo().display_name, library=None if playlist else self.name)

    def _artwork_kind(self, image_type, poster=True):
        if image_type in ARTWORK_KINDS:
            return ARTWORK_KINDS[image_type]
        if poster and image_type in (None, "poster"):
            return "poster"
        status = self.require(Capability.UPLOAD_BANNER)
        raise Failed(f"{self._silo().display_name} cannot upload image bytes ({status.detail or image_type or 'banner'})")

    def _image_location(self, image, url=False):
        location = image.location if hasattr(image, "location") and hasattr(image, "is_url") else image
        remote = image.is_url if hasattr(image, "is_url") and hasattr(image, "location") else url
        if not remote and isinstance(location, str) and location.startswith(("http://", "https://")):
            remote = True
        if remote:
            if not isinstance(location, str) or not location.startswith(("http://", "https://")):
                raise Failed("Silo Error: Image URL is missing")
            return location
        path = os.fspath(location)
        if not os.path.isfile(path):
            raise Failed(f"Silo Error: Image file not found: {path}")
        return path

    def upload_images(self, item, poster=None, background=None, logo=None, square_art=None, overlay=False):
        if background is not None and self._unsupported_episode_artwork(item, "backdrop"):
            background = None
        if logo is not None and self._unsupported_episode_artwork(item, "logo"):
            logo = None
        if square_art is not None and self._unsupported_episode_artwork(item, "square_art"):
            square_art = None
        if isinstance(item, SiloCollection):
            for kind, image in (("logo", logo), ("square_art", square_art)):
                if image is not None:
                    logger.warning(f"Silo Warning: Collection {kind} artwork is not supported; skipping {kind} for {item.title}")
            logo = None
            square_art = None
        return super().upload_images(item, poster=poster, background=background, logo=logo, square_art=square_art, overlay=overlay)

    def _apply_artwork(self, item, kind, source_url):
        if not source_url.startswith(("http://", "https://")):
            content_id = item.id if isinstance(item, SiloCollection) else getattr(item, "content_id", None)
            if not content_id:
                raise Failed("Silo Error: Item has no content id for artwork")
            if isinstance(item, SiloCollection) and kind not in ("poster", "backdrop"):
                raise Failed(f"Silo Error: Collections have no {kind} artwork")
            with open(source_url, "rb") as handle:
                image = (os.path.basename(source_url), handle.read(), mimetypes.guess_type(source_url)[0] or "application/octet-stream")
            if isinstance(item, SiloCollection):
                self.client.request("PUT", f"/admin/collections/{_path_id(item.id)}/{kind}", files={"image": image})
            else:
                upload_kind = "still" if item.type == "episode" and kind == "poster" else kind
                result, _headers = self.client.request("POST", f"/admin/items/{_path_id(content_id)}/images/upload", files={"type": (None, upload_kind), "image": image})
                if kind == "poster" and isinstance(result, dict) and result.get("image_url"):
                    item.apply({"poster_url": result["image_url"]})
            return
        if isinstance(item, SiloCollection):
            if kind not in ("poster", "backdrop"):
                raise Failed(f"Silo Error: {self._silo().display_name} collections have no {kind} URL")
            self.client.set_collection_artwork(item.id, kind, source_url)
            return
        content_id = getattr(item, "content_id", None)
        if not content_id:
            raise Failed("Silo Error: Item has no content id for artwork")
        self.client.apply_item_image(content_id, kind, source_url)

    def _unsupported_episode_artwork(self, item, kind):
        if getattr(item, "type", None) == "episode" and kind != "poster":
            logger.warning(f"Silo Warning: Episode {kind} artwork is not supported; skipping {kind} for {item.title}")
            return True
        return False

    def _upload_artwork(self, item, kind, image, url=False):
        if self._unsupported_episode_artwork(item, kind):
            return False
        self._apply_artwork(item, kind, self._image_location(image, url=url))
        return True

    def _upload_image(self, item, image):
        self.require(Capability.UPLOAD_OVERLAY)
        kind = "poster" if image.is_poster else "backdrop" if image.is_background else "logo" if image.is_logo else None
        if kind is None:
            raise Failed(f"{self._silo().display_name} cannot upload this overlay image")
        return self._upload_artwork(item, kind, image)

    def upload_poster(self, item, image, url=False):
        self.require(Capability.UPLOAD_POSTER)
        return self._upload_artwork(item, "poster", image, url=url)

    def get_server_image(self, item, image_type="poster"):
        kind = "backdrop" if image_type == "background" else image_type
        kind = "still" if item.type == "episode" and kind == "poster" else kind
        if item.type == "episode" and kind != "still":
            return None
        choices = self.client._items("GET", f"/admin/items/{_path_id(item.content_id)}/images")
        return next((entry for entry in choices if entry.get("type") == kind and entry.get("original_url") and not entry["original_url"].startswith("upload://")), None)

    def _server_image_url(self, choice):
        """Turn Silo's image reference into a full-size address; ``url`` is only a small preview for remote images."""
        if not choice:
            return None
        original = choice["original_url"]
        scheme, _, path = original.partition("://")
        if scheme in ("http", "https"):
            return original
        if scheme == "tmdb" and "/" in path:
            return f"https://image.tmdb.org/t/p/original/{path.split('/', 1)[1]}"
        if scheme == "tvdb":
            return f"https://artworks.thetvdb.com/{path}"
        preview = choice.get("url")
        return urljoin(f"{self.client.server.url.rstrip('/')}/", preview) if preview else None

    def image_update(self, item, image, tmdb=None, title=None, poster=True, image_type=None):
        image_type = image_type or ("poster" if poster else "background")
        display_type = {"poster": "Poster", "background": "Background", "backdrop": "Background", "logo": "Logo"}.get(image_type, image_type.replace("_", " ").title())
        text = f"{f'{title} ' if title else ''}{display_type}"
        if image is None and isinstance(tmdb, tuple) and tmdb[0] in ("lock", "unlock"):
            action = "Lock" if tmdb[0] == "lock" else "Unlock"
            logger.warning(f"{text} | {action} Not Supported")
            return action, "Silo", "Failed"
        kind = self._artwork_kind(image_type, poster=poster)
        if self._unsupported_episode_artwork(item, kind):
            return "Reset", self._silo().type_label, "Skipped"
        capability = {"poster": Capability.UPLOAD_POSTER, "backdrop": Capability.UPLOAD_BACKDROP, "logo": Capability.UPLOAD_LOGO}[kind]
        self.require(capability)
        source = "URL"
        candidate = tmdb
        if image is not None:
            source = "URL" if (getattr(image, "is_url", False) or (isinstance(image, str) and image.startswith(("http://", "https://")))) else "Assets"
            candidate = image
        elif isinstance(tmdb, tuple):
            source = IMAGE_SOURCES.get(tmdb[0], str(tmdb[0] or "URL"))
            candidate = tmdb[1]
        if image is None and isinstance(tmdb, tuple) and tmdb[0] in ("server", "plex"):
            source = self._silo().type_label
            native_kind = "still" if item.type == "episode" and kind == "poster" else kind
            choice = tmdb[1] if isinstance(tmdb[1], dict) else self.get_server_image(item, image_type=image_type)
            if not choice:
                logger.warning(f"{text} | No {source} Image Available")
                return "Reset", source, "Missing"
            body = {"type": native_kind, "original_url": choice["original_url"]}
            if choice.get("provider_id"):
                body["provider_id"] = choice["provider_id"]
            result, _headers = self.client.request("POST", f"/admin/items/{_path_id(item.content_id)}/images/apply", json_body=body)
            if kind == "poster" and isinstance(result, dict) and result.get("image_url"):
                item.apply({"poster_url": result["image_url"]})
            if kind == "poster":
                self.record_poster_reset(item)
            logger.info(f"{text} | Set from {source}")
            return "Reset", source, "Updated"
        if candidate is None or (isinstance(candidate, str) and not candidate):
            logger.warning(f"{text} | No Image URL")
            return "Reset", source, "Missing"
        source_url = self._image_location(candidate)
        self._apply_artwork(item, kind, source_url)
        if kind == "poster":
            self.record_poster_reset(item)
        logger.info(f"{text} | Set from {source_url}")
        return "Reset", source, "Updated"

    def upload_background(self, item, image, url=False):
        self.require(Capability.UPLOAD_BACKDROP)
        return self._upload_artwork(item, "backdrop", image, url=url)

    def upload_logo(self, item, image, url=False):
        self.require(Capability.UPLOAD_LOGO)
        return self._upload_artwork(item, "logo", image, url=url)

    def reload(self, item: _SiloReloadItem, force=False, exclude_elements=None) -> _SiloReloadItem:
        # Plex XML element exclusions do not apply to native JSON item reads.
        if isinstance(item, SiloCollection):
            data, etag = self.client.get_collection(item.id)
            item.apply(data, etag=etag)
            return item
        cached = vars(self).setdefault("_search_details", {}).get(item.content_id)
        loaded = vars(self).setdefault("_loaded_search_details", set())
        if cached is not None and not force and ("versions" in cached.data or item.content_id in loaded):
            item.apply(cached.data)
            return item
        self.require(Capability.RELOAD_ITEM_FORCE if force else Capability.RELOAD_ITEM)
        if item.type == "season" and item.data.get("series_id"):
            data, _headers = self.client.request("GET", f"/catalog/series/{_path_id(item.data['series_id'])}/seasons/{item.seasonNumber}")
            item.apply(data)
        else:
            item.apply(self._item_detail(item.content_id, force=force))
        self._search_details[item.content_id] = item
        loaded.add(item.content_id)
        if force:
            getattr(self, "_native_rating_details", {}).pop(item.content_id, None)
        return item

    def item_reload(self, item, exclude_elements=None):
        return self.reload(item)

    def overlay_bitrates(self, item):
        return [source.get("bitrate") for source in item.media_sources() or []]

    def overlay_version_count(self, item):
        sources = item.media_sources()
        return len(sources) if sources is not None else None

    def overlay_season_title(self, item):
        """Return an episode's season title, including custom names.

        Catalog episode cards carry no season title, so read the series' season list
        once per run (one request per series) and fall back to "Season N"/"Specials".
        """
        if item.data.get("season_title"):
            return item.data["season_title"]
        series_id = item.data.get("series_id")
        season = item.data.get("season_number")
        if series_id is not None and season is not None:
            titles = vars(self).setdefault("_overlay_season_titles", {})
            if series_id not in titles:
                series = SiloItem({"content_id": series_id, "type": "series", "title": item.grandparentTitle}, self)
                try:
                    titles[series_id] = {str(row.data.get("season_number")): row.title for row in self.list_seasons(series)}
                except Failed as err:
                    titles[series_id] = err
            found = titles[series_id]
            if isinstance(found, Failed):
                raise OverlayError(f"Overlay Warning: Season titles unavailable for '{item.grandparentTitle}': {found}")
            if found.get(str(season)):
                return found[str(season)]
        return item.parentTitle

    def fetch_overlay_value(self, item, variable_name):
        if not variable_name.startswith("silo_"):
            return super().fetch_overlay_value(item, variable_name)
        sources = {
            "silo_imdb_rating": ("rating_imdb", "imdb", 10, 1),
            "silo_tmdb_rating": ("rating_tmdb", "tmdb", 10, 1),
            "silo_tomatoes_rating": ("rating_rt_critic", "rt_critic", 100, 0.1),
            "silo_tomatoesaudience_rating": ("rating_rt_audience", "rt_audience", 100, 0.1),
            "silo_user_rating": ("user_rating", None, 5, 2),
        }
        if variable_name not in sources:
            raise Failed(f"Silo Error: Unknown native rating source: {variable_name}")
        if not hasattr(self, "_native_rating_details"):
            self._native_rating_details = {}
        if item.content_id not in self._native_rating_details:
            self._native_rating_details[item.content_id] = self._item_detail(item.content_id)
        detail = self._native_rating_details[item.content_id]
        field, source, maximum, factor = sources[variable_name]
        value = detail.get(field)
        if value is None and source:
            for rating in detail.get("ratings") or detail.get("rating_sources") or []:
                if rating.get("source") == source:
                    value = rating.get("score")
                    maximum, factor = 100, 0.1
                    break
        if util.is_missing_rating(value):
            return None
        minimum = 1 if field == "user_rating" else 0
        if not util.is_valid_rating(value, minimum=minimum, maximum=maximum):
            logger.warning(f"Silo Warning: Invalid {variable_name} value {value}; expected {minimum} to {maximum}")
            return None
        return float(cast("str | int | float", value)) * factor

    def update_native_ratings(self, item, updates):
        provider = {field: value for field, value in updates.items() if field != "user_rating"}
        if provider:
            data = self.client.update_metadata(item.content_id, provider)
            if isinstance(data, dict):
                item.apply(data)
            item.data.update(provider)
            vars(self).get("_native_rating_details", {}).pop(item.content_id, None)
        if "user_rating" in updates:
            self.client.set_user_rating(item.content_id, updates["user_rating"])
            item.data["user_rating"] = updates["user_rating"]
        vars(self).get("_native_rating_details", {}).pop(item.content_id, None)
        if "_search_details" in self.__dict__:
            self._search_details[item.content_id] = item

    def update_collection_details(self, collection, summary, details):
        """Apply native collection metadata without Plex's automatic label edits."""
        self.item_reload(collection)
        for field in ("sort_title", "label", "label.remove", "label.sync", "content_rating", "collection_mode", "collection_filtering"):
            if field in details:
                logger.warning(f"Silo Warning: Collection {field} is not supported by this adapter; skipping {field}")
        payload = {}
        if summary and str(summary) != collection.summary:
            payload["description"] = str(summary)
        if "collection_order" in details:
            order = details["collection_order"]
            try:
                sort_config = self._collection_sort_config(order)
            except Failed:
                logger.warning(f"Silo Warning: Collection order {order} is not supported; skipping collection_order")
            else:
                if sort_config != (collection.data.get("sort_config") or {}):
                    payload["sort_config"] = sort_config
        updated = []
        if payload:
            data, etag = self.client.update_collection(collection.id, payload, collection.etag)
            collection.apply({**payload, **(data or {})}, etag=etag)
            logger.info("Collection metadata updated")
            updated.append("Metadata")
        if any(key in details for key in ("visible_library", "visible_home", "visible_shared")):
            changed = CollectionVisibility(self.client, self.library_id).update(collection, details)
            if changed:
                updated.append("Visibility")
            flags = ", ".join(f"{key}={str(details[key]).lower()}" for key in ("visible_library", "visible_home", "visible_shared") if key in details)
            logger.info(f"Silo Visibility: {self.name} | {collection.title} | {flags} | {'Updated' if changed else 'Unchanged'}")
        if "silo_shelf" in details:
            name = details["silo_shelf"]
            shelves = self.client.list_shelves(self.library_id)
            matches = [shelf for shelf in shelves if str(shelf.get("name", "")).casefold() == name.casefold()]
            if len(matches) > 1 or matches and matches[0].get("kind") != "regular":
                raise Failed(f"Silo Error: Shelf '{name}' is ambiguous or reserved; choose a regular shelf")
            shelf = matches[0] if matches else self.client.create_shelf(self.library_id, name)
            if not isinstance(shelf, dict) or not shelf.get("id"):
                raise Failed(f"Silo Error: Shelf '{name}' response has no ID")
            sections: dict[str, int] = getattr(self, "_silo_shelf_sections", {})
            self._silo_shelf_sections = sections
            section = details.get("_silo_shelf_section")
            changed = self.client.place_on_shelf(self.library_id, shelf["id"], collection.id)
            if section is not None:
                previous_section = sections.get(shelf["id"])
                if previous_section is not None:
                    section = min(section, previous_section)
                sections[shelf["id"]] = section
            if self.client.order_shelves(self.library_id, sections):
                changed = True
            if section is not None:
                logger.info(f"Silo Shelf Section: {self.original_mapping_name} | {name} | {section}")
                if len(sections) > 1:
                    logger.info(f"Silo Shelf Order: {self.original_mapping_name} | {','.join(str(value) for value in sorted(sections.values()))}")
            logger.info(f"Silo Shelf: {self.original_mapping_name} | {name} | {collection.title} | {'Assigned' if changed else 'Unchanged'}")
            if changed:
                updated.append("Shelf")
        return updated

    @staticmethod
    def _collection_sort_config(order):
        if order in ("custom", "custom.asc", "custom.desc"):
            return {}
        if order == "release":
            return {"field": "release_date", "order": "asc"}
        if order == "alpha":
            return {"field": "title", "order": "asc"}
        field, _, direction = str(order).rpartition(".")
        fields = {"title": "title", "release": "release_date", "added": "added_at", "year": "year", "duration": "runtime", "content_rating": "content_rating"}
        if field not in fields or direction not in ("asc", "desc"):
            raise Failed(f"Silo Error: Unsupported collection order: {order}")
        return {"field": fields[field], "order": direction}

    def sort_collection_items(self, collection, items, order):
        if isinstance(order, list):
            if len(order) != 1:
                logger.warning("Silo Warning: Collection sorting accepts one sort field; skipping collection_order")
                return
            try:
                config = self._collection_sort_config(order[0])
            except Failed:
                logger.warning(f"Silo Warning: Collection order {order} is not supported; skipping collection_order")
                return
            self.item_reload(collection)
            if config != collection.data.get("sort_config"):
                data, etag = self.client.update_collection(collection.id, {"sort_config": config}, collection.etag)
                collection.apply({"sort_config": config, **(data or {})}, etag=etag)
            return
        if order not in ("custom", "custom.asc", "custom.desc"):
            logger.warning(f"Silo Warning: Collection order {order} is not supported; skipping collection_order")
            return
        if collection.smart:
            logger.warning("Silo Warning: Explicit item ordering requires a manual collection; skipping collection_order")
            return
        members = self.client.collection_items(collection.id)
        if any(not (row.get("media_item_id") or row.get("content_id")) or not isinstance(row.get("position"), int) for row in members):
            raise Failed("Silo Error: Invalid collection membership response; sorting aborted before changes")
        members.sort(key=lambda row: row["position"])
        positions = {_member_id(row): row.get("position", index) for index, row in enumerate(members)}
        desired = list(dict.fromkeys(str(item.content_id) for item in (list(reversed(items)) if order == "custom.desc" else items)))
        # Preserve append-mode members absent from the current builder result.
        desired.extend(key for key in positions if key not in desired)
        if any(key not in positions for key in desired):
            raise Failed("Silo Error: Collection membership changed before sorting; rerun to refresh it")
        slots = list(range(len(desired)))
        if self.shares_collection(collection):
            # Other libraries' items keep their places, and this library's items are ordered around them, so libraries
            # that order the same collection don't undo each other's work.
            own = self._member_ids_in_library(positions, self.library_id) | {str(item.content_id) for item in items}
            ordered = iter([key for key in desired if key in own])
            desired = [next(ordered) if key in own else key for key in positions]
            if len(set(positions.values())) == len(positions):
                slots = list(positions.values())
        for position, key in zip(slots, desired):
            original_position = positions[key]
            if original_position == position:
                continue
            self.client.remove_collection_item(collection.id, key)
            try:
                self.client.add_collection_item(collection.id, key, position=position)
            except Failed as error:
                try:
                    self.client.add_collection_item(collection.id, key, position=original_position)
                except Failed as restore_error:
                    raise Failed(f"Silo Error: Sorting failed and membership could not be restored for {key}: {restore_error}") from error
                raise

    def edit_tags(self, attr, obj, add_tags=None, remove_tags=None, sync_tags=None, do_print=True, locked=True, is_locked=None):
        field = TAG_FIELDS.get(attr)
        if field is None:
            logger.warning(f"Silo Warning: Metadata attribute {attr} is not supported; skipping")
            return
        self.require(Capability.SYNC_TAGS)
        current = list(getattr(obj, field, None) or [])
        if sync_tags is not None:
            updated = list(sync_tags)
        else:
            updated = [tag for tag in current if tag not in (remove_tags or [])]
            updated.extend(tag for tag in (add_tags or []) if tag not in updated)
        self.client.update_metadata(obj.content_id, {field: updated})
        obj.apply({field: updated})
        if do_print:
            logger.info(f"{obj.title} | {attr} | {', '.join(updated)}")
        return ", ".join(updated)

    def get_tags(self, tag):
        if tag == "country":
            if not hasattr(self, "_country_values"):
                data, _ = self.client.request("GET", "/catalog/filters", params={"source": "query", "library_id": self.library_id, "type": _media_type(self, None), "skip_technical": "true"})
                self._country_values = (data or {}).get("countries") or []
            names = {self._country_names().get(value.upper(), value) for value in self._country_values if isinstance(value, str) and value.strip()}
            return [SimpleNamespace(key=name, title=name) for name in sorted(names)]
        if tag in ("decade", "year"):
            years = {int(str(item.year)) for item in self.get_all(ignore_schedule_scope=True) if not isinstance(item.year, bool) and str(item.year).isascii() and str(item.year).isdecimal() and 1 <= int(str(item.year)) <= 9999}
            if tag == "decade":
                return [SimpleNamespace(key=str(year), title=f"{year}s") for year in sorted({year // 10 * 10 for year in years})]
            return [SimpleNamespace(key=str(year), title=str(year)) for year in sorted(years)]
        if tag in ("contentRating", "content_rating"):
            names = {item.data.get("content_rating") for item in self.get_all(ignore_schedule_scope=True)}
            return [SimpleNamespace(key=name, title=name) for name in sorted(name for name in names if isinstance(name, str) and name.strip())]
        if tag in ("resolution", "episode.resolution"):
            names = set()
            for item in self._local_search_items(builder_level="episode" if tag.startswith("episode.") else None, ignore_schedule_scope=True):
                values = [version.get("resolution") for version in item.data.get("versions") or []]
                if not any(values):
                    values = [(item.data.get("overlay_summary") or {}).get("resolution")]
                for value in values:
                    if value is not None and str(value).strip():
                        resolution = _resolution_value(value)
                        names.add({"2160p": "4k", "4320p": "8k", "1440p": "2k"}.get(resolution, resolution[:-1] if re.fullmatch(r"\d+p", resolution) else resolution))
            return [SimpleNamespace(key=name, title=name) for name in sorted(names)]
        if tag in ("audioLanguage", "audio_language", "episode.audioLanguage", "episode.audio_language", "subtitleLanguage", "subtitle_language", "episode.subtitleLanguage", "episode.subtitle_language"):
            level = "episode" if tag.startswith("episode.") else None
            tracks = ("subtitle_tracks", "external_subtitles") if "subtitle" in tag else ("audio_tracks",)
            names = set()
            for item in self._local_search_items(builder_level=level, ignore_schedule_scope=True):
                for version in item.data.get("versions") or []:
                    for field in tracks:
                        for track in version.get(field) or []:
                            language = track.get("language")
                            if isinstance(language, str) and language.strip():
                                names.add(language.strip().lower())
            return [SimpleNamespace(key=name, title=name) for name in sorted(names)]
        field = TAG_FIELDS.get(tag)
        if field is None:
            raise Failed(f"Silo Error: Dynamic collection tag '{tag}' is not supported; supported tags: {', '.join(TAG_FIELDS)}, audio_language, subtitle_language, content_rating, resolution, decade, year")
        names = {name for item in self.get_all(ignore_schedule_scope=True) for name in getattr(item, field, []) if isinstance(name, str) and name.strip()}
        return [SimpleNamespace(key=name, title=name) for name in sorted(names, key=lambda name: (name.casefold(), name))]

    def _country_names(self):
        names = getattr(getattr(self.config, "TMDb", None), "iso_3166_1", {})
        names = {str(code).upper(): name for code, name in names.items()} if isinstance(names, dict) else {}
        for code, name in {"SU": "Soviet Union", "CS": "Czechoslovakia", "XC": "Czechoslovakia", "YU": "Yugoslavia", "XK": "Kosovo"}.items():
            names.setdefault(code, name)
        return names

    def item_labels(self, item):
        self.require(Capability.GET_ITEM_LABELS)
        return []

    def find_poster_url(self, item):
        return item.posterUrl

    def asset_directories(self, item):
        if isinstance(item, SiloCollection) and self.collection_asset_directory:
            return self.collection_asset_directory
        return self.asset_directory

    def asset_search_paths(self, item, item_dir=None, folder_name=None, asset_directory=None, folders_only=False):
        from modules.plex import Plex

        name = item if isinstance(item, (str, SiloItem)) else item.title
        return Plex.asset_search_paths(cast("Plex", self), name, item_dir=item_dir, folder_name=folder_name, asset_directory=asset_directory, folders_only=folders_only)

    def find_item_assets(self, item, item_asset_directory=None, asset_directory=None, folder_name=None, read_only=False, listings=None):
        # The filesystem resolver also accepts a title; it makes no Plex requests.
        from modules.plex import Plex

        directories = self.asset_directories(item) if asset_directory is None else asset_directory
        name = item if isinstance(item, (str, SiloItem)) else item.title
        return Plex.find_item_assets(cast("Plex", self), name, item_asset_directory=item_asset_directory, asset_directory=directories, folder_name=folder_name, read_only=read_only, listings=listings)

    def overlay_poster_location(self, item):
        identity = _poster_identity(self.find_poster_url(item))
        return f"silo-artwork-v1:{identity}" if identity else None

    def refresh_overlay_poster(self, item):
        # The upload response already supplied the selected artwork URL.
        vars(self).setdefault("_reset_posters", set()).discard(str(item.ratingKey))

    def item_posters(self, item, providers=None):
        if providers == []:
            poster = self.find_poster_url(item)
            if str(item.ratingKey) in vars(self).get("_reset_posters", set()):
                return poster
            cache = getattr(self.config, "Cache", None)
            table = getattr(self, "image_table_name", None)
            if not cache or not table:
                return None
            previous, compare = cache.query_overlay_poster(item.ratingKey, f"{table}_overlays")
            if not previous or not poster:
                return None
            identity = self.overlay_poster_location(item)
            if not previous.startswith("silo-artwork-v1:"):
                # Pre-versioned records identify the original, not the applied
                # image. Silo strips EXIF, so neither tmdb/ nor local/ artwork
                # is safe to treat as a replacement until a baseline is saved.
                cache.update_overlay_poster(item.ratingKey, f"{table}_overlays", identity, compare)
                return None
            return poster if previous != identity else None
        # Silo strips the marker that would show whether the current poster has overlays, so never offer that poster.
        poster = self._original_poster_url(item, providers)
        if not poster:
            raise Failed("Silo Error: No poster without overlays found on Silo or TMDb")
        return poster

    def bulk_reload(self, items, force=False):
        items = list(items)
        logger.info(f"Loading Silo item details: {len(items)} items")
        try:
            for index, item in enumerate(items, 1):
                logger.ghost(f"Loading Silo item details: {index}/{len(items)} {item.title}")
                self.reload(item, force=force)
                if index % 200 == 0:
                    logger.info(f"Loaded details: {index}/{len(items)}")
        finally:
            logger.exorcise()
        logger.info(f"Loaded details: {len(items)}/{len(items)}")

    def get_item_display_title(self, item, sort=False):
        return (item.data.get("sort_title") or item.title) if sort else util.item_title(item)

    def _persistent_catalog_cache(self):
        from modules.cache import Cache

        cache = getattr(self.config, "Cache", None)
        if not isinstance(cache, Cache):
            return None, None
        principal = hashlib.sha256(str(self.server.token).encode()).hexdigest()
        scope = json.dumps(["silo_catalog_v1", self.client.base, principal, self.server.profile_id, self.library_id])
        registrations = self.client.__dict__.setdefault("_persistent_catalog_caches", {})
        registrations[(id(cache), scope)] = (cache, scope)
        return cache, scope

    def _item_detail(self, content_id, force=False):
        cache, scope = self._persistent_catalog_cache()
        resource = f"item:{content_id}"
        detail = cache.query_silo_response(scope, resource) if cache and not force else None
        if not isinstance(detail, dict):
            detail = self.client.get_item(content_id, library_id=self.library_id)
            if cache and isinstance(detail, dict):
                cache.update_silo_response(scope, resource, detail)
        return detail

    def get_all(self, builder_level=None, load=False, ignore_schedule_scope=False, target_keys=None):
        self.require(Capability.GET_ALL_ITEMS)
        if target_keys is not None:
            return [self.fetch_item(key) for key in target_keys]
        media_type = _media_type(self, builder_level)
        catalogs = vars(self).setdefault("_catalog_items_by_type", {})
        if load:
            vars(self).pop("_episode_air_date_index", None)
            vars(self).pop("_episode_media_index", None)
        if load and not builder_level:
            catalogs.clear()
        if not load and media_type in catalogs:
            return list(catalogs[media_type])
        if not builder_level and self._all_items and not load:
            catalogs[media_type] = list(self._all_items)
            return list(self._all_items)
        if media_type == "season":
            # /catalog supports series and episodes, but has no season scope.
            items = [season for show in self.get_all(load=load) for season in self.list_seasons(show)]
            catalogs[media_type] = items
            details = vars(self).setdefault("_search_details", {})
            details.update({item.content_id: item for item in items})
            logger.info(f"Loaded {len(items)} Seasons")
            return list(items)
        label = _load_label(self, builder_level)
        cache, scope = self._persistent_catalog_cache()
        resource = f"catalog:{media_type}"
        cached_cards = cache.query_silo_response(scope, resource) if cache and not load else None
        pages = self.client.catalog_pages(self.library_id, media_type=media_type)
        if isinstance(cached_cards, list):
            # The saved catalog keeps each item's IDs across runs, but which items are in the library has to come from the
            # server every run: listing it is one request per 200 items, and otherwise new items stay hidden until the cache expires.
            current_cards = [card for page_items, _total in pages for card in page_items]
            current_by_id = {str(card.get("content_id")): card for card in current_cards}
            cached_by_id = {str(card.get("content_id")): card for card in cached_cards}
            added = current_by_id.keys() - cached_by_id.keys()
            removed = cached_by_id.keys() - current_by_id.keys()
            if not added and not removed and len(current_cards) == len(cached_cards):
                # The membership check also supplies fresh artwork URLs. Keep cached
                # metadata and provider IDs, but never reuse its temporary URLs.
                cards = [{**{key: value for key, value in card.items() if not key.endswith("_url")}, **{key: value for key, value in current_by_id[str(card.get("content_id"))].items() if key.endswith("_url")}} for card in cached_cards]
                items = [SiloItem(card, self) for card in cards]
                catalogs[media_type] = items
                if not builder_level:
                    self._all_items = list(items)
                logger.info(f"Loaded {len(items)} {label} from persistent Silo cache")
                return list(items)
            logger.info(f"Silo {label} library membership changed; refreshing cached catalog ({len(added)} added, {len(removed)} removed)")
            for action, identities, by_id in (("Added", added, current_by_id), ("Removed", removed, cached_by_id)):
                for identity in sorted(identities):
                    logger.debug(f"{action}: {by_id[identity].get('title') or 'Unknown title'} [ID: {identity}]")
            pages = [(current_cards, len(current_cards))]
        logger.info(f"Loading All {label} from Library: {self.name}")
        items = []
        catalog_cards = []
        total = None
        for page_items, page_total in pages:
            if isinstance(page_total, int):
                total = page_total
            for card in page_items:
                item = self._item_with_ids(card)
                items.append(item)
                catalog_cards.append({**card, "tmdb_id": item.tmdb_id, "tvdb_id": item.tvdb_id, "imdb_id": item.imdb_id})
                overall = total if isinstance(total, int) and total >= len(items) else len(items)
                logger.ghost(f"Loaded: {len(items)}/{overall}")
            if page_items:
                overall = total if isinstance(total, int) and total >= len(items) else len(items)
                logger.exorcise()
                logger.info(f"Loaded: {len(items)}/{overall}")
        logger.info(f"Loaded {len(items)} {label}")
        if cache:
            cache.update_silo_response(scope, resource, catalog_cards)
        catalogs[media_type] = list(items)
        if not builder_level:
            self._all_items = list(items)
        return items

    def get_items_added_since(self, builder_level, cutoff):
        self.require(Capability.SEARCH_ADDED)
        # Silo has no gte for dates, and searches only shows in a show library unless a type is given.
        after = (cutoff - timedelta(microseconds=1)).isoformat()
        groups = [{"match": "all", "rules": [{"field": "added_at", "op": "gt", "value": after}]}]
        cards = self.client.query(self.library_id, {"groups": groups, "media_scope": _media_type(self, builder_level)})
        return [SiloItem(card, self) for card in cards]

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
            item.apply(self._item_detail(item.content_id))
        if self.is_movie:
            return item.tmdb_id, None, item.imdb_id
        return item.tmdb_id, item.tvdb_id, item.imdb_id

    def list_seasons(self, item):
        data, _headers = self.client.request("GET", f"/catalog/series/{_path_id(item.content_id)}/seasons")
        rows = data.get("items") if isinstance(data, dict) else data
        return [SiloItem({**row, "type": "season", "series_id": item.content_id, "series_title": item.title}, self) for row in rows or []]

    def list_episodes(self, item):
        season = item.data.get("season_number")
        if season is None:
            return []
        series_id = item.data.get("series_id") or item.content_id
        data, _headers = self.client.request("GET", f"/catalog/series/{_path_id(series_id)}/seasons/{season}/episodes")
        rows = data.get("items") if isinstance(data, dict) else data
        return [SiloItem({**row, "type": "episode", "series_id": series_id, "season_number": season, "series_title": item.parentTitle, "season_title": item.title}, self) for row in rows or []]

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
        if any(kwargs.get(name) for name in ("label", "labels")):
            self.require(Capability.GET_ITEM_LABELS)
        self.require(Capability.SEARCH_TITLE if title else Capability.SEARCH_FULL_TEXT)
        cards = self.client.browse(self.library_id, media_type=libtype or _media_type(self, None), query=title, limit=maxresults or 50)
        return [SiloItem(card, self) for card in cards]

    def fetch_item(self, item) -> SiloItem:
        cached = getattr(self, "_search_details", {}).get(getattr(item, "content_id", item))
        if cached is not None:
            return cached
        if isinstance(item, SiloItem):
            return cast(SiloItem, self.reload(item))
        return cast(SiloItem, self.reload(SiloItem({"content_id": item}, self)))

    def get_all_collections(self, label=None):
        if label:
            return []
        return self._collections()

    def get_collection(self, data, force_search=False, debug=True):
        self.require(Capability.GET_COLLECTION_BY_NAME)
        if isinstance(data, SiloCollection):
            return data
        title = data if isinstance(data, str) else str(getattr(data, "title", data))
        matches = [collection for collection in self._collections() if str(collection.title).casefold() == title.casefold()]
        if not matches:
            if debug:
                logger.debug(f"Looking for: {data}")
            raise Failed(f"Silo Error: Collection {data} not found")
        if len(matches) > 1:
            logger.warning(f"Silo Warning: Multiple collections found with title '{title}', using the first exact match")
        return matches[0]

    def get_collection_items(self, collection, smart_label_collection):
        if smart_label_collection:
            self.require(Capability.GET_ITEM_LABELS)
        target = self._collection(collection)
        self.require(Capability.GET_COLLECTION_ITEMS)
        if target.smart and target.data.get("query_definition"):
            return [SiloItem(card, self) for card in self.client.preview(self.smart_filter(target))]
        members = self.client.collection_items(target.id)
        if self.shares_collection(target):
            # The other libraries' items are theirs to sync, so this library never sees or removes them.
            own = self._member_ids_in_library([_member_id(member) for member in members], self.library_id)
            members = [member for member in members if _member_id(member) in own]
        return [SiloItem(member, self) for member in members]

    def shares_collection(self, collection):
        """Whether ``collection`` belongs to this library and at least one other.

        Applies whatever ``collection_scope`` is, because a collection can also be attached to more libraries in Silo itself.
        """
        library_ids = getattr(collection, "library_ids", None) or []
        return str(self.library_id) in library_ids and len(library_ids) > 1

    def shared_collection_count(self, collection):
        if collection.smart:
            return len(self.client.query(self.library_id, self.smart_filter(collection)))
        return len(self.get_collection_items(collection, False))

    def _member_ids_in_library(self, member_ids, library_id):
        """Returns the ``member_ids`` that ``library_id`` holds. Seasons and episodes are matched by their show.

        Silo's member rows don't say which library an item is in, and an item can be in several.
        """
        if str(library_id) == str(self.library_id):
            held = {str(item.content_id) for item in self.get_all(ignore_schedule_scope=True)}
        else:
            catalogs = vars(self).setdefault("_other_library_item_ids", {})
            if library_id not in catalogs:
                catalogs[library_id] = {str(card.get("content_id")) for card in self.client.browse(library_id)}
            held = catalogs[library_id]
        found = set()
        for member_id in member_ids:
            if member_id in held:
                found.add(member_id)
            elif not member_id.startswith(("movie-", "series-")) and str(self._item_detail(member_id).get("series_id") or "") in held:
                found.add(member_id)
        return found

    def _attach_shared_collection(self, title, query=None):
        """With ``collection_scope: shared``, adds this library to the server's collection named ``title``.

        ``query`` is the smart collection's rules, or None for an ordinary collection. Returns None when a separate collection is needed.
        """
        if self.server.collection_scope != "shared":
            return None
        named = [SiloCollection(record, library=self) for record in self.client.list_collections() if str(record.get("title") or "").casefold() == str(title).casefold()]
        if not named:
            return None
        if query is None:
            matches = [collection for collection in named if collection.data.get("collection_type") == "manual"]
        else:
            matches = [collection for collection in named if collection.smart and self._can_share_rules(collection.data.get("query_definition"), query)]
        if len(matches) != 1:
            if matches:
                reason = f"{len(matches)} other libraries' collections have that name"
            elif query is not None and any(collection.smart for collection in named):
                reason = "its rules differ from the existing collection's"
            else:
                reason = f"the existing collection is not {'an ordinary' if query is None else 'a smart'} collection"
            logger.warning(f"Silo Warning: Creating a separate collection {title} for {self.name}, because {reason}")
            return None
        collection = matches[0]
        # Read the current record: the update replaces the whole library list.
        data, etag = self.client.get_collection(collection.id)
        collection.apply(data, etag=etag)
        payload: dict[str, object] = {"library_ids": [*collection.library_ids, str(self.library_id)]}
        if query is not None:
            if not self._can_share_rules(collection.data.get("query_definition"), query):
                raise Failed(f"Silo Error: The rules of collection {title} changed while sharing it; rerun to refresh them")
            shared_query = self._shared_query(collection, query)
            if shared_query != collection.data.get("query_definition"):
                payload["query_definition"] = shared_query
        data, etag = self.client.update_collection(collection.id, payload, etag)
        collection.apply({**payload, **(data or {})}, etag=etag)
        logger.info(f"Collection {collection.title} is now shared with {self.name}")
        return collection

    def _is_library_query(self, query):
        """Whether ``query`` selects from this library alone, as the ones Kometa builds do."""
        return [str(value) for value in query.get("library_ids") or []] == [str(self.library_id)]

    def _can_share_rules(self, stored, query):
        if not isinstance(stored, dict) or _query_rules(stored) != _query_rules(query):
            return False
        if self._is_library_query(query):
            return bool(stored.get("library_ids")) and {stored.get("media_scope"), query.get("media_scope")} <= {"movie", "series", "video"}
        # A hand-written query already says which libraries it covers, so it is shared only as it stands.
        return stored.get("media_scope") == query.get("media_scope") and {str(value) for value in stored.get("library_ids") or []} == {str(value) for value in query.get("library_ids") or []}

    def _shared_query(self, collection, query):
        """Returns ``query`` widened to the other libraries that ``collection`` already selects from."""
        stored = collection.data.get("query_definition") or {}
        if not self._is_library_query(query):
            return query
        others = [str(value) for value in stored.get("library_ids") or [] if str(value) in collection.library_ids and str(value) != str(self.library_id)]
        if not others:
            return query
        scope = query.get("media_scope")
        return _query_document({**query, "library_ids": [*others, str(self.library_id)], "media_scope": scope if stored.get("media_scope") == scope else "video"})

    def get_collection_name_and_items(self, collection, smart_label_collection):
        if isinstance(collection, SiloCollection):
            return collection.title, self.get_collection_items(collection, smart_label_collection)
        # The builder passes a name when its initial lookup found no collection.
        # Plex creates manual collections implicitly when the first items are added.
        return str(collection), []

    def create_blank_collection(self, title):
        self.require(Capability.CREATE_COLLECTION)
        try:
            return self.get_collection(title, debug=False)
        except Failed:
            pass
        shared = self._attach_shared_collection(title)
        if shared is not None:
            return shared
        data, etag = self.client.create_collection({"title": title, "library_id": self.library_id, "collection_type": "manual"})
        return SiloCollection(data, etag=etag, library=self)

    def alter_collection(self, items, collection, smart_label_collection=False, add=True):
        if smart_label_collection:
            self.require(Capability.ADD_TAG if add else Capability.REMOVE_TAG)
        self.require(Capability.ADD_COLLECTION_ITEMS if add else Capability.REMOVE_COLLECTION_ITEMS)
        target = self.create_blank_collection(collection) if add and isinstance(collection, str) else self._collection(collection)
        items = list(items)
        first = 0
        if add and items and self.shares_collection(target):
            # After the other libraries' items, instead of between them.
            first = max((row.get("position") or 0 for row in self.client.collection_items(target.id)), default=-1) + 1
        for index, item in enumerate(items):
            content_id = item.content_id if isinstance(item, SiloItem) else getattr(item, "ratingKey", item)
            if add:
                logger.ghost(f"Adding ({index + 1}/{len(items)}) {getattr(item, 'title', content_id)} to collection: {target.title}")
                self.client.add_collection_item(target.id, content_id, position=first + index)
            else:
                logger.ghost(f"Removing ({index + 1}/{len(items)}) {getattr(item, 'title', content_id)} from collection: {target.title}")
                self.client.remove_collection_item(target.id, content_id)
        logger.exorcise()

    def delete_collection(self, obj, notify=True, delete_message=None):
        self.require(Capability.DELETE_COLLECTION)
        target = self._collection(obj)
        if self.shares_collection(target) and self._leave_shared_collection(target):
            return False
        # Silo refuses to delete a collection that a Home or library section shows (409), and visible_home,
        # visible_shared and visible_library create those sections.
        sections = CollectionVisibility(self.client, self.library_id).remove(target)
        if sections:
            logger.info(f"Removed {sections} Silo section{'s' if sections > 1 else ''} showing collection {target.title}")
        etag = None if sections else target.etag
        if not etag:
            _data, etag = self.client.get_collection(target.id)
        self.client.delete_collection(target.id, etag or "*")
        self.stats["deleted"] += 1
        if notify:
            self.notify_delete(delete_message or f"Collection {target.title} deleted")
        return target

    def _leave_shared_collection(self, collection):
        """Takes this library and its items out of a collection that other libraries still use.

        Returns False, changing nothing, when no other library has items in it, so the collection can be deleted.
        """
        others = [library_id for library_id in collection.library_ids if library_id != str(self.library_id)]
        removed = []
        if not collection.smart:
            members = [_member_id(member) for member in self.client.collection_items(collection.id)]
            kept = set(members) - self._member_ids_in_library(members, self.library_id)
            for library_id in others:
                # An item can be in several libraries, and stays for as long as one of them uses the collection.
                kept |= self._member_ids_in_library([member for member in members if member not in kept], library_id)
            if not kept:
                return False
            removed = [member for member in members if member not in kept]
            for member in removed:
                self.client.remove_collection_item(collection.id, member)
        CollectionVisibility(self.client, self.library_id).remove(collection, library_only=True)
        data, etag = self.client.get_collection(collection.id)
        collection.apply(data, etag=etag)
        payload: dict[str, object] = {"library_ids": [library_id for library_id in collection.library_ids if library_id != str(self.library_id)]}
        query = collection.data.get("query_definition")
        if collection.smart and isinstance(query, dict):
            remaining = [value for value in query.get("library_ids") or [] if str(value) != str(self.library_id)]
            if remaining and len(remaining) != len(query["library_ids"]):
                payload["query_definition"] = _query_document({**query, "library_ids": remaining})
        if payload["library_ids"]:
            self.client.update_collection(collection.id, payload, etag)
        logger.info(f"Collection {collection.title} kept because other libraries use it; removed {self.name}{'' if collection.smart else f' and {len(removed)} of its items'}")
        return True

    def delete(self, obj, notify=True, delete_message=None):
        if isinstance(obj, SiloCollection):
            return self.delete_collection(obj, notify=notify, delete_message=delete_message)
        self.require(Capability.DELETE_ITEM)

    def create_smart_collection(self, title, smart_type, uri_args, ignore_blank_results):
        self.require(Capability.NATIVE_SMART_COLLECTIONS)
        query = _query_document(uri_args)
        if not ignore_blank_results and not self.client.preview(query):
            raise Failed(f"Silo Error: No items for smart collection: {title}")
        try:
            return self.get_collection(title, debug=False)
        except Failed:
            pass
        shared = self._attach_shared_collection(title, query=query)
        if shared is not None:
            return shared
        data, etag = self.client.create_collection({"title": title, "library_id": self.library_id, "collection_type": "smart", "query_definition": query})
        return SiloCollection(data, etag=etag, library=self)

    def build_native_filter(self, definition, default_sort=None):
        """Translate native metadata and relative date filters without Plex URIs."""
        if not isinstance(definition, dict):
            raise Failed("Silo Error: smart_filter must be a mapping")
        if "groups" in definition:
            return None, "Silo native query", definition
        allowed = {"all", "any", "sort_by", "limit", "type", "validate"}
        if set(definition) - allowed or ("all" in definition and "any" in definition):
            raise Failed("Silo Error: smart_filter requires one all/any group; unsupported filter options")
        match = "any" if "any" in definition else "all"
        filters = definition.get(match)
        if not isinstance(filters, dict) or not filters:
            raise Failed("Silo Error: smart_filter requires a nonempty all/any group")
        groups = []
        fields = {"release": "release_date", "added": "added_at"}
        for name, value in filters.items():
            field, _, modifier = name.partition(".")
            if field in ("decade", "year"):
                operators = {"": "is", "is": "is", "not": "is_not", "isnot": "is_not"}
                if field == "year":
                    operators.update({op: op for op in ("gt", "gte", "lt", "lte")})
                if modifier not in operators:
                    raise BuilderValidationError(f"Silo Error: smart_filter {name} is unsupported")
                years = []
                for entry in value if isinstance(value, list) else [value]:
                    text = str(entry).strip()
                    if field == "decade":
                        text = text.removesuffix("s")
                    if isinstance(entry, bool) or not text.isascii() or not text.isdecimal() or not 1 <= int(text) <= 9999:
                        raise BuilderValidationError(f"Silo Error: smart_filter {name} requires valid years")
                    years.append(int(text) // 10 * 10 if field == "decade" else int(text))
                if not years:
                    raise BuilderValidationError(f"Silo Error: smart_filter {name} requires valid years")
                op = operators[modifier]
                groups.append({"match": "all" if op == "is_not" else "any", "rules": [{"field": field, "op": op, "value": year} for year in years]})
                continue
            if field in TAG_FIELDS or field in PERSON_FIELDS or field in ("audio_language", "subtitle_language", "content_rating", "resolution"):
                if modifier not in ("", "is", "not", "isnot"):
                    raise Failed(f"Silo Error: smart_filter {name} is unsupported")
                values = value if isinstance(value, list) else [entry.strip() for entry in value.split(",") if entry.strip()] if isinstance(value, str) else [value]
                if field in ("content_rating", "resolution"):
                    values = [str(v) if isinstance(v, int) and not isinstance(v, bool) else v for v in values]
                if not values or any(not isinstance(v, str) or not v.strip() for v in values):
                    raise Failed(f"Silo Error: smart_filter {name} requires nonempty tag names")
                values = [str(entry) for entry in values]
                if field == "content_rating" and any(entry.casefold() == "none" for entry in values):
                    raise Failed("Silo Error: Explicit unrated content filters require local matching")
                if field in ("audio_language", "subtitle_language"):
                    values = [v.strip().lower() for v in values]
                elif field == "resolution":
                    values = [_resolution_value(v) for v in values]
                elif field == "country":
                    names = self._country_names()
                    aliases = {"united states": "US", "south korea": "KR", "north korea": "KP", "russia": "RU", "taiwan": "TW"}
                    expanded = []
                    for value in values:
                        expanded.append(value)
                        expanded.extend(code for code, country in names.items() if country.casefold() == value.casefold())
                        code = aliases.get(value.casefold())
                        if code:
                            expanded.append(code)
                        elif value.upper() in names:
                            expanded.append(names[value.upper()])
                    values = list(dict.fromkeys(expanded))
                negative = modifier in ("not", "isnot")
                groups.append({"match": "all" if negative else "any", "rules": [{"field": field, "op": "is_not" if negative else "is", "value": v} for v in values]})
                continue
            native_numbers = {
                "duration": ("runtime", 1),
                "runtime": ("runtime", 1),
                "bitrate": ("bitrate", 1),
                "critic_rating": ("rating_rt_critic", 10),
                "audience_rating": ("rating_rt_audience", 10),
                **{key: (key, 1) for key in ("rating_imdb", "rating_tmdb", "rating_rt_critic", "rating_rt_audience")},
            }
            if field in native_numbers and modifier in ("", "is", "not", "isnot", "gt", "gte", "lt", "lte"):
                compile_selector({name: value})
                native, scale = native_numbers[field]
                op = {"": "is", "not": "is_not", "isnot": "is_not", "is": "is"}.get(modifier, modifier)
                entries = value if isinstance(value, list) else [value]
                groups.append({"match": "all" if op == "is_not" else "any", "rules": [{"field": native, "op": op, "value": float(entry) * scale} for entry in entries]})
                continue
            if field in ("original_language", "type", "status", "show_title", "title") and modifier in ("", "is", "not", "isnot"):
                if field in ("title", "show_title") and modifier in ("not", "isnot"):
                    raise Failed(f"Silo Error: {name} requires local matching")
                compile_selector({name: value})
                entries = value if isinstance(value, list) else [value]
                negative = modifier in ("not", "isnot")
                op = "contains" if modifier == "" and field in ("title", "show_title") else "is_not" if negative else "is"
                groups.append({"match": "all" if negative else "any", "rules": [{"field": field, "op": op, "value": entry} for entry in entries]})
                continue
            if field in ("hdr", "watched", "in_watchlist") and modifier in ("", "is", "not", "isnot"):
                compile_selector({name: value})
                negative = modifier in ("not", "isnot")
                groups.append({"match": "all" if negative else "any", "rules": [{"field": field, "op": "is", "value": not entry if negative else entry} for entry in (value if isinstance(value, list) else [value])]})
                continue
            if name not in fields or isinstance(value, bool) or not str(value).isdigit() or int(value) <= 0:
                raise Failed(f"Silo Error: smart_filter {name} is unsupported; supported relative date filters are release and added with positive day counts")
            groups.append({"match": match, "rules": [{"field": fields[name], "op": "in_last", "value": f"{int(value)}d"}]})
        scope = definition.get("type") or _media_type(self, None)
        scope = {"movies": "movie", "shows": "series", "show": "series"}.get(scope or "", scope)
        if scope not in ("movie", "series"):
            raise Failed(f"Silo Error: smart_filter type {scope} is unsupported")
        sort = str(definition.get("sort_by") or "release.desc")
        field, _, order = sort.rpartition(".")
        sorts = {
            "release": "release_date",
            "added": "added_at",
            "title": "title",
            "year": "year",
            "critic_rating": "rating_rt_critic",
            "audience_rating": "rating_rt_audience",
            "duration": "runtime",
            "runtime": "runtime",
            "bitrate": "bitrate",
            "content_rating": "content_rating",
            "resolution": "resolution",
            "rating_imdb": "rating_imdb",
            "rating_tmdb": "rating_tmdb",
        }
        if field not in sorts or order not in ("asc", "desc"):
            raise Failed(f"Silo Error: smart_filter sort_by {sort} is unsupported")
        query = {"media_scope": scope, "library_ids": [str(self.library_id)], "match": match, "groups": groups, "sort": {"field": sorts[field], "order": order}}
        if definition.get("limit") is not None:
            limit = definition["limit"]
            if isinstance(limit, bool) or not str(limit).isdigit() or int(limit) <= 0:
                raise Failed("Silo Error: smart_filter limit must be a positive integer")
            query["limit"] = int(limit)
        return None, "Silo native query", _query_document(query)

    def smart_filter(self, collection):
        """The collection's rules. For one that Kometa shares between libraries, the rules as this library alone would write them."""
        target = self._collection(collection)
        query = target.data.get("query_definition")
        if isinstance(query, dict):
            query = _without_default_limit(query)
        if isinstance(query, dict) and self.shares_collection(target) and {str(value) for value in query.get("library_ids") or []} == set(target.library_ids):
            scope = query.get("media_scope")
            return _query_document({**query, "library_ids": [str(self.library_id)], "media_scope": _media_type(self, None) if scope == "video" else scope})
        return query

    def update_smart_collection(self, collection, uri_args):
        self.require(Capability.UPDATE_SMART_FILTER)
        target = self._collection(collection)
        query = _query_document(uri_args)
        if self.shares_collection(target):
            query = self._shared_query(target, query)
        etag = target.etag
        if not etag:
            _data, etag = self.client.get_collection(target.id)
        data, new_etag = self.client.update_collection(target.id, {"query_definition": query}, etag or "*")
        target.data["query_definition"] = query
        if isinstance(data, dict):
            target.data.update(data)
        target.etag = new_etag or etag
        return target

    def create_playlist(self, name, items=None):
        self.require(Capability.CREATE_PLAYLIST)

    def get_playlist(self, title):
        self.require(Capability.GET_PLAYLIST)

    def smart_label_check(self, label):
        self.require(Capability.GET_ITEM_LABELS)
        return False

    def fetchItems(self, uri_args):
        if isinstance(uri_args, dict) and "local_collection_search" in uri_args:
            definition = uri_args["local_collection_search"]
            predicate = self.validate_collection_search(definition)
            scope = {"episodes": "episode", "seasons": "season"}.get(definition.get("type") or "", definition.get("type"))
            level = scope if scope in ("episode", "season") else None
            items = [item for item in self._local_search_items(builder_level=level, require_details=requires_details(sort_metadata(definition, "progress"))) if predicate(item)]
            ordered = sort_items(items, definition.get("sort_by", "title.asc"), FIELD_TYPES, self._local_sort_values, self._filter_episode_children, lambda episode: self.episode_state_values(episode, "episode_unplayed"), "progress")
            return ordered[: definition.get("limit")]
        if isinstance(uri_args, dict) and "silo_local_search" in uri_args:
            predicate = compile_selector(uri_args["silo_local_search"], country_names=self._country_names())
            return [item for item in self._local_search_items(require_details=requires_details(uri_args["silo_local_search"])) if predicate(item)]
        status = self.require(Capability.PARSE_SMART_FILTER)
        if not isinstance(uri_args, (dict, list)):
            raise Failed(f"Silo Error: Plex smart filter URIs are not Silo query documents ({status.detail})")
        return [SiloItem(card, self) for card in self.client.query(self.library_id, uri_args)]

    def _local_sort_values(self, item, field, load=False):
        found = search_values(item, field)
        loaded = vars(self).setdefault("_sort_details_loaded", set())
        if load and not found and item.content_id not in loaded:
            self.reload(item, force=True)
            loaded.add(item.content_id)
            found = search_values(item, field)
        return found

    def build_local_search(self, definition):
        if isinstance(definition, dict) and "local_collection_search" in definition:
            self.validate_collection_search(definition["local_collection_search"])
            return None, "Silo locally rebuilt collection", definition
        if isinstance(definition, dict) and any(key in definition for key in ("sort_by", "limit", "type", "validate")):
            self.validate_collection_search(definition)
            return None, "Silo local metadata search", {"local_collection_search": definition}
        compile_selector(definition)
        return None, "Silo local metadata search", {"silo_local_search": definition}

    def can_use_native_filter(self, definition):
        try:
            self.build_native_filter(definition)
            return True
        except Failed:
            return False

    def validate_collection_search(self, definition):
        if not isinstance(definition, dict) or set(definition) - {"all", "any", "sort_by", "limit", "type", "validate"}:
            raise BuilderValidationError("Silo Error: Unsupported local collection search options")
        scope = definition.get("type")
        if scope and scope not in (("movie", "movies") if self.is_movie else ("series", "show", "shows", "episode", "episodes", "season", "seasons")):
            raise BuilderValidationError(f"Silo Error: Search type {scope} does not match this library")
        level = {"episodes": "episode", "seasons": "season", "shows": "show", "series": "show", "movies": "movie"}.get(scope, scope) if scope else "movie" if self.is_movie else "show"
        try:
            validate_sort(definition.get("sort_by", "title.asc"), SORT_FIELDS, level, "Silo")
        except Failed as e:
            raise BuilderValidationError(str(e)) from e
        if "limit" in definition and (isinstance(definition["limit"], bool) or not isinstance(definition["limit"], int) or definition["limit"] <= 0):
            raise BuilderValidationError("Silo Error: Search limit must be a positive integer")
        return compile_selector({key: value for key, value in definition.items() if key in ("all", "any")}, country_names=self._country_names())

    local_filter_fields = FIELD_TYPES

    @staticmethod
    def validate_local_filter(name, value):
        if name == "episodes" and isinstance(value, dict):
            percentage = value.get("percentage", 50)
            if isinstance(percentage, bool) or not isinstance(percentage, (int, float)) or not 0 <= percentage <= 100:
                raise BuilderValidationError("Silo Error: Episode filter percentage must be between 0 and 100")
            compile_selector({key: data for key, data in value.items() if key != "percentage"})
            return value
        compile_selector({name: value})
        return value

    def _filter_episode_children(self, item):
        if "_episode_state_index" not in vars(self):
            episodes = self.get_all(builder_level="episode", ignore_schedule_scope=True)
            index = {}
            for episode in episodes:
                series = episode.data.get("series_id")
                if series is not None:
                    index.setdefault((str(series), None), []).append(episode)
                    index.setdefault((str(series), episode.seasonNumber), []).append(episode)
            self._episode_state_index = index if all(episode.data.get("series_id") is not None for episode in episodes) else None
        index = self._episode_state_index
        if index is not None:
            series = item.data.get("series_id") if item.type == "season" else item.content_id
            return index.get((str(series), item.seasonNumber if item.type == "season" else None), [])
        seasons = [item] if item.type == "season" else self.cached_item_subitems(item, "seasons")
        return [episode for season in seasons for episode in self.cached_item_subitems(season, "episodes")]

    def episode_state_values(self, item, field):
        episodes = [item] if item.type == "episode" else self._filter_episode_children(item)
        native_field = {"unplayed_episodes": "watched", "episode_unplayed": "watched", "episode_progress": "is_in_progress", "episode_unmatched": "unmatched"}[field]
        samples = []
        loaded = vars(self).setdefault("_episode_state_details", {})
        for episode in episodes:
            if episode.content_id not in loaded:
                self.reload(episode, force=True)
                loaded[episode.content_id] = dict(episode.data)
            else:
                episode.apply(loaded[episode.content_id])
            sample = search_values(episode, native_field)
            if native_field == "watched":
                sample = [not value for value in sample if isinstance(value, bool)]
            samples.append(sample)
        return episode_boolean_values(samples, aggregate=field == "unplayed_episodes")

    def episode_air_dates(self, item):
        if "_episode_air_date_index" not in self.__dict__:
            index = {}
            for episode in self.get_all(builder_level="episode", ignore_schedule_scope=True):
                date = episode.data.get("air_date") or episode.data.get("release_date")
                series = episode.data.get("series_id")
                if date and series is not None:
                    index.setdefault((str(series), None), []).append(date)
                    index.setdefault((str(series), episode.seasonNumber), []).append(date)
            self._episode_air_date_index = index
        series = item.data.get("series_id") if item.type == "season" else item.content_id
        season = item.seasonNumber if item.type == "season" else None
        return self._episode_air_date_index.get((str(series), season), [])

    def _local_search_items(self, builder_level=None, ignore_schedule_scope=False, require_details=True):
        if not hasattr(self, "_search_details"):
            self._search_details = {}
        if not hasattr(self, "_loaded_search_details"):
            self._loaded_search_details = set()
        logger.info("Loading Silo catalog for local search")
        items = self.get_all(builder_level=builder_level, ignore_schedule_scope=ignore_schedule_scope)
        total = len(items)
        logger.info(f"Scanning {total} Silo items for local search{' (loading item details as needed)' if require_details else ' (catalog metadata)'}")
        try:
            for index, item in enumerate(items, 1):
                item = self._search_details.get(item.content_id, item)
                logger.ghost(f"Scanning: {index}/{total} {item.title}")
                if require_details and item.content_id not in self._loaded_search_details and "versions" not in item.data:
                    self.reload(item)
                    self._loaded_search_details.add(item.content_id)
                self._search_details[item.content_id] = item
                if index % 200 == 0:
                    logger.info(f"Scanned: {index}/{total}")
                yield item
        finally:
            logger.exorcise()
        logger.info(f"Scanned: {total}/{total}")

    def get_rating_keys(self, method, data, is_playlist=False, target_keys=None):
        if method == f"{self.server.type_name}_all":
            method = "library_all"
        if method == "server_watchlist":
            if not (self.is_movie or self.is_show):
                raise BuilderValidationError("Silo Error: server_watchlist requires a movie or show library")
            if data not in ("title.asc", "title.desc", "release.asc", "release.desc", "critic_rating.asc", "critic_rating.desc"):
                raise BuilderValidationError("Silo Error: server_watchlist supports title, release, or critic_rating sorting; watchlist-added dates are unavailable")
            built = self.build_native_filter({"all": {"in_watchlist": True}, "sort_by": data})
            items = self.fetchItems(built[2])
        elif method == "library_search":
            items = self.fetchItems(data[2])
        elif method == "library_all":
            if data not in ("movie", "show", "item", "season", "episode") or data in ("season", "episode") and not self.is_show:
                raise BuilderValidationError(f"Silo Error: Local builder library_all level {data} is not supported for this library")
            if target_keys is not None:
                # Target keys can mix shows, seasons and episodes, and get_all() fetches them regardless of level.
                items = [item for item in self.get_all(target_keys=target_keys) if data == "item" or item.type == data]
            else:
                items = self.get_all(builder_level=data) if data in ("season", "episode") else self.get_all()
        elif method == "library_pilots":
            if not self.is_show:
                raise BuilderValidationError("Silo Error: library_pilots requires a show library")
            items = []
            for show in self.get_all(target_keys=target_keys):
                if show.type != "show":
                    continue
                season = next((candidate for candidate in self.cached_item_subitems(show, "seasons") if str(candidate.data.get("season_number")) == "1"), None)
                episode = next((candidate for candidate in self.cached_item_subitems(season, "episodes") if str(candidate.data.get("episode_number")) == "1"), None) if season else None
                if episode:
                    items.append(episode)
                else:
                    logger.warning(f"Silo Warning: {show.title} has no Season 1 Episode 1")
        else:
            raise BuilderValidationError(f"Silo Error: Builder {method} is not supported")
        return [(item.ratingKey, "ratingKey") for item in items if target_keys is None or item.ratingKey in target_keys]

    def check_filters(self, item, filters_in, current_time):
        for key, value in filters_in:
            if key == "episodes" and isinstance(value, dict):
                definition = {name: data for name, data in value.items() if name != "percentage"}
                predicate = compile_selector(definition, current_time=current_time, country_names=self._country_names())
                children = self.list_episodes(item) if item.type == "season" else [episode for season in self.list_seasons(item) for episode in self.list_episodes(season)]
                matched = 0
                for child in children:
                    child = self.reload(child)
                    if "versions" not in child.data:
                        child.apply(self._item_detail(child.content_id))
                    matched += bool(predicate(child))
                if not children or matched / len(children) * 100 < float(value.get("percentage", 50)):
                    return False
            elif not compile_selector({key: value}, current_time=current_time, country_names=self._country_names())(item):
                return False
        return True

    def query(self, method):
        return method()

    def query_data(self, method, data):
        return method(data)

    def get_playlist_from_users(self, playlist_title):
        self.require(Capability.GET_PLAYLIST)

    def create_smart_playlist(self, title, uri_args):
        self.require(Capability.CREATE_PLAYLIST)

    def update_smart_playlist(self, playlist, uri_args):
        self.require(Capability.CREATE_PLAYLIST)

    def split(self, text):
        from modules.plex import Plex

        return Plex.split(self, text)  # type: ignore[arg-type]  # split only reads library fields such as is_movie

    def _collections(self):
        self.require(Capability.GET_ALL_COLLECTIONS)
        collections = []
        for record in self.client.list_collections(self.library_id):
            if record.get("library_id") in (None, self.library_id) or self.library_id in (record.get("library_ids") or []):
                collections.append(SiloCollection(record, library=self))
        return collections

    def _collection(self, collection):
        if isinstance(collection, SiloCollection):
            return collection
        return self.get_collection(collection)

    def _item_with_ids(self, card):
        fields = ("tmdb_id", "tvdb_id", "imdb_id")
        cache = getattr(self.config, "Cache", None)
        content_id = card.get("content_id")
        cache_data = json.dumps([self.client.base, self.server.profile_id, self.library_id, content_id])
        expired = None
        if cache and content_id:
            list_key, expired = cache.query_list_cache("silo_item_ids", cache_data, cache.expiration)
            if list_key and expired is False and not any(card.get(field) for field in fields):
                ids = {field: value for value, field in cache.query_list_ids(list_key) if field in fields}
                if ids:
                    return SiloItem({**card, **ids}, self)
        if not any(card.get(field) for field in fields) and content_id:
            try:
                card = {**card, **(self._item_detail(content_id, force=expired is True) or {})}
            except Failed as error:
                logger.error(error)
        if cache and content_id and any(card.get(field) for field in fields):
            list_key = cache.update_list_cache("silo_item_ids", cache_data, True, cache.expiration)
            cache.delete_list_ids(list_key)
            cache.update_list_ids(list_key, [(str(card[field]), field) for field in fields if card.get(field)])
        return SiloItem(card, self)


class _SiloSection:
    """Attributes collection setup reads from ``library.Plex``."""

    def __init__(self, library_type, language, key, title):
        self.type = library_type
        self.TYPE = library_type
        self.language = language
        self.key = key
        self.title = title

    def __getattr__(self, name):
        raise Failed(f"Silo Error: Plex library attribute '{name}' is not available on a Silo library")


def _response_payload(response):
    try:
        return response.json()
    except ValueError:
        return None


def _response_detail(response):
    payload = _response_payload(response)
    if isinstance(payload, dict):
        detail = payload.get("detail") or payload.get("title")
        if detail:
            errors = []
            for error in payload.get("errors") or []:
                if isinstance(error, dict) and error.get("detail"):
                    errors.append(f"{error.get('location') or 'request'}: {error['detail']}")
            return str(detail).strip() + (f" ({'; '.join(errors)})" if errors else "")
    return (getattr(response, "text", None) or "").strip().replace("\n", " ")


def _profile_not_found(response):
    payload = _response_payload(response)
    if isinstance(payload, dict) and str(payload.get("detail") or "").casefold() == "profile not found":
        return True
    return "profile not found" in (getattr(response, "text", None) or "").casefold()


def _profile_label(profile, primary_ids=()):
    ident = profile.get("id")
    if ident is None:
        return ""
    label = f"profile {ident}"
    name = profile.get("name") or ""
    if name:
        label += f' "{name}"'
    if profile.get("is_primary") or str(ident) in primary_ids:
        label += " primary"
    return label


def _format_profiles(profiles, primary_ids=()):
    return ", ".join(label for label in (_profile_label(profile, primary_ids) for profile in profiles) if label)


def _primary_profile_ids(client):
    try:
        profiles = client._items("GET", "/profiles")
    except Failed:
        return set()
    return {str(profile.get("id")) for profile in profiles if profile.get("is_primary") and profile.get("id") is not None}


def _format_user_profiles(client, users):
    primary_ids = _primary_profile_ids(client)
    parts = []
    for user in users:
        user_id = user.get("id")
        if user_id is None:
            continue
        username = user.get("username") or ""
        try:
            profiles = client._items("GET", f"/admin/users/{_path_id(user_id)}/profiles")
        except Failed:
            profiles = []
        who = f"user {user_id}"
        if username:
            who += f" ({username})"
        parts.append(f"{who}: {_format_profiles(profiles, primary_ids) or 'no profiles'}")
    return "; ".join(parts)


def _format_account_profiles(client):
    account = {}
    try:
        data, _headers = client.request("GET", "/account/me")
        if isinstance(data, dict):
            account = data
    except Failed:
        account = {}
    try:
        profiles = client._items("GET", "/profiles")
    except Failed:
        profiles = []
    listed = _format_profiles(profiles)
    user_id = account.get("id")
    if user_id is None:
        return listed
    who = f"user {user_id}"
    username = account.get("username") or ""
    if username:
        who += f" ({username})"
    return f"{who}: {listed or 'no profiles'}"


def _path_id(value):
    return quote(str(value), safe="")


def _numeric_id(value):
    if value is None or value == "":
        return None
    try:
        return int(value)
    except (TypeError, ValueError):
        return value


def _remember(external_id, rating_key, dict_map):
    current = dict_map.get(external_id)
    if current is None:
        dict_map[external_id] = [rating_key]
    elif rating_key not in current:
        current.append(rating_key)


def _load_label(library, builder_level):
    level = str(builder_level or library.type or "item").lower()
    names = {"movie": "Movie", "show": "Show", "series": "Show", "episode": "Episode", "season": "Season"}
    return f"{names.get(level, level.capitalize())}s"


def _media_type(library, builder_level):
    if builder_level in ("movie", "show", "series", "episode", "season"):
        return {"show": "series"}.get(builder_level, builder_level)
    if library.is_movie:
        return "movie"
    if library.is_show:
        return "series"
    return None


def _member_id(row):
    return str(row.get("media_item_id") or row.get("content_id"))


def _query_rules(query):
    """What a query selects and in what order, apart from its libraries and media scope, for comparing two queries."""
    groups = [(group.get("match") or "all", [(rule.get("field"), rule.get("op"), rule.get("value")) for rule in group.get("rules") or []]) for group in _query_groups(query)]
    sort = query.get("sort") or {}
    return query.get("match") or "all", groups, sort.get("field"), sort.get("order"), _without_default_limit(query).get("limit")


def _without_default_limit(query):
    return {key: value for key, value in query.items() if key != "limit" or value != UNLIMITED_ITEMS}


def _query_groups(query_definition):
    if isinstance(query_definition, dict) and "groups" in query_definition:
        return query_definition["groups"]
    if isinstance(query_definition, list):
        return query_definition
    return []


def _query_document(uri_args):
    if isinstance(uri_args, dict):
        query = dict(uri_args)
        if isinstance(query.get("library_ids"), list):
            # Stored query documents retain numeric library IDs, unlike the
            # surrounding v2 API's opaque string IDs.
            query["library_ids"] = [int(value) if isinstance(value, str) and value.isascii() and value.isdecimal() else value for value in query["library_ids"]]
        return query
    status_detail = "Silo smart collections use a query document"
    raise Failed(f"Silo Error: {status_detail}")


# The matrix is defined below the class so the module can register the server at import.
def _silo_capabilities():
    declared = {capability: CapabilityStatusFull() for capability in Capability}
    details = {
        Capability.GET_COLLECTION_BY_NAME: ("partial", "By title filter"),
        Capability.SYNC_COLLECTION: ("partial", "Per item"),
        Capability.DELETE_COLLECTION: ("partial", "If-Match"),
        Capability.SMART_COLLECTION_WORKAROUND: ("none", "Not applicable. Silo creates native smart collections."),
        Capability.TEST_FILTER: ("full", "preview"),
        Capability.DELETE_ITEM: ("none", "No API"),
        Capability.SEARCH_ACTOR: ("full", "Rule actor"),
        Capability.SEARCH_GENRE: ("full", "Rule genre"),
        Capability.SEARCH_YEAR: ("full", "Rule year"),
        Capability.SEARCH_RATING: ("full", "Rules and profile stars"),
        Capability.SEARCH_ADDED: ("full", "Rule added_at"),
        Capability.VALIDATE_FILTER_SYNTAX: ("partial", "By execution"),
        Capability.SEARCH_CHOICES: ("full", "Facets"),
        Capability.PARSE_SMART_FILTER: ("partial", "Own query document"),
        Capability.BUILD_FILTER: ("full", "{field,op,value}"),
        Capability.VALIDATE_FILTER_LOGIC: ("full", "Preview and query"),
        Capability.ADD_TAG: ("none", "No tag field"),
        Capability.REMOVE_TAG: ("none", "No tag field"),
        Capability.SYNC_TAGS: ("partial", "Genre, studio, network, and country"),
        Capability.GET_ITEM_LABELS: ("none", "No labels"),
        Capability.LOCK_TAG: ("none", "Opaque lock identifiers are preserved but not modified by this adapter"),
        Capability.SET_USER_RATING: ("partial", "Profile stars, 1-5"),
        Capability.UPLOAD_POSTER: ("partial", "Remote URL or direct multipart upload"),
        Capability.UPLOAD_BACKDROP: ("partial", "Remote URL or direct multipart upload"),
        Capability.UPLOAD_LOGO: ("partial", "Remote URL or direct multipart upload"),
        Capability.UPLOAD_BANNER: ("partial", "Apply an existing image"),
        Capability.UPLOAD_OVERLAY: ("partial", "Direct poster upload"),
        Capability.FIND_POSTER_ASSET: ("partial", "Container path"),
        Capability.FIND_BACKDROP_ASSET: ("partial", "Container path"),
        Capability.FIND_LOGO_ASSET: ("partial", "Container path"),
        Capability.VALIDATE_ASSET: ("full", "Local check"),
        Capability.UPLOAD_THEME_SONG: ("none", "No upload"),
        Capability.UPLOAD_THEME_VIDEO: ("none", "No upload"),
        Capability.BATCH_TAGS: ("none", "No tag field"),
        Capability.BATCH_RATINGS: ("partial", "Per item"),
        Capability.BATCH_METADATA: ("partial", "Query then PATCH"),
        Capability.BUILDER_REPLACE_ITEMS: ("partial", "Diff, no bulk replace"),
        Capability.CREATE_PLAYLIST: ("none", "No API"),
        Capability.GET_PLAYLIST: ("none", "No API"),
        Capability.ADD_PLAYLIST_ITEMS: ("none", "No API"),
        Capability.REMOVE_PLAYLIST_ITEMS: ("none", "No API"),
        Capability.DELETE_PLAYLIST: ("none", "No API"),
        Capability.PARSE_RELATIVE_DATE: ("full", "in_last"),
        Capability.GET_RATING_KEY: ("full", "content_id"),
        Capability.GET_ACTOR_ID: ("full", "People API"),
        Capability.GET_PROVIDER_IDS: ("full", "imdb, tmdb, and tvdb"),
        Capability.SEND_NOTIFICATION: ("full", "Kometa"),
        Capability.NOTIFY_DELETION: ("full", "Kometa"),
    }
    from modules.media_server import CapabilityStatus, Support

    support_by_name = {"full": Support.FULL, "partial": Support.PARTIAL, "none": Support.NONE}
    for capability, (level, detail) in details.items():
        declared[capability] = CapabilityStatus(support_by_name[level], detail)
    return CapabilityMatrix(declared)


def CapabilityStatusFull():
    from modules.media_server import CapabilityStatus, Support

    return CapabilityStatus(Support.FULL)


SILO_CAPABILITIES = _silo_capabilities()
register_media_server(SiloMediaServer)
