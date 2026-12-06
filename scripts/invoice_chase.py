#!/usr/bin/env python3
# Copyright (c) 2026 Ivan Skachek (github.com/IvanSFlowGit)
# PolyForm Noncommercial License 1.0.0 - see LICENSE and NOTICE.
# Commercial use requires a separate licence from the author.
"""Decide which reminder step is due for ONE invoice, print the exact draft, and optionally ask the approver.

    PAYPILOT_CUSTOMER_SALT=... scripts/invoice_chase.py --invoice-no INV-7 --amount 583.26 --currency usd \\
        --due 2026-12-12 --today 2026-12-09 --greeting Sam --link https://pay.example/abc \\
        [--sent reminder] [--consequence "One sentence for the notice."] [--deadline 2027-01-09] \\
        [--recipient payer@example.com --request-approval]

By default this reads the flags, prints the decision and the drafted email, and sends and writes nothing.
``--request-approval`` opens a human approval through app.approval: the configured approver gets the exact
text and presses send or skip. The payer is mailed nothing from here. The address and the greeting exist
only for that call and are never stored in the invoice record.

Exit codes: 0 decided (and drafted or asked), 1 nothing is due, 2 the input was refused and nothing was decided.
"""

from __future__ import annotations

import argparse
import os
import sys
from datetime import date
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from app import invoice_chase as chase  # noqa: E402
from app import invoice_source as inv  # noqa: E402
from app.invoice_rules import InvoiceFacts  # noqa: E402


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--invoice-no", required=True)
    ap.add_argument("--amount", required=True, help="decimal string, e.g. 583.26")
    ap.add_argument("--currency", required=True)
    ap.add_argument("--due", required=True)
    ap.add_argument("--today", required=True, help="the clock is always passed in")
    ap.add_argument("--status", default="open")
    ap.add_argument("--sent", action="append", default=[], choices=chase.STEP_NAMES)
    ap.add_argument("--replied", action="store_true", help="the payer has replied: ends the sequence")
    ap.add_argument("--disputed", action="store_true")
    ap.add_argument("--vulnerable", action="store_true")
    ap.add_argument("--in-flight", action="store_true")
    ap.add_argument("--greeting", required=True)
    ap.add_argument("--link", required=True)
    ap.add_argument("--consequence")
    ap.add_argument("--deadline", help="the payment date named in the final step; yours, never computed")
    ap.add_argument("--recipient")
    ap.add_argument("--request-approval", action="store_true")
    a = ap.parse_args(argv)
    salt = os.environ.get("PAYPILOT_CUSTOMER_SALT", "")
    try:
        cur = a.currency.lower()
        record = inv.InvoiceRecord(
            source="manual", source_id=a.invoice_no, invoice_no=a.invoice_no,
            customer_ref=inv.make_customer_ref(a.invoice_no, salt),
            amount_minor=inv.parse_minor(a.amount, cur), currency=cur, status=a.status,
            due=inv.parse_date(a.due),
        )
        facts = InvoiceFacts(replies_received=1 if a.replied else None, disputed=a.disputed,
                             vulnerable=a.vulnerable, money_in_flight=a.in_flight)
        decision = chase.decide(record, facts, date.fromisoformat(a.today), frozenset(a.sent))
        print(f"decision: step={decision.step} rule={decision.rule_id} date={decision.send_on}")
        if decision.step is None:
            return 1
        deadline = inv.parse_date(a.deadline) if a.deadline else None
        subject, body = chase.compose(decision.step, record, greeting=a.greeting, link=a.link,
                                      consequence=a.consequence,
                                      deadline=deadline if decision.step == "final" else None)
    except (inv.InvoiceError, ValueError) as exc:
        print(f"REFUSED: {exc}", file=sys.stderr)
        return 2
    print(f"\nSubject: {subject}\n\n{body}\n")
    if not a.request_approval:
        print("(draft only: nothing sent, nothing stored)")
        return 0
    if not a.recipient:
        print("REFUSED: --request-approval needs --recipient", file=sys.stderr)
        return 2
    from app.store import get_store

    result = chase.request_approval_for(record, decision.step, recipient=a.recipient, greeting=a.greeting,
                                        link=a.link, store=get_store(), consequence=a.consequence,
                                        deadline=deadline if decision.step == "final" else None)
    print(f"approval: {result.get('status')}" + (f" ({result.get('error')})" if result.get("error") else ""))
    return 0 if result.get("status") == "pending_approval" else 2


if __name__ == "__main__":
    sys.exit(main())
