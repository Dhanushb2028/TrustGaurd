"""Feature state backends.

Two implementations of one small interface:

  InMemoryBackend  Python dicts. Used for offline replay (historical backfill,
                   training data, state rebuilds), where millions of events are
                   processed in time order and speed matters.
  RedisBackend     The online store. One read round trip and one optimistic
                   write per transaction.

Both delegate every state transition to the pure functions in state.py and
every linking decision to compute.link_plan, so they cannot disagree about what
a feature means. tests/unit/test_feature_parity.py replays the same stream
through both and asserts identical features.

Redis data model (prefix tg:{tenant}:fs:)
    m:{member_id}        JSON member state (see state.py)
    d:{device_id}        ZSET  member_id -> epoch that member first used the device
    p:{payee_token}      ZSET  member_id -> epoch that member first paid the payee
    mer:{merchant_id}    HASH  n = transactions seen, f = confirmed fraud count
    g:comp               HASH  member_id -> component id
    g:m:{component_id}   SET   members of the component

Redis is a rebuildable cache, not the system of record. If it is lost, or an
update fails after the database commit, `python -m services.features
rebuild-state` reconstructs it from Postgres.
"""

from __future__ import annotations

from abc import ABC, abstractmethod
from bisect import bisect_left, bisect_right, insort
from typing import Any

import orjson
import redis
from redis.exceptions import WatchError

from services.features.compute import (
    PAYEE_BURST_WINDOW_S,
    FeatureInput,
    Snapshot,
    link_plan,
    uses_payee_graph,
)
from services.features.state import (
    MemberState,
    apply_profile_event,
    new_member_state,
    set_profile,
    update_member_state,
)


class StateBackend(ABC):
    @abstractmethod
    def read_snapshot(self, tenant_id: str, fi: FeatureInput) -> Snapshot:
        """State relevant to `fi` as of just before it. Must not modify stored state."""

    @abstractmethod
    def apply_transaction(self, tenant_id: str, fi: FeatureInput, snap: Snapshot) -> None:
        """Fold the transaction into the state. `snap` is the snapshot read for it."""

    @abstractmethod
    def apply_member_event(self, tenant_id: str, member_id: str, event_type: str, ts: float) -> None: ...

    @abstractmethod
    def apply_member_profile(self, tenant_id: str, member_id: str, home_lat: float | None,
                             home_lon: float | None, joined_ts: float | None) -> None: ...

    @abstractmethod
    def apply_label(self, tenant_id: str, merchant_id: str, fraud_delta: int) -> None:
        """Adjust a merchant's confirmed-fraud count when a label becomes known."""


# ---------------------------------------------------------------------------
# In-memory backend
# ---------------------------------------------------------------------------


class _Entity:
    """First-seen times per member for one device or payee."""

    __slots__ = ("first_seen", "times")

    def __init__(self) -> None:
        self.first_seen: dict[str, float] = {}   # insertion order = arrival order
        self.times: list[float] = []             # sorted first-seen times


class _TenantState:
    __slots__ = ("members", "devices", "payees", "merchants", "comp_of", "comp_members")

    def __init__(self) -> None:
        self.members: dict[str, MemberState] = {}
        self.devices: dict[str, _Entity] = {}
        self.payees: dict[str, _Entity] = {}
        self.merchants: dict[str, list[int]] = {}     # merchant_id -> [txn_count, fraud_known]
        self.comp_of: dict[str, str] = {}
        self.comp_members: dict[str, set[str]] = {}


