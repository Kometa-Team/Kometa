"""Validate, fold, and release changelog fragments under changelog.d/."""

from __future__ import annotations

import argparse
import os
import re
import sys
import tempfile
from datetime import datetime, timezone
from pathlib import Path
from typing import Sequence

ROOT = Path(__file__).resolve().parents[1]
DEFAULT_CHANGELOG = ROOT / "CHANGELOG.md"
DEFAULT_FRAGMENTS_DIR = ROOT / "changelog.d"

# Canonical section order matching .github/CONTRIBUTING.md.
SECTIONS: tuple[str, ...] = (
    "Added",
    "Changed",
    "Deprecated",
    "Removed",
    "Fixed",
    "Security",
    "Requirements",
    "Performance",
    "Docs",
    "Defaults",
)
SECTION_INDEX: dict[str, int] = {name: index for index, name in enumerate(SECTIONS)}

SEMVER_RE = re.compile(r"^v?(0|[1-9]\d*)\.(0|[1-9]\d*)\.(0|[1-9]\d*)$")
DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
UNRELEASED_RE = re.compile(r"^## \[Unreleased\]\s*$")
H2_RE = re.compile(r"^## ")
H3_RE = re.compile(r"^### (.+?)\s*$")
BULLET_RE = re.compile(r"^[-*](\s+)(.*)$")
LINK_DEF_RE = re.compile(r"^\[([^\]]+)\]:\s*(\S+)\s*$")
UNRELEASED_LINK_RE = re.compile(r"^(\[unreleased\]:\s*)(\S+/compare/)(\S+?)(\.\.\.HEAD)\s*$", re.IGNORECASE)


class ChangelogError(Exception):
    """Raised when CHANGELOG.md or changelog fragments cannot be processed safely."""


def _is_readme_file(entry: Path) -> bool:
    """Return True only for a regular, non-symlink README.md (case-insensitive)."""
    return entry.name.lower() == "readme.md" and not entry.is_symlink() and entry.is_file()


def _sorted_entries(directory: Path) -> list[Path]:
    return sorted(directory.iterdir(), key=lambda entry: (entry.name.casefold(), entry.name))


def has_non_readme_entries(fragments_dir: Path) -> list[Path]:
    """Return all entries in fragments_dir other than a regular non-symlink README.md."""
    if fragments_dir.is_symlink() or (fragments_dir.exists() and not fragments_dir.is_dir()):
        return [fragments_dir]
    if not fragments_dir.exists():
        return []
    return [entry for entry in _sorted_entries(fragments_dir) if not _is_readme_file(entry)]


def discover_fragments(fragments_dir: Path) -> tuple[list[Path], list[str]]:
    """Discover markdown fragments in fragments_dir and collect structural errors."""
    if fragments_dir.is_symlink():
        return [], [f"{fragments_dir}: fragments directory must not be a symlink"]
    if not fragments_dir.exists():
        return [], []
    if not fragments_dir.is_dir():
        return [], [f"{fragments_dir}: expected a directory"]

    fragments: list[Path] = []
    errors: list[str] = []
    for entry in _sorted_entries(fragments_dir):
        if _is_readme_file(entry):
            continue
        if entry.is_symlink():
            errors.append(f"{entry}: symlinks are not allowed in {fragments_dir.name}/")
            continue
        if entry.is_dir():
            errors.append(f"{entry}: subdirectories are not allowed in {fragments_dir.name}/")
            continue
        if entry.suffix.lower() != ".md":
            errors.append(f"{entry}: unexpected non-markdown file in {fragments_dir.name}/ (expected *.md)")
            continue
        if not entry.is_file():
            errors.append(f"{entry}: not a regular file")
            continue
        fragments.append(entry)
    return fragments, errors


