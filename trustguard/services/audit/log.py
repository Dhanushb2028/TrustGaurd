"""Append-only, hash-chained audit log (build prompt sections 2.5 and 12).

Every decision, action, rule change, approval and configuration change is written
here. Each entry stores the SHA-256 of (its own content + the previous entry's
hash), so the log is tamper-evident: altering, removing or reordering any entry
changes every later hash and `verify` reports the first sequence number that fails.

Postgres is the system of record: a trigger assigns the sequence number, the
timestamp and both hashes (see infra/postgres/migrations/0001_foundations.sql),
and further triggers reject UPDATE, DELETE and TRUNCATE. This module mirrors the
hash function exactly so the chain can be verified independently of the database
code that wrote it. `InMemoryAuditLog` implements the same chain for tests and
offline tools.

What a hash chain cannot detect on its own is someone with full database control
truncating the tail and rewriting the head. `checkpoint` exports the head hash so
it can be kept outside the database (object-lock storage, the institution's SIEM);
`verify` then proves the log still contains every checkpointed entry.
"""
from __future__ import annotations

import hashlib
import json
import threading
import time
from dataclasses import dataclass
from typing import Any, Iterable, Iterator
from uuid import UUID

import psycopg

GENESIS_HASH = "0" * 64


@dataclass(frozen=True)
class AuditEvent:
    actor: str  # who: "service:ingestion", "analyst:jdoe", "admin:asmith"
    action: str  # what: "transaction.ingested", "tenant.autonomy_changed"
    entity_type: str
    entity_id: str
    payload: dict[str, Any]  # must contain identifiers and hashes only, never raw PII


@dataclass(frozen=True)
class AuditEntry:
    tenant_id: str
    seq: int
    ts_us: int
    actor: str
    action: str
    entity_type: str
    entity_id: str
    payload: str
    prev_hash: str
    entry_hash: str


@dataclass(frozen=True)
class VerificationResult:
    ok: bool
    entries_checked: int
    head_seq: int
    head_hash: str
    error: str | None = None
    first_bad_seq: int | None = None


def canonical_payload(payload: dict[str, Any]) -> str:
    """Deterministic JSON: sorted keys, no insignificant whitespace. The exact string is hashed."""
    text = json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False, default=str)
    return text.replace("\\u0000", "")  # Postgres jsonb cannot represent NUL


def compute_entry_hash(
    prev_hash: str, tenant_id: str, seq: int, ts_us: int,
    actor: str, action: str, entity_type: str, entity_id: str, payload: str,
) -> str:
    """Must stay byte-for-byte identical to the SQL function audit_entry_hash."""
    fields = (prev_hash, str(tenant_id), str(seq), str(ts_us), actor, action, entity_type, entity_id, payload)
    material = "".join(f"{len(f)}:{f}" for f in fields)
    return hashlib.sha256(material.encode("utf-8")).hexdigest()


def verify_entries(
    entries: Iterable[AuditEntry],
    head: tuple[int, str] | None = None,
    checkpoints: dict[int, str] | None = None,
) -> VerificationResult:
    """Walk a chain from sequence 1 and report the first inconsistency, if any.

    head:        (last_seq, last_hash) as recorded by the store; catches a truncated tail.
    checkpoints: {seq: entry_hash} exported earlier and kept elsewhere; catches a rewritten
                 history even if the rewrite is internally consistent.
    """
    prev_hash, expected_seq, last_ts, n = GENESIS_HASH, 1, 0, 0
    pending = dict(checkpoints or {})

    def fail(msg: str, seq: int | None) -> VerificationResult:
        return VerificationResult(False, n, expected_seq - 1, prev_hash, msg, seq)

    for e in entries:
        if e.seq != expected_seq:
            return fail(f"sequence break: expected {expected_seq}, found {e.seq}", expected_seq)
        if e.prev_hash != prev_hash:
            return fail("broken link: prev_hash does not match the preceding entry", e.seq)
        recomputed = compute_entry_hash(
            e.prev_hash, e.tenant_id, e.seq, e.ts_us, e.actor, e.action, e.entity_type, e.entity_id, e.payload
        )
        if recomputed != e.entry_hash:
            return fail("content altered: stored hash does not match entry content", e.seq)
        if e.ts_us < last_ts:
            return fail("timestamp runs backwards", e.seq)
        if e.seq in pending and pending.pop(e.seq) != e.entry_hash:
            return fail("checkpoint mismatch: history was rewritten after the checkpoint was taken", e.seq)
        prev_hash, last_ts = e.entry_hash, e.ts_us
        expected_seq += 1
        n += 1

    if head is not None and (head[0] != expected_seq - 1 or head[1] != prev_hash):
        return fail(f"chain head mismatch: head says seq {head[0]}, log ends at {expected_seq - 1}", expected_seq)
    if pending:
        missing = min(pending)
        return fail(f"checkpointed entry {missing} is missing: the log was truncated", missing)
    return VerificationResult(True, n, expected_seq - 1, prev_hash)


