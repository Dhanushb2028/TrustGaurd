"""Bulk-load a synthetic dataset directory into a tenant (operator tool, no HTTP).

  python -m services.ingestion.bulk --tenant first-state-ccu --dataset var/synth/first-state-ccu

Loads, in order: member profiles (as account_opened events), historical member
events, and the historical transactions. Transactions are first encoded into the
simulated core banking wire format (raw card and account numbers included) and
then mapped back by SimulatedCoreBankingAdapter, so the load exercises the same
adapter, validation and tokenization path a real core integration would.

The dataset's live/ and truth/ folders are never loaded: live/ is replayed through
the API by data/synthetic/replay.py, and truth/ exists only to score evaluations.
"""
from __future__ import annotations

import argparse
import json
import sys
import time
from pathlib import Path
from typing import Any, Iterator

import pyarrow.parquet as pq

from services.common.config import get_settings
from services.common.db import Database
from services.common.kms import LocalKms
from services.common.schema import MemberEvent
from services.features.backends import InMemoryBackend
from services.ingestion.adapters import ADAPTERS, SimulatedCoreBankingAdapter
from services.ingestion.pipeline import IngestionPipeline
from services.tenants.directory import load_runtime


def clean(row: dict[str, Any]) -> dict[str, Any]:
    """Parquet round-trips missing numbers as NaN; the canonical schema wants them absent."""
    return {k: (None if isinstance(v, float) and v != v else v) for k, v in row.items()}


def iter_parquet(path: Path, batch_rows: int = 20_000) -> Iterator[dict[str, Any]]:
    for batch in pq.ParquetFile(path).iter_batches(batch_size=batch_rows):
        for row in batch.to_pylist():
            yield clean(row)


def member_events_from_dataset(dataset: Path, part: str = "history") -> Iterator[MemberEvent]:
    if part == "history":
        for m in iter_parquet(dataset / "members.parquet"):
            yield MemberEvent(event_id=f"open-{m['member_id']}", member_id=m["member_id"], timestamp=m["joined_at"],
                              event_type="account_opened", home_lat=m["home_lat"], home_lon=m["home_lon"])
    events = dataset / ("member_events.parquet" if part == "history" else "live/member_events.parquet")
    for e in iter_parquet(events):
        yield MemberEvent(event_id=e["event_id"], member_id=e["member_id"], timestamp=e["occurred_at"],
                          event_type=e["event_type"])


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(prog="bulk")
    p.add_argument("--tenant", required=True, help="tenant slug or id")
    p.add_argument("--dataset", required=True, type=Path, help="directory written by `python -m data.synthetic`")
    args = p.parse_args(argv)

    s = get_settings()
    rt = load_runtime(s.database_admin_url, LocalKms.from_b64(s.kms_master_key_b64), args.tenant)
    db = Database(s.database_url, 1, 2)
    db.open()
    pipeline = IngestionPipeline(db, InMemoryBackend())  # historical mode never touches feature state
    try:
        t0 = time.time()
        ev = pipeline.ingest_member_events(rt, member_events_from_dataset(args.dataset), source="batch:simcore")
        totals = {"received": 0, "accepted": 0, "duplicates": 0, "rejected": 0}
        first_errors: list[Any] = []
        for f in sorted((args.dataset / "history").glob("*.parquet")):
            feed = SimulatedCoreBankingAdapter.feed(iter_parquet(f))
            r = pipeline.ingest_batch(rt, feed, ADAPTERS["simcore"], mode="historical")
            for k in totals:
                totals[k] += r[k]
            first_errors = first_errors or r["errors"][:5]
            print(f"  {f.name}: {r['accepted']} accepted, {r['duplicates']} duplicates, {r['rejected']} rejected", flush=True)
        secs = time.time() - t0
        print(json.dumps({"tenant": rt.tenant.slug, "member_events": ev, "transactions": totals,
                          "seconds": round(secs, 1), "rows_per_second": round(totals["received"] / max(secs, 1e-9)),
                          "sample_errors": first_errors}, indent=2))
        return 0 if totals["rejected"] == 0 else 2
    finally:
        db.close()


if __name__ == "__main__":
    sys.exit(main())
