# Copyright (c) 2026 Ivan Skachek (github.com/IvanSFlowGit)
# PolyForm Noncommercial License 1.0.0 - see LICENSE and NOTICE.
# Commercial use requires a separate licence from the author.
"""Per-charge evidence: what PayPilot saw and did for ONE invoice, in time order.

The export is a read of rows PayPilot already wrote: the failure, the approval request and its
decision, the message ledger and the state transitions. Each entry carries the timestamp the row
holds and the table it came from. Nothing is inferred or back-filled.

What it will not do is assert something it never observed. A payment method change is recorded only when a
Stripe event reporting one arrived while the invoice was open (``payment_method.attached``, or
``customer.updated`` with the default payment method changed). With none received, ``not_observed``
lists it instead of the timeline implying it. The payment that
closed the invoice is evidence of money arriving, and nothing more.

No address or name leaves: the recipient is reduced to its domain and the email text to its SHA-256,
the same hash the approval row pins. The export is itself appended to the audit log (``app/audit.py``)
with its own digest, so a later change to a handed-over copy is detectable.
"""

from __future__ import annotations

import hashlib
import json

from app.audit import audit_security_event, get_audit_log

NOT_OBSERVED = (
    {"item": "card_updated",
     "reason": "No payment method change event has been received for this invoice's customer. Either "
               "none happened, or the Stripe destination is not subscribed to payment_method.attached "
               "and customer.updated, so none could arrive. The invoice being paid is recorded as "
               "state_recovered; whether the customer changed a card or Stripe retried an unchanged "
               "one is not known to this system."},
)


def digest_of(export: dict) -> str:
    """SHA-256 over the canonical timeline and identity, excluding the digest itself."""
    core = {k: export[k] for k in ("invoice_id", "found", "timeline", "not_observed") if k in export}
    blob = json.dumps(core, sort_keys=True, separators=(",", ":"), ensure_ascii=True)
    return hashlib.sha256(blob.encode("utf-8")).hexdigest()


def _domain(address: str) -> str:
    return address.rsplit("@", 1)[-1].lower() if "@" in (address or "") else ""


def export_for_invoice(store, invoice_id: str, *, record_audit: bool = True) -> dict:
    """The evidence timeline for one invoice of this store's tenant."""
    failure = store.get_failure(invoice_id)
    timeline: list[dict] = []
    if failure:
        timeline.append({
            "at": failure["failed_at"], "kind": "failure_recorded", "source": "failures",
            "failure_code": failure["failure_code"], "amount_minor": failure["amount_minor"],
            "currency": failure["currency"], "attempt_count": failure["attempt_count"],
        })
        for a in store.approvals_for(invoice_id):
            timeline.append({
                "at": a["created_at"], "kind": "approval_requested", "source": "approvals",
                "approval_id": a["id"], "channel": a["channel"], "subject": a["subject"],
                "recipient_domain": _domain(a["recipient"]), "body_sha256": a["body_sha256"],
            })
            if a["resolved_at"]:
                timeline.append({
                    "at": a["resolved_at"], "kind": "approval_decided", "source": "approvals",
                    "approval_id": a["id"], "status": a["status"], "decided_by": a["resolved_by"],
                    "error": a["error"],
                })
        for m in store.messages_for(invoice_id):
            if m["status"] == "sent":
                timeline.append({
                    "at": m["sent_at"] or m["created_at"], "kind": "email_sent",
                    "source": "messages", "channel": m["channel"],
                    "provider_message_id": m["provider_message_id"], "attempt": m["attempt"],
                })
        for c in store.card_updates_for(invoice_id):
            timeline.append({
                "at": c["received_at"], "kind": "card_updated", "source": "events",
                "event_type": c["event_type"],
                # Stripe's own time for the event; "at" above is when WE received it. None when Stripe's
                # event carried no usable time, never a guess.
                "stripe_event_at": c["stripe_created_at"],
                # The event's own `request`, whole: the API call that caused it (id, idempotency key), or null
                # (Stripe sets none for some changes, e.g. from the Customer Portal). present=False means the
                # event had no request key at all. What each value means is NOT asserted here.
                "stripe_request_present": c["stripe_request"] is not None,
                "stripe_request": json.loads(c["stripe_request"]) if c["stripe_request"] is not None else None,
            })
        for t in store.transitions_for(invoice_id):
            timeline.append({
                "at": t["at"], "kind": f"state_{t['to_state']}", "source": "transitions",
                "from_state": t["from_state"], "reason": t["reason"],
            })
        if failure.get("recovered_at"):
            timeline.append({
                "at": failure["recovered_at"], "kind": "payment_recovered", "source": "failures",
                "recovered_amount_minor": failure["recovered_amount_minor"],
            })
    timeline.sort(key=lambda e: e["at"])
    seen_card = any(e["kind"] == "card_updated" for e in timeline)
    export = {"invoice_id": invoice_id, "found": failure is not None, "timeline": timeline,
              "not_observed": [dict(g) for g in NOT_OBSERVED if not (seen_card and g["item"] == "card_updated")]}
    export["sha256"] = digest_of(export)
    if record_audit and failure is not None:
        _record(invoice_id, export)
    return export


def _record(invoice_id: str, export: dict) -> None:
    detail = f"invoice {invoice_id}: {len(export['timeline'])} entries, sha256 {export['sha256']}"
    log = get_audit_log()
    if log is not None:
        log.record("evidence_exported", detail=detail, severity="info", invoice_id=invoice_id)
    else:
        audit_security_event(event="evidence_exported", detail=detail, severity="info")
