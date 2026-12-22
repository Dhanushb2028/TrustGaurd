"""Ingestion Gateway (build prompt section 3.1).

  POST /v1/transactions           one transaction, processed synchronously
  POST /v1/transactions/batch     CSV or JSON Lines upload (historical data or a file feed)
  POST /v1/member-events          profile changes, password resets, account openings
  POST /v1/outreach/replies       member YES/NO replies (what an SMS provider webhook calls)
  POST /v1/labels                 later labels: chargebacks, disputes, confirmed fraud reports
  GET  /v1/transactions/{id}      the stored canonical record, its features and its decision
  GET  /healthz, /readyz, /metrics

Every /v1 request must carry a valid HMAC signature. Order of checks: body size,
signature and replay window, per-tenant rate limit, JSON shape, idempotency key,
schema validation. Nothing is written before all of them pass.

Run:  uvicorn --factory services.ingestion.app:create_app --host 0.0.0.0 --port 8000
"""
from __future__ import annotations

import hashlib
import io
import logging
from contextlib import asynccontextmanager
from dataclasses import dataclass
from typing import Any

import orjson
from fastapi import Depends, FastAPI, Header, Query, Request
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import JSONResponse, Response
from prometheus_client import CONTENT_TYPE_LATEST, Counter, Histogram, generate_latest
from pydantic import ValidationError

from services.common.config import Settings, get_settings
from services.common.db import Database
from services.common.kms import LocalKms
from services.common.schema import MemberEvent, TransactionIn
from services.features.backends import RedisBackend, make_redis
from services.ingestion import idempotency as idem
from services.ingestion.adapters import ADAPTERS
from services.ingestion.auth import AuthError, Authenticator
from services.ingestion.normalize import TenantMismatch
from services.ingestion.pipeline import IngestionPipeline, validation_errors
from services.ingestion.rate_limit import RateLimiter
from services.orchestrator.actions import ActionError, ActionService
from services.orchestrator.service import DecisionService
from services.rule_engine.registry import RuleRegistry, RuleSetCache
from services.models.registry import make_router
from services.tenants.directory import TenantDirectory, TenantRuntime

log = logging.getLogger("trustguard.ingestion")

REQUESTS = Counter("tg_ingest_requests_total", "Ingestion requests by endpoint and outcome", ["endpoint", "outcome"])
STAGE_SECONDS = Histogram(
    "tg_ingest_stage_seconds", "Pipeline stage latency", ["stage"],
    buckets=(0.0005, 0.001, 0.002, 0.005, 0.01, 0.02, 0.05, 0.1, 0.25, 0.5, 1.0),
)


class ApiError(Exception):
    def __init__(self, status: int, code: str, message: str, details: Any = None, headers: dict | None = None):
        self.status, self.code, self.message, self.details, self.headers = status, code, message, details, headers


@dataclass
class Authed:
    rt: TenantRuntime
    body: bytes


