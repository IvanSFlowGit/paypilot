#!/usr/bin/env python3
# Copyright (c) 2026 Ivan Skachek (github.com/IvanSFlowGit)
# PolyForm Noncommercial License 1.0.0 - see LICENSE and NOTICE.
# Commercial use requires a separate licence from the author.
"""Print the evidence timeline for ONE invoice as JSON.

    scripts/evidence_export.py --invoice in_123 [--db data/paypilot.db]

Reads the ledger, writes nothing except one ``evidence_exported`` audit event. Exit 0 found, 1 not found.
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from app import evidence  # noqa: E402
from app.store import Store, get_store  # noqa: E402


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--invoice", required=True)
    ap.add_argument("--db", help="ledger path; default is the configured store")
    a = ap.parse_args(argv)
    store = Store(a.db) if a.db else get_store()
    out = evidence.export_for_invoice(store, a.invoice)
    print(json.dumps(out, indent=2, sort_keys=True))
    return 0 if out["found"] else 1


if __name__ == "__main__":
    sys.exit(main())
