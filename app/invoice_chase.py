# Copyright (c) 2026 Ivan Skachek (github.com/IvanSFlowGit)
# PolyForm Noncommercial License 1.0.0 - see LICENSE and NOTICE.
# Commercial use requires a separate licence from the author.
"""A fixed two-step reminder plan for ONE unpaid invoice, by dates and flags only.

Step 1 ("reminder") is due three days before the invoice due date. Step 2 ("notice") is due on the
due date. Nothing else is ever scheduled: no daily or weekly sequence. The decision is arithmetic
over an :class:`InvoiceRecord` and :class:`InvoiceFacts`. No model, no network, no clock: ``today``
is always passed in.

Precedence, highest first: closed (paid or cancelled), a status the plan does not understand
(UNKNOWN, a person decides), disputed, vulnerable, money in flight, a reply received, no due date,
then the dates. Anything that escalates or suppresses comes from deterministic evidence, or the
answer is a hold and a person decides.

This module composes text and decides which step is due. It does not send. A step becomes mail only
through :func:`request_approval_for`, which hands the composed message to ``app.approval`` so a named
person reads the exact text and presses send. It never writes a recipient address or a name into an
invoice record: the greeting and the address are passed in at the moment of approval.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date, timedelta

from app.invoice_rules import InvoiceFacts
from app.invoice_source import InvoiceRecord

#: (step name, days relative to the due date). Two steps, fixed.
STEPS: tuple[tuple[str, int], ...] = (("reminder", -3), ("notice", 0))
STEP_NAMES = tuple(n for n, _ in STEPS)

#: A sentence the operator supplies for the notice, e.g. what happens next. Bounded so it cannot
#: become a second email.
MAX_CONSEQUENCE_CHARS = 240

_SYMBOL = {"usd": "$", "eur": "EUR ", "gbp": "GBP "}


@dataclass(frozen=True)
class Decision:
    """``step`` is the step to send now, or None. ``rule_id`` always says why."""

    step: str | None
    rule_id: str
    send_on: date | None = None


def decide(record: InvoiceRecord, facts: InvoiceFacts, today: date, sent: frozenset[str]) -> Decision:
    """Which step, if any, is due today for this invoice."""
    unknown_sent = set(sent) - set(STEP_NAMES)
    if unknown_sent:
        raise ValueError("sent: names a step that does not exist")
    if record.status in ("paid", "cancelled"):
        return Decision(None, "stop_closed")
    if record.status in ("processing", "unknown"):
        return Decision(None, "hold_status_unknown")
    if facts.disputed:
        return Decision(None, "hold_disputed")
    if facts.vulnerable:
        return Decision(None, "hold_vulnerable")
    if facts.money_in_flight:
        return Decision(None, "hold_money_in_flight")
    if facts.replies_received is not None and facts.replies_received > 0:
        return Decision(None, "stop_replied")
    if record.due is None:
        return Decision(None, "hold_no_due_date")
    # The latest step whose date has arrived and that was not already sent. An earlier step that was
    # missed is superseded, never sent late on the same day as the later one.
    eligible = [(name, record.due + timedelta(days=off)) for name, off in STEPS
                if record.due + timedelta(days=off) <= today]
    if not eligible:
        return Decision(None, "not_yet", record.due + timedelta(days=STEPS[0][1]))
    name, when = eligible[-1]
    if name in sent:
        return Decision(None, "wait_step_sent", when)
    return Decision(name, "send_" + name, when)


def money(record: InvoiceRecord) -> str:
    """The amount as a person writes it, from integer minor units. Two decimal places only."""
    whole, cents = divmod(record.amount_minor, 100)
    prefix = _SYMBOL.get(record.currency, "")
    suffix = "" if prefix else " " + record.currency.upper()
    return f"{prefix}{whole:,}.{cents:02d}{suffix}"


def date_text(d: date) -> str:
    return f"{d.day} {d.strftime('%B')}"


def compose(step: str, record: InvoiceRecord, *, greeting: str, link: str,
            consequence: str | None = None) -> tuple[str, str]:
    """Subject and body for one step. Fixed wording; the only free text is ``consequence``."""
    if step not in STEP_NAMES:
        raise ValueError("step: not a step of this plan")
    if not greeting.strip() or len(greeting) > 60 or "\n" in greeting:
        raise ValueError("greeting: expected one short line")
    if not link.startswith("https://"):
        raise ValueError("link: expected an https payment link")
    if record.due is None:
        raise ValueError("record: no due date")
    amount, due = money(record), date_text(record.due)
    if step == "reminder":
        return (
            f"Reminder: {amount} due on {due}",
            f"Hi {greeting.strip()},\n\nJust a reminder that the balance of {amount} is due on {due}.\n\n"
            f"You can pay here: {link}",
        )
    if consequence is None or not consequence.strip():
        raise ValueError("consequence: the notice needs one sentence saying what happens next")
    if len(consequence) > MAX_CONSEQUENCE_CHARS or "\n" in consequence:
        raise ValueError(f"consequence: expected one line of at most {MAX_CONSEQUENCE_CHARS} characters")
    sentence = consequence.strip()
    if sentence[-1] not in ".!?":
        sentence += "."
    return (
        f"Last reminder: {amount} due today",
        f"Hi {greeting.strip()},\n\nThe balance of {amount} is due today. {sentence}\n\n"
        f"You can pay here: {link}",
    )


def request_approval_for(record: InvoiceRecord, step: str, *, recipient: str, greeting: str,
                         link: str, store, consequence: str | None = None, config=None) -> dict:
    """Compose the step and open a human approval for it. Nothing reaches ``recipient`` from here."""
    from app import approval

    subject, body = compose(step, record, greeting=greeting, link=link, consequence=consequence)
    return approval.request_approval(
        invoice_id=f"{record.source}-{record.invoice_no}-{step}", recipient=recipient, subject=subject,
        body=body, link=link, store=store, config=config,
    )
