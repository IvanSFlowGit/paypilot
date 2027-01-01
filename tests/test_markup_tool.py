"""The invoice mark-up tool: rules run in Node on fictional data, the page keeps the file in the browser."""
from __future__ import annotations

import re
import shutil
import subprocess
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from app import api

ROOT = Path(__file__).resolve().parents[1]
DIR = ROOT / "app" / "static" / "markup"


@pytest.mark.skipif(shutil.which("node") is None, reason="node is not installed")
def test_rules_suite_passes_in_node():
    r = subprocess.run(["node", "--test", str(ROOT / "tests" / "markup_tool.test.js")], capture_output=True, text=True, timeout=120)
    assert r.returncode == 0, r.stdout[-2000:] + r.stderr[-1000:]


def test_page_is_served_and_noindex():
    c = TestClient(api.app)
    r = c.get("/wholesale/markup")
    assert r.status_code == 200
    assert 'name="robots" content="noindex"' in r.text
    for asset in ("markup.js", "ui.js", "markup.css"):
        assert c.get(f"/static/markup/{asset}").status_code == 200


def test_page_policy_forbids_any_network_and_any_form():
    html = (DIR / "index.html").read_text(encoding="utf-8")
    meta = re.search(r'http-equiv="Content-Security-Policy" content="([^"]+)"', html).group(1)
    assert "connect-src 'none'" in meta and "form-action 'none'" in meta and "default-src 'none'" in meta
    assert "unsafe-inline" not in meta and "<form" not in html and "<script>" not in html


@pytest.mark.parametrize("name", ["markup.js", "ui.js"])
def test_scripts_make_no_network_call_and_store_nothing(name):
    js = (DIR / name).read_text(encoding="utf-8")
    for banned in ("fetch(", "XMLHttpRequest", "sendBeacon", "WebSocket", "EventSource", "localStorage", "sessionStorage",
                   "indexedDB", "document.cookie", "import(", "importScripts", "http://", "https://"):
        assert banned not in js, f"{name} contains {banned}"


def test_page_is_not_tagged_with_analytics():
    # It handles invoice files; the tag is on the marketing pages only.
    assert "data-website-id" not in (DIR / "index.html").read_text(encoding="utf-8")
