import gzip
import json
import os
import re

from modules import util
from modules.util import Failed

builders = ["text_file", "text"]

imdb_pattern = re.compile(r"^(tt\d+)$", re.IGNORECASE)
plex_guid_pattern = re.compile(r"^plex://[a-z_]+/[0-9a-f]{24}$", re.IGNORECASE)
music_plex_guid_pattern = re.compile(r"^plex://(?:artist|album|track)/[0-9a-f]{24}$", re.IGNORECASE)
plex_id_pattern = re.compile(r"^[0-9a-f]{24}$", re.IGNORECASE)
tvdb_season_pattern = re.compile(r"^([0-9]+)\s*[_/:-]\s*([0-9]+)$")
tvdb_episode_pattern = re.compile(r"^([0-9]+)\s*[_/:-]\s*([0-9]+)\s*[_/:-]\s*([0-9]+)$")

json_id_keys = {
    "imdb": "imdb",
    "imdb_id": "imdb",
    "tmdb": "tmdb",
    "tmdb_id": "tmdb",
    "tvdb": "tvdb",
    "tvdb_id": "tvdb",
    "tvdb_season": "tvdb_season",
    "tvdb_episode": "tvdb_episode",
    "plex": "plex",
    "plex_id": "plex",
    "plex_guid": "plex",
}
typed_id_keys = {
    "imdb": "imdb",
    "tmdb": "tmdb",
    "tvdb": "tvdb",
    "tvdb_season": "tvdb_season",
    "tvdb_episode": "tvdb_episode",
    "plex": "plex",
    "url": "url",
}


