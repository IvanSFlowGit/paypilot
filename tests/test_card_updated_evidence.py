"""A customer's payment method change is recorded as evidence, from Stripe's own events.

Stripe documents these (docs.stripe.com/api/events/types, read 2026-12-06):

* ``payment_method.attached``: "Occurs whenever a new payment method is attached to a customer."
* ``customer.updated``: sent when any property of a Customer changes, and Customer Portal flows can
  update the default payment method (docs.stripe.com/billing/subscriptions/webhooks). It only counts
  here when ``previous_attributes`` shows the default payment method changed.

``payment_method.automatically_updated`` is the card network refreshing details with no action by the
customer, and ``payment_method.updated`` is an API call by the merchant. Neither is a customer
updating a card, so neither is handled.

SYNTHETIC: every event below is a fixture written by this test, shaped from the docs. No real Stripe
event has been received, so nothing here shows the row is live. The first real one comes from the live
clock run (scripts/run_live_clock_test.sh) with the events subscribed on the Stripe destination.
"""

from __future__ import annotations

import json

import pytest

from app import evidence, loop, stripe_map
from app.store import STATE_RECOVERED

FAILED = {"id": "evt_f1", "type": "invoice.payment_failed",
          "data": {"object": {"object": "invoice", "id": "in_1", "customer": "cus_XYZ",
                              "subscription": "sub_XYZ", "customer_email": "me@mine.test",
                              "amount_due": 4900, "currency": "eur", "attempt_count": 1,
                              "payment_intent": {"last_payment_error": {"decline_code": "expired_card"}},
                              "metadata": {"paypilot_customer_id": "cust_001"}}}}


def _attached(customer="cus_XYZ", evt="evt_pm1", created=1796000000):
    # Carries card details and a name and email on purpose: none of it may be stored.
    # SYNTHETIC. `created` is Stripe's own Unix timestamp of the event (docs.stripe.com/api/events/object).
    return {"id": evt, "type": "payment_method.attached", **({"created": created} if created is not None else {}),
            "data": {"object": {"id": "pm_NEW", "object": "payment_method", "customer": customer,
                                "type": "card",
                                "billing_details": {"name": "Jane Cardholder", "email": "jane@card.test"},
                                "card": {"brand": "visa", "last4": "4242", "exp_month": 8, "exp_year": 2030}}}}


def _customer_updated(changed_default=True, customer="cus_XYZ", evt="evt_cu1"):
    prev = {"invoice_settings": {"default_payment_method": "pm_OLD"}} if changed_default else {"description": "x"}
    return {"id": evt, "type": "customer.updated",
            "data": {"object": {"id": customer, "object": "customer"}, "previous_attributes": prev}}


def _kinds(ev):
    return [e["kind"] for e in ev["timeline"]]


def test_an_attached_payment_method_is_recorded_with_a_timestamp_and_only_ids(isolated_store):
    loop.handle_payment_failed(FAILED, isolated_store)

    result = loop.handle_event(_attached(), isolated_store)

    assert result["handled"] is True
    ev = evidence.export_for_invoice(isolated_store, "in_1", record_audit=False)
    entry = next(e for e in ev["timeline"] if e["kind"] == "card_updated")
    assert entry["source"] == "events" and entry["event_type"] == "payment_method.attached"
    assert entry["at"], "an evidence row carries the time it was received"
    assert "card_updated" not in [g["item"] for g in ev["not_observed"]]
    blob = json.dumps(ev)
    for leaked in ("Jane", "jane@card.test", "4242", "visa", "pm_NEW", "cus_XYZ"):
        assert leaked not in blob, f"{leaked!r} must not reach the export"


def test_nothing_received_still_lists_card_updated_as_not_observed(isolated_store):
    loop.handle_payment_failed(FAILED, isolated_store)
    ev = evidence.export_for_invoice(isolated_store, "in_1", record_audit=False)
    assert "card_updated" in [g["item"] for g in ev["not_observed"]]
    assert "card_updated" not in _kinds(ev)


def test_a_default_payment_method_change_on_the_customer_is_recorded(isolated_store):
    loop.handle_payment_failed(FAILED, isolated_store)
    assert loop.handle_event(_customer_updated(), isolated_store)["handled"] is True
    ev = evidence.export_for_invoice(isolated_store, "in_1", record_audit=False)
    assert next(e for e in ev["timeline"] if e["kind"] == "card_updated")["event_type"] == "customer.updated"


def test_any_other_customer_change_is_not_a_card_update(isolated_store):
    loop.handle_payment_failed(FAILED, isolated_store)
    result = loop.handle_event(_customer_updated(changed_default=False), isolated_store)
    assert result["handled"] is False
    assert "card_updated" not in _kinds(evidence.export_for_invoice(isolated_store, "in_1", record_audit=False))


