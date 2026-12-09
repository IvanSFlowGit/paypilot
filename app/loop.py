# Copyright (c) 2026 Ivan Skachek (github.com/IvanSFlowGit)
# PolyForm Noncommercial License 1.0.0 - see LICENSE and NOTICE.
# Commercial use requires a separate licence from the author.
"""The closed recovery loop: Stripe events in, recorded state out.

``app/api.py`` owns HTTP concerns (signature, rate limit, response shape) and
this module owns what an event *means* to the recovery state machine, so the
meaning is unit-testable without a web server.

Four Stripe event types close the loop:

* ``invoice.payment_failed`` opens it - persist the failure, run the recovery
  graph, and hand the draft back.
* ``invoice.paid`` / ``invoice.payment_succeeded`` close it as a recovery.
* ``customer.subscription.deleted`` closes it as churn.

Two rules run through all of it:

**An event for an invoice we never saw fail is not ours.** Most invoices in a
Stripe account get paid without ever failing. Counting those as recoveries
would inflate the number that the whole product is judged on, so an unmatched
invoice is acknowledged and ignored, never invented.

**Nothing here raises at the caller.** Stripe reads a non-2xx as "retry me",
so a permanent problem (an event we cannot match) must be acknowledged rather
than retried forever. Genuine faults still propagate; refusals do not.
"""

from __future__ import annotations

import re
from datetime import UTC, datetime

from app import templates
from app.attribution import is_holdout
from app.audit import audit_security_event
from app.graph import run_recovery
from app.mailer import STATUS_SENT, send_dunning_email
from app.safety import message_violations
from app.store import (
    ABSENT,
    STATE_CHURNED,
    STATE_FAILED,
    STATE_MESSAGED,
    STATE_RECOVERED,
    TERMINAL_STATES,
    InvalidTransition,
    UnknownInvoice,
    early_paid_key,
    get_store,
)
from app.stripe_client import recovery_link
from app.stripe_map import (
    CARD_UPDATE_EVENT_TYPES,
    stripe_card_update,
    stripe_closing_event,
    stripe_event_to_failure,
    stripe_event_to_internal,
)
from app.tenant_config import config_of

EVENT_PAYMENT_FAILED = "invoice.payment_failed"
EVENT_INVOICE_PAID = "invoice.paid"
EVENT_PAYMENT_SUCCEEDED = "invoice.payment_succeeded"
EVENT_SUBSCRIPTION_DELETED = "customer.subscription.deleted"
EVENT_PAYMENT_METHOD_ATTACHED = "payment_method.attached"
EVENT_CUSTOMER_UPDATED = "customer.updated"

#: The exact set to subscribe the Stripe webhook destination to. Anything else
#: is acknowledged with a 200 and dropped.
HANDLED_EVENT_TYPES = frozenset(
    {
        EVENT_PAYMENT_FAILED,
        EVENT_INVOICE_PAID,
        EVENT_PAYMENT_SUCCEEDED,
        EVENT_SUBSCRIPTION_DELETED,
        EVENT_PAYMENT_METHOD_ATTACHED,
        EVENT_CUSTOMER_UPDATED,
    }
)

_RECOVERY_EVENTS = frozenset({EVENT_INVOICE_PAID, EVENT_PAYMENT_SUCCEEDED})

#: Events that CLOSE a failure (paid, subscription deleted). A suspended tenant still has these
#: applied so its ledger stays true; it never has a dunning event processed.
CLOSING_EVENT_TYPES = _RECOVERY_EVENTS | frozenset({EVENT_SUBSCRIPTION_DELETED})


