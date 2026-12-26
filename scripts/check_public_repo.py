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
3. INTERNAL MARKER, in documentation (docs/**, root *.md) and in commit messages: the strings "NEVER CHECKED",
   "no customers", "TODO-customer-facing". Code comments may use the claims-register vocabulary.
4. NAME: a file name that holds a double quote, a backslash or a control character. Git escapes such a name,
   so the guard cannot tell which file it is.

    scripts/check_public_repo.py --staged            pre-commit: staged paths and added lines
    scripts/check_public_repo.py --tree              CI: every tracked file
    scripts/check_public_repo.py --range BASE..HEAD  pre-push, and CI on a PR or push: paths, added lines and message
                                                     of every commit
    scripts/check_public_repo.py --history           every commit ever, for the one-off audit
    scripts/check_public_repo.py --selftest

Exit codes, three states: 0 clean, 1 findings, 2 could not run and NOTHING was checked. A zero from
exit 2 does not exist. Findings print the commit if there is one, the path, the rule and a line number, never the
matched text.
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
# How git writes every patch read below, whatever the user's config and attributes say. Other prefixes, colour, an
# external diff program, a textconv filter, a moved file or a file taken for binary each left the parser with no
# line to check, and no line reads as clean. Added lines start with ">", because after a "+" a line of text that
# starts with "++ " looks like the header that names the next file. --raw names every file, an empty one too. There is
# no --diff-filter, because with one a log skips each commit that adds nothing, and the message of that commit too.
PATCH = ["--raw", "-p", "-U0", "--inter-hunk-context=0", "--src-prefix=a/", "--dst-prefix=b/",
         "--output-indicator-new=>", "--no-color", "--no-ext-diff", "--no-textconv", "--no-renames", "--no-relative",
         "--text"]
# Commit by commit, oldest first: a line that a later commit removes is still in the public history. A merge is
# compared with its first parent, which shows what was written while resolving it. Each line of the message gets a space
# in front, which no line of the patch has, so nothing written in a message can pass for a part of the patch.
LOG = ["log", "--reverse", "--diff-merges=first-parent", "--encoding=UTF-8", "--format=@@commit %h%n%w(0,1,1)%B"]
MESSAGE = "commit message"  # stands where a file has its path


class CannotRun(RuntimeError):
    pass


def git(args: list[str], cwd: Path) -> str:
    """Git's output, whatever the user's config says: names are not escaped, and a log includes the first commit.
    Each commit is read as a push sends it: a clean-up of the history can leave replace refs, which make git show the
    clean commit in place of the old one. Bytes that are not UTF-8 are kept. Split the output at newlines only, because
    splitlines() also cuts at characters that a name can hold, such as U+2028."""
    try:
        r = subprocess.run(["git", "--no-replace-objects", "-c", "core.quotePath=false", "-c", "log.showRoot=true",
                            *args], cwd=cwd, capture_output=True)
    except OSError as exc:
        raise CannotRun(f"git: {exc}") from exc
    if r.returncode != 0:
        raise CannotRun(f"git {' '.join(args[:2])}: {os.fsdecode(r.stderr).strip()[:120]}")
    return os.fsdecode(r.stdout)


def is_doc(path: str) -> bool:
    path = path.lower()
    return path == MESSAGE or path.startswith("docs/") or ("/" not in path and path.endswith(".md"))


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


def added(patch: str):
    """(commit, path, lineno, text) for everything a patch made with PATCH adds: each file, with line number 0, and
    each line. Only a log names the commit, and it gives the lines of its message too."""
    sha, path, lineno = "", None, 0
    for raw in patch.split("\n"):
        if raw.startswith("@@commit "):
            sha, lineno = raw.removeprefix("@@commit ") + " ", 0
        elif raw.startswith(" "):
            lineno += 1
            yield sha, MESSAGE, lineno, sha + raw  # with the commit, so the same words in two messages are two findings
        elif raw.startswith(":"):
            status, _, name = raw.partition("\t")
            if not status.endswith("D"):  # removing a file is always allowed
                yield sha, name, 0, ""
        elif raw.startswith("+++ "):
            # Git ends a name that holds a space with one tab. A tab in the name itself is escaped.
            path = raw[6:].removesuffix("\t") if raw.startswith("+++ b/") else None
        elif raw.startswith("@@"):
            m = re.search(r"\+(\d+)", raw)
            lineno = int(m.group(1)) - 1 if m else 0
        elif raw.startswith(">") and path:
            lineno += 1
            yield sha, path, lineno, raw[1:].replace("\0", "")  # UTF-16 puts a zero byte beside every plain letter


def scan(root: Path, *cmd: str) -> list[str]:
    """Every finding in what this git diff or git log adds. The same line in the same place is one finding, however
    many commits add it."""
    found: dict[tuple[str, str, str], str] = {}
    for sha, path, lineno, text in added(git([*cmd, *PATCH], root)):
        where = f"{path}:{lineno}" if lineno else path
        for why in judge_line(path, text) if lineno else judge_path(path):
            found.setdefault((where, text, why), f"{sha}{where}: {why}")
    return list(found.values())


def run(mode: str, root: Path, arg: str | None = None) -> tuple[int, list[str]]:
    try:
        if not (root / ".git").exists() and git(["rev-parse", "--git-dir"], root) == "":
            raise CannotRun("not a git repository")
        if mode == "--staged":
            found = scan(root, "diff", "--cached")
        elif mode == "--range":
            if ".." not in (arg or ""):  # a single commit would mean all of its history, and not what comes after it
                raise CannotRun("--range needs BASE..HEAD")
            found = scan(root, *LOG, arg)
        elif mode == "--tree":
            # Compared with an empty tree every tracked file is new, so none is skipped for its type or size, and a link
            # is read as text.
            found = scan(root, "diff", git(["hash-object", "-t", "tree", os.devnull], root).strip())
        elif mode == "--history":
            found = scan(root, *LOG, "--all")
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


# What a case plants: text or bytes in a file, a Path that a link points to, or None to remove the file.
Files = dict[str, str | bytes | Path | None]


def selftest() -> int:
    # Git hands a hook variables that outrank the folder a git call runs in. A push from a linked worktree sets
    # an absolute GIT_DIR, so every init, add, commit and scan below used to act on the real repository. Dropped
    # for this whole process, which covers _sh and run() alike. The real scans keep them on purpose: a partial
    # commit is staged in the index that GIT_INDEX_FILE names.
    for name in git(["rev-parse", "--local-env-vars"], Path.cwd()).split():
        os.environ.pop(name, None)
    bad = []
    checks = [0]

    def plant(root: Path, files: Files) -> None:
        for rel, what in files.items():
            f = root / rel
            f.parent.mkdir(parents=True, exist_ok=True)
            f.unlink(missing_ok=True)
            if isinstance(what, Path):
                f.symlink_to(what)
            elif what is not None:
                f.write_bytes(what if isinstance(what, bytes) else what.encode())
            _sh(root, "git", "add", "--", rel)

    def case(name, files: Files, expect: int, mode="--staged", must: str | None = None, config: str = "",
             base: Files | None = None, later: Files | None = None, merge=False, folder=".", message="x"):
        checks[0] += 1
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            _sh(root, "git", "init", "-q")
            plant(root, base or {})
            _sh(root, "git", "commit", "-q", "--allow-empty", "-m", "base")
            _sh(root, "git", "tag", "base")
            if config:
                # The file is named, so a GIT_DIR left by a hook cannot send the setting to a real repository.
                _sh(root, "git", "config", "--file", ".git/config", *config.split("="))
            if merge:  # the files are then written while a merge waits for its commit, so neither parent holds them
                for a in ("checkout -b side", "commit --allow-empty -m side", "checkout -", "merge --no-ff --no-commit side"):
                    _sh(root, "git", *a.split())
            plant(root, files)
            if mode != "--staged":
                _sh(root, "git", "commit", "-q", "--allow-empty", "-m", message)
            if later:
                plant(root, later)
                _sh(root, "git", "commit", "-q", "-m", "later")
            code, found = run(mode, root / folder, "base..HEAD" if mode == "--range" else None)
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
    # Places a leak could stand without being read.
    home, link = "docs/a.md:1: names a home", Path("/Users/someone/x")
    for m in ("--staged", "--range", "--tree", "--history"):
        case(f"UTF-16 text read, {m}", {"docs/a.md": leak.encode("utf-16")}, 1, m, marker)
        case(f"marker in a .MD file caught, {m}", {"docs/A.MD": leak}, 1, m, "docs/A.MD:2: internal marker")
        case(f"link to a home directory caught, {m}", {"docs/a.md": link}, 1, m, home)
        case(f"file swapped for such a link caught, {m}", {"docs/a.md": link}, 1, m, home, base={"docs/a.md": "x\n"})
    case("big-endian UTF-16 text read", {"docs/a.md": leak.encode("utf-16-be")}, 1, must=marker)
    case("clean UTF-16 text spared", {"docs/a.md": "# Merchant onboarding\n".encode("utf-16")}, 0)
    case("marker in README.MD caught", {"README.MD": leak}, 1, must="README.MD:2: internal marker")
    case("marker in any type of file under docs caught", {"docs/a.txt": leak}, 1, must="docs/a.txt:2: internal marker")
    case("link inside the repository spared", {"docs/a.md": Path("b.md")}, 0, "--tree")
    case("text past 2 MB read, --tree", {"docs/a.md": ("x" * 999 + "\n") * 2001 + leak}, 1, "--tree", "docs/a.md:2003: internal marker")
    case("every type of file read, --tree", {"infra/main.tf": leak}, 1, "--tree", "infra/main.tf:1: names a home")
    case("whole tree read from a subfolder", {"docs/b.md": "x\n", "app/x.py": leak}, 1, "--tree", "app/x.py:1: names a home",
         config="diff.relative=true", folder="docs")
    case("the same leak in two files is two findings", {"docs/a.md": leak, "docs/b.md": leak}, 1, must="docs/b.md:2: internal marker")
    case("text that a later commit removes caught", {"docs/a.md": leak}, 1, "--range", marker, later={"docs/a.md": None})
    case("name that a later commit removes caught", {"docs/deck.md": "x\n"}, 1, "--range", "*deck*", later={"docs/deck.md": None})
    for m in ("--range", "--history"):
        case(f"text written while resolving a merge caught, {m}", {"docs/a.md": leak}, 1, m, marker, merge=True)
        case(f"name made while resolving a merge caught, {m}", {"docs/deck.md": ""}, 1, m, "*deck*", merge=True)
    for m in ("--staged", "--range"):
        case(f"removing a forbidden file allowed, {m}", {"docs/deck.md": None}, 0, m, base={"docs/deck.md": leak})
    for m in ("--range", "--history"):
        case(f"home path in a commit message caught, {m}", {}, 1, m, "commit message:3: names a home", message="x\n\n" + leak)
        case(f"marker in a commit message caught, {m}", {}, 1, m, "commit message:4: internal marker", message="x\n\n" + leak)
        case(f"message of a merge read, {m}", {}, 1, m, "commit message:1: names a home", message=leak, merge=True)
    case("ordinary commit message spared", {"docs/a.md": "x\n"}, 0, "--range", message="Merchant onboarding: first draft")
    case("message line that looks like a patch read", {}, 1, "--range", "commit message:1: names a home", message=":" + leak)
    case("i18n.logOutputEncoding hides nothing", {}, 1, "--range", "commit message:1: names a home",
         "i18n.logOutputEncoding=UTF-16", message=leak)
    with tempfile.TemporaryDirectory() as d:
        checks[0] += 1
        code, _ = run("--tree", Path(d))
        if code != 2:
            bad.append(f"not a repo must exit 2, got {code}")
    for arg in (None, "HEAD"):
        checks[0] += 1
        code, _ = run("--range", Path.cwd(), arg)
        if code != 2:
            bad.append(f"--range with {arg} for BASE..HEAD must exit 2, got {code}")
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
