#!/usr/bin/env python3
# Copyright (c) 2026 Ivan Skachek (github.com/IvanSFlowGit)
# PolyForm Noncommercial License 1.0.0 - see LICENSE and NOTICE.
# Commercial use requires a separate licence from the author.
"""Read "N of M failures had no advice code" for a date range, from data already stored.

    scripts/advice_code_rate.py --since 2026-12-07 [--until 2026-12-31] [--db LEDGER] [--audit-db AUDIT]
    scripts/advice_code_rate.py --selftest

N: ``charge_advice_code_missing`` audit events (app/stripe_map.py writes one per failed-payment event
with no advice code). M: ``invoice.payment_failed`` rows in the ledger's ``events`` table (one per
delivered event, deduplicated at the webhook). Both are counted per event, so they are the same kind
of thing. Both files are opened read-only and nothing is written.

``--since`` is required, with no default: the meter only exists from the day it was deployed, and a
range that starts earlier would count failures it could not have metered as having an advice code.
Dates are UTC days, both ends inclusive. Counts cover every tenant in the ledger, because audit events
carry no tenant.

Exit codes, three states: 0 a count (or "no failures in range"), 1 the counts contradict each other
(more missing than received, so no ratio is trustworthy), 2 could not run and NOTHING is stated: a
zero never comes from a failed read.
"""

from __future__ import annotations

import argparse
import os
import sqlite3
import sys
import tempfile
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from urllib.parse import quote

MISSING_EVENT = "charge_advice_code_missing"
FAILED_EVENT_TYPE = "invoice.payment_failed"


class CannotRun(RuntimeError):
    pass


def _open_ro(path: str, what: str) -> sqlite3.Connection:
    p = Path(path)
    if not p.is_file():
        raise CannotRun(f"{what}: no such file")
    try:
        return sqlite3.connect(f"file:{quote(str(p.resolve()))}?mode=ro", uri=True)
    except sqlite3.Error as exc:
        raise CannotRun(f"{what}: {type(exc).__name__}") from exc


def _count(path: str, what: str, sql: str, params: tuple) -> int:
    conn = _open_ro(path, what)
    try:
        row = conn.execute(sql, params).fetchone()
    except sqlite3.Error as exc:
        raise CannotRun(f"{what}: {type(exc).__name__}: {exc}") from exc
    finally:
        conn.close()
    if row is None or not isinstance(row[0], int):
        raise CannotRun(f"{what}: unreadable count")
    return row[0]


def _day(text: str, flag: str) -> date:
    try:
        return date.fromisoformat(text)
    except (TypeError, ValueError) as exc:
        raise CannotRun(f"{flag} must be a date like 2026-12-07") from exc


def measure(db: str, audit_db: str, since: str, until: str) -> dict:
    """The two counts for the range. Raises CannotRun; never returns a partial answer."""
    a, b = _day(since, "--since"), _day(until, "--until")
    if b < a:
        raise CannotRun("--until is before --since")
    lo = datetime(a.year, a.month, a.day, tzinfo=UTC).isoformat(timespec="seconds")
    nxt = b + timedelta(days=1)
    hi = datetime(nxt.year, nxt.month, nxt.day, tzinfo=UTC).isoformat(timespec="seconds")
    received = _count(
        db, "ledger",
        "SELECT COUNT(*) FROM events WHERE event_type = ? AND received_at >= ? AND received_at < ?",
        (FAILED_EVENT_TYPE, lo, hi))
    missing = _count(
        audit_db, "audit log",
        "SELECT COUNT(*) FROM audit_events WHERE event = ? AND ts >= ? AND ts < ?",
        (MISSING_EVENT, lo, hi))
    return {"received": received, "missing": missing, "since": a.isoformat(), "until": b.isoformat()}


