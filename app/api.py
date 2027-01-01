# Copyright (c) 2026 Ivan Skachek (github.com/IvanSFlowGit)
# PolyForm Noncommercial License 1.0.0 - see LICENSE and NOTICE.
# Commercial use requires a separate licence from the author.
"""FastAPI surface for PayPilot.

A thin HTTP layer over the recovery graph. It does two jobs:

* Validate the inbound failed-payment webhook with a typed pydantic model
  (:class:`PaymentFailedEvent`).
* Hand the validated event to :func:`app.graph.run_recovery`, which runs the
  seven-node LangGraph flow and returns the recovery ``output``.

All the intelligence lives in the graph/nodes; this module deliberately stays
boring so the request contract is easy to read and the LLM seam (mocked in
tests) is untouched here.

Run locally with::

    uvicorn app.api:app --reload
"""

from __future__ import annotations

import base64
import binascii
import json
import logging
import os
import re
import threading
import time
import uuid
from collections import OrderedDict, deque
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Literal, NoReturn

_log = logging.getLogger("paypilot.access")

from datetime import UTC

from fastapi import Depends, FastAPI, HTTPException, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

from app import access, admin_api, authz
from app.audit import audit_security_event
from app.auth import sign_body, verify_bearer, verify_webhook_signature
from app.bank import routes as bank_routes
from app.bank.consent import ConsentKeyMissing, SqliteConsentStore
from app.chargebee_map import (
    PUBLISHED_FAILURE_EVENTS,
    chargebee_event_to_internal,
    verify_chargebee_shared_secret,
)
from app.decision import (
    DECISION_TOKEN_ENV,
    handle_audit_lookup,
    handle_decision_request,
    handle_outcome_report,
    resolve_client,
)
from app.decision import (
    MAX_BODY_BYTES as DECISION_MAX_BODY_BYTES,
)
from app.decision_audit import SqliteDecisionAudit
from app.graph import run_recovery, run_recovery_batch
from app.loop import (
    CLOSING_EVENT_TYPES,
    HANDLED_EVENT_TYPES,
    ai_disclosure,
    handle_event,
)
from app.loop_subscriptions_map import (
    NOT_CUSTOMER as LOOP_NOT_CUSTOMER,
)
from app.loop_subscriptions_map import (
    UNMAPPED as LOOP_UNMAPPED,
)
from app.loop_subscriptions_map import (
    loop_order_failed_to_internal,
)
from app.nodes import load_customer_records, model_name, use_mock
from app.recharge_map import (
    NOT_CUSTOMER,
    UNMAPPED,
    recharge_charge_to_internal,
    verify_recharge_signature,
)
from app.report import build_report, render_html, sample_report
from app.store import (
    GONE_STATUSES,
    AmbientTenantError,
    get_database,
    get_platform,
    get_store,
    store_for,
    tenancy_mode,
)
from app.stripe_map import verify_stripe_signature
from app.tenant_config import platform_config
from app.unit_receiver import approve_held_return, handle_unit_webhook

app = FastAPI(
    title="PayPilot",
    summary="AI dunning agent that recovers failed payments via RAG + LangGraph.",
    version="0.1.0",
)

app.include_router(admin_api.router)

# The published OpenAPI document used to declare no security scheme on any operation, although every
# route below refuses a missing or wrong bearer token. A reviewer reading the schema saw an open API.
# Auth is enforced inside the handlers rather than through FastAPI dependencies, so the declaration is
# added here, and openapi() raises if a listed operation has been renamed or removed rather than
# publishing a schema that silently loses its security claim. tests/test_openapi_security.py pins both.
_SECURITY_SCHEMES = {
    "clientBearer": {
        "type": "http",
        "scheme": "bearer",
        "description": "The calling client's decision token. Required on every operation that lists it; "
        "a missing or wrong token returns 401, and a deployment with no token configured returns 503.",
    },
    "adminBearer": {
        "type": "http",
        "scheme": "bearer",
        "description": "The admin token. Enforced whenever ADMIN_TOKEN is configured, which the public "
        "demo does; a deployment that leaves it unset allows these routes, so set it.",
    },
}
_SECURITY_BY_OPERATION = {
    ("post", "/decide"): "clientBearer",
    ("get", "/decisions/{invoice_id}"): "clientBearer",
    ("post", "/decisions/{invoice_id}/outcome"): "clientBearer",
    ("get", "/decisions/outcomes/summary"): "clientBearer",
    ("get", "/bank/consents/{consent_id}"): "clientBearer",
    ("get", "/metrics"): "adminBearer",
    ("get", "/recovery-report"): "adminBearer",
    ("get", "/refusals"): "adminBearer",
    ("post", "/returns/held/{invoice_id}/approve"): "adminBearer",
}
_default_openapi = app.openapi


def _openapi_with_security() -> dict:
    schema = _default_openapi()
    schema.setdefault("components", {}).setdefault("securitySchemes", {}).update(_SECURITY_SCHEMES)
    for (method, path), scheme in _SECURITY_BY_OPERATION.items():
        operation = schema["paths"].get(path, {}).get(method)
        if operation is None:
            raise RuntimeError(f"openapi security: {method.upper()} {path} is not in the schema")
        operation["security"] = [{scheme: []}]
    return schema


app.openapi = _openapi_with_security


def _startup_safe(step):
    """Run one startup hook so that a failure never stops the process booting.

    A ledger that cannot be opened, a tenant key that is missing, or a mismatched tenant file
    raised out of a startup hook and killed the process before /health could report the reason.
    Now the failure is logged by class and the app boots. Single mode reports it through
    /health as a 503 with the class name; multi mode has no ambient store to report on.
    """
    import functools

    @functools.wraps(step)
    def run() -> None:
        try:
            step()
        except Exception as exc:  # noqa: BLE001 - a boot step must never take the process down
            logging.getLogger("paypilot").error(
                json.dumps(
                    {
                        "event": "startup_step_failed",
                        "step": step.__name__,
                        "error": type(exc).__name__,
                    }
                )
            )

    return run


@app.on_event("startup")
@_startup_safe
def _warn_default_update_url() -> None:
    """Announce a misconfigured payment-link allowlist instead of silently
    stripping a real link.

    The output-safety guard only lets ``PAYMENT_UPDATE_URL`` through in dunning
    copy. If ``PAYPILOT_UPDATE_URL`` isn't set, the built-in default is the sole
    allowed link, so a real card-update link would be dropped as foreign. Warn
    loudly at boot so the default reads as a misconfiguration, not a trap.
    """
    from app.tenant_config import DEFAULT_UPDATE_URL, UnknownTenant, current_config

    try:
        url = (current_config().update_url or "").strip()
    except UnknownTenant:
        return  # multi mode: each tenant's link is checked where it is used
    # Main warned when the variable was unset OR empty; an empty value is now carried as empty
    # (not the default), so both spellings are checked here.
    if not url or url == DEFAULT_UPDATE_URL:
        from app.safety import PAYMENT_UPDATE_URL

        logging.getLogger("paypilot").warning(
            "PAYPILOT_UPDATE_URL not set; falling back to %s when no Stripe "
            "portal or invoice link can be minted. Stripe-hosted links still "
            "pass the guard by host, so set this only to control the fallback.",
            PAYMENT_UPDATE_URL,
        )


@app.on_event("startup")
@_startup_safe
def _restore_inference_cost() -> None:
    """Re-derive the spend total from the durable audit rows at boot.

    The in-process counter is lost on restart, which on a platform that recycles
    instances means a budget ceiling that resets itself and therefore never
    fires. The total is summed from the append-only ``llm_call`` rows instead,
    so it is a QUERY over the events rather than a snapshot somebody has to
    remember to persist, and it cannot drift from what it describes.

    Logged either way. A restore that folded in zero rows and a restore that
    never ran leave identical totals, and only one of those is working.
    """
    from app.meter import restore_cost_from_audit

    result = restore_cost_from_audit()
    log = logging.getLogger("paypilot")
    if result["restored"]:
        log.info("inference cost restored from audit log: %s rows", result["rows"])
    else:
        log.warning("inference cost NOT restored: %s", result["reason"])


@app.on_event("startup")
@_startup_safe
def _start_wholesale_lead_purge() -> None:
    """Enforce the 90-day limit on undelivered /wholesale requests that the privacy notice states."""
    from app import wholesale_lead

    wholesale_lead.start_purge_loop()


@app.on_event("startup")
@_startup_safe
def _warn_open_auth() -> None:
    """Warn when the endpoint-auth secrets are unset, so demo mode is loud.

    PayPilot's public URL is a credential-free interview demo, so both controls
    fail open when their secret is absent - but that must never be silent. An
    unset ``WEBHOOK_SECRET`` leaves ``/payment-failed`` open (no HMAC check); an
    unset ``ADMIN_TOKEN`` leaves ``/metrics`` open. Secrets are never logged.
    """
    log = logging.getLogger("paypilot")
    if not (os.getenv("WEBHOOK_SECRET") or "").strip():
        log.warning(
            "WEBHOOK_SECRET not set; /payment-failed accepts unsigned requests "
            "(demo mode). Set WEBHOOK_SECRET to require an X-PayPilot-Signature HMAC."
        )
    if not (os.getenv("ADMIN_TOKEN") or "").strip():
        log.warning(
            "ADMIN_TOKEN not set; /metrics is open (demo mode). Set ADMIN_TOKEN "
            "to require a bearer token on admin/metrics routes."
        )
    if not (os.getenv("STRIPE_WEBHOOK_SECRET") or "").strip():
        if _signature_required():
            log.error(
                "STRIPE_WEBHOOK_SECRET not set but signature verification is "
                "required; /webhooks/stripe will reject every event until it is set."
            )
        else:
            log.warning(
                "STRIPE_WEBHOOK_SECRET not set; /webhooks/stripe accepts unsigned "
                "events (demo mode). Unset PAYPILOT_ALLOW_UNSIGNED_WEBHOOKS and set "
                "STRIPE_WEBHOOK_SECRET before pointing a real Stripe "
                "destination at this deployment."
            )
    if not (os.getenv("RECHARGE_CLIENT_SECRET") or "").strip():
        log.warning(
            "RECHARGE_CLIENT_SECRET not set; /webhooks/recharge %s.",
            "rejects every delivery"
            if _signature_required()
            else "accepts unsigned deliveries (demo mode)",
        )
    if not (os.getenv("CHARGEBEE_WEBHOOK_SECRET") or "").strip():
        log.warning(
            "CHARGEBEE_WEBHOOK_SECRET not set; /webhooks/chargebee %s. Chargebee "
            "signs nothing, so this shared secret is the ONLY authentication "
            "available on that route.",
            "rejects every delivery"
            if _signature_required()
            else "accepts unauthenticated deliveries (demo mode)",
        )
    if not (os.getenv("LOOP_WEBHOOK_SECRET") or "").strip():
        log.warning(
            "LOOP_WEBHOOK_SECRET not set; /webhooks/loop %s. Loop's documentation "
            "describes no delivery signing, so this URL secret is the ONLY "
            "authentication available on that route.",
            "rejects every delivery"
            if _signature_required()
            else "accepts unauthenticated deliveries (demo mode)",
        )


def _reject_unauthenticated(
    request: Request,
    *,
    event: str,
    reason: str,
    detail: str,
    status_code: int = 401,
) -> NoReturn:
    """Audit, then reject, one unauthenticated request. The ONLY rejection path.

    There were three separate implementations of "reject unauthenticated" and
    only the Stripe one emitted a security audit event, so an ADMIN_TOKEN brute
    force against /report and /recovery-report produced zero alertable log lines:
    the attack that most needs a trace was the one that left none. Auditing here
    instead of at each ``raise`` means a fourth gated route physically cannot
    forget, and there is one event shape rather than one per call site.

    ``reason`` describes the control that refused and is joined to the route for
    the audit line; it must never carry the supplied token, signature or body.
    ``detail`` is what the caller is told, which stays deliberately vague.
    """
    audit_security_event(
        event=event,
        detail=f"{reason} on {request.url.path}",
        severity="error",
    )
    raise HTTPException(status_code=status_code, detail=detail)


async def require_webhook_signature(request: Request) -> None:
    """Dependency: enforce the X-PayPilot-Signature HMAC when WEBHOOK_SECRET is set.

    Fails open (allows) in demo mode when the secret is unset; otherwise a
    missing or wrong signature is a 401. HMAC is over the raw request body, which
    Starlette caches, so the downstream pydantic body parse still works.
    """
    secret = os.getenv("WEBHOOK_SECRET")
    body = await request.body()
    signature = request.headers.get("x-paypilot-signature")
    if not verify_webhook_signature(body, signature, secret):
        _reject_unauthenticated(
            request,
            event="webhook_signature_rejected",
            reason="X-PayPilot-Signature missing or invalid",
            detail="Invalid or missing X-PayPilot-Signature",
        )


def _admin_token() -> str | None:
    """The one place ADMIN_TOKEN is read for the admin gates, so a strict route cannot drift from it."""
    return os.getenv("ADMIN_TOKEN")


def require_admin(request: Request) -> None:
    """Dependency: enforce a bearer ADMIN_TOKEN on admin/metrics routes when set.

    Fails open (allows) in demo mode when ADMIN_TOKEN is unset.
    """
    token = _admin_token()
    if not verify_bearer(request.headers.get("authorization"), token):
        _reject_unauthenticated(
            request,
            event="admin_token_rejected",
            reason="Admin bearer token missing or invalid",
            detail="Admin bearer token required",
        )


