"""How often a failure arrives with no Stripe advice code, read from data already stored.

Numerator: the ``charge_advice_code_missing`` audit events (one per failed-payment event, no invoice
id). Denominator: the ``invoice.payment_failed`` events the webhook recorded in ``events``. Both are
per delivered event and both are deduplicated at the webhook, so the two counts are the same kind of
thing. The script reads both read-only. SYNTHETIC: every row below is planted by the test.
"""

from __future__ import annotations

import importlib.util
import sqlite3
from pathlib import Path

import pytest

from app.audit import AuditEventLog
from app.store import Store

_SPEC = importlib.util.spec_from_file_location(
    "advice_code_rate", Path(__file__).resolve().parents[1] / "scripts" / "advice_code_rate.py")
rate = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(rate)

MISSING = "charge_advice_code_missing"


def _world(tmp_path, failed_at: list[str], missing_at: list[str], other_event_type_at: list[str] = ()):
    db, audit = tmp_path / "ledger.db", tmp_path / "audit.db"
    Store(db)  # creates the schema
    AuditEventLog(audit)
    with sqlite3.connect(db) as c:
        for i, ts in enumerate(failed_at):
            c.execute("INSERT INTO events (tenant_id, event_id, event_type, invoice_id, received_at) "
                      "VALUES ('default', ?, 'invoice.payment_failed', NULL, ?)", (f"evt_f{i}", ts))
        for i, ts in enumerate(other_event_type_at):
            c.execute("INSERT INTO events (tenant_id, event_id, event_type, invoice_id, received_at) "
                      "VALUES ('default', ?, 'invoice.paid', NULL, ?)", (f"evt_p{i}", ts))
    with sqlite3.connect(audit) as c:
        for ts in missing_at:
            c.execute("INSERT INTO audit_events (ts, event, severity, detail, fields) "
                      "VALUES (?, ?, 'info', 'x', '{}')", (ts, MISSING))
    return str(db), str(audit)


def _run(db, audit, *extra, capsys):
    code = rate.main(["--db", db, "--audit-db", audit, "--since", "2026-12-01", "--until", "2026-12-31", *extra])
    return code, capsys.readouterr().out


def test_it_reads_n_of_m_for_the_range_and_ignores_events_outside_it(tmp_path, capsys):
    db, audit = _world(
        tmp_path,
        failed_at=["2026-11-30T10:00:00+00:00", "2026-12-02T10:00:00+00:00", "2026-12-03T10:00:00+00:00",
                   "2026-12-04T10:00:00+00:00", "2027-01-02T10:00:00+00:00"],
        missing_at=["2026-11-30T10:00:00.000+00:00", "2026-12-03T10:00:00.000+00:00"],
        other_event_type_at=["2026-12-02T10:00:00+00:00"],
    )
    code, out = _run(db, audit, capsys=capsys)
    assert code == 0
    assert "1 of 3 failures" in out, out


def test_with_no_failures_it_says_so_and_prints_no_rate(tmp_path, capsys):
    db, audit = _world(tmp_path, failed_at=[], missing_at=[])
    code, out = _run(db, audit, capsys=capsys)
    assert code == 0
    assert "no failures" in out.lower() and "%" not in out and " of " not in out


def test_zero_missing_of_some_is_stated_as_zero_of_m(tmp_path, capsys):
    db, audit = _world(tmp_path, failed_at=["2026-12-02T10:00:00+00:00"], missing_at=[])
    code, out = _run(db, audit, capsys=capsys)
    assert code == 0 and "0 of 1 failures" in out


def test_an_unreadable_audit_log_is_exit_2_never_a_zero(tmp_path, capsys):
    db, _ = _world(tmp_path, failed_at=["2026-12-02T10:00:00+00:00"], missing_at=[])
    code, out = _run(db, str(tmp_path / "does-not-exist.db"), capsys=capsys)
    assert code == 2
    assert " of " not in out, "no count may be printed when the numerator could not be read"


def test_an_unreadable_ledger_is_exit_2(tmp_path, capsys):
    _, audit = _world(tmp_path, failed_at=[], missing_at=[])
    code, out = _run(str(tmp_path / "nope.db"), audit, capsys=capsys)
    assert code == 2 and " of " not in out


def test_no_audit_log_configured_is_exit_2(tmp_path, capsys, monkeypatch):
    monkeypatch.delenv("PAYPILOT_AUDIT_DB_PATH", raising=False)
    db, _ = _world(tmp_path, failed_at=["2026-12-02T10:00:00+00:00"], missing_at=[])
    code = rate.main(["--db", db, "--since", "2026-12-01", "--until", "2026-12-31"])
    assert code == 2
    assert " of " not in capsys.readouterr().out


def test_more_missing_than_failures_is_a_finding_not_a_rate(tmp_path, capsys):
    db, audit = _world(tmp_path, failed_at=["2026-12-02T10:00:00+00:00"],
                       missing_at=["2026-12-02T10:00:00.000+00:00", "2026-12-03T10:00:00.000+00:00"])
    code, out = _run(db, audit, capsys=capsys)
    assert code == 1
    assert "inconsistent" in out.lower()


@pytest.mark.parametrize("args", [[], ["--since", "not-a-date"], ["--since", "2026-12-05", "--until", "2026-12-01"]])
def test_a_missing_or_bad_range_is_exit_2(tmp_path, capsys, args):
    db, audit = _world(tmp_path, failed_at=[], missing_at=[])
    assert rate.main(["--db", db, "--audit-db", audit, *args]) == 2


def test_the_selftest_passes():
    assert rate.main(["--selftest"]) == 0


def test_an_audit_file_that_is_not_the_audit_log_is_exit_2_never_a_zero(tmp_path, capsys):
    db, _ = _world(tmp_path, failed_at=["2026-12-02T10:00:00+00:00"], missing_at=[])
    empty = tmp_path / "empty.db"
    sqlite3.connect(empty).close()  # a valid database with no audit_events table
    code, out = _run(db, str(empty), capsys=capsys)
    assert code == 2 and " of " not in out
    junk = tmp_path / "junk.db"
    junk.write_text("not a database")
    code, out = _run(db, str(junk), capsys=capsys)
    assert code == 2 and " of " not in out
