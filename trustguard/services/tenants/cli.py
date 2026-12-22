"""Tenant provisioning CLI (control plane).

  python -m services.tenants.cli create --slug acme-fcu --name "Acme FCU" --plan growth
  python -m services.tenants.cli issue-key --slug acme-fcu --label core-webhook
  python -m services.tenants.cli set-autonomy --slug acme-fcu --level 1 --actor admin:asmith --reason "trial complete"
  python -m services.tenants.cli list
  python -m services.tenants.cli seed-demo        # the two fictional demo institutions
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

from services.common.config import get_settings
from services.common.kms import LocalKms
from services.tenants.admin import TenantAdmin
from services.tenants.models import PlanTier

# Fictional institutions for demonstrations. They do not represent real credit
# unions; the "(DEMO)" suffix is part of the display name so it shows on every screen.
DEMO_TENANTS = [
    {"slug": "first-state-ccu", "name": "First State Community Credit Union (DEMO)", "plan": PlanTier.STARTER},
    {"slug": "brandywine-valley-fcu", "name": "Brandywine Valley FCU (DEMO)", "plan": PlanTier.GROWTH},
]
DEMO_CREDENTIALS_FILE = Path("var/demo-credentials.json")


def _admin() -> TenantAdmin:
    s = get_settings()
    return TenantAdmin(s.database_admin_url, LocalKms.from_b64(s.kms_master_key_b64))


def seed_demo(admin: TenantAdmin, credentials_file: Path = DEMO_CREDENTIALS_FILE) -> dict:
    """Create the demo tenants (idempotent) and write their API credentials to a local file."""
    creds = json.loads(credentials_file.read_text()) if credentials_file.exists() else {}
    for spec in DEMO_TENANTS:
        tenant = admin.get_tenant_by_slug(spec["slug"])
        if tenant is None:
            tenant = admin.create_tenant(spec["slug"], spec["name"], spec["plan"], is_demo=True)
            creds.pop(spec["slug"], None)
        if spec["slug"] not in creds:
            key_id, secret = admin.issue_api_key(tenant.tenant_id, "demo-replay")
            creds[spec["slug"]] = {"tenant_id": str(tenant.tenant_id), "key_id": key_id, "secret": secret}
    credentials_file.parent.mkdir(parents=True, exist_ok=True)
    credentials_file.write_text(json.dumps(creds, indent=2))
    credentials_file.chmod(0o600)
    return creds


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(prog="tenants")
    sub = p.add_subparsers(dest="cmd", required=True)
    c = sub.add_parser("create")
    c.add_argument("--slug", required=True)
    c.add_argument("--name", required=True)
    c.add_argument("--plan", choices=[t.value for t in PlanTier], default="starter")
    c.add_argument("--timezone", default="America/New_York")
    c.add_argument("--demo", action="store_true")
    k = sub.add_parser("issue-key")
    k.add_argument("--slug", required=True)
    k.add_argument("--label", required=True)
    a = sub.add_parser("set-autonomy")
    a.add_argument("--slug", required=True)
    a.add_argument("--level", type=int, required=True)
    a.add_argument("--actor", required=True, help="e.g. admin:asmith")
    a.add_argument("--reason", required=True)
    sub.add_parser("list")
    sub.add_parser("seed-demo")
    args = p.parse_args(argv)
    admin = _admin()

    if args.cmd == "create":
        t = admin.create_tenant(args.slug, args.name, PlanTier(args.plan), args.timezone, args.demo)
        print(f"created tenant {t.slug} ({t.tenant_id}), plan={t.plan_tier.value}, autonomy level 0, trial until {t.trial_ends_at:%Y-%m-%d}")
    elif args.cmd in ("issue-key", "set-autonomy"):
        t = admin.get_tenant_by_slug(args.slug)
        if t is None:
            print(f"unknown tenant {args.slug}", file=sys.stderr)
            return 1
        if args.cmd == "issue-key":
            key_id, secret = admin.issue_api_key(t.tenant_id, args.label)
            print(f"key id: {key_id}\nsecret: {secret}\nStore the secret now. It cannot be retrieved later.")
        else:
            t = admin.set_autonomy_level(t.tenant_id, args.level, args.actor, args.reason)
            print(f"{t.slug}: autonomy level is now {t.autonomy_level}")
    elif args.cmd == "list":
        for t in admin.list_tenants():
            print(f"{t.slug:28} {t.plan_tier.value:8} level={t.autonomy_level} status={t.status:9} {t.display_name}")
    elif args.cmd == "seed-demo":
        creds = seed_demo(admin)
        print(f"demo tenants ready: {', '.join(creds)}. Credentials written to {DEMO_CREDENTIALS_FILE}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
