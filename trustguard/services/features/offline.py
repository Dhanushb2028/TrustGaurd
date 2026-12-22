"""Offline feature store (Parquet), point-in-time replay, and training labels.

Why replay instead of SQL window functions
------------------------------------------
Training data must show each transaction exactly as the scoring system would
have seen it at that moment. The simplest way to guarantee that is to compute
historical features with the very same code that scores live traffic, walking
the history in time order: read state, derive features, then update state.
A transaction can therefore never see itself, anything after it, or a fraud
label that had not yet arrived.

Three event streams are merged by time:
  * transactions,
  * member events (profile changes, password resets),
  * fraud labels, applied at the time the label became known (not at the time
    of the transaction), which feed the per-merchant confirmed-fraud count.
"""

from __future__ import annotations

import heapq
import uuid
from collections.abc import Iterable, Iterator
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

import pandas as pd
import pyarrow as pa
import pyarrow.dataset as pads
import pyarrow.parquet as pq
from psycopg.rows import tuple_row

from services.features.backends import InMemoryBackend, RedisBackend, StateBackend, export_to_redis
from services.features.catalog import CATALOG_VERSION, FEATURES
from services.features.compute import FeatureInput, derive_features, local_hour_dow

_ARROW_TYPES = {"bool": pa.bool_(), "int": pa.int32(), "float": pa.float64(), "str": pa.string()}


def arrow_schema() -> pa.Schema:
    fields = [
        pa.field("transaction_id", pa.string(), nullable=False),
        pa.field("member_id", pa.string(), nullable=False),
        pa.field("event_ts", pa.timestamp("us", tz="UTC"), nullable=False),
    ]
    fields += [pa.field(f.name, _ARROW_TYPES[f.dtype]) for f in FEATURES]
    return pa.schema(fields, metadata={"catalog_version": CATALOG_VERSION})


class FeatureWriter:
    """Buffers feature rows column-wise and writes Parquet part files."""

    def __init__(self, directory: Path, chunk_rows: int = 100_000) -> None:
        self.directory = directory
        self.directory.mkdir(parents=True, exist_ok=True)
        self.chunk_rows = chunk_rows
        self.schema = arrow_schema()
        self._run = uuid.uuid4().hex[:12]
        self._seq = 0
        self.rows_written = 0
        self._reset()

    def _reset(self) -> None:
        self._ids: list[str] = []
        self._members: list[str] = []
        self._ts: list[int] = []
        self._cols: dict[str, list[Any]] = {f.name: [] for f in FEATURES}

    def add(self, fi: FeatureInput, features: dict[str, Any]) -> None:
        self._ids.append(fi.transaction_id)
        self._members.append(fi.member_id)
        self._ts.append(int(round(fi.ts * 1_000_000)))
        cols = self._cols
        for name, value in features.items():
            cols[name].append(value)
        if len(self._ids) >= self.chunk_rows:
            self.flush()

    def flush(self) -> None:
        if not self._ids:
            return
        arrays = [
            pa.array(self._ids, pa.string()),
            pa.array(self._members, pa.string()),
            pa.array(self._ts, pa.timestamp("us", tz="UTC")),
        ]
        arrays += [pa.array(self._cols[f.name], _ARROW_TYPES[f.dtype]) for f in FEATURES]
        table = pa.Table.from_arrays(arrays, schema=self.schema)
        path = self.directory / f"part-{self._run}-{self._seq:05d}.parquet"
        pq.write_table(table, path, compression="zstd")
        self.rows_written += len(self._ids)
        self._seq += 1
        self._reset()

    def close(self) -> None:
        self.flush()

    def __enter__(self) -> "FeatureWriter":
        return self

    def __exit__(self, *exc: object) -> None:
        if exc[0] is None:
            self.close()


