# Copyright (c) 2026 Ivan Skachek (github.com/IvanSFlowGit)
# PolyForm Noncommercial License 1.0.0 - see LICENSE and NOTICE.
# Commercial use requires a separate licence from the author.
"""Human approval of outbound dunning mail.

Nothing here decides what to say or who to say it to. The graph and the rules
table do that. This module decides only WHEN a drafted message may leave: after
a named person has read the exact text and said yes.

Modes (``PAYPILOT_APPROVAL_MODE``):

* ``email`` (the default) - the approver gets an email carrying the full draft
  and one link. The link opens a page showing the exact text with Send and Skip
  buttons. Works in the Gmail app, Proton, or any client; no mailbox access.
* ``gmail`` - the draft is created in the approver's own Gmail Drafts folder and
  the approver presses Send there. See :mod:`app.gmail_drafts`.
* ``imap`` - the same, over IMAP: Proton Mail through Bridge, or any IMAP
  mailbox. See :mod:`app.imap_drafts`.
* ``off`` - unattended sending, as before. Must be written out. An unset or
  misspelled value falls back to ``email``, never to ``off``.

Design rules, each earned by a way this goes wrong:

**A link is not a click.** Mail scanners and link previewers fetch every URL in
a message. A GET that sent mail would send it the moment the approval email was
delivered. So the link only SHOWS the draft; sending needs a POST from the page.

**Approve what was read.** The body is frozen when the request is opened and
hashed. The send uses that stored text, never a regeneration.

**One decision, once.** The claim is one atomic UPDATE (pending -> approved,
unexpired). A double tap, a replayed POST and two browser tabs all lose after
the first.

**Re-check at the moment of sending.** Hours pass between the request and the
tap. The customer may have paid, so the invoice state, the touch cap and the
cooldown are checked again, and a paid invoice is never mailed.

**Only the hash of the token is stored.** The raw token exists in the email and
nowhere else.

**Fail closed.** No approver, no public base URL, or an undeliverable request
means the message is suppressed with a reason, not sent unreviewed.
"""

from __future__ import annotations

import hashlib
import hmac
import html
import json
import logging
import os
import secrets
import threading
from datetime import UTC, datetime, timedelta
from urllib.parse import urlsplit

from app import send_window, tenant_config
from app.audit import audit_security_event
from app.mailer import (
    STATUS_DRY_RUN,
    STATUS_SENT,
    STATUS_SUPPRESSED,
    is_allowed_recipient,
    send_dunning_email,
    send_operator_alert,
    sending_enabled,
)

_log = logging.getLogger("paypilot.approval")

MODE_OFF = "off"
MODE_EMAIL = "email"
MODE_GMAIL = "gmail"
MODE_IMAP = "imap"
_MODES = frozenset({MODE_OFF, MODE_EMAIL, MODE_GMAIL, MODE_IMAP})

# Approval statuses (the ``approvals.status`` column).
A_PENDING = "pending"
A_APPROVED = "approved"
HOLD_RETRY_MINUTES = 10
A_SCHEDULED = "scheduled"  # approved by a person, held until a weekday morning
OPEN_STATES = (A_PENDING, A_SCHEDULED)
A_SENT = "sent"
A_SKIPPED = "skipped"
A_EXPIRED = "expired"
A_FAILED = "failed"
A_BLOCKED = "blocked"

DEFAULT_TTL_HOURS = tenant_config.DEFAULT_TTL_HOURS


# ---------------------------------------------------------------------------
# Configuration
# ---------------------------------------------------------------------------


def approval_mode(config=None) -> str:
    """The tenant's mode. Unknown values resolve to ``email`` in the config parser."""
    from app.tenant_config import current_config

    return (config or current_config()).approval_mode


def approver_emails(config=None) -> tuple[str, ...]:
    from app.tenant_config import current_config

    return (config or current_config()).approver_emails


def public_base_url() -> str:
    """Where approval links point. https only, except for localhost."""
    raw = (os.getenv("PAYPILOT_PUBLIC_BASE_URL") or "").strip().rstrip("/")
    if not raw:
        return ""
    parts = urlsplit(raw)
    if parts.scheme == "https" and parts.hostname:
        return raw
    if parts.scheme == "http" and parts.hostname in ("localhost", "127.0.0.1"):
        return raw
    return ""


def ttl_hours(config=None) -> int:
    from app.tenant_config import current_config

    return (config or current_config()).approval_ttl_hours


