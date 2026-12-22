"""The TrustGuard rule DSL: declarative, typed, and incapable of running code.

A rule is plain data (YAML or JSON). Its conditions are a tree of `all`, `any`
and `not` groups whose leaves compare one cataloged feature with a literal:

    conditions:
      all:
        - {feature: transaction_type, op: eq, value: card_not_present}
        - {feature: amount_zscore_90d, op: gt, value: 3.0}
        - any:
            - {feature: is_first_time_merchant, op: eq, value: true}
            - {feature: merchant_risk_score, op: gte, value: 0.7}

Safety properties, each enforced here at compile time:

* No eval, no attribute access, no function calls. A leaf can only name a feature
  from the catalog and one of the fixed operators below.
* Every value is type-checked against the feature's catalog type, so a typo such
  as `amount gt "5O0"` is a compile error, not a rule that silently never fires.
* Regular expressions are bounded: short patterns, no backreferences, no nested
  quantifiers (the classic catastrophic-backtracking shapes), applied to at most
  256 characters, and compiled once.
* Nesting depth and leaf count are capped, so a generated rule cannot be made
  arbitrarily expensive.

Null semantics (numeric features are null when there is not enough history):
every comparison against a null value is False. `is_null` / `is_not_null` test for
it explicitly, and `not` simply negates. So `not: {amount_zscore_90d gt 3}` is True
for a brand-new member, which is what the words say.

Two evaluators are compiled from the same tree and must always agree (a
property-based test checks this): `predicate(features: dict) -> bool` for the
real-time path, and `vector(df) -> boolean Series` for backtests over history.
"""
from __future__ import annotations

import hashlib
import math
import re
from dataclasses import dataclass, field
from typing import Any, Callable

import numpy as np
import orjson
import pandas as pd

from services.features.catalog import FEATURE_INDEX

OPERATORS = (
    "eq", "neq", "gt", "gte", "lt", "lte", "in", "not_in", "between",
    "contains", "regex", "is_null", "is_not_null",
)
NUMERIC_OPS = {"gt", "gte", "lt", "lte", "between"}
STRING_OPS = {"contains", "regex"}
NO_VALUE_OPS = {"is_null", "is_not_null"}

MAX_DEPTH = 6
MAX_LEAVES = 40
MAX_LIST_VALUES = 200
MAX_REGEX_LEN = 128
REGEX_INPUT_LIMIT = 256

SEVERITIES = ("low", "medium", "high", "critical")

# Never allowed in a rule, even if a future catalog version added them by mistake:
# protected characteristics and the usual proxies for them (fair lending, ECOA/Reg B).
PROHIBITED_FEATURES = frozenset({
    "age", "date_of_birth", "birth_year", "gender", "sex", "race", "ethnicity", "national_origin",
    "nationality", "religion", "marital_status", "zip", "zip_code", "postal_code", "census_tract",
    "home_lat", "home_lon", "language", "disability",
})

# Transaction fields a template may mention besides features (display only, never in conditions).
TEMPLATE_CONTEXT_FIELDS = frozenset({"merchant_name", "merchant_city", "amount", "transaction_type", "channel"})

_NESTED_QUANTIFIER = re.compile(r"\([^)]*[+*][^)]*\)\s*[+*{]")
_BACKREF = re.compile(r"\\[1-9]|\(\?P=")


class RuleSyntaxError(ValueError):
    """A rule definition that cannot be compiled. `path` points at the bad node."""

    def __init__(self, message: str, path: str = "conditions"):
        super().__init__(f"{path}: {message}")
        self.path = path
        self.message = message


# ---------------------------------------------------------------------------
# Value checking
# ---------------------------------------------------------------------------
def _is_number(v: Any) -> bool:
    return isinstance(v, (int, float)) and not isinstance(v, bool) and math.isfinite(v)


def _check_scalar(dtype: str, v: Any, path: str) -> Any:
    if dtype == "bool":
        if not isinstance(v, bool):
            raise RuleSyntaxError(f"expected true or false, got {type(v).__name__}", path)
        return v
    if dtype in ("int", "float"):
        if not _is_number(v):
            raise RuleSyntaxError(f"expected a number, got {type(v).__name__}", path)
        return float(v)
    if not isinstance(v, str) or len(v) > 200:
        raise RuleSyntaxError("expected a string of at most 200 characters", path)
    return v


