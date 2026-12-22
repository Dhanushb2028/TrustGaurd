"""TrustGuard Rule Intelligence building blocks: split translation, path merging, points, the DSL output."""
from __future__ import annotations

import math

import numpy as np
import pandas as pd

from services.rule_engine.dsl import RuleDefinition
from services.rule_engine.linter import has_errors, lint_rule_set
from services.rule_generator.backtest import LabeledFrame
from services.rule_generator.miner import Atom
from services.rule_generator.rule_intelligence import RuleIntelligence, _atom_from_split, _merge


def test_tree_splits_become_readable_conditions():
    assert _atom_from_split("transaction_type==atm", True, 0.5) == Atom("transaction_type", "neq", "atm")
    assert _atom_from_split("transaction_type==atm", False, 0.5) == Atom("transaction_type", "eq", "atm")
    assert _atom_from_split("is_new_device", False, 0.5) == Atom("is_new_device", "eq", True)
    assert _atom_from_split("is_new_device", True, 0.5) == Atom("is_new_device", "eq", False)
    assert _atom_from_split("small_amount_count_1h", False, 2.5) == Atom("small_amount_count_1h", "gte", 3.0)
    assert _atom_from_split("small_amount_count_1h", True, 2.5) == Atom("small_amount_count_1h", "lte", 2.0)
    assert _atom_from_split("amount", False, math.inf) is None
    assert _atom_from_split("not_a_feature", False, 1.0) is None
    assert Atom("transaction_type", "neq", "atm").phrase() == "not an ATM withdrawal"


def test_merge_keeps_the_tightest_bound_and_drops_contradictions():
    a = (Atom("amount", "gte", 100.0), Atom("amount", "gte", 500.0), Atom("is_new_device", "eq", True))
    assert set(_merge(list(a))) == {Atom("amount", "gte", 500.0), Atom("is_new_device", "eq", True)}
    assert _merge([Atom("amount", "gte", 500.0), Atom("amount", "lte", 100.0)]) is None
    assert _merge([Atom("is_new_device", "eq", True), Atom("is_new_device", "eq", False)]) is None


def test_points_are_anchored_to_base_rate_and_target_precision():
    ri = RuleIntelligence(target_precision=0.3)
    base = 0.002
    assert ri._points_from_precision(base, base) == 0
    assert ri._points_from_precision(0.3, base) == 50          # target precision flags on its own
    assert ri._points_from_precision(0.9, base) > 50
    assert ri._points_from_precision(0.05, base) < 50
    assert ri._points_from_precision(0.999, base) <= 95


def _frame(n=20000, seed=1):
    rng = np.random.default_rng(seed)
    ts = pd.date_range("2026-01-01", periods=n, freq="10min", tz="UTC")
    f = pd.DataFrame({"transaction_id": [f"T{i}" for i in range(n)], "member_id": [f"m{i % 700}" for i in range(n)],
                      "event_ts": ts, "amount": rng.lognormal(3.5, 0.8, n),
                      "transaction_type": rng.choice(["card_present", "card_not_present"], n),
                      "channel": "pos", "is_new_device": rng.random(n) < 0.05,
                      "amount_zscore_90d": rng.normal(0, 1, n), "small_amount_count_1h": rng.poisson(0.2, n)})
    y = np.zeros(n, dtype=np.int8)
    a = rng.random(n) < 0.01
    f.loc[a, ["is_new_device", "amount_zscore_90d"]] = [True, 6.0]
    y[a & (rng.random(n) < 0.85)] = 1
    b = (rng.random(n) < 0.01) & (f.transaction_type == "card_not_present").to_numpy()
    f.loc[b, "small_amount_count_1h"] = rng.integers(6, 15, b.sum())
    y[b & (rng.random(n) < 0.85)] = 1
    return LabeledFrame(f, y, (ts[-1] - ts[0]).total_seconds() / 86400)


def test_discovers_both_patterns_as_valid_lint_clean_rules():
    train = _frame()
    ri = RuleIntelligence()
    props = ri.discover(train, alert_budget_per_day=40)
    assert 2 <= len(props) <= ri.max_rules
    feats = set()
    for i, p in enumerate(props):
        d = RuleDefinition.parse({**p["rule"], "id": f"R-{i + 1:04d}"}).to_dict()
        assert not has_errors(lint_rule_set([d]))
        assert p["action"] == "new" and p["rationale"] and 0 < d["score"] <= 95
        feats |= {c["feature"] for c in d["conditions"]["all"]}
    assert {"small_amount_count_1h"} & feats and {"is_new_device", "amount_zscore_90d"} & feats
    st = ri.stats
    assert st["fraud_covered_in_training"] > 0.8 and st["decision_paths_extracted"] > 0
    assert st["training_alerts_per_day"] <= 40


def test_is_deterministic():
    a = RuleIntelligence().discover(_frame(), 40)
    b = RuleIntelligence().discover(_frame(), 40)
    assert [p["rule"]["conditions"] for p in a] == [p["rule"]["conditions"] for p in b]
