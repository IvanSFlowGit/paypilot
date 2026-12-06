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


def _attached(customer="cus_XYZ", evt="evt_pm1"):
    # Carries card details and a name and email on purpose: none of it may be stored.
    return {"id": evt, "type": "payment_method.attached",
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