@app.exception_handler(RequestValidationError)
async def _redacting_validation_handler(request: Request, exc: RequestValidationError):
    """422 handler that never echoes the offending input value.

    Pydantic v2 puts the rejected value in each error's ``input`` (and sometimes
    ``ctx``); FastAPI's default 422 body includes it, which would reflect a raw
    email or other submitted PII straight back in the response and access log.
    This strips ``input``/``ctx``/``url`` so only the safe ``type``/``loc``/``msg``
    remain, and logs a count only.
    """
    safe_errors = [
        {k: v for k, v in err.items() if k not in ("input", "ctx", "url")} for err in exc.errors()
    ]
    _log.info(
        json.dumps(
            {
                "event": "validation_error",
                "path": request.url.path,
                "error_count": len(safe_errors),
            }
        )
    )
    return JSONResponse(status_code=422, content={"detail": safe_errors})


@app.exception_handler(Exception)
async def _redacting_exception_handler(request: Request, exc: Exception):
    """500 handler that logs the error type only - never the exception value or
    any state repr - so customer PII can't leak into logs on an error path."""
    _log.error(
        json.dumps(
            {
                "event": "unhandled_error",
                "path": request.url.path,
                "error_type": type(exc).__name__,
            }
        )
    )
    return JSONResponse(status_code=500, content={"detail": "Internal server error"})


_STATIC_DIR = Path(__file__).resolve().parent / "static"
# Serve static assets (the OG preview image). The landing page itself is served
# by the explicit "/" route below so it can stay the site root.
app.mount("/static", StaticFiles(directory=_STATIC_DIR), name="static")
app.mount(
    "/wholesale-ar-demo",
    StaticFiles(directory=_STATIC_DIR / "wholesale-ar-demo", html=True),
    name="wholesale-ar-demo",
)

# Response hardening: conservative headers for a public demo. The CSP allows the
# page's inline <style>/<script> and inline-SVG favicon, but locks everything
# else to same-origin, so the surface stays small.
_SECURITY_HEADERS = {
    "X-Content-Type-Options": "nosniff",
    "X-Frame-Options": "DENY",
    "Referrer-Policy": "strict-origin-when-cross-origin",
    "Strict-Transport-Security": "max-age=31536000; includeSubDomains",
    "Permissions-Policy": "geolocation=(), microphone=(), camera=()",
    "Content-Security-Policy": (
        "default-src 'self'; "
        "style-src 'self' 'unsafe-inline'; "
        "script-src 'self'; "
        "img-src 'self' data:; "
        "connect-src 'self'; "
        "object-src 'none'; "
        "base-uri 'none'; "
        "form-action 'none'; "
        "frame-ancestors 'none'"
    ),
}

# First-party analytics. Off unless FPH_ANALYTICS_HOST names a host on this product's own
# domain; anything else is ignored, so the policy cannot be widened to a third party by a
# mistyped variable. When on, only script-src and connect-src gain that one host.
_ANALYTICS_HOST_RE = re.compile(r"^[a-z0-9-]+\.failedpaymenthelper\.com$")


def _page_csp(base: str, host: str | None) -> str:
    """Return base with one analytics host added to script-src and connect-src."""
    if not host or not _ANALYTICS_HOST_RE.match(host):
        return base
    origin = f"https://{host}"
    return base.replace("script-src 'self';", f"script-src 'self' {origin};").replace(
        "connect-src 'self';", f"connect-src 'self' {origin};"
    )


def _current_csp() -> str:
    """Read per request, never at import, so the setting follows the running environment."""
    return _page_csp(
        _SECURITY_HEADERS["Content-Security-Policy"], os.environ.get("FPH_ANALYTICS_HOST", "").strip().lower()
    )


# Swagger UI (/docs) and ReDoc load their assets from jsDelivr, which the strict
# same-origin CSP above would block, leaving the reviewer-facing API docs blank.
# These paths get a scoped CSP that additionally trusts that one CDN.
_DOCS_PATHS = frozenset({"/docs", "/redoc", "/openapi.json"})
_DOCS_CSP = (
    "default-src 'self'; "
    "style-src 'self' 'unsafe-inline' https://cdn.jsdelivr.net; "
    "script-src 'self' 'unsafe-inline' https://cdn.jsdelivr.net; "
    "img-src 'self' data: https://fastapi.tiangolo.com; "
    "connect-src 'self' https://cdn.jsdelivr.net; "
    "worker-src 'self' blob:; "
    "object-src 'none'; "
    "base-uri 'none'; "
    "frame-ancestors 'none'"
)


# Rate limit on the recovery endpoint. With a real OPENAI_API_KEY set and a
# public URL, an open /payment-failed would let anyone burn API credits, so we
# cap each client to N calls per rolling window. In-memory and per-process (fine
# for a single-instance portfolio deploy). Three defences layer up:
#   * per-IP cap (the normal case),
#   * an LRU ceiling on how many IP buckets we retain, so a flood of unique or
#     spoofed client IPs can't grow memory without bound, and
#   * a global cap across all clients per window, so rotating the client-IP
#     header per request still can't uncap the (real-key) API spend.
# A lock guards the shared state since sync endpoints run in a threadpool.
def _int_env(name: str, default: int, minimum: int = 1) -> int:
    """Config that refuses to crash the app at import.

    `fly secrets set RATE_LIMIT_MAX=` used to brick the deployment at boot with
    a ValueError. app/mailer.py already had this hardening; it was never
    applied here.
    """
    try:
        return max(minimum, int(os.getenv(name, str(default))))
    except (TypeError, ValueError):
        return default


def _float_env(name: str, default: float, minimum: float = 0.0) -> float:
    try:
        return max(minimum, float(os.getenv(name, str(default))))
    except (TypeError, ValueError):
        return default


_RATE_MAX = _int_env("RATE_LIMIT_MAX", 30)
_RATE_WINDOW = _float_env("RATE_LIMIT_WINDOW_SECONDS", 60.0, 1.0)
_RATE_MAX_TRACKED_IPS = _int_env("RATE_LIMIT_MAX_IPS", 10000)
_RATE_GLOBAL_MAX = _int_env("RATE_LIMIT_GLOBAL_MAX", 600)
_rate_lock = threading.Lock()
_rate_hits: OrderedDict[str, deque[float]] = OrderedDict()
_global_hits: deque[float] = deque()


def _client_ip(request: Request) -> str:
    """Resolve the real client IP behind Fly's proxy.

    ``request.client.host`` is the upstream proxy inside Fly, so rate limiting on
    it would lump every visitor into one bucket. Fly's edge sets (and overwrites
    any client-supplied) ``Fly-Client-IP``, so it's the trusted signal; fall back
    to the first ``X-Forwarded-For`` hop, then the socket peer for local runs.
    The global cap below backstops the fact that off-Fly these headers are
    client-spoofable.
    """
    fly_ip = request.headers.get("fly-client-ip")
    if fly_ip:
        return fly_ip.strip()
    fwd = request.headers.get("x-forwarded-for")
    if fwd:
        return fwd.split(",")[0].strip()
    return request.client.host if request.client else "unknown"


def _client_prefix(request: Request) -> str:
    """Coarse client identifier for logs: network prefix, never the full IP.

    Keeps the operational value (spotting one abusive source) without writing
    personal data to disk on every request.
    """
    ip = _client_ip(request)
    if ":" in ip:  # IPv6
        return ":".join(ip.split(":")[:3]) + "::/48"
    parts = ip.split(".")
    return ".".join(parts[:3]) + ".0/24" if len(parts) == 4 else "unknown"


def _rate_limited(client_ip: str) -> bool:
    """Record a hit for ``client_ip`` and report whether it exceeds a limit.

    Returns True (rejected) if either the global window or this client's window
    is full. Empty buckets are evicted and the bucket map is LRU-capped so memory
    stays bounded regardless of how many distinct IPs appear.
    """
    now = time.monotonic()
    with _rate_lock:
        # Global window first: the backstop against client-IP rotation.
        while _global_hits and now - _global_hits[0] > _RATE_WINDOW:
            _global_hits.popleft()
        if len(_global_hits) >= _RATE_GLOBAL_MAX:
            return True

        hits = _rate_hits.get(client_ip)
        if hits is None:
            hits = deque()
            _rate_hits[client_ip] = hits
        _rate_hits.move_to_end(client_ip)  # mark most-recently-used

        while hits and now - hits[0] > _RATE_WINDOW:
            hits.popleft()

        limited = len(hits) >= _RATE_MAX
        if not limited:
            hits.append(now)
            _global_hits.append(now)

        # Reclaim memory: drop this bucket if it drained, and enforce the LRU cap.
        if not hits:
            _rate_hits.pop(client_ip, None)
        while len(_rate_hits) > _RATE_MAX_TRACKED_IPS:
            _rate_hits.popitem(last=False)

        return limited


# Idempotency: dedupe repeated work. Stripe retries webhooks (on timeout/5xx),
# and clients retry POSTs, so we cache the result of a given key and replay it
# instead of re-running the graph (which, in real mode, re-spends the LLM). Keyed
# by the Stripe event id or a client-supplied Idempotency-Key. LRU-capped, locked.
_IDEMPOTENCY_MAX = _int_env("IDEMPOTENCY_MAX", 5000)
_idem_lock = threading.Lock()
_idem_store: OrderedDict[str, dict] = OrderedDict()


def _idem_key(request: Request, prefix: str, supplied: str) -> str:
    """Namespace a client-supplied idempotency key to that client.

    The key is unauthenticated and chosen by the caller. Keyed on its raw value,
    a second caller sending the same string got back the FIRST caller's recovery
    payload: customer name, plan, and amount at risk.

    Binding it to the client ip isolates honest callers. It is NOT a security
    boundary off Fly: _client_ip falls back to client-supplied X-Forwarded-For
    and Fly-Client-IP headers, so an attacker who can spoof those and guess a
    key can still replay. Fly's edge overwrites both, which is what makes this
    sound in the deployed configuration and not in general.
    """
    from app.store import configured_tenant

    # The tenant is part of the key: the same string from the same address must never replay
    # across tenants. These routes serve one ambient tenant (single mode) and fail closed in multi.
    tenant = configured_tenant() if tenancy_mode() == "single" else "-"
    return f"{prefix}:{tenant}:{_client_ip(request)}:{supplied}"


def _idem_get(key: str):
    with _idem_lock:
        if key in _idem_store:
            _idem_store.move_to_end(key)
            return _idem_store[key]
    return None


def _idem_put(key: str, value: dict) -> None:
    with _idem_lock:
        _idem_store[key] = value
        _idem_store.move_to_end(key)
        while len(_idem_store) > _IDEMPOTENCY_MAX:
            _idem_store.popitem(last=False)


# Lightweight in-process metrics. Thread-safe counters exposed at /metrics; no
# external dependency (Prometheus/statsd would be the next step in a real deploy).
_metrics_lock = threading.Lock()
_metrics: dict = {
    "requests_total": 0,
    "by_status": {},
    "rate_limited_total": 0,
    "recoveries_total": 0,
    "expected_recovered_total": 0.0,
    "latency_ms_sum": 0.0,
}


def _record_request(status_code: int, ms: float) -> None:
    # The distribution goes to its own bounded window. The all-time average
    # below is kept rather than replaced, and the two are labelled separately
    # in /metrics, because they are different populations: one is every request
    # since boot, the other is the last LATENCY_WINDOW of them.
    try:
        from app.meter import get_latency_window

        get_latency_window().record(ms)
    except Exception:  # noqa: BLE001 - a metrics write never fails a request
        pass
    with _metrics_lock:
        _metrics["requests_total"] += 1
        code = str(status_code)
        _metrics["by_status"][code] = _metrics["by_status"].get(code, 0) + 1
        _metrics["latency_ms_sum"] += ms
        if status_code == 429:
            _metrics["rate_limited_total"] += 1


def _tally(request: Request, status_code: int) -> None:
    """Durable per-route usage tally (app/usage.py). Never fails the request."""
    try:
        from app import usage

        if not usage.should_record(request.url.path):
            return
        route = request.scope.get("route")
        usage.record(
            request.method,
            getattr(route, "path", None),
            status_code,
            _client_prefix(request),
        )
    except Exception:  # noqa: BLE001 - observability never breaks a request
        pass


def _record_recovery(expected_recovered: float) -> None:
    """Record a completed recovery for the business metrics."""
    with _metrics_lock:
        _metrics["recoveries_total"] += 1
        _metrics["expected_recovered_total"] = round(
            _metrics["expected_recovered_total"] + float(expected_recovered or 0), 2
        )


_INBOUND_MAX_BODY_BYTES = 16_384


def _inbound_gate(request: Request):
    """Rate limit and body cap for the public reply demo, run BEFORE the body is read.

    Validation happens after the body is parsed, so without this a request that fails
    validation is never counted and an oversized body is read whole into memory first.
    """
    if _rate_limited(_client_ip(request)):
        return JSONResponse(
            status_code=429,
            content={"detail": "Rate limit exceeded. Please slow down and retry shortly."},
        )
    length = request.headers.get("content-length", "")
    if not length.isdigit():
        return JSONResponse(status_code=411, content={"detail": "Content-Length is required"})
    if int(length) > _INBOUND_MAX_BODY_BYTES:
        return JSONResponse(
            status_code=413, content={"detail": f"body over {_INBOUND_MAX_BODY_BYTES} bytes"}
        )
    return None


