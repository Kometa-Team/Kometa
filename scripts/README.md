# `scripts/`

Developer-facing utilities. Anything in here is meant to be invoked by
contributors or by CI — never imported as a library by `modules/` or
`kometa.py`.

## `pyright_baseline.py` — ratcheting type-check gate

We use [pyright](https://github.com/microsoft/pyright) for static type
checking in basic mode. Because Kometa is a large, historically untyped
codebase, requiring zero pyright errors is unrealistic. Instead we use a
**ratcheting baseline**: CI fails only when the per-file error count
*increases*. Fixing errors silently lowers the bar; new errors trip the
gate.

### The three operations

```bash
# Show what's in the current baseline
python scripts/pyright_baseline.py --show

# Check current state vs baseline (what CI runs)
python scripts/pyright_baseline.py --check

# Regenerate the baseline after intentionally fixing or accepting errors
python scripts/pyright_baseline.py --regenerate
```

### How the gate decides

* **Per-file count went UP** → CI fails. Message tells you which file.
* **Per-file count went DOWN** → CI passes. Message suggests
  regenerating the baseline so future PRs are held to the new (lower)
  bar.
* **All counts the same** → CI passes silently.

We chose per-file (not a single global total) because a global counter
lets you swap one error in `builder.py` for one in `plex.py` and the
gate never notices. Per-file catches that. We chose count (not
line/rule fingerprints) because anything more granular breaks on
formatting changes and refactors.

### When to regenerate the baseline

| Situation | What to do |
| --- | --- |
| You fixed real pyright errors in your PR | `python scripts/pyright_baseline.py --regenerate`, commit the new `scripts/pyright/baseline.json` |
| You moved code between files | Same — net delta is what matters |
| You're intentionally accepting a NEW error | Don't. Either fix it, suppress just that line with `# pyright: ignore[ruleName]`, or open an issue and discuss |
| You added a new module | Run `--regenerate`; the new file appears with its starting count |
| The baseline drifts because pyright shipped a new version | Regenerate and call it out in the commit message |

### Always regenerate in a clean Python 3.12 environment

The baseline is sensitive to installed package versions. Pyright reads
type stubs from whatever your venv has installed, so regenerating with
stale or future-versioned dependencies will produce a baseline that
doesn't match what CI sees — and the gate will fail on perfectly good
PRs.

**CI environment:**

* Python 3.12 (matches the `pythonVersion` setting in `pyproject.toml`)
* Exactly the pinned versions from `requirements.txt`
* No leftover dev tools or experimental package upgrades

**To match CI locally, use a throwaway venv:**

```bash
# With uv (recommended — fast, deterministic):
uv venv --python python3.12 /tmp/kometa-pyright
uv pip install --python /tmp/kometa-pyright/bin/python \
    -r requirements.txt pyright
PATH="/tmp/kometa-pyright/bin:$PATH" \
    python scripts/pyright_baseline.py --regenerate

# Or with stdlib venv:
python3.12 -m venv /tmp/kometa-pyright
/tmp/kometa-pyright/bin/pip install -r requirements.txt pyright
/tmp/kometa-pyright/bin/python scripts/pyright_baseline.py --regenerate
```

Reusing your day-to-day development venv — especially one that's been
upgraded over time — will produce baselines that disagree with CI by
hundreds of errors. We've seen the gap exceed 800.

If `--check` passes locally but fails in CI on an unrelated PR, this is
the first thing to verify.

### Suppressing a single line

When you genuinely need to ignore one error (e.g. dynamic dispatch
that pyright can't follow), prefer the narrow form:

```python
foo.bar  # pyright: ignore[reportOptionalMemberAccess]
```

Avoid the broad `# pyright: ignore` or `# type: ignore` — they silence
everything on the line, including new errors that show up later.

### Opting a file into strict mode

If you write a new, well-typed module, you can hold it to a higher
standard by adding this to the top of the file:

```python
# pyright: strict
```

That file then participates in pyright's strict mode regardless of the
project-wide `typeCheckingMode = "basic"` setting. The baseline still
applies, but you've raised the floor for that one file.

## `verify_runtime_dependencies.py` — stale base image guard

The Docker app image is built `FROM` a separate base image that holds the virtual environment. If the base is older than the source copied on top of it, the image starts with new code and old dependencies. This script compares every pinned entry in `requirements.txt` (the `uv export` of `uv.lock`) with what is installed, skips entries whose environment marker does not apply, and checks the git-pinned package by its installed commit.

```bash
python scripts/verify_runtime_dependencies.py requirements.txt
```

It exits 0 when everything matches, 1 with one line per mismatch, and 2 on bad usage. The `Dockerfile` runs it after the source copy, so a build on a stale base fails instead of publishing. Run it with the interpreter that holds the dependencies (`/.venv/bin/python3` in the image).

## `compare_people_posters.py` — People Poster visual check

Renders People Posters with `modules/people_render.py` and compares them with the published `People-Images-<style>` repositories, which are resized to 1000 × 1500 for the comparison. It prints the mean pixel difference per person and style, and writes side-by-side images with an `index.html` overview. Run it after changing the renderer, its artwork or its fonts.

```bash
python scripts/compare_people_posters.py                        # default sample of people, all styles
python scripts/compare_people_posters.py "Tom Hanks" --styles bw rainier --output /tmp/people-check
```

Sheets go to `config/people-poster-comparison/` by default. It needs network access to `raw.githubusercontent.com`. See [the full guide](compare_people_posters.md) for every option and how to read the results.

## `check_people_posters_live.py` — People Poster cache check against GitHub

Runs `modules/people_posters.py` against the real People-Images repositories with a temporary cache and reports pass or fail for an empty-cache run, a cached run, `render_limit` and `cache: false`. Run it after changing how People Posters read GitHub or use the cache.

```bash
GITHUB_TOKEN=$(gh auth token) uv run python scripts/check_people_posters_live.py
GITHUB_TOKEN=$(gh auth token) uv run python scripts/check_people_posters_live.py "Tom Hanks" --styles bw --keep
```

It exits 1 if any check fails. See [the full guide](check_people_posters_live.md) for every option.

## `validate_multi_server.py` — shared-library validation

Runs fixture-driven offline parser and isolation checks, prepares private live configurations from existing connections, and runs bounded live smoke cases with retained logs. See [the validation guide](../tests/fixtures/multi_server/README.md) for commands, coverage, known gaps, and manual checks.

Explicit `operations` and `operations-selected` cases export local metadata backups. Explicit `overlays` and `overlays-selected` cases change posters in dedicated test libraries and retain original artwork backups. The default collection and playlist sequence is unchanged.

The explicit `shelves` case groups four validation collections on two Silo shelves using direct, template, and automatic category assignments, verifies section ordering, and also builds those collections on Plex and Emby.

## `changelog.py` — changelog fragment validation, folding, and release stamping

Validates per-PR fragments under `changelog.d/<slug>.md`, folds them into `## [Unreleased]` in `CHANGELOG.md`, and stamps dated release headings plus compare links when cutting a release. Uses only the Python 3.12 standard library.

```bash
# Validate every fragment under changelog.d/ (run by ci.yml on PRs)
python scripts/changelog.py validate

# Fold fragments into CHANGELOG.md and delete folded files (run by increment-build.yml on nightly)
python scripts/changelog.py fold

# Stamp a release heading and update compare links (run by release-master.yml)
python scripts/changelog.py release 2.6.0
```

`fold` and `release` accept `--dry-run`, `--changelog`, and `--fragments-dir`; `release` also accepts `--date YYYY-MM-DD`. See [`changelog.d/README.md`](../changelog.d/README.md) for the fragment format rules.