def parse_fragment(path: Path) -> tuple[dict[str, list[str]], list[str]]:
    """Parse and strictly validate a single changelog fragment file."""
    if path.is_symlink():
        return {}, [f"{path}: symlinks are not allowed"]
    if path.is_dir():
        return {}, [f"{path}: expected a markdown file, got a directory"]
    if not path.exists():
        return {}, [f"{path}: file not found"]
    if path.suffix.lower() != ".md":
        return {}, [f"{path}: expected a .md file"]
    if not path.is_file():
        return {}, [f"{path}: not a regular file"]

    try:
        raw = path.read_bytes().decode("utf-8")
    except UnicodeDecodeError:
        return {}, [f"{path}: invalid UTF-8 encoding"]
    except OSError as exc:
        return {}, [f"{path}: could not read file: {exc}"]

    lines = raw.replace("\r\n", "\n").replace("\r", "\n").split("\n")
    sections: dict[str, list[str]] = {}
    seen_sections: set[str] = set()
    errors: list[str] = []
    current_section: str | None = None
    current_bullet: list[str] | None = None
    pending_blanks: list[str] = []
    valid_list = ", ".join(SECTIONS)

    def flush_bullet() -> None:
        nonlocal current_bullet, pending_blanks
        if current_bullet is not None and current_section:
            while current_bullet and not current_bullet[-1].strip():
                current_bullet.pop()
            sections[current_section].append("\n".join(current_bullet))
        current_bullet = None
        pending_blanks = []

    for lineno, line in enumerate(lines, start=1):
        stripped = line.strip()
        if not stripped:
            if current_bullet is not None:
                pending_blanks.append("")
            continue

        if line.startswith("#"):
            flush_bullet()
            match = H3_RE.match(line)
            if not match:
                errors.append(f"{path}:{lineno}: invalid heading {line.rstrip()!r}; expected '### <Section>' with one of: {valid_list}")
                current_section = ""
                continue
            section_name = match.group(1)
            if section_name not in SECTION_INDEX:
                errors.append(f"{path}:{lineno}: unknown section heading '### {section_name}' (expected one of: {valid_list})")
                current_section = ""
                continue
            if section_name in seen_sections:
                errors.append(f"{path}:{lineno}: duplicate section heading '### {section_name}'")
                current_section = ""
                continue
            seen_sections.add(section_name)
            sections[section_name] = []
            current_section = section_name
            continue

        if line[0] in (" ", "\t"):
            if current_section is None:
                errors.append(f"{path}:{lineno}: content before first '### <Section>' heading")
            elif current_bullet is None:
                errors.append(f"{path}:{lineno}: indented line before any bullet entry")
            else:
                current_bullet.extend(pending_blanks)
                pending_blanks = []
                current_bullet.append(line.rstrip())
            continue

        if line[0] in ("-", "*"):
            if current_section is None:
                errors.append(f"{path}:{lineno}: bullet before first '### <Section>' heading")
                continue
            match = BULLET_RE.match(line)
            if not match:
                flush_bullet()
                if stripped in ("-", "*"):
                    errors.append(f"{path}:{lineno}: empty bullet entry")
                else:
                    errors.append(f"{path}:{lineno}: bullet must start with '- ' (missing space after '{line[0]}')")
                continue
            body = match.group(2).rstrip()
            if not body:
                flush_bullet()
                errors.append(f"{path}:{lineno}: empty bullet entry")
                continue
            flush_bullet()
            current_bullet = [f"- {body}"]
            continue

        flush_bullet()
        if current_section is None:
            errors.append(f"{path}:{lineno}: content before first '### <Section>' heading")
        else:
            errors.append(f"{path}:{lineno}: expected a '- ' bullet entry or indented continuation, got {line.rstrip()!r}")

    flush_bullet()

    for section_name, bullets in sections.items():
        if not bullets:
            errors.append(f"{path}: section '### {section_name}' has no bullet entries")

    if not sections and not errors:
        errors.append(f"{path}: fragment is empty")

    return sections, errors


def _validate_paths(fragments_dir: Path, explicit_files: Sequence[Path]) -> tuple[list[tuple[Path, dict[str, list[str]]]], list[str]]:
    errors: list[str] = []
    if explicit_files:
        candidates: list[Path] = []
        for path in explicit_files:
            if _is_readme_file(path):
                continue
            candidates.append(path)
    else:
        candidates, discovery_errors = discover_fragments(fragments_dir)
        errors.extend(discovery_errors)

    parsed: list[tuple[Path, dict[str, list[str]]]] = []
    for path in candidates:
        sections, file_errors = parse_fragment(path)
        if file_errors:
            errors.extend(file_errors)
        else:
            parsed.append((path, sections))
    return parsed, errors