def _now_dt() -> datetime:
    return datetime.now(UTC)


def _iso(dt: datetime) -> str:
    return dt.isoformat(timespec="seconds")


def hash_token(token: str) -> str:
    return hashlib.sha256((token or "").encode("utf-8")).hexdigest()


# ---------------------------------------------------------------------------
# Opening a request
# ---------------------------------------------------------------------------


def _record_refusal(store, invoice_id: str, error: str) -> dict:
    store.record_message(invoice_id=invoice_id, status=STATUS_SUPPRESSED, error=error)
    return {"status": STATUS_SUPPRESSED, "error": error}


def request_approval(
    *,
    invoice_id: str,
    recipient: str,
    subject: str,
    body: str,
    link: str,
    store,
    attempt: int = 1,
    config=None,
    send_timezone: str | None = None,
) -> dict:
    """Open an approval request for one composed message.

    Returns a dict with ``status``: ``pending_approval`` when a person now has
    something to decide, otherwise the same suppressed or dry-run result a
    direct send would have produced. Nothing reaches ``recipient`` from here.
    """
    config = config or tenant_config.config_of(store)
    mode = approval_mode(config)

    # The switches that exist for the plain path still apply, and they apply
    # FIRST: with sending off, or a recipient not cleared, there is nothing for
    # a human to approve, and asking them would train them to approve noise.
    if not sending_enabled(config):
        return send_dunning_email(
            invoice_id=invoice_id, to=recipient, subject=subject, body=body,
            store=store, attempt=attempt, config=config,
        )
    if not is_allowed_recipient(recipient, config):
        return send_dunning_email(
            invoice_id=invoice_id, to=recipient, subject=subject, body=body,
            store=store, attempt=attempt, config=config,
        )

    # A person who skipped this invoice has answered. Stripe retries emit a new
    # failure event each time; asking again every time is how an approver
    # learns to ignore the requests.
    for earlier in store.approvals_for(invoice_id):
        if earlier["status"] == A_SKIPPED:
            return _record_refusal(store, invoice_id, "approver_skipped")

    store.expire_approvals()

    if mode == MODE_GMAIL:
        from app import gmail_drafts

        return gmail_drafts.request_draft(
            invoice_id=invoice_id, recipient=recipient, subject=subject,
            body=body, store=store, config=config,
        )

    if mode == MODE_IMAP:
        from app import imap_drafts

        return imap_drafts.request_draft(
            invoice_id=invoice_id, recipient=recipient, subject=subject,
            body=body, store=store, config=config,
        )

    approvers = approver_emails(config)
    if not approvers:
        return _record_refusal(store, invoice_id, "no_approver_configured")
    base = public_base_url()
    if not base:
        return _record_refusal(store, invoice_id, "no_public_base_url")

    try:
        send_window.zone(send_timezone or config.send_timezone)
    except ValueError:
        return _record_refusal(store, invoice_id, "bad_send_timezone")

    token = secrets.token_hex(24)  # hex: cannot collide with the secret-shape guard
    expires = _iso(_now_dt() + timedelta(hours=ttl_hours(config)))
    approval_id = store.create_approval(
        invoice_id=invoice_id, channel="email", recipient=recipient,
        subject=subject, body=body, token_hash=hash_token(token), expires_at=expires,
        send_timezone=send_timezone or config.send_timezone or "UTC",
    )
    if approval_id is None:
        # Already waiting on a person. Do not email them a second copy.
        existing = [a for a in store.approvals_for(invoice_id) if a["status"] in OPEN_STATES]
        return {
            "status": "pending_approval",
            "approval_id": existing[0]["id"] if existing else None,
            "duplicate": True,
        }

    url = f"{base}/approve/{approval_id}?t={token}"
    notice = compose_request_email(
        recipient=recipient, subject=subject, body=body, invoice_id=invoice_id,
        expires_at=expires, url=url,
    )
    delivered = 0
    for address in approvers:
        result = send_operator_alert(
            config=config,
            to=address,
            subject=f"Approve before it sends: payment recovery email ({invoice_id}, {touch_label(subject)})",
            body=notice,
            allow_exact_urls=(url, link),
        )
        if result["status"] == STATUS_SENT:
            delivered += 1
    if not delivered:
        store.resolve_approval(approval_id, A_FAILED, by="system",
                               error="approval_request_undeliverable")
        audit_security_event(
            event="approval_request_undeliverable",
            detail=f"invoice {invoice_id}: no approver could be reached",
            severity="error",
        )
        return _record_refusal(store, invoice_id, "approval_request_undeliverable")

    return {"status": "pending_approval", "approval_id": approval_id, "expires_at": expires}