class OfflineFeatureStore:
    """Per-tenant Parquet datasets under {root}/{tenant_id}/features/."""

    def __init__(self, root: str | Path) -> None:
        self.root = Path(root)

    def features_dir(self, tenant_id: str) -> Path:
        return self.root / tenant_id / "features" / f"v{CATALOG_VERSION.split('.')[0]}"

    def writer(self, tenant_id: str, chunk_rows: int = 100_000) -> FeatureWriter:
        return FeatureWriter(self.features_dir(tenant_id), chunk_rows)

    def clear(self, tenant_id: str) -> None:
        d = self.features_dir(tenant_id)
        if d.exists():
            for f in d.glob("part-*.parquet"):
                f.unlink()

    def read(self, tenant_id: str, start: datetime | None = None, end: datetime | None = None,
             columns: list[str] | None = None) -> pd.DataFrame:
        """Feature rows with start <= event_ts < end, one row per transaction."""
        d = self.features_dir(tenant_id)
        if not d.exists() or not any(d.glob("part-*.parquet")):
            return arrow_schema().empty_table().to_pandas()
        ds = pads.dataset(d, format="parquet")
        flt = None
        if start is not None:
            flt = pads.field("event_ts") >= pa.scalar(start, pa.timestamp("us", tz="UTC"))
        if end is not None:
            cond = pads.field("event_ts") < pa.scalar(end, pa.timestamp("us", tz="UTC"))
            flt = cond if flt is None else flt & cond
        if columns is not None:
            columns = list(dict.fromkeys(["transaction_id", "member_id", "event_ts", *columns]))
        df = ds.to_table(filter=flt, columns=columns).to_pandas()
        # A re-run of a backfill may have written a transaction twice; keep the newest.
        return df.drop_duplicates("transaction_id", keep="last").sort_values("event_ts").reset_index(drop=True)


# ---------------------------------------------------------------------------
# Replay
# ---------------------------------------------------------------------------

# One transaction in a replay stream: the feature input and, if the transaction
# was eventually labeled fraud, the epoch at which that label became known.
ReplayTxn = tuple[FeatureInput, float | None]
# One member event: (epoch, member_id, event_type).
ReplayMemberEvent = tuple[float, str, str]


@dataclass(slots=True)
class ReplayStats:
    transactions: int = 0
    member_events: int = 0
    labels_applied: int = 0
    first_ts: float | None = None
    last_ts: float | None = None
    extra: dict[str, Any] = field(default_factory=dict)


def replay(
    tenant_id: str,
    txns: Iterable[ReplayTxn],
    backend: StateBackend,
    *,
    member_events: Iterable[ReplayMemberEvent] = (),
    sink: FeatureWriter | None = None,
) -> ReplayStats:
    """Walk a time-ordered history through the feature code. See the module docstring."""
    stats = ReplayStats()
    pending_labels: list[tuple[float, str]] = []     # heap of (available_ts, merchant_id)
    me_iter: Iterator[ReplayMemberEvent] = iter(member_events)
    next_me = next(me_iter, None)
    read, apply = backend.read_snapshot, backend.apply_transaction

    for fi, fraud_known_ts in txns:
        ts = fi.ts
        while next_me is not None and next_me[0] <= ts:
            backend.apply_member_event(tenant_id, next_me[1], next_me[2], next_me[0])
            stats.member_events += 1
            next_me = next(me_iter, None)
        while pending_labels and pending_labels[0][0] <= ts:
            _, merchant_id = heapq.heappop(pending_labels)
            backend.apply_label(tenant_id, merchant_id, 1)
            stats.labels_applied += 1

        snap = read(tenant_id, fi)
        features = derive_features(fi, snap)
        apply(tenant_id, fi, snap)
        if sink is not None:
            sink.add(fi, features)

        if fraud_known_ts is not None and fi.merchant_id:
            # The label only starts to influence features once it was known,
            # and never before the transaction itself.
            heapq.heappush(pending_labels, (max(fraud_known_ts, ts), fi.merchant_id))
        if stats.first_ts is None:
            stats.first_ts = ts
        stats.last_ts = ts
        stats.transactions += 1

    # Everything still pending is known today, so the state handed to the
    # online store must include it.
    while next_me is not None:
        backend.apply_member_event(tenant_id, next_me[1], next_me[2], next_me[0])
        stats.member_events += 1
        next_me = next(me_iter, None)
    for _, merchant_id in pending_labels:
        backend.apply_label(tenant_id, merchant_id, 1)
        stats.labels_applied += 1
    return stats


# ---------------------------------------------------------------------------
# Point-in-time training labels
# ---------------------------------------------------------------------------


def training_labels(features: pd.DataFrame, label_history: pd.DataFrame, as_of: datetime,
                    maturity_days: int = 60) -> pd.Series:
    """Labels as they were known at `as_of`. Returns 1.0 (fraud), 0.0 (legit), or NaN (not yet known).

    features       needs columns transaction_id and event_ts
    label_history  columns transaction_id, label, available_at, labeled_at (any number of rows
                   per transaction; rows with available_at after `as_of` are ignored)

    A transaction with no label by `as_of` counts as legitimate only once it is
    older than `maturity_days`: fraud reports and chargebacks take weeks to
    arrive, so treating last week's unlabeled transactions as clean would teach
    a model that recent fraud is normal.
    """
    as_of_ts = pd.Timestamp(as_of).tz_convert("UTC") if pd.Timestamp(as_of).tzinfo else pd.Timestamp(as_of, tz="UTC")
    y = pd.Series(float("nan"), index=features.index, dtype="float64")
    mature = features["event_ts"] <= as_of_ts - timedelta(days=maturity_days)
    y[mature] = 0.0

    if len(label_history):
        known = label_history[pd.to_datetime(label_history["available_at"], utc=True) <= as_of_ts]
        if len(known):
            sort_cols = [c for c in ("available_at", "labeled_at") if c in known.columns]
            latest = known.sort_values(sort_cols).drop_duplicates("transaction_id", keep="last")
            mapped = features["transaction_id"].map(latest.set_index("transaction_id")["label"])
            y[mapped == "fraud"] = 1.0
            y[mapped == "legit"] = 0.0
    y[features["event_ts"] > as_of_ts] = float("nan")
    return y


