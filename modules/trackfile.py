import csv
import json
import math
import os
import re
from typing import NamedTuple

from modules import util
from modules.util import Failed

logger = util.logger

builders = ["track_file"]
supported_extensions = (".csv", ".m3u", ".m3u8")
max_duration_seconds = 86400

csv_header_aliases = {
    "artist": ("artist", "artist name", "artist name(s)"),
    "album": ("album", "album name"),
    "title": ("title", "track", "track name", "name"),
    "duration": ("duration", "time"),
    "duration_ms": ("duration (ms)", "track duration (ms)"),
}
csv_required_headers = ("artist", "album", "title")

_INVALID_EXTINF = object()
_CLOCK_MM_SS_PATTERN = re.compile(r"^(\d+):(\d{2}(?:\.\d+)?)$")
_CLOCK_HH_MM_SS_PATTERN = re.compile(r"^(\d+):(\d{2}):(\d{2}(?:\.\d+)?)$")


class TrackEntry(NamedTuple):
    artist: str
    album: str | None
    title: str
    duration: float | None


def _log_info(message):
    active_logger = logger or util.logger
    if active_logger:
        active_logger.info(message)


def _is_url(value):
    return value.lower().startswith(("http://", "https://"))


def _log_ignored_duration(text, source, reason=None):
    location = f" in {source}" if source else ""
    if reason:
        _log_info(f"Track File: ignored duration '{text}'{location} ({reason})")
    else:
        _log_info(f"Track File: ignored invalid duration '{text}'{location}")


def _parse_numeric_duration(text, source=None, scale=1.0):
    try:
        raw_value = float(text)
    except ValueError:
        _log_ignored_duration(text, source)
        return None

    if not math.isfinite(raw_value):
        _log_ignored_duration(text, source)
        return None
    if raw_value in (0, -1):
        return None
    if raw_value < 0:
        _log_ignored_duration(text, source)
        return None
    seconds = raw_value / scale
    if seconds > max_duration_seconds:
        _log_ignored_duration(text, source, f"exceeds {max_duration_seconds} seconds")
        return None
    return seconds


def _parse_duration(value, source=None):
    if value is None:
        return None
    text = str(value).strip()
    if not text:
        return None

    if ":" in text:
        mm_ss = _CLOCK_MM_SS_PATTERN.fullmatch(text)
        hh_mm_ss = _CLOCK_HH_MM_SS_PATTERN.fullmatch(text) if mm_ss is None else None
        if mm_ss:
            minutes = int(mm_ss.group(1))
            seconds_part = float(mm_ss.group(2))
            if not math.isfinite(seconds_part) or seconds_part >= 60:
                _log_ignored_duration(text, source)
                return None
            total = minutes * 60 + seconds_part
        elif hh_mm_ss:
            hours = int(hh_mm_ss.group(1))
            minutes = int(hh_mm_ss.group(2))
            seconds_part = float(hh_mm_ss.group(3))
            if minutes >= 60 or not math.isfinite(seconds_part) or seconds_part >= 60:
                _log_ignored_duration(text, source)
                return None
            total = hours * 3600 + minutes * 60 + seconds_part
        else:
            _log_ignored_duration(text, source)
            return None

        if total <= 0:
            _log_ignored_duration(text, source)
            return None
        if total > max_duration_seconds:
            _log_ignored_duration(text, source, f"exceeds {max_duration_seconds} seconds")
            return None
        return total

    return _parse_numeric_duration(text, source)


def _parse_duration_ms(value, source=None):
    if value is None:
        return None
    text = str(value).strip()
    if not text:
        return None
    return _parse_numeric_duration(text, source, scale=1000.0)


