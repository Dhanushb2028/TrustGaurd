# TrustGuard AI. Run `make help` for the list of targets.
PY ?= python3
TENANT ?= first-state-ccu
SCALE ?= quick
SPEED ?= 0
LIMIT ?= 2000
API_URL ?= http://127.0.0.1:8000

.PHONY: console console-ui console-dev console-seed help init up down logs migrate seed-demo demo-data load-demo features demo api replay test cov audit-verify audit-checkpoint catalog openapi

help:  ## Show this help
	@grep -E '^[a-z-]+:.*##' $(MAKEFILE_LIST) | awk -F ':.*## ' '{printf "  %-18s %s\n", $$1, $$2}'

init:  ## Create .env with a freshly generated local KMS key (never overwrites an existing .env)
	@test -f .env || (cp .env.example .env && \
	  KEY=$$($(PY) -c "from services.common.kms import LocalKms; print(LocalKms.new_master_key_b64())") && \
	  sed -i.bak "s|^TG_KMS_MASTER_KEY_B64=.*|TG_KMS_MASTER_KEY_B64=$$KEY|" .env && rm -f .env.bak && echo "created .env")

up: init  ## Start the whole local stack with Docker and load demo data
	docker compose up --build -d
	@echo "Console: http://localhost:8080   API: $(API_URL)/docs   demo data loads in the background: docker compose logs -f demo-init"

down:  ## Stop the Docker stack (keeps data volumes)
	docker compose down

logs:  ## Tail the API logs
	docker compose logs -f api

migrate:  ## Apply database migrations
	$(PY) -m services.common.migrate

seed-demo:  ## Create the two fictional demo tenants and their API credentials
	$(PY) -m services.tenants.cli seed-demo

demo-data:  ## Generate synthetic data for TENANT at SCALE (quick|full)
	$(PY) -m data.synthetic --tenant $(TENANT) --scale $(SCALE)

load-demo:  ## Bulk-load TENANT's synthetic history through the simulated core adapter
	$(PY) -m services.ingestion.bulk --tenant $(TENANT) --dataset var/synth/$(TENANT)

features:  ## Rebuild TENANT's point-in-time features (offline Parquet + online Redis state)
	$(PY) -m services.features rebuild-state --tenant $(TENANT) --with-offline

demo:  ## Everything demo-init does in Docker, against services you already have running
	TG_DEMO_SCALE=$(SCALE) sh scripts/demo_init.sh

console-ui:  ## Build the analyst console web app (needs Node 20+)
	cd web/console && npm ci --no-audit --no-fund && npm run build

console:  ## Run the Analyst Console API and web app on :8080 (build the UI first with make console-ui)
	$(PY) -m uvicorn --factory services.console.app:create_app --host 127.0.0.1 --port 8080

console-dev:  ## Console UI with hot reload on :5173 (run make console in another terminal)
	cd web/console && npm run dev

console-seed:  ## Console demo setup: users, rule proposals, observe-mode trial, live replay
	$(PY) -m services.console.seed demo

api:  ## Run the Ingestion Gateway locally on :8000
	$(PY) -m uvicorn --factory services.ingestion.app:create_app --host 127.0.0.1 --port 8000

replay:  ## Stream TENANT's live slice into the API (SPEED=3600 plays an hour per second; LIMIT=0 for all)
	$(PY) -m data.synthetic.replay --tenant $(TENANT) --url $(API_URL) --speed $(SPEED) --limit $(LIMIT)

test:  ## Run the test suite (integration tests need Postgres and Redis; they skip if unreachable)
	$(PY) -m pytest tests

cov:  ## Test suite with a coverage report
	$(PY) -m pytest tests --cov --cov-report=term-missing

audit-verify:  ## Verify every tenant's audit hash chain
	$(PY) -m services.audit.cli verify

audit-checkpoint:  ## Append the current chain heads to var/audit-checkpoints.jsonl
	$(PY) -m services.audit.cli checkpoint --out var/audit-checkpoints.jsonl

catalog:  ## Regenerate docs/feature-catalog.md from the code
	$(PY) -m services.features catalog --markdown > docs/feature-catalog.md

openapi:  ## Regenerate docs/api/openapi.json from the code
	@mkdir -p docs/api
	$(PY) -c "import json; from services.ingestion.app import create_app; print(json.dumps(create_app().openapi(), indent=2))" > docs/api/openapi.json