_LEGACY_HOST = "paypilot.fly.dev"
_CANONICAL_ORIGIN = "https://failedpaymenthelper.com"
#: Only public pages are redirected. Webhooks, /health, /billing/update and the
#: decision API stay answering on the old host, because links already sent to
#: customers and processors point there and a redirect would break a POST.
_LEGACY_REDIRECT_PATHS = frozenset(
    {"/", "/pricing", "/terms", "/privacy", "/loadtest", "/ach-returns", "/refusals-sample", "/card-agent",
     "/llms.txt", "/llms-full.txt", "/sitemap.xml", "/robots.txt"}
)


def _legacy_host_redirect(request: Request):
    """301 a GET or HEAD for a public page on the old PayPilot host to the new domain."""
    if request.method not in ("GET", "HEAD"):
        return None
    host = request.headers.get("host", "").split(":")[0].lower()
    if host != _LEGACY_HOST or request.url.path not in _LEGACY_REDIRECT_PATHS:
        return None
    return RedirectResponse(_CANONICAL_ORIGIN + request.url.path, status_code=301)


@app.middleware("http")
async def add_security_headers(request: Request, call_next):
    """Security headers, request id, timing, structured access log, and metrics.

    The API docs get a CDN-friendly CSP so Swagger UI / ReDoc actually render;
    every other path gets the strict same-origin policy. Each request gets an
    X-Request-ID, an X-Process-Time, a JSON access-log line, and a metrics tick.
    """
    moved = _legacy_host_redirect(request)
    if moved is not None:
        return moved
    request_id = uuid.uuid4().hex[:12]
    start = time.monotonic()
    if request.url.path == "/inbound/read" and request.method == "POST":
        refused = _inbound_gate(request)
        if refused is not None:
            return refused
    try:
        response = await call_next(request)
    except Exception:
        # Starlette's ServerErrorMiddleware sits OUTSIDE user middleware, so an
        # unhandled route error re-raises past this block: no security headers,
        # no access-log line, and no metrics tick. A route failing every request
        # reported zero errors, which is a total blind spot on a revenue ledger.
        elapsed_ms = (time.monotonic() - start) * 1000
        _record_request(500, elapsed_ms)
        _tally(request, 500)
        _log.error(
            json.dumps(
                {
                    "request_id": request_id,
                    "method": request.method,
                    "path": request.url.path,
                    "status": 500,
                    "duration_ms": round(elapsed_ms, 1),
                    "client_prefix": _client_prefix(request),
                }
            )
        )
        raise
    elapsed_ms = (time.monotonic() - start) * 1000

    for key, value in _SECURITY_HEADERS.items():
        if key == "Content-Security-Policy" and request.url.path in _DOCS_PATHS:
            response.headers.setdefault(key, _DOCS_CSP)
        elif key == "Content-Security-Policy":
            response.headers.setdefault(key, _current_csp())
        else:
            response.headers.setdefault(key, value)
    response.headers.setdefault("X-Process-Time", f"{elapsed_ms:.1f}ms")
    response.headers.setdefault("X-Request-ID", request_id)
    if response.status_code == 429:
        response.headers.setdefault("Retry-After", str(int(_RATE_WINDOW)))

    _record_request(response.status_code, elapsed_ms)
    _tally(request, response.status_code)
    _log.info(
        json.dumps(
            {
                "request_id": request_id,
                "method": request.method,
                "path": request.url.path,
                "status": response.status_code,
                "duration_ms": round(elapsed_ms, 1),
                # Truncated, not raw. A full IP is personal data under GDPR, and
                # this is a product pitched at payments teams. The prefix is enough
                # to spot an abusive source; the individual is not identifiable.
                "client_prefix": _client_prefix(request),
            }
        )
    )
    return response


def _customers_summary() -> list[dict]:
    """Compact customer list for the demo UI dropdown.

    Includes the most recent failed-payment code so the form can pre-select a
    realistic failure reason per customer.

    Reads through :func:`app.nodes.load_customer_records`, the single loader, so
    a customers.json of the wrong shape degrades to an empty dropdown here
    exactly as it degrades to a generic greeting in the graph, rather than 500ing
    one endpoint and not the other. That includes the nested ``payment_history``:
    the loader normalises it to a list of dicts, so this no longer carries its
    own copy of that check - a copy the graph's own reader did not have, which is
    how the identical file 200'd here and 500'd on /payment-failed.
    """
    out = []
    for r in load_customer_records():
        last_failure = next(
            (
                p.get("failure_code")
                for p in reversed(r["payment_history"])
                if p.get("status") == "failed"
            ),
            None,
        )
        out.append(
            {
                "id": r.get("id"),
                "name": r.get("name"),
                "plan": r.get("plan"),
                "mrr": r.get("mrr"),
                "currency": r.get("currency", "usd"),
                "last_failure_code": last_failure,
            }
        )
    return out


class PaymentFailedEvent(BaseModel):
    """Inbound failed-payment event (e.g. a Stripe ``invoice.payment_failed``).

    Field names match the keys the graph nodes read off ``state['event']``, so
    ``model_dump()`` produces exactly the dict :func:`run_recovery` expects.
    """

    customer_id: str = Field(
        ...,
        min_length=1,
        max_length=64,
        pattern=r"^[A-Za-z0-9_-]+$",
        description="ID matching a record in data/customers.json",
    )
    amount: float = Field(..., ge=0, le=1_000_000, description="Amount that failed to charge")
    currency: str = Field("usd", pattern=r"^[A-Za-z]{3}$", description="ISO currency code")
    failure_code: str = Field(
        ...,
        min_length=1,
        max_length=40,
        pattern=r"^[a-z_]+$",
        description=(
            "Why the charge failed: card_expired | insufficient_funds | "
            "generic_decline | issuer_do_not_retry | card_details_invalid | "
            "direct_debit_not_retried | retries_exhausted"
        ),
    )
    attempt: int = Field(1, ge=1, le=20, description="Which dunning attempt this is (1-based)")


# Response models. These give the OpenAPI docs a precise, typed schema for the
# recovery payload (what a reviewer sees at /docs) and keep the output contract
# explicit. Field order/keys mirror what ``app.nodes.finalize`` assembles.


class RiskModel(BaseModel):
    attempt: int = Field(..., description="Which dunning attempt this is")
    prior_failures: int = Field(..., description="Recent failed charges before this one")
    churn_risk: str = Field(..., description="low | medium | high")
    escalate: bool = Field(..., description="True when the strategy should be escalated")
    human_followup: bool = Field(
        False,
        description=(
            "True when the account's annual value meets PAYPILOT_HIGH_VALUE_ANNUAL, so "
            "someone at the business should also reach out personally"
        ),
    )


class StrategyModel(BaseModel):
    action: str = Field(..., description="Recovery action, e.g. request_card_update")
    retry_in_days: int = Field(..., description="Days until the next retry")
    offer: str = Field(..., description="Human-readable rationale / offer")
    escalated: bool = Field(..., description="True when repeat-failure escalation applied")


class ScheduleModel(BaseModel):
    retry_in_days: int
    next_retry_at: str | None = Field(
        ..., description="Next retry instant (ISO 8601, UTC), or null when no retry will run"
    )
    retry_on: str | None = Field(..., description="Calendar date of the next retry, or null")
    timezone: str = Field("UTC", description="Timezone of the schedule")
    source: str = Field(
        "paypilot_suggestion",
        description="Who set the time: stripe | recharge | paypilot_suggestion | none",
    )


class ImpactModel(BaseModel):
    amount_at_risk: float
    currency: str
    recovery_likelihood: float = Field(..., description="Estimated probability of recovery (0-1)")
    expected_recovered: float
    annual_value_at_risk: float = Field(..., description="MRR annualised, lost if they churn")
    churn_risk: str


class RecoveryResponse(BaseModel):
    """The recovery payload returned by ``POST /payment-failed``."""

    diagnosis: str
    risk: RiskModel
    strategy: StrategyModel
    schedule: ScheduleModel
    message: str = Field(..., description="Drafted dunning email body")
    disclosure: str = Field(
        "",
        description=(
            "AI-assistance disclosure that a real send appends to the body, or "
            "empty when the disclosure is switched off. Carried as its own field, "
            "NOT folded into 'message': the send path composes the final body from "
            "'message' and appends this itself, so merging the two here would put "
            "the disclosure in every sent email twice."
        ),
    )
    impact: ImpactModel


class HealthResponse(BaseModel):
    status: str
    # The commit the running image was built from. See health() for why this
    # is a field rather than something a reader infers from the route list.
    commit: str


class BatchRequest(BaseModel):
    """A batch of failed-payment events (e.g. one billing run's failures)."""

    events: list[PaymentFailedEvent] = Field(
        ..., min_length=1, max_length=50, description="1-50 failed-payment events"
    )


class CurrencyBucket(BaseModel):
    count: int
    total_at_risk: float
    total_expected_recovered: float
    total_annual_value_at_risk: float
    high_risk_count: int


class AggregateModel(BaseModel):
    """Portfolio roll-up across a batch: the recoverable-revenue headline.

    Top-level totals are the primary (most-accounts) currency; ``by_currency``
    carries the full per-currency split so mixed billing runs stay correct.
    """

    count: int = Field(
        ..., description="Invoices in the primary currency: the set the money totals describe"
    )
    total_count: int = Field(0, description="Invoices across every currency")
    total_at_risk: float
    total_expected_recovered: float
    total_annual_value_at_risk: float
    currency: str
    high_risk_count: int = Field(..., description="High churn risk, primary currency")
    high_risk_count_all_currencies: int = 0
    by_currency: dict[str, CurrencyBucket] = {}


class BatchResponse(BaseModel):
    results: list[RecoveryResponse]
    aggregate: AggregateModel


@app.get("/", include_in_schema=False)
def root() -> FileResponse:
    """Serve the PayPilot landing page + live demo UI."""
    return FileResponse(_STATIC_DIR / "index.html")


@app.get("/robots.txt", include_in_schema=False)
def robots() -> FileResponse:
    """Crawler directives (points at the sitemap and welcomes AI engines)."""
    return FileResponse(_STATIC_DIR / "robots.txt", media_type="text/plain")


@app.get("/sitemap.xml", include_in_schema=False)
def sitemap() -> FileResponse:
    """XML sitemap for search engines."""
    return FileResponse(_STATIC_DIR / "sitemap.xml", media_type="application/xml")


@app.get("/llms-full.txt", include_in_schema=False)
def llms_full() -> FileResponse:
    """llms.txt plus the full ACH decision table, for engines that read the long form."""
    return FileResponse(_STATIC_DIR / "llms-full.txt", media_type="text/plain")


@app.get("/llms.txt", include_in_schema=False)
def llms() -> FileResponse:
    """Structured project summary for LLM / answer-engine crawlers (AEO/GEO)."""
    return FileResponse(_STATIC_DIR / "llms.txt", media_type="text/plain")


@app.get("/9bb79b93b9818189cfe6fe608bea1bca.txt", include_in_schema=False)
def indexnow_key() -> FileResponse:
    """IndexNow verification key at site root, so search/AI engines index the site."""
    return FileResponse(
        _STATIC_DIR / "9bb79b93b9818189cfe6fe608bea1bca.txt", media_type="text/plain"
    )


@app.get("/pricing", include_in_schema=False)
def pricing() -> FileResponse:
    """Performance-based pricing page (paid use via Streamflow Solutions)."""
    return FileResponse(_STATIC_DIR / "pricing.html")


@app.get("/card-agent", include_in_schema=False)
def card_agent() -> FileResponse:
    """The failed card payment agent: live demo, customer replies demo and its FAQ, apart from the wholesale lead."""
    return FileResponse(_STATIC_DIR / "card-agent.html")


@app.get("/ach-returns", include_in_schema=False)
def ach_returns() -> FileResponse:
    """The ACH return-code decision table, generated from app/ach_return_map.py.

    Static because the table is fixed: the page is rendered at build time by
    scripts/render_ach_page.py and a test fails if the committed file and the
    module disagree, so there is nothing to compute per request.
    """
    return FileResponse(_STATIC_DIR / "ach-returns.html")


@app.get("/refusals-sample", include_in_schema=False)
def refusals_sample() -> FileResponse:
    """The refusal gates run on invented data, generated by running scripts/refusal_walk.py.

    Static, rendered by scripts/render_refusals_page.py; a test re-renders it and fails the
    build when the committed file and a fresh run disagree. Public on purpose: every row is
    invented, and the live /refusals route stays admin-gated.
    """
    return FileResponse(_STATIC_DIR / "refusals-sample.html")


@app.get("/loadtest", include_in_schema=False)
def loadtest() -> FileResponse:
    """Write-up of the 2026-08-08 concurrency ladder against the ingest path."""
    return FileResponse(_STATIC_DIR / "loadtest.html")


@app.get("/privacy", include_in_schema=False)
def privacy() -> FileResponse:
    """Privacy notice."""
    return FileResponse(_STATIC_DIR / "privacy.html")


@app.get("/terms", include_in_schema=False)
def terms() -> FileResponse:
    """Terms & Conditions for the demo and paid engagements."""
    return FileResponse(_STATIC_DIR / "terms.html")


@app.get("/demo", include_in_schema=False)
def demo_short_address() -> RedirectResponse:
    """The address said out loud in a video, where nobody can tap a link: short enough to type."""
    return RedirectResponse("/wholesale-ar-demo/", status_code=302)


@app.get("/wholesale", include_in_schema=False)
def wholesale() -> FileResponse:
    """The wholesale operator offer. Reached by link only: noindex, not in the sitemap.

    This page, and only this page, may submit its own request form, so its policy says
    ``form-action 'self'``. Every other page keeps ``form-action 'none'``.
    """
    return FileResponse(
        _STATIC_DIR / "wholesale.html",
        headers={"Content-Security-Policy": _current_csp().replace("form-action 'none'", "form-action 'self'")},
    )


