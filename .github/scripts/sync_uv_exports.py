"""Bring uv.lock and its requirement exports back in line on a Dependabot PR.

Dependabot's uv updater doesn't always change every generated file. For an indirect
dependency it may bump only an exported requirements file and leave uv.lock behind
(certifi, #3948), or update uv.lock and leave an export behind (zensical-ui, #3949).
CI then rejects the PR because the files disagree.

Usage: sync_uv_exports.py <repo dir> <base sha>

1. Any pin the PR added to an export that uv.lock doesn't have is applied to uv.lock
   with `uv lock --upgrade-package name==version`. Only pins the PR added are used,
   so an export that was left behind never downgrades the lock.
2. Every export is regenerated from uv.lock with the same commands CI checks.

The caller commits whatever changed.
"""

import re
import subprocess
import sys
import tomllib
from pathlib import Path

# The same commands as the validate job in .github/workflows/ci.yml.
EXPORTS = {
    "docker/uv-bootstrap.txt": ["--only-group", "bootstrap", "--no-emit-project"],
    "requirements.txt": ["--no-hashes", "--no-dev", "--no-emit-project"],
    "docs/requirements.txt": ["--no-hashes", "--only-group", "docs"],
}

ADDED_PIN = re.compile(r"^\+([A-Za-z0-9][A-Za-z0-9._-]*)==([^\s;\\]+)")


def normalize(name):
    return re.sub(r"[-_.]+", "-", name).lower()


def added_pins(diff_text):
    """Returns ``{normalized name: version}`` for every ``name==version`` line a diff adds."""
    pins = {}
    for line in diff_text.splitlines():
        match = ADDED_PIN.match(line)
        if match:
            pins[normalize(match.group(1))] = match.group(2)
    return pins


def locked_versions(lock_text):
    """Returns ``{normalized name: {versions}}`` from the text of a uv.lock file."""
    versions = {}
    for package in tomllib.loads(lock_text).get("package", []):
        if "version" in package:
            versions.setdefault(normalize(package["name"]), set()).add(package["version"])
    return versions


def lock_upgrades(pins, locked):
    """Returns the ``name==version`` upgrades for pins uv.lock doesn't have, for packages that are in uv.lock."""
    return sorted(f"{name}=={version}" for name, version in pins.items() if name in locked and version not in locked[name])


def run(repo, *args):
    print("+", " ".join(args), flush=True)
    return subprocess.run(args, cwd=repo, check=True, text=True, capture_output=True).stdout


def main(repo, base):
    pins = {}
    for path in EXPORTS:
        pins.update(added_pins(run(repo, "git", "diff", f"{base}...HEAD", "--", path)))
    upgrades = lock_upgrades(pins, locked_versions((Path(repo) / "uv.lock").read_text(encoding="utf-8")))
    if upgrades:
        upgrade_args = [arg for upgrade in upgrades for arg in ("--upgrade-package", upgrade)]
        run(repo, "uv", "lock", *upgrade_args)
    for path, args in EXPORTS.items():
        run(repo, "uv", "export", "--format", "requirements-txt", *args, "-o", path)
    print(f"Applied to uv.lock: {', '.join(upgrades) or 'nothing'}")


if __name__ == "__main__":
    if len(sys.argv) != 3:
        sys.exit(__doc__)
    main(sys.argv[1], sys.argv[2])
