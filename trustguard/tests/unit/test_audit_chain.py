"""Hash chain semantics: any edit, deletion, reordering or truncation is detected."""
from __future__ import annotations

from dataclasses import replace

from hypothesis import given, strategies as st

from services.audit.log import AuditEvent, InMemoryAuditLog, canonical_payload, compute_entry_hash, verify_entries

T = "00000000-0000-0000-0000-000000000001"


def _log(n: int = 6) -> InMemoryAuditLog:
    log = InMemoryAuditLog()
    for i in range(n):
        log.append(T, AuditEvent("service:test", "thing.happened", "thing", f"id-{i}", {"i": i, "note": "x"}))
    return log


def _head(entries):
    return (entries[-1].seq, entries[-1].entry_hash)


def test_intact_chain_verifies():
    r = _log().verify(T)
    assert r.ok and r.entries_checked == 6 and r.head_seq == 6


def test_edited_entry_is_detected_at_its_sequence_number():
    e = _log().entries(T)
    e[2] = replace(e[2], payload=canonical_payload({"i": 2, "note": "edited"}))
    r = verify_entries(e, _head(e))
    assert not r.ok and r.first_bad_seq == 3 and "altered" in r.error


def test_edit_with_recomputed_hash_breaks_the_next_link():
    e = _log().entries(T)
    forged_payload = canonical_payload({"i": 2, "note": "edited"})
    x = e[2]
    e[2] = replace(x, payload=forged_payload, entry_hash=compute_entry_hash(
        x.prev_hash, x.tenant_id, x.seq, x.ts_us, x.actor, x.action, x.entity_type, x.entity_id, forged_payload))
    r = verify_entries(e, _head(e))
    assert not r.ok and r.first_bad_seq == 4 and "broken link" in r.error


def test_deleted_and_reordered_entries_are_detected():
    e = _log().entries(T)
    assert verify_entries(e[:2] + e[3:], _head(e)).first_bad_seq == 3
    swapped = e[:1] + [e[2], e[1]] + e[3:]
    assert not verify_entries(swapped, _head(e)).ok


def test_truncated_tail_is_caught_by_head_and_by_checkpoint():
    e = _log().entries(T)
    assert not verify_entries(e[:4], _head(e)).ok                      # head still points at seq 6
    # An attacker who also rewrites the head defeats the head check, but not an external checkpoint.
    r = verify_entries(e[:4], _head(e[:4]), checkpoints={6: e[5].entry_hash})
    assert not r.ok and "truncated" in r.error
    assert verify_entries(e, _head(e), checkpoints={3: e[2].entry_hash, 6: e[5].entry_hash}).ok


def test_chains_are_independent_per_tenant():
    log = _log()
    log.append("00000000-0000-0000-0000-000000000002", AuditEvent("a", "b", "c", "d", {}))
    assert log.verify(T).entries_checked == 6
    assert log.entries("00000000-0000-0000-0000-000000000002")[0].seq == 1


@given(st.dictionaries(st.text(max_size=8), st.one_of(st.integers(), st.text(max_size=20), st.booleans(), st.none()), max_size=6))
def test_canonical_payload_is_order_independent(d):
    assert canonical_payload(d) == canonical_payload(dict(reversed(list(d.items()))))


def test_hash_fields_are_length_prefixed_so_boundaries_cannot_be_shifted():
    a = compute_entry_hash("0" * 64, T, 1, 1, "ab", "c", "t", "id", "{}")
    b = compute_entry_hash("0" * 64, T, 1, 1, "a", "bc", "t", "id", "{}")
    assert a != b
