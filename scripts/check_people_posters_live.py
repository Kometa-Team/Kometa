"""Check Kometa's People Poster cache against the live People-Images repositories on GitHub.

Runs PeoplePosters several times against a throwaway cache folder and checks that posters are rendered on an empty cache, reused from the cache on the
next run, held back by render_limit, and cleaned up when caching is off. It doesn't touch any Kometa config, cache or media server.
"""

import argparse
import os
import shutil
import sys
import tempfile
import time
from pathlib import Path

from PIL import Image

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from modules import util  # noqa: E402
from modules.logs import MyLogger  # noqa: E402

# Kometa modules read util.logger when they're imported, so it has to exist before the imports below.
LOG_DIR = tempfile.mkdtemp(prefix="kometa-people-live-logs-")
util.logger = MyLogger("Kometa", LOG_DIR, 120, "=", False, False, False, False)

from modules.cache import Cache  # noqa: E402
from modules.github import GitHub  # noqa: E402
from modules.people_posters import DEFAULT_ORIGINAL_REPO, DEFAULT_TRANSPARENT_REPO, PeoplePosters  # noqa: E402
from modules.people_render import STYLES  # noqa: E402
from modules.request import Requests  # noqa: E402
from modules.util import Failed  # noqa: E402

DEFAULT_NAMES = ["Tom Hanks", "Meryl Streep", "Zendaya", "Pedro Pascal"]
MISSING_NAME = "Nobody McFakename Zzz"


class Checker:
    def __init__(self):
        self.failures = []

    def check(self, label, ok, detail=""):
        print(f"  {'PASS' if ok else 'FAIL'}  {label}{f' ({detail})' if detail else ''}")
        if not ok:
            self.failures.append(label)


def run(label, requests, github, cache, cache_dir, params, names, styles):
    posters = PeoplePosters(requests, github, cache, cache_dir, params)
    started = time.perf_counter()
    results = {}
    for name in names:
        for style in styles:
            try:
                image = posters.get(name, style)
                results[(name, style)] = image.location if image else None
            except Failed as e:
                results[(name, style)] = e
    try:
        posters.get(MISSING_NAME, styles[0])
        missing_error = None
    except Failed as e:
        missing_error = str(e)
    try:
        original = posters.original_url(names[0])
        original_status = requests.session.head(original).status_code
    except Failed as e:
        original, original_status = str(e), None
    elapsed = time.perf_counter() - started
    print(f"\n[{label}] {elapsed:.1f}s  rendered={posters.rendered} reused={posters.reused} skipped={posters.skipped} missing={posters.missing}")
    return posters, results, missing_error, original, original_status


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("names", nargs="*", default=DEFAULT_NAMES, help="People to check, as named in the repositories")
    parser.add_argument("--styles", nargs="+", choices=STYLES, default=list(STYLES), help="Styles to render")
    parser.add_argument("--original-repo", default=DEFAULT_ORIGINAL_REPO)
    parser.add_argument("--transparent-repo", default=DEFAULT_TRANSPARENT_REPO)
    parser.add_argument("--branch", default=None, help="Branch to read; blank for each repository's default branch")
    parser.add_argument("--token", default=os.environ.get("GITHUB_TOKEN"), help="GitHub token (default: the GITHUB_TOKEN environment variable)")
    parser.add_argument("--cache-dir", help="Folder for the test cache; reusing one skips the empty-cache run's downloads (default: a temporary folder)")
    parser.add_argument("--keep", action="store_true", help="Keep the temporary cache folder to look at the posters")
    args = parser.parse_args()

    work_dir = args.cache_dir or tempfile.mkdtemp(prefix="kometa-people-live-")
    os.makedirs(work_dir, exist_ok=True)
    total = len(args.names) * len(args.styles)
    params = {"original_repo": args.original_repo, "transparent_repo": args.transparent_repo, "branch": args.branch, "prune_days": 90, "render_limit": 0}
    requests = Requests("0.0.0", "", "nightly", "nightly")
    github = GitHub(requests, {"token": args.token})
    checker = Checker()
    cache = Cache(os.path.join(work_dir, "config.yml"), 60)
    try:
        posters, first, missing_error, original, original_status = run("first run", requests, github, cache, work_dir, params, args.names, args.styles)
        failed = {key: value for key, value in first.items() if not isinstance(value, str)}
        checker.check(f"all {total} posters produced", not failed, "; ".join(f"{n}/{s}: {v}" for (n, s), v in failed.items()))
        checker.check("posters are 1000 x 1500", all(_size(path) == (1000, 1500) for path in first.values() if isinstance(path, str)))
        checker.check("unknown person is reported missing", bool(missing_error) and "No image for" in missing_error, missing_error)
        checker.check("original photo URL resolves", original_status == 200, f"{original} -> {original_status}")
        posters.finish()

        posters, second, _, _, _ = run("second run", requests, github, cache, work_dir, params, args.names, args.styles)
        checker.check("every poster reused from the cache", posters.reused == total and posters.rendered == 0)
        checker.check("same files as the first run", second == first)
        posters.finish()

        limit_dir = os.path.join(work_dir, "render-limit")
        os.makedirs(limit_dir, exist_ok=True)
        limit_cache = Cache(os.path.join(limit_dir, "config.yml"), 60)
        try:
            posters, _, _, _, _ = run("render_limit: 3", requests, github, limit_cache, limit_dir, {**params, "render_limit": 3}, args.names, args.styles)
            checker.check("render_limit stops at 3", posters.rendered == min(3, total) and posters.skipped == max(total - 3, 0))
            posters.finish()
        finally:
            limit_cache.close()

        posters, uncached, _, _, _ = run("cache: false", requests, github, None, work_dir, params, args.names, args.styles)
        temp_dir = posters.cache_dir
        checker.check("posters produced without a cache", all(isinstance(path, str) for path in uncached.values()))
        posters.finish()
        checker.check("temporary folder removed", not os.path.exists(temp_dir))
    finally:
        cache.close()
        shutil.rmtree(LOG_DIR, ignore_errors=True)
        if not args.cache_dir and not args.keep:
            shutil.rmtree(work_dir, ignore_errors=True)
        elif not args.cache_dir:
            print(f"\nPosters kept in {os.path.join(work_dir, 'cache', 'people_posters')}")

    print(f"\n{len(checker.failures)} failed" if checker.failures else "\nAll checks passed")
    return 1 if checker.failures else 0


def _size(path):
    with Image.open(path) as image:
        return image.size


if __name__ == "__main__":
    sys.exit(main())
