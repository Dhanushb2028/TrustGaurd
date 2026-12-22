"""Rule DSL, engine and linter (no database needed)."""
from __future__ import annotations

import math
import random
import time

import numpy as np
import pandas as pd
import pytest
from hypothesis import given, settings, strategies as st

from services.rule_engine.dsl import (
    RuleDefinition,
    RuleSyntaxError,
    check_template,
    compile_conditions,
    render_template,
)
from services.rule_engine.engine import RuleSet, band_for, validate_thresholds
from services.rule_engine.linter import lint_rule, lint_rule_set


def rule(rid="R-0001", score=45, conditions=None, tpl="This ${amount} purchase.", **kw):
    return {"id": rid, "name": kw.pop("name", "Test rule"), "severity": "high", "score": score,
            "typology": "card_testing", "conditions": conditions or {"all": [
                {"feature": "transaction_type", "op": "eq", "value": "card_not_present"},
                {"feature": "amount_zscore_90d", "op": "gt", "value": 3.0}]},
            "explanation_template": tpl, **kw}


# ---------------------------------------------------------------- compile-time safety
@pytest.mark.parametrize("node,fragment", [
    ({"feature": "no_such_feature", "op": "eq", "value": 1}, "unknown feature"),
    ({"feature": "amount", "op": "gt", "value": "500"}, "expected a number"),
    ({"feature": "is_new_device", "op": "eq", "value": "yes"}, "expected true or false"),
    ({"feature": "transaction_type", "op": "gt", "value": 3}, "needs a numeric feature"),
    ({"feature": "amount", "op": "regex", "value": "1+"}, "needs a text feature"),
    ({"feature": "mcc", "op": "regex", "value": "(a+)+$"}, "nested quantifiers"),
    ({"feature": "mcc", "op": "regex", "value": r"(\d)\1"}, "backreferences"),
    ({"feature": "amount", "op": "between", "value": [10, 5]}, "low <= high"),
    ({"feature": "amount", "op": "in", "value": []}, "non-empty list"),
    ({"feature": "zip_code", "op": "eq", "value": "19801"}, "protected characteristic"),
    ({"feature": "age", "op": "gte", "value": 65}, "protected characteristic"),
    ({"feature": "amount", "op": "eq"}, "needs a value"),
    ({"feature": "amount", "op": "exec", "value": 1}, "unknown operator"),
    ({"feature": "amount", "op": "eq", "value": 1, "code": "__import__('os')"}, "unexpected keys"),
    ({"all": []}, "non-empty list"),
    ({"all": [{"feature": "amount", "op": "gt", "value": 1}], "any": []}, "exactly one"),
])
def test_unsafe_or_wrong_conditions_do_not_compile(node, fragment):
    with pytest.raises(RuleSyntaxError) as e:
        compile_conditions(node)
    assert fragment in str(e.value)


def test_nesting_and_size_are_bounded():
    deep: dict = {"feature": "amount", "op": "gt", "value": 1}
    for _ in range(8):
        deep = {"not": deep}
    with pytest.raises(RuleSyntaxError, match="nesting"):
        compile_conditions(deep)
    wide = {"any": [{"feature": "amount", "op": "gt", "value": i} for i in range(41)]}
    with pytest.raises(RuleSyntaxError, match="more than 40"):
        compile_conditions(wide)


def test_templates_only_name_known_fields_with_safe_formats():
    assert check_template("This ${amount} at {merchant_name} is {amount_zscore_90d:.1f}x") == \
        ["amount", "merchant_name", "amount_zscore_90d"]
    for bad in ("{__class__}", "{amount!r}", "{amount:{x}}", "{amount.real}", "{ssn}", "unclosed {amount"):
        with pytest.raises(RuleSyntaxError):
            check_template(bad)
    assert render_template("${amount} z={amount_zscore_90d:.1f} new={is_new_device} m={merchant_risk_score}",
                           {"amount": 642.18, "amount_zscore_90d": 4.12, "is_new_device": True,
                            "merchant_risk_score": None}) == "$642.18 z=4.1 new=yes m=n/a"


def test_null_semantics():
    p = compile_conditions({"feature": "amount_zscore_90d", "op": "gt", "value": 3}).predicate
    n = compile_conditions({"not": {"feature": "amount_zscore_90d", "op": "gt", "value": 3}}).predicate
    isnull = compile_conditions({"feature": "amount_zscore_90d", "op": "is_null"}).predicate
    assert p({"amount_zscore_90d": None}) is False and n({"amount_zscore_90d": None}) is True
    assert isnull({}) and not isnull({"amount_zscore_90d": 0.0})
    assert not compile_conditions({"feature": "amount_zscore_90d", "op": "neq", "value": 3}).predicate(
        {"amount_zscore_90d": float("nan")})


# ---------------------------------------------------------------- the two evaluators agree
NUM = ["amount", "amount_zscore_90d", "txn_count_1h", "distance_from_home_km"]
BOOL = ["is_new_device", "is_first_time_merchant"]
STR = ["transaction_type", "channel", "mcc"]
STR_VALUES = {"transaction_type": ["card_present", "card_not_present", "p2p", "wire"],
              "channel": ["pos", "online", "mobile_app"], "mcc": ["5411", "5999", "6011"]}

