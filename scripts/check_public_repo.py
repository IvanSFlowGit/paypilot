#!/usr/bin/env python3
# Copyright (c) 2026 Ivan Skachek (github.com/IvanSFlowGit)
# PolyForm Noncommercial License 1.0.0 - see LICENSE and NOTICE.
# Commercial use requires a separate licence from the author.
"""Keep this public repository free of internal material. See REPO_RULES.md.

Four rules, all refusing:

1. PATH: a file whose path matches docs/internal/, docs/compliance/, docs/legal/, *deck*, *claims*,
   *competitor*, BACKLOG*, *licence-draft*, *support-plan* or *no-ai-generated-deploys* does not belong here. Strategy, decks, audits and commercial
   drafts live in the private paypilot-internal repository.
2. HOME PATH: a line that names a home directory (/Users/<name>, /home/<name>, C:\\Users\\<name>).
3. INTERNAL MARKER, in documentation only (docs/**, root *.md): the strings "NEVER CHECKED",
   "no customers", "TODO-customer-facing". Code comments may use the claims-register vocabulary.
4. NAME: a file name that holds a double quote, a backslash or a control character. Git escapes such a name,
   so the guard cannot tell which file it is.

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
# How git writes every patch read below, whatever the user's config and attributes say. Other prefixes, colour, an
# external diff program, a textconv filter, a moved file or a file taken for binary each left the parser with no
# line to check, and no line reads as clean. Added lines start with ">", because after a "+" a line of text that
# starts with "++ " looks like the header that names the next file.
PATCH = ["-p", "-U0", "--inter-hunk-context=0", "--src-prefix=a/", "--dst-prefix=b/", "--output-indicator-new=>",
         "--no-color", "--no-ext-diff", "--no-textconv", "--no-renames", "--text"]


class CannotRun(RuntimeError):
    pass


def git(args: list[str], cwd: Path) -> str:
    """Git's output, whatever the user's config says: names are not escaped, and a log includes the first commit.
    It is decoded so that every name still opens its file. Split it at newlines only, because splitlines() also cuts
    at characters that a name can hold, such as U+2028."""
    try:
        r = subprocess.run(["git", "-c", "core.quotePath=false", "-c", "log.showRoot=true", *args], cwd=cwd,
                           capture_output=True)
    except OSError as exc:
        raise CannotRun(f"git: {exc}") from exc
    if r.returncode != 0:
        raise CannotRun(f"git {' '.join(args[:2])}: {os.fsdecode(r.stderr).strip()[:120]}")
    return os.fsdecode(r.stdout)


def is_doc(path: str) -> bool:
    return path.endswith(".md") and (path.startswith("docs/") or "/" not in path)


def judge_path(path: str) -> list[str]:
    if path in EXEMPT:
        return []
    out = [f"path matches {name}" for name, rx in PATH_RULES if rx.search(path)]
    if path.startswith('"'):
        out.append("name holds a double quote, a backslash or a control character, rename the file")
    return out


def judge_line(path: str, line: str) -> list[str]:
    if path in EXEMPT:
        return []
    out = []
    if HOME_PATH.search(line):
        out.append("names a home directory")
    if is_doc(path):
        out += [f"internal marker {name}" for name, rx in MARKERS if rx.search(line)]
    return out


def added_lines(patch: str):
    """(commit, path, lineno, text) for every added line in a patch made with PATCH. Only a log names the commit."""
    sha, path, lineno = "?", None, 0
    for raw in patch.split("\n"):
        if raw.startswith("@@commit "):
            sha = raw.split()[1]
        elif raw.startswith("+++ "):
            # Git ends a name that holds a space with one tab. A tab in the name itself is escaped.
            path = raw[6:].removesuffix("\t") if raw.startswith("+++ b/") else None
        elif raw.startswith("@@"):
            m = re.search(r"\+(\d+)", raw)
            lineno = int(m.group(1)) - 1 if m else 0
        elif raw.startswith(">") and path:
            lineno += 1
            yield sha, path, lineno, raw[1:]


def scan_diff(diff: str, names: list[str]) -> list[str]:
    found = [f"{p}: {why}" for p in names for why in judge_path(p)]
    found += [f"{p}:{n}: {why}" for _, p, n, t in added_lines(diff) for why in judge_line(p, t)]
    return found


def scan_tree(root: Path) -> list[str]:
    found = []
    for p in git(["ls-files"], root).split("\n"):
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
    for ln in names.split("\n"):
        if re.fullmatch(r"[0-9a-f]{7,}", ln):
            sha = ln
        elif ln.strip():
            for why in judge_path(ln):
                if (ln, why) not in seen:
                    seen.add((ln, why))
                    found.append(f"{sha} {ln}: {why}")
    for sha, path, lineno, text in added_lines(git(["log", "--all", *PATCH, "--format=@@commit %h"], root)):
        for why in judge_line(path, text):
            if (path, why) not in seen:
                seen.add((path, why))
                found.append(f"{sha} {path}:{lineno}: {why}")
    return found


def run(mode: str, root: Path, arg: str | None = None) -> tuple[int, list[str]]:
    try:
        if not (root / ".git").exists() and git(["rev-parse", "--git-dir"], root) == "":
            raise CannotRun("not a git repository")
        if mode == "--staged":
            names = git(["diff", "--cached", "--name-only", "--diff-filter=ACMR"], root).split("\n")
            found = scan_diff(git(["diff", "--cached", *PATCH, "--diff-filter=ACMR"], root), names)
        elif mode == "--range":
            if not arg:
                raise CannotRun("--range needs BASE..HEAD")
            names = git(["diff", "--name-only", "--diff-filter=ACMR", arg], root).split("\n")
            found = scan_diff(git(["diff", *PATCH, "--diff-filter=ACMR", arg], root), names)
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

    def plant(root: Path, files: dict[str, str | None]) -> None:
        for rel, text in files.items():
            (root / rel).parent.mkdir(parents=True, exist_ok=True)
            if text is None:
                (root / rel).unlink()
            else:
                (root / rel).write_text(text)
            _sh(root, "git", "add", "--", rel)

    def case(name, files: dict[str, str | None], expect: int, mode="--staged", must: str | None = None,
             config: str = "", base: dict[str, str | None] | None = None):
        checks[0] += 1
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            _sh(root, "git", "init", "-q")
            plant(root, base or {})
            _sh(root, "git", "commit", "-q", "--allow-empty", "-m", "base")
            if config:
                # The file is named, so a GIT_DIR left by a hook cannot send the setting to a real repository.
                _sh(root, "git", "config", "--file", ".git/config", *config.split("="))
            plant(root, files)
            arg = None
            if mode in ("--tree", "--history", "--range"):
                _sh(root, "git", "commit", "-q", "--allow-empty", "-m", "x")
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
    # File names, git settings and text that used to hide lines from the guard.
    leak, marker = "see /Users/someone/x\nstatus: NEVER CHECKED\n", "docs/a.md:2: internal marker"
    for m in ("--staged", "--range", "--tree", "--history"):
        case(f"Cyrillic name read, {m}", {"docs/план.md": leak}, 1, m, "docs/план.md:2: internal marker")
        case(f"clean Cyrillic name spared, {m}", {"docs/план.md": "# Merchant onboarding\n"}, 0, m)
        case(f"name with a double quote refused, {m}", {'docs/a"b.md': "x\n"}, 1, m, "rename the file")
    for m in ("--staged", "--range", "--history"):
        case(f"marker under a name with a space caught, {m}", {"docs/my plan.md": "status: NEVER CHECKED\n"}, 1, m,
             "docs/my plan.md:1: internal marker")
        case(f"diff.noprefix hides nothing, {m}", {"docs/a.md": leak}, 1, m, marker, "diff.noprefix=true")
    for setting in ("diff.mnemonicPrefix=true", "color.ui=always", "diff.external=true", "core.bigFileThreshold=1"):
        case(f"{setting} hides nothing", {"docs/a.md": leak}, 1, must=marker, config=setting)
    case("log.showRoot=false hides nothing", {}, 1, "--history", marker, "log.showRoot=false", {"docs/a.md": leak})
    case("diff.interHunkContext keeps the line number", {"docs/a.md": "x\na\nb\n" + leak}, 1,
         must="docs/a.md:5: internal marker", config="diff.interHunkContext=9", base={"docs/a.md": "a\nb\n"})
    case("textconv filter hides nothing", {".gitattributes": "*.md diff=x\n", "docs/a.md": leak}, 1, must=marker,
         config="diff.x.textconv=true")
    case("file marked -diff read", {".gitattributes": "*.md -diff\n", "docs/a.md": leak}, 1, must=marker)
    case("file moved into docs read", {"notes/a.md": None, "docs/a.md": leak}, 1, must=marker, base={"notes/a.md": leak})
    case("line that starts with ++ hides nothing", {"docs/a.md": "++ x\n" + leak}, 1, must="docs/a.md:3: internal marker")
    case("bare carriage return hides nothing", {"docs/a.md": "x\rsee /Users/someone/x\n"}, 1, must="docs/a.md:1: names a home")
    case("name with U+2028 read", {"docs/a\u2028b.md": leak}, 1, "--tree", "docs/a\u2028b.md:2: internal marker")
    case("name with a backslash refused", {"docs/a\\b.md": "x\n"}, 1, must="rename the file")
    case("name with a control character refused", {"docs/a\tb.md": "x\n"}, 1, must="rename the file")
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
    sys.stdout.reconfigure(errors="backslashreplace")  # a name this terminal cannot show must not stop the report
    sys.exit(main(sys.argv[1:]))
