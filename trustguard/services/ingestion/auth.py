"""Request authentication: HMAC signature check, replay window, tenant resolution.

See services/ingestion/signing.py for the signature format. Deployments that
require mutual TLS terminate it at the ingress in front of this service; the
signature check still runs behind it, so a stolen client certificate alone is
not enough to submit transactions for a tenant.
"""
from __future__ import annotations

import hmac
import time
from typing import Mapping

from services.ingestion.signing import HEADER_KEY_ID, HEADER_SIGNATURE, HEADER_TIMESTAMP, compute_signature
from services.tenants.directory import TenantDirectory, TenantRuntime


class AuthError(Exception):
    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code, self.message = code, message


class Authenticator:
    def __init__(self, directory: TenantDirectory, tolerance_seconds: int = 300):
        self._directory, self._tolerance = directory, tolerance_seconds

    def authenticate(self, headers: Mapping[str, str], method: str, path_qs: str, body: bytes) -> TenantRuntime:
        key_id = headers.get(HEADER_KEY_ID)
        timestamp = headers.get(HEADER_TIMESTAMP)
        signature = headers.get(HEADER_SIGNATURE)
        if not (key_id and timestamp and signature):
            raise AuthError("missing_credentials", "request must be signed (key id, timestamp, signature)")
        try:
            skew = abs(time.time() - int(timestamp))
        except ValueError:
            raise AuthError("bad_timestamp", "timestamp header must be Unix seconds") from None
        if skew > self._tolerance:
            # Bounds how long a captured request stays replayable.
            raise AuthError("stale_request", "timestamp is outside the allowed clock skew")
        resolved = self._directory.authenticate(key_id)
        if resolved is None:
            raise AuthError("invalid_credentials", "unknown, revoked or suspended credential")
        runtime, secret = resolved
        expected = compute_signature(secret, timestamp, method, path_qs, body)
        # Constant-time comparison: response timing must not reveal how many leading
        # characters of a forged signature were correct.
        if not hmac.compare_digest(expected, signature.strip().lower()):
            raise AuthError("invalid_signature", "signature does not match the request")
        return runtime