def _find_unreleased_bounds(lines: list[str]) -> tuple[int, int]:
    start: int | None = None
    for index, line in enumerate(lines):
        if UNRELEASED_RE.match(line):
            start = index
            break
    if start is None:
        raise ChangelogError("CHANGELOG.md is missing a '## [Unreleased]' heading")

    end = len(lines)
    for index in range(start + 1, len(lines)):
        if H2_RE.match(lines[index]) or LINK_DEF_RE.match(lines[index]):
            end = index
            break
    return start, end


def _parse_unreleased_sections(body: list[str]) -> tuple[list[str], list[tuple[str, list[str]]]]:
    preamble: list[str] = []
    sections: list[tuple[str, list[str]]] = []
    for line in body:
        match = H3_RE.match(line)
        if match:
            sections.append((match.group(1), []))
        elif sections:
            sections[-1][1].append(line)
        else:
            preamble.append(line)
    return preamble, sections


def _trim_blank_edges(lines: list[str]) -> list[str]:
    start = 0
    end = len(lines)
    while start < end and not lines[start].strip():
        start += 1
    while end > start and not lines[end - 1].strip():
        end -= 1
    return lines[start:end]


def _trim_trailing_blanks(lines: list[str]) -> list[str]:
    end = len(lines)
    while end > 0 and not lines[end - 1].strip():
        end -= 1
    return lines[:end]


def fold_text(changelog_text: str, fragment_sections: Sequence[dict[str, list[str]]]) -> str:
    """Fold parsed fragment sections into the ## [Unreleased] block of changelog_text."""
    additions: dict[str, list[str]] = {}
    for parsed in fragment_sections:
        for section_name, bullets in parsed.items():
            additions.setdefault(section_name, []).extend(bullets)

    if not additions:
        return changelog_text

    lines = changelog_text.replace("\r\n", "\n").replace("\r", "\n").splitlines()
    start, end = _find_unreleased_bounds(lines)
    preamble, existing_sections = _parse_unreleased_sections(lines[start + 1 : end])

    existing_by_name: dict[str, int] = {}
    for index, (section_name, _) in enumerate(existing_sections):
        existing_by_name.setdefault(section_name, index)

    for section_name in SECTIONS:
        bullets = additions.get(section_name)
        if not bullets:
            continue
        bullet_lines: list[str] = []
        for bullet in bullets:
            bullet_lines.extend(bullet.split("\n"))

        if section_name in existing_by_name:
            sec_index = existing_by_name[section_name]
            sec_name, sec_lines = existing_sections[sec_index]
            trimmed = _trim_trailing_blanks(sec_lines)
            if not trimmed:
                updated_lines = ["", *bullet_lines]
            else:
                updated_lines = [*trimmed, *bullet_lines]
            existing_sections[sec_index] = (sec_name, updated_lines)
        else:
            target_rank = SECTION_INDEX[section_name]
            insert_at = len(existing_sections)
            for idx, (existing_name, _) in enumerate(existing_sections):
                existing_rank = SECTION_INDEX.get(existing_name)
                if existing_rank is not None and existing_rank > target_rank:
                    insert_at = idx
                    break
            existing_sections.insert(insert_at, (section_name, ["", *bullet_lines]))
            existing_by_name = {}
            for idx, (name, _) in enumerate(existing_sections):
                existing_by_name.setdefault(name, idx)

    rebuilt: list[str] = []
    clean_preamble = _trim_blank_edges(preamble)
    if clean_preamble:
        rebuilt.append("")
        rebuilt.extend(clean_preamble)

    for sec_name, sec_lines in existing_sections:
        trimmed = _trim_trailing_blanks(sec_lines)
        rebuilt.append("")
        rebuilt.append(f"### {sec_name}")
        rebuilt.extend(trimmed)

    if end < len(lines):
        rebuilt.append("")

    result_lines = lines[: start + 1] + rebuilt + lines[end:]
    return "\n".join(result_lines) + "\n"


def normalize_version(version: str) -> str:
    """Validate strict SemVer (2.6.0 or v2.6.0) and return the v-prefixed tag."""
    if not SEMVER_RE.fullmatch(version):
        raise ChangelogError(f"Invalid version {version!r}; expected strict SemVer like '2.6.0' or 'v2.6.0'")
    return version if version.startswith("v") else f"v{version}"


