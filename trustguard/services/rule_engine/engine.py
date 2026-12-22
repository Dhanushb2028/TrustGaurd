"""Tier 1: the deterministic rule engine.

Every transaction is evaluated against every active and shadow rule of its
institution. Active rules add their score; shadow rules are evaluated and logged
exactly the same way but never change the score, so analysts can see what a rule
would have done before switching it on.

Score = sum of fired active rule scores, capped at 100, mapped to a band with the
institution's own thresholds (defaults below).
"""
from __future__ import annotations

import time
from dataclasses import dataclass, field
from typing import Any

from services.rule_engine.dsl import Compiled, RuleDefinition, compile_conditions, render_template

BANDS = ("approve", "uncertain", "suspicious", "critical")
DEFAULT_THRESHOLDS = {"uncertain": 25, "suspicious": 50, "critical": 80}
SEVERITY_ORDER = {"low": 0, "medium": 1, "high": 2, "critical": 3}


def band_for(score: int, thresholds: dict[str, int] | None = None) -> str:
    t = {**DEFAULT_THRESHOLDS, **(thresholds or {})}
    if score >= t["critical"]:
        return "critical"
    if score >= t["suspicious"]:
        return "suspicious"
    if score >= t["uncertain"]:
        return "uncertain"
    return "approve"


def validate_thresholds(t: dict[str, Any]) -> dict[str, int]:
    out = {**DEFAULT_THRESHOLDS}
    for k in DEFAULT_THRESHOLDS:
        if k in t:
            v = t[k]
            if not isinstance(v, int) or isinstance(v, bool) or not 1 <= v <= 100:
                raise ValueError(f"threshold {k} must be an integer from 1 to 100")
            out[k] = v
    if not out["uncertain"] < out["suspicious"] < out["critical"]:
        raise ValueError("thresholds must satisfy uncertain < suspicious < critical")
    return out


@dataclass
class CompiledRule:
    rule_id: str
    version: int
    status: str  # active | shadow
    definition: RuleDefinition
    compiled: Compiled

    @property
    def score(self) -> int:
        return self.definition.score


@dataclass
class FiredRule:
    rule_id: str
    version: int
    name: str
    score: int
    severity: str
    typology: str
    explanation: str
    features: dict[str, Any]

    def as_dict(self) -> dict[str, Any]:
        return {
            "rule_id": self.rule_id, "version": self.version, "name": self.name, "score": self.score,
            "severity": self.severity, "typology": self.typology, "explanation": self.explanation,
            "features": self.features,
        }


@dataclass
class EngineResult:
    score: int
    band: str
    fired: list[FiredRule]
    shadow_fired: list[FiredRule]
    rule_set_version: int
    eval_ms: float
    rules_evaluated: int

    @property
    def max_severity(self) -> str | None:
        if not self.fired:
            return None
        return max((f.severity for f in self.fired), key=lambda s: SEVERITY_ORDER[s])


@dataclass
class RuleSet:
    """An immutable, compiled snapshot of one institution's rules at one version."""
    tenant_id: str
    version: int
    rules: list[CompiledRule] = field(default_factory=list)
    thresholds: dict[str, int] = field(default_factory=lambda: dict(DEFAULT_THRESHOLDS))

    @classmethod
    def build(cls, tenant_id: str, version: int, rows: list[dict[str, Any]],
              thresholds: dict[str, int] | None = None) -> "RuleSet":
        """rows: {rule_id, version, status, definition} as stored in the registry."""
        rules = []
        for r in rows:
            if r["status"] not in ("active", "shadow"):
                continue
            d = RuleDefinition.parse(r["definition"])
            rules.append(CompiledRule(r["rule_id"], int(r["version"]), r["status"], d,
                                      compile_conditions(d.conditions)))
        # Active first, then by score: purely cosmetic for explanations (strongest reason first).
        rules.sort(key=lambda c: (c.status != "active", -c.score, c.rule_id))
        return cls(tenant_id, version, rules, validate_thresholds(thresholds or {}))

    def evaluate(self, features: dict[str, Any], context: dict[str, Any] | None = None) -> EngineResult:
        t0 = time.perf_counter()
        fired: list[FiredRule] = []
        shadow: list[FiredRule] = []
        values = {**(context or {}), **features}
        for r in self.rules:
            if r.compiled.predicate(features):
                fr = FiredRule(
                    r.rule_id, r.version, r.definition.name, r.score, r.definition.severity,
                    r.definition.typology, render_template(r.definition.explanation_template, values),
                    {k: features.get(k) for k in sorted(r.compiled.features)},
                )
                (fired if r.status == "active" else shadow).append(fr)
        score = min(100, sum(f.score for f in fired))
        return EngineResult(score, band_for(score, self.thresholds), fired, shadow, self.version,
                            round((time.perf_counter() - t0) * 1e3, 4), len(self.rules))