#: Requests per client prefix per hour on the wholesale form, and in total per day. In-process
#: counters are enough: the service runs one machine (see fly.toml).
_LEAD_PER_CLIENT_HOUR = 5
_LEAD_PER_DAY = 100
_lead_hits: dict[str, deque] = {}
_lead_all: deque = deque()
_lead_lock = threading.Lock()


def _lead_rate_limited(client: str) -> bool:
    now = time.monotonic()
    with _lead_lock:
        while _lead_all and now - _lead_all[0] > 86400:
            _lead_all.popleft()
        hits = _lead_hits.setdefault(client, deque())
        while hits and now - hits[0] > 3600:
            hits.popleft()
        if len(hits) >= _LEAD_PER_CLIENT_HOUR or len(_lead_all) >= _LEAD_PER_DAY:
            return True
        hits.append(now)
        _lead_all.append(now)
        if len(_lead_hits) > 5000:
            for k in [k for k, v in _lead_hits.items() if not v]:
                del _lead_hits[k]
        return False


def _lead_page(message: str, status: int) -> HTMLResponse:
    from html import escape

    return HTMLResponse(
        "<!doctype html><html lang=\"en\"><head><meta charset=\"utf-8\"><meta name=\"viewport\" content=\"width=device-width,initial-scale=1\">"
        "<meta name=\"robots\" content=\"noindex\"><title>Failed Payment Helper</title></head>"
        "<body style=\"font-family:system-ui,sans-serif;max-width:40rem;margin:3rem auto;padding:0 1rem;line-height:1.5\">"
        f"<h1>{escape(message)}</h1><p><a href=\"/wholesale#request\">Back to the request form</a></p></body></html>",
        status_code=status,
        headers={"Cache-Control": "no-store"},
    )


@app.post("/wholesale/lead", include_in_schema=False)
async def wholesale_lead(request: Request):
    """Take one request for the free ageing report and email it to the operator. See app/wholesale_lead.py."""
    from app import wholesale_lead as wl

    origin = request.headers.get("origin")
    if origin and origin.rstrip("/").split("://", 1)[-1] != request.headers.get("host", ""):
        return _lead_page("That request did not come from this site.", 403)
    if _lead_rate_limited(_client_prefix(request)):
        return _lead_page("Too many requests from your network. Please try again later.", 429)
    body = b""
    async for chunk in request.stream():
        body += chunk
        if len(body) > wl.MAX_BODY_BYTES:
            return _lead_page("That request was too large.", 413)
    try:
        form = wl.parse_form(body)
        if wl.honeypot_tripped(form):
            return RedirectResponse("/wholesale/thanks", status_code=303)
        lead = wl.validate(form)
    except wl.LeadRefused as exc:
        return _lead_page(str(exc), 400)
    try:
        wl.submit(lead)
    except OSError:
        return _lead_page("Sorry, your request did not go through. Please email ivan@streamflow.solutions.", 503)
    return RedirectResponse("/wholesale/thanks", status_code=303)


@app.get("/wholesale/thanks", include_in_schema=False)
def wholesale_thanks() -> FileResponse:
    """What the visitor sees after the form. noindex; carries the CSV template."""
    return FileResponse(_STATIC_DIR / "wholesale-thanks.html", headers={"Cache-Control": "no-store"})


@app.get("/wholesale/markup", include_in_schema=False)
def wholesale_markup() -> FileResponse:
    """Invoice mark-up tool. The file is read in the visitor's browser and never sent here.

    noindex by its own meta tag, and its page policy (connect-src 'none', form-action 'none') is
    tighter than the site default, so the page cannot send the file anywhere even if its script did.
    """
    return FileResponse(_STATIC_DIR / "markup" / "index.html")


@app.get("/billing/update", include_in_schema=False)
def billing_update() -> FileResponse:
    """Static stand-in for the hosted card-update flow.

    The dunning copy links here (the sole allowed URL); in production this would
    be the real hosted card-update page (e.g. Stripe's customer portal). Serving
    a real page kills the 404 an interviewer would hit clicking the link.
    """
    return FileResponse(_STATIC_DIR / "billing-update.html")


@app.get("/config", include_in_schema=False)
def config() -> dict:
    """Front-end bootstrap: demo-mode flag, model, and the customer list.

    ``model`` comes from :func:`app.nodes.model_name`, the same derivation the
    audit event uses, so the public payload cannot advertise a model the request
    is not going to run. Re-deriving it here from ``OPENAI_MODEL`` made
    ``{"mock": true, "model": "gpt-4o-mini"}`` reachable, which is a capability
    claim with nothing behind it.
    """
    return {
        "mock": use_mock(),
        "model": model_name(),
        "customers": _customers_summary(),
    }


# ---------------------------------------------------------------------------
# Human approval of outbound mail. See app/approval.py.
# ---------------------------------------------------------------------------

#: Scoped CSP for the approval page: it needs to POST to itself, which the
#: global ``form-action 'none'`` forbids. No scripts, no remote anything.
_APPROVE_CSP = (
    "default-src 'none'; style-src 'unsafe-inline'; form-action 'self'; "
    "base-uri 'none'; frame-ancestors 'none'"
)
_APPROVE_HEADERS = {
    "Content-Security-Policy": _APPROVE_CSP,
    # The token is in the URL. Do not let it leak through a Referer.
    "Referrer-Policy": "no-referrer",
    "Cache-Control": "no-store",
    "X-Robots-Tag": "noindex, nofollow",
}


def _approval_store(approval_id: int):
    """The store that owns an approval row, resolved from the row. None if there is no such row.

    Single mode has the one store. Multi mode asks the platform which tenant owns the id and binds
    to it; the signed token is then checked against THAT tenant's row, so a link for tenant A can
    never be exercised through tenant B and an unknown id looks the same as a wrong token.
    """
    if tenancy_mode() == "single":
        return get_store()
    platform = get_platform()
    tenant = platform.approval_tenant(approval_id)
    if tenant is None:
        return None
    return store_for(tenant)


@app.get("/approve/{approval_id}", include_in_schema=False)
def approve_page(approval_id: int, t: str = "") -> HTMLResponse:
    """Show the draft. Deliberately sends nothing: mail scanners fetch links."""
    from app import approval

    store = _approval_store(approval_id)
    found = approval.view(approval_id, t, store) if store is not None else None
    status = 200 if found else 404
    return HTMLResponse(
        approval.render_page(found, t), status_code=status, headers=_APPROVE_HEADERS
    )


@app.post("/approve/{approval_id}", include_in_schema=False)
async def approve_decide(approval_id: int, request: Request) -> HTMLResponse:
    """Apply the person's decision. This is the only place a send is triggered."""
    from urllib.parse import parse_qs

    from app import approval

    raw = (await request.body())[:2048].decode("utf-8", errors="replace")
    form = {k: v[0] for k, v in parse_qs(raw).items()}
    token, action = form.get("t", ""), form.get("action", "")
    store = _approval_store(approval_id)
    if store is None:
        return HTMLResponse(
            approval.render_page(None, token, notice="Link not valid"),
            status_code=404,
            headers=_APPROVE_HEADERS,
        )
    result = approval.decide(approval_id, token, action, store)
    found = approval.view(approval_id, token, store)
    notice = approval.notice_for(result)
    code = 200 if result["outcome"] != "invalid" else 404
    return HTMLResponse(
        approval.render_page(found, token, notice=notice),
        status_code=code,
        headers=_APPROVE_HEADERS,
    )


@app.get("/approvals", include_in_schema=False)
def approvals_list(
    request: Request, status: str | None = None, tenant_id: str | None = None
) -> dict:
    """Approval requests, newest first. No bodies, no token hashes.

    A viewer sees the same rows with the recipient address masked.
    """
    store, allowed = _admin_store(request, "approvals.list", tenant_id)
    rows = store.list_approvals(status=status)
    if allowed is not None and not authz.authorize(
        allowed.principal, "approvals.read_recipient", allowed.tenant_id
    ):
        rows = [{**r, "recipient": authz.mask_email(r.get("recipient") or "")} for r in rows]
    return {"approvals": rows}


@app.post("/approvals/{approval_id}/decide", include_in_schema=False)
async def approvals_decide(approval_id: int, request: Request) -> dict:
    """Decide an approval as an authenticated approver (no emailed link needed).

    The signed link stays the way a person acts from an email; this is the same decision made by
    an authenticated principal holding ``approvals.decide``. It goes through ``approval.decide``,
    so the re-check before sending, the tenant-suspension check and the send guards all apply.
    """
    from app import approval

    try:
        body = json.loads((await request.body())[:2048].decode("utf-8") or "{}")
    except ValueError:
        raise HTTPException(status_code=400, detail="Body is not valid JSON") from None
    action = body.get("action") if isinstance(body, dict) else None
    if action not in ("approve", "send_now", "skip"):
        raise HTTPException(status_code=400, detail="action must be approve, send_now or skip")
    if tenancy_mode() == "single":
        require_admin(request)
        store, by = get_store(), "admin"
    else:
        owner = get_platform().approval_tenant(approval_id)
        if owner is None:
            _authorize(request, "approvals.decide", None)  # authenticate first: 401 beats 404
            raise HTTPException(status_code=404, detail="Not found")
        allowed = _authorize(request, "approvals.decide", owner)
        store, by = store_for(allowed.tenant_id), f"principal:{allowed.principal.token_id}"
    result = approval.decide(approval_id, "", action, store, by=by, principal_authorised=True)
    if result["outcome"] == "invalid":
        raise HTTPException(status_code=404, detail="Not found")
    if result["outcome"] == "unavailable":
        raise HTTPException(status_code=503, detail="Try again shortly")
    return result


@app.post("/invoices/{invoice_id}/reply")
async def invoice_reply_route(invoice_id: str, request: Request, tenant_id: str | None = None) -> dict:
    """Record that the customer replied to a dunning email (``replied`` true), or clear it (false).

    While a reply is on file no further automated email goes out for the invoice and any pending
    approval is refused, so a person answers instead. Callable from a helpdesk rule, a mailbox
    filter or by hand. Uses the approvals.decide permission: a person who can release a send can
    hold one. In the published schema because it is the integration point for reply detection.
    """
    store, allowed = _admin_store(request, "approvals.decide", tenant_id)
    try:
        body = json.loads((await request.body())[:1024].decode("utf-8") or "{}")
    except ValueError:
        raise HTTPException(status_code=400, detail="Body is not valid JSON") from None
    replied = body.get("replied") if isinstance(body, dict) else None
    if not isinstance(replied, bool):
        raise HTTPException(status_code=400, detail="replied must be true or false")
    if not re.fullmatch(r"[A-Za-z0-9_\-]{1,64}", invoice_id) or store.get_failure(invoice_id) is None:
        raise HTTPException(status_code=404, detail="Not found")
    by = f"principal:{allowed.principal.token_id}" if allowed is not None else "admin"
    if replied:
        store.mark_customer_replied(invoice_id, by=by)
    else:
        store.clear_customer_reply(invoice_id, by=by)
    return {"invoice_id": invoice_id, "customer_replied": store.customer_replied(invoice_id)}


@app.post("/approvals/sweep", include_in_schema=False)
def approvals_sweep(request: Request, tenant_id: str | None = None) -> dict:
    """Expire overdue requests and reconcile Gmail drafts. Cron-friendly.

    Multi mode: a tenant_admin sweeps its own tenant. A platform_admin naming no tenant sweeps
    every tenant that has an open request.
    """
    from app import approval

    if tenancy_mode() == "single":
        require_admin(request)
        return approval.sweep(get_store())
    if tenant_id is None:
        allowed = _authorize(request, "approvals.sweep_all")
        return {
            "tenants": {
                t: approval.sweep(store_for(t))
                for t in get_platform().tenants_with_pending_approvals()
            }
        }
    allowed = _authorize(request, "approvals.sweep", tenant_id)
    return approval.sweep(store_for(allowed.tenant_id))


@app.on_event("startup")
@_startup_safe
def _start_approval_sweep() -> None:
    from app import approval

    approval.start_background_sweep()


@app.get(
    "/health",
    response_model=HealthResponse,
    responses={503: {"description": "The ledger cannot be opened (see reason)."}},
)
def health() -> dict:
    """Liveness probe used by CI / orchestrators, carrying the build commit.

    Before this field existed, "is the deploy live" was answerable only by
    counting the paths in the published OpenAPI document and comparing that
    count to a local one. That is a proxy, and on 2026-10-17 it was the only
    thing available: the live app served 10 paths while the tree served 16,
    which showed that SOMETHING was behind without saying what.

    Unset reads "unknown" rather than being omitted. An absent field looks
    like an older build of the same image, which is the reassuring reading;
    "unknown" says plainly that the image was built without being told its
    own commit, which is a fact about the build rather than about the deploy.
    """
    commit = (os.getenv("PAYPILOT_COMMIT") or "").strip() or "unknown"
    # Readiness, not just liveness. A process that is up but cannot open its
    # ledger (a file the migration has not converted, or one owned by another
    # tenant) answered 200 here while every store route returned 500, so the
    # deploy was reported healthy and the outage was silent. Multi mode has no
    # ambient store to open, so it is skipped there.
    # Single mode also builds the tenant's config: a stored row whose secrets cannot be decrypted
    # (a rotated or missing PAYPILOT_TENANT_KEY) fails every webhook and the sweep, so it is a 503
    # here too, not a silent 200. The reason is the class name only.
    try:
        if tenancy_mode() == "single":
            get_store()
            from app.tenant_config import current_config

            current_config()
    except Exception as exc:  # reported by class name only, never the message
        return JSONResponse(
            status_code=503,
            content={"status": "unavailable", "commit": commit, "reason": type(exc).__name__},
        )
    return {"status": "ok", "commit": commit}


