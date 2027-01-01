# Copyright (c) 2026 Ivan Skachek (github.com/IvanSFlowGit)
# PolyForm Noncommercial License 1.0.0 - see LICENSE and NOTICE.
# Commercial use requires a separate licence from the author.
"""The /wholesale request form: validate, email the operator, and never lose a request silently.

One enquiry is three fields: an email address, an optional store name and a count of open
invoices. Nothing else is collected and nothing is written to disk when the email goes out.

Order of events, and why:

1. Validate. A bad request is refused with a reason the visitor can act on.
2. Send one email to the operator through :func:`app.mailer.send_operator_alert`, the same guarded
   transport as every other mail. The visitor's text is untrusted, so it is reduced to plain
   characters before it enters the body, and a body the output guard refuses is a suppressed send.
3. If the send is not ``sent`` (suppressed or failed), the request is appended to a spool file on
   the data volume so it is not lost, and a second alert with NO visitor data says so. If the spool
   cannot be written either, the visitor is told the request did not go through, so nobody is
   thanked for a request that nobody will read.

The spool exists only for failures. It holds an email address, and the privacy notice promises it is
deleted after at most 90 days. :func:`purge_spool` keeps that promise: it runs at startup, every six
hours in a background thread, and before every new entry is written, and the tests pin it.
"""

from __future__ import annotations

import json
import logging
import os
import re
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from urllib.parse import parse_qs

_log = logging.getLogger("paypilot.wholesale_lead")

MAX_BODY_BYTES = 4096
DEFAULT_TO = "ivan@streamflow.solutions"
DEFAULT_FROM = "Failed Payment Helper <alerts@streamflow.solutions>"
MAX_INVOICES = 100_000
SPOOL_MAX_AGE_DAYS = 90

_EMAIL_RE = re.compile(r"^[A-Za-z0-9._%+\-]{1,64}@[A-Za-z0-9\-]+(?:\.[A-Za-z0-9\-]+)+$")
_CONTROL = re.compile(r"[\x00-\x1f\x7f\u2028\u2029]")


class LeadRefused(ValueError):
    """The submission is not acceptable. ``str(exc)`` is safe to show the visitor."""


@dataclass(frozen=True)
class Lead:
    email: str
    store: str
    open_invoices: int


def parse_form(raw: bytes) -> dict[str, str]:
    """Decode an ``application/x-www-form-urlencoded`` body, capped and first-value-wins."""
    if len(raw) > MAX_BODY_BYTES:
        raise LeadRefused("That request was too large.")
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise LeadRefused("That request could not be read.") from exc
    return {k: v[0] for k, v in parse_qs(text, keep_blank_values=True, max_num_fields=12).items()}


def honeypot_tripped(form: dict[str, str]) -> bool:
    """A field real visitors never see. Filled means a script, and the request is dropped quietly."""
    return bool(form.get("website", "").strip())


def _plain(value: str, limit: int) -> str:
    """Printable text only, single spaces, cut to ``limit``."""
    return re.sub(r"\s+", " ", _CONTROL.sub(" ", value)).strip()[:limit]


def validate(form: dict[str, str]) -> Lead:
    email = _plain(form.get("email", ""), 254).lower()
    if not _EMAIL_RE.match(email) or ".." in email:
        raise LeadRefused("Please enter a valid email address.")
    store = _plain(form.get("store", ""), 120)
    raw_count = re.sub(r"[,\s]", "", form.get("open_invoices", ""))
    if not re.fullmatch(r"\d{1,6}", raw_count):
        raise LeadRefused("Please enter the number of open invoices as a whole number, for example 25.")
    count = int(raw_count)
    if count > MAX_INVOICES:
        raise LeadRefused("That number of invoices is too large. Please enter an estimate under 100,000.")
    return Lead(email=email, store=store, open_invoices=count)


def _mail_safe(text: str) -> str:
    """Make visitor text inert for the output guard and for a mail client.

    A web address in the store field would be refused as a foreign link, and a lead nobody receives
    is the failure this module exists to prevent. Dots and colons are spelled out, so the store
    name still reads and nothing in the body can be followed.
    """
    return text.replace("://", " : ").replace(".", " (dot) ")


def compose(lead: Lead) -> tuple[str, str]:
    subject = "Wholesale ageing report request"
    body = (
        "A request arrived on /wholesale.\n\n"
        f"Email: {lead.email}\n"
        f"Store: {_mail_safe(lead.store) or '(not given)'}\n"
        f"Open invoices: {lead.open_invoices}\n\n"
        "Reply to the address above to share the column template and file-sharing instructions."
    )
    return subject, body


def _to() -> str:
    return (os.getenv("FPH_LEAD_TO") or DEFAULT_TO).strip()


def _from() -> str:
    return (os.getenv("FPH_LEAD_FROM") or DEFAULT_FROM).strip()


def spool_path() -> Path:
    explicit = (os.getenv("FPH_LEADS_SPOOL") or "").strip()
    if explicit:
        return Path(explicit)
    return Path(os.getenv("PAYPILOT_DB_PATH") or "data/paypilot.db").resolve().parent / "wholesale_leads_undelivered.jsonl"


