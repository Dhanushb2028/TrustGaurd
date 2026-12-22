"""Generate synthetic demo data for the two fictional demo institutions.

  python -m data.synthetic --tenant first-state-ccu --scale quick
  python -m data.synthetic --tenant brandywine-valley-fcu --scale full --out var/synth

Scales:  quick = 600 members, 6 months (seconds; used by tests and the default demo)
         full  = the institution's real size, 18 months (First State 8,000 members,
                 Brandywine Valley 25,000 members, the generator default)
--members and --months override either.

ALL OUTPUT IS SYNTHETIC. The institutions, members, merchants and transactions
are fictional; nothing here is derived from any real person's data.
"""
from __future__ import annotations

import argparse
import json
from pathlib import Path

from data.synthetic.generator import GeneratorConfig, SyntheticGenerator

PRESETS = {
    "first-state-ccu": dict(display_name="First State Community Credit Union (DEMO)", n_members=8_000,
                            footprint="statewide", id_prefix="FS", seed=20261116),
    "brandywine-valley-fcu": dict(display_name="Brandywine Valley FCU (DEMO)", n_members=25_000,
                                  footprint="brandywine", id_prefix="BV", seed=20261117),
}


def config_for(tenant: str, scale: str = "quick", members: int | None = None, months: int | None = None) -> GeneratorConfig:
    cfg = GeneratorConfig(tenant_id=tenant, **PRESETS[tenant])
    if scale == "quick":
        cfg.n_members, cfg.months = 600, 6
    if members:
        cfg.n_members = members
    if months:
        cfg.months = months
    return cfg


def main() -> None:
    ap = argparse.ArgumentParser(prog="data.synthetic", description="Generate synthetic demo data")
    ap.add_argument("--tenant", choices=list(PRESETS), required=True)
    ap.add_argument("--scale", choices=["quick", "full"], default="quick")
    ap.add_argument("--members", type=int)
    ap.add_argument("--months", type=int)
    ap.add_argument("--out", default="var/synth")
    a = ap.parse_args()
    manifest = SyntheticGenerator(config_for(a.tenant, a.scale, a.members, a.months)).generate(Path(a.out) / a.tenant)
    keep = ("members", "transactions", "history_rows", "live_rows", "fraud_transactions", "fraud_rate",
            "history_start_utc", "history_end_utc", "live_end_utc", "fraud_by_typology")
    print(json.dumps({k: manifest[k] for k in keep}, indent=2))


if __name__ == "__main__":
    main()
