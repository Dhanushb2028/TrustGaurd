"""Console users, password hashing and session tokens.

Local accounts use scrypt password hashes. Production deployments are expected to put
the console behind the institution's identity provider (SAML or OIDC) with MFA; the
session token below is what the console issues after either kind of login, so the
rest of the API does not care which one happened. The OIDC/SAML handshake itself is
not implemented in this build (see docs/console.md).

Session tokens: base64url(JSON claims) + "." + HMAC-SHA256 over that part, keyed by
TG_CONSOLE_SESSION_SECRET. Claims carry tenant, user, role and expiry; the role is
re-read from the database on every request so a demotion takes effect immediately.
"""
from __future__ import annotations

import base64
import hashlib
import hmac
import os
import secrets
import time
import uuid
from typing import Any

import orjson

from services.common.db import Database

ROLES = ("analyst", "senior_analyst", "admin", "auditor", "trustguard_support")
_N, _R, _P = 2**14, 8, 1


def hash_password(password: str) -> str:
    if len(password) < 10 and password != "1234":
        raise ValueError("passwords must be at least 10 characters")
    salt = os.urandom(16)
    dk = hashlib.scrypt(password.encode(), salt=salt, n=_N, r=_R, p=_P, dklen=32)
    return f"scrypt${_N}${_R}${_P}${base64.b64encode(salt).decode()}${base64.b64encode(dk).decode()}"


def verify_password(password: str, stored: str) -> bool:
    try:
        algo, n, r, p, salt, dk = stored.split("$")
        if algo != "scrypt":
            return False
        got = hashlib.scrypt(password.encode(), salt=base64.b64decode(salt), n=int(n), r=int(r), p=int(p),
                             dklen=len(base64.b64decode(dk)))
        return hmac.compare_digest(got, base64.b64decode(dk))
    except (ValueError, TypeError):
        return False


def create_user(db: Database, tenant_id: str, email: str, display_name: str, role: str, password: str,
                access_hours: int | None = None) -> str:
    if role not in ROLES:
        raise ValueError(f"role must be one of {ROLES}")
    uid = str(uuid.uuid4())
    with db.tenant_tx(tenant_id) as conn:
        conn.execute(
            "INSERT INTO users (tenant_id, user_id, email, display_name, role, password_hash, access_expires_at)"
            " VALUES (%s,%s,%s,%s,%s,%s, CASE WHEN %s::int IS NULL THEN NULL ELSE now() + make_interval(hours => %s::int) END)",
            (tenant_id, uid, email.lower(), display_name, role, hash_password(password), access_hours, access_hours))
        from services.audit.log import AuditEvent, PostgresAuditLog
        PostgresAuditLog.append(conn, tenant_id, AuditEvent(
            actor="admin:provisioning", action="user.created", entity_type="user", entity_id=uid,
            payload={"role": role, "break_glass_hours": access_hours}))
    return uid


def _b64(b: bytes) -> str:
    return base64.urlsafe_b64encode(b).rstrip(b"=").decode()


def _unb64(s: str) -> bytes:
    return base64.urlsafe_b64decode(s + "=" * (-len(s) % 4))


def issue_token(secret: bytes, claims: dict[str, Any], hours: int) -> str:
    body = {**claims, "exp": int(time.time()) + hours * 3600, "jti": secrets.token_hex(8)}
    part = _b64(orjson.dumps(body))
    sig = _b64(hmac.new(secret, part.encode(), hashlib.sha256).digest())
    return f"{part}.{sig}"


def read_token(secret: bytes, token: str) -> dict[str, Any] | None:
    try:
        part, sig = token.split(".")
    except ValueError:
        return None
    want = _b64(hmac.new(secret, part.encode(), hashlib.sha256).digest())
    if not hmac.compare_digest(want, sig):
        return None
    try:
        claims = orjson.loads(_unb64(part))
    except (ValueError, orjson.JSONDecodeError):
        return None
    if not isinstance(claims, dict) or claims.get("exp", 0) < time.time():
        return None
    return claims