class InMemoryBackend(StateBackend):
    def __init__(self) -> None:
        self._tenants: dict[str, _TenantState] = {}

    def tenant(self, tenant_id: str) -> _TenantState:
        t = self._tenants.get(tenant_id)
        if t is None:
            t = self._tenants[tenant_id] = _TenantState()
        return t

    def read_snapshot(self, tenant_id: str, fi: FeatureInput) -> Snapshot:
        t = self.tenant(tenant_id)
        st = t.members.get(fi.member_id)
        snap = Snapshot(member=st if st is not None else new_member_state())
        ts = fi.ts
        if fi.device_id:
            e = t.devices.get(fi.device_id)
            if e is not None:
                seen = e.first_seen.get(fi.member_id)
                snap.dev_member_first_seen = seen if seen is not None and seen <= ts else None
                snap.dev_member_count = bisect_right(e.times, ts)
        if uses_payee_graph(fi):
            e = t.payees.get(fi.payee)  # type: ignore[arg-type]
            if e is not None:
                seen = e.first_seen.get(fi.member_id)
                snap.payee_member_first_seen = seen if seen is not None and seen <= ts else None
                hi = bisect_right(e.times, ts)
                snap.payee_member_count = hi
                snap.payee_new_members_7d = hi - bisect_left(e.times, ts - PAYEE_BURST_WINDOW_S)
                if hi:
                    snap.payee_global_first_seen = e.times[0]
        if fi.merchant_id:
            m = t.merchants.get(fi.merchant_id)
            if m is not None:
                snap.merchant_txn_count, snap.merchant_fraud_known = m[0], m[1]
        comp = t.comp_of.get(fi.member_id)
        if comp is not None:
            snap.component_size = len(t.comp_members[comp])
        return snap

    def apply_transaction(self, tenant_id: str, fi: FeatureInput, snap: Snapshot) -> None:
        t = self.tenant(tenant_id)
        st = t.members.get(fi.member_id)
        if st is None:
            st = t.members[fi.member_id] = snap.member
        update_member_state(st, fi)
        link_device, link_payee = link_plan(fi, snap)

        if fi.device_id:
            e = t.devices.get(fi.device_id)
            if e is None:
                e = t.devices[fi.device_id] = _Entity()
            peer = self._record_first_seen(e, fi.member_id, fi.ts, want_peer="earliest" if link_device else None)
            if peer:
                self._union(t, fi.member_id, peer)
        if uses_payee_graph(fi):
            e = t.payees.get(fi.payee)  # type: ignore[arg-type]
            if e is None:
                e = t.payees[fi.payee] = _Entity()  # type: ignore[index]
            peer = self._record_first_seen(e, fi.member_id, fi.ts, want_peer="latest" if link_payee else None)
            if peer:
                self._union(t, fi.member_id, peer)
        if fi.merchant_id:
            m = t.merchants.get(fi.merchant_id)
            if m is None:
                t.merchants[fi.merchant_id] = [1, 0]
            else:
                m[0] += 1

    @staticmethod
    def _record_first_seen(e: _Entity, member_id: str, ts: float, want_peer: str | None) -> str | None:
        """Record the member on the entity; optionally return another member to link with."""
        prev = e.first_seen.get(member_id)
        if prev is None:
            peer = None
            if want_peer and e.first_seen:
                # "earliest" = lowest first-seen time, "latest" = highest. Ties are
                # irrelevant: every candidate is already in the same component.
                pick = min if want_peer == "earliest" else max
                peer = pick(e.first_seen, key=e.first_seen.get)  # type: ignore[arg-type]
            e.first_seen[member_id] = ts
            insort(e.times, ts)
            return peer
        if ts < prev:  # late arrival: keep the earliest time
            e.times.remove(prev)
            insort(e.times, ts)
            e.first_seen[member_id] = ts
        return None

    @staticmethod
    def _union(t: _TenantState, a: str, b: str) -> None:
        ca, cb = t.comp_of.get(a), t.comp_of.get(b)
        if ca is None and cb is None:
            cid = min(a, b)
            t.comp_members[cid] = {a, b}
            t.comp_of[a] = t.comp_of[b] = cid
        elif ca is None:
            t.comp_members[cb].add(a)  # type: ignore[index]
            t.comp_of[a] = cb  # type: ignore[assignment]
        elif cb is None:
            t.comp_members[ca].add(b)
            t.comp_of[b] = ca
        elif ca != cb:
            small, big = (ca, cb) if len(t.comp_members[ca]) <= len(t.comp_members[cb]) else (cb, ca)
            moved = t.comp_members.pop(small)
            t.comp_members[big] |= moved
            for m in moved:
                t.comp_of[m] = big

    def apply_member_event(self, tenant_id: str, member_id: str, event_type: str, ts: float) -> None:
        apply_profile_event(self._member(tenant_id, member_id), event_type, ts)

    def apply_member_profile(self, tenant_id: str, member_id: str, home_lat: float | None,
                             home_lon: float | None, joined_ts: float | None) -> None:
        set_profile(self._member(tenant_id, member_id), home_lat, home_lon, joined_ts)

    def apply_label(self, tenant_id: str, merchant_id: str, fraud_delta: int) -> None:
        m = self.tenant(tenant_id).merchants.setdefault(merchant_id, [0, 0])
        m[1] = max(0, m[1] + fraud_delta)

    def _member(self, tenant_id: str, member_id: str) -> MemberState:
        t = self.tenant(tenant_id)
        st = t.members.get(member_id)
        if st is None:
            st = t.members[member_id] = new_member_state()
        return st


