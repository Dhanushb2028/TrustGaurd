"""The full transaction path through the HTTP API, against real Postgres and Redis."""
from __future__ import annotations

import csv
import io
import json
import time
from datetime import datetime, timedelta, timezone

import psycopg
import pytest
from fastapi.testclient import TestClient

from services.audit.log import PostgresAuditLog
from services.features.backends import RedisBackend
from services.features.offline import OfflineFeatureStore, rebuild_online_state
from services.ingestion.app import create_app
from services.ingestion.client import TrustGuardClient
from services.ingestion.signing import sign_headers
from tests.conftest import txn

pytestmark = [pytest.mark.postgres, pytest.mark.redis]

PAN = "4111111111111111"


@pytest.fixture(scope="module")
def http(pg, redis_client):
    with TestClient(create_app(pg)) as client:
        yield client


@pytest.fixture
def api(http, make_tenant):
    def _api(**settings_kw):
        tenant, key_id, secret = make_tenant(**settings_kw)
        return tenant, TrustGuardClient("", key_id, secret, http=http)
    return _api


def at(minutes_ago: float) -> str:
    return (datetime.now(timezone.utc) - timedelta(minutes=minutes_ago)).isoformat()


def test_transaction_is_accepted_enriched_and_audited(api):
    tenant, client = api()
    r = client.post_transaction(txn())
    body = r.json()
    assert r.status_code == 200 and body["status"] == "accepted"
    # No rule has been approved for a new institution, so nothing can fire: a real
    # decision (approve, score 0), never an invented flag.
    assert body["decision"]["action"] == "approve" and body["decision"]["score"] == 0
    assert body["decision"]["fired_rules"] == [] and body["autonomy_level"] == 0
    assert body["features"]["is_new_device"] is True and body["features"]["txn_count_24h"] == 0
    assert body["audit_seq"] == 3 and body["latency_ms"]["total"] < 50          # acceptance budget without the small LM
    second = client.post_transaction(txn(timestamp=at(1))).json()
    assert second["features"]["txn_count_24h"] == 1 and second["features"]["is_new_device"] is False


@pytest.mark.parametrize("tamper,code", [
    (lambda h: {k: v for k, v in h.items() if k != "X-TG-Signature"}, "missing_credentials"),
    (lambda h: {**h, "X-TG-Signature": "0" * 64}, "invalid_signature"),
    (lambda h: {**h, "X-TG-Key-Id": "tgk_" + "0" * 24}, "invalid_credentials"),
])
def test_unsigned_or_forged_requests_are_rejected(http, make_tenant, tamper, code):
    _, key_id, secret = make_tenant()
    body = json.dumps(txn()).encode()
    r = http.post("/v1/transactions", content=body, headers=tamper(sign_headers(key_id, secret, "POST", "/v1/transactions", body)))
    assert r.status_code == 401 and r.json()["error"]["code"] == code


def test_replayed_old_request_and_modified_body_are_rejected(http, make_tenant):
    _, key_id, secret = make_tenant()
    body = json.dumps(txn()).encode()
    stale = sign_headers(key_id, secret, "POST", "/v1/transactions", body, now=time.time() - 3600)
    assert http.post("/v1/transactions", content=body, headers=stale).json()["error"]["code"] == "stale_request"
    fresh = sign_headers(key_id, secret, "POST", "/v1/transactions", body)
    tampered = body.replace(b"42.50", b"99999.00")
    assert http.post("/v1/transactions", content=tampered, headers=fresh).json()["error"]["code"] == "invalid_signature"


def test_schema_errors_return_422_without_echoing_values(api):
    _, client = api()
    r = client.post_transaction(txn(amount="-10", member_id=PAN, timestamp="2026-10-01T10:00:00"))
    fields = {d["field"] for d in r.json()["error"]["details"]}
    assert r.status_code == 422 and {"amount", "member_id", "timestamp"} <= fields and PAN not in r.text


