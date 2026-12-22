"""Audit log verification and checkpointing.

  python -m services.audit.cli verify                      # every tenant
  python -m services.audit.cli verify --tenant first-state-ccu
  python -m services.audit.cli checkpoint --out var/audit-checkpoints.jsonl
  python -m services.audit.cli verify --checkpoints var/audit-checkpoints.jsonl

Exit code 0 means every chain verified; 1 means at least one did not.

Checkpoints are the off-database half of tamper evidence. Ship the checkpoint file
to storage the database administrators cannot write to (for example an S3 bucket
with Object Lock). A later `verify --checkpoints` then proves that no entry that
existed at checkpoint time has been altered or removed since.
"""
from __future__ import annotations

import argparse
import json
import sys
from datetime import datetime, timezone
from pathlib import Path

import psycopg
from psycopg.rows import dict_row

from services.audit.log import PostgresAuditLog
from services.common.config import get_settings


def _tenants(conn: psycopg.Connection, slug: str | None) -> list[dict]:
    if slug:
        return conn.execute("SELECT tenant_id, slug FROM tenants WHERE slug = %s", (slug,)).fetchall()
    return conn.execute("SELECT tenant_id, slug FROM tenants ORDER BY slug").fetchall()


def _load_checkpoints(path: Path) -> dict[str, dict[int, str]]:
    out: dict[str, dict[int, str]] = {}
    for line in path.read_text().splitlines():
        if line.strip():
            cp = json.loads(line)
            if cp["seq"] > 0:
                out.setdefault(cp["tenant_id"], {})[cp["seq"]] = cp["entry_hash"]
    return out


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(prog="audit")
    sub = p.add_subparsers(dest="cmd", required=True)
    v = sub.add_parser("verify")
    v.add_argument("--tenant", help="tenant slug (default: all tenants)")
    v.add_argument("--checkpoints", type=Path, help="checkpoint file written earlier by `checkpoint`")
    c = sub.add_parser("checkpoint")
    c.add_argument("--tenant")
    c.add_argument("--out", type=Path, required=True)
    args = p.parse_args(argv)

    with psycopg.connect(get_settings().database_admin_url, row_factory=dict_row) as conn:
        tenants = _tenants(conn, args.tenant)
        if not tenants:
            print("no matching tenant", file=sys.stderr)
            return 1
        if args.cmd == "checkpoint":
            args.out.parent.mkdir(parents=True, exist_ok=True)
            with args.out.open("a") as fh:
                for t in tenants:
                    seq, entry_hash = PostgresAuditLog.head(conn, t["tenant_id"])
                    fh.write(json.dumps({
                        "tenant_id": str(t["tenant_id"]), "slug": t["slug"], "seq": seq, "entry_hash": entry_hash,
                        "taken_at": datetime.now(timezone.utc).isoformat(),
                    }) + "\n")
                    print(f"{t['slug']}: checkpoint at seq {seq} {entry_hash[:16]}...")
            return 0

        checkpoints = _load_checkpoints(args.checkpoints) if args.checkpoints else {}
        all_ok = True
        for t in tenants:
            r = PostgresAuditLog.verify(conn, t["tenant_id"], checkpoints.get(str(t["tenant_id"])))
            if r.ok:
                print(f"OK    {t['slug']}: {r.entries_checked} entries, head seq {r.head_seq} {r.head_hash[:16]}...")
            else:
                all_ok = False
                print(f"FAIL  {t['slug']}: {r.error} (first bad seq: {r.first_bad_seq}, {r.entries_checked} entries verified before it)")
        return 0 if all_ok else 1


if __name__ == "__main__":
    sys.exit(main())
