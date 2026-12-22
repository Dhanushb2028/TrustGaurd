# Phase report: TrustGuard's own models (2026-12-21)

**Request.** Make every model TrustGuard's own (no Claude API), and make the strong model
genuinely strong.

**Result.** The Claude API is gone from the code, configuration, dependencies, Docker
setup, console and tests. Two in-house models replace it and the heuristic stand-in:

* **TrustGuard Rule Intelligence** (Tier 3) writes and updates rules.
* **TrustGuard Sentinel** (Tier 2) is each institution's own second-opinion model.

Both are trained on the institution's own data, run on CPUs inside TrustGuard, and go
live only through an analyst approval that the database enforces. How they work:
`docs/models.md`.

## What was built

| Area | Change |
|---|---|
| Rule generation | `rule_intelligence.py`: value-weighted LightGBM teacher, decision-path extraction, beam refinement, three-period stability test, budget-constrained selection, points from conservative precision; `review_live` for retire and tighten diffs. Default generator (`TG_RULE_GENERATOR_MODE=inhouse`); the original miner stays as `mock` for fast tests and comparison |
| Second opinion | `services/models/sentinel.py`: per-institution LightGBM, isotonic calibration, TreeSHAP reasons, 2 ms per transaction. `services/models/registry.py`: candidate, approve, reject, rollback, turn off, champion vs challenger on the same held-out window, per-institution router that reloads within a second |
| Database | Migration `0003_own_models.sql`: `model_versions` with row-level security; active only with an active senior analyst or admin approver (trigger), immutable artifacts (even for the owner role), SHA-256 checked on insert and load, one active model per institution |
| Console | New "Second-opinion model" page (train challenger, approve, reject, roll back, turn off, side-by-side results); generator labels updated; generation runs show duration instead of tokens and cost |
| Learning loop | Enough new labels trigger both a rule review and a Sentinel challenger; both wait for approval |
| Demo | First State: rules and a Sentinel candidate pending approval. Brandywine: rules and Sentinel approved by the demo senior analyst |
| Removed | `services/rule_generator/llm.py`, the prompts folder, the `anthropic` dependency, `TG_ANTHROPIC_API_KEY`, `TG_RULE_MODEL` and price settings, the Claude tests, the heuristic second opinion at runtime (kept only as a unit-test helper and as the benchmark baseline) |
| Fixed along the way | Rule Intelligence held a full-length mask for every candidate and ran out of memory on a 1.3M-transaction institution. Candidates now store only the rows they match; the LRU mask cache is bounded. Peak memory for the full benchmark is 2.6 GB, and selection is about 7x faster |

## How it was measured

* Five institutions: three synthetic credit unions generated for this (12 months, 2,000
  members, about 1.3M transactions each, seeds 101, 202 and 303) and the two demo tenants.
* Time-based split: train on the earlier 70%, score on the later 30%. Nothing in the
  held-out window was used for training, early stopping or calibration.
* **bench-s101 was the tuning set.** Two design choices were made after looking at it
  (value weighting, per-rule precision points). The other four institutions were not
  used for any decision and are the honest test. s101 is shown last for completeness.
* Alert budget 40 per day, target precision 30% (the defaults).

Raw reports: `docs/benchmarks/*.json`. Reproduce: see `docs/models.md`.

## Results: rule generation (Tier 1 rules, Tier 3 generator)

"Recall", "Precision", "Alerts/day" and "Fraud $" are at the score the system actually
acts on (50, the suspicious band). "At old volume" ranks transactions by score and takes
exactly as many alerts as the original miner raised, so both engines get the same
analyst workload. "Ranking AP" is average precision of the combined score (1.0 is
perfect).

| Institution | Held-out fraud | Engine | Recall | Precision | Alerts/day | Fraud $ caught | Recall at old volume | $ at old volume | Ranking AP |
|---|---|---|---|---|---|---|---|---|---|
| Synthetic CU, seed 202 | 673 | Original miner | 61% | 79% | 4.9 | $408,573 | 61% | $408,573 | 0.55 |
|  |  | Rule Intelligence | **90%** | 45% | 12.8 | **$698,580** | **65%** | **$468,144** | **0.72** |
| Synthetic CU, seed 303 | 569 | Original miner | 62% | 67% | 5.0 | $385,894 | 62% | $385,894 | 0.50 |
|  |  | Rule Intelligence | **90%** | 47% | 10.2 | **$615,846** | **76%** | $380,507 | **0.75** |
| Brandywine Valley FCU (demo) | 125 | Original miner | 80% | 78% | 2.4 | $100,876 | 80% | $100,876 | **0.77** |
|  |  | Rule Intelligence | 83% | 37% | 5.2 | $114,824 | 80% | $103,996 | 0.70 |
| First State CCU (demo) | 25 | Original miner | 84% | 52% | 0.8 | $43,263 | 84% | $43,263 | **0.53** |
|  |  | Rule Intelligence | 92% | 17% | 2.9 | $42,895 | 80% | $42,240 | 0.42 |
| Synthetic CU, seed 101 (tuning) | 586 | Original miner | 67% | 77% | 4.9 | $586,532 | 67% | $586,532 | 0.56 |
|  |  | Rule Intelligence | 87% | 52% | 9.5 | $741,591 | 65% | $525,032 | 0.69 |