def touch_label(subject: str) -> str:
    """Which email this is, read off the customer subject, for the APPROVER's notice.

    The approver gets one notice per touch for the same invoice. With the invoice id alone they
    were identical, so a person could not tell a first email from the last reminder they were
    being asked to release, and mail clients folded them into one thread.
    """
    if str(subject).startswith("Last reminder: "):
        return "last reminder"
    if str(subject).startswith("Reminder: "):
        return "reminder"
    if str(subject).startswith("Final notice: "):
        return "final notice"
    if str(subject).startswith("Payment due "):
        return "notice"
    return "first email"


def compose_request_email(*, recipient, subject, body, invoice_id, expires_at, url) -> str:
    return (
        "Failed Payment Helper drafted a payment recovery email. Nothing has been sent, and "
        "nothing will be sent until you approve it.\n\n"
        f"To: {recipient}\n"
        f"Subject: {subject}\n"
        f"Invoice: {invoice_id}\n"
        f"Decide by: {expires_at} UTC\n\n"
        "--- the exact message ---\n"
        f"{body}\n"
        "--- end of message ---\n\n"
        "Open this page to send it or skip it:\n"
        f"{url}\n\n"
        "Opening the page sends nothing. You press Send on the page.\n"
    )


# ---------------------------------------------------------------------------
# Deciding
# ---------------------------------------------------------------------------


def _token_ok(approval: dict | None, token: str) -> bool:
    if not approval or not token:
        return False
    return hmac.compare_digest(approval["token_hash"], hash_token(token))


def view(approval_id: int, token: str, store) -> dict | None:
    """The approval as the approver may see it, or None for a bad token.

    A wrong id and a wrong token are indistinguishable on purpose.
    """
    approval = store.get_approval(approval_id)
    if not _token_ok(approval, token):
        return None
    when = _weekend_hold(approval, store) if approval["status"] == A_PENDING else None
    if when is not None:
        approval["would_send"] = send_window.local_text(when, _timezone_of(approval, store))
    return approval


def _timezone_of(approval: dict, store) -> str:
    """The request's timezone, else the tenant's. A bad name is logged and read as UTC, never raised."""
    name = approval.get("send_timezone") or tenant_config.config_of(store).send_timezone
    try:
        send_window.zone(name)
    except ValueError:
        _log.error(json.dumps({"event": "bad_send_timezone", "approval_id": approval.get("id")}))
        return "UTC"
    return name


def _weekend_hold(approval: dict, store) -> datetime | None:
    """When an approval given now would be sent, if not now. None means send now."""
    if not tenant_config.config_of(store).weekday_send:
        return None
    return send_window.next_send_at(_now_dt(), _timezone_of(approval, store))


def send_due(store) -> dict:
    """Act on every scheduled request whose time has come.

    A Stripe invoice is sent, after the same checks as a tap plus the live paid read. A hand-entered
    one cannot be checked for payment here, so the approver is asked again and nothing is sent until
    they press it. Anything that does not send is reported to the approver.
    """
    from app.store import tenant_gate

    counts: dict[str, int] = {}
    for row in store.due_scheduled():
        gate = tenant_gate(store)
        if gate != "active":
            if gate == "blocked":
                store.resolve_approval(row["id"], A_EXPIRED, by="suspension", only_from=(A_SCHEDULED,))
            continue
        try:
            if row["invoice_id"].startswith(HAND_ENTERED):
                outcome = _ask_again(row, store)
            else:
                outcome = _send_scheduled(row, store)
        except Exception as exc:  # noqa: BLE001 - one bad row must not strand the others
            store.resolve_approval(row["id"], A_FAILED, by="system",
                                   error=f"exception:{type(exc).__name__}", only_from=(A_APPROVED,))
            _log.error(json.dumps({"event": "scheduled_send_failed", "approval_id": row["id"],
                                   "error": type(exc).__name__}))
            outcome = "failed"
        if outcome:
            counts[outcome] = counts.get(outcome, 0) + 1
    return counts


