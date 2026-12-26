"""The public-repo guard must catch its own planted defects and spare clean input."""

from __future__ import annotations

import os
import shutil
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


@pytest.fixture
def leaky_branch(second_repo):
    """A branch that is not checked out, with two commits that each put another home path on the same line. Gives the
    repository, the commit that the branch starts from and those two commits."""
    base = _git(second_repo, "rev-parse", "HEAD").strip()
    _git(second_repo, "checkout", "-q", "-b", "leaky")
    leaks = []
    for name in ("one", "two"):
        (second_repo / "kept.py").write_text(f"P = '/Users/{name}/x'\n")
        _git(second_repo, "commit", "-q", "-a", "-m", name)
        leaks.append(_git(second_repo, "rev-parse", "--short", "HEAD").strip())
    _git(second_repo, "checkout", "-q", "--detach", base)
    return second_repo, base, leaks


def test_a_pull_request_check_names_each_commit_that_leaks(leaky_branch):
    """CI checks a pull request at a merge commit that GitHub makes. Whoever has to clean the branch needs the commits
    under it, each of them, because the one that GitHub made is not in their copy."""
    repo, base, leaks = leaky_branch
    _git(repo, "merge", "-q", "--no-ff", "-m", "merge", "leaky")
    r = subprocess.run([sys.executable, str(GUARD), "--range", f"{base}..HEAD"], cwd=repo, capture_output=True, text=True)
    assert r.stdout.splitlines()[:-1] == [f"  {commit} kept.py:1: names a home directory" for commit in leaks]


def test_the_history_audit_reads_branches_that_are_not_checked_out(leaky_branch):
    repo, _, leaks = leaky_branch
    r = subprocess.run([sys.executable, str(GUARD), "--history"], cwd=repo, capture_output=True, text=True)
    assert f"{leaks[0]} kept.py:1: names a home directory" in r.stdout


def test_the_history_audit_reads_a_commit_that_has_a_replacement(leaky_branch):
    repo, base, leaks = leaky_branch
    _git(repo, "replace", leaks[1], base)
    r = subprocess.run([sys.executable, str(GUARD), "--history"], cwd=repo, capture_output=True, text=True)
    assert f"{leaks[1]} kept.py:1: names a home directory" in r.stdout


def test_the_same_words_in_two_commit_messages_are_two_findings(second_repo):
    """Each message has to be reworded in its own commit, so each commit is named."""
    base = _git(second_repo, "rev-parse", "HEAD").strip()
    for _ in range(2):
        _git(second_repo, "commit", "-q", "--allow-empty", "-m", "built in /Users/someone/x")
    r = subprocess.run([sys.executable, str(GUARD), "--range", f"{base}..HEAD"], cwd=second_repo, capture_output=True, text=True)
    commits = _git(second_repo, "log", "--reverse", "--format=%h", f"{base}..HEAD").split()
    assert r.stdout.splitlines()[:-1] == [f"  {commit} commit message:1: names a home directory" for commit in commits]


# A stand-in that looks for SECRET in its input, or in what the log it is told to read adds. For the second it also reads
# all its input, as a tool may.
GITLEAKS = """[ "$1" != stdin ] || { ! grep SECRET >&2; exit; }
cat >&2
for option in "$@"; do case "$option" in --log-opts=*) log=${option#*=} ;; esac; done
! git log -p $log | grep '^+.*SECRET' >&2"""


class Copy:
    """A copy with the real pre-push hook, and the remote it pushes to. Lint and tests are left out of the hook."""

    def __init__(self, repo: Path, remote: Path, tools: Path):
        self.repo, self.remote = repo, remote
        for path, script in ((tools / "gitleaks", GITLEAKS),
                             (repo / ".venv/bin/python", f'case "$1" in *check_public_repo.py) exec "{sys.executable}" "$@"; esac')):
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(f"#!/bin/sh\n{script}\n")
            path.chmod(0o755)
        for path in (".githooks/pre-push", "scripts/check_public_repo.py"):
            (repo / path).parent.mkdir(exist_ok=True)
            shutil.copy(ROOT / path, repo / path)
        _git(repo, "branch", "-M", "main")
        _git(repo, "init", "-q", "--bare", str(remote))
        _git(repo, "remote", "add", "origin", str(remote))
        _git(repo, "push", "-q", "origin", "main")
        _git(repo, "config", "core.hooksPath", ".githooks")

    def commit(self, text: str = "X = 2\n", message: str = "x") -> str:
        (self.repo / "kept.py").write_text(text)
        _git(self.repo, "commit", "-q", "--allow-empty", "-m", message, "kept.py")
        return _git(self.repo, "rev-parse", "HEAD").strip()

    def push(self, *args: str) -> str:
        """What the push printed, after `sent` or `refused`. A refused push must leave the remote as it was."""
        before = self.on_remote()
        r = subprocess.run(["git", "push", "origin", *args], cwd=self.repo, capture_output=True, text=True)
        assert r.returncode == 0 or self.on_remote() == before
        return ("refused " if r.returncode else "sent ") + r.stderr

    def on_remote(self) -> dict[str, str]:
        refs = _git(self.remote, "for-each-ref", "--format=%(refname:short) %(objectname)")
        return dict(line.split() for line in refs.splitlines())


