"""Charges with no advice code are counted, not silently routed.

``_extract_advice_code`` returns "" when Stripe sent none, and the decline code
then decides. That is correct routing and an invisible rate: nothing said how
many failures were decided without Stripe's own instruction.
"""

from __future__ import annotations

from app import stripe_map
from app.audit import AuditEventLog, reset_audit_log


def _event(advice=None, invoice_id="in_1"):
    err = {"decline_code": "expired_card"}
    if advice:
        err["advice_code"] = advice
    return {"id": f"evt_{invoice_id}", "type": "invoice.payment_failed",
            "data": {"object": {"object": "invoice", "id": invoice_id, "customer": "cus_X",
                                "amount_due": 4900, "currency": "eur", "attempt_count": 1,
                                "payment_intent": {"last_payment_error": err}}}}


def test_a_failure_with_no_advice_code_is_metered(tmp_path):
    log = AuditEventLog(tmp_path / "audit.db")
    reset_audit_log(log)
    try:
        stripe_map.stripe_event_to_failure(_event(advice=None, invoice_id="in_a"))
        stripe_map.stripe_event_to_failure(_event(advice=None, invoice_id="in_b"))
        assert log.count(event="charge_advice_code_missing") == 2
        rows = log.query(event="charge_advice_code_missing")
        assert "in_a" not in rows[0]["detail"], "a meter, not an invoice trail"
    finally:
        reset_audit_log(None)


def test_a_failure_with_an_advice_code_is_not_counted_missing(tmp_path):
    log = AuditEventLog(tmp_path / "audit.db")
    reset_audit_log(log)
    try:
        stripe_map.stripe_event_to_failure(_event(advice="do_not_try_again"))
        assert log.count(event="charge_advice_code_missing") == 0
    finally:
        reset_audit_log(None)


def test_metering_never_changes_the_row(tmp_path):
    reset_audit_log(AuditEventLog(tmp_path / "audit.db"))
    try:
        row = stripe_map.stripe_event_to_failure(_event(advice=None))
        assert row["failure_code"] == "card_expired" and row["invoice_id"] == "in_1"
    finally:
        reset_audit_log(None)
