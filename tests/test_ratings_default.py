"""Consistency checks for ``defaults/overlays/ratings.yml``.

Only IMDb, Rotten Tomatoes and Metacritic have a "Top" badge (IMDb Top 250,
Certified Fresh, Must-See). For every other rating image the ``Rating<n>Top``
overlay must be skipped by ``run_this``; otherwise it has no builder and logs
``Overlay Error: No builders were found`` on every run.
"""

from pathlib import Path

import yaml

RATINGS_FILE = Path(__file__).resolve().parent.parent / "defaults" / "overlays" / "ratings.yml"


def _conditionals():
    data = yaml.safe_load(RATINGS_FILE.read_text(encoding="utf-8"))
    return data["templates"]["Rating"]["default"], data["templates"]["Rating"]["conditionals"]


def _as_list(value):
    return value if isinstance(value, list) else [value]


def test_every_rating_image_without_top_badge_skips_the_top_overlay():
    _, conditionals = _conditionals()
    images = {condition["value"] for condition in conditionals["rating<<rating_num>>_image"]["conditions"]}

    # Images that have a "Top" builder (mdblist_list / imdb_chart).
    top_images = set()
    for name in ("mdblist_top", "imdb_top"):
        for condition in conditionals[name]["conditions"]:
            top_images.update(_as_list(condition["rating<<rating_num>>_image"]))

    skipped = set()
    for condition in conditionals["run_this"]["conditions"]:
        if condition.get("image_level") == "Top" and condition.get("value") is False and "rating<<rating_num>>_image" in condition:
            skipped.update(_as_list(condition["rating<<rating_num>>_image"]))

    assert top_images, "expected at least one rating image with a Top builder"
    missing = sorted(images - top_images - skipped)
    assert not missing, f"Rating<n>Top is not skipped for {missing}, so it runs without a builder"