@pytest.mark.parametrize("etype", ["payment_method.automatically_updated", "payment_method.updated",
                                   "payment_method.detached"])
def test_events_that_are_not_a_customer_updating_a_card_are_not_handled(isolated_store, etype):
    loop.handle_payment_failed(FAILED, isolated_store)
    event = _attached()
    event["type"] = etype
    assert etype not in loop.HANDLED_EVENT_TYPES
    assert loop.handle_event(event, isolated_store)["handled"] is False
    assert "card_updated" not in _kinds(evidence.export_for_invoice(isolated_store, "in_1", record_audit=False))


def test_a_redelivered_event_is_recorded_once(isolated_store):
    loop.handle_payment_failed(FAILED, isolated_store)
    loop.handle_event(_attached(), isolated_store)
    loop.handle_event(_attached(), isolated_store)
    ev = evidence.export_for_invoice(isolated_store, "in_1", record_audit=False)
    assert _kinds(ev).count("card_updated") == 1


def test_another_customers_card_is_not_attached_to_this_invoice(isolated_store):
    loop.handle_payment_failed(FAILED, isolated_store)
    result = loop.handle_event(_attached(customer="cus_OTHER"), isolated_store)
    assert result["handled"] is False and result["reason"] == "no_open_failures"
    assert "card_updated" not in _kinds(evidence.export_for_invoice(isolated_store, "in_1", record_audit=False))


def test_an_already_closed_invoice_gets_no_card_update_row(isolated_store):
    loop.handle_payment_failed(FAILED, isolated_store)
    isolated_store.transition("in_1", STATE_RECOVERED, reason="invoice.paid")
    assert loop.handle_event(_attached(), isolated_store)["handled"] is False
    assert "card_updated" not in _kinds(evidence.export_for_invoice(isolated_store, "in_1", record_audit=False))


def test_the_mapper_returns_only_the_customer_id_and_the_kind():
    assert stripe_map.stripe_card_update(_attached()) == {
        "stripe_customer_id": "cus_XYZ", "event_type": "payment_method.attached"}
    assert stripe_map.stripe_card_update(_customer_updated(changed_default=False)) is None
    assert stripe_map.stripe_card_update({"type": "invoice.paid", "data": {"object": {}}}) is None


def test_the_subscription_list_is_exactly_the_documented_events():
    """The set to subscribe the Stripe destination to. A change here is a change to a dashboard step."""
    assert loop.HANDLED_EVENT_TYPES == {
        "invoice.payment_failed", "invoice.paid", "invoice.payment_succeeded",
        "customer.subscription.deleted", "payment_method.attached", "customer.updated",
    }


def test_without_an_explicit_tenant_store_nothing_is_recorded_and_no_default_tenant_is_touched():
    result = loop.handle_event(_attached(), None)
    assert result == {"handled": False, "reason": "no_tenant_store"}


# -- B1: Stripe's own event time, beside the time we received it ------------------------------------------
import sqlite3  # noqa: E402
from datetime import UTC, datetime  # noqa: E402

from app.store import Store  # noqa: E402


def _entry(store):
    ev = evidence.export_for_invoice(store, "in_1", record_audit=False)
    return next(e for e in ev["timeline"] if e["kind"] == "card_updated")


def test_the_export_carries_stripes_event_time_as_well_as_the_time_we_received_it(isolated_store):
    loop.handle_payment_failed(FAILED, isolated_store)
    loop.handle_event(_attached(created=1796000000), isolated_store)
    e = _entry(isolated_store)
    assert e["stripe_event_at"] == datetime.fromtimestamp(1796000000, UTC).isoformat(timespec="seconds")
    assert e["at"] != e["stripe_event_at"], "received time and Stripe's time are two different facts"


def test_an_event_with_no_created_field_says_none_rather_than_inventing_one(isolated_store):
    loop.handle_payment_failed(FAILED, isolated_store)
    loop.handle_event(_attached(created=None), isolated_store)
    assert _entry(isolated_store)["stripe_event_at"] is None


@pytest.mark.parametrize("bad", [True, False, -5, 0, "1796000000", 1.5, 10**13, None])
def test_a_created_value_that_is_not_a_plausible_unix_time_is_not_stored(isolated_store, bad):
    loop.handle_payment_failed(FAILED, isolated_store)
    ev = _attached(created=None)
    ev["created"] = bad
    loop.handle_event(ev, isolated_store)
    assert _entry(isolated_store)["stripe_event_at"] is None


