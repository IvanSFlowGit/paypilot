#!/bin/sh
# Copyright (c) 2026 Ivan Skachek (github.com/IvanSFlowGit)
# PolyForm Noncommercial License 1.0.0 - see LICENSE and NOTICE.
# Commercial use requires a separate licence from the author.
#
# Open ONE invoice-chase approval on the hosted app, so the approval link in the approver's email
# points at the public base URL and works from any device. Same flags as scripts/invoice_chase.py;
# --request-approval is added for you. The payer is mailed nothing from here: the approver presses
# Send or Skip on the hosted page.
#
#   sh scripts/hosted_chase.sh --invoice-no chase-2026-12 --amount 583.26 --currency usd \
#     --due 2026-12-12 --today 2026-12-09 --greeting Sam --link https://buy.stripe.com/x --recipient payer@example.com
#
# Runs `flyctl ssh console` into the machine, so it needs flyctl logged in. FLY_APP (default paypilot)
# names the app. Before anything is created it checks the machine can see every setting the approval
# needs, by NAME only, and stops if one is missing. Exit: 0 asked, 1 nothing due, 2 refused or not run.
set -u
APP="${FLY_APP:-paypilot}"
FLY="${FLY_BIN:-flyctl}"
NEED="PAYPILOT_PUBLIC_BASE_URL PAYPILOT_APPROVER_EMAILS PAYPILOT_APPROVAL_MODE PAYPILOT_SEND_EMAIL \
PAYPILOT_ALLOWED_RECIPIENTS PAYPILOT_ALLOWED_LINK_HOSTS PAYPILOT_FROM_EMAIL PAYPILOT_CUSTOMER_SALT RESEND_API_KEY"

[ "$#" -gt 0 ] || { echo "No flags given. See the header of this script. Nothing run."; exit 2; }
command -v "$FLY" >/dev/null 2>&1 || { echo "cannot find $FLY. Nothing run."; exit 2; }
command -v python3 >/dev/null 2>&1 || { echo "cannot find python3. Nothing run."; exit 2; }

# POSIX single-quoting for every word, so a sentence with spaces or quotes survives the trip.
quote() { python3 -c 'import shlex,sys;print(shlex.join(sys.argv[1:]))' "$@"; }

CHECK=$(quote python -c 'import os,sys;m=[n for n in sys.argv[1:] if not os.environ.get(n,"").strip()];print("MISSING:"+" ".join(m) if m else "ENV-OK");sys.exit(1 if m else 0)' $NEED)
OUT=$("$FLY" ssh console -a "$APP" -C "$CHECK" 2>&1); RC=$?
case "$OUT" in
  *ENV-OK*) ;;
  *MISSING:*) echo "The machine is missing settings (names only):"; echo "$OUT" | grep MISSING:
              echo "Set them with flyctl secrets set, then run this again. Nothing created."; exit 2;;
  *) echo "Could not read the machine environment (exit $RC). Nothing created. flyctl said:"; echo "$OUT" | tail -5; exit 2;;
esac

CMD=$(quote python scripts/invoice_chase.py "$@" --request-approval)
"$FLY" ssh console -a "$APP" -C "$CMD"