# The decision slice. Same routes, statuses and bodies as app/lambda_handler.py,
# because both delegate to app/decision.py; tests/test_decision_contract.py
# runs one suite against both. Auth fails CLOSED here, unlike the demo routes.
_REFUSAL_DETAIL = {
    "unauthorised": "Bearer token required",
    "not_found": "Not found",
    "forbidden": "Forbidden",
    "tenant_suspended": "Tenant suspended",
    "tenant_required": "tenant_id required",
}


def _authorize(request: Request, action: str, tenant_id: str | None = None) -> access.Allowed:
    """Multi mode: authenticate the bearer token and authorise ``action``, or raise the refusal."""
    result = access.check(
        get_platform(), request.headers.get("authorization"), action, tenant_id=tenant_id
    )
    if isinstance(result, access.Refused):
        raise HTTPException(
            status_code=result.status, detail=_REFUSAL_DETAIL.get(result.code, "Forbidden")
        )
    return result


def _admin_store(request: Request, action: str, tenant_id: str | None = None):
    """``(store, allowed_or_None)`` for an admin-style route, in whichever mode is running.

    Single mode keeps its documented behaviour (ADMIN_TOKEN, open when unset, the one ambient
    store). Multi mode has no static principal: a bearer token resolves to a principal and
    ``authorize`` decides.
    """
    if tenancy_mode() == "single":
        require_admin(request)
        return get_store(), None
    allowed = _authorize(request, action, tenant_id)
    return store_for(allowed.tenant_id), allowed


@app.exception_handler(AmbientTenantError)
async def _ambient_tenant_handler(request: Request, exc: AmbientTenantError):
    """A route that reaches for the ambient store in multi mode is not available there."""
    return JSONResponse(status_code=404, content={"detail": "Not found"})


_decision_audit = None


def _get_decision_audit() -> SqliteDecisionAudit:
    global _decision_audit
    if _decision_audit is None:
        _decision_audit = SqliteDecisionAudit()
    return _decision_audit


_DECISION_REFUSAL = {
    "unauthorised": (401, {"error": "unauthorised", "detail": "bearer token required"}),
    "not_found": (404, {"error": "not_found", "detail": "not found"}),
    "forbidden": (403, {"error": "forbidden", "detail": "this token may not do that"}),
    "tenant_suspended": (403, {"error": "tenant_suspended", "detail": "tenant is suspended"}),
    "tenant_required": (403, {"error": "forbidden", "detail": "this token may not do that"}),
}


def _decision_client(
    request: Request, action: str = "decide.write"
) -> tuple[JSONResponse | None, str | None]:
    """Return ``(refusal_response_or_None, client_id_or_None)``.

    Returns the client id rather than only the refusal, because every audit read
    and write below it needs the id and the token is the only place it comes from.

    Multi mode: the client id IS the tenant id, taken from a ``tenant_service`` token. The shared
    ``DECISION_API_TOKEN`` map is single-mode only.
    """
    if tenancy_mode() == "multi":
        result = access.check(get_platform(), request.headers.get("authorization"), action)
        if isinstance(result, access.Refused):
            status, body = _DECISION_REFUSAL.get(result.code, _DECISION_REFUSAL["forbidden"])
            return JSONResponse(status_code=status, content=body), None
        return None, result.tenant_id
    refusal, client_id = resolve_client(
        request.headers.get("authorization"), os.getenv(DECISION_TOKEN_ENV)
    )
    if refusal is None:
        return None, client_id
    status, body = refusal
    if status == 401:
        audit_security_event(
            event="decision_token_rejected",
            detail=f"Decision bearer token missing or invalid on {request.url.path}",
            severity="error",
        )
    return JSONResponse(status_code=status, content=body), None


@app.post("/decide")
async def decide_route(request: Request):
    """Rules-table dunning decision, recorded before it is returned."""
    refused, client_id = _decision_client(request)
    if refused is not None:
        return refused
    raw = await request.body()
    if len(raw) > DECISION_MAX_BODY_BYTES:
        return JSONResponse(
            status_code=413,
            content={
                "error": "body_too_large",
                "detail": f"body over {DECISION_MAX_BODY_BYTES} bytes",
            },
        )
    try:
        body = json.loads(raw.decode("utf-8"))
    except ValueError:
        return JSONResponse(
            status_code=400, content={"error": "invalid_body", "detail": "body is not valid JSON"}
        )
    status, payload = handle_decision_request(body, _get_decision_audit(), client_id)
    return JSONResponse(status_code=status, content=payload)


@app.get("/decisions/{invoice_id}")
def decision_lookup_route(invoice_id: str, request: Request):
    """Recorded decisions for one invoice, newest first."""
    refused, client_id = _decision_client(request, "decide.read")
    if refused is not None:
        return refused
    status, payload = handle_audit_lookup(invoice_id, _get_decision_audit(), client_id)
    return JSONResponse(status_code=status, content=payload)


@app.post("/decisions/{invoice_id}/outcome")
async def decision_outcome_route(invoice_id: str, request: Request):
    """Record whether a decision worked: ``paid`` or ``not_paid``.

    In the published schema on purpose. A route hidden from the OpenAPI document
    does not exist commercially, and this is the one that makes the recovery rate
    measurable on the path clients integrate against.
    """
    refused, client_id = _decision_client(request)
    if refused is not None:
        return refused
    raw = await request.body()
    if len(raw) > DECISION_MAX_BODY_BYTES:
        return JSONResponse(
            status_code=413,
            content={
                "error": "body_too_large",
                "detail": f"body over {DECISION_MAX_BODY_BYTES} bytes",
            },
        )
    try:
        body = json.loads(raw.decode("utf-8"))
    except ValueError:
        return JSONResponse(
            status_code=400, content={"error": "invalid_body", "detail": "body is not valid JSON"}
        )
    status, payload = handle_outcome_report(invoice_id, body, _get_decision_audit(), client_id)
    return JSONResponse(status_code=status, content=payload)


@app.get("/decisions/outcomes/summary")
def decision_outcomes_summary_route(request: Request):
    """Decided, paid, not paid and unknown for the calling client.

    Published rather than internal, because the client owns the sending and is
    the only party who can report an outcome, so they are the party entitled to
    see what their own reporting adds up to.
    """
    refused, client_id = _decision_client(request, "decide.read")
    if refused is not None:
        return refused
    from app.report import build_decision_report

    try:
        payload = build_decision_report(client_id, _get_decision_audit())
    except Exception:  # noqa: BLE001 - a read failure is not an empty report
        return JSONResponse(
            status_code=503,
            content={"error": "audit_unavailable", "detail": "audit store unreachable"},
        )
    return JSONResponse(status_code=200, content=payload)


def _latency_snapshot() -> dict:
    """Recent latency distribution, or a stated reason it is unavailable.

    Never an empty dict and never zeros: a snapshot of zeros reads as a fast
    system, which is the reassuring direction, so a read that could not run
    says so instead.
    """
    try:
        from app.meter import get_latency_window

        return get_latency_window().snapshot()
    except Exception as exc:  # noqa: BLE001
        return {"unavailable": f"{type(exc).__name__}: {exc}"}


def _inference_snapshot() -> dict:
    """Token and cost accounting, or a stated reason it is unavailable."""
    try:
        from app.meter import get_cost_meter
        from app.tenant_config import current_config

        return get_cost_meter(current_config()).snapshot()
    except Exception as exc:  # noqa: BLE001
        return {"unavailable": f"{type(exc).__name__}: {exc}"}


@app.get("/metrics")
def metrics(request: Request) -> dict:
    """In-process operational + business metrics as a JSON snapshot.

    Request counts by status, throttling, average latency, and the business
    metric that matters here: how many recoveries have run and the total expected
    recovered value. (Prometheus/statsd would be the next step in a real deploy.)
    """
    if tenancy_mode() == "single":
        require_admin(request)
    else:
        _authorize(request, "metrics.read")
    with _metrics_lock:
        total = _metrics["requests_total"]
        return {
            "requests_total": total,
            "by_status": dict(_metrics["by_status"]),
            "rate_limited_total": _metrics["rate_limited_total"],
            "recoveries_total": _metrics["recoveries_total"],
            "expected_recovered_total": round(_metrics["expected_recovered_total"], 2),
            # All time, since boot. An average is the one statistic that hides
            # a tail, so it is reported BESIDE the distribution rather than
            # instead of it, and the key says which population it covers.
            "avg_latency_ms_all_time": round(_metrics["latency_ms_sum"] / total, 2)
            if total
            else 0.0,
            # Kept under the old name too: /metrics is consumed by things this
            # repository does not own, and silently renaming a published key is
            # a breaking change dressed as a clarification.
            "avg_latency_ms": round(_metrics["latency_ms_sum"] / total, 2) if total else 0.0,
            "latency_recent": _latency_snapshot(),
            "inference": _inference_snapshot(),
            "mock_mode": use_mock(None if tenancy_mode() == "single" else platform_config()),
        }


@app.get("/usage", include_in_schema=False)
def usage_summary(request: Request, days: int = 7, exclude: str = "") -> dict:
    """Who has called which route, from a tally that survives restarts (admin only).

    ``exclude`` is a comma-separated list of client prefixes to leave out, so the owner can
    remove their own traffic and read what is left as everyone else. Hidden from the schema:
    it is an operator view, not part of the product.
    """
    require_admin(request)
    from app import usage

    skip = tuple(p.strip() for p in exclude.split(",") if p.strip())
    return usage.summary(days=days, exclude=skip)


@app.get("/recovery-report")
def recovery_report(request: Request, tenant_id: str | None = None) -> dict:
    """The closed-loop numbers as JSON, computed from the durable ledger.

    Admin-gated: this is revenue data, and the arm breakdown would tell an
    outsider exactly which invoices were deliberately withheld from dunning.
    """
    store, _ = _admin_store(request, "report.read", tenant_id)
    return build_report(store)


@app.get("/refusals")
def refusals(request: Request, tenant_id: str | None = None, limit: int = 100) -> dict:
    """Every refusal for one tenant, from the message store and the decision ledger.

    Admin-gated like the report: the invoice ids and reasons say which invoices were
    deliberately not dunned. Read-only; see ``app/refusals.py``.
    """
    from app.audit import get_audit_log
    from app.refusals import unified

    store, _ = _admin_store(request, "report.read", tenant_id)
    return unified(
        store,
        _get_decision_audit(),
        limit=max(1, min(int(limit), 500)),
        audit_log=get_audit_log(),
        audit_log_scoped=tenancy_mode() == "single",
    )


@app.get("/report/sample", include_in_schema=False)
def sample_report_page() -> HTMLResponse:
    """Public sample of the recovery dashboard.

    The closed loop is the part of this project worth looking at, and the real
    dashboard is admin-gated because it holds revenue data and would reveal
    which invoices were withheld from dunning. This renders the same view over
    a fixed in-memory cohort, labelled as sample data, so a visitor can see the
    shape without anyone's numbers being exposed.
    """
    return HTMLResponse(render_html(sample_report(), sample=True))


@app.get("/report", include_in_schema=False)
def report_page(request: Request, tenant_id: str | None = None) -> HTMLResponse:
    """Human-readable recovery dashboard."""
    store, _ = _admin_store(request, "report.read", tenant_id)
    return HTMLResponse(render_html(build_report(store)))


@app.post(
    "/payment-failed",
    response_model=RecoveryResponse,
    responses={
        401: {"description": "Invalid or missing X-PayPilot-Signature"},
        429: {"description": "Rate limit exceeded"},
    },
    dependencies=[Depends(require_webhook_signature)],
)
def payment_failed(event: PaymentFailedEvent, request: Request):
    """Run a failed-payment event through the recovery graph.

    Returns the graph's ``output`` payload:
    ``{diagnosis, risk, strategy, schedule, message, impact}``, where ``risk``
    scores churn from the attempt count + recent failures, ``strategy`` is
    ``{action, retry_in_days, offer, escalated}``, ``schedule`` pins the concrete
    next-retry time, and ``impact`` quantifies the revenue at stake. Rate limited
    per client IP to protect the (real-mode) LLM budget.
    """
    # Idempotency first: a retried request with the same key replays the cached
    # result without re-running the graph and without counting against the limit.
    idem_key = request.headers.get("idempotency-key")
    if idem_key:
        cached = _idem_get(_idem_key(request, "pf", idem_key))
        if cached is not None:
            return cached

    client_ip = _client_ip(request)
    if _rate_limited(client_ip):
        return JSONResponse(
            status_code=429,
            content={"detail": "Rate limit exceeded. Please slow down and retry shortly."},
        )
    result = run_recovery(event.model_dump())
    _record_recovery(result.get("impact", {}).get("expected_recovered", 0))
    # Show what a real send would append, without changing what a real send
    # composes. The graph's 'message' stays the raw draft, because deliver_recovery
    # feeds exactly that string to compose_email_body, which appends the disclosure
    # itself; folding it in here would double it on every live email.
    payload = {**result, "disclosure": ai_disclosure()}
    if idem_key:
        _idem_put(_idem_key(request, "pf", idem_key), payload)
    return payload


