"""A weekend approval waits for Monday 09:00 in the payer's timezone, then sends with the same checks."""

from datetime import UTC, datetime, timedelta

import pytest

from app import approval, send_window
from app import invoice_chase as chase
from app import store as store_mod
from app.store import get_store
from tests.test_invoice_chase import APPROVER, BASE, LINK, RECIPIENT, _Resp, rec

SATURDAY = datetime(2026, 12, 12, 16, 0, tzinfo=UTC)
MONDAY_0900_DAR = datetime(2026, 12, 14, 6, 0, tzinfo=UTC)


def test_weekdays_send_now_and_weekends_wait_for_the_payers_monday():
    assert send_window.next_send_at(datetime(2026, 12, 11, 23, 0, tzinfo=UTC), "UTC") is None
    assert send_window.next_send_at(SATURDAY, "Africa/Dar_es_Salaam") == MONDAY_0900_DAR
    # Friday evening UTC is already Saturday further east.
    assert send_window.next_send_at(datetime(2026, 12, 11, 23, 0, tzinfo=UTC), "Asia/Tokyo") is not None
    with pytest.raises(ValueError):
        send_window.zone("Mars/Olympus")


@pytest.fixture
def env(monkeypatch):
    for k, v in {"PAYPILOT_SEND_EMAIL": "1", "RESEND_API_KEY": "re_test", "PAYPILOT_ALLOWED_RECIPIENTS": RECIPIENT,
                 "PAYPILOT_APPROVER_EMAILS": APPROVER, "PAYPILOT_PUBLIC_BASE_URL": BASE,
                 "PAYPILOT_ALLOWED_LINK_HOSTS": "pay.example.test", "PAYPILOT_WEEKDAY_SEND": "1"}.items():
        monkeypatch.setenv(k, v)
    sent: list[dict] = []
    monkeypatch.setattr("httpx.post", lambda url, json=None, headers=None, timeout=None: (sent.append(json), _Resp())[1])
    clock = {"now": SATURDAY}
    monkeypatch.setattr(approval, "_now_dt", lambda: clock["now"])
    monkeypatch.setattr(store_mod, "_now", lambda: clock["now"].isoformat(timespec="seconds"))
    return sent, clock


def ask(sent, **kw):
    out = chase.request_approval_for(rec(), "reminder", recipient=RECIPIENT, greeting="Sam", link=LINK,
                                     store=get_store(), send_timezone="Africa/Dar_es_Salaam", **kw)
    return out, sent[-1]["text"].split("?t=")[1].split()[0]


def to_payer(sent):
    return [p["to"] for p in sent].count([RECIPIENT])


def test_a_saturday_approval_sends_nothing_until_monday_then_once(env):
    sent, clock = env
    out, token = ask(sent)
    aid = out["approval_id"]
    page = approval.render_page(approval.view(aid, token, get_store()), token)
    assert "Send on Monday" in page and "Send now" in page
    assert approval.decide(aid, token, "approve", get_store())["outcome"] == "scheduled"
    assert approval.decide(aid, token, "approve", get_store())["outcome"] == "already_decided"
    assert to_payer(sent) == 0
    approval.sweep(get_store())
    assert to_payer(sent) == 0
    assert "Monday 14 December at 09:00" in approval.render_page(approval.view(aid, token, get_store()), token)
    assert get_store().get_approval(aid)["resolved_at"].startswith("2026-12-12")
    clock["now"] = MONDAY_0900_DAR + timedelta(minutes=1)
    # Hand-entered: nothing to the payer until the approver confirms on the fresh link.
    assert approval.sweep(get_store())["scheduled"] == {"asked_again": 1}
    approval.sweep(get_store())
    assert to_payer(sent) == 0
    fresh = sent[-1]["text"].split("?t=")[1].split()[0]
    assert approval.decide(aid, token, "approve", get_store())["outcome"] == "invalid"
    assert approval.decide(aid, fresh, "approve", get_store())["outcome"] == "sent"
    assert to_payer(sent) == 1


def test_send_now_overrides_the_weekend(env):
    sent, _ = env
    out, token = ask(sent)
    approval.decide(out["approval_id"], token, "approve", get_store())
    assert approval.decide(out["approval_id"], token, "send_now", get_store())["outcome"] == "sent"
    assert to_payer(sent) == 1


