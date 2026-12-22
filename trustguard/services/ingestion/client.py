"""Minimal signed HTTP client for the Ingestion Gateway.

This is what an institution's integration (or a core banking adapter running in
its own process) uses to call TrustGuard. The demo replay tool and the tests use
it too, so the signing scheme is exercised from the client side as well.
"""
from __future__ import annotations

from typing import Any

import httpx
import orjson

from services.ingestion.signing import sign_headers


class TrustGuardClient:
    def __init__(self, base_url: str, key_id: str, secret: str, http: Any | None = None, timeout: float = 10.0):
        self._key_id, self._secret = key_id, secret
        self._http = http or httpx.Client(base_url=base_url, timeout=timeout)

    def _send(self, method: str, path_qs: str, body: bytes = b"", headers: dict[str, str] | None = None) -> httpx.Response:
        h = sign_headers(self._key_id, self._secret, method, path_qs, body)
        h.update(headers or {})
        return self._http.request(method, path_qs, content=body, headers=h)

    def post_transaction(self, record: dict[str, Any], idempotency_key: str | None = None) -> httpx.Response:
        headers = {"Content-Type": "application/json"}
        if idempotency_key:
            headers["Idempotency-Key"] = idempotency_key
        return self._send("POST", "/v1/transactions", orjson.dumps(record, default=str), headers)

    def post_member_event(self, event: dict[str, Any]) -> httpx.Response:
        return self._send("POST", "/v1/member-events", orjson.dumps(event, default=str), {"Content-Type": "application/json"})

    def post_batch(self, data: bytes, fmt: str = "csv", mode: str = "historical") -> httpx.Response:
        content_type = "text/csv" if fmt == "csv" else "application/x-ndjson"
        return self._send("POST", f"/v1/transactions/batch?format={fmt}&mode={mode}", data, {"Content-Type": content_type})

    def post_outreach_reply(self, outreach_id: str, text: str) -> httpx.Response:
        return self._post("/v1/outreach/replies", {"outreach_id": outreach_id, "text": text})

    def post_labels(self, labels: list[dict[str, Any]]) -> httpx.Response:
        return self._post("/v1/labels", {"labels": labels})

    def _post(self, path: str, body: dict[str, Any]) -> httpx.Response:
        return self._send("POST", path, orjson.dumps(body, default=str), {"Content-Type": "application/json"})

    def get_transaction(self, transaction_id: str) -> httpx.Response:
        return self._send("GET", f"/v1/transactions/{transaction_id}")
