"""HMAC request signing, shared by the gateway (verification) and by clients.

Every request carries three headers:

    X-TG-Key-Id      the credential's key id (tgk_...)
    X-TG-Timestamp   Unix time in seconds when the request was signed
    X-TG-Signature   hex HMAC-SHA256(secret, "{timestamp}.{METHOD}.{path?query}.{sha256(body)}")

Covering the method, the full path with query string, and a hash of the exact
body bytes means a captured request cannot be replayed against another
endpoint or with a modified payload, and the timestamp bounds how long it can
be replayed at all. Deployments that prefer mutual TLS terminate it at the
ingress (see docs/architecture.md); request signing still applies behind it.
"""

from __future__ import annotations

import hashlib
import hmac
import time

HEADER_KEY_ID = "X-TG-Key-Id"
HEADER_TIMESTAMP = "X-TG-Timestamp"
HEADER_SIGNATURE = "X-TG-Signature"


def compute_signature(secret: bytes | str, timestamp: str, method: str, path_qs: str, body: bytes) -> str:
    if isinstance(secret, str):
        secret = secret.encode()
    material = f"{timestamp}.{method.upper()}.{path_qs}.{hashlib.sha256(body).hexdigest()}"
    return hmac.new(secret, material.encode(), hashlib.sha256).hexdigest()


def sign_headers(key_id: str, secret: str, method: str, path_qs: str, body: bytes,
                 now: float | None = None) -> dict[str, str]:
    """Headers a client adds to a request. `path_qs` is the path plus '?query' if any."""
    ts = str(int(now if now is not None else time.time()))
    return {
        HEADER_KEY_ID: key_id,
        HEADER_TIMESTAMP: ts,
        HEADER_SIGNATURE: compute_signature(secret, ts, method, path_qs, body),
    }
