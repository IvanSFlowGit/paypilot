"""The wholesale AR demo is a self-contained static page at its own route."""

from __future__ import annotations

from pathlib import Path

from fastapi.testclient import TestClient

from app import api

DIR = Path(__file__).resolve().parents[1] / "app" / "static" / "wholesale-ar-demo"


def test_the_route_and_its_two_assets_are_served_with_the_strict_policy():
    client = TestClient(api.app)
    page = client.get("/wholesale-ar-demo/")
    assert page.status_code == 200
    assert "<title>Wholesale AR Demo | Failed Payment Helper</title>" in page.text
    assert "Which wholesale invoices should you chase?" in page.text
    assert "No emails are sent." in page.text
    assert "script-src 'self'" in page.headers["content-security-policy"]
    for asset in ("app.js", "style.css"):
        assert client.get(f"/wholesale-ar-demo/{asset}").status_code == 200


def test_the_address_without_a_slash_reaches_the_page():
    r = TestClient(api.app).get("/wholesale-ar-demo", follow_redirects=False)
    assert r.status_code in (301, 307, 308)
    assert r.headers["location"].endswith("/wholesale-ar-demo/")


def test_the_page_loads_nothing_external_and_makes_no_runtime_request():
    page = (DIR / "index.html").read_text(encoding="utf-8")
    script = (DIR / "app.js").read_text(encoding="utf-8")
    assert "http://" not in page + script and "https://" not in page + script
    assert "<script>" not in page
    for call in ("fetch(", "XMLHttpRequest", "sendBeacon", "WebSocket", "localStorage", "sessionStorage"):
        assert call not in script