def create_app(settings: Settings | None = None) -> FastAPI:
    settings = settings or get_settings()

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        db = Database(settings.database_url, settings.db_pool_min, settings.db_pool_max)
        db.open()
        redis_client = make_redis(settings.redis_url)
        # Short TTL: an admin's autonomy change in the console reaches scoring within seconds.
        directory = TenantDirectory(db, LocalKms.from_b64(settings.kms_master_key_b64), ttl_seconds=10.0)
        app.state.db = db
        app.state.redis = redis_client
        app.state.directory = directory
        app.state.authenticator = Authenticator(directory, settings.hmac_tolerance_seconds)
        app.state.limiter = RateLimiter(redis_client)
        app.state.idempotency = idem.IdempotencyStore(redis_client, settings.idempotency_ttl_seconds)
        backend = RedisBackend(redis_client)
        decisions = DecisionService(RuleSetCache(RuleRegistry(db)),
                                    make_router(settings, db),
                                    float(settings.small_lm_timeout_ms))
        app.state.pipeline = IngestionPipeline(db, backend, decisions)
        app.state.actions = ActionService(db, backend)
        yield
        db.close()

    app = FastAPI(
        title="TrustGuard AI Ingestion Gateway", version="0.1.0", lifespan=lifespan,
        description="Real-time and batch transaction ingestion. All /v1 endpoints require HMAC-signed requests.",
    )

    @app.exception_handler(ApiError)
    async def _api_error(_: Request, exc: ApiError) -> JSONResponse:
        return JSONResponse(
            status_code=exc.status, headers=exc.headers,
            content={"error": {"code": exc.code, "message": exc.message, "details": exc.details}},
        )

    def authed(max_bytes: int):
        async def dep(request: Request) -> Authed:
            declared = request.headers.get("content-length")
            if declared and declared.isdigit() and int(declared) > max_bytes:
                raise ApiError(413, "payload_too_large", f"body exceeds {max_bytes} bytes")
            body = await request.body()
            if len(body) > max_bytes:
                raise ApiError(413, "payload_too_large", f"body exceeds {max_bytes} bytes")
            path_qs = request.url.path + (f"?{request.url.query}" if request.url.query else "")
            st = request.app.state
            try:
                # Authentication can touch Postgres on a cache miss, so keep it off the event loop.
                rt = await run_in_threadpool(st.authenticator.authenticate, request.headers, request.method, path_qs, body)
            except AuthError as exc:
                REQUESTS.labels(request.url.path, exc.code).inc()
                raise ApiError(401, exc.code, exc.message) from None
            if not await run_in_threadpool(st.limiter.allow, rt.tenant_id, rt.tenant.settings.rate_limit_per_sec):
                REQUESTS.labels(request.url.path, "rate_limited").inc()
                raise ApiError(429, "rate_limited", "per-tenant request rate exceeded", headers={"Retry-After": "1"})
            return Authed(rt, body)
        return dep

    def parse_json_object(body: bytes) -> dict:
        try:
            obj = orjson.loads(body)
        except orjson.JSONDecodeError:
            raise ApiError(400, "invalid_json", "request body is not valid JSON") from None
        if not isinstance(obj, dict):
            raise ApiError(400, "invalid_json", "request body must be a JSON object")
        return obj

    # ------------------------------------------------------------------ endpoints
    shared_schemas: dict[str, Any] = {}

    def body_schema(model: type) -> dict:
        # Bodies are read raw (the signature covers the exact bytes), so the schema is attached by hand.
        schema = model.model_json_schema(ref_template="#/components/schemas/{model}")
        shared_schemas.update(schema.pop("$defs", {}))
        shared_schemas[model.__name__] = schema
        return {"requestBody": {"required": True, "content": {"application/json": {
            "schema": {"$ref": f"#/components/schemas/{model.__name__}"}}}}}

    @app.post("/v1/transactions", summary="Submit one transaction for synchronous processing",
              openapi_extra=body_schema(TransactionIn))
    def post_transaction(
        request: Request,
        a: Authed = Depends(authed(settings.max_realtime_body_bytes)),
        idempotency_key: str | None = Header(default=None, alias="Idempotency-Key", max_length=128),
    ):
        st = request.app.state
        record = parse_json_object(a.body)
        # Without an explicit key, the transaction id is the natural idempotency key.
        key = idempotency_key or (record.get("transaction_id") if isinstance(record.get("transaction_id"), str) else None)
        request_hash = hashlib.sha256(a.body).hexdigest()
        if key:
            state, stored = st.idempotency.begin(a.rt.tenant_id, key, request_hash)
            if state == idem.REPLAY:
                REQUESTS.labels("/v1/transactions", "idempotent_replay").inc()
                return JSONResponse(stored, headers={"Idempotent-Replay": "true"})
            if state == idem.IN_PROGRESS:
                raise ApiError(409, "request_in_progress", "a request with this idempotency key is still being processed")
            if state == idem.MISMATCH:
                raise ApiError(422, "idempotency_key_reused", "this idempotency key was already used with a different payload")
        try:
            result = st.pipeline.process(a.rt, ADAPTERS["rest"].to_canonical(record), source="rest")
        except ValidationError as exc:
            if key:
                st.idempotency.abandon(a.rt.tenant_id, key)
            REQUESTS.labels("/v1/transactions", "invalid").inc()
            raise ApiError(422, "validation_failed", "transaction failed schema validation", validation_errors(exc)) from None
        except TenantMismatch as exc:
            if key:
                st.idempotency.abandon(a.rt.tenant_id, key)
            raise ApiError(403, "tenant_mismatch", str(exc)) from None
        except Exception:
            if key:
                st.idempotency.abandon(a.rt.tenant_id, key)
            raise
        if result["latency_ms"]:
            for stage, ms in result["latency_ms"].items():
                STAGE_SECONDS.labels(stage).observe(ms / 1000)
        if key:
            st.idempotency.complete(a.rt.tenant_id, key, request_hash, result)
        REQUESTS.labels("/v1/transactions", result["status"]).inc()
        return result

    @app.post("/v1/transactions/batch", summary="Upload a CSV or JSON Lines file of transactions")
    def post_batch(
        request: Request,
        a: Authed = Depends(authed(settings.max_batch_body_bytes)),
        fmt: str = Query(default="csv", alias="format", pattern="^(csv|jsonl)$"),
        mode: str = Query(default="historical", pattern="^(historical|feed)$"),
    ):
        adapter = ADAPTERS[fmt]
        result = request.app.state.pipeline.ingest_batch(
            a.rt, adapter.iter_records(io.BytesIO(a.body)), adapter, mode=mode,
            content_sha256=hashlib.sha256(a.body).hexdigest(),
        )
        REQUESTS.labels("/v1/transactions/batch", "completed").inc()
        return result

    @app.post("/v1/member-events", summary="Submit a non-monetary member event", openapi_extra=body_schema(MemberEvent))
    def post_member_event(request: Request, a: Authed = Depends(authed(settings.max_realtime_body_bytes))):
        try:
            event = MemberEvent.model_validate(parse_json_object(a.body))
            result = request.app.state.pipeline.process_member_event(a.rt, event, source="rest")
        except ValidationError as exc:
            raise ApiError(422, "validation_failed", "member event failed schema validation", validation_errors(exc)) from None
        except TenantMismatch as exc:
            raise ApiError(403, "tenant_mismatch", str(exc)) from None
        REQUESTS.labels("/v1/member-events", result["status"]).inc()
        return result

    @app.post("/v1/outreach/replies", summary="A member's reply to a 'Was this you?' message")
    def post_outreach_reply(request: Request, a: Authed = Depends(authed(8 * 1024))):
        body = parse_json_object(a.body)
        oid, text = body.get("outreach_id"), body.get("text")
        if not isinstance(oid, str) or not isinstance(text, str) or len(text) > 400:
            raise ApiError(422, "validation_failed", "need outreach_id and text (at most 400 characters)")
        try:
            return request.app.state.actions.member_reply(a.rt.tenant_id, oid, text)
        except ActionError as exc:
            raise ApiError(404, "not_found", str(exc)) from None
        except ValueError:
            raise ApiError(404, "not_found", "unknown message") from None

    @app.post("/v1/labels", summary="Report outcomes that arrive later (chargebacks, disputes, fraud reports)")
    def post_labels(request: Request, a: Authed = Depends(authed(2 * 1024 * 1024))):
        body = parse_json_object(a.body)
        items = body.get("labels")
        if not isinstance(items, list) or not 1 <= len(items) <= 5000:
            raise ApiError(422, "validation_failed", "labels must be a list of 1 to 5000 items")
        ok, missing, errors = 0, 0, []
        db = request.app.state.db
        with db.tenant_tx(a.rt.tenant_id) as conn:
            for i, it in enumerate(items):
                if not isinstance(it, dict) or it.get("label") not in ("fraud", "legit") or \
                        it.get("source") not in ("chargeback", "analyst", "member_confirmation", "auto") or \
                        not isinstance(it.get("transaction_id"), str):
                    errors.append({"index": i, "message": "need transaction_id, label (fraud|legit), source"})
                    continue
                r = conn.execute(
                    "UPDATE transactions SET label = %s, label_source = %s, label_ts = coalesce(%s::timestamptz, now()) "
                    "WHERE tenant_id = %s AND transaction_id = %s RETURNING merchant_id",
                    (it["label"], it["source"], it.get("labeled_at"), a.rt.tenant_id, it["transaction_id"])).fetchone()
                if r is None:
                    missing += 1
                    continue
                ok += 1
                if it["label"] == "fraud" and r["merchant_id"]:
                    try:
                        request.app.state.actions.backend.apply_label(a.rt.tenant_id, r["merchant_id"], 1)
                    except Exception:  # noqa: BLE001
                        pass
            from services.audit.log import AuditEvent, PostgresAuditLog
            PostgresAuditLog.append(conn, a.rt.tenant_id, AuditEvent(
                actor="service:ingestion", action="labels.ingested", entity_type="tenant", entity_id=a.rt.tenant_id,
                payload={"applied": ok, "unknown_transactions": missing, "invalid": len(errors)}))
        return {"applied": ok, "unknown_transactions": missing, "errors": errors[:50]}

    @app.get("/v1/transactions/{transaction_id}", summary="Fetch a stored transaction and its features")
    def get_transaction(transaction_id: str, request: Request, a: Authed = Depends(authed(0))):
        row = request.app.state.pipeline.get_transaction(a.rt, transaction_id)
        if row is None:
            # Another tenant's transaction is indistinguishable from one that does not exist.
            raise ApiError(404, "not_found", "no such transaction")
        return row

    @app.get("/healthz", include_in_schema=False)
    def healthz():
        return {"status": "ok"}

    @app.get("/readyz", include_in_schema=False)
    def readyz(request: Request):
        try:
            ok = request.app.state.db.ping() and bool(request.app.state.redis.ping())
        except Exception:  # noqa: BLE001
            ok = False
        return JSONResponse({"status": "ready" if ok else "not_ready"}, status_code=200 if ok else 503)

    @app.get("/metrics", include_in_schema=False)
    def metrics():
        return Response(generate_latest(), media_type=CONTENT_TYPE_LATEST)

    default_openapi = app.openapi

    def openapi_with_models() -> dict:
        spec = default_openapi()
        spec.setdefault("components", {}).setdefault("schemas", {}).update(shared_schemas)
        return spec

    app.openapi = openapi_with_models  # type: ignore[method-assign]
    return app

