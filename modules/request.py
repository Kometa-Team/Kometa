import base64
import os
import re
import time
import warnings
from urllib import parse

import cloudscraper
import requests
import ruamel.yaml
import urllib3
from lxml import html
from requests.exceptions import ConnectionError, HTTPError, RequestException
from tenacity import RetryError, retry, stop_after_attempt, wait_exponential

from modules import timings, util
from modules.poster import ImageData
from modules.util import Failed, ImageNotFound

logger = util.logger

image_content_types = ["image/png", "image/jpeg", "image/webp"]

# Per-socket-operation timeout for every outbound request; without one a
# stalled external server hangs the whole run (tenacity only retries on
# raised exceptions, and a silent stall never raises).
DEFAULT_TIMEOUT = 30


def _request_retry_exhausted(retry_state):
    exception = retry_state.outcome.exception()
    response = getattr(exception, "response", None)
    if isinstance(exception, HTTPError) and response is not None and response.status_code == 429:
        url = retry_state.kwargs.get("url") or (retry_state.args[1] if len(retry_state.args) > 1 else getattr(response, "url", "Unknown"))
        raise Failed(f"URL Error: Too many requests - {url}") from exception
    raise RetryError(retry_state.outcome) from exception


def _request_retry():
    return retry(stop=stop_after_attempt(6), wait=util.wait_for_retry_after_header(wait_exponential(multiplier=1, min=1, max=10)), retry_error_callback=_request_retry_exhausted)


def _raise_for_rate_limit(response):
    if response.status_code == 429:
        response.raise_for_status()
    return response


def get_header(headers, header, language):
    if headers:
        return headers
    if header and not language:
        language = "en-US,en;q=0.5"
    if language:
        return {"Accept-Language": "eng" if language == "default" else language, "User-Agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 10.15; rv:147.0) Gecko/20100101 Firefox/147.0"}
    return {}


def quote(data):
    return parse.quote(str(data))


def quote_plus(data):
    return parse.quote_plus(str(data))


def parse_qs(data):
    return parse.parse_qs(data)


def urlparse(data):
    return parse.urlparse(str(data))


class Version:
    def __init__(self, version_string="Unknown", part_string=""):
        self.full = version_string.replace("develop", "build")
        version_parts = self.full.split("-build")
        self.main = version_parts[0]
        self.build = 0
        self.part = int(part_string) if part_string else 0
        if len(version_parts) > 1:
            self.build = int(version_parts[1])

    def __bool__(self):
        return self.full != "Unknown"

    def __repr__(self):
        return str(self)

    def __str__(self):
        return f"{self.full}.{self.part}" if self.part else self.full