def handle_payment_failed(event: dict, store=None) -> dict:
    """Persist a failed invoice and run the recovery graph over it."""
    store = store or get_store()
    config = config_of(store)
    row = stripe_event_to_failure(event)

    invoice_id = row["invoice_id"]
    if not invoice_id:
        # Without an invoice id there is nothing to close the loop against
        # later, so recording it would create a failure that can never be
        # resolved and would sit in the denominator of every rate forever.
        return {
            "handled": False,
            "reason": "missing_invoice_id",
            "invoice_id": None,
            "recovery": None,
        }

    # Stripe guarantees no ordering, so invoice.paid can arrive BEFORE the
    # payment_failed that opened the cycle. Without this the invoice opens as
    # failed and we dun a customer who has already paid.
    if store.was_paid_early(invoice_id):
        return {
            "handled": True,
            "invoice_id": invoice_id,
            "state": "recovered",
            "recovery": None,
            "delivery": {"status": "suppressed", "reason": "paid_before_failure_seen"},
        }

    store.record_failure(
        invoice_id=invoice_id,
        customer_id=row["customer_id"],
        amount_minor=row["amount_minor"],
        currency=row["currency"],
        failure_code=row["failure_code"],
        attempt_count=row["attempt_count"],
        stripe_customer_id=row["stripe_customer_id"],
        subscription_id=row["subscription_id"],
        holdout=is_holdout(invoice_id, pct=config.holdout_pct, seed=config.holdout_seed),
    )

    # Read the arm back from the ledger rather than recomputing it. A repeat
    # failure on the same invoice must keep its original assignment even if
    # PAYPILOT_HOLDOUT_PCT changed in between, or an invoice could be dunned on
    # one attempt and withheld on the next, belonging to neither arm.
    if store.get_failure(invoice_id)["holdout"]:
        return {
            "handled": True,
            "invoice_id": invoice_id,
            "state": STATE_FAILED,
            "recovery": None,
            "delivery": {"status": "holdout", "reason": "control_arm"},
        }

    # Which email this is for this invoice, counted ONCE and handed to both the drafting graph
    # and the sender, so the body and the subject can never describe different touches. It is
    # the number of emails actually sent, not Stripe's attempt count: a customer is on their
    # second email only if we have already sent them one.
    touch = store.sent_message_count(invoice_id) + 1
    internal = stripe_event_to_internal(event)
    internal["touch"] = touch
    internal["max_touches"] = max_touches(config)

    # The graph still receives the decimal-amount shape it was built around.
    recovery = run_recovery(internal, tenant_config=config)

    delivery = deliver_recovery(
        invoice_id=invoice_id,
        recovery=recovery,
        row=row,
        store=store,
        config=config,
        touch=touch,
    )

    return {
        "handled": True,
        "invoice_id": invoice_id,
        "state": store.get_failure(invoice_id)["state"],
        "recovery": recovery,
        "delivery": delivery,
    }


def subject_for(failure_code: str, stage: str | None = None) -> str:
    """Subject line from the committed copy library (no inference), for a follow-up stage."""
    return templates.get("subject", failure_code, stage=stage)


#: Default AI-assistance disclosure, used when the disclosure is switched on
#: without custom text. EU AI Act Article 50: a person should be able to tell
#: when the content reaching them is AI-generated or AI-assisted.
DEFAULT_AI_DISCLOSURE = (
    "This email was drafted with AI assistance and reviewed before it was sent."
)

#: Used instead when approval is off. "Reviewed before it was sent" is a claim
#: about a person, and with unattended sending nobody reviewed it.
UNREVIEWED_AI_DISCLOSURE = "This email was drafted with AI assistance."


#: Used when no model drafted the email (the default: the committed template library). Saying "drafted
#: with AI assistance" about copy a template produced is a false statement about the product, so the
#: switch-on value says what actually happened instead.
TEMPLATE_DISCLOSURE = "This email was written from a fixed template. No AI model was used."


def ai_disclosure(config=None) -> str:
    """The AI-assistance disclosure line for this tenant's dunning email, or "".

    EU AI Act Article 50 transparency. The tenant's ``ai_disclosure`` field is parsed in
    app/tenant_config.py: custom text ships as written, a switch-on value ships the line that is
    TRUE of how the email was drafted (a model, or a fixed template), and an empty or switched-off
    value ships nothing.
    """
    from app.tenant_config import current_config

    cfg = config or current_config()
    raw = cfg.ai_disclosure
    if not raw or raw.lower() in ("0", "false", "off", "no"):
        return ""
    if raw.lower() in ("1", "true", "on", "yes"):
        from app.nodes import use_mock

        if use_mock(cfg):
            return TEMPLATE_DISCLOSURE
        return UNREVIEWED_AI_DISCLOSURE if cfg.approval_mode == "off" else DEFAULT_AI_DISCLOSURE
    return raw