def check_regex(pattern: Any, path: str = "value") -> re.Pattern[str]:
    if not isinstance(pattern, str) or not pattern:
        raise RuleSyntaxError("regex must be a non-empty string", path)
    if len(pattern) > MAX_REGEX_LEN:
        raise RuleSyntaxError(f"regex longer than {MAX_REGEX_LEN} characters", path)
    if _BACKREF.search(pattern):
        raise RuleSyntaxError("regex backreferences are not allowed", path)
    if _NESTED_QUANTIFIER.search(pattern):
        raise RuleSyntaxError("nested quantifiers are not allowed (catastrophic backtracking risk)", path)
    try:
        return re.compile(pattern)
    except re.error as exc:
        raise RuleSyntaxError(f"invalid regex: {exc}", path) from None


# ---------------------------------------------------------------------------
# Compiled form
# ---------------------------------------------------------------------------
Predicate = Callable[[dict[str, Any]], bool]
Vector = Callable[[pd.DataFrame], pd.Series]


@dataclass(frozen=True)
class Leaf:
    feature: str
    op: str
    value: Any  # normalized (floats for numbers, tuple for lists, compiled regex for regex)
    raw_value: Any


@dataclass
class Compiled:
    predicate: Predicate
    vector: Vector
    features: frozenset[str]
    leaves: list[Leaf] = field(default_factory=list)


def _leaf(node: dict[str, Any], path: str) -> Compiled:
    extra = set(node) - {"feature", "op", "value"}
    if extra:
        raise RuleSyntaxError(f"unexpected keys {sorted(extra)}", path)
    name, op = node.get("feature"), node.get("op")
    if not isinstance(name, str):
        raise RuleSyntaxError("missing feature name", path)
    if name in PROHIBITED_FEATURES:
        raise RuleSyntaxError(f"'{name}' is a protected characteristic or proxy and cannot be used", path)
    spec = FEATURE_INDEX.get(name)
    if spec is None:
        raise RuleSyntaxError(f"unknown feature '{name}' (not in the feature catalog)", path)
    if op not in OPERATORS:
        raise RuleSyntaxError(f"unknown operator '{op}'", path)
    dtype = spec.dtype
    vpath = f"{path}.value"
    has_value = "value" in node
    raw = node.get("value")

    if op in NO_VALUE_OPS:
        if has_value and raw is not None:
            raise RuleSyntaxError(f"'{op}' takes no value", vpath)
        value: Any = None
    elif not has_value:
        raise RuleSyntaxError(f"'{op}' needs a value", vpath)
    elif op in NUMERIC_OPS:
        if dtype not in ("int", "float"):
            raise RuleSyntaxError(f"'{op}' needs a numeric feature; '{name}' is {dtype}", path)
        if op == "between":
            if not (isinstance(raw, (list, tuple)) and len(raw) == 2 and all(_is_number(x) for x in raw)):
                raise RuleSyntaxError("between needs [low, high]", vpath)
            lo, hi = float(raw[0]), float(raw[1])
            if lo > hi:
                raise RuleSyntaxError("between needs low <= high", vpath)
            value = (lo, hi)
        else:
            value = _check_scalar(dtype, raw, vpath)
    elif op in ("in", "not_in"):
        if not isinstance(raw, (list, tuple)) or not raw or len(raw) > MAX_LIST_VALUES:
            raise RuleSyntaxError(f"'{op}' needs a non-empty list of at most {MAX_LIST_VALUES} values", vpath)
        value = tuple(_check_scalar(dtype, x, f"{vpath}[{i}]") for i, x in enumerate(raw))
    elif op in STRING_OPS:
        if dtype != "str":
            raise RuleSyntaxError(f"'{op}' needs a text feature; '{name}' is {dtype}", path)
        value = check_regex(raw, vpath) if op == "regex" else _check_scalar("str", raw, vpath)
    else:  # eq / neq
        value = _check_scalar(dtype, raw, vpath)

    leaf = Leaf(name, op, value, raw)
    return Compiled(_leaf_predicate(leaf), _leaf_vector(leaf, dtype), frozenset({name}), [leaf])