def normalize_date(date_str: str | None) -> str:
    """Validate YYYY-MM-DD as a real calendar date or return today's UTC date."""
    if date_str is None:
        return datetime.now(timezone.utc).date().isoformat()
    if not DATE_RE.fullmatch(date_str):
        raise ChangelogError(f"Invalid date {date_str!r}; expected YYYY-MM-DD")
    try:
        datetime.strptime(date_str, "%Y-%m-%d")
    except ValueError as exc:
        raise ChangelogError(f"Invalid calendar date {date_str!r}: {exc}") from exc
    return date_str


def has_release_heading(lines: Sequence[str], tag: str) -> bool:
    pattern = re.compile(rf"^## \[{re.escape(tag)}\](?:\s|$)")
    return any(pattern.match(line) for line in lines)


def stamp_release_text(changelog_text: str, tag: str, release_date: str) -> tuple[str, bool]:
    """Stamp ## [tag] - release_date and update compare links.

    Returns (updated_text, empty_unreleased).
    """
    lines = changelog_text.replace("\r\n", "\n").replace("\r", "\n").splitlines()
    start, end = _find_unreleased_bounds(lines)
    unreleased_body = _trim_blank_edges(lines[start + 1 : end])
    empty_unreleased = not unreleased_body

    replacement = ["## [Unreleased]", "", f"## [{tag}] - {release_date}"]
    if unreleased_body:
        replacement.append("")
        replacement.extend(unreleased_body)
    if end < len(lines):
        replacement.append("")

    updated = lines[:start] + replacement + lines[end:]

    link_index: int | None = None
    link_match: re.Match[str] | None = None
    for index, line in enumerate(updated):
        match = UNRELEASED_LINK_RE.match(line)
        if match:
            link_index = index
            link_match = match
            break
    if link_index is None or link_match is None:
        raise ChangelogError("CHANGELOG.md is missing an '[unreleased]: .../compare/<prev>...HEAD' compare link")

    prefix, compare_base, prev_tag, suffix = link_match.groups()
    new_unreleased_link = f"{prefix}{compare_base}{tag}{suffix}"
    new_release_link = f"[{tag}]: {compare_base}{prev_tag}...{tag}"

    release_link_re = re.compile(rf"^\[{re.escape(tag)}\]:\s*", re.IGNORECASE)
    if any(release_link_re.match(line) for line in updated):
        updated[link_index] = new_unreleased_link
    else:
        updated[link_index : link_index + 1] = [new_unreleased_link, new_release_link]

    return "\n".join(updated) + "\n", empty_unreleased


def _atomic_write_lf(path: Path, text: str) -> None:
    """Write UTF-8 LF text atomically via a closed temp file in the same directory."""
    temp_path: Path | None = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w",
            encoding="utf-8",
            newline="\n",
            prefix=f".{path.name}.",
            suffix=".tmp",
            dir=path.parent,
            delete=False,
        ) as handle:
            temp_path = Path(handle.name)
            handle.write(text)
        os.replace(temp_path, path)
        temp_path = None
    finally:
        if temp_path is not None and temp_path.exists():
            temp_path.unlink(missing_ok=True)


def cmd_validate(args: argparse.Namespace) -> int:
    explicit = [Path(item) for item in args.files]
    parsed, errors = _validate_paths(args.fragments_dir, explicit)
    if errors:
        for error in errors:
            print(f"ERROR: {error}", file=sys.stderr)
        return 1
    if not parsed:
        print("No changelog fragments to validate.")
    else:
        print(f"Validated {len(parsed)} changelog fragment(s).")
    return 0


def cmd_fold(args: argparse.Namespace) -> int:
    parsed, errors = _validate_paths(args.fragments_dir, [])
    if errors:
        for error in errors:
            print(f"ERROR: {error}", file=sys.stderr)
        return 1
    if not parsed:
        print("No changelog fragments to fold.")
        return 0

    changelog_path: Path = args.changelog
    if not changelog_path.is_file():
        print(f"ERROR: {changelog_path}: changelog file not found", file=sys.stderr)
        return 1

    original_text = changelog_path.read_text(encoding="utf-8")
    try:
        updated_text = fold_text(original_text, [sections for _, sections in parsed])
    except ChangelogError as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 1

    if args.dry_run:
        print(f"Would fold {len(parsed)} changelog fragment(s) into {changelog_path}:")
        for path, _ in parsed:
            print(f"  - {path.name}")
        return 0

    _atomic_write_lf(changelog_path, updated_text)
    for path, _ in parsed:
        path.unlink()
    print(f"Folded {len(parsed)} changelog fragment(s) into {changelog_path}.")
    return 0