def _send_scheduled(row: dict, store) -> str | None:
    if not store.claim_approval(row["id"], by=row.get("resolved_by") or "schedule",
                                only_from=(A_SCHEDULED,)):
        return None
    result = _decide_after_claim(row["id"], row, store)
    outcome = result["outcome"]
    if outcome == "held":
        # Back in the queue for ten minutes' time, not left pending where no sweep looks.
        later = _now_dt() + timedelta(minutes=HOLD_RETRY_MINUTES)
        store.schedule_approval(row["id"], send_after=_iso(later), expires_at=row["expires_at"],
                                by=row.get("resolved_by") or "schedule")
    elif outcome != "sent":
        _tell_approvers(
            store, f"Scheduled email NOT sent ({row['invoice_id']})",
            f"The email you scheduled for invoice {row['invoice_id']} was not sent.\n\n"
            f"Reason: {result.get('reason') or outcome}\n",
        )
    return outcome


def _ask_again(row: dict, store) -> str | None:
    """Reopen a held hand-entered request and send the approver a fresh link."""
    base = public_base_url()
    token = secrets.token_hex(24)
    expires = _iso(_now_dt() + timedelta(hours=ttl_hours(tenant_config.config_of(store))))
    if not base or not store.reopen_scheduled(row["id"], token_hash=hash_token(token), expires_at=expires):
        return None
    url = f"{base}/approve/{row['id']}?t={token}"
    link_in_body = tuple(w for w in row["body"].split() if w.startswith("https://"))
    _tell_approvers(
        store, f"Still unpaid? Confirm before it sends ({row['invoice_id']})",
        "It is now a weekday. This invoice was entered by hand, so we cannot see whether it has been "
        "paid. Nothing has been sent.\n\n"
        f"To: {row['recipient']}\nSubject: {row['subject']}\n\n"
        f"--- the exact message ---\n{row['body']}\n--- end of message ---\n\n"
        f"Check the money, then open this page and press Send or Skip:\n{url}\n",
        urls=(url, *link_in_body),
    )
    return "asked_again"


def _tell_approvers(store, subject: str, body: str, urls: tuple[str, ...] = ()) -> None:
    config = tenant_config.config_of(store)
    for address in approver_emails(config):
        result = send_operator_alert(config=config, to=address, subject=subject, body=body,
                                     allow_exact_urls=urls)
        if result["status"] != STATUS_SENT:
            _log.error(json.dumps({"event": "approver_not_told", "status": result["status"]}))


def _recheck_before_sending(approval: dict, store) -> str | None:
    """Reasons not to send, evaluated NOW. None means clear."""
    from app.loop import _cooldown_remaining, max_touches
    from app.store import TERMINAL_STATES

    invoice_id = approval["invoice_id"]
    cfg = tenant_config.config_of(store)
    current = store.get_failure(invoice_id)
    if current and current["state"] in TERMINAL_STATES:
        return f"invoice_already_{current['state']}"
    if store.customer_replied(invoice_id):
        return "customer_replied"
    if store.sent_message_count(invoice_id) >= max_touches(cfg):
        return "max_touches_reached"
    row = current or {}
    if _cooldown_remaining(
        store, invoice_id=invoice_id,
        stripe_customer_id=row.get("stripe_customer_id") or row.get("customer_id"),
        config=cfg,
    ) > 0:
        return "cooldown_active"
    expected = hashlib.sha256(approval["body"].encode("utf-8")).hexdigest()
    if not hmac.compare_digest(expected, approval["body_sha256"]):
        return "body_changed_since_request"
    # A request freezes its copy stage. "Last reminder" is only true while the cap says so, and a
    # tenant can raise the cap between request and approval. Read off the stored subject so no
    # schema changes: only the final stage carries this prefix.
    from app import templates
    if str(approval.get("subject", "")).startswith("Last reminder: ") and \
            templates.stage_for(store.sent_message_count(invoice_id) + 1, max_touches(cfg)) != "final":
        return "stage_changed_since_request"
    return None


HOLD_UNREADABLE = "invoice_status_unreadable"
# Invoices entered by hand or from a CSV (app.invoice_chase): unknown to Stripe, no failure row.
HAND_ENTERED = ("manual-", "csv-")


def _live_invoice_blocker(approval: dict, store) -> str | None:
    """Ask Stripe, right before the send, whether the invoice still needs this email.

    A closed invoice returns a reason to cancel. A status that cannot be read, or is anything other
    than plainly ``open``, returns the hold reason: the send waits, it is never assumed safe. No Stripe
    key (the keyless demo) means nothing to ask, so the local checks stand alone.
    """
    from app import stripe_client

    # Asking Stripe about a hand-entered invoice reads as "unreadable" and holds the send for good.
    if approval["invoice_id"].startswith(HAND_ENTERED):
        return None
    try:
        status = stripe_client.read_invoice_status(
            approval["invoice_id"], tenant_config.config_of(store))
    except stripe_client.InvoiceStatusUnreadable:
        return HOLD_UNREADABLE
    if status is None or status == "open":
        return None
    if status in stripe_client.CLOSED_INVOICE_STATUSES:
        return f"invoice_{status}_at_stripe"
    return HOLD_UNREADABLE


