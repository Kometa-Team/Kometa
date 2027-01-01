"""Normalize outgoing Arr tag labels without silently losing letters."""

import re
import unicodedata

from modules.util import Failed

latin_replacements = str.maketrans({"æ": "ae", "đ": "d", "ð": "d", "ł": "l", "ø": "o", "œ": "oe", "þ": "th"})


def normalize_tags(tags, service, logger):
    if tags is None:
        return None
    normalized = []
    for tag in tags:
        original = str(tag)
        unaccented = "".join(character for character in unicodedata.normalize("NFKD", original.casefold()) if not unicodedata.combining(character)).translate(latin_replacements)
        if any(character.isalnum() and not character.isascii() for character in unaccented):
            raise Failed(f"{service} Error: Tag {original!r} contains letters or numbers that cannot be converted to an Arr tag")
        unaccented = unaccented.replace("'", "").replace("’", "")
        cleaned = re.sub(r"-+", "-", re.sub(r"[^a-z0-9-]+", "-", unaccented)).strip("-")
        if not cleaned:
            raise Failed(f"{service} Error: Tag {original!r} has no characters accepted by {service} (a-z, 0-9, -)")
        if cleaned != original:
            logger.warning(f"{service} Warning: Tag {original!r} normalized to {cleaned!r}")
        if cleaned not in normalized:
            normalized.append(cleaned)
    return normalized
