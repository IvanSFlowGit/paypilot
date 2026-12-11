"""The pay link rides on the invoice row: validated, optional, never invented, never echoed."""

from __future__ import annotations

import importlib.util
from datetime import date
from pathlib import Path

import pytest

from app import invoice_chase as chase
from app import invoice_csv as ic
from app import invoice_source as inv

SALT = "test-salt-not-a-secret"
LINK = "https://pay.example.test/inv/abc"
MAP = {"invoice_no": "Number", "customer": "Client", "amount": "Total", "due": "Due date",
       "currency": "Cur", "status": "State", "pay_link": "Payment page"}
SMAP = {"unpaid": "open"}
HEAD = "Number,Client,Total,Due date,Cur,State,Payment page\n"


def run(text, **kw):
    return ic.import_invoices(text, column_map=kw.pop("column_map", MAP), salt=SALT, status_map=SMAP, **kw)


def test_a_mapped_column_gives_each_record_its_own_link():
    res = run(HEAD + f"INV-1,Acme Ltd,583.26,2026-09-30,usd,unpaid,{LINK}\n")
    assert res.records[0].pay_link == LINK and not res.rejects


def test_an_empty_cell_is_no_link_not_a_rejection():
    res = run(HEAD + "INV-1,Acme Ltd,583.26,2026-09-30,usd,unpaid,\n")
    assert res.records[0].pay_link is None and not res.rejects


def test_a_file_without_the_column_still_imports():
    m = {k: v for k, v in MAP.items() if k != "pay_link"}
    res = run("Number,Client,Total,Due date,Cur,State\nINV-1,Acme Ltd,583.26,2026-09-30,usd,unpaid\n", column_map=m)
    assert res.records[0].pay_link is None


@pytest.mark.parametrize("bad", [
    "http://pay.example.test/x", "javascript:alert(1)", "https://", "https://user:pw@pay.example.test/x",
    "https://pay.example.test/a b", "https://pay.example.test/<x>", "ftp://pay.example.test/x",
    "https://pay.example.test/" + "a" * 2100,
])
def test_a_bad_link_rejects_that_row_by_line_and_the_count_still_conserves(bad):
    res = run(HEAD + f"INV-1,Acme Ltd,583.26,2026-09-30,usd,unpaid,\"{bad}\"\n"
                     f"INV-2,Beta Ltd,10.00,2026-09-30,usd,unpaid,{LINK}\n")
    assert [r.invoice_no for r in res.records] == ["INV-2"]
    assert res.rejects[0].line == 2 and res.rejects[0].reason.startswith("pay_link:")
    assert bad[:20] not in res.rejects[0].reason or bad.startswith("https://pay.example.test/")
    assert res.total == len(res.records) + len(res.rejects) == 2


def test_the_link_is_not_in_the_record_repr():
    rec = run(HEAD + f"INV-1,Acme Ltd,583.26,2026-09-30,usd,unpaid,{LINK}\n").records[0]
    assert LINK not in repr(rec)


def _rec(link):
    return inv.InvoiceRecord("csv", "1", "INV-1", "0123456789abcdef", 58326, "usd", "open",
                             due=date(2026, 9, 30), pay_link=link)


def test_the_chase_uses_the_row_link_unless_one_is_given():
    assert chase.link_for(_rec(LINK)) == LINK
    assert chase.link_for(_rec(LINK), "https://other.example.test/z") == "https://other.example.test/z"


def test_an_invoice_with_no_link_anywhere_is_refused_not_drafted():
    with pytest.raises(ValueError, match="no pay link"):
        chase.link_for(_rec(None))
    with pytest.raises(ValueError, match="no pay link"):
        chase.request_approval_for(_rec(None), "reminder", recipient="a@example.test", greeting="Sam", store=None)


