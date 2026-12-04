"""The public-repo guard must catch its own planted defects and spare clean input."""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def test_the_guard_passes_its_own_selftest():
    r = subprocess.run([sys.executable, str(ROOT / "scripts" / "check_public_repo.py"), "--selftest"],
                       capture_output=True, text=True)
    assert r.returncode == 0, r.stdout + r.stderr


def test_the_tracked_tree_is_clean():
    r = subprocess.run([sys.executable, str(ROOT / "scripts" / "check_public_repo.py"), "--tree"],
                       capture_output=True, text=True, cwd=ROOT)
    assert r.returncode == 0, r.stdout + r.stderr