num_value = st.one_of(st.none(), st.floats(-10, 2000, allow_nan=False), st.integers(0, 50).map(float))


@st.composite
def leaf(draw):
    kind = draw(st.sampled_from(["num", "bool", "str"]))
    if kind == "num":
        f = draw(st.sampled_from(NUM))
        op = draw(st.sampled_from(["eq", "neq", "gt", "gte", "lt", "lte", "between", "in", "not_in",
                                   "is_null", "is_not_null"]))
        if op == "between":
            a, b = sorted([draw(st.integers(0, 500)), draw(st.integers(0, 500))])
            return {"feature": f, "op": op, "value": [a, b]}
        if op in ("in", "not_in"):
            return {"feature": f, "op": op, "value": draw(st.lists(st.integers(0, 10), min_size=1, max_size=3))}
        if op in ("is_null", "is_not_null"):
            return {"feature": f, "op": op}
        return {"feature": f, "op": op, "value": draw(st.integers(0, 600))}
    if kind == "bool":
        return {"feature": draw(st.sampled_from(BOOL)), "op": draw(st.sampled_from(["eq", "neq"])),
                "value": draw(st.booleans())}
    f = draw(st.sampled_from(STR))
    op = draw(st.sampled_from(["eq", "neq", "in", "not_in", "contains", "regex", "is_null"]))
    vals = STR_VALUES[f]
    if op in ("in", "not_in"):
        return {"feature": f, "op": op, "value": draw(st.lists(st.sampled_from(vals), min_size=1, max_size=2))}
    if op == "is_null":
        return {"feature": f, "op": op}
    if op == "regex":
        return {"feature": f, "op": op, "value": draw(st.sampled_from(["^card", "5[49]", "pay$", "o"]))}
    return {"feature": f, "op": op, "value": draw(st.sampled_from(vals + ["ca", "99"]))}


tree = st.recursive(leaf(), lambda kids: st.one_of(
    st.lists(kids, min_size=1, max_size=3).map(lambda xs: {"all": xs}),
    st.lists(kids, min_size=1, max_size=3).map(lambda xs: {"any": xs}),
    kids.map(lambda x: {"not": x})), max_leaves=8)


@st.composite
def feature_rows(draw):
    rows = []
    for _ in range(draw(st.integers(1, 12))):
        r = {f: draw(num_value) for f in NUM}
        r.update({f: draw(st.booleans()) for f in BOOL})
        r.update({f: draw(st.one_of(st.none(), st.sampled_from(STR_VALUES[f]))) for f in STR})
        rows.append(r)
    return rows


@settings(max_examples=300, deadline=None)
@given(conditions=tree, rows=feature_rows())
def test_realtime_and_backtest_evaluators_always_agree(conditions, rows):
    """The property that makes backtests trustworthy: the vectorized evaluator used on history
    returns exactly what the real-time evaluator would have returned for each transaction."""
    c = compile_conditions(conditions)
    df = pd.DataFrame(rows)
    vec = c.vector(df).to_list()
    one = [c.predicate({k: (None if isinstance(v, float) and math.isnan(v) else v) for k, v in r.items()})
           for r in rows]
    assert vec == one


# ---------------------------------------------------------------- engine
def test_scores_sum_cap_band_and_shadow_never_counts():
    rows = [
        {"rule_id": "R-0001", "version": 1, "status": "active", "definition": rule("R-0001", 45)},
        {"rule_id": "R-0002", "version": 2, "status": "active", "definition": rule(
            "R-0002", 70, {"feature": "is_new_device", "op": "eq", "value": True},
            "New device for ${amount}.")},
        {"rule_id": "R-0003", "version": 1, "status": "shadow", "definition": rule(
            "R-0003", 90, {"feature": "amount", "op": "gte", "value": 100})},
        {"rule_id": "R-0004", "version": 1, "status": "retired", "definition": rule(
            "R-0004", 90, {"feature": "amount", "op": "gte", "value": 1})},
    ]
    rs = RuleSet.build("t", 7, rows)
    assert [r.rule_id for r in rs.rules] == ["R-0002", "R-0001", "R-0003"]  # retired never loads
    f = {"transaction_type": "card_not_present", "amount_zscore_90d": 4.0, "is_new_device": True, "amount": 642.18}
    res = rs.evaluate(f, {"amount": 642.18})
    assert res.score == 100 and res.band == "critical"            # 45 + 70 capped at 100
    assert {x.rule_id for x in res.fired} == {"R-0001", "R-0002"}
    assert [x.rule_id for x in res.shadow_fired] == ["R-0003"]   # logged, not scored
    assert res.fired[0].explanation == "New device for $642.18."
    res2 = rs.evaluate({**f, "is_new_device": False})
    assert res2.score == 45 and res2.band == "uncertain"


