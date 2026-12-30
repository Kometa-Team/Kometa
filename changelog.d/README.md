# Changelog Fragments

To avoid merge conflicts when multiple pull requests touch `CHANGELOG.md` at the same time, add a small fragment file in this directory instead of editing `CHANGELOG.md` directly.

When a build-triggering PR merges to `nightly`, `increment-build.yml` folds every fragment here into `## [Unreleased]` in `CHANGELOG.md` and deletes the fragment files as part of the `VERSION` bump commit (fragments from docs-only or other non-build PRs are folded on the next `increment-build` run or when `release-master.yml` cuts a release). Edit `CHANGELOG.md` directly when changing or removing an existing unreleased entry (direct edits also remain allowed for existing open PRs and manual maintainer release prep).

## Adding a fragment

Create a Markdown file named `<slug>.md` (for example `changelog.d/fix-seerr-timeout.md` or `changelog.d/4123-music-filter.md`):

```markdown
### Fixed

- Explain what changed and why it matters to users. (#4123)
```

A single fragment may include multiple section headings if one PR spans more than one category:

```markdown
### Added

- Add the new option for movie and show libraries.

### Docs

- Document the new option on the library configuration page.
```

## Rules

- Start each group with an exact `### <Section>` heading from [`.github/CONTRIBUTING.md`](../.github/CONTRIBUTING.md): `Added`, `Changed`, `Deprecated`, `Removed`, `Fixed`, `Security`, `Requirements`, `Performance`, `Docs`, or `Defaults`.
- Write each entry as a `- ` bullet (indented continuation lines and sub-bullets are supported).
- Do not repeat the same `### <Section>` heading twice in one file, and do not leave empty sections or stray text outside bullets.
- Keep entries concise and user-facing, describing what changed and why it matters rather than internal implementation detail.
- Leave this `README.md` in place; only `<slug>.md` files are folded and removed.

## Local validation

Run the same check CI runs before pushing:

```bash
python scripts/changelog.py validate
```
