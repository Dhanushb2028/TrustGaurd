"""Tier 3 rule generators. Both run inside TrustGuard; nothing is sent to any outside model.

  inhouse   TrustGuard Rule Intelligence (rule_intelligence.py): a tuned gradient-boosted
            teacher model, decision-path extraction, beam refinement, a stability test across
            time periods, budget-constrained rule-set selection and data-driven points.
            The default.
  mock      The original single-pass rule miner (miner.py). Seconds instead of tens of
            seconds; kept as a fast baseline for tests and for comparison.

Both return the same structure, so linting, backtesting and the approval queue are the
same whichever produced the proposals. Nothing they propose is live until a senior
analyst or admin approves it.
"""
from __future__ import annotations

import json
import time
from dataclasses import dataclass, field
from typing import Any

from services.rule_generator.miner import MinedRule, to_definition

PROMPT_VERSION = "ri-v1"     # version of the analysis-report format stored with each run


@dataclass
class GenerationResult:
    proposals: list[dict[str, Any]]
    summary: str
    generator: str
    model: str | None
    prompt: str        # analysis report the generator worked from (aggregates only)
    response: str      # the proposals as produced
    input_tokens: int = 0
    output_tokens: int = 0
    cost_usd: float = 0.0
    attempts: int = 1
    errors: list[str] = field(default_factory=list)
    stats: dict[str, Any] = field(default_factory=dict)


class GenerationFailed(RuntimeError):
    def __init__(self, message: str, errors: list[str], result: GenerationResult):
        super().__init__(message)
        self.errors, self.result = errors, result


class MinerGenerator:
    """The original single-pass miner's rules, in the proposal format."""

    def generate_from_mined(self, task: str, payload: dict[str, Any], mined: list[MinedRule],
                            extra: list[dict[str, Any]] | None = None) -> GenerationResult:
        t0 = time.perf_counter()
        proposals = []
        for i, m in enumerate(mined):
            d = to_definition(f"R-{9000 + i:04d}", m)  # placeholder ids, replaced on insert
            d.pop("id")
            rationale = d.pop("rationale")
            proposals.append({"action": "new", "rule": d, "rationale": rationale,
                              "expected_precision": round(m.precision, 3), "expected_alerts_per_day": None})
        proposals.extend(extra or [])
        return GenerationResult(
            proposals, f"Baseline rule miner proposed {len(proposals)} changes from this institution's own "
                       f"confirmed fraud ({(time.perf_counter() - t0) * 1e3:.0f} ms).",
            "mock", "trustguard-baseline-miner", json.dumps({"task": task, **payload}, indent=2, default=str),
            json.dumps({"proposals": proposals}, default=str))
