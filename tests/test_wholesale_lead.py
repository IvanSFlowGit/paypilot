"""The /wholesale request form: validation, the scoped policy, and what happens when the email does not go."""
from __future__ import annotations

import json
import re
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from app import api, mailer
from app import wholesale_lead as wl

STATIC = Path(__file__).resolve().parents[1] / "app" / "static"
GOOD = "email=buyer.name%40example.com&store=Example+Mill&open_invoices=25"


@pytest.fixture(autouse=True)
def _isolate(tmp_path, monkeypatch):
    monkeypatch.setenv("FPH_LEADS_SPOOL", str(tmp_path / "spool.jsonl"))
    monkeypatch.setenv("RESEND_API_KEY", "re_test_key")
    monkeypatch.setattr(api, "_lead_hits", {})
    api._lead_all.clear()
    yield


class Recorder:
    def __init__(self, *statuses):
        self.calls, self.statuses = [], list(statuses)

    def __call__(self, **kw):
        self.calls.append(kw)
        st = self.statuses.pop(0) if self.statuses else "sent"
        return {"status": st, "provider_message_id": None, "error": None if st == "sent" else f"err_{st}"}


def _post(c, body=GOOD, **headers):
    return c.post("/wholesale/lead", content=body, headers={"content-type": "application/x-www-form-urlencoded", **headers}, follow_redirects=False)


def _spool(tmp_path):
    p = tmp_path / "spool.jsonl"
    return [json.loads(x) for x in p.read_text().splitlines()] if p.exists() else []


def test_only_the_wholesale_page_may_submit_a_form():
    c = TestClient(api.app)
    assert "form-action 'self'" in c.get("/wholesale").headers["content-security-policy"]
    for path in ("/", "/pricing", "/wholesale-ar-demo/", "/wholesale/markup", "/terms"):
        assert "form-action 'none'" in c.get(path).headers["content-security-policy"], path


def test_form_posts_to_the_lead_route_with_the_three_fields_only():
    html = (STATIC / "wholesale.html").read_text(encoding="utf-8")
    form = re.search(r'<form[^>]*>.*?</form>', html, re.S).group(0)
    assert 'action="/wholesale/lead"' in form and 'method="post"' in form
    assert set(re.findall(r'name="([^"]+)"', form)) == {"email", "store", "open_invoices", "website"}


def test_delivered_request_sends_one_email_and_writes_nothing(tmp_path, monkeypatch):
    rec = Recorder("sent")
    monkeypatch.setattr(mailer, "send_operator_alert", rec)
    r = _post(TestClient(api.app))
    assert r.status_code == 303 and r.headers["location"] == "/wholesale/thanks"
    assert len(rec.calls) == 1 and rec.calls[0]["to"] == "ivan@streamflow.solutions"
    assert "buyer.name@example.com" in rec.calls[0]["body"] and "Open invoices: 25" in rec.calls[0]["body"]
    assert _spool(tmp_path) == []


@pytest.mark.parametrize("status", ["suppressed", "failed"])
def test_undelivered_request_is_spooled_and_the_operator_is_alerted(tmp_path, monkeypatch, status):
    rec = Recorder(status, "sent")
    monkeypatch.setattr(mailer, "send_operator_alert", rec)
    r = _post(TestClient(api.app))
    assert r.status_code == 303
    assert len(rec.calls) == 2
    alert = rec.calls[1]
    assert "NOT delivered" in alert["subject"] and status in alert["body"]
    assert "buyer.name" not in alert["body"] and "example.com" not in alert["body"]
    (row,) = _spool(tmp_path)
    assert row["email"] == "buyer.name@example.com" and row["mail_status"] == status and row["open_invoices"] == 25


def test_sender_that_raises_is_treated_as_a_failed_send(tmp_path, monkeypatch):
    calls = []

    def boom(**kw):
        calls.append(kw)
        raise RuntimeError("provider down")

    monkeypatch.setattr(mailer, "send_operator_alert", boom)
    assert _post(TestClient(api.app)).status_code == 303
    assert len(_spool(tmp_path)) == 1 and len(calls) == 2


def test_nothing_is_thanked_when_it_was_neither_sent_nor_kept(monkeypatch):
    monkeypatch.setattr(mailer, "send_operator_alert", Recorder("failed", "failed"))
    monkeypatch.setenv("FPH_LEADS_SPOOL", "/proc/forbidden/dir/spool.jsonl")
    r = _post(TestClient(api.app))
    assert r.status_code == 503 and "did not go through" in r.text


def test_real_guard_accepts_the_body_with_only_the_visitors_exact_address_cleared():
    """The real output guard, not a stub."""
    from app.safety import message_violations
    from app.tenant_config import platform_config

    cfg = platform_config()
    for email, store in [("first.last@example.co.uk", "Mill & Co. Foods Ltd."), ("a@b.com", "https://shop.example.com/x"), ("x+tag@sub.example.org", "")]:
        _, body = wl.compose(wl.Lead(email=email, store=store, open_invoices=3))
        assert message_violations(body, (email,), config=cfg) == [], (email, store)


def test_without_the_allowance_a_normal_address_is_refused_by_the_real_guard():
    from app.safety import message_violations
    from app.tenant_config import platform_config

    _, body = wl.compose(wl.Lead(email="first.last@example.co.uk", store="", open_invoices=3))
    assert message_violations(body, config=platform_config()) != []