def cmd_release(args: argparse.Namespace) -> int:
    try:
        tag = normalize_version(args.version)
        release_date = normalize_date(args.date)
    except ChangelogError as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 1

    changelog_path: Path = args.changelog
    if not changelog_path.is_file():
        print(f"ERROR: {changelog_path}: changelog file not found", file=sys.stderr)
        return 1

    original_text = changelog_path.read_text(encoding="utf-8")
    lines = original_text.replace("\r\n", "\n").replace("\r", "\n").splitlines()

    try:
        start, end = _find_unreleased_bounds(lines)
    except ChangelogError as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 1

    # Check for an existing release heading BEFORE folding or deleting anything.
    if has_release_heading(lines, tag):
        unreleased_has_content = bool(_trim_blank_edges(lines[start + 1 : end]))
        pending_entries = has_non_readme_entries(args.fragments_dir)
        if not unreleased_has_content and not pending_entries:
            print(f"CHANGELOG.md already contains {tag}; nothing to update.")
            return 0
        reasons: list[str] = []
        if unreleased_has_content:
            reasons.append("## [Unreleased] still has entries")
        if pending_entries:
            names = ", ".join(entry.name for entry in pending_entries)
            reasons.append(f"{args.fragments_dir.name}/ still contains: {names}")
        print(f"ERROR: CHANGELOG.md already contains {tag}, but {'; '.join(reasons)}", file=sys.stderr)
        return 1

    parsed, errors = _validate_paths(args.fragments_dir, [])
    if errors:
        for error in errors:
            print(f"ERROR: {error}", file=sys.stderr)
        return 1

    working_text = original_text
    try:
        if parsed:
            working_text = fold_text(working_text, [sections for _, sections in parsed])
        updated_text, empty_unreleased = stamp_release_text(working_text, tag, release_date)
    except ChangelogError as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 1

    if empty_unreleased:
        print(f"Warning: ## [Unreleased] has no entries for {tag}; stamping empty release section.", file=sys.stderr)

    if args.dry_run:
        print(f"Would stamp {tag} ({release_date}) in {changelog_path} (stray fragments: {len(parsed)}).")
        return 0

    _atomic_write_lf(changelog_path, updated_text)
    for path, _ in parsed:
        path.unlink()
    print(f"Stamped {tag} - {release_date} in {changelog_path}.")
    return 0


def build_parser() -> argparse.ArgumentParser:
    common = argparse.ArgumentParser(add_help=False)
    common.add_argument(
        "--changelog",
        type=Path,
        default=DEFAULT_CHANGELOG,
        help="Path to CHANGELOG.md (default: repo root CHANGELOG.md)",
    )
    common.add_argument(
        "--fragments-dir",
        type=Path,
        default=DEFAULT_FRAGMENTS_DIR,
        help="Path to changelog.d directory (default: repo root changelog.d)",
    )

    parser = argparse.ArgumentParser(description="Validate, fold, and release changelog.d/ fragments.")
    subparsers = parser.add_subparsers(dest="command", required=True)

    validate_parser = subparsers.add_parser("validate", parents=[common], help="Validate changelog fragments")
    validate_parser.add_argument("files", nargs="*", help="Optional fragment files to validate instead of scanning --fragments-dir")
    validate_parser.set_defaults(handler=cmd_validate)

    fold_parser = subparsers.add_parser("fold", parents=[common], help="Fold changelog fragments into ## [Unreleased]")
    fold_parser.add_argument("--dry-run", action="store_true", help="Validate and report without modifying files")
    fold_parser.set_defaults(handler=cmd_fold)

    release_parser = subparsers.add_parser("release", parents=[common], help="Stamp a version release heading and update compare links")
    release_parser.add_argument("version", help="Release version (e.g. 2.6.0 or v2.6.0)")
    release_parser.add_argument("--date", default=None, help="Release date in YYYY-MM-DD (default: today UTC)")
    release_parser.add_argument("--dry-run", action="store_true", help="Validate and report without modifying files")
    release_parser.set_defaults(handler=cmd_release)

    return parser


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    return int(args.handler(args))


if __name__ == "__main__":
    sys.exit(main())