# ---------------------------------------------------------------------------
# Rebuild from the system of record
# ---------------------------------------------------------------------------

_TXN_REPLAY_SQL = """
    SELECT t.transaction_id, t.member_id, extract(epoch FROM t.ts)::float8, t.amount::float8,
           t.transaction_type, t.direction, t.channel, t.mcc, t.merchant_id, t.merchant_country,
           t.auth_method, t.device_id, t.payee_account_hash, t.geo_lat, t.geo_lon, t.is_new_payee
    FROM transactions t
    WHERE t.tenant_id = %s
    ORDER BY t.ts, t.transaction_id
"""


def load_member_context(conn: Any, tenant_id: str, backend: StateBackend) -> list[ReplayMemberEvent]:
    """Apply member profiles to `backend` and return the tenant's member events in time order.

    Profiles (join date, coarse home location) arrive as account_opened and
    address_changed events. They are applied before the replay starts: the join
    date never changes, and a home move is rare enough that using the latest
    known home for the whole history is an accepted approximation.
    """
    cur = conn.cursor(row_factory=tuple_row)
    for member_id, lat, lon, ts, event_type in cur.execute(
        "SELECT member_id, home_lat, home_lon, extract(epoch FROM ts)::float8, event_type"
        " FROM member_events WHERE tenant_id = %s"
        " AND (event_type = 'account_opened' OR home_lat IS NOT NULL) ORDER BY ts, event_id", (tenant_id,)
    ):
        backend.apply_member_profile(tenant_id, member_id, lat, lon, ts if event_type == "account_opened" else None)
    return [
        (float(ts), member_id, event_type)
        for ts, member_id, event_type in cur.execute(
            "SELECT extract(epoch FROM ts)::float8, member_id, event_type"
            " FROM member_events WHERE tenant_id = %s AND event_type <> 'account_opened'"
            " ORDER BY ts, event_id", (tenant_id,)
        )
    ]


def rebuild_online_state(db: Any, target: RedisBackend, tenant_id: str, tz: ZoneInfo,
                         offline: OfflineFeatureStore | None = None) -> dict[str, Any]:
    """Recompute a tenant's feature state from Postgres and load it into Redis.

    With `offline` given, the offline feature files are regenerated as well.
    """
    mem = InMemoryBackend()
    sink = None
    if offline is not None:
        offline.clear(tenant_id)
        sink = offline.writer(tenant_id)
    with db.tenant_tx(tenant_id) as conn:
        member_events = load_member_context(conn, tenant_id, mem)
        # A fraud label influences features only from the moment it became known (label_ts).
        fraud_known: dict[str, float] = {
            txn_id: known
            for txn_id, known in conn.cursor(row_factory=tuple_row).execute(
                "SELECT transaction_id, extract(epoch FROM coalesce(label_ts, ts))::float8"
                " FROM transactions WHERE tenant_id = %s AND label = 'fraud'", (tenant_id,))
        }

        def stream() -> Iterator[ReplayTxn]:
            with conn.cursor(name="tg_rebuild", row_factory=tuple_row) as cur:
                cur.itersize = 20_000
                cur.execute(_TXN_REPLAY_SQL, (tenant_id,))
                for r in cur:
                    hour, dow = local_hour_dow(r[2], tz)
                    fi = FeatureInput(r[0], r[1], r[2], r[3], r[4], r[5], r[6], hour, dow, r[7], r[8],
                                      r[9], r[10], r[11], r[12], r[13], r[14], r[15])
                    yield fi, fraud_known.get(r[0])

        stats = replay(tenant_id, stream(), mem, member_events=member_events, sink=sink)
    if sink is not None:
        sink.close()
    exported = export_to_redis(mem, target, tenant_id)
    return {"transactions": stats.transactions, "member_events": stats.member_events,
            "labels_applied": stats.labels_applied, "exported": exported,
            "rebuilt_at": datetime.now(UTC).isoformat()}
