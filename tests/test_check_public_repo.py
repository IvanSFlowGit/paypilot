"""The public-repo guard must catch its own planted defects and spare clean input."""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
GUARD = ROOT / "scripts" / "check_public_repo.py"


def test_the_guard_passes_its_own_selftest():
    r = subprocess.run([sys.executable, str(ROOT / "scripts" / "check_public_repo.py"), "--selftest"],
                       capture_output=True, text=True)
    assert r.returncode == 0, r.stdout + r.stderr


def test_the_tracked_tree_is_clean():
    r = subprocess.run([sys.executable, str(ROOT / "scripts" / "check_public_repo.py"), "--tree"],
                       capture_output=True, text=True, cwd=ROOT)
    assert r.returncode == 0, r.stdout + r.stderr


def _git(repo: Path, *args: str) -> str:
    return subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@t", *args], cwd=repo, check=True,
                          capture_output=True, text=True).stdout


@pytest.fixture
def second_repo(tmp_path, monkeypatch):
    """A repository with one commit and one staged file. Git's own variables are dropped first: this suite runs
    inside the pre-push hook, where they would send the calls below to the repository being pushed."""
    for name in _git(tmp_path, "rev-parse", "--local-env-vars").split():
        monkeypatch.delenv(name, raising=False)
    for name in ("GIT_CONFIG_GLOBAL", "GIT_CONFIG_SYSTEM"):
        monkeypatch.setenv(name, "/dev/null")
    repo = tmp_path / "second"
    repo.mkdir()
    _git(repo, "init", "-q")
    (repo / "kept.py").write_text("X = 1\n")
    _git(repo, "add", "kept.py")
    _git(repo, "commit", "-q", "-m", "the only commit")
    (repo / "staged.py").write_text("Y = 1\n")
    _git(repo, "add", "staged.py")
    return repo


def _commits_and_staging_area(repo: Path) -> tuple[str, str]:
    return _git(repo, "log", "--all", "--format=%h %s"), _git(repo, "ls-files", "--stage")


@pytest.mark.parametrize(("name", "path"), [("GIT_DIR", ".git"), ("GIT_INDEX_FILE", ".git/index")])
def test_the_selftest_leaves_the_repository_a_hook_names_alone(second_repo, name, path):
    """A push from a linked worktree gives the hook an absolute GIT_DIR. The selftest used to follow it: it
    committed its planted files to the branch being pushed and left them in the staging area."""
    before = _commits_and_staging_area(second_repo)
    r = subprocess.run([sys.executable, str(GUARD), "--selftest"], capture_output=True, text=True,
                       env={**os.environ, name: str(second_repo / path)})
    assert _commits_and_staging_area(second_repo) == before
    assert r.returncode == 0, r.stdout + r.stderr


def test_a_real_scan_still_reads_the_index_a_hook_names(second_repo):
    """`git commit FILE` stages FILE in a temporary index and names it in GIT_INDEX_FILE. The ordinary index does
    not hold the change yet, so a scan without that variable would call the commit clean."""
    hook = second_repo / ".git" / "hooks" / "pre-commit"
    hook.parent.mkdir(exist_ok=True)
    hook.write_text(f'#!/bin/sh\nexec "{sys.executable}" "{GUARD}" --staged\n')
    hook.chmod(0o755)
    (second_repo / "kept.py").write_text("P = '/Users/someone/x'\n")
    with pytest.raises(subprocess.CalledProcessError) as refused:
        _git(second_repo, "commit", "-m", "partial", "kept.py")
    assert "kept.py:1: names a home directory" in refused.value.stdout + refused.value.stderr