@app.post(
    "/payment-failed/batch",
    response_model=BatchResponse,
    responses={
        401: {"description": "Invalid or missing X-PayPilot-Signature"},
        429: {"description": "Rate limit exceeded"},
    },
    dependencies=[Depends(require_webhook_signature)],
)
def payment_failed_batch(batch: BatchRequest, request: Request):
    """Run a batch of failed-payment events (one billing run) in a single call.

    Returns each event's recovery output plus an ``aggregate`` roll-up: total
    revenue at risk, total expected recovered, and how many accounts are high
    churn risk. Rate limited per client IP; the batch is capped at 50 events.
    """
    idem_key = request.headers.get("idempotency-key")
    if idem_key:
        cached = _idem_get(_idem_key(request, "bt", idem_key))
        if cached is not None:
            return cached

    client_ip = _client_ip(request)
    if _rate_limited(client_ip):
        return JSONResponse(
            status_code=429,
            content={"detail": "Rate limit exceeded. Please slow down and retry shortly."},
        )
    result = run_recovery_batch([event.model_dump() for event in batch.events])
    for r in result["results"]:
        _record_recovery(r.get("impact", {}).get("expected_recovered", 0))
    # Same disclosure the single-event route reports, for the same reason. Batch
    # results are RecoveryResponse too, so leaving this unset would serialise a
    # permanently empty string and quietly claim "no disclosure" on a deployment
    # that does append one.
    disclosure = ai_disclosure()
    result = {
        **result,
        "results": [{**r, "disclosure": disclosure} for r in result["results"]],
    }
    if idem_key:
        _idem_put(_idem_key(request, "bt", idem_key), result)
    return result


def _portfolio_events() -> list[dict]:
    """Build one representative failed-payment event per demo customer."""
    return [
        {
            "customer_id": c["id"],
            "amount": float(c.get("mrr") or 0),
            "currency": c.get("currency") or "usd",
            "failure_code": c.get("last_failure_code") or "generic_decline",
            "attempt": 1,
        }
        for c in _customers_summary()
    ]


class InboundDemoRequest(BaseModel):
    """A customer's reply to a chase, and the invoice it is about. Demo only: nothing is stored."""

    message: str = Field(min_length=1, max_length=4000)
    customer_first_name: str | None = Field(default=None, max_length=40)
    business_name: str = Field(default="Northfield Supplies", min_length=1, max_length=60, pattern=r"^[^\x00-\x1f\x7f-\x9f\u2028\u2029\u200e\u200f\u202a-\u202e\u2066-\u2069]{1,60}$")
    invoice_no: str = Field(default="INV-1001", pattern=r"^[A-Za-z0-9._-]{1,32}$")
    amount: str = Field(default="2500.00", pattern=r"^[0-9]{1,9}(\.[0-9]{1,2})?$")
    currency: str = Field(default="EUR", pattern=r"^[A-Za-z]{3}$")
    due: str | None = Field(default="2026-10-31", pattern=r"^\d{4}-\d{2}-\d{2}$")
    item_label: Literal["invoice", "rent", "service charge"] = "invoice"
    bank_feed: Literal["not_connected", "none", "pending", "booked", "partial", "unreachable"] = Field(
        default="not_connected",
        description="SIMULATED bank feed for the demo: what a connected feed would have shown.",
    )


@app.post(
    "/inbound/read",
    responses={429: {"description": "Rate limit exceeded"}},
)
def inbound_read(body: InboundDemoRequest, request: Request):
    """Read a customer's reply about an invoice and draft one reply for a person to approve.

    Deterministic: no model runs, nothing is stored and nothing is sent. The bank feed is a
    simulated choice in this public demo, so the evidence check can be seen working.
    """
    from datetime import date as _date
    from datetime import datetime as _dt

    from app import in_flight as _fl
    from app import inbound_reader as _ir
    from app import invoice_source as _inv
    from app.bank.provider import Transaction as _Tx

    today = _date.today()
    cur = body.currency.lower()
    try:
        amount_minor = _inv.parse_minor(body.amount, cur)
        due = _inv.parse_date(body.due)
    except _inv.InvoiceError as exc:
        return JSONResponse(status_code=422, content={"detail": str(exc)})
    try:
        ctx = _ir.Context(
            business_name=body.business_name, invoice_no=body.invoice_no, amount_minor=amount_minor,
            currency=cur, customer_first_name=body.customer_first_name, due=due,
            item_label=body.item_label,
        )
    except ValueError as exc:
        return JSONResponse(status_code=422, content={"detail": str(exc)})
    record = _inv.InvoiceRecord(
        source="demo", source_id=body.invoice_no, invoice_no=body.invoice_no,
        customer_ref=_inv.make_customer_ref("demo", "demo-salt-not-a-secret"),
        amount_minor=amount_minor, currency=cur, status="open", due=due,
    )
    verdict = None
    if body.bank_feed != "not_connected":
        obs = []
        if body.bank_feed in ("pending", "booked", "partial"):
            amt = amount_minor // 2 if body.bank_feed == "partial" else amount_minor
            state = "booked" if body.bank_feed == "booked" else "pending"
            tx = _Tx("demo-1", max(amt, 1), cur.upper(), _dt(today.year, today.month, today.day, tzinfo=UTC),
                     f"demo credit {body.invoice_no}")
            obs.append(_fl.Observation(tx, state, today))
        verdict = _fl.assess(record, obs, today, feed_alive=body.bank_feed != "unreachable")
    reading = _ir.read(body.message, today=today, currency=cur)
    check = _ir.check_claim(verdict, ctx)
    reply = _ir.draft(reading, check, ctx)
    return {
        "reading": {
            "intent": reading.intent, "found": list(reading.found), "qualifier": reading.qualifier,
            "confidence": reading.confidence, "claimed_paid_on": str(reading.claimed_paid_on or "") or None,
            "promise_date": str(reading.promise_date or "") or None,
        },
        "payment_check": check,
        "reply": {"subject": reply.subject, "body": reply.body},
        "actions": list(reply.actions),
        "person_must_act": reply.person_must_act,
        "rule_fired": reply.rule_id,
        "draft_only": True,
    }


@app.get("/portfolio-impact", response_model=AggregateModel)
def portfolio_impact(request: Request):
    """Recoverable-revenue roll-up across every demo customer (homepage headline).

    Rate limited: one call fans out to a full recovery run PER demo customer, so
    it amplifies roughly six to one. Unthrottled on a public URL with a real key
    set, it is the cheapest way to burn the API budget - exactly what the
    limiter exists to prevent.
    """
    if _rate_limited(_client_ip(request)):
        return JSONResponse(
            status_code=429,
            content={"detail": "Rate limit exceeded. Please slow down and retry shortly."},
        )
    events = _portfolio_events()
    if not events:
        return {
            "count": 0,
            "total_count": 0,
            "high_risk_count_all_currencies": 0,
            "total_at_risk": 0.0,
            "total_expected_recovered": 0.0,
            "total_annual_value_at_risk": 0.0,
            "currency": "USD",
            "high_risk_count": 0,
            "by_currency": {},
        }
    return run_recovery_batch(events)["aggregate"]


@dataclass
class _WebhookCtx:
    """Everything a webhook core needs to know about WHICH tenant a delivery is for."""

    tenant_id: str
    secret: str
    signature_required: bool
    uniform: bool  # tenant routes answer every authentication failure with one body
    suspended: bool
    config: object | None  # None = the single-mode ambient config (legacy graph call)
    store: Callable[[], object]
    #: Re-read just before a write: an offboarding that landed after this context was built must
    #: not be followed by a write for that tenant.
    still_live: Callable[[], bool] = lambda: True

    @property
    def tag(self) -> str:
        """Prefix that puts the tenant in every idempotency key."""
        return f"{self.tenant_id}:"

    def detail(self, specific: str) -> str:
        return _UNIFORM_WEBHOOK_DETAIL if self.uniform else specific


_UNIFORM_WEBHOOK_DETAIL = "Invalid webhook"
_DUMMY_WEBHOOK_SECRET = "x" * 32
_TENANT_ID_FORMAT = re.compile(r"^[a-z][a-z0-9_]{0,63}$")
_SECRET_ENV = {
    "stripe": "STRIPE_WEBHOOK_SECRET",
    "recharge": "RECHARGE_CLIENT_SECRET",
    "chargebee": "CHARGEBEE_WEBHOOK_SECRET",
    "loop": "LOOP_WEBHOOK_SECRET",
}
_SECRET_FIELD = {
    "stripe": "stripe_webhook_secret",
    "recharge": "recharge_client_secret",
    "chargebee": "chargebee_webhook_secret",
    "loop": "loop_webhook_secret",
}


def _dummy_tenant_lookup() -> None:
    """Do the work a REAL tenant costs before its signature is checked: a tenant row read and a
    secret decrypt. An unknown or malformed tenant id otherwise answers measurably faster."""
    try:
        from app.store import Platform
        from app.tenant_config import decrypt_secrets, encrypt_secrets

        Platform(get_database()).tenant_row("no_such_tenant")
        decrypt_secrets(encrypt_secrets({"k": "v"}))
    except Exception:  # noqa: BLE001 - this is padding; its failure changes nothing
        pass


def _uniform_failure(request: Request, payload: bytes) -> NoReturn:
    """One answer for an unknown, offboarded or unconfigured tenant: same status, same body.

    The HMAC is still computed, against a dummy secret, so the unknown-tenant path does about the
    work of a real signature check and timing does not separate it from a bad signature.
    """
    sign_body(payload, _DUMMY_WEBHOOK_SECRET)
    _dummy_tenant_lookup()
    _reject_unauthenticated(
        request,
        event="webhook_tenant_unavailable",
        reason="tenant unknown, offboarded or not configured",
        detail=_UNIFORM_WEBHOOK_DETAIL,
        status_code=400,
    )


def _suspended_ack(ctx: _WebhookCtx, what: str) -> dict:
    audit_security_event(
        event="webhook_dropped_tenant_suspended",
        detail=f"tenant {ctx.tenant_id}: {what} acknowledged and not processed",
        severity="warning",
    )
    return {"received": True, "handled": False, "reason": "tenant_suspended"}


def _tenant_is_live(tenant_id: str) -> bool:
    from app.store import Platform

    row = Platform(get_database()).tenant_row(tenant_id)
    return row is not None and row["status"] not in GONE_STATUSES


def _tenant_row_ctx(tenant_id: str, provider: str, *, legacy: bool) -> _WebhookCtx | None:
    """Build the context for a tenant in multi mode, or None (the caller answers uniformly)."""
    from app.store import Platform
    from app.tenant_config import TenantConfigError, config_for

    if not _TENANT_ID_FORMAT.match(tenant_id or ""):
        return None
    platform = Platform(get_database())
    row = platform.tenant_row(tenant_id)
    if row is None or row["status"] in GONE_STATUSES:
        return None
    try:
        cfg = config_for(tenant_id, get_database())
    except TenantConfigError:
        return None
    if legacy:
        secret = (os.getenv(_SECRET_ENV[provider]) or "").strip()
        # Multi mode: unsigned is for the reserved demo tenant on its own URL only. The
        # platform-wide flag must not make the legacy URL accept unsigned deliveries for `default`.
        required = True
    else:
        secret = (getattr(cfg, _SECRET_FIELD[provider], "") or "").strip()
        # Unsigned deliveries are decided in code, for the reserved demo tenant only. No flag,
        # no environment value and no stored setting can turn this on for anybody else.
        required = tenant_id != "demo"
    return _WebhookCtx(
        tenant_id=tenant_id,
        secret=secret,
        signature_required=required,
        uniform=not legacy,
        suspended=row["status"] == "suspended",
        config=cfg,
        store=lambda: store_for(tenant_id),
        still_live=lambda: _tenant_is_live(tenant_id),
    )


def _legacy_ctx(provider: str) -> _WebhookCtx | None:
    """The context for the original ``/webhooks/<provider>`` routes.

    Single mode: the ambient tenant and the environment secret, exactly as always. Multi mode:
    the legacy URL resolves to the ``default`` tenant if one exists, keeping its environment
    secret; with no such tenant it answers uniformly.
    """
    if tenancy_mode() == "multi":
        return _tenant_row_ctx("default", provider, legacy=True)
    from app.store import configured_tenant

    return _WebhookCtx(
        tenant_id=configured_tenant(),
        secret=os.getenv(_SECRET_ENV[provider]) or "",
        signature_required=_signature_required(),
        uniform=False,
        suspended=False,
        config=None,
        store=get_store,
    )


def _signature_required() -> bool:
    """True unless unsigned Stripe webhooks have been explicitly allowed.

    **Fails closed by default.** This used to be opt-in - verification was
    skipped unless a secret was set or ``PAYPILOT_ENV=production`` - which meant
    the documented default let an unauthenticated POST write to the revenue
    ledger: forge a recovery, fabricate an amount, choose the recipient, and
    supply the link. An opt-in security control is not a security control, and
    it made a deployment's safety depend on spelling "production" correctly.

    The escape hatch for the public demo is now explicit and single-purpose:
    ``PAYPILOT_ALLOW_UNSIGNED_WEBHOOKS=1``. Someone turning that on in a real
    deployment has written down that they are doing it.
    """
    allowed = (os.getenv("PAYPILOT_ALLOW_UNSIGNED_WEBHOOKS") or "").strip().lower()
    return allowed not in ("1", "true", "yes")