class Requests:
    # Skip validation only for shipped default artwork. People-Images repositories
    # may omit an individual person, so their URLs must be checked before selection.
    stable_asset_prefixes = ("https://raw.githubusercontent.com/Kometa-Team/Default-Images/",)

    def __init__(self, local, part, env_branch, git_branch, verify_ssl=True):
        self.local = Version(local, part)
        self.env_branch = env_branch
        self.git_branch = git_branch
        self.image_content_types = ["image/png", "image/jpeg", "image/webp"]
        self._image_url_cache = {}  # Run-scoped memoization for get_image() - same URL within one run is always the same asset, no staleness risk.
        self._nightly = None
        self._master = None
        self._branch = None
        self._latest = None
        self._newest = None
        self.session = self.create_session()
        self.cloudscraper = cloudscraper.create_scraper()
        self.global_ssl = verify_ssl
        if not self.global_ssl:
            self.no_verify_ssl()

    def create_session(self, verify_ssl=True, url=None):
        session = requests.Session()
        if not verify_ssl:
            self.no_verify_ssl(session)
            hostname = urlparse(url).hostname if url else None
            if hostname:
                # Register once for this host; per-request warning contexts reset
                # warning registries and change process-wide filters across threads.
                warnings.filterwarnings("ignore", message=rf"^Unverified HTTPS request is being made to host '{re.escape(hostname)}'\.", category=urllib3.exceptions.InsecureRequestWarning)
        # Every consumer (plexapi/tmdbapis/arrapi/this module's get/post) rides through session.request, so one hook here times all HTTP traffic.
        return timings.instrument_session(session)

    def no_verify_ssl(self, session=None):
        global_opt_out = session is None
        if session is None:
            session = self.session
        session.verify = False
        if global_opt_out:
            # Only a config-level opt-out silences the warning process-wide;
            # scoped sessions can suppress warnings for their configured host.
            urllib3.disable_warnings(urllib3.exceptions.InsecureRequestWarning)

    def download_image(self, title, image_url, download_directory, session=None, image_type="poster", filename=None):
        response = self.get_image(image_url, session=session)
        if response is None:
            # get_image() only returns None for validate_only stable-asset-prefix skips, which download_image() never requests - unreachable in practice, guarded so pyright can narrow response below.
            raise Failed(f"Image Error: No response for Image URL: {image_url}")
        new_image = os.path.join(download_directory, f"{filename}") if filename else download_directory
        if response.headers["Content-Type"] == "image/jpeg":
            new_image += ".jpg"
        elif response.headers["Content-Type"] == "image/webp":
            new_image += ".webp"
        else:
            new_image += ".png"
        with open(new_image, "wb") as handler:
            handler.write(response.content)
        return ImageData("asset_directory", new_image, prefix=f"{title}'s ", image_type=image_type, is_url=False)

    def file_yaml(self, path_to_file, check_empty=False, create=False, start_empty=False, read_only=False):
        return YAML(path=path_to_file, check_empty=check_empty, create=create, start_empty=start_empty, read_only=read_only)

    def get_yaml(self, url, headers=None, params=None, check_empty=False):
        response = self.get(url, headers=headers, params=params)
        if response.status_code == 401:
            raise Failed(f"URL Error: Unauthorized - {url}")
        if response.status_code == 404:
            raise Failed(f"URL Error: No file found at {url}")
        if response.status_code >= 400:
            raise Failed(f"URL Error: {response.status_code} on {url}")
        # get_yaml never sets a path, so save() was already a no-op here - read_only=True is a pure speed win (safe loader) plus a defensive guard against future misuse.
        return YAML(input_data=response.content, check_empty=check_empty, read_only=True)

    def get_image(self, url, session=None, validate_only=False):
        # Keyed on (url, validate_only) so a bodyless HEAD check can never be served back to a caller that needs real content (nightly's leaked version wrote this cache but never read it back).
        cache_key = (url, validate_only)
        if cache_key in self._image_url_cache:
            response = self._image_url_cache[cache_key]
            if response.status_code == 404:
                raise ImageNotFound(f"Image Error: Not Found on Image URL: {url}")
            return response
        # Skip the network round-trip entirely for validate_only checks against Kometa's own stable asset URLs - every run was re-validating ~239 static award/chart logos over the network for no reason.
        if validate_only and url.startswith(self.stable_asset_prefixes):
            return None
        # self.get()/self.head(), not a raw session call, so image fetches keep the @retry exponential-backoff those wrappers provide (nightly's leaked version bypassed it).
        with timings.tag_context("image"):
            try:
                if validate_only:
                    # HEAD-only for validation-only callers (e.g. builder.py's url_poster/url_background/url_logo/url_square_art checks) - same status/Content-Type headers as GET, without downloading the body.
                    response = self.head(url, header=True) if session is None else session.head(url, headers=get_header(None, True, None), timeout=DEFAULT_TIMEOUT, allow_redirects=True)
                else:
                    response = self.get(url, header=True) if session is None else session.get(url, headers=get_header(None, True, None), timeout=DEFAULT_TIMEOUT)
            except (RequestException, RetryError) as e:
                # Network-level failure (reset, timeout, DNS, etc.) is treated the same as an unreachable image, not a crash
                reason = e.last_attempt.exception() if isinstance(e, RetryError) else e
                raise Failed(f"Image Error: Unable to reach Image URL: {url} ({reason})")
        if response.status_code == 404:
            # Memoize confirmed validation misses for this run, independently of downloads.
            if validate_only:
                self._image_url_cache[cache_key] = response
            raise ImageNotFound(f"Image Error: Not Found on Image URL: {url}")
        if response.status_code >= 400:
            raise Failed(f"Image Error: {response.status_code} on Image URL: {url}")
        if "Content-Type" not in response.headers or response.headers["Content-Type"] not in self.image_content_types:
            raise Failed("Image Not PNG, JPG, or WEBP")
        self._image_url_cache[cache_key] = response
        return response

    def get_stream(self, url, location, info="Item"):
        with self.session.get(url, stream=True, timeout=DEFAULT_TIMEOUT) as r:
            r.raise_for_status()
            total_length = r.headers.get("content-length")
            if total_length is not None:
                total_length = int(total_length)
            dl = 0
            last_log = 0.0
            with open(location, "wb") as f:
                for chunk in r.iter_content(chunk_size=8192):
                    dl += len(chunk)
                    f.write(chunk)
                    now = time.monotonic()
                    if now - last_log >= 0.25 or dl == total_length:
                        last_log = now
                        if total_length:
                            logger.ghost(f"Downloading {info}: {dl / total_length * 100:6.2f}%")
                        else:
                            logger.ghost(f"Downloading {info}: {dl} bytes")
                logger.exorcise()

    def get_cloudscrape_html(self, url, headers=None, params=None, language=None):
        cloud_headers = get_header(headers, True, language)
        cloud_headers.pop("User-Agent")
        response = self.cloudscraper.get(url, params=params, headers=cloud_headers, timeout=DEFAULT_TIMEOUT)
        if response.status_code == 403:
            time.sleep(3)
            self.cloudscraper = cloudscraper.create_scraper()
            response = self.cloudscraper.get(url, params=params, headers=cloud_headers, timeout=DEFAULT_TIMEOUT)
        return html.fromstring(response.content)

    def get_html(self, url, headers=None, params=None, header=None, language=None):
        return html.fromstring(self.get(url, headers=headers, params=params, header=header, language=language).content)

    def get_json(self, url, json=None, headers=None, params=None, header=None, language=None):
        response = self.get(url, json=json, headers=headers, params=params, header=header, language=language)
        try:
            return response.json()
        except ValueError:
            logger.error(str(response.content))
            raise

    @_request_retry()
    def get(self, url, json=None, headers=None, params=None, header=None, language=None):
        return _raise_for_rate_limit(self.session.get(url, json=json, headers=get_header(headers, header, language), params=params, timeout=DEFAULT_TIMEOUT))

    def get_once(self, url, json=None, headers=None, params=None, header=None, language=None):
        """One request that returns HTTP 429 instead of retrying it. Callers apply their own Retry-After cap."""
        return self.session.get(url, json=json, headers=get_header(headers, header, language), params=params, timeout=DEFAULT_TIMEOUT)

    def post_once(self, url, data=None, json=None, headers=None, header=None, language=None):
        """One request that returns HTTP 429 instead of retrying it. Callers apply their own Retry-After cap."""
        return self.session.post(url, data=data, json=json, headers=get_header(headers, header, language), timeout=DEFAULT_TIMEOUT)

    @_request_retry()
    def head(self, url, headers=None, header=None, language=None):
        return _raise_for_rate_limit(self.session.head(url, headers=get_header(headers, header, language), timeout=DEFAULT_TIMEOUT, allow_redirects=True))

    def get_image_encoded(self, url):
        return base64.b64encode(self.get(url).content).decode("utf-8")

    def post_html(self, url, data=None, json=None, headers=None, header=None, language=None):
        return html.fromstring(self.post(url, data=data, json=json, headers=headers, header=header, language=language).content)

    def post_json(self, url, data=None, json=None, headers=None, header=None, language=None):
        response = self.post(url, data=data, json=json, headers=headers, header=header, language=language)
        try:
            return response.json()
        except ValueError:
            logger.error(str(response.content))
            raise

    @_request_retry()
    def post(self, url, data=None, json=None, headers=None, header=None, language=None):
        return _raise_for_rate_limit(self.session.post(url, data=data, json=json, headers=get_header(headers, header, language), timeout=DEFAULT_TIMEOUT))

    def has_new_version(self):
        return self.local and self.latest and self.local.main != self.latest.main or (self.local.build and self.local.build < self.latest.build)

    @property
    def branch(self):
        # "develop" is kept as a recognized value here because installs still on that tag/branch genuinely
        # report it via git_branch/env_branch - but develop is now just an automatic mirror of nightly (see
        # release-develop.yml), so there's no longer a way to tell them apart by version/build number alone,
        # and no need to: they're always identical.
        if self._branch is None:
            if self.git_branch in ["develop", "nightly"]:
                self._branch = self.git_branch
            elif self.env_branch in ["develop", "nightly"]:
                self._branch = self.env_branch
            elif self.local.build > 0:
                self._branch = "nightly"
            else:
                self._branch = "master"
        return self._branch

    @property
    def latest(self):
        if self._latest is None:
            if self.branch in ("develop", "nightly"):
                self._latest = self.nightly
            else:
                self._latest = self.master
        return self._latest

    @property
    def newest(self):
        if self._newest is None:
            self._newest = self.latest if self.latest and (self.local.main != self.latest.main or (self.local.build and self.local.build < self.latest.build)) else None
        return self._newest

    @property
    def master(self):
        if self._master is None:
            self._master = self._version("master")
        return self._master

    @property
    def nightly(self):
        if self._nightly is None:
            self._nightly = self._version("nightly")
        return self._nightly

    def _version(self, level):
        try:
            url = f"https://raw.githubusercontent.com/Kometa-Team/Kometa/{level}/VERSION"
            return Version(self.get(url).content.decode().strip())
        except ConnectionError:
            return Version()