@pytest.mark.parametrize("stop", ["cancel", "replied", "voided"])
def test_a_scheduled_send_is_stopped(env, stop):
    sent, clock = env
    out, token = ask(sent)
    approval.decide(out["approval_id"], token, "approve", get_store())
    inv = get_store().get_approval(out["approval_id"])["invoice_id"]
    if stop == "cancel":
        assert approval.decide(out["approval_id"], token, "skip", get_store())["outcome"] == "skipped"
    elif stop == "replied":
        get_store().mark_customer_replied(inv)
    else:
        assert approval.void_for_invoice(get_store(), inv, reason="invoice_paid") == [out["approval_id"]]
    clock["now"] = MONDAY_0900_DAR + timedelta(minutes=1)
    approval.sweep(get_store())
    assert to_payer(sent) == 0


def failed_invoice(invoice_id):
    get_store().record_failure(invoice_id=invoice_id, customer_id="cus_1", amount_minor=100,
                               currency="usd", failure_code="card_declined")


def test_a_stripe_invoice_sends_by_itself_on_monday_once(env, monkeypatch):
    sent, clock = env
    failed_invoice("in_123")
    monkeypatch.setattr(approval, "_live_invoice_blocker", lambda a, s: None)
    out = approval.request_approval(invoice_id="in_123", recipient=RECIPIENT, subject="Your payment",
                                    body=f"Pay here: {LINK}", link=LINK, store=get_store())
    token = sent[-1]["text"].split("?t=")[1].split()[0]
    assert approval.decide(out["approval_id"], token, "approve", get_store())["outcome"] == "scheduled"
    clock["now"] = datetime(2026, 12, 14, 9, 1, tzinfo=UTC)
    assert approval.sweep(get_store())["scheduled"] == {"sent": 1}
    approval.sweep(get_store())
    assert to_payer(sent) == 1


def test_an_unreadable_paid_check_is_retried_and_a_block_is_reported(env, monkeypatch):
    sent, clock = env
    failed_invoice("in_9")
    verdict = {"v": approval.HOLD_UNREADABLE}
    monkeypatch.setattr(approval, "_live_invoice_blocker", lambda a, s: verdict["v"])
    out = approval.request_approval(invoice_id="in_9", recipient=RECIPIENT, subject="Your payment",
                                    body=f"Pay here: {LINK}", link=LINK, store=get_store())
    token = sent[-1]["text"].split("?t=")[1].split()[0]
    approval.decide(out["approval_id"], token, "approve", get_store())
    clock["now"] = datetime(2026, 12, 14, 9, 1, tzinfo=UTC)
    approval.sweep(get_store())
    assert get_store().get_approval(out["approval_id"])["status"] == "scheduled"
    verdict["v"] = "invoice_paid_at_stripe"
    clock["now"] += timedelta(minutes=11)
    approval.sweep(get_store())
    assert to_payer(sent) == 0
    assert "NOT sent" in sent[-1]["subject"]


def test_a_later_step_supersedes_a_held_earlier_one(env):
    sent, _ = env
    out, token = ask(sent)
    approval.decide(out["approval_id"], token, "approve", get_store())
    chase.request_approval_for(rec(), "notice", recipient=RECIPIENT, greeting="Sam", link=LINK,
                               store=get_store(), consequence="The site goes offline.")
    assert get_store().get_approval(out["approval_id"])["status"] == "blocked"


def test_a_bad_timezone_setting_never_breaks_the_page(env, monkeypatch):
    sent, _ = env
    out, token = ask(sent)
    monkeypatch.setenv("PAYPILOT_SEND_TIMEZONE", "Europe/Londn")
    row = dict(get_store().get_approval(out["approval_id"]), send_timezone=None)
    assert approval._timezone_of(row, get_store()) == "UTC"


def test_the_approver_is_told_which_step_it_is():
    assert approval.touch_label("Payment due 12 December: $583.26") == "notice"
    assert approval.touch_label("Final notice: $583.26 must be paid by 9 January") == "final notice"


def test_a_second_request_for_a_scheduled_invoice_is_not_opened(env):
    sent, _ = env
    out, token = ask(sent)
    approval.decide(out["approval_id"], token, "approve", get_store())
    again = chase.request_approval_for(rec(), "reminder", recipient=RECIPIENT, greeting="Sam", link=LINK,
                                       store=get_store())
    assert again["duplicate"] and again["approval_id"] == out["approval_id"]


def test_without_the_switch_a_saturday_approval_sends_at_once(env, monkeypatch):
    sent, _ = env
    monkeypatch.delenv("PAYPILOT_WEEKDAY_SEND")
    out, token = ask(sent)
    assert approval.decide(out["approval_id"], token, "approve", get_store())["outcome"] == "sent"