def validate_file(data):
    if isinstance(data, bool) or not isinstance(data, (str, list)):
        raise Failed("Track File Error: track_file must be a file path or a list of file paths")
    if isinstance(data, list):
        if not data:
            raise Failed("Track File Error: track_file cannot be empty")
        for entry in data:
            if isinstance(entry, bool) or not isinstance(entry, str):
                raise Failed("Track File Error: track_file paths must be strings")

    raw_paths = util.get_list(data, split=False, return_none=False)
    if not raw_paths:
        raise Failed("Track File Error: track_file cannot be empty")

    valid_files = []
    for entry in raw_paths:
        path = str(entry).strip()
        if not path:
            raise Failed("Track File Error: track_file path cannot be blank")
        if _is_url(path):
            raise Failed(f"Track File Error: URLs are not supported by track_file: {path}")
        file_path = os.path.abspath(path)
        if not os.path.isfile(file_path):
            raise Failed(f"Track File Error: File not found at {file_path}")
        _, extension = os.path.splitext(file_path)
        if extension.lower() not in supported_extensions:
            raise Failed(f"Track File Error: Unsupported file type for {file_path} (expected .csv, .m3u, or .m3u8)")
        valid_files.append(file_path)
    return valid_files


def _row_is_blank(row):
    for key, value in row.items():
        if key is None:
            if isinstance(value, list) and any(str(part).strip() for part in value if part is not None):
                return False
        elif value is not None and str(value).strip():
            return False
    return True


def _parse_csv(file_path):
    entries = []
    try:
        with open(file_path, encoding="utf-8-sig", newline="") as handle:
            reader = csv.DictReader(handle)
            if not reader.fieldnames:
                raise Failed(f"Track File Error: CSV file {file_path} is missing required headers: {', '.join(csv_required_headers)}")
            normalized_headers = {}
            for raw_header in reader.fieldnames:
                if raw_header is None:
                    continue
                normalized = raw_header.strip().lower()
                if normalized and normalized not in normalized_headers:
                    normalized_headers[normalized] = raw_header
            columns = {}
            for field, aliases in csv_header_aliases.items():
                for alias in aliases:
                    if alias in normalized_headers:
                        columns[field] = normalized_headers[alias]
                        break
            missing_headers = [field for field in csv_required_headers if field not in columns]
            if missing_headers:
                raise Failed(f"Track File Error: CSV file {file_path} is missing required header(s): {', '.join(missing_headers)}")

            duration_column = columns.get("duration")
            duration_ms_column = columns.get("duration_ms")
            for row_number, row in enumerate(reader, 2):
                if _row_is_blank(row):
                    continue
                artist = str(row.get(columns["artist"]) or "").strip()
                album = str(row.get(columns["album"]) or "").strip() or None
                title = str(row.get(columns["title"]) or "").strip()
                if not artist or not title:
                    if artist or title:
                        missing_field = "title" if not title else "artist"
                        present = artist or title
                        _log_info(f"Track File: skipped {present} in {file_path} row {row_number} (missing {missing_field})")
                    else:
                        _log_info(f"Track File: skipped row {row_number} in {file_path} (missing artist and title)")
                    continue
                source = f"{file_path} row {row_number}"
                if duration_column:
                    duration = _parse_duration(row.get(duration_column), source=source)
                elif duration_ms_column:
                    duration = _parse_duration_ms(row.get(duration_ms_column), source=source)
                else:
                    duration = None
                entries.append(TrackEntry(artist=artist, album=album, title=title, duration=duration))
    except (OSError, UnicodeDecodeError, csv.Error) as e:
        raise Failed(f"Track File Error: Unable to read {file_path}: {e}") from e
    return entries


