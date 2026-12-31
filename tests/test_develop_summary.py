"""Tests for .github/scripts/develop_summary.py, which posts the daily develop summary."""

from __future__ import annotations

import importlib.util
import shutil
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace
from urllib.error import URLError

import pytest

SCRIPT = Path(__file__).resolve().parents[1] / ".github" / "scripts" / "develop_summary.py"
spec = importlib.util.spec_from_file_location("develop_summary", SCRIPT)
summary = importlib.util.module_from_spec(spec)
spec.loader.exec_module(summary)

ENV = {key: "1" for key in ("DEVELOP_WEBHOOK", "DEVELOP_DAILY_ROLE", "NAME", "REPO_NAME", "BOT_NAME", "BOT_IMAGE", "RELEASE_IMAGE", "COLOR_SUCCESS")}


def _git(repo, *args):
    subprocess.run(["git", "-C", str(repo), "-c", "user.name=t", "-c", "user.email=t@t", "-c", "commit.gpgsign=false", *args], check=True, capture_output=True)


def _commit(repo, path, subject):
    (repo / path).parent.mkdir(exist_ok=True)
    (repo / path).write_text(subject)
    _git(repo, "add", path)
    _git(repo, "commit", "-m", subject)


@pytest.fixture(autouse=True)
def git_bash(monkeypatch):
    # On Windows, "bash" on PATH can be WSL's, which cannot run a script at a drive path.
    if sys.platform == "win32":
        bash = Path(shutil.which("git")).parents[1] / "bin" / "bash.exe"
        if bash.is_file():
            monkeypatch.setattr(summary, "shutil", SimpleNamespace(which=lambda name: str(bash)))


@pytest.fixture
def repo(tmp_path):
    origin, work = tmp_path / "origin.git", tmp_path / "work"
    subprocess.run(["git", "init", "--bare", str(origin)], check=True, capture_output=True)
    subprocess.run(["git", "init", str(work)], check=True, capture_output=True)
    _git(work, "remote", "add", "origin", str(origin))
    _commit(work, "VERSION", "1.0.0")
    _git(work, "tag", "v1.0.0")
    _commit(work, "modules/a.py", "fix a (#1)")
    _commit(work, "docs/b.md", "docs b (#2)")
    _commit(work, "VERSION", "[1] docs b (#2)")
    _git(work, "push", "origin", "HEAD:refs/heads/develop")
    _git(work, "fetch", "origin")
    return work


def test_only_merges_that_change_the_build_are_listed(repo):
    assert summary.pending_changes(repo, "v1.0.0", "HEAD") == ["fix a (#1)"]


def test_summary_pings_only_the_daily_role():
    env = {**ENV, "DEVELOP_ROLE": "per-build", "DEVELOP_DAILY_ROLE": "daily"}
    assert summary.payload(env, ["a"], "1.0.0", "a", "b")["content"].startswith("daily - ")
    env["DEVELOP_DAILY_ROLE"] = ""
    assert summary.payload(env, ["a"], "1.0.0", "a", "b")["content"].startswith("Updates")


def test_marker_moves_only_when_discord_accepts_the_post(repo, monkeypatch):
    def reject(webhook, body):
        raise URLError("rejected")

    monkeypatch.setattr(summary, "post", reject)
    with pytest.raises(URLError):
        summary.main(repo, env=ENV)
    assert summary.git(repo, "ls-remote", "origin", summary.MARKER) == ""

    monkeypatch.setattr(summary, "post", lambda webhook, body: None)
    summary.main(repo, env=ENV)
    assert summary.start_point(repo, "origin/develop") == summary.git(repo, "rev-parse", "origin/develop")
