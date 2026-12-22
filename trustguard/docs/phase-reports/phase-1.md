# Phase 1 report: Foundations

Scope (build prompt section 15, step 1): schema, synthetic data generator, ingestion API, feature store, audit log, tenant model.

Everything below was run in the build environment against PostgreSQL 16.15 and Redis 7.0.15 on Python 3.13. Numbers are measurements from those runs unless marked as estimates.

## 1. What was built

| Area | Delivered | Where |
|---|---|---|
| Canonical schema | Transaction and member-event models with strict validation (UTC offsets required, enum aliases such as "Zelle/P2P", geo pairs, label consistency, unknown fields rejected). Extensions: `direction`, `label_timestamp` | `services/common/schema.py` |
| Privacy at the boundary | Tenant-keyed HMAC tokens for card, account and payee identifiers; Luhn-based PAN masking in free text; card numbers refused in identifiers stored as-is; errors never echo input | `services/common/tokenization.py`, `services/ingestion/normalize.py` |
| Key management | `Kms` interface, local envelope encryption, per-tenant data keys, HKDF subkeys | `services/common/kms.py` |
| Tenant model | Tenants, plan tiers (Starter, Growth, Pro) with autonomy caps enforced in code and by a CHECK constraint, 60-day trial at Level 0, API credentials encrypted at rest, admin-only audited autonomy changes | `services/tenants/` |
| Tenant isolation | Postgres row-level security on every tenant table, separate control-plane and data-plane roles, fail-closed when no tenant context is set | `infra/postgres/migrations/0001_foundations.sql`, `services/common/db.py` |
| Audit log | Append-only, hash-chained per tenant, chain built by a database trigger, UPDATE/DELETE/TRUNCATE rejected, independent Python verifier, external checkpoints, CLI | `services/audit/` |
| Ingestion Gateway | `POST /v1/transactions`, `POST /v1/transactions/batch` (CSV, JSON Lines; historical and feed modes), `POST /v1/member-events`, `GET /v1/transactions/{id}`, health, readiness, Prometheus metrics. HMAC request signing with replay window, per-tenant rate limit, idempotency keys, body size limits | `services/ingestion/` |
| Source adapters | `TransactionSourceAdapter` interface with `RestWebhookAdapter`, `CsvBatchAdapter`, `JsonLinesBatchAdapter`, `SimulatedCoreBankingAdapter` (a different wire format with raw PANs, to exercise mapping and tokenization) | `services/ingestion/adapters/` |
| Feature store | 62 cataloged features across velocity, amount, geo, device, merchant, time, payee, account, channel, deposit and graph families. Online state in Redis, offline Parquet, one code path for both, rebuild from Postgres | `services/features/` |
| Synthetic data | 5 personas, Delaware-centered geography, legitimate travel, recurring bills, P2P, checks, device replacement; 10 labeled fraud typologies; delayed and incomplete institution labels separate from ground truth; two fictional demo tenants | `data/synthetic/` |
| Replay tool | Streams the live slice through the simulated core adapter into the signed API at configurable speed, with member events interleaved in time order | `data/synthetic/replay.py` |
| Operations | Makefile, Dockerfile, docker-compose, migration runner, demo init script, local services script, OpenAPI export | repo root, `infra/`, `scripts/` |

## 2. How to run it

```
make init
docker compose up --build        # or, without Docker: eval "$(scripts/local_services.sh start)" && make demo && make api &
make replay TENANT=first-state-ccu LIMIT=2000
make audit-verify
make test
```

## 3. Test results

`make test`: **77 passed, 0 failed, 0 skipped.** Line coverage 89% overall (`make cov`).

| Suite | What it proves |
|---|---|
| Schema and privacy (unit, property-based) | Invalid records are rejected; every Luhn-valid 13 to 19 digit number is detected and masked, including with separators and at sentence ends; tokens are deterministic, tenant-scoped and domain-separated; a wrapped key will not open under another tenant |
| Audit chain (unit) | An edited entry, an edit with a recomputed hash, a deleted entry, reordered entries and a truncated tail are each detected, the last one by head or by external checkpoint |
| Features (unit) | Velocity windows, amount z-score, impossible travel, device sharing, mule payee signal, 72-hour profile-change window, duplicate check deposit; **point-in-time correctness** (features of a history prefix are identical whether or not later transactions exist) and a fraud label affects merchant risk only after it became known |
| Adapters and signing (unit) | CSV column mapping, bad JSON Lines reported per row, simulated-core round trip, signature covers method, path, body and timestamp |
| Synthetic data (unit) | Fraud rate inside 0.1% to 0.3%, all 10 typologies and 5 personas present, deterministic per seed, exports hold only what an institution would know, rows validate through the simulated core adapter |
| Database (integration) | **Tenant isolation**: a tenant sees only its own rows with no WHERE clause, cannot write another tenant's rows or forge its audit entries, cannot read credentials; context does not leak across pooled connections. Audit log is append-only for both roles. The database chain equals the Python verifier, and tampering by an owner who disables the guard trigger is detected at the exact sequence number. Autonomy above the plan cap is refused in the service and by the database. Untokenized identifiers are refused by the database |
| API (integration) | Signed request accepted and enriched; missing, forged, stale and body-tampered requests rejected; 422 without echoing values; idempotent retry returns the original response and counts once; **raw card and account numbers appear nowhere in Postgres, the audit log or Redis**; cross-tenant read returns 404; per-tenant rate limit; member events drive account-takeover features; batch CSV and JSON Lines with row-level errors; **online features equal features rebuilt offline from Postgres** for every feature of every transaction; audit chain verifies after API traffic |