def test_idempotent_retry_returns_the_original_response_and_counts_once(api):
    _, client = api()
    record = txn()
    first = client.post_transaction(record, idempotency_key="k-1")
    retry = client.post_transaction(record, idempotency_key="k-1")
    assert retry.json() == first.json() and retry.headers["Idempotent-Replay"] == "true"
    reused = client.post_transaction(txn(), idempotency_key="k-1")
    assert reused.status_code == 422 and reused.json()["error"]["code"] == "idempotency_key_reused"
    # Same transaction under a new key: the primary key catches it, and velocity is not double counted.
    assert client.post_transaction(record, idempotency_key="k-2").json()["status"] == "duplicate"
    assert client.post_transaction(txn(timestamp=at(1))).json()["features"]["txn_count_24h"] == 1


def test_raw_card_and_account_numbers_never_reach_storage(pg, redis_client, api):
    tenant, client = api()
    record = txn(card_id="4111 1111 1111 1111", account_id="0004410003170", payee_account_hash="9988776655",
                 merchant_name=f"ACME {PAN} STORE", user_agent=f"app/1.0 card={PAN}")
    body = client.post_transaction(record).json()
    assert {"raw_pan_received_and_tokenized", "pan_masked_in_merchant_name", "pan_masked_in_user_agent"} <= set(body["sanitization"])
    with psycopg.connect(pg.database_admin_url) as conn:
        stored = conn.execute("SELECT row_to_json(t)::text FROM transactions t WHERE tenant_id = %s", (tenant.tenant_id,)).fetchone()[0]
        audit = " ".join(r[0] for r in conn.execute("SELECT payload FROM audit_log WHERE tenant_id = %s", (tenant.tenant_id,)))
    state = " ".join(str(redis_client.dump(k)) for k in redis_client.scan_iter(f"tg:{tenant.tenant_id}:*"))
    for raw in (PAN, "4111 1111 1111 1111", "0004410003170", "9988776655"):
        assert raw not in stored and raw not in audit and raw not in state
    row = json.loads(stored)
    assert row["card_id"].startswith("card_") and row["account_id"].startswith("acct_") and row["payee_account_hash"].startswith("payee_")
    assert "[PAN REDACTED]" in row["merchant_name"]


def test_tenants_cannot_read_each_others_transactions_or_claim_them(api):
    (tenant_a, a), (tenant_b, b) = api(), api()
    record = txn()
    assert a.post_transaction(record).status_code == 200
    assert a.get_transaction(record["transaction_id"]).json()["member_id"] == "M0001"
    assert b.get_transaction(record["transaction_id"]).status_code == 404
    r = b.post_transaction(txn(tenant_id=str(tenant_a.tenant_id)))
    assert r.status_code == 403 and r.json()["error"]["code"] == "tenant_mismatch"
    # The same card at two institutions yields unrelated tokens.
    assert b.post_transaction(record).status_code == 200
    assert a.get_transaction(record["transaction_id"]).json()["card_id"] != b.get_transaction(record["transaction_id"]).json()["card_id"]


def test_rate_limit_is_per_tenant(api):
    _, limited = api(rate_limit_per_sec=3)
    _, other = api()
    codes = [limited.post_transaction(txn()).status_code for _ in range(12)]
    assert 429 in codes and codes.count(200) >= 3
    assert other.post_transaction(txn()).status_code == 200


def test_member_events_feed_account_takeover_features(api):
    _, client = api()
    for event_type in ("password_reset", "email_changed"):
        e = {"event_id": f"E-{event_type}", "member_id": "M0001", "timestamp": at(30), "event_type": event_type}
        assert client.post_member_event(e).json()["status"] == "accepted"
        assert client.post_member_event(e).json()["status"] == "duplicate"
    f = client.post_transaction(txn(transaction_type="wire", channel="online", amount="4800.00", payee_account_hash="NEW-PAYEE",
                                    merchant_id=None, mcc=None, card_id=None, device_id="DEV-NEW")).json()["features"]
    assert f["password_reset_72h"] and f["email_changed_72h"] and f["profile_changed_72h"] and f["is_new_payee"] and f["is_new_device"]


