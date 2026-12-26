#!/usr/bin/env python3
# Copyright (c) 2026 Ivan Skachek (github.com/IvanSFlowGit)
# PolyForm Noncommercial License 1.0.0 - see LICENSE and NOTICE.
# Commercial use requires a separate licence from the author.
"""Keep this public repository free of internal material. See REPO_RULES.md.

Three rules, all refusing:

1. PATH: a file whose path matches docs/internal/, docs/compliance/, docs/legal/, *deck*, *claims*,
   *competitor*, BACKLOG*, *licence-draft*, *support-plan* or *no-ai-generated-deploys* does not belong here. Strategy, decks, audits and commercial
   drafts live in the private paypilot-internal repository.
2. HOME PATH: a line that names a home directory (/Users/<name>, /home/<name>, C:\\Users\\<name>).
3. INTERNAL MARKER, in documentation only (docs/**, root *.md): the strings "NEVER CHECKED",
   "no customers", "TODO-customer-facing". Code comments may use the claims-register vocabulary.

    scripts/check_public_repo.py --staged            pre-commit: staged paths and added lines
    scripts/check_public_repo.py --tree              CI: every tracked file
    scripts/check_public_repo.py --range BASE..HEAD  CI on a PR or push: paths and added lines
    scripts/check_public_repo.py --history           every commit ever, for the one-off audit
    scripts/check_public_repo.py --selftest

Exit codes, three states: 0 clean, 1 findings, 2 could not run and NOTHING was checked. A zero from
exit 2 does not exist. Findings print the path, the rule and a line number, never the matched text.
"""

from __future__ import annotations

import os
import re
import subprocess
import sys
import tempfile
from pathlib import Path

PATH_RULES = [
    ("docs/internal/", re.compile(r"(^|/)docs/internal/", re.I)),
    ("*deck*", re.compile(r"deck", re.I)),
    ("*claims*", re.compile(r"claims", re.I)),
    ("*competitor*", re.compile(r"competitor", re.I)),
    ("BACKLOG*", re.compile(r"(^|/)BACKLOG", re.I)),
    ("*licence-draft*", re.compile(r"licen[cs]e-draft", re.I)),
    ("*support-plan*", re.compile(r"support-plan", re.I)),
    ("docs/compliance/", re.compile(r"(^|/)docs/compliance/", re.I)),
    ("docs/legal/", re.compile(r"(^|/)docs/legal/", re.I)),
    ("*no-ai-generated-deploys*", re.compile(r"no-ai-generated-deploys", re.I)),
]
HOME_PATH = re.compile(r"(/Users/[A-Za-z0-9._-]+|/home/[a-z][a-z0-9_-]*/|[A-Za-z]:\\Users\\)")
MARKERS = [("NEVER CHECKED", re.compile(r"NEVER CHECKED")),
           ("no customers", re.compile(r"no customers", re.I)),
           ("TODO-customer-facing", re.compile(r"TODO-customer-facing", re.I))]
# The guard names the strings it hunts, so it cannot be held to them.
EXEMPT = {"scripts/check_public_repo.py", "tests/test_check_public_repo.py"}
TEXT_EXT = {".md", ".txt", ".py", ".toml", ".yml", ".yaml", ".json", ".sh", ".sql", ".cfg", ".ini", ".html", ".js", ".css"}
MAX_BYTES = 2_000_000


class CannotRun(RuntimeError):
    pass


def git(args: list[str], cwd: Path) -> str:
    try:
        r = subprocess.run(["git", *args], cwd=cwd, capture_output=True, text=True, errors="replace")
    except OSError as exc:
        raise CannotRun(f"git: {exc}") from exc
    if r.returncode != 0:
        raise CannotRun(f"git {' '.join(args[:2])}: {r.stderr.strip()[:120]}")
    return r.stdout


def is_doc(path: str) -> bool:
    return path.endswith(".md") and (path.startswith("docs/") or "/" not in path)


def judge_path(path: str) -> list[str]:
    if path in EXEMPT:
        return []
    return [f"path matches {name}" for name, rx in PATH_RULES if rx.search(path)]


def judge_line(path: str, line: str) -> list[str]:
    if path in EXEMPT:
        return []
    out = []
    if HOME_PATH.search(line):
        out.append("names a home directory")
    if is_doc(path):
        out += [f"internal marker {name}" for name, rx in MARKERS if rx.search(line)]
    return out


