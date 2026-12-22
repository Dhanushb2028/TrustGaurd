"""Rule linter: catches rules that are wrong before an analyst ever sees them.

Static checks (no data needed):
  E_SYNTAX         the rule does not compile (unknown feature, bad type, unsafe regex...)
  E_PROHIBITED     uses a protected characteristic or proxy (also refused by the compiler)
  E_CONTRADICTION  an `all` group that can never be true (x > 5 and x < 3; eq a and eq b)
  E_DUPLICATE      same logic as another rule in the set
  W_TEMPLATE       explanation mentions a signal the rule does not test (unfaithful)

Data checks (need a feature frame, e.g. the backtest window):
  W_NEVER_FIRES    matched nothing in the sample: unreachable in practice
  W_ALERT_VOLUME   would alert more than the institution's daily alert budget
  W_NEAR_DUPLICATE fires on almost exactly the same transactions as another rule
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Any

import numpy as np
import pandas as pd

from services.features.catalog import FEATURE_INDEX
from services.rule_engine.dsl import (
    PROHIBITED_FEATURES,
    TEMPLATE_CONTEXT_FIELDS,
    RuleDefinition,
    RuleSyntaxError,
    check_template,
    compile_conditions,
    evaluate_vector,
)


@dataclass(frozen=True)
class LintIssue:
    rule_id: str
    level: str  # error | warning
    code: str
    message: str

    def as_dict(self) -> dict[str, str]:
        return {"rule_id": self.rule_id, "level": self.level, "code": self.code, "message": self.message}


def _interval_conflicts(leaves: list[dict[str, Any]]) -> str | None:
    """Within one conjunction of leaves, find a feature whose constraints cannot all hold."""
    lo: dict[str, tuple[float, bool]] = {}
    hi: dict[str, tuple[float, bool]] = {}
    eqs: dict[str, set] = {}
    neqs: dict[str, set] = {}
    allowed: dict[str, set] = {}
    nullness: dict[str, set] = {}
    for lf in leaves:
        f, op, v = lf["feature"], lf["op"], lf.get("value")
        if op in ("is_null", "is_not_null"):
            nullness.setdefault(f, set()).add(op)
            continue
        nullness.setdefault(f, set()).add("is_not_null")  # any comparison requires a value
        if op in ("gt", "gte"):
            cur = lo.get(f)
            cand = (float(v), op == "gte")
            if cur is None or cand[0] > cur[0] or (cand[0] == cur[0] and not cand[1]):
                lo[f] = cand
        elif op in ("lt", "lte"):
            cur = hi.get(f)
            cand = (float(v), op == "lte")
            if cur is None or cand[0] < cur[0] or (cand[0] == cur[0] and not cand[1]):
                hi[f] = cand
        elif op == "between":
            a, b = float(v[0]), float(v[1])
            if f not in lo or a > lo[f][0]:
                lo[f] = (a, True)
            if f not in hi or b < hi[f][0]:
                hi[f] = (b, True)
        elif op == "eq":
            eqs.setdefault(f, set()).add(v if not isinstance(v, (int, float)) or isinstance(v, bool) else float(v))
        elif op == "neq":
            neqs.setdefault(f, set()).add(v)
        elif op == "in":
            s = set(v)
            allowed[f] = allowed[f] & s if f in allowed else s
        elif op == "not_in":
            neqs.setdefault(f, set()).update(v)
    for f, ops in nullness.items():
        if ops == {"is_null", "is_not_null"}:
            return f"'{f}' must be both null and not null"
    for f, vals in eqs.items():
        if len(vals) > 1:
            return f"'{f}' cannot equal {sorted(map(str, vals))} at the same time"
        (only,) = vals
        if only in neqs.get(f, set()):
            return f"'{f}' must equal and not equal {only!r}"
        if f in allowed and only not in allowed[f]:
            return f"'{f}' = {only!r} is outside its allowed list"
        if isinstance(only, float):
            if f in lo and (only < lo[f][0] or (only == lo[f][0] and not lo[f][1])):
                return f"'{f}' = {only:g} is below its lower bound"
            if f in hi and (only > hi[f][0] or (only == hi[f][0] and not hi[f][1])):
                return f"'{f}' = {only:g} is above its upper bound"
    for f, s in allowed.items():
        if not s - neqs.get(f, set()):
            return f"no value of '{f}' satisfies its list conditions"
    for f in set(lo) & set(hi):
        (a, ai), (b, bi) = lo[f], hi[f]
        if a > b or (a == b and not (ai and bi)):
            return f"'{f}' cannot be above {a:g} and below {b:g}"
    return None


def _conjunctions(node: Any) -> list[list[dict[str, Any]]]:
    """Leaf-level conjunctions worth checking: every `all` group's direct leaves, recursively."""
    out: list[list[dict[str, Any]]] = []
    if isinstance(node, dict) and "all" in node:
        leaves = [c for c in node["all"] if isinstance(c, dict) and "feature" in c]
        if leaves:
            out.append(leaves)
        for c in node["all"]:
            out.extend(_conjunctions(c))
    elif isinstance(node, dict) and "any" in node:
        for c in node["any"]:
            out.extend(_conjunctions(c))
    elif isinstance(node, dict) and "not" in node:
        out.extend(_conjunctions(node["not"]))
    return out


