#!/bin/sh
# Runs the live Stripe TEST-mode clock scenario once. Needs network. Creates a customer,
# subscription and test clock in the sandbox account (delete the clock afterwards).
# Reads only STRIPE_API_KEY and PAYPILOT_DEMO_EMAIL from .env and never prints them.
cd "$(dirname "$0")/.." || exit 2
.venv/bin/python - <<'PY'
import os, re, subprocess, sys
env = dict(os.environ)
for line in open(".env"):
    m = re.match(r"^(STRIPE_API_KEY|PAYPILOT_DEMO_EMAIL)=(.*)$", line.rstrip("\n"))
    if m:
        env[m.group(1)] = m.group(2).strip().strip('"').strip("'")
if not env.get("STRIPE_API_KEY", "").startswith(("sk_test_", "rk_test_")):
    sys.exit("REFUSED: STRIPE_API_KEY in .env is not a test-mode key")
env["PAYPILOT_LIVE_STRIPE"] = "1"
sys.exit(subprocess.call([".venv/bin/python", "-m", "pytest", "tests/test_stripe_clock_scenario.py", "-k", "live", "-q", "-s"], env=env))
PY
