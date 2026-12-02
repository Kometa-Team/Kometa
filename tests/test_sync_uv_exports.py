"""Tests for .github/scripts/sync_uv_exports.py, which repairs Dependabot uv PRs."""

from __future__ import annotations

import importlib.util
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parents[1] / ".github" / "scripts" / "sync_uv_exports.py"
spec = importlib.util.spec_from_file_location("sync_uv_exports", SCRIPT)
sync = importlib.util.module_from_spec(spec)
spec.loader.exec_module(sync)

LOCK = """
version = 1

[[package]]
name = "certifi"
version = "2026.10.23"

[[package]]
name = "zensical-ui"
version = "0.0.43"

[[package]]
name = "kometa"
source = { virtual = "." }
"""


def test_added_pins_reads_only_added_lines():
    diff = "\n".join(
        [
            "--- a/requirements.txt",
            "+++ b/requirements.txt",
            "-certifi==2026.10.23",
            "+certifi==2026.11.20",
            "+colorama==0.4.6 ; sys_platform == 'win32'",
            "+Zensical_UI==0.0.43 \\",
            "     # via apprise",
            " pyyaml==6.0.4",
        ]
    )
    assert sync.added_pins(diff) == {"certifi": "2026.11.20", "colorama": "0.4.6", "zensical-ui": "0.0.43"}


def test_locked_versions_skips_packages_without_a_version():
    assert sync.locked_versions(LOCK) == {"certifi": {"2026.10.23"}, "zensical-ui": {"0.0.43"}}


@pytest.mark.parametrize(
    ("pins", "expected"),
    [
        # #3948: the export was bumped, uv.lock wasn't.
        ({"certifi": "2026.11.20"}, ["certifi==2026.11.20"]),
        # Already in uv.lock: nothing to do.
        ({"zensical-ui": "0.0.43"}, []),
        # Not in uv.lock at all (for example the project itself): left to uv.
        ({"unknown": "1.0"}, []),
    ],
)
def test_lock_upgrades(pins, expected):
    assert sync.lock_upgrades(pins, sync.locked_versions(LOCK)) == expected


def test_export_commands_match_ci():
    ci = (Path(__file__).resolve().parents[1] / ".github" / "workflows" / "ci.yml").read_text(encoding="utf-8")
    for path, args in sync.EXPORTS.items():
        assert f"uv export --format requirements-txt {' '.join(args)} -o {path}" in ci