def test_allowance_is_only_the_address_and_cannot_clear_a_link_in_the_store(monkeypatch):
    seen = {}

    def spy(**kw):
        seen.update(kw)
        return {"status": "sent"}

    monkeypatch.setattr(mailer, "send_operator_alert", spy)
    assert _post(TestClient(api.app), "email=a%40b.com&store=http%3A%2F%2Fevil.test%2Fx&open_invoices=3").status_code == 303
    assert seen["allow_exact_urls"] == ("a@b.com",)
    assert "evil.test" not in seen["body"] and "://" not in seen["body"]


@pytest.mark.parametrize("body,needle", [
    ("email=nope&open_invoices=5", "valid email"),
    ("email=a%40b.com&open_invoices=abc", "whole number"),
    ("email=a%40b.com&open_invoices=", "whole number"),
    ("email=a%40b.com&open_invoices=999999", "too large"),
    ("email=a..b%40example.com&open_invoices=5", "valid email"),
])
def test_bad_input_is_refused_with_a_reason_and_nothing_is_sent(monkeypatch, body, needle):
    rec = Recorder()
    monkeypatch.setattr(mailer, "send_operator_alert", rec)
    r = _post(TestClient(api.app), body)
    assert r.status_code == 400 and needle in r.text and rec.calls == []


def test_honeypot_is_dropped_quietly(monkeypatch):
    rec = Recorder()
    monkeypatch.setattr(mailer, "send_operator_alert", rec)
    r = _post(TestClient(api.app), GOOD + "&website=http%3A%2F%2Fspam.test")
    assert r.status_code == 303 and rec.calls == []


def test_oversize_and_foreign_origin_and_rate_limit(monkeypatch):
    rec = Recorder()
    monkeypatch.setattr(mailer, "send_operator_alert", rec)
    c = TestClient(api.app)
    assert _post(c, GOOD + "&store=" + "x" * 5000).status_code == 413
    assert _post(c, origin="https://evil.example").status_code == 403
    codes = [_post(c).status_code for _ in range(7)]
    assert codes.count(429) >= 2 and rec.calls


def test_control_characters_cannot_add_mail_headers_or_lines():
    lead = wl.validate(wl.parse_form(b"email=a%40b.com&store=Evil%0D%0ABcc%3A+x%40y.com&open_invoices=1"))
    assert "\r" not in lead.store and "\n" not in lead.store


def test_thanks_page_links_both_templates_and_they_are_served():
    c = TestClient(api.app)
    t = c.get("/wholesale/thanks")
    assert t.status_code == 200 and 'name="robots" content="noindex"' in t.text
    for name, first in (("aged-list", "invoice_id,account_code,due_date"), ("payments", "payment_date,account_code,amount")):
        assert f"/static/fph-{name}-template.csv" in t.text
        r = c.get(f"/static/fph-{name}-template.csv")
        assert r.status_code == 200 and r.text.startswith(first)


def test_wholesale_page_has_the_tag_and_links_to_privacy_and_the_file_terms():
    html = (STATIC / "wholesale.html").read_text(encoding="utf-8")
    assert html.count('data-website-id="55e8913a-487b-4ac2-84c3-01868af486cc"') == 1
    assert 'href="/privacy"' in html and 'href="/terms#files"' in html


def test_spool_purge_enforces_the_90_day_promise(tmp_path):
    import json as _json
    from datetime import UTC, datetime, timedelta

    now = datetime(2027, 1, 1, tzinfo=UTC)
    rows = [
        {"received_at": (now - timedelta(days=91)).isoformat(), "email": "old@example.com"},
        {"received_at": (now - timedelta(days=89)).isoformat(), "email": "new@example.com"},
        {"received_at": "not a date", "email": "bad@example.com"},
    ]
    p = tmp_path / "spool.jsonl"
    p.write_text("\n".join(_json.dumps(r) for r in rows) + "\n")
    assert wl.purge_spool(now) == 2
    assert [_json.loads(x)["email"] for x in p.read_text().splitlines()] == ["new@example.com"]
    assert wl.purge_spool(now) == 0
    p.write_text(_json.dumps(rows[0]) + "\n")
    assert wl.purge_spool(now) == 1 and not p.exists()
    assert wl.purge_spool(now) == 0


def test_a_new_spooled_request_purges_the_old_ones_first(tmp_path, monkeypatch):
    import json as _json
    from datetime import UTC, datetime, timedelta

    old = {"received_at": (datetime.now(UTC) - timedelta(days=120)).isoformat(), "email": "old@example.com"}
    (tmp_path / "spool.jsonl").write_text(_json.dumps(old) + "\n")
    monkeypatch.setattr(mailer, "send_operator_alert", Recorder("failed", "sent"))
    _post(TestClient(api.app))
    assert [r["email"] for r in _spool(tmp_path)] == ["buyer.name@example.com"]


def test_the_purge_loop_starts_once_and_the_app_starts_it():
    import inspect

    assert "start_purge_loop" in inspect.getsource(api._start_wholesale_lead_purge)


def test_privacy_page_states_what_the_code_does():
    c = TestClient(api.app)
    r = c.get("/privacy")
    assert r.status_code == 200
    for needle in ("Ivan Skachek", "Benalm", "ivan@streamflow.solutions", "aepd.es", "90 days", "1 January 2027", "/terms#files", "sets no cookies"):
        assert needle in r.text, needle
    assert wl.SPOOL_MAX_AGE_DAYS == 90
    terms = c.get("/terms").text
    assert 'id="files"' in terms and "within 30" in terms and "30 days" in r.text
    assert "https://failedpaymenthelper.com/privacy" in (STATIC / "sitemap.xml").read_text()
