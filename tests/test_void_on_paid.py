"""A payment that lands while a request is pending voids the request.

Before this, ``invoice.paid`` closed the invoice but left the approval PENDING:
the emailed link was only refused when somebody tapped it, and a Gmail or IMAP
draft stayed in Drafts, one Send away from dunning a customer who had paid.
"""

from __future__ import annotations

import pytest

from app import approval, gmail_drafts, loop, stripe_client
from tests.test_gmail_drafts import APPROVER, CUSTOMER, PORTAL, FakeGmail, _event

PAID = {
    "id": "evt_paid_in_1", "type": "invoice.paid",
    "data": {"object": {"object": "invoice", "id": "in_1", "customer": "cus_XYZ",
                        "amount_paid": 4900, "currency": "eur"}},
}


@pytest.fixture
def setup(monkeypatch):
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)
    import app.ingest as ingest_module

    monkeypatch.setattr(ingest_module, "_retriever", None)
    monkeypatch.setenv("PAYPILOT_APPROVAL_MODE", "gmail")
    monkeypatch.setenv("PAYPILOT_SEND_EMAIL", "1")
    monkeypatch.setenv("RESEND_API_KEY", "re_test")
    monkeypatch.setenv("PAYPILOT_ALLOWED_RECIPIENTS", CUSTOMER)
    monkeypatch.setenv("PAYPILOT_APPROVER_EMAILS", APPROVER)
    monkeypatch.setenv("PAYPILOT_SEND_COOLDOWN_HOURS", "0")
    monkeypatch.setenv("PAYPILOT_GOOGLE_CLIENT_ID", "cid")
    monkeypatch.setenv("PAYPILOT_GOOGLE_CLIENT_SECRET", "csecret")
    monkeypatch.setenv("PAYPILOT_GMAIL_REFRESH_TOKEN", "rtoken")
    monkeypatch.setattr(stripe_client, "create_portal_session", lambda cid, *_a, **_k: PORTAL)

    class _Resp:
        status_code = 200
        content = b"{}"

        @staticmethod
        def json():
            return {"id": "rs_ok"}

    monkeypatch.setattr("httpx.post", lambda url, json=None, **k: _Resp())
    fake = FakeGmail()
    gmail_drafts.set_client(fake)
    yield fake
    gmail_drafts.set_client(None)


def test_paid_voids_the_pending_approval_and_deletes_the_draft(setup, isolated_store):
    fake = setup
    loop.handle_payment_failed(_event(), isolated_store)
    assert isolated_store.approvals_for("in_1")[0]["status"] == approval.A_PENDING
    assert fake.drafts

    loop.handle_recovery(PAID, isolated_store)

    row = isolated_store.approvals_for("in_1")[0]
    assert row["status"] != approval.A_PENDING, "a paid invoice must not keep an open request"
    assert row["error"] == "invoice_paid"
    assert fake.deleted == ["r1"] and fake.drafts == {}, "the draft must not stay sendable"


def test_paid_leaves_other_invoices_alone(setup, isolated_store):
    loop.handle_payment_failed(_event("in_1"), isolated_store)
    loop.handle_payment_failed(_event("in_2"), isolated_store)

    loop.handle_recovery(PAID, isolated_store)

    assert isolated_store.approvals_for("in_2")[0]["status"] == approval.A_PENDING


def test_a_draft_delete_failure_still_voids_the_row(setup, isolated_store):
    fake = setup
    loop.handle_payment_failed(_event(), isolated_store)

    def boom(_id):
        raise gmail_drafts.GmailError("delete_draft_http_500")

    fake.delete_draft = boom
    loop.handle_recovery(PAID, isolated_store)

    assert isolated_store.approvals_for("in_1")[0]["status"] != approval.A_PENDING
