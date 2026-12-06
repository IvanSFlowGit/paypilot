"""The output guard must not suppress a first email because the sanctioned link looks secret-shaped.

Stripe links carry a random base64url token. The OpenAI-style pattern `sk-[A-Za-z0-9_-]{16,}`
matches 's', 'k', '-' followed by sixteen token characters anywhere inside one, so about one link in
3,000 was suppressed with failed_output_guard even though it is the exact URL we minted and the
foreign-URL check already trusts it by exact match. These tests keep every guard on."""
import pytest

from app import loop, stripe_client
from app.safety import find_secrets, message_violations
from app.tenant_config import current_config

# A synthetic token with `sk-` plus sixteen token characters in the middle. Not a real Stripe link.
SK_LINK = (
    "https://billing.stripe.com/p/session/"
    "test_HTpmfWt7DEj2MvIxHzQaIloDbETqOFmRt1X1sN3sk-L5xov6ap6_nkOgfObTZe8bTB4Ndx-yoYc8khs"
)
REAL_LOOKING_SECRET = "sk-" + "A1b2C3d4E5f6G7h8I9"


@pytest.fixture
def cfg():
    return current_config()


def test_the_fixture_link_really_is_secret_shaped():
    # Control: if this stops matching, the tests below prove nothing.
    assert find_secrets(SK_LINK)


def test_the_sanctioned_link_is_not_flagged_as_a_secret(cfg):
    body = loop.compose_email_body("Hello there, your card did not go through.", SK_LINK, cfg,
                                   reference="in_1UjhcURp7P3bFVofNCXZlWS4")
    assert message_violations(body, (SK_LINK, cfg.update_url), allow_hosts=False, config=cfg) == []


def test_a_secret_in_the_body_is_still_flagged_beside_the_sanctioned_link(cfg):
    body = loop.compose_email_body(f"Hello, token {REAL_LOOKING_SECRET}.", SK_LINK, cfg)
    violations = message_violations(body, (SK_LINK, cfg.update_url), allow_hosts=False, config=cfg)
    assert any("secret-shaped" in v for v in violations)


def test_a_secret_glued_onto_the_sanctioned_link_is_still_flagged(cfg):
    body = f"Update here: {SK_LINK}{REAL_LOOKING_SECRET}"
    violations = message_violations(body, (SK_LINK,), allow_hosts=False, config=cfg)
    assert violations  # either the foreign-url or the secret check must fire


def test_a_secret_shaped_token_in_a_different_url_is_still_flagged(cfg):
    other = "https://billing.stripe.com/p/session/test_zzzzzzzzzzzzsk-AAAAAAAAAAAAAAAAAAAAAAAA"
    body = f"Update here: {other}"
    violations = message_violations(body, (SK_LINK,), allow_hosts=True, config=cfg)
    assert any("secret-shaped" in v for v in violations)


def test_deliver_recovery_sends_a_link_that_looks_secret_shaped(isolated_store, monkeypatch):
    monkeypatch.setattr(stripe_client, "create_portal_session", lambda cid, *_a, **_k: SK_LINK)
    monkeypatch.setenv("PAYPILOT_APPROVAL_MODE", "off")
    sent = []
    monkeypatch.setattr(loop, "send_dunning_email", lambda **kw: sent.append(kw) or {"status": "sent"})
    isolated_store.record_failure(
        invoice_id="in_1UjhcURp7P3bFVofNCXZlWS4", customer_id="cus_1", amount_minor=4900,
        currency="eur", failure_code="card_declined", stripe_customer_id="cus_1",
    )
    result = loop.deliver_recovery(
        invoice_id="in_1UjhcURp7P3bFVofNCXZlWS4",
        recovery={"message": "Hello there, your card did not go through."},
        row={"customer_email": "me@mine.test", "failure_code": "card_declined"},
        store=isolated_store,
    )
    assert result.get("error") != "failed_output_guard", result
    assert sent, "the email must reach the mailer"


def test_the_blocked_event_names_the_guard_without_leaking_its_content(isolated_store, monkeypatch):
    monkeypatch.setattr(stripe_client, "create_portal_session", lambda cid, *_a, **_k: SK_LINK)
    events = []
    monkeypatch.setattr(loop, "audit_security_event", lambda **kw: events.append(kw))
    loop.deliver_recovery(
        invoice_id="in_1",
        recovery={"message": f"Pay at http://evil.test/steal or use {REAL_LOOKING_SECRET}"},
        row={"customer_email": "me@mine.test", "failure_code": "card_declined"},
        store=isolated_store,
    )
    detail = events[0]["detail"]
    assert "foreign url(s)" in detail and "secret-shaped token(s)" in detail
    assert "evil.test" not in detail and REAL_LOOKING_SECRET not in detail


def test_a_secret_after_the_sanctioned_link_is_still_flagged(cfg):
    # Everything after the link must still be scanned: the link is removed, not the text behind it.
    body = f"Update here:\n{SK_LINK}\n\nReference: in_1\n\nP.S. {REAL_LOOKING_SECRET}"
    violations = message_violations(body, (SK_LINK,), allow_hosts=False, config=cfg)
    assert any("secret-shaped" in v for v in violations)
