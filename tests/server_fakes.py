"""Silo, Jellyfin and Emby libraries, servers and sessions for tests that run without a server."""

from modules.mediabrowser import Emby, EmbyMediaServer, Jellyfin, JellyfinMediaServer
from modules.silo import Silo, SiloMediaServer, _SiloSection


class BrowserSession:
    def __init__(self, responses):
        self.headers = {}
        self.verify = True
        self.calls = []
        self.responses = list(responses)

    def request(self, method, url, params=None, json=None, data=None, headers=None, timeout=None):
        self.calls.append({"method": method, "url": url, "params": params, "json": json, "data": data, "headers": headers, "timeout": timeout})
        response = self.responses.pop(0)
        if isinstance(response, Exception):
            raise response
        return response


def browser_server(kind="jellyfin", **overrides):
    values = {"url": "http://media:8096", "token": "token", "name": "Cinema", "user_id": "user-1"}
    values.update(overrides)
    return JellyfinMediaServer(**values) if kind == "jellyfin" else EmbyMediaServer(**values)


def browser_library(client, kind="jellyfin", **overrides):
    library_class = Jellyfin if kind == "jellyfin" else Emby
    library = library_class.__new__(library_class)
    library.server = overrides.get("server") or browser_server(kind)
    library.client = client
    library.url = library.server.url
    library.library_id = "lib-1"
    library.is_movie = True
    library.is_show = False
    library.type = "Movie"
    library.name = "Films"
    library.timeout = library.server.timeout
    library.stats = {"deleted": 0}
    library.config = type("Config", (), {"notify": lambda *args, **kwargs: None, "notify_delete": lambda *args, **kwargs: None})()
    library.filter_attr_cache = {}
    library.movie_rating_key_map = {}
    library.show_rating_key_map = {}
    library.imdb_rating_key_map = {}
    library.movie_map = {}
    library.show_map = {}
    library.imdb_map = {}
    library.plex_map_levels = set()
    library._all_items = []
    return library


class SiloSession:
    def __init__(self, responses):
        self.headers = {}
        self.verify = True
        self.calls = []
        self.responses = list(responses)

    def request(self, method, url, params=None, json=None, headers=None, timeout=None, files=None):
        self.calls.append({"method": method, "url": url, "params": params, "json": json, "headers": headers, "timeout": timeout, "files": files, "profile": self.headers.get("X-Profile-Id")})
        return self.responses.pop(0)


def silo_server(**overrides):
    overrides.setdefault("pace_requests", True)
    values = {"url": "http://silo:8090", "token": "token", "name": "Shelf", "profile_id": "profile"}
    values.update(overrides)
    return SiloMediaServer(**values)


def silo_library(client, **overrides):
    library = Silo.__new__(Silo)
    library.server = overrides.get("server") or silo_server()
    library.client = client
    library.library_id = "lib-1"
    library.timeout = library.server.timeout
    library.is_movie = True
    library.is_show = False
    library.type = "Movie"
    library.name = "Films"
    library.stats = {"deleted": 0}
    library.config = type("Config", (), {"notify": lambda *args, **kwargs: None, "notify_delete": lambda *args, **kwargs: None})()
    library.filter_attr_cache = {}
    library.movie_rating_key_map = {}
    library.show_rating_key_map = {}
    library.imdb_rating_key_map = {}
    library.movie_map = {}
    library.show_map = {}
    library.imdb_map = {}
    library.plex_map_levels = set()
    library._all_items = []
    library.Plex = _SiloSection("movie", "en", library.library_id, "Films")
    for name, value in overrides.items():
        setattr(library, name, value)
    return library
