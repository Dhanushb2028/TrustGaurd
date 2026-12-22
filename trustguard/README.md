# TrustGuard AI

Agentic fraud detection for community banks and credit unions: real-time detection, a plain-language reason for every decision, learning from analyst feedback, and a staged path to autonomous action in which **no rule ever goes live without analyst approval**.

**Build status.** Phase 1 (foundations) is complete, and the analyst console has been built with most of what it needs from Phases 2 to 6: the rule DSL and engine, rule generation with an analyst approval queue the database enforces, the second-opinion tier, the decision policy, explanations, holds and member outreach, autonomy levels, and the trial ROI report. **All models are TrustGuard's own**: rules are written by TrustGuard Rule Intelligence and second opinions come from each institution's own TrustGuard Sentinel model, both trained on the institution's data and run inside TrustGuard with no outside AI service (`docs/models.md`, measured results in `docs/phase-reports/own-models.md`). Phase 7 is partial and Phase 8 (evaluation report, cost model, model risk documents, bias audit, SSO) is not started. See `docs/phase-reports/` for exactly what was built, measured and left open.

All data in this repository is synthetic. The two demo institutions, "First State Community Credit Union (DEMO)" and "Brandywine Valley FCU (DEMO)", are fictional.

## Quick start with Docker

```
make init                 # creates .env with a fresh local KMS key
docker compose up --build # Postgres, Redis, migrations, API on :8000, console on :8080, demo data
make replay               # stream live synthetic transactions into the API
make audit-verify         # verify every tenant's audit hash chain
```

Analyst console: http://localhost:8080 (demo accounts are on the sign-in page; see `docs/console.md`).
API documentation is served at http://127.0.0.1:8000/docs.

## Quick start without Docker

Needs Python 3.12 or newer, Postgres 16 and Redis 7 installed locally.

```
pip install -e ".[dev]"
make init
eval "$(scripts/local_services.sh start)"   # throwaway Postgres and Redis, exports TG_* variables
make demo                                   # migrate, create demo tenants, generate, load, build features
make console-ui && make console &           # Analyst console on :8080
make api &                                  # Ingestion Gateway on :8000
make replay TENANT=first-state-ccu LIMIT=2000
make test
```

`make help` lists every target. `SCALE=full` generates the institutions at full size (8,000 and 25,000 members, 18 months); the default `quick` scale is 600 members and 6 months per institution.

## What a response looks like

Abridged. Feature values are from a replayed synthetic card-testing transaction; the id and sequence number are illustrative.

```
POST /v1/transactions   ->   200
{
  "transaction_id": "FS-T0000201234",
  "status": "accepted",
  "decision": {"action": "not_scored", "reason": "No scoring engine is attached in this build phase. ..."},
  "autonomy_level": 0,
  "feature_version": "1.0.0",
  "features": {"txn_count_1h": 9, "small_amount_count_1h": 8, "is_first_time_merchant": true,
               "amount_zscore_mcc_90d": 7.98, "distance_from_home_km": 6054.82, "device_member_count": 4, "...": "..."},
  "sanitization": ["raw_pan_received_and_tokenized"],
  "audit_seq": 3012,
  "latency_ms": {"normalize": 0.17, "features": 0.66, "persist": 2.72, "state_update": 0.63, "total": 4.18}
}
```

## Layout

```
services/common/      config, canonical schema, tokenization, KMS, database access, migrations
services/tenants/     tenant model, provisioning CLI, credential directory
services/audit/       hash-chained audit log and verification CLI
services/features/    feature catalog, computation, online (Redis) and offline (Parquet) stores
services/ingestion/   gateway, auth, idempotency, rate limit, pipeline, source adapters, bulk loader
services/rule_engine/ rule DSL, compiler, engine, linter, versioned registry and approval workflow
services/rule_generator/ TrustGuard Rule Intelligence (in-house rule engine), baseline miner, backtests
services/models/      TrustGuard Sentinel (own second-opinion model), versioned model registry
services/small_lm/    Tier 2 second-opinion contract (Sentinel, optional self-hosted Ollama / OpenAI-compatible)
services/orchestrator/ decision policy, explanations, cases, holds, member replies, graduation
services/notifier/    member outreach (simulated SMS, email, push)
services/console/     Analyst Console API, metrics, ROI PDF, demo setup
web/console/          Analyst Console web app (React, TypeScript, Tailwind)
data/synthetic/       synthetic data generator and replay tool
infra/                Dockerfile, Postgres roles and migrations
tests/                unit, property-based and integration tests
docs/                 architecture, integration guide, feature catalog, OpenAPI, phase reports
```

## Documentation

- `docs/architecture.md`: assumptions and decisions, architecture diagrams, data model, security model
- `docs/integration-guide.md`: endpoints, request signing, canonical fields, how to add a core banking adapter
- `docs/feature-catalog.md`: every feature and what it means (generated from code)
- `docs/api/openapi.json`: Ingestion API reference; `docs/api/console-openapi.json`: Console API reference
- `docs/console.md`: console screens, roles, demo accounts and the 10-minute demo walkthrough
- `docs/import.md`: in-app Kaggle dataset import — supported formats, column mappings, what is dropped and why, size limits
- `docs/phase-reports/console-and-decisioning.md`: status of the console and Phases 2 to 7
- `docs/phase-reports/phase-1.md`: Phase 1 report with test and benchmark results

## Operator commands

```
python -m services.tenants.cli create --slug acme-fcu --name "Acme FCU" --plan growth
python -m services.tenants.cli issue-key --slug acme-fcu --label core-webhook
python -m services.tenants.cli set-autonomy --slug acme-fcu --level 1 --actor admin:asmith --reason "trial complete"
python -m services.audit.cli verify [--tenant <slug>] [--checkpoints var/audit-checkpoints.jsonl]
python -m services.audit.cli checkpoint --out var/audit-checkpoints.jsonl
python -m services.features rebuild-state --tenant <slug> --with-offline
```