def compose_email_body(message: str, link: str, config=None, reference: str | None = None) -> str:
    """Attach the recovery link, and any configured AI disclosure, to the body.

    The drafted copy deliberately carries no URL - the templates and the model
    prompt both forbid one - so the single sanctioned link is appended here,
    where we know which link was actually minted for this invoice. The AI
    disclosure, when configured, is the last line, and it passes through the same
    output guard as the rest of the body (it carries no link and no secret).
    """
    body = f"{message}\n\nUpdate your payment details here:\n{link}"
    if reference and re.fullmatch(r"[A-Za-z0-9_\-]{1,64}", str(reference)):
        # An id with a line break or markup in it would write extra text into a customer email, so a
        # reference that is not a plain id is left out rather than escaped. Same shape the reply
        # route accepts. The customer's own invoice reference. A reply quotes it, which is how app/reply_watch.py
        # ties an inbound message to the invoice without PayPilot storing anybody's address.
        body = f"{body}\n\nReference: {reference}"
    disclosure = ai_disclosure(config)
    if disclosure:
        body = f"{body}\n\n{disclosure}"
    return body


def max_touches(config=None) -> int:
    """How many dunning emails one invoice may ever receive, for this tenant."""
    from app.tenant_config import current_config

    return (config or current_config()).max_touches


def send_cooldown_hours(config=None) -> float:
    """Minimum gap between two dunning emails to the same person, for this tenant.

    Zero disables the window (the demo script does this so a walkthrough is not blocked
    by a previous run).
    """
    from app.tenant_config import current_config

    return (config or current_config()).send_cooldown_hours


def _cooldown_remaining(store, *, invoice_id: str, stripe_customer_id: str | None,
                        config=None) -> float:
    """Hours left on the suppression window, or 0 when clear to send.

    Two layers of deduplication, answering two different questions:

    * **Transport idempotency** (``events`` table, ``Idempotency-Key``) asks
      "have I processed this exact delivery already?" It stops a redelivered
      webhook doing the work twice.
    * **This** asks "have I already emailed this human about this recently?"
      Nothing above catches that. Stripe emits a separate, legitimate,
      non-duplicate ``invoice.payment_failed`` for every retry attempt, and a
      customer with several failed invoices in one billing run generates
      several distinct events. Without a cooldown each one is a separate email
      to the same person within minutes.

    Keyed on the invoice AND the customer: the invoice window stops repeated
    nudges about one charge, and the customer window stops a billing run
    blasting somebody three times at once.
    """
    hours = send_cooldown_hours(config)
    if hours <= 0:
        return 0.0
    last = store.last_send_at(invoice_id=invoice_id, stripe_customer_id=stripe_customer_id)
    if not last:
        return 0.0
    try:
        elapsed = (datetime.now(UTC) - datetime.fromisoformat(last)).total_seconds() / 3600
    except (TypeError, ValueError):
        return 0.0  # unparseable timestamp must not block a legitimate send
    return max(0.0, round(hours - elapsed, 2))


