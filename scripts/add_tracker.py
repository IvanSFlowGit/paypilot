#!/usr/bin/env python3
"""Add the first-party analytics tag to the public pages, once.

Usage: python3 scripts/add_tracker.py <umami-website-id> [--host stats.failedpaymenthelper.com]

The website id is the UUID Umami shows for this site. It is validated, never defaulted,
because a tag with a made-up id would report nothing while looking installed. The host
must sit on this product's own domain. Re-running changes nothing.
"""
from __future__ import annotations

import re
import sys
from pathlib import Path

STATIC = Path(__file__).resolve().parents[1] / "app" / "static"
PAGES = ("index.html", "ach-returns.html", "billing-update.html", "card-agent.html", "wholesale.html", "pricing.html", "wholesale-ar-demo/index.html")
UUID = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$")
HOST = re.compile(r"^[a-z0-9-]+\.failedpaymenthelper\.com$")
MARK = "data-website-id="


def tag(host: str, site_id: str) -> str:
    return f'<script defer src="https://{host}/script.js" data-website-id="{site_id}"></script>\n'


def apply(static: Path, host: str, site_id: str) -> dict[str, str]:
    if not UUID.match(site_id):
        raise ValueError("website id is not a UUID")
    if not HOST.match(host):
        raise ValueError("host must be a subdomain of failedpaymenthelper.com")
    out: dict[str, str] = {}
    for name in PAGES:
        path = static / name
        if not path.is_file():
            out[name] = "missing"
            continue
        text = path.read_text(encoding="utf-8")
        if MARK in text:
            out[name] = "already"
            continue
        if text.count("</head>") != 1:
            out[name] = "no single </head>"
            continue
        path.write_text(text.replace("</head>", tag(host, site_id) + "</head>"), encoding="utf-8")
        out[name] = "added"
    return out


def main(argv: list[str]) -> int:
    args = [a for a in argv if not a.startswith("--")]
    host = "stats.failedpaymenthelper.com"
    if "--host" in argv:
        host = argv[argv.index("--host") + 1]
        args = [a for a in args if a != host]
    if len(args) != 1:
        print(__doc__)
        return 2
    try:
        result = apply(STATIC, host, args[0])
    except ValueError as exc:
        print(f"refused: {exc}")
        return 2
    for name, state in result.items():
        print(f"{name}: {state}")
    return 1 if any(v not in ("added", "already") for v in result.values()) else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
