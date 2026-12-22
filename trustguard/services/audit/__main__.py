"""Audit log command line.

    python -m services.audit verify --tenant first-state-ccu
    python -m services.audit verify --all
    python -m services.audit anchor --tenant first-state-ccu > anchor.json
    python -m services.audit verify --tenant first-state-ccu --anchor anchor.json

Exit status is 0 only if every verified chain is intact.
"""

from __future__ import annotations

import argparse
import json
import sys
from dataclasses import asdict
from pathlib import Path

import psycopg

from services.audit.log import anchor, verify_chain
from services.common.config import get_settings
from services.common.db import Database


def main() -> None:
    parser = argparse.ArgumentParser(description="TrustGuard audit log tools")
    sub = parser.add_subparsers(dest="cmd", required=True)
    p_verify = sub.add_parser("verify", help="recompute and check the hash chain")
    group = p_verify.add_mutually_exclusive_group(required=True)
    group.add_argument("--tenant")
    group.add_argument("--all", action="store_true")
    p_verify.add_argument("--anchor", type=Path, help="JSON produced earlier by `anchor`")
    p_anchor = sub.add_parser("anchor", help="print the current chain head for external storage")
    p_anchor.add_argument("--tenant", required=True)
    args = parser.parse_args()

    settings = get_settings()
    db = Database(settings.database_url, max_size=2)
    try:
        if args.cmd == "anchor":
            with db.tenant_tx(args.tenant) as conn:
                print(json.dumps(anchor(conn, args.tenant), indent=2))
            return

        if args.all:
            with psycopg.connect(settings.database_admin_url) as admin:
                tenants = [r[0] for r in admin.execute("SELECT tenant_id FROM tenants ORDER BY 1")]
        else:
            tenants = [args.tenant]
        anchor_doc = json.loads(args.anchor.read_text()) if args.anchor else None

        all_ok = True
        for tenant_id in tenants:
            with db.tenant_tx(tenant_id) as conn:
                result = verify_chain(conn, tenant_id, anchor=anchor_doc)
            all_ok &= result.ok
            print(json.dumps(asdict(result)))
        sys.exit(0 if all_ok else 1)
    finally:
        db.close()


if __name__ == "__main__":
    main()
