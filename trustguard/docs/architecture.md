# TrustGuard AI: Architecture

Status: Phase 1 (Foundations) is built and tested. Components marked "planned" below are specified in the build prompt and arrive in Phases 2 to 8.

## 1. Assumptions and decisions

| # | Decision | Why |
|---|---|---|
| 1 | The build is delivered as a runnable repository, one phase at a time, each with a report. | A fraud platform that has not been run is not evidence of anything. Each phase ends with tests executed against real Postgres and Redis. |
| 2 | Services are synchronous Python (FastAPI endpoints in a thread pool, psycopg 3, redis-py). | The hot path is CPU-bound feature math plus two short network hops. Measured pipeline p99 is under 6 ms, so async would add complexity without buying latency. Scale-out is by uvicorn workers. |
| 3 | Two database roles. `trustguard_owner` (control plane: migrations, provisioning) and `trustguard_app` (data plane: every request). | The request path can never reach across tenants, even through a bug or injection, because the role it runs as is bound by row-level security and holds no privilege on credentials. |
| 4 | Tenant isolation is enforced in Postgres with row-level security keyed on a transaction-local setting. | Isolation that depends on every query remembering a WHERE clause eventually fails. The policy makes the database refuse instead. |
| 5 | Card, account and payee identifiers are replaced by tenant-keyed HMAC tokens at ingestion, always. | Card numbers have too little entropy for a plain hash. A per-tenant key also makes tokens useless across institutions. A CHECK constraint refuses any row whose identifiers are not tokens. |
| 6 | The audit hash chain is built by a database trigger, not by application code. | No service, present or future, can insert an unchained entry or forget to chain one. Python mirrors the hash only to verify it independently. |
| 7 | One code path computes features for live scoring and for training data. Historical features are produced by replaying history in time order through that code. | Guarantees point-in-time correctness by construction and removes training/serving skew. A test asserts live features equal rebuilt features. |
| 8 | Fraud labels carry the time they became known (`label_timestamp`), and affect features only from then on. | Chargebacks arrive weeks late. Using a label before it existed leaks the future into training data and inflates every backtest. |
| 9 | Schema extensions beyond the prompt's field list: `direction` (debit or credit) and `label_timestamp`. A separate member-event stream carries password resets and contact changes. | Kiting, duplicate deposits and mule pass-through need direction. Account takeover is nearly invisible without the non-monetary events that precede the transfers. |
| 10 | No scoring stage exists yet. Responses carry `decision.action = "not_scored"`. | The prompt forbids placeholder logic. A hardcoded "approve" would be exactly that. The rule engine attaches in Phase 2. |
| 11 | Local key management is envelope encryption under a master key in the environment, behind a two-method `Kms` interface. | Cloud KMS is swapped in by implementing `generate_data_key` and `decrypt_data_key`. Nothing else changes. |
| 12 | The message bus (Kafka or Redpanda) is deferred until the first asynchronous consumer exists (learning loop, Phase 7). | Phase 1 has no consumer for it. The synchronous path already returns a result per transaction. |
| 13 | Demo institutions are fictional and carry "(DEMO)" in their display names. All data is synthetic. | Section 13 of the prompt. Card-present fraud locations are drawn from the same destination list as legitimate travel, so no city or country is itself the signal. |

## 2. System architecture

Green components exist today. Grey components are planned.

```mermaid
flowchart TD
    CORE["Core banking / card processor"] -->|"REST, webhook, CSV or JSONL batch"| GW

    subgraph P1["Phase 1: built"]
        GW["Ingestion Gateway<br/>HMAC auth, rate limit, idempotency"]
        AD["Source adapters<br/>rest, csv, jsonl, simcore"]
        NORM["Normalizer<br/>validate, tokenize, mask"]
        FS["Feature store<br/>Redis online, Parquet offline"]
        PG[("Postgres<br/>row-level security")]
        AUD["Audit log<br/>append-only hash chain"]
        TEN["Tenant model<br/>plans, autonomy level, KMS keys"]
        SYN["Synthetic data generator<br/>and replay tool"]
    end

    GW --> AD --> NORM --> FS
    NORM --> PG
    FS --> PG
    PG --> AUD
    TEN --> GW
    SYN -.->|"demo traffic"| GW

    FS --> RE["Tier 1: Rule engine"]
    RE -->|"below threshold"| APPROVE["Approve"]
    RE -->|"uncertain or high"| SLM["Tier 2: TrustGuard Sentinel<br/>own model per institution"]
    SLM --> ORCH["Decision orchestrator"]
    RE --> ORCH
    ORCH --> FLAG["Flag for analyst + explanation"]
    ORCH --> HOLD["Autonomous hold + member outreach"]
    FLAG --> CONSOLE["Analyst console"]
    HOLD --> MRH["Member response handler"] --> CONSOLE
    CONSOLE -->|"feedback and labels"| RGS["Tier 3: TrustGuard Rule Intelligence<br/>in-house, no outside AI"]
    RGS -->|"proposed rules and diffs"| QUEUE["Rule approval queue"]
    QUEUE -->|"analyst approves"| REG["Rule registry (versioned)"]
    REG -->|"hot reload"| RE
    ORCH --> AUD
    CONSOLE --> AUD
    QUEUE --> AUD

    classDef built fill:#d9f2e3,stroke:#1e7a46,color:#0b3d20;
    classDef planned fill:#eeeeee,stroke:#888888,color:#333333;
    class GW,AD,NORM,FS,PG,AUD,TEN,SYN built;
    class RE,APPROVE,SLM,ORCH,FLAG,HOLD,CONSOLE,MRH,RGS,QUEUE,REG planned;
```

