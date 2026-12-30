import hashlib
import json
import os
import re
import shutil
import tempfile
import threading
import time
import unicodedata
from contextlib import suppress
from io import BytesIO
from urllib.parse import quote, unquote

from pathvalidate import sanitize_filename
from PIL import Image, UnidentifiedImageError
from requests.exceptions import RequestException
from tenacity import RetryError

from modules import util
from modules.github import base_url, raw_url
from modules.people_render import STYLES, PeopleRenderer
from modules.poster import ImageData
from modules.util import Failed

logger = util.logger

DEFAULT_ORIGINAL_REPO = "Kometa-Team/People-Images-1500"
DEFAULT_TRANSPARENT_REPO = "Kometa-Team/People-Images-transparent-1500"
DEFAULT_PRUNE_DAYS = 90
DEFAULT_RENDER_LIMIT = 250
REPO_RE = re.compile(r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$")
ORIGINAL_STYLES = ("original", "orig", "1500")
TRANSPARENT_STYLES = ("transparent", "transparent-1500")
ALL_STYLES = (*STYLES, *ORIGINAL_STYLES, *TRANSPARENT_STYLES)
LEGACY_URL_RE = re.compile(rf"^https://raw\.githubusercontent\.com/Kometa-Team/People-Images-({'|'.join(STYLES)})/[^/]+/[^/]+/Images/([^/]+)\.(?:jpg|png)$", re.IGNORECASE)


def person_key(name):
    return unicodedata.normalize("NFC", str(name)).casefold()


def git_blob_sha(content):
    """Return the SHA-1 Git stores for a blob, which is the SHA in a repository tree listing."""
    return hashlib.sha1(f"blob {len(content)}\0".encode("ascii") + content, usedforsecurity=False).hexdigest()


def parse_spec(data, source="People Poster"):
    """Validates a ``people_poster`` value: a person's name, or a mapping with ``name`` and an optional ``style`` (default ``bw``)."""
    if isinstance(data, dict):
        lowered = {str(k).lower(): v for k, v in data.items()}
        unknown = set(lowered) - {"name", "style"}
        if unknown:
            raise Failed(f"{source} Error: people_poster has unknown attributes: {', '.join(sorted(unknown))}")
        name, style = lowered.get("name"), lowered.get("style") or "bw"
    else:
        name, style = data, "bw"
    if not name or not str(name).strip():
        raise Failed(f"{source} Error: people_poster requires a name")
    style = str(style).strip().lower()
    if style not in ALL_STYLES:
        raise Failed(f"{source} Error: people_poster style {style} is invalid; use one of {', '.join(ALL_STYLES)}")
    return {"name": str(name).strip(), "style": style}


class Missing(Failed):
    """Raised when a person has no image in a People Images repository, so no published poster exists for them either."""


def repo_url(spec, original_repo=DEFAULT_ORIGINAL_REPO, transparent_repo=DEFAULT_TRANSPARENT_REPO, branch="HEAD"):
    """Returns the URL of the poster for a parsed ``people_poster`` spec in the published People Images repositories, used when it can't be generated."""
    name, style = spec["name"], spec["style"]
    path = quote(f"{unicodedata.normalize('NFC', name)[:1].upper()}/Images/{name}")
    if style in ORIGINAL_STYLES:
        return f"{raw_url}/{original_repo}/{branch}/{path}.jpg"
    if style in TRANSPARENT_STYLES:
        return f"{raw_url}/{transparent_repo}/{branch}/{path}.png"
    return f"{raw_url}/Kometa-Team/People-Images-{style}/master/{path}.jpg"


def legacy_spec(url):
    """Returns the person and style of a ``People-Images-<style>`` poster URL, which Kometa now generates locally."""
    match = LEGACY_URL_RE.match(str(url))
    return {"name": unquote(match.group(2)), "style": match.group(1).lower()} if match else None


class PeoplePosters:
    """Generates styled People Posters locally from the transparent person images on GitHub and keeps them in a persistent cache.

    Each run reads the source repository's file tree once to learn every image's blob SHA. A cached poster is reused while its source SHA and the style's
    renderer fingerprint are unchanged; otherwise the source is downloaded (or reused from the source cache) and the poster is rendered again.
    """

    def __init__(self, requests, github, cache, config_dir, params):
        self.requests = requests
        self.github = github
        self.cache = cache
        self.original_repo = params["original_repo"]
        self.transparent_repo = params["transparent_repo"]
        self.branch = params["branch"] or "HEAD"
        self.prune_days = params["prune_days"]
        self.render_limit = params["render_limit"]
        for repo in (self.original_repo, self.transparent_repo):
            if not REPO_RE.match(repo):
                raise Failed(f"People Posters Error: {repo} is not a valid GitHub repository; use the form owner/name")
        self.persistent = cache is not None
        self._cache_dir = os.path.join(config_dir, "cache", "people_posters") if self.persistent else None
        self.renderer = PeopleRenderer()
        self._lock = threading.RLock()
        self._trees = {}
        self._run_posters = {}
        self.rendered = 0
        self.reused = 0
        self.skipped = 0
        self.missing = 0

    @property
    def cache_dir(self):
        if self._cache_dir is None:
            self._cache_dir = tempfile.mkdtemp(prefix="kometa-people-posters-")
        return self._cache_dir

    def _tree_dir(self, repo):
        return os.path.join(self.cache_dir, "_trees", repo.replace("/", "__"))

    def _root_file(self, repo):
        return os.path.join(self._tree_dir(repo), f"{sanitize_filename(self.branch)}.root.json")

    def _folder_file(self, repo, sha):
        return os.path.join(self._tree_dir(repo), f"{sha}.json")

    @staticmethod
    def _touch_cache_file(path):
        # Updating cache usage is best effort; a readable file is still usable.
        with suppress(OSError):
            os.utime(path)

    @staticmethod
    def _read_json(path):
        try:
            with open(path, encoding="utf-8") as handle:
                data = json.load(handle)
        except (OSError, ValueError):
            return None
        PeoplePosters._touch_cache_file(path)
        return data

    @staticmethod
    def _write_json(path, data):
        os.makedirs(os.path.dirname(path), exist_ok=True)
        temp_path = f"{path}.tmp"
        with open(temp_path, "w", encoding="utf-8") as handle:
            json.dump(data, handle, ensure_ascii=False)
        os.replace(temp_path, path)

    def _request_tree(self, repo, ref, recursive, etag=None):
        headers = dict(self.github.headers) if self.github and self.github.headers else {}
        headers["Accept"] = "application/vnd.github+json"
        if etag:
            headers["If-None-Match"] = etag
        url = f"{base_url}/repos/{repo}/git/trees/{ref}{'?recursive=1' if recursive else ''}"
        try:
            response = self.requests.get(url, headers=headers)
        except (RequestException, RetryError) as e:
            return None, str(e)
        return response, f"{response.status_code} {response.reason}"

    def _fetch_root(self, repo):
        """Returns ``{top-level folder: tree sha}`` for the repository.

        GitHub can't list a whole People Images repository recursively in time, so only the top level is read here and each letter folder is read when a
        person in it is first needed.
        """
        tree_key = f"{repo}@{self.branch}"
        stored = self._read_json(self._root_file(repo)) if self.persistent else None
        etag = self.cache.query_people_poster_tree(tree_key) if stored is not None else None
        response, error = self._request_tree(repo, self.branch, False, etag)
        if response is not None and response.status_code == 304 and stored is not None:
            logger.debug(f"People Posters: {repo} file list unchanged")
            return stored
        if response is not None and response.status_code == 200:
            folders = {entry["path"]: entry["sha"] for entry in response.json().get("tree", []) if entry.get("type") == "tree"}
            if self.persistent:
                self._write_json(self._root_file(repo), folders)
                self.cache.update_people_poster_tree(tree_key, response.headers.get("ETag"))
            logger.info(f"People Posters: Loaded the file list for {repo}")
            return folders
        if stored is not None:
            logger.warning(f"People Posters Warning: Could not refresh the file list for {repo} ({error}); using the list from a previous run")
            return stored
        hint = " Add a GitHub token to raise the rate limit." if response is not None and response.status_code in (403, 429) and not (self.github and self.github.token) else ""
        raise Failed(f"People Posters Error: Could not read the file list for {repo} ({error}).{hint}")

    def _fetch_folder(self, repo, folder, sha):
        """Returns ``{normalized person name: [path, blob sha]}`` for every image in one top-level folder. A folder's listing is stored by its tree SHA, so
        it's only requested again after the folder changes."""
        stored = self._read_json(self._folder_file(repo, sha)) if self.persistent else None
        if stored is not None:
            return stored
        response, error = self._request_tree(repo, sha, True)
        if response is None or response.status_code != 200:
            raise Failed(f"People Posters Error: Could not read the {folder} folder of {repo} ({error})")
        data = response.json()
        if data.get("truncated"):
            logger.warning(f"People Posters Warning: GitHub returned a partial file list for the {folder} folder of {repo}; some people may be reported as missing")
        tree = {}
        for entry in data.get("tree", []):
            path = f"{folder}/{entry.get('path', '')}"
            if entry.get("type") == "blob" and "/Images/" in path:
                stem = os.path.splitext(path.rsplit("/", 1)[-1])[0]
                tree[person_key(stem)] = [path, entry["sha"]]
        if self.persistent:
            self._write_json(self._folder_file(repo, sha), tree)
        return tree

    def _load_once(self, key, label, fetch):
        """Runs ``fetch`` at most once per run for ``key``; after a failure the same lookup fails without another request."""
        with self._lock:
            if key not in self._trees:
                try:
                    self._trees[key] = fetch()
                except Failed:
                    self._trees[key] = None
                    raise
            if self._trees[key] is None:
                raise Failed(f"People Posters Error: The file list for {label} is unavailable this run")
            return self._trees[key]

    def _lookup(self, repo, name):
        key = person_key(name)
        first = unicodedata.normalize("NFC", str(name))[:1]
        folders = self._load_once(repo, repo, lambda: self._fetch_root(repo))
        for folder, sha in folders.items():
            if folder == first.upper() or folder.casefold() == first.casefold():
                entry = self._load_once((repo, folder), f"the {folder} folder of {repo}", lambda folder=folder, sha=sha: self._fetch_folder(repo, folder, sha)).get(key)
                if entry:
                    return entry
        with self._lock:
            self.missing += 1
        raise Missing(f"People Posters Error: No image for {name} in {repo}")
        return entry

    def original_url(self, name):
        """Returns the raw URL of a person's original photograph, which is used as-is without rendering."""
        path, _ = self._lookup(self.original_repo, name)
        return f"{raw_url}/{self.original_repo}/{self.branch}/{quote(path)}"

    def image(self, spec):
        """Returns the poster for a parsed ``people_poster`` spec, or ``None`` when this run's render limit has been reached."""
        name, style = spec["name"], spec["style"]
        if style in ORIGINAL_STYLES:
            path, sha = self._lookup(self.original_repo, name)
            return ImageData("people_poster", f"{raw_url}/{self.original_repo}/{self.branch}/{quote(path)}", prefix=f"{name}'s ", compare=sha)
        if style in TRANSPARENT_STYLES:
            path, sha = self._lookup(self.transparent_repo, name)
            return ImageData("people_poster", f"{raw_url}/{self.transparent_repo}/{self.branch}/{quote(path)}", prefix=f"{name}'s ", compare=sha)
        return self.get(name, style)

    def repo_url(self, spec):
        return repo_url(spec, self.original_repo, self.transparent_repo, self.branch)

    def _source_path(self, sha):
        return os.path.join(self.cache_dir, "_source", sha[:2], f"{sha}.png")

    def _discard_source(self, source_path):
        try:
            os.remove(source_path)
        except FileNotFoundError:
            pass

    def _open_source(self, content, source_path, sha):
        try:
            with Image.open(BytesIO(content)) as image:
                image.load()
                return image.copy()
        except (UnidentifiedImageError, Image.DecompressionBombError) as error:
            self._discard_source(source_path)
            raise Failed(f"People Posters Error: Source image {sha} is not a usable image ({error})") from error

    def _source(self, path, sha):
        """Returns the transparent source image, downloading it unless this exact blob is already cached."""
        source_path = self._source_path(sha)
        if os.path.exists(source_path):
            with open(source_path, "rb") as handle:
                content = handle.read()
            if git_blob_sha(content) == sha:
                self._touch_cache_file(source_path)
                return self._open_source(content, source_path, sha)
            self._discard_source(source_path)
        url = f"{raw_url}/{self.transparent_repo}/{self.branch}/{quote(path)}"
        try:
            response = self.requests.get(url)
        except (RequestException, RetryError) as error:
            raise Failed(f"People Posters Error: Could not download {url} ({error})") from error
        if response.status_code != 200:
            raise Failed(f"People Posters Error: Could not download {url} ({response.status_code} {response.reason})")
        if git_blob_sha(response.content) != sha:
            raise Failed(f"People Posters Error: Downloaded {url} did not match blob {sha}")
        os.makedirs(os.path.dirname(source_path), exist_ok=True)
        temp_path = f"{source_path}.tmp"
        with open(temp_path, "wb") as handle:
            handle.write(response.content)
        os.replace(temp_path, source_path)
        return self._open_source(response.content, source_path, sha)

    def poster_path(self, name, style):
        filename = sanitize_filename(unicodedata.normalize("NFC", name)) or "_"
        return os.path.join(self.cache_dir, style, filename[0].upper(), f"{filename}.jpg")

    def get(self, name, style):
        """Returns the cached or newly rendered poster for a person, or ``None`` when this run's render limit has been reached.

        Raises ``Failed`` when the person has no transparent image or the poster can't be produced.
        """
        if style not in STYLES:
            raise Failed(f"People Posters Error: Unknown style {style}; use one of {', '.join(STYLES)}")
        path, sha = self._lookup(self.transparent_repo, name)
        fingerprint = self.renderer.fingerprint(style)
        key = f"{style}|{person_key(name)}"
        poster_path = self.poster_path(name, style)
        image = ImageData("people_poster", poster_path, prefix=f"{name}'s ", is_url=False, compare=f"{sha}:{fingerprint}")
        with self._lock:
            if key in self._run_posters:
                return self._run_posters[key]
            row = self.cache.query_people_poster(key) if self.persistent else None
            if row and row["source_sha"] == sha and row["renderer_fp"] == fingerprint and row["path"] == poster_path and os.path.exists(poster_path):
                self.cache.touch_people_poster(key)
                self.reused += 1
                self._run_posters[key] = image
                return image
            if self.render_limit and self.rendered >= self.render_limit:
                if not self.skipped:
                    logger.warning(f"People Posters Warning: Reached the render limit of {self.render_limit} posters for this run; the remaining posters will be generated on later runs")
                self.skipped += 1
                return None
            started = time.perf_counter()
            source = self._source(path, sha)
            self.renderer.save(self.renderer.render(source, name, style), poster_path)
            if self.persistent:
                self.cache.update_people_poster(key, style, name, poster_path, sha, fingerprint)
            self.rendered += 1
            logger.debug(f"People Posters: Rendered {style} poster for {name} in {time.perf_counter() - started:.2f}s")
            self._run_posters[key] = image
            return image

    def prune(self):
        if not self.persistent or not self.prune_days:
            return 0
        removed = self.cache.query_unused_people_posters(self.prune_days)
        for _, path in removed:
            try:
                os.remove(path)
            except FileNotFoundError:
                pass
        self.cache.delete_people_posters([key for key, _ in removed])
        cutoff = time.time() - self.prune_days * 86400
        for subdir in ("_source", "_trees"):
            for folder, _, files in os.walk(os.path.join(self.cache_dir, subdir)):
                for file in files:
                    file_path = os.path.join(folder, file)
                    if os.path.getmtime(file_path) < cutoff:
                        os.remove(file_path)
                        removed.append((None, file_path))
        return len(removed)

    def finish(self):
        """Logs the run's totals, prunes unused cache entries and removes the temporary cache when caching is disabled."""
        if self.rendered or self.reused or self.skipped or self.missing:
            logger.separator("People Posters", space=False, border=False)
            logger.info(f"Rendered: {self.rendered}  Reused from cache: {self.reused}  Missing source image: {self.missing}")
            if self.skipped:
                logger.warning(f"People Posters Warning: {self.skipped} posters were not generated because the render limit of {self.render_limit} was reached")
        if self.persistent:
            try:
                pruned = self.prune()
                if pruned:
                    logger.info(f"People Posters: Removed {pruned} cached files unused for {self.prune_days} days")
            except OSError as e:
                logger.error(f"People Posters Error: Could not prune the cache: {e}")
        elif self._cache_dir:
            shutil.rmtree(self._cache_dir, ignore_errors=True)
            self._cache_dir = None