def deliver_recovery(*, invoice_id: str, recovery: dict, row: dict, store,
                     config=None, touch: int | None = None) -> dict:
    """Mint a recovery link, guard the finished email, and hand it to the mailer.

    The state only advances to ``messaged`` on a real send. A dry run, a
    suppressed recipient, or a provider failure all leave the invoice at
    ``failed``, because claiming we messaged someone we did not is exactly the
    kind of flattery this ledger exists to prevent.
    """
    config = config or config_of(store)
    # Sequence cap, checked before anything is composed or sent. Stripe emits
    # invoice.payment_failed once per retry attempt, each with its own event id,
    # so event dedupe does not bound this: without a cap, an invoice Stripe
    # retries five times gets five emails to the same person.
    # Never dun a closed invoice. Stripe can deliver a retry's
    # invoice.payment_failed after the invoice was paid, and emailing someone
    # who has already paid is the worst message this product can send.
    current = store.get_failure(invoice_id)
    if current and current["state"] in TERMINAL_STATES:
        return {"status": "suppressed", "error": f"invoice_already_{current['state']}"}

    # A customer who has answered is a conversation for a person, not a sequence. Checked before
    # the cap so the recorded reason says what actually stopped the send.
    if store.customer_replied(invoice_id):
        store.record_message(invoice_id=invoice_id, status="suppressed", error="customer_replied")
        return {"status": "suppressed", "error": "customer_replied"}

    already_sent = store.sent_message_count(invoice_id)
    if already_sent >= max_touches(config):
        store.record_message(
            invoice_id=invoice_id, status="suppressed", error="max_touches_reached"
        )
        return {
            "status": "suppressed",
            "error": "max_touches_reached",
            "sent_count": already_sent,
        }

    # Business-level dedup, distinct from the transport idempotency above.
    # Fall back to the local customer id when Stripe's is absent, or the
    # per-customer window silently disappears and a billing run mails one
    # person once per failed invoice.
    remaining = _cooldown_remaining(
        store,
        invoice_id=invoice_id,
        stripe_customer_id=row.get("stripe_customer_id") or row.get("customer_id"),
        config=config,
    )
    if remaining > 0:
        store.record_message(
            invoice_id=invoice_id, status="suppressed", error="cooldown_active"
        )
        return {
            "status": "suppressed",
            "error": "cooldown_active",
            "hours_remaining": remaining,
        }

    link = recovery_link(
        stripe_customer_id=row.get("stripe_customer_id"),
        hosted_invoice_url=row.get("hosted_invoice_url"),
        config=config,
    )
    body = compose_email_body(recovery.get("message", ""), link, config, reference=invoice_id)

    # Final gate, on the exact text about to leave the building, allowing only
    # the link we just minted. Stricter than the host allowlist: it permits
    # this URL, not any URL that happens to sit on an allowed host.
    violations = message_violations(body, (link, config.update_url), allow_hosts=False,
                                    config=config)
    if violations:
        audit_security_event(
            event="outbound_email_blocked",
            # Guard kinds only. The violation text can carry the offending URL or token.
            detail=(f"invoice {invoice_id}: composed email failed output guards "
                    f"({', '.join(sorted({v.split(':')[0] for v in violations}))})"),
            severity="error",
        )
        store.record_message(
            invoice_id=invoice_id, status="suppressed", error="failed_output_guard"
        )
        return {"status": "suppressed", "error": "failed_output_guard", "link": link}

    recipient = row.get("customer_email") or _local_customer_email(row.get("customer_id"))
    if not recipient:
        store.record_message(
            invoice_id=invoice_id, status="suppressed", error="no_recipient_address"
        )
        return {"status": "suppressed", "error": "no_recipient_address", "link": link}

    # The subject follows the same touch the body was drafted for. Callers that do not pass one
    # (older code, tests) get it from the count just read above.
    stage = templates.stage_for(touch if touch is not None else already_sent + 1,
                                max_touches(config))
    from app import reply_watch

    reply_watch.record_recipient(store, invoice_id, recipient)
    subject = subject_for(row.get("failure_code", ""), stage)

    # A person approves before anything leaves, unless unattended sending has
    # been written out as PAYPILOT_APPROVAL_MODE=off. The invoice stays
    # ``failed`` until the approved send actually happens.
    from app import approval

    if config.approval_mode != approval.MODE_OFF:
        result = approval.request_approval(
            invoice_id=invoice_id, recipient=recipient, subject=subject,
            body=body, link=link, store=store, config=config,
        )
        return {**result, "link": link}

    result = send_dunning_email(
        invoice_id=invoice_id, to=recipient, subject=subject, body=body, store=store,
        config=config,
    )

    if result["status"] == STATUS_SENT:
        store.transition(invoice_id, STATE_MESSAGED, reason="dunning_email_sent")

    return {**result, "link": link}


def _local_customer_email(customer_id: str | None) -> str | None:
    """Fall back to the demo customer file when Stripe carries no email."""
    if not customer_id:
        return None
    from app.nodes import _load_customer

    return (_load_customer(customer_id) or {}).get("email")


