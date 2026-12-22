"""Ingestion pipeline: normalize, enrich with behavioural features, persist, audit.

Real-time order of operations for one transaction:

  1. normalize   tokenize identifiers, scrub free text (services/ingestion/normalize.py)
  2. features    read the member/device/payee/merchant state and derive the feature
                 vector as of this moment, WITHOUT changing any state
  3. persist     one database transaction: the canonical row, the feature vector,
                 and the audit entry commit together or not at all
  4. state       fold the transaction into the online behavioural state

State is updated only after the database commit. If the commit fails or the row
turns out to be a duplicate, the member's velocity counters are untouched, so a
retried request can never be double counted.

Scoring attaches between steps 2 and 3 (services/orchestrator): the rule engine
evaluates every active and shadow rule, the second-opinion model runs for the
configured bands, and the policy table picks the action. The decision, its case,
hold and outreach records commit in the same database transaction as the
transaction itself (step 3). Member messages go out only after that commit.

A pipeline built without a DecisionService (unit tests of ingestion alone) records
decision.action = "not_scored" rather than inventing an approval.
"""
from __future__ import annotations

import hashlib
import logging
import time
import uuid
from itertools import islice
from typing import Any, Iterable, Iterator, Mapping

import orjson
from psycopg.types.json import Jsonb
from pydantic import ValidationError

from services.audit.log import AuditEvent, PostgresAuditLog
from services.common.db import Database
from services.common.schema import Label, MemberEvent, MemberEventType, Transaction
from services.features.backends import StateBackend
from services.features.catalog import CATALOG_VERSION
from services.features.compute import derive_features, feature_input_from_txn
from services.ingestion.adapters.base import TransactionSourceAdapter
from services.ingestion.normalize import (
    TenantMismatch,
    normalize_member_event,
    normalize_transaction,
    parse_transaction,
)
from services.tenants.directory import TenantRuntime

log = logging.getLogger("trustguard.ingestion")

ACTOR = "service:ingestion"
DECISION_NOT_SCORED = {
    "action": "not_scored",
    "reason": "No scoring engine is attached in this build phase. The transaction was "
              "validated, enriched and recorded; nothing was approved, flagged or held.",
}

TXN_COLUMNS = (
    "tenant_id", "transaction_id", "member_id", "account_id", "card_id", "ts", "amount", "currency",
    "transaction_type", "direction", "merchant_id", "merchant_name", "mcc", "merchant_country",
    "merchant_city", "channel", "device_id", "device_fingerprint", "ip_address", "user_agent",
    "geo_lat", "geo_lon", "is_new_payee", "payee_account_hash", "auth_method", "label",
    "label_source", "label_ts", "source",
)
_COLS = ", ".join(TXN_COLUMNS)
_INSERT_TXN = (
    f"INSERT INTO transactions ({_COLS}) VALUES ({', '.join(['%s'] * len(TXN_COLUMNS))}) "
    "ON CONFLICT (tenant_id, transaction_id) DO NOTHING RETURNING 1 AS inserted"
)
BATCH_CHUNK_ROWS = 5_000


def txn_row(t: Transaction, source: str) -> tuple:
    return (
        str(t.tenant_id), t.transaction_id, t.member_id, t.account_id, t.card_id, t.timestamp, t.amount,
        t.currency, t.transaction_type.value, t.direction.value, t.merchant_id, t.merchant_name, t.mcc,
        t.merchant_country, t.merchant_city, t.channel.value, t.device_id, t.device_fingerprint,
        str(t.ip_address) if t.ip_address else None, t.user_agent, t.geo_lat, t.geo_lon, t.is_new_payee,
        t.payee_account_hash, t.auth_method.value if t.auth_method else None, t.label.value,
        t.label_source.value if t.label_source else None, t.label_timestamp, source,
    )


def validation_errors(exc: ValidationError) -> list[dict[str, str]]:
    """Field-level errors safe to return to a caller: field names and messages, never the
    submitted values (a rejected record may be rejected precisely because it holds a card number)."""
    return [
        {"field": ".".join(str(p) for p in e["loc"]) or "(record)", "message": e["msg"]}
        for e in exc.errors(include_url=False, include_input=False, include_context=False)
    ]


def _chunks(it: Iterable, size: int) -> Iterator[list]:
    it = iter(it)
    while chunk := list(islice(it, size)):
        yield chunk


