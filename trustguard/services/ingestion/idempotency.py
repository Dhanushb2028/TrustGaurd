"""Idempotency keys for the real-time endpoint.

Payment systems retry: a timeout between a core and TrustGuard must not make the
same purchase count twice in a member's velocity features. The first request with
a key claims it (SET NX), and its response is stored; a retry with the same key
and the same body gets that stored response back, byte for byte.

The transactions primary key is the durable backstop once a key has expired.
"""
from __future__ import annotations

import orjson
import redis

NEW, REPLAY, IN_PROGRESS, MISMATCH = "new", "replay", "in_progress", "mismatch"


class IdempotencyStore:
    def __init__(self, client: "redis.Redis", ttl_seconds: int = 86_400, pending_ttl_seconds: int = 30):
        self._r, self._ttl, self._pending_ttl = client, ttl_seconds, pending_ttl_seconds

    @staticmethod
    def _key(tenant_id: str, key: str) -> str:
        return f"tg:{tenant_id}:idem:{key}"

    def begin(self, tenant_id: str, key: str, request_hash: str) -> tuple[str, dict | None]:
        """Claim a key. Returns (NEW, None), (REPLAY, stored_response), (IN_PROGRESS, None) or (MISMATCH, None)."""
        k = self._key(tenant_id, key)
        pending = orjson.dumps({"h": request_hash, "r": None}).decode()
        if self._r.set(k, pending, nx=True, ex=self._pending_ttl):
            return NEW, None
        raw = self._r.get(k)
        if raw is None:  # expired between the two calls: treat as a fresh request
            return (NEW, None) if self._r.set(k, pending, nx=True, ex=self._pending_ttl) else (IN_PROGRESS, None)
        stored = orjson.loads(raw)
        if stored["h"] != request_hash:
            return MISMATCH, None  # same key, different payload: a client bug we must not paper over
        return (REPLAY, stored["r"]) if stored["r"] is not None else (IN_PROGRESS, None)

    def complete(self, tenant_id: str, key: str, request_hash: str, response: dict) -> None:
        self._r.set(self._key(tenant_id, key), orjson.dumps({"h": request_hash, "r": response}).decode(), ex=self._ttl)

    def abandon(self, tenant_id: str, key: str) -> None:
        """The request failed before producing a response; let a retry start clean."""
        self._r.delete(self._key(tenant_id, key))
