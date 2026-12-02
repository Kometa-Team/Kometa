# Checking the People Poster cache against GitHub

`scripts/check_people_posters_live.py` runs Kometa's People Poster cache (`modules/people_posters.py`) against the real `People-Images` repositories on GitHub and reports a pass or fail for each check. The unit tests use a fake GitHub; this script catches problems they can't, such as GitHub refusing or timing out on a request.

It uses a temporary cache folder and doesn't touch any Kometa config, cache or media server.

## Running it

From the repository root, with the development dependencies installed:

```bash
uv sync --group dev
GITHUB_TOKEN=$(gh auth token) uv run python scripts/check_people_posters_live.py
```

With no arguments it checks four people (Tom Hanks, Meryl Streep, Zendaya and Pedro Pascal) in all five styles. A run takes about 20 to 30 seconds.

## Options

| Option | What it does | Default |
|:-------|:-------------|:--------|
| Names (positional) | People to check, spelled exactly as in the repositories. Quote names that contain spaces. | 4 sample people |
| `--styles` | Any of `bw`, `diiivoy`, `diiivoycolor`, `rainier` and `signature`. | All five |
| `--original-repo` | Repository holding the original photographs. | `Kometa-Team/People-Images-1500` |
| `--transparent-repo` | Repository holding the transparent images posters are made from. | `Kometa-Team/People-Images-transparent-1500` |
| `--branch` | Branch to read from both repositories. | Each repository's default branch |
| `--token` | GitHub token. | The `GITHUB_TOKEN` environment variable |
| `--cache-dir DIR` | Use and keep this cache folder. Running again with the same folder makes the first run a cached run. | A temporary folder |
| `--keep` | Keep the temporary cache folder so you can look at the posters. | Off |

## What it checks

| Run | Checks |
|:----|:-------|
| First run, empty cache | Every poster is produced at 1000 × 1500, a made-up name is reported as missing, and the original photograph URL for the first person returns HTTP 200. |
| Second run, same cache | Every poster is reused from the cache with nothing rendered, and the file paths match the first run. |
| `render_limit: 3`, new cache | Exactly 3 posters are rendered and the rest are skipped. |
| `cache: false` | Every poster is produced, and the temporary folder is removed afterwards. |

The script exits with 0 when every check passes and 1 when any fails.

## When to run it

Run it after changing how `modules/people_posters.py` talks to GitHub or uses the cache. To check how the posters look, use [`compare_people_posters.py`](compare_people_posters.md) instead.

Without a token, the first run can use most of GitHub's 60 anonymous API requests per hour.