def _nonnull(x: Any) -> bool:
    return x is not None and not (isinstance(x, float) and math.isnan(x))


def _leaf_predicate(leaf: Leaf) -> Predicate:
    n, op, v = leaf.feature, leaf.op, leaf.value
    if op == "is_null":
        return lambda f: not _nonnull(f.get(n))
    if op == "is_not_null":
        return lambda f: _nonnull(f.get(n))

    if op == "eq":
        test = lambda x: x == v  # noqa: E731
    elif op == "neq":
        test = lambda x: x != v  # noqa: E731
    elif op == "gt":
        test = lambda x: x > v  # noqa: E731
    elif op == "gte":
        test = lambda x: x >= v  # noqa: E731
    elif op == "lt":
        test = lambda x: x < v  # noqa: E731
    elif op == "lte":
        test = lambda x: x <= v  # noqa: E731
    elif op == "between":
        lo, hi = v
        test = lambda x: lo <= x <= hi  # noqa: E731
    elif op == "in":
        s = frozenset(v)
        test = lambda x: x in s  # noqa: E731
    elif op == "not_in":
        s = frozenset(v)
        test = lambda x: x not in s  # noqa: E731
    elif op == "contains":
        test = lambda x: isinstance(x, str) and v in x  # noqa: E731
    else:  # regex
        test = lambda x: isinstance(x, str) and v.search(x[:REGEX_INPUT_LIMIT]) is not None  # noqa: E731

    def pred(f: dict[str, Any]) -> bool:
        x = f.get(n)
        if not _nonnull(x):
            return False
        try:
            return bool(test(x))
        except TypeError:  # a value of the wrong type in a feature vector: treat as no match
            return False
    return pred


def _leaf_vector(leaf: Leaf, dtype: str) -> Vector:
    n, op, v = leaf.feature, leaf.op, leaf.value

    def col(df: pd.DataFrame) -> pd.Series:
        if n in df.columns:
            return df[n]
        return pd.Series([None] * len(df), index=df.index, dtype="object")

    def vec(df: pd.DataFrame) -> pd.Series:
        s = col(df)
        notna = s.notna()
        if op == "is_null":
            return ~notna
        if op == "is_not_null":
            return notna
        if dtype in ("int", "float") or op in NUMERIC_OPS:
            num = pd.to_numeric(s, errors="coerce")
            notna = num.notna()
            if op == "eq":
                out = num == v
            elif op == "neq":
                out = num != v
            elif op == "gt":
                out = num > v
            elif op == "gte":
                out = num >= v
            elif op == "lt":
                out = num < v
            elif op == "lte":
                out = num <= v
            elif op == "between":
                out = (num >= v[0]) & (num <= v[1])
            elif op == "in":
                out = num.isin(list(v))
            elif op == "not_in":
                out = ~num.isin(list(v))
            else:
                raise AssertionError(op)
        elif dtype == "bool":
            b = s.astype("object")
            if op == "eq":
                out = b == v
            elif op == "neq":
                out = b != v
            elif op == "in":
                out = b.isin(list(v))
            else:  # not_in
                out = ~b.isin(list(v))
        else:  # str
            st = s.astype("object")
            if op == "eq":
                out = st == v
            elif op == "neq":
                out = st != v
            elif op == "in":
                out = st.isin(list(v))
            elif op == "not_in":
                out = ~st.isin(list(v))
            elif op == "contains":
                out = st.map(lambda x: isinstance(x, str) and v in x)
            else:  # regex
                out = st.map(lambda x: isinstance(x, str) and v.search(x[:REGEX_INPUT_LIMIT]) is not None)
        return (out.astype(bool) & notna).astype(bool)
    return vec


