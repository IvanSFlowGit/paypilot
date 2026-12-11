#!/usr/bin/env python3
# Copyright (c) 2026 Ivan Skachek (github.com/IvanSFlowGit)
# PolyForm Noncommercial License 1.0.0 - see LICENSE and NOTICE.
# Commercial use requires a separate licence from the author.
"""Before any follow-up is opened: which invoices in a CSV have a usable pay link, and which do not.

    PAYPILOT_CUSTOMER_SALT=... scripts/invoice_link_report.py --csv /abs/path/export.csv \\
        --map invoice_no=Number --map customer=Client --map amount=Total --map due="Due date" \\
        --map pay_link="Payment page" --map currency=Cur --map status=State --status-map unpaid=open \\
        [--today 2026-12-09]

Prints one line per accepted invoice: number, due date, how late it is, and the HOST of its link (never the
whole link, which may carry a payer token), or MISSING. Rejected rows are listed by line number and field,
never by cell value. It sends and writes nothing, and it does not open the link, so it cannot say that the page
exists, shows the right amount or needs no login.

Exit codes, three states: 0 every accepted row has a link and no row was rejected, 1 the report printed with
gaps, 2 the file could not be read and NOTHING was measured.
"""

from __future__ import annotations

import argparse
import os
import sys
from datetime import date
from pathlib import Path
from urllib.parse import urlsplit

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from app.invoice_csv import ImportRefused, import_invoices  # noqa: E402
from app.invoice_source import bucket, parse_date  # noqa: E402

MAX_BYTES = 5_000_000
MAX_LINES = 200


def _pairs(items: list[str], what: str) -> dict[str, str]:
    out: dict[str, str] = {}
    for item in items or []:
        if "=" not in item:
            raise ValueError(f"{what}: expected name=value")
        k, v = item.split("=", 1)
        out[k.strip()] = v.strip()
    return out


def _read(path: str) -> str:
    p = Path(path)
    if not p.is_absolute() or not p.is_file():
        raise ValueError("path: give the absolute path of a file")
    if p.stat().st_size > MAX_BYTES:
        raise ValueError("path: larger than the cap")
    return p.read_text(encoding="utf-8")


def main(argv: list[str] | None = None, *, out=None) -> int:
    out = out or sys.stdout
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--csv", required=True)
    ap.add_argument("--map", action="append", default=[])
    ap.add_argument("--status-map", action="append", default=[])
    ap.add_argument("--default-currency")
    ap.add_argument("--date-format")
    ap.add_argument("--today")
    a = ap.parse_args(argv)
    try:
        salt = os.environ.get("PAYPILOT_CUSTOMER_SALT", "")
        if not salt:
            raise ValueError("salt: set PAYPILOT_CUSTOMER_SALT, there is no default")
        today = parse_date(a.today) if a.today else date.today()
        res = import_invoices(
            _read(a.csv), column_map=_pairs(a.map, "--map"), salt=salt,
            default_currency=a.default_currency, status_map=_pairs(a.status_map, "--status-map"),
            date_format=a.date_format,
        )
    except (ImportRefused, ValueError) as exc:
        print(f"NOT RUN: {exc}", file=out)
        print("Nothing was measured.", file=out)
        return 2

    with_link = sum(1 for r in res.records if r.pay_link)
    missing = len(res.records) - with_link
    print(f"subject: {Path(a.csv).resolve()}", file=out)
    print(f"as of: {today.isoformat()}", file=out)
    print(f"rows: {res.total} read, {len(res.records)} accepted, {len(res.rejects)} rejected", file=out)
    print(f"links: {with_link} with a link, {missing} missing", file=out)
    for r in res.records[:MAX_LINES]:
        host = urlsplit(r.pay_link).hostname if r.pay_link else "MISSING"
        print(f"  {r.invoice_no:<20} due {r.due or 'none'}  {bucket(r, today):<16} {host}", file=out)
    if len(res.records) > MAX_LINES:
        print(f"  ... {len(res.records) - MAX_LINES} more accepted rows not shown", file=out)
    for rj in res.rejects[:MAX_LINES]:
        print(f"  reject line {rj.line}: {rj.reason}", file=out)
    print("dry run: nothing was sent or written, and no link was opened.", file=out)
    return 0 if not missing and not res.rejects else 1


if __name__ == "__main__":
    sys.exit(main())