class InMemoryAuditLog:
    """Same chain semantics as the Postgres trigger, held in process memory."""

    def __init__(self) -> None:
        self._chains: dict[str, list[AuditEntry]] = {}
        self._lock = threading.Lock()

    def append(self, tenant_id: UUID | str, event: AuditEvent) -> AuditEntry:
        tid = str(tenant_id)
        with self._lock:
            chain = self._chains.setdefault(tid, [])
            prev_hash = chain[-1].entry_hash if chain else GENESIS_HASH
            seq = len(chain) + 1
            ts_us = max(time.time_ns() // 1000, chain[-1].ts_us if chain else 0)
            payload = canonical_payload(event.payload)
            entry_hash = compute_entry_hash(
                prev_hash, tid, seq, ts_us, event.actor, event.action, event.entity_type, event.entity_id, payload
            )
            entry = AuditEntry(
                tid, seq, ts_us, event.actor, event.action, event.entity_type, event.entity_id,
                payload, prev_hash, entry_hash,
            )
            chain.append(entry)
            return entry

    def entries(self, tenant_id: UUID | str) -> list[AuditEntry]:
        return list(self._chains.get(str(tenant_id), []))

    def verify(self, tenant_id: UUID | str, checkpoints: dict[int, str] | None = None) -> VerificationResult:
        chain = self.entries(tenant_id)
        head = (chain[-1].seq, chain[-1].entry_hash) if chain else (0, GENESIS_HASH)
        return verify_entries(chain, head, checkpoints)


class PostgresAuditLog:
    """Audit log backed by the audit_log table. All methods take the caller's connection so an
    audit entry commits or rolls back together with the change it describes."""

    @staticmethod
    def append(conn: psycopg.Connection, tenant_id: UUID | str, event: AuditEvent) -> tuple[int, str]:
        row = conn.execute(
            "INSERT INTO audit_log (tenant_id, actor, action, entity_type, entity_id, payload) "
            "VALUES (%s, %s, %s, %s, %s, %s) RETURNING seq, entry_hash",
            (str(tenant_id), event.actor, event.action, event.entity_type, event.entity_id,
             canonical_payload(event.payload)),
        ).fetchone()
        return row["seq"], row["entry_hash"]

    @staticmethod
    def head(conn: psycopg.Connection, tenant_id: UUID | str) -> tuple[int, str]:
        row = conn.execute(
            "SELECT last_seq, last_hash FROM audit_chain_head WHERE tenant_id = %s", (str(tenant_id),)
        ).fetchone()
        return (row["last_seq"], row["last_hash"]) if row else (0, GENESIS_HASH)

    @staticmethod
    def iter_entries(conn: psycopg.Connection, tenant_id: UUID | str, upto_seq: int) -> Iterator[AuditEntry]:
        # Entries at or below the head are immutable, so reading them in pages is consistent
        # even while new entries are being appended.
        page, after = 5000, 0
        while after < upto_seq:
            rows = conn.execute(
                "SELECT tenant_id::text AS tenant_id, seq, ts_us, actor, action, entity_type, entity_id, "
                "payload, prev_hash, entry_hash FROM audit_log "
                "WHERE tenant_id = %s AND seq > %s AND seq <= %s ORDER BY seq LIMIT %s",
                (str(tenant_id), after, upto_seq, page),
            ).fetchall()
            if not rows:
                return
            for r in rows:
                yield AuditEntry(**r)
            after = rows[-1]["seq"]

    @classmethod
    def verify(
        cls, conn: psycopg.Connection, tenant_id: UUID | str, checkpoints: dict[int, str] | None = None
    ) -> VerificationResult:
        head = cls.head(conn, tenant_id)
        return verify_entries(cls.iter_entries(conn, tenant_id, head[0]), head, checkpoints)