def _group(node: Any, path: str, depth: int, counter: list[int]) -> Compiled:
    if depth > MAX_DEPTH:
        raise RuleSyntaxError(f"nesting deeper than {MAX_DEPTH} levels", path)
    if not isinstance(node, dict):
        raise RuleSyntaxError("expected a condition object", path)
    keys = set(node)
    if keys & {"all", "any", "not"}:
        if len(keys) != 1:
            raise RuleSyntaxError("a group must have exactly one of all / any / not", path)
        kind = next(iter(keys))
        body = node[kind]
        if kind == "not":
            inner = _group(body, f"{path}.not", depth + 1, counter)
            p, vf = inner.predicate, inner.vector
            return Compiled(lambda f: not p(f), lambda df: ~vf(df), inner.features, inner.leaves)
        if not isinstance(body, list) or not body:
            raise RuleSyntaxError(f"'{kind}' needs a non-empty list", f"{path}.{kind}")
        parts = [_group(c, f"{path}.{kind}[{i}]", depth + 1, counter) for i, c in enumerate(body)]
        preds = tuple(c.predicate for c in parts)
        vecs = tuple(c.vector for c in parts)
        feats = frozenset().union(*(c.features for c in parts))
        leaves = [lf for c in parts for lf in c.leaves]
        if kind == "all":
            def pa(f: dict[str, Any], preds: tuple = preds) -> bool:
                return all(p(f) for p in preds)

            def va(df: pd.DataFrame, vecs: tuple = vecs) -> pd.Series:
                out = pd.Series(True, index=df.index)
                for v in vecs:
                    out &= v(df)
                return out
            return Compiled(pa, va, feats, leaves)

        def py(f: dict[str, Any], preds: tuple = preds) -> bool:
            return any(p(f) for p in preds)

        def vy(df: pd.DataFrame, vecs: tuple = vecs) -> pd.Series:
            out = pd.Series(False, index=df.index)
            for v in vecs:
                out |= v(df)
            return out
        return Compiled(py, vy, feats, leaves)

    counter[0] += 1
    if counter[0] > MAX_LEAVES:
        raise RuleSyntaxError(f"more than {MAX_LEAVES} conditions", path)
    return _leaf(node, path)


def compile_conditions(conditions: Any) -> Compiled:
    return _group(conditions, "conditions", 1, [0])


# ---------------------------------------------------------------------------
# Whole rule definitions
# ---------------------------------------------------------------------------
_TEMPLATE_HOLE = re.compile(r"\{([a-z_][a-z0-9_]*)(?::([^{}]{0,12}))?\}")
_SAFE_FMT = re.compile(r"^[,.]?[0-9]{0,2}(\.[0-9])?[fd%]?$")
_RULE_ID = re.compile(r"^R-[0-9]{4,6}$")

RULE_KEYS = {"id", "name", "description", "severity", "score", "typology", "conditions",
             "explanation_template", "rationale"}


def check_template(template: str) -> list[str]:
    """Return the placeholder names in a template, raising on anything unsafe."""
    if not isinstance(template, str) or not template.strip() or len(template) > 600:
        raise RuleSyntaxError("explanation_template must be 1 to 600 characters", "explanation_template")
    names = []
    for m in _TEMPLATE_HOLE.finditer(template):
        name, fmt = m.group(1), m.group(2)
        if name not in FEATURE_INDEX and name not in TEMPLATE_CONTEXT_FIELDS:
            raise RuleSyntaxError(f"template mentions unknown field '{name}'", "explanation_template")
        if fmt is not None and not _SAFE_FMT.match(fmt):
            raise RuleSyntaxError(f"unsupported format '{fmt}'", "explanation_template")
        names.append(name)
    stray = _TEMPLATE_HOLE.sub("", template)
    if "{" in stray or "}" in stray:
        raise RuleSyntaxError("template has an unmatched or malformed brace", "explanation_template")
    return names