def void_for_invoice(store, invoice_id: str, *, reason: str) -> list[int]:
    """Close every open request for an invoice the moment it no longer needs one.

    A paid invoice must not keep a PENDING request. The emailed link is refused at tap time, but a
    Gmail or IMAP draft would stay in Drafts one Send away from dunning someone who has paid, so
    the draft is deleted too. A mailbox failure never leaves the row open: the row is what the
    reconciler and the send path trust, and it is resolved first. Returns the voided approval ids.
    """
    voided: list[int] = []
    for a in store.approvals_for(invoice_id):
        if a["status"] not in (A_PENDING, A_APPROVED, A_SCHEDULED):
            continue
        if not store.resolve_approval(a["id"], A_BLOCKED, by="system", error=reason):
            continue
        voided.append(a["id"])
        if a.get("external_id") and a.get("channel") in ("gmail", "imap"):
            try:
                if a["channel"] == "gmail":
                    from app import gmail_drafts

                    client = gmail_drafts.get_client(tenant_config.config_of(store))
                else:
                    from app import imap_drafts

                    client = imap_drafts.get_client(tenant_config.config_of(store))
                client.delete_draft(a["external_id"])
            except Exception as exc:  # noqa: BLE001 - the row is already closed; say so loudly
                audit_security_event(
                    event="approval_void_draft_delete_failed",
                    detail=f"invoice {invoice_id}: approval {a['id']} voided ({reason}) but its "
                           f"draft could not be deleted: {type(exc).__name__}",
                    severity="error",
                )
    return voided


def decide(
    approval_id: int, token: str, action: str, store, *, by: str = "link",
    principal_authorised: bool = False,
) -> dict:
    """Apply a person's decision. ``action`` is ``approve``, ``send_now`` or ``skip``.

    Returns ``{"ok", "outcome", ...}``. ``outcome`` is one of ``sent``,
    ``scheduled``, ``skipped``, ``blocked``, ``failed``, ``dry_run``, ``expired``,
    ``already_decided``, ``invalid``.
    """
    approval = store.get_approval(approval_id)
    # An authenticated principal has already been authorised by the route (approvals.decide for
    # this approval's tenant); the signed token is the capability for the emailed link only.
    if approval is None or not (principal_authorised or _token_ok(approval, token)):
        audit_security_event(
            event="approval_token_rejected",
            detail=f"approval {approval_id}: token missing or wrong",
        )
        return {"ok": False, "outcome": "invalid"}

    from app.store import tenant_gate

    gate = tenant_gate(store)
    if gate == "unreadable":
        # Cannot tell whether the tenant is live. Refuse WITHOUT writing: the approval stays pending
        # so the approver can try again once the read works.
        return {"ok": False, "outcome": "unavailable"}
    if gate == "blocked":
        # Suspension must not cause a paid customer to be dunned: nothing is sent, and the
        # approval is closed so it cannot be revived by a later resume.
        store.resolve_approval(approval_id, A_EXPIRED, by="suspension", only_from=OPEN_STATES)
        return {"ok": False, "outcome": "suspended"}

    if action == "skip":
        if store.resolve_approval(approval_id, A_SKIPPED, by=by, only_from=OPEN_STATES):
            store.record_message(
                invoice_id=approval["invoice_id"], status=STATUS_SUPPRESSED,
                error="skipped_by_approver",
            )
            return {"ok": True, "outcome": "skipped"}
        return {"ok": False, "outcome": "already_decided", "status": approval["status"]}

    if action not in ("approve", "send_now"):
        return {"ok": False, "outcome": "invalid"}

    when = _weekend_hold(approval, store) if action == "approve" else None
    if when is not None and approval["status"] == A_PENDING and store.schedule_approval(
        approval_id, send_after=_iso(when), expires_at=_iso(when + timedelta(hours=24)), by=by,
    ):
        return {"ok": True, "outcome": "scheduled",
                "send_at": send_window.local_text(when, _timezone_of(approval, store))}

    claim_from = OPEN_STATES if action == "send_now" else (A_PENDING,)
    if when is not None or not store.claim_approval(approval_id, by=by, only_from=claim_from):
        fresh = store.get_approval(approval_id)
        if fresh and fresh["status"] == A_PENDING:
            # Still pending but not claimable: past its deadline.
            store.expire_approvals()
            return {"ok": False, "outcome": "expired"}
        return {"ok": False, "outcome": "already_decided",
                "status": fresh["status"] if fresh else None}

    # The claim moved the row to APPROVED. From here every path must leave it in a terminal
    # state. An exception (a tenant that cannot be resolved, a store error, a transport
    # failure) used to leave it APPROVED forever, never sent and never retried.
    try:
        return _decide_after_claim(approval_id, approval, store)
    except BaseException as exc:
        store.resolve_approval(
            approval_id, A_FAILED, by="system", error=f"exception:{type(exc).__name__}",
            only_from=(A_APPROVED,),
        )
        raise