def _is_contradiction(conditions: Any) -> str | None:
    # Only the top-level all group (and nested all groups reached through all) must hold
    # for the rule to fire; a contradiction inside one branch of an `any` only kills that branch.
    def must_hold(node: Any) -> list[dict[str, Any]]:
        if isinstance(node, dict) and "all" in node:
            leaves = []
            for c in node["all"]:
                if isinstance(c, dict) and "feature" in c:
                    leaves.append(c)
                else:
                    leaves.extend(must_hold(c))
            return leaves
        if isinstance(node, dict) and "feature" in node:
            return [node]
        return []
    return _interval_conflicts(must_hold(conditions))


def lint_rule(data: dict[str, Any]) -> tuple[RuleDefinition | None, list[LintIssue]]:
    rid = str(data.get("id", "?")) if isinstance(data, dict) else "?"
    try:
        rd = RuleDefinition.parse(data)
    except RuleSyntaxError as exc:
        code = "E_PROHIBITED" if "protected characteristic" in exc.message else "E_SYNTAX"
        return None, [LintIssue(rid, "error", code, str(exc))]
    issues: list[LintIssue] = []
    c = compile_conditions(rd.conditions)
    bad = sorted(c.features & PROHIBITED_FEATURES)
    if bad:
        issues.append(LintIssue(rid, "error", "E_PROHIBITED", f"uses protected features {bad}"))
    why = _is_contradiction(rd.conditions)
    if why:
        issues.append(LintIssue(rid, "error", "E_CONTRADICTION", f"can never fire: {why}"))
    mentioned = {n for n in check_template(rd.explanation_template) if n not in TEMPLATE_CONTEXT_FIELDS}
    unfaithful = sorted(mentioned - c.features)
    if unfaithful:
        issues.append(LintIssue(rid, "warning", "W_TEMPLATE",
                                f"explanation mentions {unfaithful}, which the rule does not test"))
    return rd, issues


def lint_rule_set(
    rules: list[dict[str, Any]],
    frame: pd.DataFrame | None = None,
    days_in_frame: float | None = None,
    max_alerts_per_day: float = 50.0,
    existing: list[dict[str, Any]] | None = None,
) -> list[LintIssue]:
    """Lint proposed rules, optionally against data and against the rules already live."""
    issues: list[LintIssue] = []
    parsed: list[RuleDefinition] = []
    for r in rules:
        rd, iss = lint_rule(r)
        issues.extend(iss)
        if rd is not None:
            parsed.append(rd)

    seen: dict[str, str] = {}
    for r in existing or []:
        try:
            seen[RuleDefinition.parse(r).logic_fingerprint()] = r["id"]
        except RuleSyntaxError:
            continue
    for rd in parsed:
        fp = rd.logic_fingerprint()
        if fp in seen and seen[fp] != rd.id:
            issues.append(LintIssue(rd.id, "error", "E_DUPLICATE", f"same logic as {seen[fp]}"))
        else:
            seen[fp] = rd.id

    if frame is not None and len(frame) and parsed:
        days = days_in_frame or max(1.0, (frame["event_ts"].max() - frame["event_ts"].min()).total_seconds() / 86400) \
            if "event_ts" in frame.columns else (days_in_frame or 1.0)
        masks: dict[str, np.ndarray] = {}
        for rd in parsed:
            m = evaluate_vector(rd.conditions, frame)
            masks[rd.id] = m
            n = int(m.sum())
            if n == 0:
                issues.append(LintIssue(rd.id, "warning", "W_NEVER_FIRES",
                                        f"matched none of {len(frame):,} transactions in the sample"))
            elif n / days > max_alerts_per_day:
                issues.append(LintIssue(rd.id, "warning", "W_ALERT_VOLUME",
                                        f"about {n / days:.0f} alerts per day, above the budget of {max_alerts_per_day:g}"))
        ids = list(masks)
        for i, a in enumerate(ids):
            for b in ids[i + 1:]:
                ma, mb = masks[a], masks[b]
                union = int((ma | mb).sum())
                if union >= 5 and int((ma & mb).sum()) / union >= 0.95:
                    issues.append(LintIssue(b, "warning", "W_NEAR_DUPLICATE",
                                            f"fires on {100 * (ma & mb).sum() / union:.0f}% the same transactions as {a}"))
    return issues


def has_errors(issues: list[LintIssue]) -> bool:
    return any(i.level == "error" for i in issues)


def feature_type(name: str) -> str | None:
    spec = FEATURE_INDEX.get(name)
    return spec.dtype if spec else None


__all__ = ["LintIssue", "lint_rule", "lint_rule_set", "has_errors", "feature_type"]