def test_stripes_time_is_part_of_what_the_digest_covers(isolated_store):
    loop.handle_payment_failed(FAILED, isolated_store)
    loop.handle_event(_attached(created=1796000000), isolated_store)
    before = evidence.export_for_invoice(isolated_store, "in_1", record_audit=False)["sha256"]
    isolated_store._conn.execute("UPDATE events SET stripe_created_at = ? WHERE event_id LIKE 'evt_pm1:%'",
                                 ("2026-01-01T00:00:00+00:00",))
    isolated_store._conn.commit()
    after = evidence.export_for_invoice(isolated_store, "in_1", record_audit=False)["sha256"]
    assert before != after, "changing Stripe's recorded time must change the digest of the export"


def test_a_database_made_before_the_column_existed_is_upgraded_in_place(tmp_path):
    path = tmp_path / "old.db"
    s1 = Store(path)
    s1.mark_event_seen("evt_old", "invoice.payment_failed", "in_9")
    s1.close() if hasattr(s1, "close") else None
    c = sqlite3.connect(path)
    c.execute("ALTER TABLE events DROP COLUMN stripe_created_at")
    c.commit()
    assert "stripe_created_at" not in {r[1] for r in c.execute("PRAGMA table_info(events)")}
    c.close()
    s2 = Store(path)
    cols = {r[1] for r in s2._conn.execute("PRAGMA table_info(events)")}
    assert "stripe_created_at" in cols
    assert s2._conn.execute("SELECT COUNT(*) FROM events WHERE event_id = 'evt_old'").fetchone()[0] == 1


# --- the event's own `request` field, kept whole -------------------------------------------------------
# Stripe documents `request` as nullable. Three different facts must stay three different values:
# a request object, a request set to null, and no request key at all.

def _with_request(ev, value=None, present=True):
    if present:
        ev["request"] = value
    return ev


def test_a_request_object_is_kept_whole_not_reduced_to_its_id(isolated_store):
    loop.handle_payment_failed(FAILED, isolated_store)
    req = {"id": "req_ABC", "idempotency_key": "idem-123"}
    loop.handle_event(_with_request(_attached(), req), isolated_store)
    e = _entry(isolated_store)
    assert e["stripe_request_present"] is True
    assert e["stripe_request"] == req


def test_a_null_request_is_recorded_as_null_and_not_as_absent(isolated_store):
    loop.handle_payment_failed(FAILED, isolated_store)
    loop.handle_event(_with_request(_attached(), None), isolated_store)
    e = _entry(isolated_store)
    assert e["stripe_request_present"] is True and e["stripe_request"] is None


def test_an_event_with_no_request_key_is_recorded_as_absent_not_as_null(isolated_store):
    loop.handle_payment_failed(FAILED, isolated_store)
    loop.handle_event(_with_request(_attached(), present=False), isolated_store)
    e = _entry(isolated_store)
    assert e["stripe_request_present"] is False and e["stripe_request"] is None


def test_an_oversized_request_is_replaced_by_a_marker_never_cut_mid_json(isolated_store):
    loop.handle_payment_failed(FAILED, isolated_store)
    loop.handle_event(_with_request(_attached(), {"id": "req_1", "blob": "x" * 5000}), isolated_store)
    e = _entry(isolated_store)
    assert e["stripe_request"] == {"too_large": e["stripe_request"]["too_large"]}
    assert e["stripe_request"]["too_large"] > 1000


def test_the_request_is_part_of_what_the_digest_covers(isolated_store):
    loop.handle_payment_failed(FAILED, isolated_store)
    loop.handle_event(_with_request(_attached(), {"id": "req_1"}), isolated_store)
    before = evidence.export_for_invoice(isolated_store, "in_1", record_audit=False)["sha256"]
    isolated_store._conn.execute("UPDATE events SET stripe_request = ? WHERE event_id LIKE 'evt_pm1:%'",
                                 ('{"id": "req_2"}',))
    isolated_store._conn.commit()
    after = evidence.export_for_invoice(isolated_store, "in_1", record_audit=False)["sha256"]
    assert before != after


def test_a_database_made_before_the_request_column_is_upgraded_in_place(tmp_path):
    path = tmp_path / "old2.db"
    s1 = Store(path)
    s1.mark_event_seen("evt_old", "invoice.payment_failed", "in_9")
    c = sqlite3.connect(path)
    c.execute("ALTER TABLE events DROP COLUMN stripe_request")
    c.commit()
    assert "stripe_request" not in {r[1] for r in c.execute("PRAGMA table_info(events)")}
    c.close()
    s2 = Store(path)
    assert "stripe_request" in {r[1] for r in s2._conn.execute("PRAGMA table_info(events)")}
    assert s2._conn.execute("SELECT stripe_request FROM events WHERE event_id = 'evt_old'").fetchone()[0] is None