What this says:

* **Institutions with a year of history (hundreds of fraud cases): clearly stronger.**
  On both untouched synthetic institutions, Rule Intelligence catches 90% of fraud against
  61 to 62%, and 60 to 71% more fraud dollars. The cost is about twice the alerts (10 to
  13 a day, a quarter of the budget) at 45 to 47% precision, above the 30% target. At
  the same alert volume as the old engine it is equal or better on cases. On dollars it
  is +15% on seed 202 and level on seed 303. Its ranking is much better (AP 0.72 to 0.75
  against 0.50 to 0.55).
* **Small histories: not better.** Brandywine has about 200 training fraud cases and
  First State about 40. With that little data, Rule Intelligence flags too readily: same
  or slightly higher recall, but more than twice the alerts and worse ranking. At First
  State its precision (17%) is under the 30% target. The original miner is as good or
  better there.
* **Value weighting** (counting a case partly by its dollars) added $70k to $200k of
  caught fraud on the larger institutions. On Brandywine it cost precision. The ablation
  is in each JSON report as `rule_intelligence_no_dollar_weighting`.

## Results: second opinion (Tier 2)

Both models scored on the same held-out rows: every fraud case plus a 40,000-transaction
sample of legitimate ones, reweighted to the full window. Sentinel's AP, ROC AUC and
calibration are on the full held-out window.

| Institution | Held-out fraud | Heuristic: "likely fraud" precision | Heuristic: fraud it called likely fraud | Heuristic: fraud it called **likely legit** | Sentinel: "likely fraud" precision | Sentinel: fraud it called likely fraud | Sentinel: fraud it called **likely legit** | Sentinel AP | ROC AUC | Calibration error | Training time |
|---|---|---|---|---|---|---|---|---|---|---|---|
| Synthetic CU, seed 202 | 673 | 71% | 82 | 263 | **95%** | **612** | **16** | 0.94 | 0.999 | 0.0002 | 38 s |
| Synthetic CU, seed 303 | 569 | 56% | 81 | 261 | **82%** | **503** | **6** | 0.84 | 0.998 | 0.0003 | 13 s |
| Brandywine Valley FCU (demo) | 125 | 66% | 26 | 39 | **100%** | **30** | **9** | 0.94 | 0.984 | 0.0019 | 3 s |
| First State CCU (demo) | 25 | 65% | 13 | 3 | 59% | **17** | **0** | 0.53 | 1.000 | 0.0009 | 15 s |
| Synthetic CU, seed 101 (tuning) | 586 | 63% | 126 | 215 | **82%** | **515** | **9** | 0.85 | 0.999 | 0.0002 | 12 s |

What this says:

* Sentinel is a large, consistent improvement. On the larger institutions it calls 88
  to 91% of fraud "likely fraud" with 82 to 95% precision; the heuristic called 12 to 22%.
* The most important number for member and institution safety: the heuristic called
  215 to 263 real frauds "likely legit" on each large institution, which lets an
  uncertain transaction through. Sentinel did that 6 to 16 times.
* Its probabilities are calibrated (error 0.0002 to 0.002): a stated 80% really is
  about 80%.
* First State has only 25 held-out fraud cases, so its numbers are noisy. Its "likely
  fraud" precision (59%) is below the heuristic's on 17 calls.

**End to end in the demo** (Brandywine, rules from Rule Intelligence plus its own
approved Sentinel, 71,000 transactions of trial and live replay, checked against the
synthetic ground truth):

* All 39 automatic holds were real fraud, and so were all 124 urgent flags.
* 90% of fraud (197 of 218) was flagged or held.
* Sentinel's "likely legit" let 4 frauds through as logged approvals, out of 103.
* Scoring latency was p50 3.8 ms and p99 9.1 ms with Sentinel in the loop.

## Tests

163 tests pass. New:

* `tests/unit/test_rule_intelligence.py`: split translation, merging, points anchoring,
  both fraud patterns found as lint-clean rules, determinism.
* `tests/integration/test_models.py`: calibration, explanations, artifact round trip,
  the full approval workflow with champion and challenger, rollback and turn-off, the
  database refusing unapproved, analyst-approved, tampered and digest-mismatched models,
  and live decisions using the institution's own model.
* Learning-loop tests now run with both generators.
* A console API test for the Models endpoints and role checks.

Coverage on the new modules is 87 to 95%.

## Open items

1. **Small institutions.** Rule Intelligence over-flags with little history. The fix
   that does not peek at test data: inside the training window, hold out the last
   quarter, run both generators, and propose the one that does better there. A
   per-institution `dollar_weight` setting would also let a small institution turn
   value weighting down.
2. All data is synthetic. Real performance needs a pilot institution's history.
3. Sentinel has no drift monitor of its own yet (rule PSI drift exists); the learning
   loop retrains challengers on new labels, but nothing alerts when its live precision
   drops.
4. Fairness review of Sentinel's features (no protected attributes or proxies are in the
   catalog, and the linter enforces it for rules) belongs in Phase 8's bias audit.
