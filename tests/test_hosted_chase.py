"""scripts/hosted_chase.sh with a stub flyctl that runs the -C string locally, as the machine would."""
import subprocess
import sys
from pathlib import Path

SCRIPT = Path(__file__).resolve().parent.parent / "scripts" / "hosted_chase.sh"
NEED = ("PAYPILOT_PUBLIC_BASE_URL PAYPILOT_APPROVER_EMAILS PAYPILOT_APPROVAL_MODE PAYPILOT_SEND_EMAIL "
        "PAYPILOT_ALLOWED_RECIPIENTS PAYPILOT_ALLOWED_LINK_HOSTS PAYPILOT_FROM_EMAIL "
        "PAYPILOT_CUSTOMER_SALT RESEND_API_KEY").split()
ARGS = ["--invoice-no", "t-1", "--amount", "583.26", "--currency", "usd", "--due", "2026-12-09",
        "--today", "2026-12-09", "--greeting", "Sam", "--link", "https://buy.stripe.com/x"]


def run(tmp_path, env_names, extra):
    stub = tmp_path / "fly"
    stub.write_text('#!/bin/sh\nwhile [ $# -gt 0 ]; do [ "$1" = "-C" ] && { shift; exec sh -c "$1"; }; shift; done\n')
    stub.chmod(0o755)
    bindir = str(Path(sys.executable).parent)
    env = {"PATH": f"{bindir}:/usr/bin:/bin", "FLY_BIN": str(stub), "PYTHONPATH": str(SCRIPT.parent.parent)}
    env.update({n: "abcdef0123456789" for n in env_names})
    env.update(PAYPILOT_SEND_EMAIL="0", PAYPILOT_DB_PATH=str(tmp_path / "p.db"),
               PAYPILOT_DECISION_AUDIT_DB_PATH=str(tmp_path / "a.db"), PAYPILOT_CONSENT_DB_PATH=str(tmp_path / "c.db"))
    return subprocess.run(["sh", str(SCRIPT), *ARGS, *extra], capture_output=True, text=True, env=env, cwd=SCRIPT.parent.parent)


def test_a_missing_setting_stops_before_anything_is_created(tmp_path):
    r = run(tmp_path, [n for n in NEED if n != "RESEND_API_KEY"], [])
    assert r.returncode == 2
    assert "MISSING:RESEND_API_KEY" in r.stdout and "Nothing created" in r.stdout
    assert "decision:" not in r.stdout


def test_a_sentence_with_quotes_survives_the_trip_and_nothing_due_exits_1(tmp_path):
    names = [*NEED]
    r = run(tmp_path, names, ["--sent", "reminder", "--consequence", "It's \"today\", the licence ends."])
    assert "decision: step=notice" in r.stdout
    assert 'It\'s "today", the licence ends.' in r.stdout
    r = run(tmp_path, names, ["--due", "2027-03-01"])
    assert r.returncode == 1 and "step=None" in r.stdout
