"""The wholesale offer is reached at /wholesale, with no .html, and stays out of search."""
import re

from fastapi.testclient import TestClient

from app.api import app

c = TestClient(app)


def test_wholesale_is_served_without_html_and_is_noindex():
    r = c.get("/wholesale")
    assert r.status_code == 200
    assert 'name="robots" content="noindex"' in r.text
    assert "\u00a399 a month" in r.text and "199" not in r.text


def test_wholesale_is_not_advertised_in_the_sitemap_or_llms_files():
    for path in ("/sitemap.xml", "/llms.txt", "/llms-full.txt"):
        assert not re.search(r"/wholesale(?![-\w])", c.get(path).text), path
