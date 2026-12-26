# Repository rules

This repository is public and prospect-facing. Anyone can read every file and every commit.

**Lives here:** code, tests, and documentation a merchant or prospect should read (how it works, how to
integrate it, how it is deployed, what it refuses to do).

**Does not live here:** strategy, decks, investor or grant material, competitor analysis, the claims
register, the backlog, self-assessments, audits, and commercial or support-plan drafts. Those live in the
private `paypilot-internal` repository.

**Never in a commit:** a credential, a personal or home-directory path, a client's name, or an internal
status marker (the exact strings are listed in `scripts/check_public_repo.py`).

## How it is enforced

- `.githooks/pre-commit` runs gitleaks over the staged diff and `scripts/check_public_repo.py --staged`.
  Enable the hooks once per clone with `git config core.hooksPath .githooks`.
- `.githooks/pre-push` runs both checks on every commit that a push would add, before anything is public.
- `.github/workflows/public-repo-guard.yml` runs the same checks on every pull request and every push to
  main, and the existing `security` workflow scans the full history for secrets.
- On a pull request or a push the guard reads every commit and its message, not only the result. Text that one commit
  adds and a later one removes is still in the public history, so it is refused.
- A file name with a double quote, a backslash or a control character is refused. Git escapes such a name, so the
  guard cannot tell which file it is reading.
- A check that cannot run refuses. Nothing here reports clean on a tool that did not execute.

Git history is permanent: a file removed in a later commit is still public. If something internal is
committed, tell the owner before doing anything else, because removing it needs a history rewrite.