# ---------------------------------------------------------------------------
# Redis backend
# ---------------------------------------------------------------------------


def make_redis(url: str) -> "redis.Redis":
    """Create a Redis client. "fakeredis://" gives an in-process fake for tests and demos."""
    if url.startswith("fakeredis://"):
        import fakeredis

        return fakeredis.FakeRedis(decode_responses=True)
    return redis.Redis.from_url(url, decode_responses=True, socket_timeout=2.0,
                                socket_connect_timeout=2.0, health_check_interval=30)


class RedisBackend(StateBackend):
    MAX_WRITE_RETRIES = 8

    def __init__(self, client: "redis.Redis") -> None:
        self.r = client

    @staticmethod
    def prefix(tenant_id: str) -> str:
        return f"tg:{tenant_id}:fs:"

    def read_snapshot(self, tenant_id: str, fi: FeatureInput) -> Snapshot:
        p = self.prefix(tenant_id)
        ts = fi.ts
        has_device = bool(fi.device_id)
        has_payee = uses_payee_graph(fi)
        has_merchant = bool(fi.merchant_id)

        pipe = self.r.pipeline(transaction=False)
        pipe.get(f"{p}m:{fi.member_id}")
        pipe.hget(f"{p}g:comp", fi.member_id)
        if has_device:
            dkey = f"{p}d:{fi.device_id}"
            pipe.zscore(dkey, fi.member_id)
            pipe.zcount(dkey, "-inf", ts)
        if has_payee:
            pkey = f"{p}p:{fi.payee}"
            pipe.zscore(pkey, fi.member_id)
            pipe.zcount(pkey, "-inf", ts)
            pipe.zcount(pkey, ts - PAYEE_BURST_WINDOW_S, ts)
            pipe.zrange(pkey, 0, 0, withscores=True)
        if has_merchant:
            pipe.hmget(f"{p}mer:{fi.merchant_id}", "n", "f")
        res = pipe.execute()

        raw = res[0]
        snap = Snapshot(member=orjson.loads(raw) if raw else new_member_state())
        comp = res[1]
        i = 2
        if has_device:
            seen = res[i]
            snap.dev_member_first_seen = seen if seen is not None and seen <= ts else None
            snap.dev_member_count = res[i + 1]
            i += 2
        if has_payee:
            seen = res[i]
            snap.payee_member_first_seen = seen if seen is not None and seen <= ts else None
            snap.payee_member_count = res[i + 1]
            snap.payee_new_members_7d = res[i + 2]
            first = res[i + 3]
            if first and first[0][1] <= ts:
                snap.payee_global_first_seen = first[0][1]
            i += 4
        if has_merchant:
            n, f = res[i]
            snap.merchant_txn_count = int(n or 0)
            snap.merchant_fraud_known = int(f or 0)
        if comp is not None:
            snap.component_size = self.r.scard(f"{p}g:m:{comp}") or 1
        return snap

    def apply_transaction(self, tenant_id: str, fi: FeatureInput, snap: Snapshot) -> None:
        p = self.prefix(tenant_id)
        mkey = f"{p}m:{fi.member_id}"
        dkey = f"{p}d:{fi.device_id}" if fi.device_id else None
        pkey = f"{p}p:{fi.payee}" if uses_payee_graph(fi) else None

        # Optimistic concurrency on the member's state: if another transaction
        # for the same member lands between our read and write, re-read and
        # re-apply instead of overwriting its update.
        with self.r.pipeline() as pipe:
            for _ in range(self.MAX_WRITE_RETRIES):
                try:
                    pipe.watch(mkey)
                    raw = pipe.get(mkey)
                    st = orjson.loads(raw) if raw else new_member_state()
                    update_member_state(st, fi)
                    pipe.multi()
                    pipe.set(mkey, orjson.dumps(st))
                    if dkey:
                        pipe.zadd(dkey, {fi.member_id: fi.ts}, lt=True)   # keep the earliest time
                    if pkey:
                        pipe.zadd(pkey, {fi.member_id: fi.ts}, lt=True)
                    if fi.merchant_id:
                        pipe.hincrby(f"{p}mer:{fi.merchant_id}", "n", 1)
                    pipe.execute()
                    break
                except WatchError:
                    continue
            else:
                raise RuntimeError(f"could not update feature state for member after "
                                   f"{self.MAX_WRITE_RETRIES} attempts")

        link_device, link_payee = link_plan(fi, snap)
        if link_device and dkey:
            peer = self._other_member(self.r.zrange(dkey, 0, 1), fi.member_id)
            if peer:
                self._union(tenant_id, fi.member_id, peer)
        if link_payee and pkey:
            peer = self._other_member(self.r.zrevrange(pkey, 0, 1), fi.member_id)
            if peer:
                self._union(tenant_id, fi.member_id, peer)

    @staticmethod
    def _other_member(candidates: list[str], member_id: str) -> str | None:
        for c in candidates:
            if c != member_id:
                return c
        return None

    def _union(self, tenant_id: str, a: str, b: str) -> None:
        p = self.prefix(tenant_id)
        hkey = f"{p}g:comp"

        def skey(cid: str) -> str:
            return f"{p}g:m:{cid}"

        with self.r.pipeline() as pipe:
            for _ in range(self.MAX_WRITE_RETRIES):
                try:
                    pipe.watch(hkey)
                    ca, cb = pipe.hmget(hkey, a, b)
                    if ca is not None and ca == cb:
                        pipe.unwatch()
                        return
                    if ca is None and cb is None:
                        cid = min(a, b)
                        pipe.multi()
                        pipe.hset(hkey, mapping={a: cid, b: cid})
                        pipe.sadd(skey(cid), a, b)
                    elif ca is None:
                        pipe.multi()
                        pipe.hset(hkey, a, cb)
                        pipe.sadd(skey(cb), a)
                    elif cb is None:
                        pipe.multi()
                        pipe.hset(hkey, b, ca)
                        pipe.sadd(skey(ca), b)
                    else:
                        small, big = (ca, cb) if pipe.scard(skey(ca)) <= pipe.scard(skey(cb)) else (cb, ca)
                        moved = pipe.smembers(skey(small))
                        pipe.multi()
                        if moved:
                            pipe.hset(hkey, mapping={m: big for m in moved})
                        pipe.sunionstore(skey(big), skey(big), skey(small))
                        pipe.delete(skey(small))
                    pipe.execute()
                    return
                except WatchError:
                    continue
        raise RuntimeError("could not update the link graph (too much contention)")

    def _mutate_member(self, tenant_id: str, member_id: str, fn: Any) -> None:
        mkey = f"{self.prefix(tenant_id)}m:{member_id}"
        with self.r.pipeline() as pipe:
            for _ in range(self.MAX_WRITE_RETRIES):
                try:
                    pipe.watch(mkey)
                    raw = pipe.get(mkey)
                    st = orjson.loads(raw) if raw else new_member_state()
                    fn(st)
                    pipe.multi()
                    pipe.set(mkey, orjson.dumps(st))
                    pipe.execute()
                    return
                except WatchError:
                    continue
        raise RuntimeError("could not update member state (too much contention)")

    def apply_member_event(self, tenant_id: str, member_id: str, event_type: str, ts: float) -> None:
        self._mutate_member(tenant_id, member_id, lambda st: apply_profile_event(st, event_type, ts))

    def apply_member_profile(self, tenant_id: str, member_id: str, home_lat: float | None,
                             home_lon: float | None, joined_ts: float | None) -> None:
        self._mutate_member(tenant_id, member_id,
                            lambda st: set_profile(st, home_lat, home_lon, joined_ts))

    def apply_label(self, tenant_id: str, merchant_id: str, fraud_delta: int) -> None:
        key = f"{self.prefix(tenant_id)}mer:{merchant_id}"
        if self.r.hincrby(key, "f", fraud_delta) < 0:
            self.r.hset(key, "f", 0)

    # -- maintenance --------------------------------------------------------

    def clear_tenant(self, tenant_id: str) -> int:
        """Delete all feature state for one tenant. Returns the number of keys removed."""
        removed = 0
        batch: list[str] = []
        for key in self.r.scan_iter(match=f"{self.prefix(tenant_id)}*", count=2000):
            batch.append(key)
            if len(batch) >= 2000:
                removed += self.r.unlink(*batch)
                batch.clear()
        if batch:
            removed += self.r.unlink(*batch)
        return removed

    def has_state(self, tenant_id: str) -> bool:
        return next(iter(self.r.scan_iter(match=f"{self.prefix(tenant_id)}*", count=100)), None) is not None


