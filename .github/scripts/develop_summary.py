"""Post one Discord summary of the build-changing merges on develop since the last one; --dry-run only prints it."""

import json
import os
import re
import shutil
import subprocess
import sys
import urllib.request
from pathlib import Path

CLASSIFY = Path(__file__).resolve().parent / "classify-changes.sh"
MARKER = "refs/announced/develop"
BUMP = re.compile(r"^\[\d+\] ")
LIMIT = 4096  # Discord's cap on an embed description


def git(repo, *args):
    return subprocess.run(["git", "-C", str(repo), *args], check=True, capture_output=True, encoding="utf-8").stdout.strip()


def start_point(repo, tip):
    """The last announced commit, or the latest release tag when there is none."""
    marker = git(repo, "ls-remote", "origin", MARKER).partition("\t")[0]
    if marker and subprocess.run(["git", "-C", str(repo), "merge-base", "--is-ancestor", marker, tip], capture_output=True).returncode == 0:
        return marker
    return git(repo, "describe", "--tags", "--match", "v*", "--abbrev=0", tip)


def changes_the_build(files):
    result = subprocess.run([shutil.which("bash"), CLASSIFY.as_posix()], input=files + "\n", check=True, capture_output=True, encoding="utf-8")
    return "build=true" in result.stdout.split()


def pending_changes(repo, since, tip):
    """Subjects of the merges in since..tip that change what ships, oldest first."""
    subjects = []
    for line in git(repo, "log", "--first-parent", "--reverse", "--format=%H%x09%s", f"{since}..{tip}").splitlines():
        commit, _, subject = line.partition("\t")
        if BUMP.match(subject) or not changes_the_build(git(repo, "diff", "--name-only", f"{commit}^1", commit)):
            continue
        if subject.startswith("Merge "):
            subject = git(repo, "log", "-1", "--format=%s", f"{commit}^2")
        subjects.append(subject)
    return subjects


def describe(subjects, repo_url):
    lines = ["- " + re.sub(r"\(#(\d+)\)$", rf"([#\1]({repo_url}/pull/\1))", subject) for subject in subjects]
    text = "\n".join(lines)
    shown = len(lines)
    while len(text) > LIMIT:
        shown -= 1
        text = "\n".join(lines[:shown] + [f"...and {len(lines) - shown} more"])
    return text


def payload(env, subjects, version, since, tip):
    repo_url = f"https://github.com/Kometa-Team/{env['REPO_NAME']}"
    number, _, build = version.partition("-build")
    # No role set means no ping, never a fallback to the per-build role.
    mention = f"{env['DEVELOP_DAILY_ROLE']} - " if env.get("DEVELOP_DAILY_ROLE") else ""
    return {
        "username": env["BOT_NAME"],
        "avatar_url": env["BOT_IMAGE"],
        "content": f"{mention}Updates to {env['NAME']} have been published and are available to users of the **develop** branch.",
        "embeds": [
            {
                "title": f"{env['NAME']} {number} Build {build}" if build else f"{env['NAME']} {number}",
                "url": f"{repo_url}/compare/{since}...{tip}",
                "description": describe(subjects, repo_url),
                "color": int(env["COLOR_SUCCESS"]),
                "author": {"name": f"{env['REPO_NAME']} Develop Summary", "icon_url": env["RELEASE_IMAGE"]},
            }
        ],
    }


def post(webhook, body):
    """Send to Discord; raises on a rejected post."""
    request = urllib.request.Request(
        f"https://discord.com/api/webhooks/{webhook}?wait=true",
        data=json.dumps(body).encode("utf-8"),
        headers={"Content-Type": "application/json", "User-Agent": "kometa-develop-summary"},
    )
    with urllib.request.urlopen(request, timeout=30):
        pass


def main(repo=".", dry_run=False, env=os.environ):
    tip = git(repo, "rev-parse", "origin/develop")
    since = start_point(repo, tip)
    subjects = pending_changes(repo, since, tip)
    if not subjects:
        print(f"Nothing new on develop since {since}")
        return
    body = payload(env, subjects, git(repo, "show", f"{tip}:VERSION"), since, tip)
    if dry_run:
        print(json.dumps(body, indent=2))
        return
    post(env["DEVELOP_WEBHOOK"], body)
    # Moved only after Discord accepts the post, so a failed day is announced the next one.
    git(repo, "push", "--force", "origin", f"{tip}:{MARKER}")
    print(f"Announced {len(subjects)} changes up to {tip}")


if __name__ == "__main__":
    main(dry_run="--dry-run" in sys.argv[1:])
