"""The wholesale AR demo is a self-contained static page at its own route."""

from __future__ import annotations

import re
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


def test_the_short_address_for_videos_reaches_the_page():
    r = TestClient(api.app).get("/demo", follow_redirects=False)
    assert r.status_code == 302
    assert r.headers["location"] == "/wholesale-ar-demo/"


def test_the_page_names_only_its_own_site_and_makes_no_request_of_its_own():
    """The only thing it loads from elsewhere is the site's own visitor counter, the same tag as the homepage."""
    page = (DIR / "index.html").read_text(encoding="utf-8")
    script = (DIR / "app.js").read_text(encoding="utf-8")
    assert "http://" not in page + script and "https://" not in script
    hosts = set(re.findall(r"https://([a-z0-9.-]+)", page))
    assert hosts == {"failedpaymenthelper.com", "stats.failedpaymenthelper.com"}
    loaded = re.findall(r'<(?:script|link|img)[^>]*(?:src|href)="(https://[^"]+)"', page)
    assert loaded == ["https://stats.failedpaymenthelper.com/script.js"]
    homepage = (DIR.parent / "index.html").read_text(encoding="utf-8")
    site_id = re.compile(r'data-website-id="([0-9a-f-]{36})"')
    assert site_id.findall(page) == site_id.findall(homepage)
    assert "<script>" not in page
    for call in ("fetch(", "XMLHttpRequest", "sendBeacon", "WebSocket", "localStorage", "sessionStorage"):
        assert call not in script


def test_a_visitor_can_write_to_ivan_and_a_shared_link_has_a_picture():
    client = TestClient(api.app)
    page = client.get("/wholesale-ar-demo/").text
    assert 'href="mailto:ivan@streamflow.solutions' in page
    assert 'href="/wholesale"' in page and client.get("/wholesale").status_code == 200
    picture = re.search(r'property="og:image" content="https://failedpaymenthelper\.com([^"]+)"', page)
    assert picture is not None
    served = client.get(picture.group(1))
    assert served.status_code == 200 and served.headers["content-type"] == "image/png"


def test_the_page_offers_the_free_first_mark_up():
    page = (DIR / "index.html").read_text(encoding="utf-8")
    assert "The first mark-up is free." in page
    assert "\u00a399 a month" in page and "no recovery fee" in page
    assert "free report" not in page and "out of the first email" not in page