def export_to_redis(mem: InMemoryBackend, target: RedisBackend, tenant_id: str,
                    chunk: int = 2000) -> dict[str, int]:
    """Replace a tenant's online state with the result of an offline replay.

    Used after a historical backfill and by state rebuilds, so the online store
    starts from exactly the state the offline features were computed with.
    """
    t = mem.tenant(tenant_id)
    p = target.prefix(tenant_id)
    target.clear_tenant(tenant_id)
    pipe = target.r.pipeline(transaction=False)
    pending = 0

    def flush(force: bool = False) -> None:
        nonlocal pending
        if pending >= chunk or (force and pending):
            pipe.execute()
            pending = 0

    for member_id, st in t.members.items():
        pipe.set(f"{p}m:{member_id}", orjson.dumps(st))
        pending += 1
        flush()
    for prefix_char, entities in (("d", t.devices), ("p", t.payees)):
        for entity_id, e in entities.items():
            if e.first_seen:
                pipe.zadd(f"{p}{prefix_char}:{entity_id}", e.first_seen)
                pending += 1
                flush()
    for merchant_id, (n, f) in t.merchants.items():
        pipe.hset(f"{p}mer:{merchant_id}", mapping={"n": n, "f": f})
        pending += 1
        flush()
    if t.comp_of:
        items = list(t.comp_of.items())
        for i in range(0, len(items), chunk):
            pipe.hset(f"{p}g:comp", mapping=dict(items[i:i + chunk]))
            pending += 1
        for cid, members in t.comp_members.items():
            pipe.sadd(f"{p}g:m:{cid}", *members)
            pending += 1
            flush()
    flush(force=True)
    return {"members": len(t.members), "devices": len(t.devices), "payees": len(t.payees),
            "merchants": len(t.merchants), "linked_members": len(t.comp_of)}