def _decide_after_claim(approval_id: int, approval: dict, store) -> dict:
    blocker = _recheck_before_sending(approval, store)
    if blocker is None:
        blocker = _live_invoice_blocker(approval, store)
    if blocker == HOLD_UNREADABLE:
        # Could not confirm the invoice is still open. Send nothing, drop nothing: the request goes
        # back to pending with the reason on its row, and the approver is told to try again.
        store.hold_approval(approval_id, reason=blocker)
        audit_security_event(
            event="approval_send_held",
            detail=f"invoice {approval['invoice_id']}: approval {approval_id} held, "
                   "Stripe invoice status unreadable; nothing was sent",
            severity="warning",
        )
        return {"ok": False, "outcome": "held", "reason": blocker}
    if blocker:
        store.resolve_approval(approval_id, A_BLOCKED, by="system", error=blocker,
                               only_from=(A_APPROVED,))
        store.record_message(invoice_id=approval["invoice_id"],
                             status=STATUS_SUPPRESSED, error=blocker)
        return {"ok": False, "outcome": "blocked", "reason": blocker}

    result = send_dunning_email(
        invoice_id=approval["invoice_id"], to=approval["recipient"],
        subject=approval["subject"], body=approval["body"], store=store,
        config=tenant_config.config_of(store),
    )
    if result["status"] == STATUS_SENT:
        from app.store import STATE_MESSAGED

        # The mail has left. Record that FIRST: if the state transition below fails, the approval
        # must still read as sent, never as failed (the outer handler only fails APPROVED rows).
        store.resolve_approval(approval_id, A_SENT, only_from=(A_APPROVED,))
        # A hand-entered invoice has no failure row to move; the send is already on record.
        if not approval["invoice_id"].startswith(HAND_ENTERED):
            store.transition(approval["invoice_id"], STATE_MESSAGED,
                             reason="dunning_email_sent_after_approval")
        return {"ok": True, "outcome": "sent"}
    if result["status"] == STATUS_DRY_RUN:
        store.resolve_approval(approval_id, A_FAILED, by="system", error="dry_run",
                               only_from=(A_APPROVED,))
        return {"ok": False, "outcome": "dry_run"}
    store.resolve_approval(
        approval_id, A_FAILED, by="system",
        error=str(result.get("error") or result["status"]), only_from=(A_APPROVED,),
    )
    return {"ok": False, "outcome": "failed", "reason": result.get("error")}


# ---------------------------------------------------------------------------
# Housekeeping
# ---------------------------------------------------------------------------


def sweep(store) -> dict:
    """Expire overdue requests and reconcile Gmail drafts. Safe to call often."""
    expired = store.expire_approvals()
    for row in expired:
        store.record_message(invoice_id=row["invoice_id"], status=STATUS_SUPPRESSED,
                             error="approval_expired")
        audit_security_event(
            event="approval_expired",
            detail=f"invoice {row['invoice_id']}: nobody decided in time; nothing was sent",
        )
    scheduled = send_due(store)
    reconciled = {}
    mode = approval_mode(tenant_config.config_of(store))
    if mode == MODE_GMAIL:
        from app import gmail_drafts

        reconciled = gmail_drafts.reconcile(store)
    elif mode == MODE_IMAP:
        from app import imap_drafts

        reconciled = imap_drafts.reconcile(store)
    from app import reply_watch

    replies = reply_watch.run_once(store)
    return {"expired": len(expired), "scheduled": scheduled, "gmail": reconciled if mode == MODE_GMAIL else {},
            "imap": reconciled if mode == MODE_IMAP else {}, "replies": replies}