def _cli():
    path = Path(__file__).resolve().parents[1] / "scripts" / "invoice_chase.py"
    spec = importlib.util.spec_from_file_location("invoice_chase_cli", path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


ARGS = ["--invoice-no", "INV-1", "--today", "2026-10-02", "--greeting", "Sam",
        "--map", "invoice_no=Number", "--map", "customer=Client", "--map", "amount=Total",
        "--map", "due=Due date", "--map", "currency=Cur", "--map", "status=State",
        "--map", "pay_link=Payment page", "--status-map", "unpaid=open",
        "--consequence", "The account goes on hold."]


def test_the_cli_drafts_from_the_csv_row_with_the_rows_own_link(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("PAYPILOT_CUSTOMER_SALT", SALT)
    f = tmp_path / "export.csv"
    f.write_text(HEAD + f"INV-1,Acme Ltd,583.26,2026-09-30,usd,unpaid,{LINK}\n")
    rc = _cli().main(["--csv", str(f), *ARGS])
    out = capsys.readouterr().out
    assert rc == 0 and LINK in out and "583.26" in out and "Acme" not in out


def test_the_cli_refuses_a_row_with_no_link_and_names_the_fix(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("PAYPILOT_CUSTOMER_SALT", SALT)
    f = tmp_path / "export.csv"
    f.write_text(HEAD + "INV-1,Acme Ltd,583.26,2026-09-30,usd,unpaid,\n")
    rc = _cli().main(["--csv", str(f), *ARGS])
    assert rc == 2 and "no pay link" in capsys.readouterr().err


def test_an_explicit_link_overrides_a_missing_one(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("PAYPILOT_CUSTOMER_SALT", SALT)
    f = tmp_path / "export.csv"
    f.write_text(HEAD + "INV-1,Acme Ltd,583.26,2026-09-30,usd,unpaid,\n")
    rc = _cli().main(["--csv", str(f), *ARGS, "--link", LINK])
    assert rc == 0 and LINK in capsys.readouterr().out


def test_the_cli_refuses_amount_flags_beside_a_csv(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("PAYPILOT_CUSTOMER_SALT", SALT)
    f = tmp_path / "export.csv"
    f.write_text(HEAD + f"INV-1,Acme Ltd,583.26,2026-09-30,usd,unpaid,{LINK}\n")
    assert _cli().main(["--csv", str(f), *ARGS, "--amount", "1.00"]) == 2


def test_the_manual_path_still_needs_its_flags(capsys):
    assert _cli().main(["--invoice-no", "INV-1", "--today", "2026-10-02", "--greeting", "Sam"]) == 2


def _report():
    path = Path(__file__).resolve().parents[1] / "scripts" / "invoice_link_report.py"
    spec = importlib.util.spec_from_file_location("invoice_link_report", path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


REPORT_ARGS = ["--today", "2026-10-02", "--map", "invoice_no=Number", "--map", "customer=Client",
               "--map", "amount=Total", "--map", "due=Due date", "--map", "currency=Cur",
               "--map", "status=State", "--map", "pay_link=Payment page", "--status-map", "unpaid=open"]


def _run_report(tmp_path, monkeypatch, rows):
    import io
    monkeypatch.setenv("PAYPILOT_CUSTOMER_SALT", SALT)
    f = tmp_path / "export.csv"
    f.write_text(HEAD + rows)
    buf = io.StringIO()
    rc = _report().main(["--csv", str(f), *REPORT_ARGS], out=buf)
    return rc, buf.getvalue()


def test_the_link_report_shows_the_host_only_and_exits_clean_when_every_row_has_one(tmp_path, monkeypatch):
    rc, out = _run_report(tmp_path, monkeypatch,
                          "INV-1,Acme Ltd,583.26,2026-09-30,usd,unpaid,https://pay.example.test/inv/SECRET-TOKEN\n")
    assert rc == 0 and "pay.example.test" in out
    assert "SECRET-TOKEN" not in out and "Acme" not in out and "overdue_1_7" in out


def test_the_link_report_flags_missing_and_rejected_rows_and_exits_one(tmp_path, monkeypatch):
    rc, out = _run_report(tmp_path, monkeypatch,
                          "INV-1,Acme Ltd,583.26,2026-09-30,usd,unpaid,\n"
                          "INV-2,Beta Ltd,10.00,2026-09-30,usd,unpaid,http://pay.example.test/x\n")
    assert rc == 1 and "1 missing" not in out.split("links:")[0]
    assert "0 with a link, 1 missing" in out and "reject line 3: pay_link:" in out


def test_the_link_report_says_not_run_when_the_file_cannot_be_read(tmp_path, monkeypatch):
    import io
    monkeypatch.setenv("PAYPILOT_CUSTOMER_SALT", SALT)
    buf = io.StringIO()
    rc = _report().main(["--csv", str(tmp_path / "missing.csv"), *REPORT_ARGS], out=buf)
    assert rc == 2 and "NOT RUN" in buf.getvalue() and "Nothing was measured" in buf.getvalue()
