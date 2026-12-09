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
    client as _upstream_client,  # noqa: F401  (imported fixture, wrapped below)
)
from tests.test_approval import (
    mail as _upstream_mail,  # noqa: F401  (imported fixture, wrapped below)
)


@pytest.fixture(name="mail")
def _mail(_upstream_mail):  # noqa: F811
    return _upstream_mail


@pytest.fixture(name="client")
def _client(_upstream_client):  # noqa: F811
    return _upstream_client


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


# -- B2: what the approver SEES when the live re-read finds the invoice closed -----------------------------
_FORM = {"content-type": "application/x-www-form-urlencoded"}


@pytest.mark.parametrize(("status", "plain"), [
    ("paid", "already paid"),
    ("void", "already cancelled"),
    ("uncollectible", "already closed"),
])
def test_the_approver_is_told_plainly_the_invoice_is_closed_and_nothing_was_sent(
        mail, isolated_store, client, monkeypatch, status, plain):
    """SYNTHETIC Stripe. The page must name the fact, not the generic 'situation changed'."""
    loop.handle_payment_failed(_event(), isolated_store)
    _, aid, token = _approval_link(mail)
    _stripe_says(monkeypatch, status)

    r = client.post(f"/approve/{aid}", content=f"t={token}&action=approve", headers=_FORM)

    assert r.status_code == 200
    assert plain in r.text.lower(), f"page must say the invoice is {plain}"
    assert "nothing was sent" in r.text.lower()
    assert "the situation changed" not in r.text, "the generic notice hides the actual reason"
    assert _customer_mails(mail) == []


def test_a_blocked_outcome_for_any_other_reason_keeps_the_generic_notice(
        mail, isolated_store, client, monkeypatch):
    """The specific wording is for closed invoices only; other blocks must not be mislabelled 'paid'."""
    loop.handle_payment_failed(_event(), isolated_store)
    _, aid, token = _approval_link(mail)
    monkeypatch.setattr(approval, "_recheck_before_sending", lambda *_a, **_k: "suppressed_since_request")

    r = client.post(f"/approve/{aid}", content=f"t={token}&action=approve", headers=_FORM)

    assert "the situation changed" in r.text
    assert "already paid" not in r.text.lower()


def test_notice_for_maps_every_closed_status_and_nothing_else():
    for status in sorted(stripe_client.CLOSED_INVOICE_STATUSES):
        n = approval.notice_for({"outcome": "blocked", "reason": f"invoice_{status}_at_stripe"})
        assert "Nothing was sent" in n and "situation changed" not in n, status
    assert approval.notice_for({"outcome": "blocked", "reason": "x"}) == approval.OUTCOME_NOTICE["blocked"]
    assert approval.notice_for({"outcome": "sent"}) == approval.OUTCOME_NOTICE["sent"]
    assert approval.notice_for({"outcome": "never_heard_of_it"}) == "Done"


def test_an_invoice_paid_after_the_read_and_before_the_send_is_mailed_once_then_closed_by_the_webhook(
        mail, isolated_store, monkeypatch):
    """KNOWN RESIDUAL WINDOW, pinned so it is stated rather than assumed away.

    The status read happens immediately before the send but is not part of it: a payment that lands in
    between cannot be seen. The cost is one stale "update your card" email, never a charge. The
    ``invoice.paid`` webhook then closes the invoice as recovered and nothing further is sent. SYNTHETIC:
    Stripe's read is faked to flip to ``paid`` the moment it has answered ``open``.
    """
    loop.handle_payment_failed(_event(), isolated_store)
    _, aid, token = _approval_link(mail)
    fake = _stripe_says(monkeypatch, "open")
    inner = fake.Invoice.retrieve

    def read_then_get_paid(invoice_id, **kw):
        answer = inner(invoice_id, **kw)
        fake.Invoice.behaviour = "paid"
        return answer

    monkeypatch.setattr(fake.Invoice, "retrieve", read_then_get_paid)

    result = approval.decide(aid, token, "approve", isolated_store)

    assert result["outcome"] == "sent", "the window is real: the read said open, so the mail goes"
    assert len(_customer_mails(mail)) == 1
    assert fake.Invoice.calls == ["in_1"], "one read, not two"

    paid = {"id": "evt_paid_late", "type": "invoice.paid",
            "data": {"object": {"object": "invoice", "id": "in_1", "customer": "cus_XYZ",
                                "amount_paid": 4900, "currency": "eur"}}}
    loop.handle_event(paid, isolated_store)

    assert isolated_store.get_failure("in_1")["state"] == "recovered"
    assert len(_customer_mails(mail)) == 1, "the late webhook closes it and sends nothing more"


def test_a_second_approve_tap_after_the_invoice_is_paid_sends_nothing(mail, isolated_store, monkeypatch):
    """The other half of the window: once Stripe reports paid, a repeat tap cannot mail the customer."""
    loop.handle_payment_failed(_event(), isolated_store)
    _, aid, token = _approval_link(mail)
    _stripe_says(monkeypatch, "open")
    assert approval.decide(aid, token, "approve", isolated_store)["outcome"] == "sent"
    _stripe_says(monkeypatch, "paid")

    again = approval.decide(aid, token, "approve", isolated_store)

    assert again["ok"] is False
    assert len(_customer_mails(mail)) == 1