class TextFile:
    def __init__(self, requests):
        self.requests = requests

    def _is_url(self, value):
        return str(value).startswith(("http://", "https://"))

    def _clean_line(self, line):
        entry = str(line).strip()
        if not entry or entry.startswith("#"):
            return ""
        comment_match = re.search(r"\s+#", entry)
        if comment_match:
            entry = entry[: comment_match.start()].rstrip()
        return entry

    def _request(self, url, name="Text File"):
        response = self.requests.get(url)
        if response.status_code >= 400:
            raise Failed(f"{name} Error: JSON not found at {url}")
        try:
            return response.json()
        except ValueError:
            content = getattr(response, "content", None)
            if content is None:
                raise Failed(f"{name} Error: JSON not found at {url}")
            raw = content.encode("utf-8") if isinstance(content, str) else bytes(content)
            if raw.startswith(b"\x1f\x8b"):
                try:
                    raw = gzip.decompress(raw)
                except OSError:
                    raise Failed(f"{name} Error: JSON not found at {url}")
            try:
                return json.loads(raw)
            except (TypeError, json.JSONDecodeError, UnicodeDecodeError):
                raise Failed(f"{name} Error: JSON not found at {url}")

    def _request_text(self, url, name="Text File"):
        response = self.requests.get(url)
        if response.status_code >= 400:
            raise Failed(f"{name} Error: Text File not found at {url}")
        content = getattr(response, "content", None)
        if content is None:
            raise Failed(f"{name} Error: Text File not found at {url}")
        raw = content.encode("utf-8") if isinstance(content, str) else bytes(content)
        if raw.startswith(b"\x1f\x8b"):
            try:
                raw = gzip.decompress(raw)
            except OSError:
                raise Failed(f"{name} Error: Text File not found at {url}")
        try:
            return raw.decode("utf-8")
        except UnicodeDecodeError:
            raise Failed(f"{name} Error: Text File not found at {url}")

    def _request_list(self, url, name="Text File"):
        data = self._request(url, name=name)
        if not isinstance(data, list):
            raise Failed(f"{name} Error: JSON list not found at {url}")
        return data

    def _normalize_plex(self, value, source, error_name="Text File"):
        plex_value = str(value).strip().lower()
        if plex_guid_pattern.match(plex_value) or plex_id_pattern.match(plex_value):
            return [(plex_value, "plex")]
        raise Failed(f"{error_name} Error: Plex ID not supported in {source}: {value}")

    def _log_music_skip(self, source, entry, error_name="Text File"):
        if util.logger:
            util.logger.warning(f"{error_name} Warning: Skipping unsupported music line in {source}: {entry}")

    def _normalize_music_mbid(self, value, source, entry, error_name="Text File"):
        from modules.plex import music_mbid_pattern

        mbid = str(value).strip().lower()
        if music_mbid_pattern.fullmatch(mbid):
            return [(mbid, "music_mbid")]
        self._log_music_skip(source, entry, error_name=error_name)
        return []

    def _normalize_music_plex(self, value, source, entry, error_name="Text File"):
        plex_value = str(value).strip().lower()
        if music_plex_guid_pattern.match(plex_value) or plex_id_pattern.match(plex_value):
            return [(plex_value, "plex")]
        self._log_music_skip(source, entry, error_name=error_name)
        return []

    def _is_music_title_entry(self, entry):
        parts = [part.strip() for part in entry.split(" - ")]
        return len(parts) == 3 and all(parts)

    def _has_explicit_music_id_prefix(self, entry):
        lower_entry = entry.lower()
        return lower_entry.startswith(("mbid:", "plex://", "plex:", "url:")) or entry.startswith(("http://", "https://"))

    def _is_music_id_entry(self, entry):
        return self._has_explicit_music_id_prefix(entry) or bool(plex_id_pattern.match(entry)) or entry.isdigit()

    def _parse_music_line(self, entry, source, error_name="Text File"):
        lower_entry = entry.lower()
        if lower_entry.startswith("mbid:"):
            return self._normalize_music_mbid(entry.split(":", 1)[1], source, entry, error_name=error_name)
        if lower_entry.startswith("plex://"):
            return self._normalize_music_plex(entry, source, entry, error_name=error_name)
        if lower_entry.startswith("plex:"):
            return self._normalize_music_plex(entry.split(":", 1)[1], source, entry, error_name=error_name)
        if plex_id_pattern.match(entry):
            return [(lower_entry, "plex")]
        if lower_entry.startswith("url:"):
            return self._parse_json_url(entry.split(":", 1)[1].strip(), is_movie=None, is_music=True, error_name=error_name)
        if entry.startswith(("http://", "https://")):
            return self._parse_json_url(entry, is_movie=None, is_music=True, error_name=error_name)
        if entry.isdigit():
            return [(int(entry), "ratingKey")]
        parts = [part.strip() for part in entry.split(" - ")]
        if len(parts) == 3 and all(parts):
            artist, album, title = parts
            return [(json.dumps({"artist": artist, "album": album, "title": title}), "music_track")]
        self._log_music_skip(source, entry, error_name=error_name)
        return []

    def _first_value(self, data, keys):
        for key in keys:
            if key in data and data[key] is not None:
                return data[key]
        return None

    def _normalize_tvdb_part(self, value_type, value, source, error_name="Text File"):
        item_label = "TVDb Episode" if value_type == "tvdb_episode" else "TVDb Season"
        if isinstance(value, dict):
            values = [
                self._first_value(value, ["tvdb_id", "tvdb", "show_id", "id"]),
                self._first_value(value, ["season", "season_num", "season_number"]),
            ]
            if value_type == "tvdb_episode":
                values.append(self._first_value(value, ["episode", "episode_num", "episode_number"]))
        elif isinstance(value, (list, tuple)):
            values = list(value)
        else:
            match = (tvdb_episode_pattern if value_type == "tvdb_episode" else tvdb_season_pattern).match(str(value).strip())
            values = list(match.groups()) if match else None

        expected = 3 if value_type == "tvdb_episode" else 2
        if not values or len(values) != expected or any(part is None for part in values):
            raise Failed(f"{error_name} Error: {item_label} not supported in {source}: {value}")

        try:
            normalized = [int(str(part).strip()) for part in values]
        except ValueError:
            raise Failed(f"{error_name} Error: {item_label} not supported in {source}: {value}")

        return [("_".join(str(part) for part in normalized), value_type)]

    def _normalize_value(self, value_type, value, source, is_movie=None, error_name="Text File"):
        if value_type == "imdb":
            imdb_id = util.get_id_from_imdb_url(value) if "imdb.com/title/" in str(value) else str(value).strip()
            if imdb_pattern.match(imdb_id):
                return [(imdb_id, "imdb")]
            raise Failed(f"{error_name} Error: IMDb ID not supported in {source}: {value}")
        if value_type == "tmdb":
            tmdb_id = util.regex_first_int(value, "TMDb ID")
            if is_movie is True:
                return [(tmdb_id, "tmdb")]
            elif is_movie is False:
                return [(tmdb_id, "tmdb_show")]
            else:
                return [(tmdb_id, "tmdb"), (tmdb_id, "tmdb_show")]
        if value_type == "tvdb":
            return [(util.regex_first_int(value, "TVDb ID"), "tvdb")]
        if value_type in ["tvdb_season", "tvdb_episode"]:
            return self._normalize_tvdb_part(value_type, value, source, error_name=error_name)
        if value_type == "plex":
            return self._normalize_plex(value, source, error_name=error_name)
        if value_type == "url":
            return self._parse_json_url(value, is_movie=is_movie, error_name=error_name)
        raise Failed(f"{error_name} Error: {value_type} is not a supported ID type in {source}")

    def _parse_music_json_item(self, item, source, error_name="Text File"):
        if isinstance(item, (str, int)) and not isinstance(item, bool):
            return self._parse_line(str(item), source, is_movie=None, is_music=True, error_name=error_name)
        if not isinstance(item, dict):
            self._log_music_skip(source, item, error_name=error_name)
            return []
        if "type" in item and any(k in item for k in ["id", "value"]):
            item_type = str(item["type"]).lower()
            item_value = item["id"] if "id" in item else item["value"]
            if item_type == "mbid":
                return self._normalize_music_mbid(item_value, source, item, error_name=error_name)
            if item_type in ("plex", "plex_id", "plex_guid"):
                return self._normalize_music_plex(item_value, source, item, error_name=error_name)
            if item_type in ("rating_key", "plex_rating_key") and str(item_value).strip().isdigit():
                return [(int(str(item_value).strip()), "ratingKey")]
            if item_type == "url":
                return self._parse_json_url(item_value, is_movie=None, is_music=True, error_name=error_name)
        if "mbid" in item:
            return self._normalize_music_mbid(item["mbid"], source, item, error_name=error_name)
        for key in ("plex", "plex_id", "plex_guid"):
            if key in item:
                return self._normalize_music_plex(item[key], source, item, error_name=error_name)
        for key in ("rating_key", "plex_rating_key"):
            if key in item and str(item[key]).strip().isdigit():
                return [(int(str(item[key]).strip()), "ratingKey")]
        artist = self._first_value(item, ["artist"])
        album = self._first_value(item, ["album"])
        title = self._first_value(item, ["title", "track"])
        artist = str(artist).strip() if artist is not None else ""
        album = str(album).strip() if album is not None else ""
        title = str(title).strip() if title is not None else ""
        if artist and album and title:
            return [(json.dumps({"artist": artist, "album": album, "title": title}), "music_track")]
        self._log_music_skip(source, item, error_name=error_name)
        return []

    def _parse_json_item(self, item, source, is_movie=None, is_music=False, error_name="Text File"):
        if is_music:
            return self._parse_music_json_item(item, source, error_name=error_name)
        if isinstance(item, (str, int)):
            return self._parse_line(str(item), source, is_movie=is_movie, error_name=error_name)
        if not isinstance(item, dict):
            raise Failed(f"{error_name} Error: Unsupported JSON item found in {source}: {item}")
        item_type = None
        item_value = None
        if "type" in item and any(k in item for k in ["id", "value"]):
            item_type = str(item["type"]).lower()
            item_value = item["id"] if "id" in item else item["value"]
        elif "source" in item and any(k in item for k in ["id", "value"]):
            item_type = str(item["source"]).lower()
            item_value = item["id"] if "id" in item else item["value"]
        else:
            for key, value_type in json_id_keys.items():
                if key in item:
                    item_type = value_type
                    item_value = item[key]
                    break
        if item_type in typed_id_keys:
            return self._normalize_value(typed_id_keys[item_type], item_value, source, is_movie=is_movie, error_name=error_name)
        raise Failed(f"{error_name} Error: No supported IDs found in {source}: {item}")

    def _parse_json_url(self, url, is_movie=None, is_music=False, error_name="Text File"):
        url = str(url).strip()
        ids = []
        for i, item in enumerate(self._request_list(url, name=error_name), 1):
            ids.extend(self._parse_json_item(item, f"{url} item {i}", is_movie=is_movie, is_music=is_music, error_name=error_name))
        if not ids:
            raise Failed(f"{error_name} Error: No IDs found at {url}")
        return ids

    def _parse_text_url(self, url, is_movie=None, is_music=False):
        try:
            return self._parse_json_url(url, is_movie=is_movie, is_music=is_music)
        except Failed:
            ids = self._parse_source_lines(((line, f"{url}:{line_number}") for line_number, line in enumerate(self._request_text(url).splitlines(), 1)), is_movie=is_movie, is_music=is_music)
            if not ids:
                raise Failed(f"Text File Error: No IDs found at {url}")
            return ids

    def _parse_line(self, line, source, is_movie=None, is_music=False, error_name="Text File"):
        if is_music:
            raw_entry = str(line).strip()
            if not raw_entry or raw_entry.startswith("#"):
                return []
            cleaned = self._clean_line(raw_entry)
            comment_match = re.search(r"\s+#", raw_entry)
            has_spaced_note = comment_match is not None and (comment_match.end() == len(raw_entry) or raw_entry[comment_match.end()].isspace())
            use_cleaned = self._has_explicit_music_id_prefix(cleaned) or (self._is_music_id_entry(cleaned) and (has_spaced_note or not self._is_music_title_entry(raw_entry)))
            music_entry = cleaned if use_cleaned else raw_entry
            return self._parse_music_line(music_entry, source, error_name=error_name)
        entry = self._clean_line(line)
        if not entry:
            return []
        type_match = re.match(r"^([a-z_]+):(.*)$", entry, re.IGNORECASE)
        if type_match and not entry.lower().startswith(("http://", "https://", "plex://")):
            entry_type = type_match.group(1).lower()
            if entry_type in typed_id_keys:
                return self._normalize_value(typed_id_keys[entry_type], type_match.group(2).strip(), source, is_movie=is_movie, error_name=error_name)
        if imdb_pattern.match(entry) or "imdb.com/title/" in entry:
            return self._normalize_value("imdb", entry, source, error_name=error_name)
        if plex_guid_pattern.match(entry) or plex_id_pattern.match(entry):
            return self._normalize_plex(entry, source, error_name=error_name)
        if entry.startswith(("http://", "https://")):
            return self._parse_json_url(entry, is_movie=is_movie, error_name=error_name)
        if entry.isdigit():
            numeric_id = int(entry)
            if is_movie is True:
                return [(numeric_id, "tmdb")]
            if is_movie is False:
                return [(numeric_id, "tvdb")]
            return [(numeric_id, "number")]
        raise Failed(f"{error_name} Error: Line not supported in {source}: {entry}")

    def _parse_source_lines(self, source_lines, is_movie=None, is_music=False, error_name="Text File"):
        ids = []
        for line, source in source_lines:
            ids.extend(self._parse_line(line, source, is_movie=is_movie, is_music=is_music, error_name=error_name))
        return ids

    def _inline_source_lines(self, data):
        if isinstance(data, bool) or not isinstance(data, (str, int, list)):
            raise Failed("Text Error: text must be a string, integer, or list of strings and integers")
        values = data if isinstance(data, list) else [data]
        if not values:
            raise Failed("Text Error: No IDs found.")
        scalar_input = not isinstance(data, list)
        for item_number, value in enumerate(values, 1):
            if isinstance(value, bool) or not isinstance(value, (str, int)):
                raise Failed(f"Text Error: text item {item_number} must be a string or integer")
            lines = str(value).splitlines() or [""]
            for line_number, line in enumerate(lines, 1):
                if scalar_input:
                    source = f"text line {line_number}"
                elif len(lines) == 1:
                    source = f"text item {item_number}"
                else:
                    source = f"text item {item_number} line {line_number}"
                yield line, source

    def validate_text(self, data):
        source_lines = list(self._inline_source_lines(data))
        if not any(self._clean_line(line) for line, _ in source_lines):
            raise Failed("Text Error: No IDs found.")
        return data

    def validate_file(self, data):
        valid_files = []
        for text_file in util.get_list(data, split=False, return_none=False) or []:
            text_file = str(text_file).strip()
            if self._is_url(text_file):
                valid_files.append(text_file)
            else:
                file_path = os.path.abspath(text_file)
                if not os.path.isfile(file_path):
                    raise Failed(f"Text File Error: File not found at {file_path}")
                valid_files.append(file_path)
        return valid_files

    def get_ids(self, data, is_movie=None, is_music=False):
        ids = []
        for file_path in util.get_list(data, split=False, return_none=False) or []:
            if util.logger:
                util.logger.info(f"Processing Text File: {file_path}")
            if self._is_url(file_path):
                ids.extend(self._parse_text_url(file_path, is_movie=is_movie, is_music=is_music))
            else:
                with open(str(file_path), encoding="utf-8") as handle:
                    ids.extend(self._parse_source_lines(((line, f"{file_path}:{line_number}") for line_number, line in enumerate(handle, 1)), is_movie=is_movie, is_music=is_music))
        if not ids:
            raise Failed("Text File Error: No IDs found.")
        return ids

    def get_text_ids(self, data, is_movie=None, is_music=False):
        self.validate_text(data)
        if util.logger:
            util.logger.info("Processing Inline Text")
        ids = self._parse_source_lines(self._inline_source_lines(data), is_movie=is_movie, is_music=is_music, error_name="Text")
        if not ids:
            raise Failed("Text Error: No IDs found.")
        return ids