class YAML:
    def __init__(self, path=None, input_data=None, check_empty=False, create=False, start_empty=False, read_only=False):
        self.path = path
        self.input_data = input_data
        self.read_only = read_only
        # read_only loads use ruamel's safe loader instead of the default round-trip loader - skips comment/formatting-preservation bookkeeping that's pure overhead for files we never save() back out.
        self.yaml = ruamel.yaml.YAML(typ="safe") if read_only else ruamel.yaml.YAML()
        if not read_only:
            self.yaml.width = 100000
            self.yaml.indent(mapping=2, sequence=2)
        try:
            if input_data:
                self.data = self.yaml.load(input_data)
            else:
                if not self.path:
                    raise Failed("YAML Error: Either path or input_data must be provided")
                if start_empty or (create and not os.path.exists(self.path)):
                    with open(self.path, "w"):
                        pass
                    self.data = {}
                else:
                    with open(self.path, encoding="utf-8") as fp:
                        self.data = self.yaml.load(fp)
        except ruamel.yaml.YAMLError as e:
            problem = getattr(e, "problem", None)
            if problem and "found character '\\t' that cannot start any token" in problem:
                location = f"{e.args[3].name}; line {e.args[3].line + 1} column {e.args[3].column + 1}"
                e = f"Tabs are not allowed in YAML files; only spaces are allowed.\nfirst tab character found at:\n{location}"
            else:
                e = str(e).replace("\n", "\n      ")

            raise Failed(f"YAML Error: {e}")
        except Exception as e:
            raise Failed(f"YAML Error: {e}")
        if not self.data or not isinstance(self.data, dict):
            if check_empty:
                raise Failed("YAML Error: File is empty")
            self.data = {}

    def save(self):
        if self.read_only:
            raise Failed("YAML Error: save() called on a read_only YAML object")
        if self.path:
            with open(self.path, "w", encoding="utf-8") as fp:
                self.yaml.dump(self.data, fp)
