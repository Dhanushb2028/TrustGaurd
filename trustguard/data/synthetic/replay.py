"""Replay the "live" slice of a synthetic dataset into the Ingestion Gateway.

  python -m data.synthetic.replay --tenant first-state-ccu --speed 3600 --limit 2000

The tool plays the part of the institution's core banking system. Each row is
encoded into the simulated core wire format (raw card and account numbers
included), mapped by SimulatedCoreBankingAdapter, signed with the tenant's API
credential and POSTed to /v1/transactions. Member events in the same window
(password resets, contact changes) are interleaved in time order, because that
ordering is the whole signal for account takeover.

--speed N   N seconds of data time per second of wall time (3600 = an hour per second).
            0 sends as fast as the API answers.
"""
from __future__ import annotations

import argparse
import heapq
import json
import statistics
import time
from pathlib import Path

from services.ingestion.adapters import ADAPTERS, SimulatedCoreBankingAdapter
from services.ingestion.bulk import iter_parquet, member_events_from_dataset
from services.ingestion.client import TrustGuardClient
from services.tenants.cli import DEMO_CREDENTIALS_FILE


def main() -> None:
    ap = argparse.ArgumentParser(prog="data.synthetic.replay")
    ap.add_argument("--tenant", required=True)
    ap.add_argument("--dataset", type=Path, help="default: var/synth/<tenant>")
    ap.add_argument("--url", default="http://127.0.0.1:8000")
    ap.add_argument("--speed", type=float, default=0.0)
    ap.add_argument("--limit", type=int, default=0, help="stop after this many transactions (0 = all)")
    ap.add_argument("--credentials", type=Path, default=DEMO_CREDENTIALS_FILE)
    a = ap.parse_args()

    dataset = a.dataset or Path("var/synth") / a.tenant
    cred = json.loads(a.credentials.read_text())[a.tenant]
    client = TrustGuardClient(a.url, cred["key_id"], cred["secret"])
    adapter = ADAPTERS["simcore"]

    txns = ((row["timestamp"], 1, row) for row in iter_parquet(dataset / "live" / "transactions.parquet"))
    events = ((e.timestamp, 0, e) for e in member_events_from_dataset(dataset, part="live"))
    stream = heapq.merge(txns, events, key=lambda x: (x[0], x[1]))  # events first on ties

    sent = 0
    outcomes: dict[str, int] = {}
    client_ms: list[float] = []
    server_ms: list[float] = []
    wall0, data0 = time.time(), None
    for ts, kind, item in stream:
        if a.speed > 0:
            data0 = data0 or ts
            wait = (ts - data0).total_seconds() / a.speed - (time.time() - wall0)
            if wait > 0:
                time.sleep(min(wait, 5.0))
        if kind == 0:
            r = client.post_member_event(item.model_dump(mode="json", exclude_none=True))
            outcomes[f"event:{r.status_code}"] = outcomes.get(f"event:{r.status_code}", 0) + 1
            continue
        record = adapter.to_canonical(SimulatedCoreBankingAdapter.encode(item))
        t = time.perf_counter()
        r = client.post_transaction(record)
        client_ms.append((time.perf_counter() - t) * 1e3)
        body = r.json()
        status = body.get("status") or body.get("error", {}).get("code", str(r.status_code))
        outcomes[status] = outcomes.get(status, 0) + 1
        if body.get("latency_ms"):
            server_ms.append(body["latency_ms"]["total"])
        sent += 1
        if sent % 1000 == 0:
            print(f"  sent {sent} transactions ...", flush=True)
        if a.limit and sent >= a.limit:
            break

    def pct(xs: list[float], q: float) -> float | None:
        return round(statistics.quantiles(xs, n=100)[int(q) - 1], 2) if len(xs) >= 100 else None

    print(json.dumps({
        "tenant": a.tenant, "transactions_sent": sent, "outcomes": outcomes,
        "wall_seconds": round(time.time() - wall0, 1),
        "server_pipeline_ms": {"p50": pct(server_ms, 50), "p95": pct(server_ms, 95), "p99": pct(server_ms, 99)},
        "client_round_trip_ms": {"p50": pct(client_ms, 50), "p95": pct(client_ms, 95), "p99": pct(client_ms, 99)},
    }, indent=2))


if __name__ == "__main__":
    main()
