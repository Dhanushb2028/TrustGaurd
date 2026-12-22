"""Create benchmark institutions (synthetic, not demo) for comparing models on enough data.

    python scripts/make_benchmark_data.py --seeds 101 202 303 --members 2000 --months 12

Each seed is a separate fictional institution generated with the First State profile,
loaded through the normal bulk path and feature builder, so benchmarks read exactly
what production code would.
"""
from __future__ import annotations

import argparse
import subprocess
import sys
from pathlib import Path

from data.synthetic.__main__ import config_for
from data.synthetic.generator import SyntheticGenerator


def run(*cmd: str) -> None:
    print("$", " ".join(cmd), flush=True)
    subprocess.run(cmd, check=True)


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--seeds", type=int, nargs="+", default=[101, 202, 303])
    ap.add_argument("--members", type=int, default=2000)
    ap.add_argument("--months", type=int, default=12)
    a = ap.parse_args()
    for seed in a.seeds:
        slug = f"bench-s{seed}"
        out = Path("var/synth-bench") / slug
        cfg = config_for("first-state-ccu", "full", a.members, a.months)
        cfg.seed = seed
        print(f"== {slug}: generating {a.members} members x {a.months} months", flush=True)
        m = SyntheticGenerator(cfg).generate(out)
        print({k: m.get(k) for k in ("transactions", "fraud_transactions", "fraud_rate")}, flush=True)
        subprocess.run([sys.executable, "-m", "services.tenants.cli", "create", "--slug", slug,
                        "--name", f"Benchmark institution {seed} (synthetic)", "--plan", "pro"], check=False)
        run(sys.executable, "-m", "services.ingestion.bulk", "--tenant", slug, "--dataset", str(out))
        run(sys.executable, "-m", "services.features", "rebuild-state", "--tenant", slug, "--with-offline")


if __name__ == "__main__":
    main()