def added_lines(diff: str):
    """(path, lineno, text) for every added line in a unified diff with -U0."""
    path, lineno = None, 0
    for raw in diff.splitlines():
        if raw.startswith("+++ "):
            path = raw[6:] if raw.startswith("+++ b/") else None
        elif raw.startswith("@@"):
            m = re.search(r"\+(\d+)", raw)
            lineno = int(m.group(1)) - 1 if m else 0
        elif raw.startswith("+") and path:
            lineno += 1
            yield path, lineno, raw[1:]


def scan_diff(diff: str, names: list[str]) -> list[str]:
    found = [f"{p}: {why}" for p in names for why in judge_path(p)]
    found += [f"{p}:{n}: {why}" for p, n, t in added_lines(diff) for why in judge_line(p, t)]
    return found


def scan_tree(root: Path) -> list[str]:
    found = []
    for p in git(["ls-files"], root).splitlines():
        found += [f"{p}: {why}" for why in judge_path(p)]
        f = root / p
        if p in EXEMPT or f.suffix.lower() not in TEXT_EXT or not f.is_file() or f.stat().st_size > MAX_BYTES:
            continue
        for n, line in enumerate(f.read_text(errors="replace").splitlines(), 1):
            found += [f"{p}:{n}: {why}" for why in judge_line(p, line)]
    return found


def scan_history(root: Path) -> list[str]:
    seen, found = set(), []
    names = git(["log", "--all", "--name-only", "--format=%h"], root)
    sha = None
    for ln in names.splitlines():
        if re.fullmatch(r"[0-9a-f]{7,}", ln):
            sha = ln
        elif ln.strip():
            for why in judge_path(ln):
                if (ln, why) not in seen:
                    seen.add((ln, why))
                    found.append(f"{sha} {ln}: {why}")
    diff = git(["log", "--all", "-p", "-U0", "--format=@@commit %h"], root)
    sha = "?"
    path, lineno = None, 0
    for raw in diff.splitlines():
        if raw.startswith("@@commit "):
            sha = raw.split()[1]
        elif raw.startswith("+++ "):
            path = raw[6:] if raw.startswith("+++ b/") else None
        elif raw.startswith("@@"):
            m = re.search(r"\+(\d+)", raw)
            lineno = int(m.group(1)) - 1 if m else 0
        elif raw.startswith("+") and path:
            lineno += 1
            for why in judge_line(path, raw[1:]):
                if (path, why) not in seen:
                    seen.add((path, why))
                    found.append(f"{sha} {path}:{lineno}: {why}")
    return found


def run(mode: str, root: Path, arg: str | None = None) -> tuple[int, list[str]]:
    try:
        if not (root / ".git").exists() and git(["rev-parse", "--git-dir"], root) == "":
            raise CannotRun("not a git repository")
        if mode == "--staged":
            names = git(["diff", "--cached", "--name-only", "--diff-filter=ACMR"], root).splitlines()
            found = scan_diff(git(["diff", "--cached", "-U0", "--diff-filter=ACMR"], root), names)
        elif mode == "--range":
            if not arg:
                raise CannotRun("--range needs BASE..HEAD")
            names = git(["diff", "--name-only", "--diff-filter=ACMR", arg], root).splitlines()
            found = scan_diff(git(["diff", "-U0", "--diff-filter=ACMR", arg], root), names)
        elif mode == "--tree":
            found = scan_tree(root)
        elif mode == "--history":
            found = scan_history(root)
        else:
            raise CannotRun("unknown mode")
    except CannotRun as exc:
        return 2, [f"COULD NOT RUN: {exc}"]
    return (1 if found else 0), found


# -- selftest: a temporary repository with planted defects, so the guard is shown to catch and to spare ---


def _sh(cwd: Path, *a: str) -> None:
    subprocess.run(a, cwd=cwd, check=True, capture_output=True,
                   env={**os.environ, "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@t", "GIT_COMMITTER_NAME": "t",
                        "GIT_COMMITTER_EMAIL": "t@t", "GIT_CONFIG_GLOBAL": "/dev/null", "GIT_CONFIG_SYSTEM": "/dev/null"})