@app.post("/webhooks/stripe", responses={400: {"description": "Invalid signature or payload"}})
async def stripe_webhook(request: Request):
    """Accept the six Stripe events the recovery loop uses.

    ``invoice.payment_failed`` opens a recovery; ``invoice.paid`` /
    ``invoice.payment_succeeded`` close it as recovered; and
    ``customer.subscription.deleted`` closes it as churn.
    ``payment_method.attached`` and ``customer.updated`` (a changed default
    payment method) are recorded as evidence only. Anything else is
    acknowledged with a 200 so Stripe stops redelivering it.

    Signature handling fails closed: a present-but-invalid signature is always a
    400 plus a security audit event, and in a production deployment a missing
    signing secret is a 400 too rather than a silently trusted request.

    Point a Stripe webhook destination (or ``stripe listen --forward-to``) at
    this route, subscribed to those six event types.
    """
    payload = await request.body()
    ctx = _legacy_ctx("stripe")
    if ctx is None:
        _uniform_failure(request, payload)
    return await _stripe_core(request, payload, ctx)


async def _stripe_core(request: Request, payload: bytes, ctx: _WebhookCtx):
    """Verify and process one Stripe delivery for the tenant ``ctx`` describes."""
    secret = ctx.secret
    if secret:
        signature = request.headers.get("stripe-signature", "")
        if not verify_stripe_signature(payload, signature, secret):
            # Either a misconfigured secret or someone forging events at a
            # revenue system. Both warrant an alertable line, never a silent 400.
            # Stripe expects a 4xx body, so this goes through the shared
            # rejection path with its own status code rather than a second
            # audit-then-reject implementation.
            _reject_unauthenticated(
                request,
                event="webhook_signature_rejected",
                reason="Stripe-Signature missing or invalid",
                detail=ctx.detail("Invalid Stripe signature"),
                status_code=400,
            )
    elif ctx.signature_required:
        _reject_unauthenticated(
            request,
            event="webhook_secret_missing",
            reason=(
                "STRIPE_WEBHOOK_SECRET is unset while signature verification is "
                "required; rejecting unsigned webhook"
            ),
            detail=ctx.detail("Webhook signature verification not configured"),
            status_code=400,
        )

    try:
        event = json.loads(payload)
    except json.JSONDecodeError:
        return JSONResponse(status_code=400, content={"detail": "Invalid JSON payload"})
    if not isinstance(event, dict):
        # b'123', b'"x"', b'[]' are valid JSON but not events. Returning 500
        # told Stripe to retry a request that can never succeed.
        return JSONResponse(status_code=400, content={"detail": "Invalid JSON payload"})

    if event.get("type") not in HANDLED_EVENT_TYPES:
        return {"received": True, "handled": False}

    if ctx.suspended and event.get("type") not in CLOSING_EVENT_TYPES:
        # Suspension must not cause a paid customer to be dunned. Closing events (paid, deleted)
        # are still applied below so the ledger stays true; a dunning event is acknowledged so
        # Stripe stops redelivering it, audited with the reason, and dropped.
        audit_security_event(
            event="webhook_dropped_tenant_suspended",
            detail=f"tenant {ctx.tenant_id}: {event.get('type')} acknowledged and not processed",
            severity="warning",
        )
        return {"received": True, "handled": False, "reason": "tenant_suspended"}

    # Stripe retries deliver the same event id; replay the stored result so a
    # retry never double-processes (or double-spends the LLM in real mode).
    event_id = event.get("id")
    if event_id:
        cached = _idem_get(f"stripe:{ctx.tag}{event_id}")
        if cached is not None:
            return {**cached, "idempotent": True}

    # A VERIFIED Stripe webhook skips the shared rate limiter. The global
    # window is shared with the open /payment-failed demo route, so anonymous
    # traffic could fill it and make PayPilot 429 genuine Stripe deliveries -
    # dropping real recoveries to protect a demo. A valid signature is proof
    # the caller is Stripe, and Stripe already rate-limits itself.
    if not secret and _rate_limited(_client_ip(request)):
        return JSONResponse(
            status_code=429,
            content={"detail": "Rate limit exceeded. Please slow down and retry shortly."},
        )

    # Durable dedupe, checked after the in-process cache and before any state
    # change: the cache is lost on restart, and a redelivery that survives a
    # restart must still not move the ledger twice.
    if not ctx.still_live():
        _uniform_failure(request, payload)
    store = ctx.store()
    if not store.mark_event_seen(event_id or "", event.get("type") or "", None):
        return {"received": True, "handled": True, "idempotent": True, "replayed": True}

    # Release the dedupe claim if processing fails, so Stripe's retry is not
    # silently swallowed by the row we just wrote.
    try:
        result = handle_event(event, store)
    except Exception:
        store.forget_event(event_id or "")
        raise
    if not ctx.still_live():
        # The tenant went out of service while this delivery was being processed. Whatever it wrote
        # is erased again, so no row outlives an offboarding.
        store.erase_tenant()

    response: dict = {"received": True, "handled": bool(result.get("handled"))}
    if result.get("recovery") is not None:
        recovery = result["recovery"]
        _record_recovery(recovery.get("impact", {}).get("expected_recovered", 0))
        response["recovery"] = recovery
    else:
        response["result"] = result

    if event_id:
        _idem_put(f"stripe:{ctx.tag}{event_id}", response)
    return response


@app.post("/webhooks/recharge", responses={400: {"description": "Invalid signature or payload"}})
async def recharge_webhook(request: Request):
    """Accept Recharge ``charge/failed`` and ``charge/max_retries_reached`` deliveries.

    Recharge keeps its own retry schedule. PayPilot decides whether the customer
    has to act and drafts the message, and reports Recharge's ``retry_date`` as
    the schedule when Recharge will retry. An error type that is not a payment
    problem (inventory, shipping, tax, test mode) or that PayPilot does not
    recognise is acknowledged and NOT run, so no customer is emailed about it.

    Signature handling matches the Stripe route: an invalid signature is always
    a 400 plus a security audit event, and a missing secret is a 400 unless
    unsigned webhooks were explicitly allowed for the demo.
    """
    payload = await request.body()
    ctx = _legacy_ctx("recharge")
    if ctx is None:
        _uniform_failure(request, payload)
    return await _recharge_core(request, payload, ctx)


async def _recharge_core(request: Request, payload: bytes, ctx: _WebhookCtx):
    """Verify and process one Recharge delivery for the tenant ``ctx`` describes."""
    secret = ctx.secret
    if secret:
        signature = request.headers.get("x-recharge-hmac-sha256", "")
        if not verify_recharge_signature(payload, signature, secret):
            _reject_unauthenticated(
                request,
                event="webhook_signature_rejected",
                reason="X-Recharge-Hmac-Sha256 missing or invalid",
                detail=ctx.detail("Invalid Recharge signature"),
                status_code=400,
            )
    elif ctx.signature_required:
        _reject_unauthenticated(
            request,
            event="webhook_secret_missing",
            reason=(
                "RECHARGE_CLIENT_SECRET is unset while signature verification is "
                "required; rejecting unsigned webhook"
            ),
            detail=ctx.detail("Webhook signature verification not configured"),
            status_code=400,
        )

    try:
        body = json.loads(payload)
    except json.JSONDecodeError:
        return JSONResponse(status_code=400, content={"detail": "Invalid JSON payload"})
    if not isinstance(body, dict) or not isinstance(body.get("charge"), dict):
        return JSONResponse(
            status_code=400, content={"detail": "Expected a Recharge charge payload"}
        )

    charge = body["charge"]
    if not charge.get("error_type"):
        # A charge delivery with no error (paid, created, upcoming) is not ours.
        return {"received": True, "handled": False, "reason": "not_a_failed_charge"}

    translated = recharge_charge_to_internal(body)
    classification = translated["classification"]
    if classification in (NOT_CUSTOMER, UNMAPPED):
        if classification == UNMAPPED:
            logging.getLogger("paypilot").warning(
                "recharge error_type %r is not in the published table; not run",
                translated["error_type"],
            )
        return {
            "received": True,
            "handled": False,
            "reason": classification,
            "error_type": translated["error_type"],
        }

    if ctx.suspended:
        return _suspended_ack(ctx, "recharge charge/failed")

    # Each retry is a separate failure, so the attempt count is part of the key.
    event_key = f"recharge:{ctx.tag}{charge.get('id')}:{charge.get('number_times_tried') or 1}"
    if charge.get("id") is not None:
        cached = _idem_get(event_key)
        if cached is not None:
            return {**cached, "idempotent": True}

    if not secret and _rate_limited(_client_ip(request)):
        return JSONResponse(
            status_code=429,
            content={"detail": "Rate limit exceeded. Please slow down and retry shortly."},
        )

    event = translated["event"]
    recovery = run_recovery(event) if ctx.config is None else run_recovery(event, ctx.config)
    if event.get("recharge_retry_date"):
        # Recharge will retry this charge itself. A customer email now would
        # either duplicate Recharge's own or ask for a card that may be fine, so
        # PayPilot holds it and says why. Diagnosis and schedule still return.
        recovery = {**recovery, "message": None, "message_suppressed": "recharge_retry_scheduled"}
    _record_recovery(recovery.get("impact", {}).get("expected_recovered", 0))
    response = {
        "received": True,
        "handled": True,
        "error_type": translated["error_type"],
        "recovery": {**recovery, "disclosure": ai_disclosure(ctx.config)},
    }
    if charge.get("id") is not None:
        _idem_put(event_key, response)
    return response


@app.post("/webhooks/unit", responses={400: {"description": "Bad signature or payload"}})
async def unit_webhook(request: Request):
    """Receive a Unit delivery: verify, decide each returned ACH payment, record every decision.

    Single-tenant only. Sends, schedules and resubmits nothing. NO LIVE UNIT PAYLOAD HAS REACHED
    THIS ROUTE; see app/unit_receiver.py for what is and is not established.
    """
    if tenancy_mode() == "multi":
        return JSONResponse(
            status_code=404,
            content={"error": "not_available", "detail": "Unit receiver is single-tenant only"},
        )
    raw = await request.body()
    from app.store import configured_tenant

    def _reject(event: str, detail: str) -> None:
        audit_security_event(event=event, detail=detail, severity="error")

    status, payload = handle_unit_webhook(
        raw,
        request.headers.get("x-unit-signature"),
        os.getenv("UNIT_WEBHOOK_SECRET") or "",
        # ALWAYS True, deliberately: this route writes money decisions to the audit table, so it does
        # NOT honour PAYPILOT_ALLOW_UNSIGNED_WEBHOOKS, the public-demo escape hatch. Unset secret = refuse.
        True,
        _get_decision_audit(),
        configured_tenant(),
        on_reject=_reject,
    )
    return JSONResponse(status_code=status, content=payload)


@app.post("/returns/held/{invoice_id}/approve")
async def approve_held_return_route(invoice_id: str, request: Request):
    """A person supplies the ACH code for a Unit return the receiver held; the table decides.

    Body: ``{"code": "R03"}``. Single-tenant only, like the receiver. FAILS CLOSED when
    ``ADMIN_TOKEN`` is unset, unlike the read-only admin routes: this one writes a decision, and a
    demo deployment that leaves the token unset must not let anybody on the internet write one.
    Appends a row beside the hold, sends nothing, and refuses a second approval with 409.
    """
    if tenancy_mode() == "multi":
        return JSONResponse(status_code=404, content={"error": "not_available"})
    if not (_admin_token() or "").strip():
        return JSONResponse(
            status_code=503,
            content={"error": "admin_token_not_configured", "detail": "this route writes; set ADMIN_TOKEN"},
        )
    require_admin(request)
    raw = await request.body()
    if len(raw) > DECISION_MAX_BODY_BYTES:
        return JSONResponse(status_code=413, content={"error": "body_too_large"})
    try:
        body = json.loads(raw.decode("utf-8"))
    except ValueError:
        return JSONResponse(status_code=400, content={"error": "invalid_body"})
    if not isinstance(body, dict):
        return JSONResponse(status_code=400, content={"error": "invalid_body"})
    from app.store import configured_tenant

    status, payload = approve_held_return(invoice_id, body.get("code"), _get_decision_audit(), configured_tenant())
    return JSONResponse(status_code=status, content=payload)


@app.post(
    "/webhooks/chargebee", responses={400: {"description": "Unauthenticated or invalid payload"}}
)
async def chargebee_webhook(request: Request):
    """Accept Chargebee ``payment_failed`` deliveries.

    CHARGEBEE SIGNS NOTHING. Stripe and Recharge both sign the body, so those
    routes verify the bytes. Chargebee's own webhook settings page recommends
    basic authentication or a key in the URL and publishes no HMAC, so the
    strongest check available here is that the caller knew a secret this
    deployment generated. That is weaker than the other two routes by a
    property of Chargebee rather than by a choice made here, and the route says
    so rather than implying parity.

    The secret is read from the only two carriers Chargebee can actually send:
    the basic-auth password, or a ``key`` query parameter in the webhook URL.
    Nothing accepts a bespoke header, because Chargebee cannot be configured to
    send one and a route that read one would never be authenticated in
    production while passing every test here.

    Chargebee keeps its own dunning schedule and emails the customer during it.
    So when the invoice is still in dunning, the diagnosis and the schedule are
    returned and the customer message is HELD, exactly as on the Recharge
    route, because a message now would duplicate one Chargebee is already
    sending.
    """
    payload = await request.body()
    ctx = _legacy_ctx("chargebee")
    if ctx is None:
        _uniform_failure(request, payload)
    return await _chargebee_core(request, payload, ctx)


