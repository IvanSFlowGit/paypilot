import importlib.util
from pathlib import Path

from fastapi.testclient import TestClient

from app.api import app

ROOT = Path(__file__).resolve().parent.parent
spec = importlib.util.spec_from_file_location("render_llms_full", ROOT / "scripts" / "render_llms_full.py")
mod = importlib.util.module_from_spec(spec)
spec.loader.exec_module(mod)


def test_committed_llms_full_matches_its_two_sources():
    assert mod.OUT.read_text(encoding="utf-8") == mod.rendered()


def test_llms_full_is_served_as_text_and_carries_the_table():
    r = TestClient(app).get("/llms-full.txt")
    assert r.status_code == 200 and r.headers["content-type"].startswith("text/plain")
    assert "R11" in r.text and "Failed Payment Helper" in r.text