def render_template(template: str, values: dict[str, Any]) -> str:
    """Fill a checked template. Missing or null values render as 'n/a' rather than failing."""
    def sub(m: re.Match[str]) -> str:
        name, fmt = m.group(1), m.group(2)
        v = values.get(name)
        if v is None or (isinstance(v, float) and math.isnan(v)):
            return "n/a"
        if isinstance(v, bool):
            return "yes" if v else "no"
        if fmt:
            try:
                return format(float(v) if fmt[-1:] in "f%" else int(v) if fmt[-1:] == "d" else v, fmt)
            except (TypeError, ValueError):
                return str(v)
        if isinstance(v, float):
            return f"{v:,.2f}" if name == "amount" else f"{v:g}"
        return str(v)
    return _TEMPLATE_HOLE.sub(sub, template)


@dataclass
class RuleDefinition:
    id: str
    name: str
    description: str
    severity: str
    score: int
    typology: str
    conditions: dict[str, Any]
    explanation_template: str
    rationale: str = ""

    @classmethod
    def parse(cls, data: dict[str, Any]) -> "RuleDefinition":
        if not isinstance(data, dict):
            raise RuleSyntaxError("rule must be an object", "(rule)")
        missing = {"id", "name", "severity", "score", "conditions", "explanation_template"} - set(data)
        if missing:
            raise RuleSyntaxError(f"missing keys {sorted(missing)}", "(rule)")
        unknown = set(data) - RULE_KEYS - {"version", "status", "created_by", "approved_by", "approved_at", "backtest"}
        if unknown:
            raise RuleSyntaxError(f"unexpected keys {sorted(unknown)}", "(rule)")
        if not isinstance(data["id"], str) or not _RULE_ID.match(data["id"]):
            raise RuleSyntaxError("id must look like R-0042", "id")
        name = data["name"]
        if not isinstance(name, str) or not 3 <= len(name) <= 120:
            raise RuleSyntaxError("name must be 3 to 120 characters", "name")
        if data["severity"] not in SEVERITIES:
            raise RuleSyntaxError(f"severity must be one of {SEVERITIES}", "severity")
        score = data["score"]
        if not isinstance(score, int) or isinstance(score, bool) or not 1 <= score <= 100:
            raise RuleSyntaxError("score must be an integer from 1 to 100", "score")
        typology = data.get("typology") or "general"
        if not isinstance(typology, str) or not re.match(r"^[a-z][a-z0-9_]{1,40}$", typology):
            raise RuleSyntaxError("typology must be a short snake_case word", "typology")
        rd = cls(
            id=data["id"], name=name.strip(), description=str(data.get("description") or "").strip()[:1000],
            severity=data["severity"], score=score, typology=typology, conditions=data["conditions"],
            explanation_template=data["explanation_template"], rationale=str(data.get("rationale") or "")[:2000],
        )
        compile_conditions(rd.conditions)
        check_template(rd.explanation_template)
        return rd

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id, "name": self.name, "description": self.description, "severity": self.severity,
            "score": self.score, "typology": self.typology, "conditions": self.conditions,
            "explanation_template": self.explanation_template, "rationale": self.rationale,
        }

    def logic_fingerprint(self) -> str:
        """Hash of what the rule does (conditions only, order-insensitive inside groups).
        Two rules with the same fingerprint are duplicates whatever their names."""
        return hashlib.sha256(orjson.dumps(canonical_conditions(self.conditions))).hexdigest()


def canonical_conditions(node: Any) -> Any:
    if isinstance(node, dict) and len(node) == 1 and next(iter(node)) in ("all", "any"):
        k = next(iter(node))
        kids = [canonical_conditions(c) for c in node[k]]
        return {k: sorted(kids, key=lambda x: orjson.dumps(x, option=orjson.OPT_SORT_KEYS))}
    if isinstance(node, dict) and "not" in node:
        return {"not": canonical_conditions(node["not"])}
    if isinstance(node, dict):
        v = node.get("value")
        if isinstance(v, list) and node.get("op") in ("in", "not_in"):
            v = sorted(v, key=str)
        if isinstance(v, (int, float)) and not isinstance(v, bool):
            v = float(v)
        return {"feature": node.get("feature"), "op": node.get("op"), "value": v}
    return node


def evaluate_vector(conditions: dict[str, Any], df: pd.DataFrame) -> np.ndarray:
    """Boolean array: which rows of a feature frame the conditions match."""
    return compile_conditions(conditions).vector(df).to_numpy(dtype=bool)