def handle_recovery(event: dict, store=None) -> dict:
    """Close an invoice as recovered when Stripe reports it paid."""
    store = store or get_store()
    closing = stripe_closing_event(event)
    invoice_id = closing["invoice_id"]

    if not invoice_id or store.get_failure(invoice_id) is None:
        # Usually a normal paid invoice that never failed: not a recovery, and
        # counting it would inflate the headline metric.
        #
        # But Stripe guarantees no ordering, so this is ALSO what a paid event
        # arriving before its payment_failed looks like. Recording the sighting
        # lets the later failure close itself immediately instead of leaving the
        # invoice dunning a customer who has already paid.
        if invoice_id:
            # Recorded so a later payment_failed for this invoice can see that
            # it was already paid, instead of opening a recovery and dunning
            # someone who has settled. Consumed in handle_payment_failed.
            store.mark_event_seen(
                early_paid_key(invoice_id), "invoice.paid.early", invoice_id
            )
        return {
            "handled": False,
            "reason": "no_matching_failure",
            "invoice_id": invoice_id or None,
        }

    from app import approval

    approval.void_for_invoice(store, invoice_id, reason="invoice_paid")

    try:
        changed = store.transition(
            invoice_id,
            STATE_RECOVERED,
            reason=event.get("type"),
            recovered_amount_minor=closing["amount_minor"],
        )
    except InvalidTransition as exc:
        # Churn-then-pay is a normal Stripe sequence, and a 500 here would make
        # Stripe retry for days and then give up, losing the recovery entirely.
        # Acknowledge, and record it loudly enough to reconcile by hand.
        audit_security_event(
            event="unexpected_state_transition",
            detail=(f"invoice {invoice_id}: {exc.from_state} -> {exc.to_state} "
                    "rejected; payment recorded by Stripe but not by the ledger"),
            severity="error",
        )
        return {
            "handled": True,
            "invoice_id": invoice_id,
            "state": exc.from_state,
            "changed": False,
            "reason": "illegal_transition",
        }
    return {
        "handled": True,
        "invoice_id": invoice_id,
        "state": STATE_RECOVERED,
        "changed": changed,
        "recovered_amount_minor": closing["amount_minor"],
        "currency": closing["currency"],
    }


def handle_card_updated(event: dict, store) -> dict:
    """Record, as evidence only, that a customer with an open failure changed their payment method.

    It changes no state and sends nothing. One row per open invoice of that customer, written under
    ``<event id>:<invoice id>`` so a redelivery adds nothing. Only ids and the time received are kept.
    """
    change = stripe_card_update(event)
    if change is None:
        return {"handled": False, "reason": "not_a_card_update", "type": event.get("type")}
    open_rows = store.open_failures(stripe_customer_id=change["stripe_customer_id"])
    if not open_rows:
        return {"handled": False, "reason": "no_open_failures"}
    recorded = [r["invoice_id"] for r in open_rows
                if store.record_card_update(r["invoice_id"], event.get("id") or "", change["event_type"],
                                         event.get("created"),
                                         event["request"] if "request" in event else ABSENT)]
    return {"handled": True, "recorded_for": recorded, "type": change["event_type"]}


def handle_churn(event: dict, store=None) -> dict:
    """Close every still-open invoice for a cancelled subscription as churn."""
    store = store or get_store()
    closing = stripe_closing_event(event)

    # Prefer the subscription: a customer may hold several subscriptions, and
    # cancelling one should not churn invoices belonging to another. Fall back
    # to the customer only when no invoice carries the subscription id (Stripe
    # does not always expand it on the invoice).
    open_rows = []
    if closing["subscription_id"]:
        open_rows = store.open_failures(subscription_id=closing["subscription_id"])
    if not open_rows and closing["stripe_customer_id"]:
        open_rows = store.open_failures(stripe_customer_id=closing["stripe_customer_id"])

    if not open_rows:
        return {
            "handled": False,
            "reason": "no_open_failures",
            "subscription_id": closing["subscription_id"],
        }

    churned = []
    for row in open_rows:
        try:
            store.transition(row["invoice_id"], STATE_CHURNED, reason=event.get("type"))
        except UnknownInvoice:  # pragma: no cover - row came from this store
            continue
        churned.append(row["invoice_id"])

    return {
        "handled": True,
        "state": STATE_CHURNED,
        "subscription_id": closing["subscription_id"],
        "churned_invoice_ids": churned,
    }


def handle_event(event: dict, store=None) -> dict:
    """Dispatch one Stripe event to the right handler.

    Returns ``{"handled": False, "reason": "unhandled_event_type"}`` for
    anything outside :data:`HANDLED_EVENT_TYPES` - acknowledged, not an error,
    so Stripe stops redelivering it.
    """
    event_type = event.get("type") or ""
    if event_type == EVENT_PAYMENT_FAILED:
        return handle_payment_failed(event, store)
    if event_type in _RECOVERY_EVENTS:
        return handle_recovery(event, store)
    if event_type == EVENT_SUBSCRIPTION_DELETED:
        return handle_churn(event, store)
    if event_type in CARD_UPDATE_EVENT_TYPES:
        if store is None:
            # Never the default tenant: evidence for a customer must land in that customer's own ledger.
            return {"handled": False, "reason": "no_tenant_store"}
        return handle_card_updated(event, store)
    return {"handled": False, "reason": "unhandled_event_type", "type": event_type}