def selftest() -> int:
    # Git hands a hook variables that outrank the folder a git call runs in. A push from a linked worktree sets
    # an absolute GIT_DIR, so every init, add, commit and scan below used to act on the real repository. Dropped
    # for this whole process, which covers _sh and run() alike. The real scans keep them on purpose: a partial
    # commit is staged in the index that GIT_INDEX_FILE names.
    for name in git(["rev-parse", "--local-env-vars"], Path.cwd()).split():
        os.environ.pop(name, None)
    bad = []
    checks = [0]

    def case(name, files: dict[str, str], expect: int, mode="--staged", must: str | None = None):
        checks[0] += 1
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            _sh(root, "git", "init", "-q")
            _sh(root, "git", "commit", "-q", "--allow-empty", "-m", "base")
            for rel, text in files.items():
                (root / rel).parent.mkdir(parents=True, exist_ok=True)
                (root / rel).write_text(text)
                _sh(root, "git", "add", rel)
            arg = None
            if mode in ("--tree", "--history", "--range"):
                _sh(root, "git", "commit", "-q", "-m", "x")
                arg = "HEAD~1..HEAD" if mode == "--range" else None
            code, found = run(mode, root, arg)
            if code != expect or (must and not any(must in f for f in found)):
                bad.append(f"{name}: exit {code} expected {expect}; {found[:2]}")

    case("clean file passes", {"app/x.py": "print('hi')\n"}, 0)
    case("deck path caught", {"docs/deck-q4.md": "slides\n"}, 1, must="*deck*")
    case("claims path caught", {"docs/claims.md": "rows\n"}, 1, must="*claims*")
    case("competitor path caught", {"docs/the-competitors.md": "x\n"}, 1, must="*competitor*")
    case("internal dir caught", {"docs/internal/notes.md": "x\n"}, 1, must="docs/internal/")
    case("backlog caught", {"BACKLOG.md": "x\n"}, 1, must="BACKLOG")
    case("compliance dir caught", {"docs/compliance/gdpr.md": "x\n"}, 1, must="docs/compliance/")
    case("legal dir caught", {"docs/legal/dpa-template.md": "x\n"}, 1, must="docs/legal/")
    case("no-ai-generated-deploys caught", {"docs/no-ai-generated-deploys.md": "x\n"}, 1, must="no-ai-generated-deploys")
    case("a file merely named legal is spared", {"docs/legal.md": "# Licence summary\n"}, 0)
    case("home path in code caught", {"app/y.py": "P = '/Users/someone/x'\n"}, 1, must="home directory")
    case("linux home path caught", {"docs/a.md": "see /home/someone/x\n"}, 1, must="home directory")
    case("marker in docs caught", {"docs/a.md": "status: NEVER CHECKED\n"}, 1, must="NEVER CHECKED")
    case("lowercase 'no customers' in docs caught", {"README.md": "we have no customers\n"}, 1, must="no customers")
    case("marker in a code comment is spared", {"app/z.py": "# recorded as NEVER CHECKED\n"}, 0)
    case("ordinary docs spared", {"docs/b.md": "# Merchant onboarding\n"}, 0)
    case("tree mode catches too", {"docs/deck.md": "x\n"}, 1, mode="--tree")
    case("range mode catches too", {"docs/claims.md": "x\n"}, 1, mode="--range")
    case("history mode catches too", {"docs/competitors.md": "x\n"}, 1, mode="--history")
    with tempfile.TemporaryDirectory() as d:
        checks[0] += 1
        code, _ = run("--tree", Path(d))
        if code != 2:
            bad.append(f"not a repo must exit 2, got {code}")
    checks[0] += 1
    code, _ = run("--range", Path.cwd(), None)
    if code != 2:
        bad.append("--range without an argument must exit 2")
    for b in bad:
        print("SELFTEST FAIL:", b)
    print(f"selftest: {'FAIL' if bad else 'ok'} ({checks[0] - len(bad)}/{checks[0]} cases)")
    return 1 if bad else 0


def main(argv: list[str]) -> int:
    if not argv or argv[0] in ("-h", "--help"):
        print(__doc__)
        return 2
    if argv[0] == "--selftest":
        return selftest()
    code, found = run(argv[0], Path.cwd(), argv[1] if len(argv) > 1 else None)
    for f in found:
        print(("  " if code == 1 else "") + f)
    print({0: "public-repo guard: clean", 1: f"public-repo guard: {len(found)} finding(s). See REPO_RULES.md.",
           2: "public-repo guard: nothing was checked."}[code])
    return code


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
