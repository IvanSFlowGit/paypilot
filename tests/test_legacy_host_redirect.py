from fastapi.testclient import TestClient

from app.api import app

client = TestClient(app)
OLD = {"host": "paypilot.fly.dev"}


def test_public_pages_on_the_old_host_redirect_to_the_new_domain():
    for path in ("/", "/pricing", "/ach-returns", "/llms.txt", "/sitemap.xml"):
        r = client.get(path, headers=OLD, follow_redirects=False)
        assert r.status_code == 301, path
        assert r.headers["location"] == "https://failedpaymenthelper.com" + path


def test_health_and_webhooks_stay_on_the_old_host():
    assert client.get("/health", headers=OLD, follow_redirects=False).status_code == 200
    r = client.post("/webhooks/recharge", headers=OLD, content=b"{}", follow_redirects=False)
    assert r.status_code != 301


def test_the_new_domain_is_not_redirected():
    r = client.get("/", headers={"host": "failedpaymenthelper.com"}, follow_redirects=False)
    assert r.status_code == 200
