"""Unit, repository contract, and isolated git-remote tests for scripts/changelog.py."""

from __future__ import annotations

import base64
import os
import re
import subprocess
import sys
from pathlib import Path, PurePosixPath

import pytest
from ruamel.yaml import YAML

from modules import integrity
from scripts import changelog

REPO_ROOT = Path(__file__).resolve().parents[1]
SCRIPT_PATH = REPO_ROOT / "scripts" / "changelog.py"

BASE_CHANGELOG = """\
# Changelog

All notable changes to this project will be documented in this file.

## [Unreleased]

### Added

- Existing added item.

### Fixed

- Existing fix 1.

- Existing fix 2.

## [v2.5.5] - 2026-11-11

### Fixed

- Previous release fix.

[unreleased]: https://github.com/Kometa-Team/Kometa/compare/v2.5.5...HEAD
[v2.5.5]: https://github.com/Kometa-Team/Kometa/compare/v2.5.4...v2.5.5
"""


def _write_utf8(path: Path, content: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(content.encode("utf-8"))
    return path


def _make_symlink_or_skip(link: Path, target: Path) -> None:
    try:
        link.symlink_to(target)
    except OSError:
        pytest.skip("symlinks unavailable")


# ---------------------------------------------------------------------------
# validate
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "filename,content,expected",
    [
        (
            "single.md",
            "### Fixed\n\n- Fix timeout handling. (#1234)\n",
            {"Fixed": ["- Fix timeout handling. (#1234)"]},
        ),
        (
            "multi.md",
            "### Added\n\n- Add new option.\n\n### Docs\n\n- Document the new option.\n",
            {"Added": ["- Add new option."], "Docs": ["- Document the new option."]},
        ),
        (
            "star_and_continuation.md",
            "### Changed\n\n* Update behavior.\n  *Note:* indented emphasis stays intact.\n  - Nested detail.\n",
            {"Changed": ["- Update behavior.\n  *Note:* indented emphasis stays intact.\n  - Nested detail."]},
        ),
        (
            "crlf.md",
            "### Security\r\n\r\n- Harden URL check.\r\n  More detail.\r\n",
            {"Security": ["- Harden URL check.\n  More detail."]},
        ),
        (
            "all_sections.md",
            "\n\n".join(f"### {section}\n\n- Entry for {section}." for section in changelog.SECTIONS) + "\n",
            {section: [f"- Entry for {section}."] for section in changelog.SECTIONS},
        ),
    ],
)
def test_validate_accepts_valid_fragments(tmp_path: Path, filename: str, content: str, expected: dict[str, list[str]]) -> None:
    frag_dir = tmp_path / "changelog.d"
    frag = _write_utf8(frag_dir / filename, content)
    sections, errors = changelog.parse_fragment(frag)
    assert errors == []
    assert sections == expected
    assert changelog.main(["validate", "--fragments-dir", str(frag_dir)]) == 0


@pytest.mark.parametrize(
    "content,expected_substring",
    [
        ("", "empty"),
        ("   \n\t\n", "empty"),
        ("### Bugfixes\n\n- Not an allowed section.\n", "unknown section heading"),
        ("### added\n\n- Wrong casing.\n", "unknown section heading"),
        ("## Added\n\n- Wrong heading level.\n", "invalid heading"),
        ("#### Added\n\n- Wrong heading level.\n", "invalid heading"),
        ("# Added\n\n- Wrong heading level.\n", "invalid heading"),
        ("###\n\n- Missing heading name.\n", "invalid heading"),
        ("### Added\n\n- First.\n\n### Added\n\n- Duplicate.\n", "duplicate section heading"),
        ("### Added\n", "no bullet entries"),
        ("### Added\n\n### Fixed\n\n- Real item.\n", "no bullet entries"),
        ("### Fixed\n\n- \n", "empty bullet"),
        ("### Fixed\n\n*   \n", "empty bullet"),
        ("### Fixed\n\n-\n", "empty bullet"),
        ("### Fixed\n\n*\n", "empty bullet"),
        ("### Fixed\n\n-Missing space.\n", "missing space"),
        ("### Fixed\n\n*Missing space.\n", "missing space"),
        ("### Fixed\n\n  indented before bullet\n", "indented line before any bullet"),
        ("- Bullet before heading.\n", "before first"),
        ("Loose text before heading.\n\n### Fixed\n\n- Item.\n", "before first"),
        ("### Fixed\n\n- Item.\nStray unindented prose.\n", "expected a '- ' bullet"),
        ("### Fixed\n\n- Item.\n\n[ref]: https://example.com\n", "expected a '- ' bullet"),
    ],
)
def test_validate_rejects_invalid_fragments(tmp_path: Path, capsys: pytest.CaptureFixture[str], content: str, expected_substring: str) -> None:
    frag_dir = tmp_path / "changelog.d"
    _write_utf8(frag_dir / "bad.md", content)
    rc = changelog.main(["validate", "--fragments-dir", str(frag_dir)])
    assert rc == 1
    assert expected_substring in capsys.readouterr().err