_reconciler_started = False
_reconciler_lock = threading.Lock()


def sweep_all_once(multi: bool) -> list[str]:
    """One pass of the background sweep. Returns the tenants swept (multi) or ``[]``.

    Multi mode sweeps every tenant with an open request, each in its own mode, so expiries are
    recorded and mailbox drafts reconciled without anybody posting /approvals/sweep. One tenant
    failing never stops the others, and nothing here raises.
    """
    from app.store import get_platform, get_store, store_for

    if not multi:
        try:
            sweep(get_store())
        except Exception as exc:  # noqa: BLE001 - a sweep must never die silently
            _log.error(json.dumps({"event": "sweep_failed", "error": type(exc).__name__}))
        return []
    try:
        platform = get_platform()
        tenants = list(platform.tenants_with_pending_approvals())
        from app import reply_watch

        if reply_watch.watch_provider() is not None:
            # Every active tenant, not only those with an open approval: a reply can arrive for an
            # invoice nobody is waiting on. run_once skips a tenant with no mailbox credentials of its own.
            tenants = sorted(set(tenants) | {t["id"] for t in platform.list_tenants() if t["status"] == "active"})
    except Exception as exc:  # noqa: BLE001
        _log.error(json.dumps({"event": "sweep_failed", "error": type(exc).__name__}))
        return []
    done = []
    for tenant in tenants:
        try:
            sweep(store_for(tenant))
            done.append(tenant)
        except Exception as exc:  # noqa: BLE001 - one tenant must not stop the rest
            _log.error(json.dumps({"event": "sweep_failed", "tenant": tenant,
                                   "error": type(exc).__name__}))
    return done


def start_background_sweep(interval_seconds: int = 60, *, allow_in_tests: bool = False) -> bool:
    """Start the sweep thread once. True if it started.

    Single mode: only in gmail or imap mode. Email mode needs no polling, the decision arrives as an
    HTTP request; the mailbox modes have to ask the mailbox whether the draft was sent, so
    something must keep asking. Multi mode: always, over every tenant with an open request, because
    tenants differ in mode and expiries must be recorded for all of them.
    """
    global _reconciler_started
    from app.store import tenancy_mode

    if os.getenv("PYTEST_CURRENT_TEST") and not allow_in_tests:
        # A daemon thread that outlives the test that started it expires approvals in whatever
        # ledger is current when it wakes. Tests that exercise the thread say so.
        return False
    multi = tenancy_mode() == "multi"
    from app import reply_watch
    from app.store import get_store

    if (not multi and approval_mode() not in (MODE_GMAIL, MODE_IMAP) and reply_watch.watch_provider() is None
            and not tenant_config.config_of(get_store()).weekday_send):
        return False
    with _reconciler_lock:
        if _reconciler_started:
            return False
        _reconciler_started = True

    def _loop() -> None:
        import time

        while True:
            sweep_all_once(multi)
            time.sleep(interval_seconds)

    threading.Thread(target=_loop, name="paypilot-approval-sweep", daemon=True).start()
    return True


# ---------------------------------------------------------------------------
# The page
# ---------------------------------------------------------------------------

_PAGE = """<!doctype html>
<html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<meta name="robots" content="noindex,nofollow">
<title>Approve payment recovery email</title>
<style>
body{{font:16px/1.5 system-ui,sans-serif;margin:0;background:#f6f7f9;color:#14181f}}
main{{max-width:640px;margin:0 auto;padding:20px 16px 48px}}
h1{{font-size:1.25rem;margin:0 0 12px}}
dl{{display:grid;grid-template-columns:auto 1fr;gap:4px 12px;margin:0 0 16px}}
dt{{color:#5b6472}}dd{{margin:0;word-break:break-word}}
pre{{white-space:pre-wrap;word-break:break-word;background:#fff;border:1px solid #d6dae1;
border-radius:8px;padding:14px;font:inherit}}
.row{{display:flex;gap:12px;margin-top:16px}}
button{{flex:1;min-height:48px;font:inherit;font-weight:600;border-radius:8px;border:0;cursor:pointer}}
.send{{background:#0b5fff;color:#fff}}.skip{{background:#e8ebf0;color:#14181f}}
.note{{color:#5b6472;font-size:.9rem}}
</style></head><body><main>
{content}
</main></body></html>
"""


