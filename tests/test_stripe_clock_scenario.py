"""The Stripe test-clock scenario as a test: a card that declines on charge, then a retry that
succeeds while an approval is still pending.

The scenario itself lives in ``scripts/demo_loop.py`` (``renew_and_fail`` and
``customer_fixes_card_and_pays``) so the demo and this test cannot drift apart.

Two runs of the same assertions:

* offline, against the thin fake Stripe from ``test_demo_loop`` (always runs),
* live, against Stripe TEST mode (only when ``PAYPILOT_LIVE_STRIPE=1`` and the key is ``sk_test_``).
  It creates a customer, subscription and test clock in the sandbox account; delete the clock after.
"""

from __future__ import annotations

import os

import pytest

from app import approval, loop
from tests.test_demo_loop import _fake_stripe, _load_script

APPROVER = "owner@merchant.test"


def _drive(stripe, store, monkeypatch, email):
    demo = _load_script()
    monkeypatch.setenv("PAYPILOT_SEND_EMAIL", "1")
    monkeypatch.setenv("RESEND_API_KEY", "re_test")
    monkeypatch.setenv("PAYPILOT_ALLOWED_RECIPIENTS", email)
    monkeypatch.setenv("PAYPILOT_APPROVER_EMAILS", APPROVER)
    monkeypatch.setenv("PAYPILOT_PUBLIC_BASE_URL", "https://pay.merchant.test")
    monkeypatch.setenv("PAYPILOT_SEND_COOLDOWN_HOURS", "0")
    monkeypatch.delenv("PAYPILOT_APPROVAL_MODE", raising=False)  # default: a human approves

    class _Resp:
        status_code = 200
        content = b"{}"

        @staticmethod
        def json():
            return {"id": "rs_ok"}

    monkeypatch.setattr("httpx.post", lambda *a, **k: _Resp())

    clock, customer, failed = demo.renew_and_fail(stripe, email=email, amount=4900, currency="eur")
    event = demo._latest_event(stripe, "invoice.payment_failed", failed.id)
    failure = loop.handle_event(event, store)
    invoice_id = failed.id
    assert failure["delivery"]["status"] == "pending_approval", failure
    assert store.approvals_for(invoice_id)[0]["status"] == approval.A_PENDING

    demo.customer_fixes_card_and_pays(stripe, customer, failed)
    paid_event = demo._latest_event(stripe, "invoice.paid", invoice_id)
    closed = loop.handle_event(paid_event, store)
    return invoice_id, closed


def test_a_retry_that_succeeds_voids_the_pending_approval(isolated_store, monkeypatch):
    invoice_id, closed = _drive(_fake_stripe({}), isolated_store, monkeypatch, "demo@mine.test")

    assert closed["state"] == "recovered"
    row = isolated_store.approvals_for(invoice_id)[0]
    assert row["status"] != approval.A_PENDING and row["error"] == "invoice_paid"


# The autouse fixture in conftest.py deletes these from the environment before every test, so they
# are captured at import time and put back inside the live test.
_LIVE_KEY = os.getenv("STRIPE_API_KEY") or ""
_LIVE_EMAIL = os.getenv("PAYPILOT_DEMO_EMAIL") or ""


@pytest.mark.skipif(
    os.getenv("PAYPILOT_LIVE_STRIPE") != "1"
    or not _LIVE_KEY.startswith(("sk_test_", "rk_test_"))
    or not _LIVE_EMAIL,
    reason="live Stripe test-mode run: set PAYPILOT_LIVE_STRIPE=1, a sk_test_ STRIPE_API_KEY and PAYPILOT_DEMO_EMAIL",
)
def test_live_test_clock_retry_voids_the_pending_approval(isolated_store, monkeypatch):
    monkeypatch.setenv("STRIPE_API_KEY", _LIVE_KEY)
    demo = _load_script()
    stripe = demo._require_test_mode()
    email = _LIVE_EMAIL
    invoice_id, closed = _drive(stripe, isolated_store, monkeypatch, email)

    assert closed["state"] == "recovered"
    assert isolated_store.approvals_for(invoice_id)[0]["status"] != approval.A_PENDING
