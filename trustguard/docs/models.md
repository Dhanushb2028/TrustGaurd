# TrustGuard's own models

TrustGuard uses no outside AI service. Every model is trained by TrustGuard on one
institution's own data, runs inside TrustGuard on ordinary CPUs, and goes live only after a
senior analyst or admin approves it. Nothing about a member is sent anywhere.

| Tier | What it is | Where it lives |
|---|---|---|
| 1 | Rule engine: approved, versioned rules in a declarative DSL | `services/rule_engine/` |
| 2 | **TrustGuard Sentinel**: the institution's own second-opinion model | `services/models/sentinel.py`, `services/models/registry.py` |
| 3 | **TrustGuard Rule Intelligence**: the in-house model that writes and updates rules | `services/rule_generator/rule_intelligence.py` |

## What "strong" means here, honestly

A general-purpose frontier model is strong because it was trained on a large share of
the written internet with very large compute. Nothing in this repository is that, and
nothing could be on two CPU cores. What TrustGuard can do, and does, is be strong at
**one job**: finding fraud in one institution's transactions. For that job, a
well-tuned gradient-boosted tree model trained on the institution's own confirmed
outcomes is the industry's strongest standard approach on tabular data, and it has
properties a language model does not: it is fast (milliseconds), cheap (no GPU, no
per-call fee), deterministic, measurable on held-out data, and fully under the
institution's control.

The numbers below are measured, not claimed: every figure comes from a held-out window
that is later in time than anything the models were trained, tuned or calibrated on.

## Tier 3: TrustGuard Rule Intelligence

Five stages, each recorded in the generation run's analysis report:

1. **Teacher model.** A LightGBM ensemble, early-stopped on a later slice of the
   training window by average precision. Fraud cases are weighted by value (a blend of
   "one case" and "its dollars relative to the average fraud case"), so a handful of
   large wire or P2P frauds is not drowned out by many small card frauds. The teacher
   never makes decisions: it discovers which combinations of behaviour separate fraud
   at this institution.
2. **Path extraction.** Every decision path in every tree, and every prefix up to four
   conditions, becomes a candidate rule. Splits translate exactly into DSL conditions
   because the teacher uses the same named features as the rule engine. Thresholds are
   rounded to numbers an analyst would write.
3. **Beam search.** The best candidates are refined one condition at a time from a pool
   of high-lift conditions, keeping a refinement only when the conservative (Wilson
   lower bound) precision improves.
4. **Stability test.** The training window is cut into three periods. A rule must catch
   fraud in at least two and keep at least 40% of its overall precision wherever it
   fires enough to judge. Week-long flukes are dropped.
5. **Selection and points.** Greedy selection by newly covered fraud value per alert,
   inside the institution's daily alert budget, near-duplicates excluded. Each rule's
   points come from its own conservative precision on a log-odds scale anchored to the
   institution: base fraud rate = 0 points, the institution's target precision = 50
   (the "suspicious" band).

For continuous learning, the same engine reviews live rules (retiring rules no better
than chance, tightening weak ones with a measured extra condition) and proposes new rules
only for fraud the live set misses, within a quarter of the alert budget. Every proposal
still goes through the linter, the holdout backtest and the approval queue.

## Tier 2: TrustGuard Sentinel

* **Model.** LightGBM over 78 point-in-time inputs (the 62 catalog features, with
  categories one-hot encoded), trained per institution on its own confirmed outcomes.
  Fit on the earlier 80% of the training window, early-stopped and calibrated on the
  later 20%.
* **Calibrated probability.** Isotonic regression maps the raw score to a probability,
  so "0.83" means about 83 in 100 such transactions turned out to be fraud.
  Verdicts: likely fraud at 50% or more, likely legit only at 2% or less, everything in
  between needs review. A hold additionally needs the configured confidence (default
  80%) and autonomy level 2 or higher.
* **Reasons.** Each prediction is decomposed with TreeSHAP and written as sentences with
  the actual values ("amount: 2,012; amount vs member's average: 28.1x").
* **Speed and size.** About 2 ms per transaction on one CPU core; the stored model is
  0.3 to 3 MB; training takes 3 to 40 seconds on the institutions benchmarked.
* **Champion and challenger.** A new model is trained as a candidate and compared with
  the live champion on the same held-out window. The Models page shows both side by
  side. Approval makes it live within about a second; rollback and turn-off are one
  click (with a note for the audit log).
* **Database guarantees (migration 0003).** A model cannot be active without an
  approver who is an active senior analyst or admin of that institution; stored models
  are immutable (even the owner role cannot change them); the SHA-256 of every model is
  checked on insert and on load; at most one active model per institution; row-level
  security isolates institutions.
* **No model approved yet** means the rules decide alone, and every decision records that.

An institution that prefers a self-hosted open-weight language model can still set
`TG_SMALL_LM_MODE=ollama` or `openai_compatible`; it runs on its own hardware and sees
only a redacted summary.

## Results

See `docs/phase-reports/own-models.md`. Raw reports are in `docs/benchmarks/`; rerunning
writes fresh ones to `var/benchmarks/`. Scripts: `scripts/benchmark_rule_engines.py` and
`scripts/benchmark_second_opinion.py`.

## Reproduce

```
python scripts/make_benchmark_data.py --seeds 101 202 303 --members 2000 --months 12
python scripts/benchmark_rule_engines.py   --tenant bench-s202 --budget 40
python scripts/benchmark_second_opinion.py --tenant bench-s202
```