@pytest.fixture
def copy(second_repo, tmp_path, monkeypatch):
    monkeypatch.setenv("PATH", f"{tmp_path / 'tools'}{os.pathsep}{os.environ['PATH']}")
    return Copy(second_repo, tmp_path / "remote.git", tmp_path / "tools")


HOME, SECRET = "P = '/Users/someone/x'\n", "KEY = 'SECRET'\n"  # the guard finds the first, gitleaks the second


@pytest.mark.parametrize("leak", [HOME, SECRET])
def test_a_push_is_refused_for_text_that_a_later_commit_removes(copy, leak):
    copy.commit(leak)
    copy.commit()
    assert copy.push("main").startswith("refused")


@pytest.mark.parametrize("leak", [HOME, SECRET])
def test_a_push_is_refused_for_text_written_in_a_merge(copy, leak):
    first, second, leaky = copy.commit(), copy.commit("X = 3\n"), copy.commit(leak)
    merge = _git(copy.repo, "commit-tree", "-m", "x", "-p", second, "-p", first, f"{leaky}^{{tree}}").strip()
    assert copy.push(f"{merge}:main").startswith("refused")


@pytest.mark.parametrize("leak", [HOME, SECRET])
def test_a_push_is_refused_for_a_commit_that_has_a_replacement(copy, leak):
    """A clean-up of the history can leave these. Git then shows the clean commit, and a push sends the old one."""
    clean, old = copy.commit(), copy.commit(leak)
    _git(copy.repo, "replace", old, clean)
    assert copy.push("main").startswith("refused")


def test_the_git_settings_of_the_user_do_not_hide_a_secret(copy):
    """gitleaks reads the log that git writes. When that is in colour, converted or taken for binary, it finds nothing."""
    (copy.repo / ".gitattributes").write_text("*.py diff=odd\n")
    for name, value in (("color.ui", "always"), ("diff.odd.textconv", "true"), ("diff.odd.binary", "true")):
        _git(copy.repo, "config", name, value)
    copy.commit(SECRET)
    assert copy.push("main").startswith("refused")


def test_a_push_is_refused_for_a_commit_message(copy):
    commit = copy.commit(message="built in /Users/someone/x")
    answer = copy.push("main")
    assert answer.startswith("refused") and f"{commit[:7]} commit message:1: names a home directory" in answer


def test_a_push_is_refused_for_a_secret_in_a_commit_message(copy):
    _git(copy.repo, "config", "i18n.logOutputEncoding", "UTF-16")
    copy.commit(message="log in with SECRET")
    copy.commit()
    assert copy.push("main").startswith("refused")


def test_a_push_is_not_held_to_what_the_remote_already_has(copy):
    """Public history cannot be mended by a push, so an old finding in it must not block every push from then on."""
    copy.commit(HOME + SECRET)
    copy.push("--no-verify", "main")
    clean = copy.commit()
    assert copy.push("main").startswith("sent")
    assert copy.push("main:new").startswith("sent")
    assert copy.on_remote() == {"main": clean, "new": clean}


def test_a_new_branch_is_compared_with_main_as_the_remote_has_it_now(copy):
    """This copy still thinks that main holds the leak. On the remote it was cleaned out, so a branch cut from the old
    main would make it public again."""
    clean = copy.commit()
    copy.commit(HOME)
    copy.push("--no-verify", "main")
    _git(copy.remote, "update-ref", "refs/heads/main", clean)
    _git(copy.repo, "checkout", "-q", "-b", "old")
    copy.commit()
    assert copy.push("old").startswith("refused")


def test_every_branch_in_a_push_is_checked(copy):
    _git(copy.repo, "branch", "clean")
    copy.commit(HOME)
    assert copy.push("clean", "main:leaky").startswith("refused")
    assert copy.push("main:leaky", "clean").startswith("refused")


def test_deleting_a_branch_is_allowed(copy):
    copy.push("--no-verify", "main:done")
    assert copy.push("--delete", "done").startswith("sent")


def test_a_push_from_a_copy_that_is_behind_says_what_to_do(copy):
    _git(copy.repo, "clone", "-q", "-b", "main", str(copy.remote), "../other")
    other = copy.repo.parent / "other"
    _git(other, "commit", "-q", "--allow-empty", "-m", "someone else's")
    _git(other, "push", "-q", "origin", "HEAD:main")
    copy.commit()
    for refspec in ("main", "main:new"):
        answer = copy.push(refspec)
        assert answer.startswith("refused") and "git fetch" in answer.split("pre-push:")[1]
