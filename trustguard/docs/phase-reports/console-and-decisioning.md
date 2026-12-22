# Status report: analyst console and the decision path

> **Superseded in part (2026-12-21).** The Claude API path and the heuristic second-opinion stand-in described below have been removed. Rule generation is now TrustGuard Rule Intelligence and the second opinion is each institution's own TrustGuard Sentinel model, both in-house. See `docs/phase-reports/own-models.md`.

Requested: "do full website", answered as the marketing website and the full analyst console.
The console needs real data behind every screen, so this work also built most of build-plan
Phases 2 to 6 and parts of Phase 7. This report says exactly which parts.

Everything below was run in the build environment against PostgreSQL 16 and Redis 7 on
Python 3.13 and Node 22. Numbers are measurements from those runs unless marked otherwise.
All data is synthetic.

## 1. What was built, by build-plan phase

| Phase | Built | Not built yet |
|---|---|---|
| 2 Rule engine | Declarative DSL (all 13 operators, nested all/any/not, bounded regex, no code execution, protected-feature ban); compiler to two evaluators (real time and vectorized) proven equal by a property test; score sum capped at 100 with per-tenant bands; shadow mode; linter (syntax, protected features, contradictions, duplicates, unfaithful templates, never fires, alert volume, near duplicates); versioned registry with immutable versions, rollback and retire; hot reload by rule-set version; **no rule live without an approval record, enforced by a CHECK, a foreign key, two triggers (approver role, shadow vs activate) and the service, all tested** | |
| 3 Rule generation | LightGBM + TreeSHAP importance and co-occurring drivers, isolation forest, deterministic sequential-covering miner; data profile of aggregates only, PII-checked before sending; Claude client with forced tool use and JSON schema, validation by the real compiler and linter, up to 3 attempts with the errors fed back, model id in config, versioned system prompt (`services/rule_generator/prompts/`), prompt, response, tokens and cost stored per run; offline mode; held-out backtests with rule and rule-set before/after and sample transactions; rejection reasons fed into the next run | A live call to Claude: no API key in the build environment, so the Claude path is tested against a fake client only |
| 4 Second opinion, orchestrator | Tier 2 contract with strict output schema, latency budget, fallback to rules on timeout or invalid output; Ollama and OpenAI-compatible (vLLM, llama.cpp) clients; deterministic heuristic stand-in; QC sample; the section 7 policy table; three-layer explanations with an automated faithfulness check | Running a real 3B to 8B model (no GPU here); the LoRA fine-tuning pipeline |
| 5 Analyst console | All 8 screens in section 10 plus an audit log screen; keyboard triage; five roles enforced server-side; PDF export | SSO (SAML/OIDC) and MFA: local scrypt accounts only |
| 6 Agentic actions | Autonomy levels 0 to 3 with plan caps (service and database); holds; simulated SMS, email and push notifiers; signed reply webhook; YES/NO/no-reply handling; card block policy; per-member case grouping; graduation metrics; automatic step-down by a background monitor that may only lower the level | |
| 7 Learning loop | Label feed endpoint (chargebacks, disputes), analyst and member labels; label-count trigger and manual trigger for rule reviews that propose new rules, threshold changes and retirements with before/after metrics; PSI drift on score and five features | Scheduled weekly review, drift-triggered review, champion/challenger, LoRA retraining |
| 8 Hardening | Tenant isolation tests extended to every new table; PII redaction layer with tests | Bias audit script and report, evaluation report, cost model, Model Card, MRM document, security overview, Terraform, one-pager |

## 2. How to run it

```
make init && docker compose up --build        # console on http://localhost:8080
```

or without Docker: `eval "$(scripts/local_services.sh start)" && make demo && make console-ui && make console`.
The demo walkthrough is in `docs/console.md`.

## 3. Test results

`make test`: **152 passed, 0 failed, 0 skipped** (77 from Phase 1, 75 new). Line coverage 84% overall.

| New suite | What it proves |
|---|---|
| Rule engine (unit, property-based) | Unsafe or mistyped rules do not compile; the real-time and backtest evaluators agree on 300 random rules and feature vectors; null semantics; score cap, bands, shadow rules never score; linter findings; **500 rules evaluate at p99 0.55 ms** (target 10 ms) |
| Decisioning (unit) | Every row of the policy table; no row declines autonomously; explanations mention only signals that fired, and the check catches one that lies; member text has no internal language; SMS has no links; PII detection; the second-opinion input carries no identifiers; Ollama client parses its schema and falls back on timeout, bad output and PII (refused before sending); Claude client forces the tool, retries with the validation errors, stops after 3 attempts, logs tokens and cost, refuses PII |
| Rules in the database (integration) | Only senior analysts and admins can approve (service); a live version without approval, a forged approval id, an approval naming an analyst, and activation with a shadow approval are each refused by the database; versions are immutable; edit, shadow, promote, reject, modify, rollback, retire, with hot reload and the audit trail in order; new tables are tenant-isolated |
| End-to-end flows (integration) | Level 0 records only; Level 1 opens an urgent case and never holds; **Level 2: hold, SMS, YES releases, label learned, whole sequence in the audit log, chain verifies**; NO declines, blocks the card, escalates; a five-charge burst is one case and one message, and a YES releases only the asked charge |
| Console API (integration) | Sign-in, forged tokens, every role boundary, rule to alert to case decision through the HTTP APIs, dashboard and ROI numbers, PDF export, settings validation, plan cap on autonomy, break-glass support access must expire, keys cannot be revoked across tenants |
| Learning loop (integration) | Onboarding proposes a backtested rule set and nothing goes live; after feedback, a rule review proposes retiring a rule no better than chance, with before/after metrics, and does not re-propose logic an analyst rejected |