## 3. Real-time path (as built)

```mermaid
sequenceDiagram
    participant C as Core / adapter
    participant G as Ingestion Gateway
    participant R as Redis
    participant P as Postgres

    C->>G: POST /v1/transactions (signed)
    G->>G: body size, HMAC signature, replay window
    G->>R: rate limit counter, idempotency claim
    G->>G: schema validation, tokenize card/account/payee, mask PANs in text
    G->>R: read member, device, payee, merchant state
    G->>G: derive 62 features as of this moment (no state change)
    G->>P: BEGIN, set app.tenant_id
    G->>P: INSERT transaction, features, audit entry
    P->>P: trigger assigns seq, links and hashes the audit entry
    G->>P: COMMIT
    G->>R: fold transaction into behavioural state
    G-->>C: 200 features, decision not_scored, audit_seq, per-stage latency
```

State is updated only after the commit. A failed or duplicate insert therefore never inflates a member's velocity counters, and a retried request is never double counted.

## 4. Data model

| Table | Purpose | Notes |
|---|---|---|
| `tenants` | One row per institution: plan tier, autonomy level, status, time zone, settings, wrapped data key | CHECK constraint caps autonomy by plan (Starter 1, Growth 2, Pro 3) |
| `api_credentials` | HMAC signing credentials, secret encrypted under the tenant key | Data-plane role has no grant. Lookup only through `auth_lookup_credential(key_id)` |
| `transactions` | Canonical transactions | CHECK constraints require `acct_`, `card_`, `payee_` tokens. Only label columns are updatable |
| `transaction_features` | The exact feature vector used at processing time | Makes later decisions reproducible from what was known then |
| `member_events` | Account opened, email, phone, address changed, password reset | Feeds account-takeover features |
| `ingest_batches` | One row per file upload with counts and content hash | |
| `audit_log`, `audit_chain_head` | Hash-chained audit entries per tenant | Triggers reject UPDATE, DELETE, TRUNCATE |

Every table above has a row-level security policy `tenant_id = app_current_tenant()` for both reads and writes. With no tenant context set, every table reads as empty.

## 5. Feature store

- **Catalog.** `services/features/catalog.py` declares every feature (name, type, family, meaning). `docs/feature-catalog.md` is generated from it. The rule generator and DSL linter in later phases may reference only these names.
- **Families (62 features).** Velocity over 1 min to 7 days, amount z-scores against the member's 90-day history (overall and per MCC), geography (distance from home, implied travel speed, impossible travel), device (new device, age, members sharing it), merchant (first time, risk score, MCC risk tier), time of day rarity, payee (new, age, shared across members, burst of first-time senders), account (age, profile changes and password reset within 72 hours), channel switching, deposits (duplicate check detection), and a graph feature (size of the group linked by shared devices and collector payees).
- **Online.** Behavioural state per member, device, payee and merchant in Redis, namespaced per tenant.
- **Offline.** Parquet files per tenant, written by replaying the stored history in time order through the same feature code, with member events and fraud labels merged into the stream at the time they became known.
- **Rebuild.** `python -m services.features rebuild-state --tenant <slug> --with-offline` recomputes both stores from Postgres. Redis is therefore a cache of derived state, never a system of record.

## 6. Security model (Phase 1 scope)

| Control | Implementation |
|---|---|
| Authentication | HMAC-SHA256 over timestamp, method, path with query, and body hash. 300 second replay window. Constant-time comparison. mTLS, where required, terminates at the ingress in front of the gateway |
| Tenant isolation | Row-level security in Postgres, tenant-namespaced Redis keys, tenant-keyed tokens |
| PII minimization | Tokenization of card, account and payee identifiers. Luhn-based PAN masking in free text. Validation errors never echo submitted values |
| Encryption | Per-tenant data keys wrapped by KMS, HKDF-derived subkeys for tokenization and field encryption (AES-256-GCM). TLS and volume encryption are deployment concerns (Terraform, Phase 8) |
| Auditability | Database-built hash chain, append-only triggers, verification CLI, external checkpoints |
| Abuse limits | Per-tenant rate limit, body size limits, idempotency keys |

Not yet built (later phases): console SSO and MFA, RBAC roles, retention jobs, the LLM redaction layer, bias audit, OpenTelemetry tracing, Terraform.

## 7. Repository layout

```
services/common/      config, canonical schema, tokenization, KMS, database access, migrations
services/tenants/     tenant model, provisioning (control plane), credential directory (data plane)
services/audit/       hash-chained audit log, verification and checkpoint CLI
services/features/    feature catalog, computation, Redis and in-memory state, offline replay
services/ingestion/   gateway app, auth, idempotency, rate limit, pipeline, adapters, bulk loader, client
data/synthetic/       synthetic data generator (5 personas, 10 fraud typologies), replay tool
infra/                Dockerfile, Postgres roles and migrations
tests/                unit, property-based and integration tests
docs/                 this file, integration guide, feature catalog, OpenAPI, phase reports
```