class IngestionPipeline:
    def __init__(self, db: Database, backend: StateBackend, decisions: Any = None):
        self.db, self.backend = db, backend
        self.decisions = decisions  # services.orchestrator.service.DecisionService

    # ------------------------------------------------------------------ real time
    def process(self, rt: TenantRuntime, record: Mapping[str, Any], source: str) -> dict[str, Any]:
        """Run one transaction through the pipeline. Raises ValidationError or TenantMismatch."""
        t0 = time.perf_counter()
        txn, notes = normalize_transaction(rt, parse_transaction(record))
        return self._run(rt, txn, notes, source, t0)

    def _run(self, rt: TenantRuntime, txn: Transaction, notes: list[str], source: str, t0: float) -> dict[str, Any]:
        fi = feature_input_from_txn(txn, rt.tz)
        t1 = time.perf_counter()

        snap = self.backend.read_snapshot(rt.tenant_id, fi)
        features = derive_features(fi, snap)
        t2 = time.perf_counter()

        scored = settings = None
        txn_view = {
            "transaction_id": txn.transaction_id, "member_id": txn.member_id, "ts": txn.timestamp,
            "amount": txn.amount, "transaction_type": txn.transaction_type.value, "channel": txn.channel.value,
            "merchant_name": txn.merchant_name, "merchant_city": txn.merchant_city,
        }
        if self.decisions is not None:
            settings = self.decisions.tenant_settings(self.db, rt.tenant_id)
            scored = self.decisions.score(rt.tenant_id, rt.tenant.autonomy_level, txn_view, features, settings)
        t2b = time.perf_counter()
        decision = scored.response() if scored else DECISION_NOT_SCORED
        sends: list = []

        with self.db.tenant_tx(rt.tenant_id) as conn:
            inserted = conn.execute(_INSERT_TXN, txn_row(txn, source)).fetchone()
            if inserted is None:
                return self._duplicate(conn, rt, txn.transaction_id)
            conn.execute(
                "INSERT INTO transaction_features (tenant_id, transaction_id, feature_version, features) "
                "VALUES (%s, %s, %s, %s)",
                (rt.tenant_id, txn.transaction_id, CATALOG_VERSION, Jsonb(features, dumps=_json_dumps)),
            )
            if scored is not None:
                sends = self.decisions.record(conn, {"tenant_id": rt.tenant_id, "display_name": rt.tenant.display_name},
                                              txn_view, scored, settings)
            audit_seq, _ = PostgresAuditLog.append(conn, rt.tenant_id, AuditEvent(
                actor=ACTOR, action="transaction.decided" if scored else "transaction.ingested",
                entity_type="transaction", entity_id=txn.transaction_id,
                # Identifiers and hashes only: the audit log must never become a second copy of member data.
                payload={"source": source, "record_sha256": txn.record_hash(),
                         "feature_version": CATALOG_VERSION, "decision": decision["action"],
                         "score": scored.score if scored else None, "band": scored.band if scored else None,
                         "policy_row": scored.policy_row if scored else None,
                         "rules_fired": [f["rule_id"] for f in scored.fired] if scored else [],
                         "shadow_fired": [f["rule_id"] for f in scored.shadow_fired] if scored else [],
                         "second_opinion": (scored.lm or {}).get("verdict") if scored else None,
                         "rule_set_version": scored.rule_set_version if scored else None,
                         "autonomy_level": rt.tenant.autonomy_level, "sanitization": notes},
            ))
        t3 = time.perf_counter()
        if sends:
            self.decisions.deliver(self.db, sends)

        try:
            self.backend.apply_transaction(rt.tenant_id, fi, snap)
            if txn.label is Label.FRAUD and txn.merchant_id:
                self.backend.apply_label(rt.tenant_id, txn.merchant_id, 1)
        except Exception:  # noqa: BLE001
            # The transaction is durably recorded. A missed state update makes later
            # velocity features slightly low until the next rebuild; failing the request
            # here would instead make a payment system retry a transaction we already have.
            log.exception("feature state update failed tenant=%s txn=%s", rt.tenant_id, txn.transaction_id)
        t4 = time.perf_counter()

        latency = {
            "normalize": round((t1 - t0) * 1e3, 3), "features": round((t2 - t1) * 1e3, 3),
            "decision": round((t2b - t2) * 1e3, 3), "persist": round((t3 - t2b) * 1e3, 3),
            "state_update": round((t4 - t3) * 1e3, 3), "total": round((t4 - t0) * 1e3, 3),
        }
        if scored is not None:
            latency.update({f"decision_{k}": v for k, v in scored.latency_ms.items()})
        return {
            "transaction_id": txn.transaction_id,
            "status": "accepted",
            "decision": decision,
            "autonomy_level": rt.tenant.autonomy_level,
            "feature_version": CATALOG_VERSION,
            "features": features,
            "sanitization": notes,
            "audit_seq": audit_seq,
            "latency_ms": latency,
        }

    def _duplicate(self, conn: Any, rt: TenantRuntime, transaction_id: str) -> dict[str, Any]:
        row = conn.execute(
            "SELECT feature_version, features FROM transaction_features WHERE tenant_id = %s AND transaction_id = %s",
            (rt.tenant_id, transaction_id),
        ).fetchone()
        d = conn.execute("SELECT action, score, band, policy_row FROM decisions WHERE tenant_id = %s AND transaction_id = %s",
                         (rt.tenant_id, transaction_id)).fetchone()
        return {
            "transaction_id": transaction_id, "status": "duplicate", "decision": dict(d) if d else DECISION_NOT_SCORED,
            "autonomy_level": rt.tenant.autonomy_level,
            "feature_version": row["feature_version"] if row else None,
            "features": row["features"] if row else None,
            "sanitization": [], "audit_seq": None, "latency_ms": None,
        }

    def get_transaction(self, rt: TenantRuntime, transaction_id: str) -> dict[str, Any] | None:
        with self.db.tenant_tx(rt.tenant_id) as conn:
            row = conn.execute(
                "SELECT t.*, f.feature_version, f.features FROM transactions t "
                "LEFT JOIN transaction_features f USING (tenant_id, transaction_id) "
                "WHERE t.tenant_id = %s AND t.transaction_id = %s", (rt.tenant_id, transaction_id),
            ).fetchone()
        return row

    # ------------------------------------------------------------------ member events
    def process_member_event(self, rt: TenantRuntime, event: MemberEvent, source: str,
                             update_state: bool = True) -> dict[str, Any]:
        event = normalize_member_event(rt, event)
        with self.db.tenant_tx(rt.tenant_id) as conn:
            inserted = conn.execute(
                "INSERT INTO member_events (tenant_id, event_id, member_id, ts, event_type, home_lat, home_lon, source) "
                "VALUES (%s, %s, %s, %s, %s, %s, %s, %s) ON CONFLICT (tenant_id, event_id) DO NOTHING RETURNING 1 AS inserted",
                (rt.tenant_id, event.event_id, event.member_id, event.timestamp, event.event_type.value,
                 event.home_lat, event.home_lon, source),
            ).fetchone()
            if inserted is None:
                return {"event_id": event.event_id, "status": "duplicate"}
            audit_seq, _ = PostgresAuditLog.append(conn, rt.tenant_id, AuditEvent(
                actor=ACTOR, action="member_event.ingested", entity_type="member_event", entity_id=event.event_id,
                payload={"source": source, "event_type": event.event_type.value},
            ))
        if update_state:
            self.apply_member_event_state(rt, event)
        return {"event_id": event.event_id, "status": "accepted", "audit_seq": audit_seq}

    def apply_member_event_state(self, rt: TenantRuntime, event: MemberEvent) -> None:
        ts = event.timestamp.timestamp()
        if event.event_type is MemberEventType.ACCOUNT_OPENED:
            self.backend.apply_member_profile(rt.tenant_id, event.member_id, event.home_lat, event.home_lon, ts)
            return
        if event.home_lat is not None:
            self.backend.apply_member_profile(rt.tenant_id, event.member_id, event.home_lat, event.home_lon, None)
        self.backend.apply_member_event(rt.tenant_id, event.member_id, event.event_type.value, ts)

    # ------------------------------------------------------------------ batch
    def ingest_batch(self, rt: TenantRuntime, records: Iterable[Mapping[str, Any]],
                     adapter: TransactionSourceAdapter, mode: str = "historical",
                     content_sha256: str | None = None, max_errors: int = 100) -> dict[str, Any]:
        """Load a file of transactions.

        mode="historical": store only. Past data (with labels) for onboarding; features for
            it are built afterwards by replaying the whole history in time order
            (python -m services.features rebuild-state), which is what keeps them point-in-time correct.
        mode="feed": a periodic file from an institution with no real-time interface. Rows are
            sorted by time and each one goes through the same pipeline as a real-time transaction.
        """
        if mode not in ("historical", "feed"):
            raise ValueError("mode must be 'historical' or 'feed'")
        batch_id = uuid.uuid4()
        source = f"batch:{adapter.name}"
        counts = {"received": 0, "accepted": 0, "duplicates": 0, "rejected": 0}
        errors: list[dict[str, Any]] = []
        digest = hashlib.sha256()

        def reject(row_no: int, detail: list[dict[str, str]]) -> None:
            counts["rejected"] += 1
            if len(errors) < max_errors:
                errors.append({"row": row_no, "errors": detail})

        def parsed() -> Iterator[Transaction]:
            for row_no, record in enumerate(records, start=1):
                counts["received"] += 1
                if "__parse_error__" in record:
                    reject(row_no, [{"field": "(record)", "message": str(record["__parse_error__"])}])
                    continue
                try:
                    txn, _ = normalize_transaction(
                        rt, parse_transaction(adapter.to_canonical(record), trust_tenant_field=False))
                except ValidationError as exc:
                    reject(row_no, validation_errors(exc))
                    continue
                except (TenantMismatch, TypeError, ValueError, KeyError) as exc:
                    reject(row_no, [{"field": "(record)", "message": f"{type(exc).__name__}: could not map record"}])
                    continue
                digest.update(txn.transaction_id.encode())
                yield txn

        with self.db.tenant_tx(rt.tenant_id) as conn:
            conn.execute(
                "INSERT INTO ingest_batches (tenant_id, batch_id, source, mode, content_sha256) VALUES (%s, %s, %s, %s, %s)",
                (rt.tenant_id, batch_id, source, mode, content_sha256 or "pending"),
            )

        if mode == "historical":
            for chunk in _chunks(parsed(), BATCH_CHUNK_ROWS):
                with self.db.tenant_tx(rt.tenant_id) as conn:
                    conn.execute("CREATE TEMP TABLE tg_stage (LIKE transactions INCLUDING DEFAULTS) ON COMMIT DROP")
                    with conn.cursor().copy(f"COPY tg_stage ({_COLS}) FROM STDIN") as copy:
                        for txn in chunk:
                            copy.write_row(txn_row(txn, source))
                    # Row-level security and every CHECK constraint apply on this insert,
                    # exactly as they would for a single-row write.
                    n = conn.execute(
                        "INSERT INTO transactions SELECT * FROM tg_stage "
                        "ON CONFLICT (tenant_id, transaction_id) DO NOTHING").rowcount
                counts["accepted"] += n
                counts["duplicates"] += len(chunk) - n
        else:
            for txn in sorted(parsed(), key=lambda t: t.timestamp):
                result = self._run(rt, txn, [], source, time.perf_counter())
                counts["accepted" if result["status"] == "accepted" else "duplicates"] += 1

        sha = content_sha256 or digest.hexdigest()
        with self.db.tenant_tx(rt.tenant_id) as conn:
            conn.execute(
                "UPDATE ingest_batches SET received = %s, accepted = %s, duplicates = %s, rejected = %s, "
                "content_sha256 = %s, completed_at = now() WHERE tenant_id = %s AND batch_id = %s",
                (counts["received"], counts["accepted"], counts["duplicates"], counts["rejected"], sha,
                 rt.tenant_id, batch_id),
            )
            PostgresAuditLog.append(conn, rt.tenant_id, AuditEvent(
                actor=ACTOR, action="batch.ingested", entity_type="ingest_batch", entity_id=str(batch_id),
                payload={"source": source, "mode": mode, "content_sha256": sha, **counts},
            ))
        return {"batch_id": str(batch_id), "mode": mode, "source": source, **counts,
                "errors": errors, "errors_truncated": counts["rejected"] > len(errors)}

    def ingest_member_events(self, rt: TenantRuntime, events: Iterable[MemberEvent], source: str) -> dict[str, int]:
        """Bulk-store historical member events (state is built later by the feature rebuild)."""
        received = accepted = 0
        for chunk in _chunks(events, BATCH_CHUNK_ROWS):
            with self.db.tenant_tx(rt.tenant_id) as conn:
                cur = conn.cursor()
                cur.executemany(
                    "INSERT INTO member_events (tenant_id, event_id, member_id, ts, event_type, home_lat, home_lon, source) "
                    "VALUES (%s, %s, %s, %s, %s, %s, %s, %s) ON CONFLICT (tenant_id, event_id) DO NOTHING",
                    [(rt.tenant_id, e.event_id, e.member_id, e.timestamp, e.event_type.value, e.home_lat,
                      e.home_lon, source) for e in chunk],
                )
                accepted += cur.rowcount
            received += len(chunk)
        with self.db.tenant_tx(rt.tenant_id) as conn:
            PostgresAuditLog.append(conn, rt.tenant_id, AuditEvent(
                actor=ACTOR, action="member_events.batch_ingested", entity_type="tenant", entity_id=rt.tenant_id,
                payload={"source": source, "received": received, "accepted": accepted},
            ))
        return {"received": received, "accepted": accepted, "duplicates": received - accepted}


def _json_dumps(obj: Any) -> str:
    return orjson.dumps(obj).decode()