def test_validate_and_fold_accept_utf8_bom(tmp_path: Path) -> None:
    cl = _write_utf8(tmp_path / "CHANGELOG.md", BASE_CHANGELOG)
    frag_dir = tmp_path / "changelog.d"
    frag_dir.mkdir()
    bom_frag = frag_dir / "bom.md"
    bom_frag.write_bytes(b"\xef\xbb\xbf### Fixed\n\n- Handle UTF-8 BOM.\n")

    assert changelog.main(["validate", "--fragments-dir", str(frag_dir)]) == 0
    assert changelog.main(["fold", "--changelog", str(cl), "--fragments-dir", str(frag_dir)]) == 0
    folded = cl.read_text(encoding="utf-8")
    assert "\ufeff" not in folded
    assert "- Handle UTF-8 BOM." in folded
    assert not bom_frag.exists()


def test_validate_rejects_invalid_utf8(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    frag_dir = tmp_path / "changelog.d"
    frag_dir.mkdir()
    (frag_dir / "binary.md").write_bytes(b"### Fixed\n\n- \xff\xfe\n")
    rc = changelog.main(["validate", "--fragments-dir", str(frag_dir)])
    assert rc == 1
    assert "invalid UTF-8" in capsys.readouterr().err


@pytest.mark.parametrize("readme_name", ["README.md", "readme.md", "ReadMe.md"])
def test_validate_ignores_regular_readme_case_insensitively(tmp_path: Path, readme_name: str) -> None:
    frag_dir = tmp_path / "changelog.d"
    _write_utf8(frag_dir / readme_name, "# Not a fragment\n\nPlain docs prose.\n")
    assert changelog.main(["validate", "--fragments-dir", str(frag_dir)]) == 0


def test_validate_rejects_non_markdown_and_subdirectories(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    frag_dir = tmp_path / "changelog.d"
    _write_utf8(frag_dir / "notes.txt", "### Fixed\n\n- Wrong extension.\n")
    (frag_dir / "nested").mkdir()
    rc = changelog.main(["validate", "--fragments-dir", str(frag_dir)])
    assert rc == 1
    err = capsys.readouterr().err
    assert "non-markdown" in err
    assert "subdirectories" in err


def test_validate_rejects_directory_named_readme(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    frag_dir = tmp_path / "changelog.d"
    (frag_dir / "README.md").mkdir(parents=True)
    rc = changelog.main(["validate", "--fragments-dir", str(frag_dir)])
    assert rc == 1
    assert "subdirectories" in capsys.readouterr().err


def test_validate_rejects_symlinks_including_readme_symlink(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    frag_dir = tmp_path / "changelog.d"
    frag_dir.mkdir()
    target = _write_utf8(tmp_path / "outside.md", "### Fixed\n\n- Outside target.\n")
    _make_symlink_or_skip(frag_dir / "linked.md", target)
    _make_symlink_or_skip(frag_dir / "README.md", target)

    rc = changelog.main(["validate", "--fragments-dir", str(frag_dir)])
    assert rc == 1
    err = capsys.readouterr().err
    assert "linked.md" in err
    assert "README.md" in err
    assert "symlinks" in err


def test_validate_explicit_files_skips_regular_readme_and_checks_fragments(tmp_path: Path) -> None:
    frag_dir = tmp_path / "changelog.d"
    readme = _write_utf8(frag_dir / "README.md", "# Docs\n")
    good = _write_utf8(frag_dir / "good.md", "### Added\n\n- Good item.\n")
    assert changelog.main(["validate", str(readme), str(good)]) == 0


# ---------------------------------------------------------------------------
# fold
# ---------------------------------------------------------------------------


def test_fold_appends_inserts_canonical_order_and_deletes_fragments(tmp_path: Path) -> None:
    cl = _write_utf8(tmp_path / "CHANGELOG.md", BASE_CHANGELOG)
    frag_dir = tmp_path / "changelog.d"
    _write_utf8(frag_dir / "README.md", "# Keep me\n")
    _write_utf8(
        frag_dir / "01-alpha.md",
        "### Changed\r\n\r\n* Normalize star bullet.\r\n  *Note:* keep indented star.\r\n\r\n### Fixed\r\n\r\n- Alpha fix.\r\n",
    )
    _write_utf8(
        frag_dir / "02-beta.md",
        "### Fixed\n\n- Beta fix.\n\n### Docs\n\n- Document feature.\n",
    )

    rc = changelog.main(["fold", "--changelog", str(cl), "--fragments-dir", str(frag_dir)])
    assert rc == 0

    raw_bytes = cl.read_bytes()
    assert b"\r\n" not in raw_bytes
    text = raw_bytes.decode("utf-8")

    expected = """\
# Changelog

All notable changes to this project will be documented in this file.

## [Unreleased]

### Added

- Existing added item.

### Changed

- Normalize star bullet.
  *Note:* keep indented star.

### Fixed

- Existing fix 1.

- Existing fix 2.
- Alpha fix.
- Beta fix.

### Docs

- Document feature.

## [v2.5.5] - 2026-11-11

### Fixed

- Previous release fix.

[unreleased]: https://github.com/Kometa-Team/Kometa/compare/v2.5.5...HEAD
[v2.5.5]: https://github.com/Kometa-Team/Kometa/compare/v2.5.4...v2.5.5
"""
    assert text == expected
    assert (frag_dir / "README.md").exists()
    assert not (frag_dir / "01-alpha.md").exists()
    assert not (frag_dir / "02-beta.md").exists()


def test_fold_handles_out_of_order_existing_sections(tmp_path: Path) -> None:
    out_of_order = """\
# Changelog

## [Unreleased]

### Removed

- Old removal.

### Fixed

- Old fix.

### Changed

- Old change.

## [v2.5.5] - 2026-11-11
"""
    cl = _write_utf8(tmp_path / "CHANGELOG.md", out_of_order)
    frag_dir = tmp_path / "changelog.d"
    _write_utf8(
        frag_dir / "entry.md",
        "### Added\n\n- New add.\n\n### Deprecated\n\n- New deprecation.\n\n### Security\n\n- New security fix.\n",
    )

    assert changelog.main(["fold", "--changelog", str(cl), "--fragments-dir", str(frag_dir)]) == 0
    headings = [line for line in cl.read_text(encoding="utf-8").splitlines() if line.startswith("### ")]
    assert headings == ["### Added", "### Deprecated", "### Removed", "### Fixed", "### Changed", "### Security"]


def test_fold_handles_unreleased_bounded_by_reference_links(tmp_path: Path) -> None:
    links_only = """\
# Changelog

## [Unreleased]

[unreleased]: https://github.com/Kometa-Team/Kometa/compare/v1.0.0...HEAD
"""
    cl = _write_utf8(tmp_path / "CHANGELOG.md", links_only)
    frag_dir = tmp_path / "changelog.d"
    _write_utf8(frag_dir / "first.md", "### Added\n\n- First unreleased item.\n")

    assert changelog.main(["fold", "--changelog", str(cl), "--fragments-dir", str(frag_dir)]) == 0
    assert cl.read_text(encoding="utf-8") == "# Changelog\n\n## [Unreleased]\n\n### Added\n\n- First unreleased item.\n\n[unreleased]: https://github.com/Kometa-Team/Kometa/compare/v1.0.0...HEAD\n"


def test_fold_dry_run_and_zero_fragments_noop(tmp_path: Path) -> None:
    cl = _write_utf8(tmp_path / "CHANGELOG.md", BASE_CHANGELOG)
    frag_dir = tmp_path / "changelog.d"
    _write_utf8(frag_dir / "README.md", "# Docs\n")

    assert changelog.main(["fold", "--changelog", str(cl), "--fragments-dir", str(frag_dir)]) == 0
    assert cl.read_text(encoding="utf-8") == BASE_CHANGELOG

    frag = _write_utf8(frag_dir / "a.md", "### Added\n\n- Dry run item.\n")
    assert changelog.main(["fold", "--dry-run", "--changelog", str(cl), "--fragments-dir", str(frag_dir)]) == 0
    assert cl.read_text(encoding="utf-8") == BASE_CHANGELOG
    assert frag.exists()


def test_fold_fails_closed_on_mixed_valid_and_invalid_fragments(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    cl = _write_utf8(tmp_path / "CHANGELOG.md", BASE_CHANGELOG)
    frag_dir = tmp_path / "changelog.d"
    good = _write_utf8(frag_dir / "01-good.md", "### Added\n\n- Good item.\n")
    bad = _write_utf8(frag_dir / "02-bad.md", "### Unknown\n\n- Bad item.\n")

    rc = changelog.main(["fold", "--changelog", str(cl), "--fragments-dir", str(frag_dir)])
    assert rc == 1
    assert "unknown section heading" in capsys.readouterr().err
    assert cl.read_text(encoding="utf-8") == BASE_CHANGELOG
    assert good.exists()
    assert bad.exists()


def test_fold_and_release_against_copy_of_repo_changelog(tmp_path: Path) -> None:
    real_changelog = (REPO_ROOT / "CHANGELOG.md").read_text(encoding="utf-8")
    cl = _write_utf8(tmp_path / "CHANGELOG.md", real_changelog)
    frag_dir = tmp_path / "changelog.d"
    _write_utf8(frag_dir / "sample.md", "### Added\n\n- Support UTF-8 check: 1000 × 1500 — café → done.\n")

    assert changelog.main(["fold", "--changelog", str(cl), "--fragments-dir", str(frag_dir)]) == 0
    folded = cl.read_text(encoding="utf-8")
    assert "- Support UTF-8 check: 1000 × 1500 — café → done." in folded
    assert not (frag_dir / "sample.md").exists()

    assert changelog.main(["release", "9.9.9", "--date", "2026-12-29", "--changelog", str(cl), "--fragments-dir", str(frag_dir)]) == 0
    released = cl.read_text(encoding="utf-8")
    assert "## [Unreleased]\n\n## [v9.9.9] - 2026-12-29\n" in released
    assert "[unreleased]: https://github.com/Kometa-Team/Kometa/compare/v9.9.9...HEAD" in released
    assert re.search(r"^\[v9\.9\.9\]: https://github\.com/Kometa-Team/Kometa/compare/\S+\.\.\.v9\.9\.9$", released, re.MULTILINE)


# ---------------------------------------------------------------------------
# release
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("version_arg", ["2.6.0", "v2.6.0"])
def test_release_folds_stray_fragments_stamps_heading_and_updates_links(tmp_path: Path, version_arg: str) -> None:
    cl = _write_utf8(tmp_path / "CHANGELOG.md", BASE_CHANGELOG)
    frag_dir = tmp_path / "changelog.d"
    _write_utf8(frag_dir / "README.md", "# Docs\n")
    stray = _write_utf8(frag_dir / "stray.md", "### Performance\n\n- Faster startup.\n")

    rc = changelog.main(["release", version_arg, "--date", "2026-12-29", "--changelog", str(cl), "--fragments-dir", str(frag_dir)])
    assert rc == 0
    assert not stray.exists()
    assert (frag_dir / "README.md").exists()

    expected = """\
# Changelog

All notable changes to this project will be documented in this file.

## [Unreleased]

## [v2.6.0] - 2026-12-29

### Added

- Existing added item.

### Fixed

- Existing fix 1.

- Existing fix 2.

### Performance

- Faster startup.

## [v2.5.5] - 2026-11-11

### Fixed

- Previous release fix.

[unreleased]: https://github.com/Kometa-Team/Kometa/compare/v2.6.0...HEAD
[v2.6.0]: https://github.com/Kometa-Team/Kometa/compare/v2.5.5...v2.6.0
[v2.5.5]: https://github.com/Kometa-Team/Kometa/compare/v2.5.4...v2.5.5
"""
    assert cl.read_text(encoding="utf-8") == expected


@pytest.mark.parametrize("bad_version", ["bad", "2.6", "2.6.0-build1", "02.6.0", "v2.06.0", "2.6.0.1", ""])
def test_release_rejects_invalid_semver(tmp_path: Path, capsys: pytest.CaptureFixture[str], bad_version: str) -> None:
    cl = _write_utf8(tmp_path / "CHANGELOG.md", BASE_CHANGELOG)
    rc = changelog.main(["release", bad_version, "--changelog", str(cl), "--fragments-dir", str(tmp_path / "changelog.d")])
    assert rc == 1
    assert "Invalid version" in capsys.readouterr().err
    assert cl.read_text(encoding="utf-8") == BASE_CHANGELOG


@pytest.mark.parametrize("bad_date", ["2026-02-30", "2026-04-31", "2026-2-5", "not-a-date"])
def test_release_rejects_invalid_date(tmp_path: Path, capsys: pytest.CaptureFixture[str], bad_date: str) -> None:
    cl = _write_utf8(tmp_path / "CHANGELOG.md", BASE_CHANGELOG)
    rc = changelog.main(["release", "2.6.0", "--date", bad_date, "--changelog", str(cl), "--fragments-dir", str(tmp_path / "changelog.d")])
    assert rc == 1
    assert "Invalid" in capsys.readouterr().err
    assert cl.read_text(encoding="utf-8") == BASE_CHANGELOG


def test_release_is_idempotent_after_manual_prep(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    manual = """\
# Changelog

## [Unreleased]

## [v2.6.0] - 2026-12-28

### Added

- Manually prepped note.

[unreleased]: https://github.com/Kometa-Team/Kometa/compare/v2.6.0...HEAD
[v2.6.0]: https://github.com/Kometa-Team/Kometa/compare/v2.5.5...v2.6.0
"""
    cl = _write_utf8(tmp_path / "CHANGELOG.md", manual)
    frag_dir = tmp_path / "changelog.d"
    _write_utf8(frag_dir / "README.md", "# Docs\n")

    rc = changelog.main(["release", "2.6.0", "--date", "2026-12-29", "--changelog", str(cl), "--fragments-dir", str(frag_dir)])
    assert rc == 0
    assert "already contains v2.6.0" in capsys.readouterr().out
    assert cl.read_text(encoding="utf-8") == manual


def test_release_refuses_when_version_exists_and_unreleased_non_empty(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    conflict = """\
# Changelog

## [Unreleased]

### Fixed

- Leftover unreleased item.

## [v2.6.0] - 2026-12-28

[unreleased]: https://github.com/Kometa-Team/Kometa/compare/v2.6.0...HEAD
"""
    cl = _write_utf8(tmp_path / "CHANGELOG.md", conflict)
    frag_dir = tmp_path / "changelog.d"
    _write_utf8(frag_dir / "README.md", "# Docs\n")

    rc = changelog.main(["release", "2.6.0", "--changelog", str(cl), "--fragments-dir", str(frag_dir)])
    assert rc == 1
    assert "already contains v2.6.0" in capsys.readouterr().err
    assert cl.read_text(encoding="utf-8") == conflict


@pytest.mark.parametrize("stray_kind", ["fragment", "non_md", "subdir", "symlink_readme"])
def test_release_refuses_when_version_exists_and_fragments_dir_non_empty(tmp_path: Path, capsys: pytest.CaptureFixture[str], stray_kind: str) -> None:
    manual = """\
# Changelog

## [Unreleased]

## [v2.6.0] - 2026-12-28

[unreleased]: https://github.com/Kometa-Team/Kometa/compare/v2.6.0...HEAD
"""
    cl = _write_utf8(tmp_path / "CHANGELOG.md", manual)
    frag_dir = tmp_path / "changelog.d"
    frag_dir.mkdir()
    created: Path
    if stray_kind == "fragment":
        created = _write_utf8(frag_dir / "late.md", "### Fixed\n\n- Late entry.\n")
    elif stray_kind == "non_md":
        created = _write_utf8(frag_dir / "notes.txt", "stray")
    elif stray_kind == "subdir":
        created = frag_dir / "nested"
        created.mkdir()
    else:
        target = _write_utf8(tmp_path / "real-readme.md", "# Docs\n")
        created = frag_dir / "README.md"
        _make_symlink_or_skip(created, target)

    rc = changelog.main(["release", "2.6.0", "--changelog", str(cl), "--fragments-dir", str(frag_dir)])
    assert rc == 1
    assert "already contains v2.6.0" in capsys.readouterr().err
    assert cl.read_text(encoding="utf-8") == manual
    assert created.exists() or created.is_symlink()


def test_release_fails_when_unreleased_is_empty_and_version_missing(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    empty_unreleased = """\
# Changelog

## [Unreleased]

## [v2.6.0] - 2026-12-28

### Fixed

- Manually prepped release for a different version.

[unreleased]: https://github.com/Kometa-Team/Kometa/compare/v2.6.0...HEAD
[v2.6.0]: https://github.com/Kometa-Team/Kometa/compare/v2.5.5...v2.6.0
"""
    cl = _write_utf8(tmp_path / "CHANGELOG.md", empty_unreleased)
    frag_dir = tmp_path / "changelog.d"
    _write_utf8(frag_dir / "README.md", "# Docs\n")

    rc = changelog.main(["release", "2.5.6", "--date", "2026-12-29", "--changelog", str(cl), "--fragments-dir", str(frag_dir)])
    assert rc == 1
    err = capsys.readouterr().err
    assert "refusing to stamp an empty release section" in err
    assert cl.read_text(encoding="utf-8") == empty_unreleased


def test_release_succeeds_when_unreleased_empty_but_stray_fragment_exists(tmp_path: Path) -> None:
    empty_unreleased = """\
# Changelog

## [Unreleased]

## [v2.5.5] - 2026-11-11

### Fixed

- Prior fix.

[unreleased]: https://github.com/Kometa-Team/Kometa/compare/v2.5.5...HEAD
[v2.5.5]: https://github.com/Kometa-Team/Kometa/compare/v2.5.4...v2.5.5
"""
    cl = _write_utf8(tmp_path / "CHANGELOG.md", empty_unreleased)
    frag_dir = tmp_path / "changelog.d"
    _write_utf8(frag_dir / "README.md", "# Docs\n")
    stray = _write_utf8(frag_dir / "docs-update.md", "### Docs\n\n- Document new setting.\n")

    rc = changelog.main(["release", "2.5.6", "--date", "2026-12-29", "--changelog", str(cl), "--fragments-dir", str(frag_dir)])
    assert rc == 0
    assert not stray.exists()
    text = cl.read_text(encoding="utf-8")
    assert "## [Unreleased]\n\n## [v2.5.6] - 2026-12-29\n\n### Docs\n\n- Document new setting.\n\n## [v2.5.5] - 2026-11-11\n" in text
    assert "[unreleased]: https://github.com/Kometa-Team/Kometa/compare/v2.5.6...HEAD" in text
    assert "[v2.5.6]: https://github.com/Kometa-Team/Kometa/compare/v2.5.5...v2.5.6" in text


def test_release_fails_cleanly_without_compare_link(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    no_links = "# Changelog\n\n## [Unreleased]\n\n### Fixed\n\n- A fix.\n"
    cl = _write_utf8(tmp_path / "CHANGELOG.md", no_links)
    rc = changelog.main(["release", "2.6.0", "--date", "2026-12-29", "--changelog", str(cl), "--fragments-dir", str(tmp_path / "changelog.d")])
    assert rc == 1
    assert "compare link" in capsys.readouterr().err
    assert cl.read_text(encoding="utf-8") == no_links


# ---------------------------------------------------------------------------
# Repository contract tests
# ---------------------------------------------------------------------------


def _load_yaml(path: Path) -> dict:
    yaml = YAML(typ="safe")
    return yaml.load(path.read_text(encoding="utf-8"))


def test_ci_workflow_validates_changelog_fragments() -> None:
    ci = _load_yaml(REPO_ROOT / ".github" / "workflows" / "ci.yml")
    steps = ci["jobs"]["validate"]["steps"]
    runs = [step.get("run", "") for step in steps]
    assert any("python scripts/changelog.py validate" in cmd for cmd in runs)


def test_increment_build_workflow_folds_changelog_into_bump_commit() -> None:
    assert not (REPO_ROOT / ".github" / "workflows" / "fold-changelog.yml").exists()

    wf = _load_yaml(REPO_ROOT / ".github" / "workflows" / "increment-build.yml")
    steps = wf["jobs"]["increment-build"]["steps"]
    bump_step = next(step for step in steps if step.get("id") == "update-version")
    script = bump_step["run"]

    fold_pos = script.index('python scripts/changelog.py fold || echo "::warning::changelog fragments not folded"')
    stage_cl_pos = script.index("git add CHANGELOG.md")
    stage_dir_pos = script.index("git add -A -- changelog.d")
    commit_pos = script.index('git commit -m "${new_msg}"')
    push_pos = script.index('bash .github/scripts/push-bump.sh "${checkout_sha}"')
    assert fold_pos < stage_cl_pos < stage_dir_pos < commit_pos < push_pos


def test_release_master_workflow_runs_changelog_release() -> None:
    wf = _load_yaml(REPO_ROOT / ".github" / "workflows" / "release-master.yml")
    steps = wf["jobs"]["release-master"]["steps"]
    assert any("actions/setup-python@" in step.get("uses", "") for step in steps)

    release_step = next(step for step in steps if step.get("id") == "release")
    script = release_step["run"]
    assert 'python scripts/changelog.py release "${NEW_VERSION}"' in script
    assert "git add -A VERSION CHANGELOG.md changelog.d" in script


def test_spellcheck_dockerignore_and_gitattributes_integrity_contract() -> None:
    spellcheck = _load_yaml(REPO_ROOT / ".github" / ".spellcheck.yml")
    sources = spellcheck["matrix"][0]["sources"]
    assert "changelog.d/README.md" in sources
    assert any("!changelog.d/**" in entry for entry in sources)

    dockerignore_lines = {line.strip() for line in (REPO_ROOT / ".dockerignore").read_text(encoding="utf-8").splitlines() if line.strip() and not line.lstrip().startswith("#")}
    assert "changelog.d" in dockerignore_lines

    gitattributes_bytes = (REPO_ROOT / ".gitattributes").read_bytes()
    entries = [{"path": ".gitattributes", "sha": integrity._git_hash("blob", gitattributes_bytes)}]
    attributes = {".gitattributes": base64.b64encode(gitattributes_bytes).decode("ascii")}
    rules = integrity._export_rules(entries, attributes)
    assert integrity._export_ignored(PurePosixPath("changelog.d/README.md"), rules) is True
    assert integrity._export_ignored(PurePosixPath("changelog.d/sample.md"), rules) is True
    assert integrity._export_ignored(PurePosixPath("CHANGELOG.md"), rules) is False


# ---------------------------------------------------------------------------
# Isolated local git-remote smoke test (no bash dependency, Windows-safe env)
# ---------------------------------------------------------------------------


def _git(cwd: Path, *args: str, env: dict[str, str], check: bool = True) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [
            "git",
            "-c",
            "commit.gpgsign=false",
            "-c",
            "core.autocrlf=false",
            "-c",
            "user.name=Test",
            "-c",
            "user.email=test@example.com",
            *args,
        ],
        cwd=cwd,
        env=env,
        text=True,
        encoding="utf-8",
        capture_output=True,
        check=check,
    )


def test_local_git_remote_bump_fold_rebase_and_release_smoke(tmp_path: Path) -> None:
    empty_gitconfig = _write_utf8(tmp_path / "empty.gitconfig", "")
    env = {
        **os.environ,
        "GIT_CONFIG_GLOBAL": str(empty_gitconfig),
        "GIT_CONFIG_NOSYSTEM": "1",
    }

    remote = tmp_path / "remote.git"
    remote.mkdir()
    _git(remote, "init", "--bare", "--initial-branch=nightly", env=env)

    work_a = tmp_path / "work_a"
    _git(tmp_path, "clone", str(remote), str(work_a), env=env)
    _git(work_a, "checkout", "-B", "nightly", env=env)

    _write_utf8(work_a / "CHANGELOG.md", BASE_CHANGELOG)
    _write_utf8(work_a / "VERSION", "2.5.5-build1\n")
    _write_utf8(work_a / "changelog.d" / "README.md", "# Docs\n")
    _write_utf8(work_a / "changelog.d" / "fix-smoke.md", "### Fixed\n\n- Smoke test fix. (#9999)\n")
    _git(work_a, "add", "-A", env=env)
    _git(work_a, "commit", "-m", "Fix smoke issue (#9999)", env=env)
    _git(work_a, "push", "-u", "origin", "nightly", env=env)

    # Clone B simulates a non-image docs PR with its own fragment landing on nightly while increment-build runs.
    work_b = tmp_path / "work_b"
    _git(tmp_path, "clone", "--branch", "nightly", str(remote), str(work_b), env=env)
    _write_utf8(work_b / "docs" / "note.md", "# Docs note\n")
    _write_utf8(work_b / "changelog.d" / "docs-note.md", "### Docs\n\n- Document smoke note.\n")
    _git(work_b, "add", "-A", env=env)
    _git(work_b, "commit", "-m", "Add docs note", env=env)
    _git(work_b, "push", "origin", "HEAD:refs/heads/nightly", env=env)

    # Work A simulates increment-build: fold fragments into the VERSION bump commit, then rebase on non-image race.
    subprocess.run(
        [sys.executable, str(SCRIPT_PATH), "fold", "--changelog", str(work_a / "CHANGELOG.md"), "--fragments-dir", str(work_a / "changelog.d")],
        check=True,
        capture_output=True,
        text=True,
        encoding="utf-8",
    )
    _write_utf8(work_a / "VERSION", "2.5.5-build2\n")
    _git(work_a, "add", "VERSION", "CHANGELOG.md", env=env)
    _git(work_a, "add", "-A", "--", "changelog.d", env=env)
    _git(work_a, "commit", "-m", "[2] Fix smoke issue (#9999)", env=env)

    first_push = _git(work_a, "push", "origin", "nightly", env=env, check=False)
    assert first_push.returncode != 0
    _git(work_a, "fetch", "origin", "nightly", env=env)
    _git(work_a, "rebase", "origin/nightly", env=env)
    _git(work_a, "push", "origin", "nightly", env=env)

    assert not (work_a / "changelog.d" / "fix-smoke.md").exists()
    assert (work_a / "changelog.d" / "docs-note.md").exists()
    assert "- Smoke test fix. (#9999)" in (work_a / "CHANGELOG.md").read_text(encoding="utf-8")

    # release folds the remaining docs fragment and stamps v2.6.0.
    subprocess.run(
        [
            sys.executable,
            str(SCRIPT_PATH),
            "release",
            "2.6.0",
            "--date",
            "2026-12-29",
            "--changelog",
            str(work_a / "CHANGELOG.md"),
            "--fragments-dir",
            str(work_a / "changelog.d"),
        ],
        check=True,
        capture_output=True,
        text=True,
        encoding="utf-8",
    )
    released = (work_a / "CHANGELOG.md").read_text(encoding="utf-8")
    assert not (work_a / "changelog.d" / "docs-note.md").exists()
    assert "## [Unreleased]\n\n## [v2.6.0] - 2026-12-29\n" in released
    assert "- Document smoke note." in released
    assert "[unreleased]: https://github.com/Kometa-Team/Kometa/compare/v2.6.0...HEAD" in released
    assert "[v2.6.0]: https://github.com/Kometa-Team/Kometa/compare/v2.5.5...v2.6.0" in released

    # Re-running release for the same prepped version is idempotent; a mismatched empty release fails.
    idempotent = subprocess.run(
        [
            sys.executable,
            str(SCRIPT_PATH),
            "release",
            "2.6.0",
            "--date",
            "2026-12-29",
            "--changelog",
            str(work_a / "CHANGELOG.md"),
            "--fragments-dir",
            str(work_a / "changelog.d"),
        ],
        capture_output=True,
        text=True,
        encoding="utf-8",
    )
    assert idempotent.returncode == 0

    mismatched = subprocess.run(
        [
            sys.executable,
            str(SCRIPT_PATH),
            "release",
            "2.6.1",
            "--date",
            "2026-12-29",
            "--changelog",
            str(work_a / "CHANGELOG.md"),
            "--fragments-dir",
            str(work_a / "changelog.d"),
        ],
        capture_output=True,
        text=True,
        encoding="utf-8",
    )
    assert mismatched.returncode == 1
    assert (work_a / "CHANGELOG.md").read_text(encoding="utf-8") == released
