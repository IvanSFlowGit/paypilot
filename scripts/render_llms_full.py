#!/usr/bin/env python3
"""Write app/static/llms-full.txt: llms.txt plus the full ACH decision table.

Answer engines that read llms-full.txt get the table itself rather than a link
to it. Both halves are existing files, so this holds no text of its own.
"""
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
LLMS = ROOT / "app" / "static" / "llms.txt"
DOC = ROOT / "docs" / "ach-return-decisions.md"
OUT = ROOT / "app" / "static" / "llms-full.txt"


def rendered() -> str:
    return (
        LLMS.read_text(encoding="utf-8").rstrip("\n")
        + "\n\n---\n\n"
        + DOC.read_text(encoding="utf-8").rstrip("\n")
        + "\n"
    )


if __name__ == "__main__":
    OUT.write_text(rendered(), encoding="utf-8")
    print(f"wrote {OUT.relative_to(ROOT)} ({len(rendered())} chars)")
