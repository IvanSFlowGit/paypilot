"""Per-charge evidence: what was sent, who approved it, when the money arrived.

Every entry carries a timestamp and a source row. Nothing is inferred: what PayPilot never observed
is listed under ``not_observed`` rather than guessed, so the export cannot assert a card update the
system never saw.
"""

from __future__ import annotations

import json

import pytest

from app import approval, evidence, loop, stripe_client
from app.audit import AuditEventLog, reset_audit_log
from tests.test_void_on_paid import PAID

PORTAL = "https://billing.stripe.com/p/session/test_abc123"
CUSTOMER = "me@mine.test"
APPROVER = "owner@merchant.test"


def _failed(invoice_id="in_1"):
    return {"id": f"evt_{invoice_id}", "type": "invoice.payment_failed",
            "data": {"object": {"object": "invoice", "id": invoice_id, "customer": "cus_XYZ",
                                "subscription": "sub_XYZ", "customer_email": CUSTOMER,
                                "amount_due": 4900, "currency": "eur", "attempt_count": 1,
                                "payment_intent": {"last_payment_error": {"decline_code": "expired_card"}},
                                "metadata": {"paypilot_customer_id": "cust_001"}}}}


@pytest.fixture
def world(monkeypatch, tmp_path):
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)
    import app.ingest as ingest_module

    monkeypatch.setattr(ingest_module, "_retriever", None)
    monkeypatch.setenv("PAYPILOT_SEND_EMAIL", "1")
    monkeypatch.setenv("RESEND_API_KEY", "re_test")
    monkeypatch.setenv("PAYPILOT_ALLOWED_RECIPIENTS", CUSTOMER)
    monkeypatch.setenv("PAYPILOT_APPROVER_EMAILS", APPROVER)
    monkeypatch.setenv("PAYPILOT_PUBLIC_BASE_URL", "https://pay.merchant.test")
    monkeypatch.setenv("PAYPILOT_SEND_COOLDOWN_HOURS", "0")
    monkeypatch.setattr(stripe_client, "create_portal_session", lambda cid, *_a, **_k: PORTAL)
    sent: list[dict] = []

    class _Resp:
        status_code = 200
        content = b"{}"

        @staticmethod
        def json():
            return {"id": "rs_ok"}

    monkeypatch.setattr("httpx.post", lambda url, json=None, **k: (sent.append(json), _Resp())[1])
    log = AuditEventLog(tmp_path / "audit.db")
    reset_audit_log(log)
    yield sent, log
    reset_audit_log(None)


def test_a_recovered_charge_has_an_ordered_timeline(world, isolated_store):
    sent, _ = world
    loop.handle_payment_failed(_failed(), isolated_store)
    body = next(p["text"] for p in sent if APPROVER in p["to"])
    import re

    m = re.search(r"/approve/(\d+)\?t=([0-9a-f]+)", body)
    approval.decide(int(m.group(1)), m.group(2), "approve", isolated_store)
    loop.handle_recovery(PAID, isolated_store)

    ev = evidence.export_for_invoice(isolated_store, "in_1")

    kinds = [e["kind"] for e in ev["timeline"]]
    assert kinds[0] == "failure_recorded"
    assert "approval_requested" in kinds and "approval_decided" in kinds
    assert "email_sent" in kinds and "state_recovered" in kinds
    stamps = [e["at"] for e in ev["timeline"]]
    assert stamps == sorted(stamps), "the timeline must be in time order"
    assert all(e["at"] and e["source"] for e in ev["timeline"])


def test_no_address_or_name_ever_enters_the_export(world, isolated_store):
    loop.handle_payment_failed(_failed(), isolated_store)
    ev = evidence.export_for_invoice(isolated_store, "in_1")
    flat = json.dumps(ev)
    assert CUSTOMER not in flat and APPROVER not in flat
    requested = next(e for e in ev["timeline"] if e["kind"] == "approval_requested")
    assert requested["recipient_domain"] == "mine.test"
    assert len(requested["body_sha256"]) == 64


def test_the_card_update_is_listed_as_not_observed_never_asserted(world, isolated_store):
    loop.handle_payment_failed(_failed(), isolated_store)
    ev = evidence.export_for_invoice(isolated_store, "in_1")
    assert "card_updated" in [g["item"] for g in ev["not_observed"]]
    assert all(e["kind"] != "card_updated" for e in ev["timeline"])


def test_an_unknown_invoice_exports_nothing_and_says_so(world, isolated_store):
    ev = evidence.export_for_invoice(isolated_store, "in_nope")
    assert ev["timeline"] == [] and ev["found"] is False


def test_the_export_is_itself_an_audit_event_with_a_digest(world, isolated_store):
    _, log = world
    loop.handle_payment_failed(_failed(), isolated_store)
    ev = evidence.export_for_invoice(isolated_store, "in_1")

    rows = log.query(event="evidence_exported")
    assert len(rows) == 1
    assert rows[0]["fields"]["invoice_id"] == "in_1"
    assert ev["sha256"] in rows[0]["detail"]


def test_the_digest_covers_the_timeline_so_an_edit_is_detectable(world, isolated_store):
    loop.handle_payment_failed(_failed(), isolated_store)
    ev = evidence.export_for_invoice(isolated_store, "in_1")
    assert evidence.digest_of(ev) == ev["sha256"]
    ev["timeline"][0]["at"] = "2020-01-01T00:00:00+00:00"
    assert evidence.digest_of(ev) != ev["sha256"]