async def _chargebee_core(request: Request, payload: bytes, ctx: _WebhookCtx):
    """Verify and process one Chargebee delivery for the tenant ``ctx`` describes."""
    secret = (ctx.secret or "").strip()
    if secret:
        provided = request.query_params.get("key")
        if not provided:
            # The basic-auth password, which is the form Chargebee's own page
            # recommends. Parsed here rather than by a dependency so a
            # malformed header is a rejection rather than a 500.
            header = request.headers.get("authorization", "")
            scheme, _, encoded = header.partition(" ")
            if scheme.lower() == "basic":
                try:
                    provided = (
                        base64.b64decode(encoded, validate=True)
                        .decode("utf-8", "replace")
                        .partition(":")[2]
                    )
                except (ValueError, binascii.Error):
                    provided = None
        if not verify_chargebee_shared_secret(provided, secret):
            _reject_unauthenticated(
                request,
                event="webhook_secret_rejected",
                reason="Chargebee shared secret missing or wrong",
                detail=ctx.detail("Invalid Chargebee webhook credentials"),
                status_code=400,
            )
    elif ctx.signature_required:
        _reject_unauthenticated(
            request,
            event="webhook_secret_missing",
            reason=(
                "CHARGEBEE_WEBHOOK_SECRET is unset while webhook authentication "
                "is required; rejecting unauthenticated webhook"
            ),
            detail=ctx.detail("Webhook authentication not configured"),
            status_code=400,
        )

    try:
        body = json.loads(payload)
    except json.JSONDecodeError:
        return JSONResponse(status_code=400, content={"detail": "Invalid JSON payload"})
    if not isinstance(body, dict) or not isinstance(body.get("content"), dict):
        return JSONResponse(
            status_code=400, content={"detail": "Expected a Chargebee event payload"}
        )

    event_type = (body.get("event_type") or "").strip().lower()
    if event_type not in PUBLISHED_FAILURE_EVENTS:
        # Every other event type, published or not, is somebody else's. A
        # payment that succeeded or a subscription that changed is not a
        # failure, and an event type absent from Chargebee's own list is not
        # one either.
        return {
            "received": True,
            "handled": False,
            "reason": "not_a_failed_payment",
            "event_type": event_type or None,
        }

    translated = chargebee_event_to_internal(body)
    classification = translated["classification"]
    if classification in (NOT_CUSTOMER, UNMAPPED):
        if classification == UNMAPPED:
            logging.getLogger("paypilot").warning(
                "chargebee transaction status %r is not in the published enum, or the "
                "event carried no transaction; not run",
                translated["transaction_status"],
            )
        return {
            "received": True,
            "handled": False,
            "reason": classification,
            "transaction_status": translated["transaction_status"],
        }

    # Chargebee's own docs say to expect the same delivery more than once and
    # name the event id as the key, so that is the key rather than a tuple
    # assembled here.
    if ctx.suspended:
        return _suspended_ack(ctx, "chargebee payment_failed")

    event_id = translated["event_id"]
    if event_id:
        cached = _idem_get(f"chargebee:{ctx.tag}{event_id}")
        if cached is not None:
            return {**cached, "idempotent": True}

    if not secret and _rate_limited(_client_ip(request)):
        return JSONResponse(
            status_code=429,
            content={"detail": "Rate limit exceeded. Please slow down and retry shortly."},
        )

    event = translated["event"]
    recovery = run_recovery(event) if ctx.config is None else run_recovery(event, ctx.config)
    if event.get("chargebee_retry_date"):
        recovery = {
            **recovery,
            "message": None,
            "message_suppressed": "chargebee_dunning_in_progress",
        }
    _record_recovery(recovery.get("impact", {}).get("expected_recovered", 0))
    response = {
        "received": True,
        "handled": True,
        "transaction_status": translated["transaction_status"],
        "dunning_status": translated["dunning_status"],
        "gateway": translated["gateway"],
        "recovery": {**recovery, "disclosure": ai_disclosure(ctx.config)},
    }
    if event_id:
        _idem_put(f"chargebee:{ctx.tag}{event_id}", response)
    return response


def _request_is_https(request: Request) -> bool:
    """True when the caller reached us over TLS. Fly terminates TLS and says so in
    ``x-forwarded-proto``; the proxy header is trusted only because the app sits behind it.
    ``PAYPILOT_ALLOW_HTTP_WEBHOOKS=1`` exists for local tests and is never set in production."""
    if (os.getenv("PAYPILOT_ALLOW_HTTP_WEBHOOKS") or "").strip() == "1":
        return True
    proto = (request.headers.get("x-forwarded-proto") or request.url.scheme or "").split(",")[0]
    return proto.strip().lower() == "https"


@app.post("/webhooks/loop", responses={400: {"description": "Unauthenticated or invalid payload"}})
async def loop_webhook(request: Request):
    """Accept Loop Subscriptions ``order/paymentFailed`` deliveries.

    LOOP'S DOCUMENTATION DESCRIBES NO DELIVERY SIGNING, so the strongest check
    available is that the caller knew a secret this deployment generated, carried
    in the URL as ``?key=``. That is weaker than the Stripe and Recharge routes
    by a property of Loop's published surface, and this route says so rather than
    implying parity. A secret in a URL is readable by anything that sees the URL,
    so the route refuses to authenticate over plain HTTP at all.

    Loop runs its own payment recovery and emails the customer during it. The
    diagnosis is always returned; the customer message is HELD unless the payload
    proves Loop has stopped retrying (``retryLeftCount`` of 0). An absent or
    unreadable count is treated as still retrying, because a duplicate message
    is the failure to avoid.
    """
    payload = await request.body()
    ctx = _legacy_ctx("loop")
    if ctx is None:
        _uniform_failure(request, payload)
    return await _loop_core(request, payload, ctx)


async def _loop_core(request: Request, payload: bytes, ctx: _WebhookCtx):
    """Verify and process one Loop delivery for the tenant ``ctx`` describes."""
    secret = (ctx.secret or "").strip()
    if secret:
        if not _request_is_https(request):
            _reject_unauthenticated(
                request,
                event="webhook_insecure_transport",
                reason="Loop URL secret presented over plain HTTP; refusing to authenticate",
                detail=ctx.detail("Webhook must be delivered over HTTPS"),
                status_code=400,
            )
        if not verify_chargebee_shared_secret(request.query_params.get("key"), secret):
            _reject_unauthenticated(
                request,
                event="webhook_secret_rejected",
                reason="Loop shared secret missing or wrong",
                detail=ctx.detail("Invalid Loop webhook credentials"),
                status_code=400,
            )
    elif ctx.signature_required:
        _reject_unauthenticated(
            request,
            event="webhook_secret_missing",
            reason=(
                "LOOP_WEBHOOK_SECRET is unset while webhook authentication "
                "is required; rejecting unauthenticated webhook"
            ),
            detail=ctx.detail("Webhook authentication not configured"),
            status_code=400,
        )

    try:
        body = json.loads(payload)
    except json.JSONDecodeError:
        return JSONResponse(status_code=400, content={"detail": "Invalid JSON payload"})
    if not isinstance(body, dict) or not isinstance(body.get("payload"), dict):
        return JSONResponse(status_code=400, content={"detail": "Expected a Loop event payload"})

    translated = loop_order_failed_to_internal(body)
    classification = translated["classification"]
    if classification in (LOOP_NOT_CUSTOMER, LOOP_UNMAPPED):
        if classification == LOOP_UNMAPPED:
            logging.getLogger("paypilot").warning(
                "loop errorCode %r is not in the published tables, or the body was not a "
                "failed order; not run",
                translated["error_code"],
            )
        return {
            "received": True,
            "handled": False,
            "reason": classification,
            "error_code": translated["error_code"],
        }

    if ctx.suspended:
        return _suspended_ack(ctx, "loop order_payment_failed")

    event_id = translated["event_id"]
    if event_id:
        cached = _idem_get(f"loop:{ctx.tag}{event_id}")
        if cached is not None:
            return {**cached, "idempotent": True}

    if not secret and _rate_limited(_client_ip(request)):
        return JSONResponse(
            status_code=429,
            content={"detail": "Rate limit exceeded. Please slow down and retry shortly."},
        )

    event = translated["event"]
    recovery = run_recovery(event) if ctx.config is None else run_recovery(event, ctx.config)
    if translated["loop_retries_left"] != 0:
        recovery = {**recovery, "message": None, "message_suppressed": "loop_recovery_in_progress"}
    _record_recovery(recovery.get("impact", {}).get("expected_recovered", 0))
    response = {
        "received": True,
        "handled": True,
        "error_code": translated["error_code"],
        "loop_failure_reason": translated["loop_failure_reason"],
        "loop_retries_left": translated["loop_retries_left"],
        "recovery": {**recovery, "disclosure": ai_disclosure(ctx.config)},
    }
    if event_id:
        _idem_put(f"loop:{ctx.tag}{event_id}", response)
    return response


# --- per-tenant webhook URLs -----------------------------------------------
# POST /t/{tenant_id}/webhooks/<provider>. Multi mode only; in single mode they do not exist.
# Unknown tenant, offboarded tenant, bad signature, missing signature and unconfigured secret
# all answer 400 "Invalid webhook".


async def _tenant_webhook(provider: str, tenant_id: str, request: Request):
    if tenancy_mode() != "multi":
        raise HTTPException(status_code=404, detail="Not found")
    payload = await request.body()
    ctx = _tenant_row_ctx(tenant_id, provider, legacy=False)
    if ctx is None:
        _uniform_failure(request, payload)
    core = {
        "stripe": _stripe_core,
        "recharge": _recharge_core,
        "chargebee": _chargebee_core,
        "loop": _loop_core,
    }[provider]
    return await core(request, payload, ctx)


@app.post("/t/{tenant_id}/webhooks/stripe", include_in_schema=False)
async def tenant_stripe_webhook(tenant_id: str, request: Request):
    return await _tenant_webhook("stripe", tenant_id, request)


@app.post("/t/{tenant_id}/webhooks/recharge", include_in_schema=False)
async def tenant_recharge_webhook(tenant_id: str, request: Request):
    return await _tenant_webhook("recharge", tenant_id, request)


@app.post("/t/{tenant_id}/webhooks/chargebee", include_in_schema=False)
async def tenant_chargebee_webhook(tenant_id: str, request: Request):
    return await _tenant_webhook("chargebee", tenant_id, request)


@app.post("/t/{tenant_id}/webhooks/loop", include_in_schema=False)
async def tenant_loop_webhook(tenant_id: str, request: Request):
    return await _tenant_webhook("loop", tenant_id, request)


# --- the bank seam ---------------------------------------------------------
# Thin wrappers. Every decision lives in app/bank/routes.py, which is testable
# with no client and no network, and api.py only maps HTTP onto it.

_consent_store = None


def _get_consent_store() -> SqliteConsentStore:
    """Lazy, because constructing it REFUSES when no key is configured.

    Building it at import would make a deployment with no consent key fail to
    start rather than fail the one route that needs it.
    """
    global _consent_store
    if _consent_store is None:
        _consent_store = SqliteConsentStore()
    return _consent_store


@app.get("/bank/consent/start")
def bank_consent_start_route(request: Request, provider: str, redirect_uri: str):
    """Hand back the bank's own authorize URL plus a state bound to this client."""
    refused, client_id = _decision_client(request)
    if refused is not None:
        return refused
    status, payload = bank_routes.handle_consent_start(
        provider=provider, client_id=client_id, redirect_uri=redirect_uri
    )
    return JSONResponse(status_code=status, content=payload)


@app.get("/bank/consent/callback")
def bank_consent_callback_route(state: str = "", code: str = ""):
    """NO BEARER TOKEN HERE. The browser arrives from the bank, so the state
    is the credential on this hop. See app/bank/state.py, including the
    replay property it does not have."""
    try:
        store = _get_consent_store()
    except ConsentKeyMissing as exc:
        return JSONResponse(
            status_code=503, content={"error": "not_configured", "detail": str(exc)}
        )
    status, payload = bank_routes.handle_consent_callback(state=state, code=code, store=store)
    return JSONResponse(status_code=status, content=payload)


@app.get("/bank/consents/{consent_id}")
def bank_consent_read_route(consent_id: str, request: Request):
    """Read one consent back, scoped to the bearer token's client.

    Metadata only: state, reason, scopes. Never a token."""
    refused, client_id = _decision_client(request)
    if refused is not None:
        return refused
    try:
        store = _get_consent_store()
    except ConsentKeyMissing as exc:
        return JSONResponse(
            status_code=503, content={"error": "not_configured", "detail": str(exc)}
        )
    status, payload = bank_routes.handle_consent_read(
        consent_id=consent_id, client_id=client_id, store=store
    )
    return JSONResponse(status_code=status, content=payload)


@app.post("/webhooks/bank/{provider}")
async def bank_webhook_route(provider: str, request: Request):
    """The adapter's own verify_webhook is the credential.

    Returns 202 rather than 200 for an event that verifies and parses and
    cannot be attributed to a client, because nothing maps an account to a
    client yet and a 200 would be the silent drop.
    """
    raw = await request.body()
    if len(raw) > DECISION_MAX_BODY_BYTES:
        return JSONResponse(
            status_code=413,
            content={
                "error": "body_too_large",
                "detail": f"body over {DECISION_MAX_BODY_BYTES} bytes",
            },
        )
    status, payload = bank_routes.handle_bank_webhook(
        provider=provider, body=raw, headers=dict(request.headers)
    )
    return JSONResponse(status_code=status, content=payload)