A property-based test found one real defect during the build: a card number followed directly by a period was not masked. Fixed in `mask_pans`.

## 4. Measurements

| Measurement | Result |
|---|---|
| Real-time pipeline, server side (8,124 live transactions, one sequential client) | p50 3.07 ms, p95 4.51 ms, p99 5.91 ms |
| Same run, client round trip over HTTP on one machine | p50 5.81 ms, p95 8.10 ms, p99 9.94 ms |
| Synthetic generation, quick scale (600 members, 6 months) | 205,804 transactions in about 2 s, fraud rate 0.187% |
| Synthetic generation, full First State (8,000 members, 18 months) | 7,710,063 transactions in 53 s, 211 MB of Parquet, fraud rate 0.214% |
| Bulk history load through the simulated core adapter | 197,808 rows in 23.6 s (about 8,400 rows per second), 0 rejected |
| Feature rebuild from Postgres (replay, offline Parquet, Redis export) | 197,808 transactions in 13.5 s (about 15,000 per second) |
| Full demo initialization for both tenants at quick scale | 1 min 22 s |

Estimates, not measured: at the rates above, loading the full-size First State history would take roughly 15 minutes and rebuilding its features roughly 9 minutes. The 25,000-member tenant was not generated or loaded at full scale.

The latency figures cover validation, tokenization, feature computation, the database write with its audit entry, and the state update. They do not include rule evaluation or a decision, which do not exist yet. They are the foundation's share of the 50 ms budget, not evidence that the budget is met.

## 5. Acceptance criteria touched by this phase (section 16)

| Criterion | Status after Phase 1 |
|---|---|
| `docker compose up` starts the whole system and the console loads | Partial. Compose file, Dockerfile and init scripts are written and `docker compose config` validates. **The stack was not started with Docker in the build environment** (image pulls are blocked there). The same steps were run natively. The console is Phase 5 |
| Decision with explanation under 50 ms without the small LM | Partial. Pipeline p99 is 5.9 ms; there is no decision or explanation yet |
| Audit log hash chain verifies | Met for everything Phase 1 writes |
| Per-tenant data isolation tests pass | Met |
| No raw PII in any LLM prompt | Not applicable yet (no LLM calls). Tokenization and masking at ingestion are in place and tested |
| All other criteria | Depend on Phases 2 to 8 |

## 6. Known limitations

1. **No scoring.** Every response says `not_scored`. Nothing is approved, flagged or held.
2. **Docker path unverified**, as noted above. The verification runs used Python 3.13; the Dockerfile pins Python 3.12, which was not exercised.
3. **Load profile.** Latency was measured with one sequential client on one machine. There is no concurrent load test yet. Feature state uses optimistic concurrency with retries; behaviour under many simultaneous transactions for the same member has not been load-tested.
4. **Bulk load speed** is bounded by per-row validation and tokenization in a single process. Adequate for one-time onboarding, and parallelizable by file.
5. **Synthetic money flows are mostly outbound.** Check deposits are the only credits; inbound ACH and P2P are not generated, so mule pass-through features (money in, then quickly out) are exercised only through deposits. Label timing and under-reporting are modeled; friendly fraud is not.
6. **Labels arrive only with ingested records.** There is no endpoint yet for a label that arrives later (analyst decision, chargeback). That belongs to the learning loop (Phase 7), and the database already permits label-only updates.
7. **Home location history.** The feature rebuild applies each member's latest known home location to the whole history. Members who moved get a slightly wrong distance-from-home before the move.
8. **Rate limiting** is a fixed one-second window and fails open if Redis is unavailable, by design: a limiter outage should not stop transactions.
9. **Institution case notes** (`fraud_typology` in historical exports) are dropped at ingestion, not stored.
10. **Not built yet, by plan:** message bus, console SSO and MFA, RBAC users, retention jobs (the setting exists), cloud KMS client, OpenTelemetry tracing, Terraform. mTLS is documented as terminating at the ingress and is not implemented in the application.
11. **Demo names.** The two demo institution names are fictional as specified. They were not checked against the names of real institutions and should be before any external use.
12. **Vendor notes** in the integration guide come from general industry knowledge and were not verified against current vendor documentation.

## 7. What comes next: Phase 2, Rule Engine

1. Rule DSL (YAML or JSON) with the operator set in section 5.1, nested `all`, `any`, `not`, bounded precompiled regex, no code execution.
2. Compiler to an evaluation plan, evaluator, score aggregation and bands with per-tenant thresholds.
3. Linter: unknown features (checked against the feature catalog built here), contradictions, unreachable and duplicate rules, excessive alert volume.
4. Versioned rule registry with shadow mode, hot reload and rollback, and the approval constraint: a rule cannot become active without an approval record, enforced by a database constraint, a service check and a test.
5. Property-based tests for the DSL and a latency benchmark against the target of p99 under 10 ms for 500 rules.
6. The engine attaches to the ingestion pipeline between feature computation and persistence, replacing `not_scored` with a real score, band and fired-rule list.