def report(m: dict) -> tuple[int, str]:
    span = f"{m['since']} to {m['until']}"
    if m["received"] == 0:
        return 0, f"{span}: no failures received in range, so there is nothing to count and no rate."
    if m["missing"] > m["received"]:
        return 1, (f"{span}: counts are inconsistent, {m['missing']} missing-advice events against "
                   f"{m['received']} failures received. No ratio is stated.")
    return 0, f"{span}: {m['missing']} of {m['received']} failures had no advice code."


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--since")
    ap.add_argument("--until", default=None, help="default: today (UTC)")
    ap.add_argument("--db", help="ledger path; default PAYPILOT_DB_PATH")
    ap.add_argument("--audit-db", help="audit log path; default PAYPILOT_AUDIT_DB_PATH")
    ap.add_argument("--selftest", action="store_true")
    a = ap.parse_args(argv)
    if a.selftest:
        return selftest()
    try:
        db = a.db or os.getenv("PAYPILOT_DB_PATH")
        audit_db = a.audit_db or os.getenv("PAYPILOT_AUDIT_DB_PATH")
        if not a.since:
            raise CannotRun("--since is required")
        if not db:
            raise CannotRun("no ledger path: pass --db or set PAYPILOT_DB_PATH")
        if not audit_db:
            raise CannotRun("no audit log configured: pass --audit-db or set PAYPILOT_AUDIT_DB_PATH")
        until = a.until or datetime.now(UTC).date().isoformat()
        m = measure(db, audit_db, a.since, until)
    except CannotRun as exc:
        print(f"could not run, nothing was checked: {exc}")
        return 2
    code, text = report(m)
    print(text)
    if code == 0 and m["received"]:
        print("Counts cover every tenant; --since must be on or after the day the meter was deployed.",
              file=sys.stderr)
    return code


def _plant(root: Path, failed: list[str], missing: list[str]) -> tuple[str, str]:
    db, audit = root / "l.db", root / "a.db"
    with sqlite3.connect(db) as c:
        c.execute("CREATE TABLE events (tenant_id TEXT, event_id TEXT, event_type TEXT, "
                  "invoice_id TEXT, received_at TEXT)")
        for i, ts in enumerate(failed):
            c.execute("INSERT INTO events VALUES ('t', ?, ?, NULL, ?)", (f"e{i}", FAILED_EVENT_TYPE, ts))
        c.execute("INSERT INTO events VALUES ('t', 'p', 'invoice.paid', NULL, '2026-12-02T10:00:00+00:00')")
    with sqlite3.connect(audit) as c:
        c.execute("CREATE TABLE audit_events (id INTEGER PRIMARY KEY, ts TEXT, event TEXT)")
        for ts in missing:
            c.execute("INSERT INTO audit_events (ts, event) VALUES (?, ?)", (ts, MISSING_EVENT))
    return str(db), str(audit)


def selftest() -> int:
    bad: list[str] = []
    with tempfile.TemporaryDirectory() as d:
        root = Path(d)
        db, audit = _plant(root, ["2026-12-02T10:00:00+00:00", "2026-12-03T10:00:00+00:00",
                                  "2026-11-01T10:00:00+00:00"], ["2026-12-03T10:00:00.000+00:00"])
        m = measure(db, audit, "2026-12-01", "2026-12-31")
        if (m["missing"], m["received"]) != (1, 2):
            bad.append(f"count: expected 1 of 2 in range, got {m}")
        if report(m) != (0, "2026-12-01 to 2026-12-31: 1 of 2 failures had no advice code."):
            bad.append("report text")
        if report({"received": 0, "missing": 0, "since": "a", "until": "b"})[0] != 0:
            bad.append("empty range must be exit 0 with no rate")
        if report({"received": 1, "missing": 2, "since": "a", "until": "b"})[0] != 1:
            bad.append("more missing than received must be a finding")
        try:
            measure(db, str(root / "gone.db"), "2026-12-01", "2026-12-31")
            bad.append("an unreadable audit log must raise CannotRun, not count zero")
        except CannotRun:
            pass
    for b in bad:
        print("SELFTEST FAIL:", b)
    print(f"selftest: {'FAIL' if bad else 'ok'}")
    return 1 if bad else 0


if __name__ == "__main__":
    sys.exit(main())