def test_bands_and_threshold_validation():
    assert [band_for(s) for s in (0, 24, 25, 49, 50, 79, 80, 100)] == \
        ["approve", "approve", "uncertain", "uncertain", "suspicious", "suspicious", "critical", "critical"]
    assert band_for(30, {"uncertain": 10, "suspicious": 30, "critical": 60}) == "suspicious"
    with pytest.raises(ValueError):
        validate_thresholds({"uncertain": 60, "suspicious": 50})


def test_rule_set_latency_500_rules_p99_under_10ms():
    """Section 5.2 target: all active rules on every transaction, p99 < 10 ms for 500 rules."""
    rnd = random.Random(1)
    feats = ["amount", "amount_zscore_90d", "txn_count_1h", "distance_from_home_km", "device_member_count",
             "payee_member_count", "small_amount_count_1h", "merchant_risk_score"]
    rows = []
    for i in range(500):
        leaves = [{"feature": rnd.choice(feats), "op": rnd.choice(["gt", "gte", "lt"]), "value": rnd.randint(1, 900)}
                  for _ in range(rnd.randint(2, 4))]
        leaves.append({"feature": "transaction_type", "op": "in", "value": ["card_not_present", "p2p"]})
        rows.append({"rule_id": f"R-{i + 1:04d}", "version": 1, "status": "active",
                     "definition": rule(f"R-{i + 1:04d}", rnd.randint(5, 40), {"all": leaves},
                                        "Amount ${amount} matched.")})
    rs = RuleSet.build("t", 1, rows)
    samples = []
    for _ in range(2000):
        f = {k: rnd.uniform(0, 1000) for k in feats}
        f["transaction_type"] = rnd.choice(["card_not_present", "p2p", "atm"])
        t0 = time.perf_counter()
        rs.evaluate(f, {"amount": f["amount"]})
        samples.append((time.perf_counter() - t0) * 1e3)
    p99 = float(np.percentile(samples, 99))
    print(f"500 rules: p50 {np.percentile(samples, 50):.3f} ms, p99 {p99:.3f} ms")
    assert p99 < 10.0


# ---------------------------------------------------------------- linter
def test_linter_finds_contradictions_duplicates_and_unfaithful_templates():
    _, issues = lint_rule(rule(conditions={"all": [
        {"feature": "amount", "op": "gt", "value": 500}, {"feature": "amount", "op": "lt", "value": 100}]}))
    assert [i.code for i in issues] == ["E_CONTRADICTION"]
    _, issues = lint_rule(rule(conditions={"all": [
        {"feature": "channel", "op": "eq", "value": "online"}, {"feature": "channel", "op": "eq", "value": "pos"}]}))
    assert issues[0].code == "E_CONTRADICTION"
    _, issues = lint_rule(rule(conditions={"all": [
        {"feature": "amount", "op": "gt", "value": 500}, {"any": [
            {"feature": "amount", "op": "lt", "value": 100}, {"feature": "is_new_device", "op": "eq", "value": True}]}]}))
    assert issues == []  # a dead branch inside `any` does not make the rule unreachable
    _, issues = lint_rule(rule(tpl="Device shared by {device_member_count} members"))
    assert issues[0].code == "W_TEMPLATE"
    _, issues = lint_rule(rule(conditions={"feature": "national_origin", "op": "eq", "value": "x"}))
    assert issues[0].code == "E_PROHIBITED"

    a = rule("R-0001")
    b = rule("R-0002", name="Same thing, reordered", conditions={"all": list(reversed(a["conditions"]["all"]))})
    issues = lint_rule_set([b], existing=[a])
    assert [i.code for i in issues] == ["E_DUPLICATE"]


def test_linter_data_checks():
    rng = np.random.default_rng(0)
    n = 3000
    df = pd.DataFrame({"event_ts": pd.date_range("2026-01-01", periods=n, freq="15min", tz="UTC"),
                       "amount": rng.uniform(1, 500, n), "transaction_type": "card_present",
                       "amount_zscore_90d": rng.normal(0, 1, n), "is_new_device": rng.random(n) < 0.3})
    never = rule("R-0001", conditions={"feature": "amount", "op": "gt", "value": 10_000})
    loud = rule("R-0002", conditions={"feature": "amount", "op": "gt", "value": 2})
    twin = rule("R-0003", conditions={"feature": "amount", "op": "gte", "value": 2.0000001})
    codes = {(i.rule_id, i.code) for i in lint_rule_set([never, loud, twin], frame=df, max_alerts_per_day=20)}
    assert ("R-0001", "W_NEVER_FIRES") in codes
    assert ("R-0002", "W_ALERT_VOLUME") in codes
    assert ("R-0003", "W_NEAR_DUPLICATE") in codes


def test_rule_definition_validation():
    with pytest.raises(RuleSyntaxError, match="score"):
        RuleDefinition.parse(rule(score=0))
    with pytest.raises(RuleSyntaxError, match="id must"):
        RuleDefinition.parse(rule(rid="42"))
    with pytest.raises(RuleSyntaxError, match="unexpected keys"):
        RuleDefinition.parse({**rule(), "python": "x"})
    a, b = RuleDefinition.parse(rule()), RuleDefinition.parse(rule(name="Renamed"))
    assert a.logic_fingerprint() == b.logic_fingerprint()