def purge_spool(now: datetime | None = None) -> int:
    """Drop spool entries older than ``SPOOL_MAX_AGE_DAYS``; return how many were removed.

    An entry whose date cannot be read is treated as expired rather than kept forever, because the
    promise is a maximum age. The file is rewritten through a temp file and replaced atomically, and
    removed when nothing is left. Any failure is logged and returns 0, so a broken file cannot stop
    a request or the app.
    """
    from datetime import timedelta

    path = spool_path()
    try:
        if not path.exists():
            return 0
        cutoff = (now or datetime.now(UTC)) - timedelta(days=SPOOL_MAX_AGE_DAYS)
        keep, dropped = [], 0
        for line in path.read_text(encoding="utf-8").splitlines():
            if not line.strip():
                continue
            try:
                stamp = datetime.fromisoformat(json.loads(line)["received_at"])
                expired = stamp < cutoff
            except (ValueError, KeyError, TypeError):
                expired = True
            if expired:
                dropped += 1
            else:
                keep.append(line)
        if not dropped:
            return 0
        if keep:
            tmp = path.with_suffix(".tmp")
            fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                fh.write("\n".join(keep) + "\n")
            os.replace(tmp, path)
        else:
            path.unlink()
        return dropped
    except OSError:
        _log.error(json.dumps({"event": "wholesale_lead_spool_purge_failed"}))
        return 0


_purge_thread = None
PURGE_EVERY_SECONDS = 6 * 3600


def start_purge_loop() -> bool:
    """Purge now and then every six hours in a daemon thread. Returns False if already running."""
    global _purge_thread
    import threading
    import time

    if _purge_thread is not None and _purge_thread.is_alive():
        return False

    def loop() -> None:
        while True:
            try:
                purge_spool()
            except Exception:  # noqa: BLE001 - the loop must outlive any one failure
                _log.error(json.dumps({"event": "wholesale_lead_purge_loop_error"}))
            time.sleep(PURGE_EVERY_SECONDS)

    _purge_thread = threading.Thread(target=loop, name="wholesale-lead-purge", daemon=True)
    _purge_thread.start()
    return True


def _spool(lead: Lead, status: str, error: str | None) -> bool:
    purge_spool()
    try:
        path = spool_path()
        path.parent.mkdir(parents=True, exist_ok=True)
        entry = {
            "received_at": datetime.now(UTC).isoformat(timespec="seconds"),
            "email": lead.email,
            "store": lead.store,
            "open_invoices": lead.open_invoices,
            "mail_status": status,
            "mail_error": error,
        }
        fd = os.open(path, os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o600)
        with os.fdopen(fd, "a", encoding="utf-8") as fh:
            fh.write(json.dumps(entry, ensure_ascii=False) + "\n")
        return True
    except OSError:
        return False


def submit(lead: Lead, *, sender=None) -> str:
    """Deliver one request. Returns ``"sent"`` or ``"spooled"``; raises ``OSError`` if neither worked.

    ``sender`` is :func:`app.mailer.send_operator_alert` by default and is injectable for tests.
    """
    from app.mailer import STATUS_SENT, send_operator_alert
    from app.tenant_config import platform_config

    send = sender or send_operator_alert
    cfg = platform_config()
    api_key = cfg.resend_api_key
    subject, body = compose(lead)
    try:
        # The visitor's address is the one link-shaped token in the body, and the output guard would
        # otherwise refuse it as a foreign host. Only that exact, format-validated address is cleared.
        result = send(to=_to(), subject=subject, body=body, api_key=api_key, sender_address=_from(),
                      allow_exact_urls=(lead.email,), config=cfg)
    except Exception as exc:  # noqa: BLE001 - any failure here must end in the spool, not a 500
        result = {"status": "failed", "error": f"exception: {type(exc).__name__}"}
    status = str(result.get("status"))
    if status == STATUS_SENT:
        return "sent"

    error = result.get("error")
    # Loud in the log without the visitor's address.
    _log.error(json.dumps({"event": "wholesale_lead_email_not_delivered", "status": status, "error": error}))
    spooled = _spool(lead, status, error)
    _alert(status, error, spooled, send, api_key)
    if not spooled:
        raise OSError("lead could not be emailed or spooled")
    return "spooled"


def _alert(status: str, error: str | None, spooled: bool, send, api_key: str) -> None:
    """Tell the operator the request email did not go. No visitor data in this message."""
    from app.tenant_config import platform_config

    kept = "It was saved to the spool on the server and nothing is lost." if spooled else "It could NOT be saved. The request is lost; the visitor was shown an error."
    try:
        send(to=_to(), subject="Wholesale request email NOT delivered",
             body=f"A /wholesale request could not be emailed to you.\n\nMail status: {status}\nReason: {error}\n{kept}\n\n"
                  "Read the spool file named in docs/wholesale-leads.md.",
             api_key=api_key, sender_address=_from(), config=platform_config())
    except Exception:  # noqa: BLE001 - the alert failing must not take the request down with it
        _log.error(json.dumps({"event": "wholesale_lead_alert_not_delivered"}))