def _parse_m3u(file_path):
    entries = []
    pending_extinf: tuple[str, str, float | None] | object | None = None
    pending_album: str | None = None

    def flush_pending():
        nonlocal pending_extinf, pending_album
        if isinstance(pending_extinf, tuple):
            artist, title, duration = pending_extinf
            entries.append(TrackEntry(artist=artist, album=pending_album, title=title, duration=duration))
        pending_extinf = None
        pending_album = None

    try:
        with open(file_path, encoding="utf-8-sig") as handle:
            for line_number, raw_line in enumerate(handle, 1):
                line = raw_line.strip()
                if not line:
                    continue
                if line.startswith("#"):
                    upper = line.upper()
                    if upper.startswith("#EXTINF:"):
                        if pending_extinf is not None:
                            flush_pending()
                        payload = line[8:]
                        if "," not in payload:
                            _log_info(f"Track File: skipped malformed #EXTINF in {file_path} line {line_number}")
                            pending_extinf = _INVALID_EXTINF
                            continue
                        duration_text, metadata = payload.split(",", 1)
                        metadata = metadata.strip()
                        if " - " not in metadata:
                            _log_info(f"Track File: skipped {metadata or line} in {file_path} line {line_number} (missing ' - ' separator)")
                            pending_extinf = _INVALID_EXTINF
                            continue
                        artist, title = (part.strip() for part in metadata.split(" - ", 1))
                        if not artist or not title:
                            _log_info(f"Track File: skipped {metadata} in {file_path} line {line_number} (missing artist or title)")
                            pending_extinf = _INVALID_EXTINF
                            continue
                        duration = _parse_duration(duration_text, source=f"{file_path} line {line_number}")
                        pending_extinf = (artist, title, duration)
                    elif upper.startswith("#EXTALB:") or upper.startswith("#EXTALBUM:"):
                        album_value = line.split(":", 1)[1].strip()
                        pending_album = album_value or None
                    continue

                # Location line: never open, stat, or fetch it.
                if pending_extinf is None:
                    _log_info(f"Track File: skipped {line} in {file_path} line {line_number} (missing #EXTINF)")
                    pending_album = None
                else:
                    flush_pending()
    except (OSError, UnicodeDecodeError) as e:
        raise Failed(f"Track File Error: Unable to read {file_path}: {e}") from e

    if isinstance(pending_extinf, tuple):
        flush_pending()
    return entries


def _parse_file(file_path):
    _, extension = os.path.splitext(file_path)
    if extension.lower() == ".csv":
        return _parse_csv(file_path)
    return _parse_m3u(file_path)


def get_rating_keys(data, library):
    from modules.plex import MusicMatcher

    paths = validate_file(data)
    entries = []
    for file_path in paths:
        _log_info(f"Processing Track File: {file_path}")
        entries.extend(_parse_file(file_path))

    if not entries:
        raise Failed("Track File Error: No tracks found.")

    matcher = MusicMatcher([library], "track", track_artist_fallback=True)
    results = []
    seen = set()
    seen_missing = set()
    for entry in entries:
        match = None
        reason = "not found"
        if entry.artist and entry.album and entry.title:
            match, reason = matcher.match(artist=entry.artist, album=entry.album, track=entry.title)
        if match is None and entry.duration is not None and entry.duration > 0:
            duration_ms = int(round(entry.duration * 1000))
            duration_match, duration_reason = matcher.match_track_duration(entry.artist, entry.title, duration_ms)
            if duration_match is not None:
                match, reason = duration_match, None
            elif duration_reason == "ambiguous":
                reason = "ambiguous"
        if match is None:
            fallback_match, fallback_reason = matcher.match_track_artist_title(entry.artist, entry.title)
            if fallback_match is not None:
                match, reason = fallback_match, None
            elif fallback_reason == "ambiguous":
                reason = "ambiguous"

        if match is not None:
            rating_key = match.ratingKey
            if rating_key not in seen:
                results.append((rating_key, "ratingKey"))
                seen.add(rating_key)
        else:
            label = f"{entry.artist} - {entry.album} - {entry.title}" if entry.album else f"{entry.artist} - {entry.title}"
            _log_info(f"Track File: skipped {label} ({reason})")
            missing = {"level": "track", "artist": entry.artist, "album": entry.album, "name": entry.title, "mbid": None, "reason": reason}
            missing_key = (entry.artist, entry.album, entry.title, reason)
            if missing_key not in seen_missing:
                results.append((json.dumps(missing), "music_missing"))
                seen_missing.add(missing_key)
    return results