def test_batch_upload_csv_and_jsonl_report_row_level_errors(api, pg):
    tenant, client = api()
    rows = [txn(transaction_id=f"B{i}", timestamp=at(600 - i), label="legit", label_source="auto") for i in range(5)]
    rows.append(txn(transaction_id="BAD", amount="not-a-number"))
    buf = io.StringIO()
    w = csv.DictWriter(buf, fieldnames=list(rows[0]))
    w.writeheader()
    w.writerows(rows)
    r = client.post_batch(buf.getvalue().encode(), fmt="csv").json()
    assert (r["received"], r["accepted"], r["rejected"], r["duplicates"]) == (6, 5, 1, 0)
    assert r["errors"][0]["row"] == 6 and r["errors"][0]["errors"][0]["field"] == "amount"
    again = client.post_batch(buf.getvalue().encode(), fmt="csv").json()
    assert (again["accepted"], again["duplicates"]) == (0, 5)
    lines = "\n".join(json.dumps(txn(transaction_id=f"J{i}", timestamp=at(300 - i))) for i in range(4)) + "\n{broken\n"
    feed = client.post_batch(lines.encode(), fmt="jsonl", mode="feed").json()
    assert (feed["accepted"], feed["rejected"]) == (4, 1)
    # Feed mode runs each row through the real-time pipeline, so features exist; historical mode stores only.
    assert client.get_transaction("J3").json()["features"]["txn_count_24h"] == 3
    assert client.get_transaction("B1").json()["features"] is None
    assert client.get_transaction("B1").json()["card_id"].startswith("card_")


def test_online_features_equal_offline_replay_and_audit_chain_verifies(api, db, redis_client, tmp_path):
    """Training/serving parity: features served live must equal features rebuilt from the system of record."""
    tenant, client = api()
    tid = str(tenant.tenant_id)
    live = {}
    for i in range(40):
        fields = dict(transaction_id=f"P{i:03d}", member_id=f"M{i % 3}", timestamp=at(400 - i * 7),
                      amount=f"{10 + i * 3}.25", device_id=f"DEV-{i % 4}", merchant_id=f"MER{i % 5}")
        if i % 4 == 0:
            fields.update(transaction_type="p2p", channel="mobile_app", payee_account_hash=f"PAY{i % 2}", mcc=None, merchant_id=None)
        rec = txn(**fields)
        if i == 20:
            client.post_member_event({"event_id": "E1", "member_id": "M1", "timestamp": at(400 - i * 7 + 1), "event_type": "phone_changed"})
        live[rec["transaction_id"]] = client.post_transaction(rec).json()["features"]

    offline = OfflineFeatureStore(tmp_path)
    result = rebuild_online_state(db, RedisBackend(redis_client), tid, tenant_tz(tenant), offline)
    rebuilt = offline.read(tid).set_index("transaction_id")
    assert result["transactions"] == 40 and len(rebuilt) == 40
    for txn_id, features in live.items():
        for name, value in features.items():
            other = rebuilt.loc[txn_id, name]
            other = None if other is None or other != other else other
            if isinstance(value, float) and other is not None:
                assert abs(value - float(other)) < 1e-6, (txn_id, name, value, other)
            else:
                assert (value == other) or (value is None and other is None), (txn_id, name, value, other)
    # The rebuilt online state serves the next live transaction consistently.
    nxt = client.post_transaction(txn(transaction_id="P999", member_id="M0", timestamp=at(1))).json()["features"]
    assert nxt["txn_count_24h"] == 14
    with db.tenant_tx(tid) as conn:
        v = PostgresAuditLog.verify(conn, tid)
    assert v.ok and v.entries_checked == 2 + 40 + 1 + 1


def tenant_tz(tenant):
    from zoneinfo import ZoneInfo
    return ZoneInfo(tenant.timezone)
