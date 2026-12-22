"""Feature store command line.

    python -m services.features catalog [--markdown]
    python -m services.features rebuild-state --tenant first-state-ccu [--with-offline]

`rebuild-state` recomputes a tenant's online feature state from Postgres (the
system of record) and loads it into Redis. Run it after a Redis loss or if the
tg_feature_state_apply_failures_total metric is non-zero.
"""

from __future__ import annotations

import argparse
import json
from zoneinfo import ZoneInfo

import psycopg

from services.common.config import get_settings
from services.common.db import Database
from services.features.backends import RedisBackend, make_redis
from services.features.catalog import CATALOG_VERSION, FEATURES, catalog_as_dicts
from services.features.offline import OfflineFeatureStore, rebuild_online_state


def catalog_markdown() -> str:
    lines = [
        "# Feature catalog",
        "",
        f"Catalog version {CATALOG_VERSION}. Generated from `services/features/catalog.py` with "
        "`python -m services.features catalog --markdown`; do not edit by hand.",
        "",
        "Every feature describes the member's history just before the transaction being scored. "
        "Rules may only reference the names below.",
    ]
    family = None
    for f in FEATURES:
        if f.family != family:
            family = f.family
            lines += ["", f"## {family.capitalize()}", "", "| Feature | Type | Null when unknown | Meaning |",
                      "|---|---|---|---|"]
        lines.append(f"| `{f.name}` | {f.dtype} | {'yes' if f.nullable else 'no'} | {f.description} |")
    return "\n".join(lines) + "\n"


def main() -> None:
    parser = argparse.ArgumentParser(description="TrustGuard feature store tools")
    sub = parser.add_subparsers(dest="cmd", required=True)
    p_cat = sub.add_parser("catalog", help="print the feature catalog")
    p_cat.add_argument("--markdown", action="store_true")
    p_rebuild = sub.add_parser("rebuild-state", help="rebuild online state from Postgres")
    p_rebuild.add_argument("--tenant", required=True, help="tenant slug or id")
    p_rebuild.add_argument("--with-offline", action="store_true",
                           help="also regenerate the offline (Parquet) feature files")
    args = parser.parse_args()

    if args.cmd == "catalog":
        print(catalog_markdown() if args.markdown else json.dumps(catalog_as_dicts(), indent=2))
        return

    settings = get_settings()
    # Control-plane tool: resolve the slug on the owner connection, then do all data
    # access through the data-plane role so row-level security applies to the rebuild.
    with psycopg.connect(settings.database_admin_url) as admin:
        row = admin.execute("SELECT tenant_id::text, timezone FROM tenants WHERE slug = %s OR tenant_id::text = %s",
                            (args.tenant, args.tenant)).fetchone()
    if row is None:
        raise SystemExit(f"unknown tenant: {args.tenant}")
    tenant_id = row[0]
    db = Database(settings.database_url, min_size=1, max_size=2)
    db.open()
    try:
        offline = OfflineFeatureStore(settings.offline_store_path) if args.with_offline else None
        result = rebuild_online_state(db, RedisBackend(make_redis(settings.redis_url)), tenant_id,
                                      ZoneInfo(row[1]), offline)
        print(json.dumps(result, indent=2))
    finally:
        db.close()


if __name__ == "__main__":
    main()