def _timing_row(approval: dict) -> str:
    esc = html.escape
    if approval["status"] == A_SCHEDULED:
        when = datetime.fromisoformat(approval["send_after"].replace("Z", "+00:00"))
        return f"<dt>Sends</dt><dd>{esc(send_window.local_text(when, approval.get('send_timezone') or ''))}</dd>"
    return f"<dt>Decide by</dt><dd>{esc(approval['expires_at'])} UTC</dd>"


def render_page(approval: dict | None, token: str, *, notice: str | None = None) -> str:
    """The approval page. Every interpolated value is escaped."""
    esc = html.escape
    if approval is None:
        content = "<h1>This link is not valid</h1><p class=\"note\">Nothing was sent.</p>"
        return _PAGE.format(content=content)
    head = f"<h1>{esc(notice)}</h1>" if notice else "<h1>Approve this email?</h1>"
    details = (
        "<dl>"
        f"<dt>To</dt><dd>{esc(approval['recipient'])}</dd>"
        f"<dt>Subject</dt><dd>{esc(approval['subject'])}</dd>"
        f"<dt>Invoice</dt><dd>{esc(approval['invoice_id'])}</dd>"
        f"<dt>Status</dt><dd>{esc(approval['status'])}</dd>"
        + _timing_row(approval)
        + "</dl>"
        f"<pre>{esc(approval['body'])}</pre>"
    )
    actions = ""
    if approval["status"] in OPEN_STATES:
        t = esc(token, quote=True)
        later = approval.get("would_send")
        if approval["status"] == A_SCHEDULED:
            buttons = [("send", "send_now", "Send now"), ("skip", "skip", "Cancel, send nothing")]
            note = "This exact text is what will be sent. Nothing has been sent yet."
        else:
            buttons = [("send", "approve", "Send on Monday" if later else "Send this email")]
            if later:
                buttons.append(("skip", "send_now", "Send now"))
            buttons.append(("skip", "skip", "Skip, send nothing"))
            note = "This exact text is what will be sent. Opening this page sent nothing."
            if later:
                note = f"It is the weekend, so this waits until {later}. " + note
        inner = "".join(
            f'<button class="{cls}" name="action" value="{val}" type="submit">{label}</button>'
            for cls, val, label in buttons
        )
        actions = (
            f'<div class="row"><form method="post" action="/approve/{int(approval["id"])}" style="display:contents">'
            f'<input type="hidden" name="t" value="{t}">{inner}</form></div>'
            f'<p class="note">{esc(note)}</p>'
        )
    return _PAGE.format(content=head + details + actions)


# What the approver reads when the live Stripe re-read finds the invoice closed. Plain words, and it says
# the thing that matters most: nothing was sent. The generic "the situation changed" told them neither.
CLOSED_NOTICE = {
    "paid": "Not sent: this invoice is already paid at Stripe. Nothing was sent",
    "void": "Not sent: this invoice is already cancelled (void) at Stripe. Nothing was sent",
    "uncollectible": "Not sent: this invoice is already closed at Stripe (marked uncollectible). "
                     "Nothing was sent",
}


def notice_for(result: dict) -> str:
    """The line shown to the approver for a decision result. Specific only where the reason is known."""
    outcome = result.get("outcome", "")
    if outcome == "scheduled":
        return f"Scheduled. It sends {result.get('send_at', 'Monday morning')}. Nothing has been sent yet"
    if outcome == "blocked":
        reason = result.get("reason") or ""
        if reason.startswith("invoice_") and reason.endswith("_at_stripe"):
            status = reason[len("invoice_"):-len("_at_stripe")]
            if status in CLOSED_NOTICE:
                return CLOSED_NOTICE[status]
    return OUTCOME_NOTICE.get(outcome, "Done")


OUTCOME_NOTICE = {
    "sent": "Sent",
    "skipped": "Skipped. Nothing was sent",
    "blocked": "Not sent: the situation changed since the request",
    "failed": "Not sent: the mail provider refused it",
    "dry_run": "Not sent: live sending is switched off",
    "expired": "This request expired. Nothing was sent",
    "already_decided": "Already decided. Nothing more was done",
    "invalid": "This link is not valid",
    "suspended": "This account is paused. Nothing was sent",
    "held": "Not sent: could not confirm with Stripe that this invoice is still unpaid. "
            "Nothing was sent. Try again in a minute",
    "unavailable": "Could not check this account just now. Nothing was sent. Try again in a minute",
}
