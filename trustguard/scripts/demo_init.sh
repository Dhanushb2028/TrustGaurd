#!/bin/sh
# Loads the two fictional demo institutions. Safe to run more than once:
# tenants are created only if missing and re-loaded rows are counted as duplicates.
set -eu
SCALE="${TG_DEMO_SCALE:-quick}"

python -m services.common.migrate
python -m services.tenants.cli seed-demo

for TENANT in first-state-ccu brandywine-valley-fcu; do
  echo "== $TENANT: generating synthetic data ($SCALE)"
  python -m data.synthetic --tenant "$TENANT" --scale "$SCALE" --out var/synth > /dev/null
  echo "== $TENANT: loading history through the simulated core banking adapter"
  python -m services.ingestion.bulk --tenant "$TENANT" --dataset "var/synth/$TENANT" | tail -n 12
  echo "== $TENANT: building point-in-time features and online state"
  python -m services.features rebuild-state --tenant "$TENANT" --with-offline | tail -n 12
  python -m services.audit.cli verify --tenant "$TENANT"
done

echo "== Analyst console: users, AI-proposed rules, observe-mode trial, live replay"
python -m services.console.seed demo

echo "Demo ready. Console: http://localhost:8080 . Stream more live transactions with: make replay"
