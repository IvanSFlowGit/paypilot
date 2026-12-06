"""The invoice is re-read from Stripe at the moment of approval, immediately before the send.

A retry can succeed while the "update your card" email waits for a person to approve it. The
``invoice.paid`` webhook voids the request (tests/test_void_on_paid.py), but a webhook can be late or
lost, and the window between the tap and the send is the last place to catch it. Stripe is faked at the
``get_stripe`` seam; no network.
"""

from __future__ import annotations

import pytest

from app import approval, loop, stripe_client
from tests.test_approval import _approval_link, _customer_mails, _event
from tests.test_approval import (
    mail as _upstream_mail,  # noqa: F401  (imported fixture, wrapped below)
)


@pytest.fixture(name="mail")
def _mail(_upstream_mail):  # noqa: F811
    return _upstream_mail


class _Invoice:
    def __init__(self, behaviour):
        self.behaviour = behaviour
        self.calls: list[str] = []

    def retrieve(self, invoice_id, **_kw):
        self.calls.append(invoice_id)
        if isinstance(self.behaviour, Exception):
            raise self.behaviour
        return {"id": invoice_id, "status": self.behaviour}


class _FakeStripe:
    def __init__(self, behaviour):
        self.Invoice = _Invoice(behaviour)


def _stripe_says(monkeypatch, behaviour) -> _FakeStripe:
    fake = _FakeStripe(behaviour)
    monkeypatch.setattr(stripe_client, "get_stripe", lambda *_a, **_k: fake)
    return fake


def _request_and_approve(mail, store):
    loop.handle_payment_failed(_event(), store)
    _, aid, token = _approval_link(mail)
    return aid, approval.decide(aid, token, "approve", store), token


@pytest.mark.parametrize("status", ["paid", "void", "uncollectible"])
def test_an_invoice_closed_at_stripe_is_cancelled_with_its_reason_and_nothing_is_sent(
        mail, isolated_store, monkeypatch, status):
    """SYNTHETIC: Stripe's invoice read is faked. The local store still says the invoice is failed."""
    loop.handle_payment_failed(_event(), isolated_store)
    _, aid, token = _approval_link(mail)
    _stripe_says(monkeypatch, status)

    result = approval.decide(aid, token, "approve", isolated_store)

    assert result["outcome"] == "blocked" and result["reason"] == f"invoice_{status}_at_stripe"
    assert _customer_mails(mail) == [], "the customer must not be mailed about a closed invoice"
    row = isolated_store.approvals_for("in_1")[0]
    assert row["status"] == approval.A_BLOCKED
    assert row["error"] == f"invoice_{status}_at_stripe", "a terminal state must say why"


def test_a_still_open_invoice_is_sent_as_before(mail, isolated_store, monkeypatch):
    loop.handle_payment_failed(_event(), isolated_store)
    _, aid, token = _approval_link(mail)
    fake = _stripe_says(monkeypatch, "open")

    result = approval.decide(aid, token, "approve", isolated_store)

    assert result["outcome"] == "sent"
    assert len(_customer_mails(mail)) == 1
    assert fake.Invoice.calls == ["in_1"], "exactly one read, of this invoice"


def test_a_failed_status_read_holds_the_send_visibly_and_it_can_be_retried(
        mail, isolated_store, monkeypatch):
    loop.handle_payment_failed(_event(), isolated_store)
    _, aid, token = _approval_link(mail)
    _stripe_says(monkeypatch, RuntimeError("stripe unreachable"))

    result = approval.decide(aid, token, "approve", isolated_store)

    assert result["outcome"] == "held" and result["reason"] == "invoice_status_unreadable"
    assert result["ok"] is False
    assert _customer_mails(mail) == [], "unreadable status must never fall through to a send"
    row = isolated_store.approvals_for("in_1")[0]
    assert row["status"] == approval.A_PENDING, "held, not dropped and not left half-approved"
    assert row["error"] == "invoice_status_unreadable", "the hold is visible on the row"
    assert "held" in approval.OUTCOME_NOTICE and "Nothing was sent" in approval.OUTCOME_NOTICE["held"]

    _stripe_says(monkeypatch, "open")
    retry = approval.decide(aid, token, "approve", isolated_store)
    assert retry["outcome"] == "sent" and len(_customer_mails(mail)) == 1


@pytest.mark.parametrize("odd", ["draft", "", None, "something_new"])
def test_a_status_that_is_not_plainly_open_is_held_not_sent(mail, isolated_store, monkeypatch, odd):
    loop.handle_payment_failed(_event(), isolated_store)
    _, aid, token = _approval_link(mail)
    _stripe_says(monkeypatch, odd)

    result = approval.decide(aid, token, "approve", isolated_store)

    assert result["outcome"] == "held"
    assert _customer_mails(mail) == []


def test_without_a_stripe_key_the_live_read_is_skipped_and_local_checks_still_apply(
        mail, isolated_store, monkeypatch):
    """The keyless demo has nothing to read. It must not hold every request forever."""
    monkeypatch.setattr(stripe_client, "get_stripe", lambda *_a, **_k: None)
    loop.handle_payment_failed(_event(), isolated_store)
    _, aid, token = _approval_link(mail)

    assert approval.decide(aid, token, "approve", isolated_store)["outcome"] == "sent"
