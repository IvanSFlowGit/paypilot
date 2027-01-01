"""First-party analytics is opt-in, stays on the product's own domain, and is inserted once."""
from __future__ import annotations

import importlib.util
from pathlib import Path

import pytest

from app import api

ROOT = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location("add_tracker", ROOT / "scripts" / "add_tracker.py")
add_tracker = importlib.util.module_from_spec(spec)
spec.loader.exec_module(add_tracker)

BASE = api._SECURITY_HEADERS["Content-Security-Policy"]
ID = "123e4567-e89b-42d3-a456-426614174000"


def test_policy_is_unchanged_without_a_host():
    assert api._page_csp(BASE, None) == BASE
    assert api._page_csp(BASE, "") == BASE


def test_own_domain_host_widens_only_script_and_connect():
    csp = api._page_csp(BASE, "stats.failedpaymenthelper.com")
    assert "script-src 'self' https://stats.failedpaymenthelper.com;" in csp
    assert "connect-src 'self' https://stats.failedpaymenthelper.com;" in csp
    assert "default-src 'self';" in csp and "form-action 'none'" in csp
    assert "unsafe-inline" not in [d for d in csp.split(";") if "script-src" in d][0]


@pytest.mark.parametrize("host", ["stats.example.com", "failedpaymenthelper.com.evil.net", "a.b.failedpaymenthelper.com", "x.streamflow.solutions"])
def test_any_other_host_is_ignored(host):
    assert api._page_csp(BASE, host) == BASE


def _site(tmp_path):
    for n in add_tracker.PAGES:
        (tmp_path / n).parent.mkdir(parents=True, exist_ok=True)
        (tmp_path / n).write_text("<html><head><title>t</title></head><body></body></html>", encoding="utf-8")
    return tmp_path


def test_tag_is_added_once_and_is_a_src_script(tmp_path):
    d = _site(tmp_path)
    first = add_tracker.apply(d, "stats.failedpaymenthelper.com", ID)
    assert set(first.values()) == {"added"}
    again = add_tracker.apply(d, "stats.failedpaymenthelper.com", ID)
    assert set(again.values()) == {"already"}
    text = (d / "index.html").read_text(encoding="utf-8")
    assert text.count("data-website-id") == 1 and ' src="https://stats.failedpaymenthelper.com/script.js"' in text


@pytest.mark.parametrize("bad_id", ["", "PUT_ID_HERE", "123e4567-e89b-42d3-a456", ID + "x"])
def test_bad_id_is_refused_and_nothing_is_written(tmp_path, bad_id):
    d = _site(tmp_path)
    with pytest.raises(ValueError):
        add_tracker.apply(d, "stats.failedpaymenthelper.com", bad_id)
    assert "data-website-id" not in (d / "index.html").read_text(encoding="utf-8")


def test_foreign_host_is_refused(tmp_path):
    with pytest.raises(ValueError):
        add_tracker.apply(_site(tmp_path), "stats.example.com", ID)


def test_served_policy_follows_the_environment_at_request_time(monkeypatch):
    from fastapi.testclient import TestClient

    c = TestClient(api.app)
    monkeypatch.delenv("FPH_ANALYTICS_HOST", raising=False)
    assert "failedpaymenthelper.com" not in c.get("/static/index.html").headers["content-security-policy"]
    monkeypatch.setenv("FPH_ANALYTICS_HOST", "stats.failedpaymenthelper.com")
    assert "https://stats.failedpaymenthelper.com" in c.get("/static/index.html").headers["content-security-policy"]
    monkeypatch.setenv("FPH_ANALYTICS_HOST", "stats.example.com")
    assert "example.com" not in c.get("/static/index.html").headers["content-security-policy"]


def test_regenerating_the_ach_page_keeps_the_analytics_tag(tmp_path, monkeypatch):
    spec2 = importlib.util.spec_from_file_location("render_ach_page", ROOT / "scripts" / "render_ach_page.py")
    gen = importlib.util.module_from_spec(spec2)
    spec2.loader.exec_module(gen)
    committed = tmp_path / "ach-returns.html"
    monkeypatch.setattr(gen, "OUT", committed)  # nothing committed yet, so the raw render has no tag
    plain = gen.render()
    assert "data-website-id" not in plain
    tagged = plain.replace("</head>", add_tracker.tag("stats.failedpaymenthelper.com", ID) + "</head>")
    committed.write_text(tagged, encoding="utf-8")
    assert gen.render() == tagged  # a fixpoint: regenerating changes nothing
    committed.write_text(plain, encoding="utf-8")
    assert gen.render() == plain and "data-website-id" not in gen.render()