## 4. Measurements

| Measurement | Result |
|---|---|
| Full decision path in process (features, 12 rules, second opinion when due, policy, explanation, database write, audit, state update), 8,124 live transactions, Brandywine | p50 2.24 ms, p99 4.05 ms |
| 500 rules, rule evaluation only | p50 0.38 ms, p99 0.55 ms |
| Onboarding rule generation, offline mode, 6 months, about 200,000 transactions | about 20 s, 10 to 12 proposals |
| Observe-mode trial scoring over history | 62,871 decisions over 56 days in a few seconds |

Out-of-sample result on synthetic data: Brandywine's Trial ROI report as shipped, covering the last 60 days
(the held-out observe-mode trial plus the live week, none of it used to mine the rules; 68,499 transactions,
129 confirmed fraud), against the static-threshold baseline in Tenant admin:

| | TrustGuard | Static thresholds |
|---|---|---|
| Share of confirmed fraud caught | 86.1% (111) | 32.6% (42) |
| Alerts that were confirmed fraud | 35.5% | 24.3% |
| Alerts per day | 5.2 | 2.9 |
| Confirmed fraud caught by one method only | 72 | 3 |

These are results on fictional data generated by this project's own generator. They show the system works end
to end; they are not evidence of performance on a real institution. The demo setup activated rules whose held-out
precision was at least 10% and sent the rest to shadow mode, which is the choice an analyst would make looking at
the same backtests.

## 5. Acceptance criteria (section 16)

| Criterion | Status |
|---|---|
| `docker compose up` starts everything and the console loads with demo data | Partial. Compose file validates and includes the console; the Dockerfile builds the UI in a Node stage. **Not started with Docker here** (no image pulls). The same steps ran natively and the console loads with demo data |
| Decision with explanation under 50 ms without the small LM | Met in process (p99 4.05 ms). The HTTP round trip with scoring was not benchmarked separately (Phase 1 measured HTTP overhead at about 3 to 5 ms) |
| Under 400 ms with the small LM | Not verified: no GPU or model server here; the latency budget and fallback are implemented and tested |
| Onboarding produces an AI-proposed, backtested rule set, none active until approved in the console | Met (offline generator; the Claude path is tested with a fake client) |
| Activating a rule without an approval record fails in the service and the database | Met |
| Analyst feedback triggers a rule update proposal with before/after metrics | Met |
| Level 2+: hold, message, YES releases, sequence in the audit log | Met |
| Audit log hash chain verifies | Met |
| No raw PII in any LLM prompt | Met by construction, enforcement and tests; no live model call made here |
| Tenant isolation tests pass | Met |
| Evaluation report: beats a static baseline on recall at equal or lower false positive rate | Partial. Recall 86.1% vs 32.6% and better precision, but TrustGuard raises more alerts (5.2 vs 2.9 a day), so it has more alerts without confirmed fraud (171 vs 114). The formal evaluation report is Phase 8 |
| Trial ROI report generates and exports as PDF | Met |
| All documentation in section 14 | Partial: see Phase 8 above |

## 6. Known limitations

1. The second-opinion model in every run here is the deterministic heuristic, labelled as such on each decision.
   It misreads some patterns (it called a card-testing burst "likely legit" because its device signal was weak).
2. The offline miner's rules are honest but plain; a few proposals measure poorly on the holdout, and the queue shows
   that. Quality with Claude is unmeasured.
3. Holdout backtests need a window longer than the 21-day label-maturity period, or unlabeled recent transactions
   make precision look perfect. The quick demo scale clears it; very short histories will not.
4. The console's sign-in is local accounts; SSO and MFA are not built. Session tokens are signed but there is no
   server-side revocation list.
5. Autonomy changes reach the scoring path within about 10 seconds (tenant cache TTL).
6. Grouping holds a case open for 24 hours per member; a genuinely unrelated second incident in that window joins
   the same case.
7. The map uses OpenStreetMap tiles and needs network access; without it the points and path still render.
8. The web bundle is a single 940 KB file (270 KB gzipped); it is not code-split.

## 7. What comes next

Phase 8 deliverables in order of value: the evaluation report and cost model (they make the pitch numbers
defensible), the Model Card and MRM document, the bias audit, then SSO/MFA, the LoRA pipeline,
champion/challenger and Terraform. Running one onboarding with a real API key and one second-opinion model on a
GPU would close the two unverified acceptance criteria.
