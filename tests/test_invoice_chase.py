"""Two-step invoice reminder plan: dates and flags, no model, nothing sent without a person."""

from __future__ import annotations

from datetime import date

import pytest

from app import invoice_chase as chase
from app import invoice_source as inv
from app import mailer
from app.invoice_rules import InvoiceFacts
from app.store import get_store

SALT = "test-salt-not-a-secret"
DUE = date(2026, 12, 12)
LINK = "https://pay.example.test/inv/abc"
APPROVER = "owner@merchant.test"
RECIPIENT = "payer@client.test"
BASE = "https://pay.merchant.test"


def rec(status="open", due=DUE, amount=58326, currency="usd"):
    return inv.InvoiceRecord(
        source="csv", source_id="r1", invoice_no="INV-1",
        customer_ref=inv.make_customer_ref("Synthetic Payer", SALT),
        amount_minor=amount, currency=currency, status=status, due=due,
    )


def d(today, facts=None, sent=(), **kw):
    return chase.decide(rec(**kw), facts or InvoiceFacts(), today, frozenset(sent))


# -- the schedule ------------------------------------------------------------


def test_nothing_before_the_reminder_date():
    r = d(date(2026, 12, 8))
    assert (r.step, r.rule_id, r.send_on) == (None, "not_yet", date(2026, 12, 9))


def test_reminder_is_due_three_days_before():
    assert d(date(2026, 12, 9)).step == "reminder"


def test_reminder_not_repeated_once_sent():
    r = d(date(2026, 12, 10), sent=("reminder",))
    assert (r.step, r.rule_id) == (None, "wait_step_sent")


def test_notice_is_due_on_the_due_date():
    assert d(date(2026, 12, 12), sent=("reminder",)).step == "notice"


def test_a_missed_reminder_is_superseded_not_sent_late_beside_the_notice():
    assert d(date(2026, 12, 12)).step == "notice"


def test_nothing_is_ever_scheduled_after_the_notice():
    r = d(date(2026, 12, 20), sent=("reminder", "notice"))
    assert r.step is None


def test_unknown_sent_step_is_refused():
    with pytest.raises(ValueError):
        d(date(2026, 12, 9), sent=("daily",))


# -- what stops or holds it --------------------------------------------------


@pytest.mark.parametrize("status,rule", [("paid", "stop_closed"), ("cancelled", "stop_closed"),
                                          ("processing", "hold_status_unknown"), ("unknown", "hold_status_unknown")])
def test_status_stops_or_holds(status, rule):
    assert d(date(2026, 12, 12), status=status).rule_id == rule


def test_a_reply_ends_the_sequence():
    r = d(date(2026, 12, 12), InvoiceFacts(replies_received=1))
    assert (r.step, r.rule_id) == (None, "stop_replied")


def test_untracked_replies_do_not_stop_it():
    assert d(date(2026, 12, 12), InvoiceFacts(replies_received=None)).step == "notice"


@pytest.mark.parametrize("facts,rule", [
    (InvoiceFacts(disputed=True), "hold_disputed"),
    (InvoiceFacts(vulnerable=True), "hold_vulnerable"),
    (InvoiceFacts(money_in_flight=True), "hold_money_in_flight"),
])
def test_holds_beat_the_calendar(facts, rule):
    r = d(date(2026, 12, 12), facts)
    assert (r.step, r.rule_id) == (None, rule)


def test_no_due_date_is_a_hold_never_on_time():
    assert d(date(2026, 12, 12), due=None).rule_id == "hold_no_due_date"


# -- the words ---------------------------------------------------------------


def test_money_from_minor_units():
    assert chase.money(rec()) == "$583.26"
    assert chase.money(rec(amount=5, currency="eur")) == "EUR 0.05"
    assert chase.money(rec(amount=100_000_00, currency="usd")) == "$100,000.00"
    assert chase.money(rec(currency="tzs")) == "583.26 TZS"


def test_reminder_wording_is_the_planned_wording():
    subject, body = chase.compose("reminder", rec(), greeting="Sam", link=LINK)
    assert subject == "Reminder: $583.26 due on 12 December"
    assert body == ("Hi Sam,\n\nJust a reminder that the balance of $583.26 is due on 12 December.\n\n"
                    f"You can pay here: {LINK}")


def test_notice_carries_the_operators_sentence_and_the_link():
    subject, body = chase.compose("notice", rec(), greeting="Sam", link=LINK,
                                  consequence="The site stays offline until the balance is paid.")
    assert subject.startswith("Last reminder: ")
    assert "due today. The site stays offline until the balance is paid." in body
    assert body.endswith(LINK)


def test_a_missing_full_stop_is_added_never_left_off():
    _, body = chase.compose("notice", rec(), greeting="Sam", link=LINK, consequence="The site comes back once it is paid")
    assert "once it is paid.\n\nYou can pay here" in body
    _, body = chase.compose("notice", rec(), greeting="Sam", link=LINK, consequence="Paid already?")
    assert "Paid already?\n\n" in body


@pytest.mark.parametrize("kw", [
    dict(greeting="", link=LINK), dict(greeting="a\nb", link=LINK), dict(greeting="Sam", link="http://x.test"),
])
def test_bad_inputs_refused(kw):
    with pytest.raises(ValueError):
        chase.compose("reminder", rec(), **kw)


def test_notice_without_a_consequence_is_refused():
    with pytest.raises(ValueError):
        chase.compose("notice", rec(), greeting="Sam", link=LINK)
    with pytest.raises(ValueError):
        chase.compose("notice", rec(), greeting="Sam", link=LINK, consequence="x" * 241)


def test_the_record_never_holds_a_name_or_address():
    r = rec()
    flat = repr(r)
    assert "Synthetic Payer" not in flat and "@" not in flat


# -- nothing reaches the payer without a person -----------------------------


class _Resp:
    status_code = 200
    content = b"{}"

    @staticmethod
    def json():
        return {"id": "rs_ok"}


def test_a_step_asks_the_approver_and_mails_the_payer_nothing(monkeypatch):
    monkeypatch.setenv("PAYPILOT_SEND_EMAIL", "1")
    monkeypatch.setenv("RESEND_API_KEY", "re_test")
    monkeypatch.setenv("PAYPILOT_ALLOWED_RECIPIENTS", RECIPIENT)
    monkeypatch.setenv("PAYPILOT_APPROVER_EMAILS", APPROVER)
    monkeypatch.setenv("PAYPILOT_PUBLIC_BASE_URL", BASE)
    sent: list[dict] = []
    monkeypatch.setattr("httpx.post", lambda url, json=None, headers=None, timeout=None: (sent.append(json), _Resp())[1])
    assert mailer is not None
    out = chase.request_approval_for(rec(), "reminder", recipient=RECIPIENT, greeting="Sam",
                                     link=LINK, store=get_store())
    assert out["status"] == "pending_approval"
    assert sent, "the approver should have been asked"
    assert all(RECIPIENT not in p["to"] for p in sent), "the payer must receive nothing yet"
    assert any(APPROVER in p["to"] for p in sent)
