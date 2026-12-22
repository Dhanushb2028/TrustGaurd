"""TrustGuard Rule Intelligence: the in-house model that writes fraud rules.

This replaces any outside AI service. It learns from one institution's own
transactions and confirmed fraud, and produces rules an analyst can read, test and
approve. Nothing leaves TrustGuard's infrastructure.

Pipeline (each stage is measured and recorded in the generation run):

  1. Teacher model. A gradient-boosted tree ensemble (LightGBM), early-stopped on a
     later slice of the training window by average precision. It is the strongest
     pattern-finder in the system and is never used directly for decisions: its job
     is to discover which combinations of behaviour separate fraud here.

  2. Path extraction. Every decision path in every tree, and every prefix of it up to
     four conditions, is a candidate rule. Tree splits translate exactly into DSL
     conditions because the teacher was trained on the same named features the rule
     engine uses. Thresholds are rounded to numbers an analyst would write.

  3. Beam search. The best candidates are refined by adding one condition at a time
     from a pool of high-lift conditions, keeping a refinement only when the
     conservative (Wilson lower bound) precision improves.

  4. Stability test. The training window is cut into three periods. A rule must catch
     confirmed fraud in at least two of them and keep at least 40% of its overall
     precision in every period where it fires enough to judge. Patterns that only
     existed for a week are dropped: they would decay the day they went live.

  5. Rule-set selection and points. Rules are chosen greedily for the most newly
     covered fraud value per alert, inside the institution's daily alert budget, with
     near-duplicates excluded. A fraud case's value blends "one case" with its dollars
     relative to the average case (dollar_weight, default 0.5), and the teacher model is
     weighted the same way, so a handful of large wire or P2P frauds is not drowned out
     by many small card frauds. Each rule's points come from its own conservative
     precision on a log-odds scale anchored to this institution: as good as the base
     fraud rate earns 0, as good as the institution's target precision earns 50 (the
     "suspicious" band), so any rule at or above target can flag on its own and weaker
     rules count in combination. A jointly learned alternative (logistic regression over
     which rules fire, points_method="joint") is compared in the benchmark report.

Output is the same proposal format as before, so linting, holdout backtests, the
approval queue and the database guarantees are unchanged: nothing goes live until a
senior analyst or admin approves it.
"""
from __future__ import annotations

import json
import math
import time
from dataclasses import dataclass, field
from typing import Any

import numpy as np

from services.features.catalog import FEATURE_INDEX
from services.models.matrix import column_names, design_matrix
from services.rule_generator.backtest import LabeledFrame, metrics_for_mask
from services.rule_generator.miner import (
    CATEGORICAL_PHRASE,
    NOT_MINED,
    PHRASES,
    Atom,
    nice_number,
    typology_for,
    wilson_lower,
)

ENGINE_NAME = "trustguard-rule-intelligence"
ENGINE_VERSION = "1.0"
MAX_DEPTH = 4


from services.rule_generator.generators import GenerationResult  # noqa: E402  (re-exported)


@dataclass
class Candidate:
    """A candidate rule. It stores only the row numbers it matches (at most the alert
    budget), not a full-length mask, so memory stays small on large institutions."""
    atoms: tuple[Atom, ...]
    idx: np.ndarray        # sorted row numbers where the rule fires
    tp: int
    n: int
    lb: float
    size: int = 0          # rows in the frame

    @property
    def mask(self) -> np.ndarray:
        m = np.zeros(self.size, dtype=bool)
        m[self.idx] = True
        return m

    @property
    def precision(self) -> float:
        return self.tp / self.n if self.n else 0.0

    def key(self) -> frozenset:
        return frozenset((a.feature, a.op, str(a.value)) for a in self.atoms)


# ---------------------------------------------------------------------------
# 1. Teacher
# ---------------------------------------------------------------------------
def fraud_value(train: LabeledFrame, dollar_weight: float) -> np.ndarray:
    """What each confirmed fraud case is worth to the search: a blend of "one case" and
    "its dollars relative to the average fraud case". 0 for legitimate transactions."""
    y = train.y.astype(bool)
    amt = np.nan_to_num(train.frame["amount"].to_numpy(dtype=float), nan=0.0)
    mean = float(amt[y].mean()) if y.any() and amt[y].mean() > 0 else 1.0
    return np.where(y, (1.0 - dollar_weight) + dollar_weight * amt / mean, 0.0)


def train_teacher(train: LabeledFrame, names: list[str], seed: int = 7, max_rows: int = 120_000,
                  value: np.ndarray | None = None) -> tuple[Any, dict]:
    import lightgbm as lgb

    f, y = train.frame, train.y.astype(int)
    order = np.argsort(f["event_ts"].to_numpy())
    f, y = f.iloc[order].reset_index(drop=True), y[order]
    v = value[order] if value is not None else y.astype(float)
    cut = int(len(f) * 0.8)
    fit_idx, val_idx = np.arange(cut), np.arange(cut, len(f))
    weight = np.ones(cut, dtype=np.float32)
    neg = fit_idx[y[fit_idx] == 0]
    if len(fit_idx) > max_rows and len(neg):
        rng = np.random.default_rng(seed)
        keep_neg = rng.choice(neg, max(1, max_rows - int(y[fit_idx].sum())), replace=False)
        rate = len(keep_neg) / len(neg)
        fit_idx = np.sort(np.concatenate([fit_idx[y[fit_idx] == 1], keep_neg]))
        weight = np.where(y[fit_idx] == 0, 1.0 / rate, 1.0).astype(np.float32)
    # Fraud cases weigh by their value (mean 1), so high-dollar patterns are not drowned out.
    weight = np.where(y[fit_idx] == 1, np.maximum(v[fit_idx], 0.05), weight).astype(np.float32)
    X = design_matrix(f, names)
    dfit = lgb.Dataset(X[fit_idx], y[fit_idx], weight=weight, feature_name=names, free_raw_data=False)
    dval = lgb.Dataset(X[val_idx], y[val_idx], feature_name=names, reference=dfit)
    params = {"objective": "binary", "learning_rate": 0.05, "num_leaves": 31, "max_depth": 6,
              "min_data_in_leaf": 25, "feature_fraction": 0.85, "bagging_fraction": 0.85, "bagging_freq": 1,
              "lambda_l2": 1.0, "metric": "average_precision", "num_threads": 2, "seed": seed,
              "deterministic": True, "verbose": -1}
    has_val_pos = y[val_idx].sum() >= 3
    booster = lgb.train(params, dfit, num_boost_round=600,
                        valid_sets=[dval] if has_val_pos else None,
                        callbacks=[lgb.early_stopping(60, verbose=False)] if has_val_pos else None)
    best = booster.best_iteration or booster.current_iteration()
    from sklearn.metrics import average_precision_score
    val_ap = float(average_precision_score(y[val_idx], booster.predict(X[val_idx], num_iteration=best))) \
        if has_val_pos else None
    return booster, {"trees": int(best), "validation_average_precision": round(val_ap, 4) if val_ap is not None else None,
                     "training_rows": int(len(fit_idx)), "features": len(names)}


# ---------------------------------------------------------------------------
# 2. Path extraction
# ---------------------------------------------------------------------------
def _atom_from_split(name: str, left: bool, threshold: float) -> Atom | None:
    """Translate one tree split (going left = value <= threshold) into a rule condition."""
    if "==" in name:
        feat, val = name.split("==", 1)
        if feat in NOT_MINED:
            return None
        return Atom(feat, "neq" if left else "eq", val)   # one-hot: <= 0.5 means "not this value"
    if name not in FEATURE_INDEX or name in NOT_MINED:
        return None
    dtype = FEATURE_INDEX[name].dtype
    if dtype == "bool":
        return Atom(name, "eq", not left)
    t = float(threshold)
    if not math.isfinite(t):
        return None
    if dtype == "int":                 # exact on integers: x <= 2.5 is x <= 2, x > 2.5 is x >= 3
        return Atom(name, "lte", float(math.floor(t))) if left else Atom(name, "gte", float(math.floor(t) + 1))
    return Atom(name, "lte" if left else "gte", nice_number(t))


def _merge(atoms: list[Atom]) -> tuple[Atom, ...] | None:
    """Keep the tightest condition per feature and direction; drop contradictory paths."""
    by: dict[tuple[str, str], Atom] = {}
    for a in atoms:
        k = (a.feature, a.op)
        cur = by.get(k)
        if cur is None:
            by[k] = a
        elif a.op == "gte":
            by[k] = a if a.value > cur.value else cur
        elif a.op == "lte":
            by[k] = a if a.value < cur.value else cur
        elif a.op == "eq" and a.value != cur.value:
            return None
        elif a.op == "neq":
            by[(a.feature, f"neq:{a.value}")] = a
    lo, hi = {}, {}
    for (f, op), a in by.items():
        if op == "gte":
            lo[f] = a.value
        if op == "lte":
            hi[f] = a.value
    if any(f in hi and lo[f] > hi[f] for f in lo):
        return None
    eqs = {a.feature for a in by.values() if a.op == "eq"}
    out = tuple(a for a in by.values() if not (a.op == "neq" and a.feature in eqs))
    return tuple(sorted(out, key=lambda a: (a.feature, a.op, str(a.value)))) if out else None


def extract_paths(booster: Any, names: list[str], max_depth: int = MAX_DEPTH) -> set[tuple[Atom, ...]]:
    model = booster.dump_model(num_iteration=booster.best_iteration or None)
    found: set[tuple[Atom, ...]] = set()

    def walk(node: dict[str, Any], path: list[Atom]) -> None:
        if "split_index" not in node:
            return
        name = names[node["split_feature"]]
        thr = node["threshold"] if not isinstance(node["threshold"], str) else float("nan")
        for child, left in ((node["left_child"], True), (node["right_child"], False)):
            a = _atom_from_split(name, left, thr)
            nxt = path + [a] if a is not None else path
            if a is not None and len(nxt) <= max_depth:
                m = _merge(nxt)
                if m:
                    found.add(m)
            if len(nxt) < max_depth:
                walk(child, nxt)
    for t in model["tree_info"]:
        walk(t["tree_structure"], [])
    return found


# ---------------------------------------------------------------------------
# Evaluation helpers
# ---------------------------------------------------------------------------
class MaskCache:
    """Least-recently-used cache of single-condition masks, bounded in bytes."""

    def __init__(self, lf: LabeledFrame, max_bytes: int = 600_000_000):
        from collections import OrderedDict
        self.lf = lf
        self._c: OrderedDict[Atom, np.ndarray] = OrderedDict()
        self._max = max(16, max_bytes // max(1, len(lf)))

    def atom(self, a: Atom) -> np.ndarray:
        m = self._c.get(a)
        if m is None:
            m = a.mask(self.lf.frame) if a.feature in self.lf.frame.columns else np.zeros(len(self.lf), dtype=bool)
            self._c[a] = m
            if len(self._c) > self._max:
                self._c.popitem(last=False)
        else:
            self._c.move_to_end(a)
        return m

    def conj(self, atoms: tuple[Atom, ...]) -> np.ndarray:
        m = self.atom(atoms[0]).copy()
        for a in atoms[1:]:
            m &= self.atom(a)
        return m


def _candidate(atoms: tuple[Atom, ...], cache: MaskCache, y: np.ndarray, max_n: float | None = None) -> Candidate:
    m = cache.conj(atoms)
    n = int(m.sum())
    if max_n is not None and n > max_n:      # over budget: never selectable, keep no rows
        return Candidate(atoms, np.zeros(0, dtype=np.int32), int((m & y).sum()), n, 0.0, len(m))
    idx = np.flatnonzero(m).astype(np.int32)
    tp = int(y[idx].sum())
    return Candidate(atoms, idx, tp, n, wilson_lower(tp, n), len(m))


def _jaccard(a: Candidate, b: Candidate) -> float:
    inter = int(np.intersect1d(a.idx, b.idx, assume_unique=True).size)
    return inter / max(1, a.n + b.n - inter)


def _signature(atoms: tuple[Atom, ...]) -> str:
    key = frozenset((a.feature, a.op, str(float(a.value)) if isinstance(a.value, (int, float))
                     and not isinstance(a.value, bool) else str(a.value)) for a in atoms)
    return str(sorted(key))


# ---------------------------------------------------------------------------
# The engine
# ---------------------------------------------------------------------------
@dataclass
class RuleIntelligence:
    max_rules: int = 14
    min_fraud: int = 6
    beam_width: int = 50
    pool_size: int = 120
    target_precision: float = 0.3
    seed: int = 7
    points_method: str = "precision"   # precision (default) | joint; see _points_from_precision
    dollar_weight: float = 0.5         # 0: every fraud case counts the same; 1: weigh purely by dollars
    stats: dict[str, Any] = field(default_factory=dict)

    # ------------------------------------------------------------------ public
    def discover(self, train: LabeledFrame, alert_budget_per_day: float,
                 uncovered: np.ndarray | None = None, exclude: set[str] | None = None,
                 max_rules: int | None = None) -> list[dict[str, Any]]:
        """Return proposal dicts ("new" rules) learned from the training window."""
        t0 = time.perf_counter()
        y = train.y.astype(bool)
        if int(y.sum()) < self.min_fraud:
            return []
        names = column_names(exclude=NOT_MINED)
        value = fraud_value(train, self.dollar_weight)
        booster, teacher = train_teacher(train, names, self.seed, value=value)
        t1 = time.perf_counter()
        paths = extract_paths(booster, names)
        t2 = time.perf_counter()

        cache = MaskCache(train)
        budget_alerts = alert_budget_per_day * train.days
        exclude = exclude or set()
        cands: dict[frozenset, Candidate] = {}
        for p in paths:
            c = _candidate(p, cache, y, budget_alerts)
            if c.tp >= self.min_fraud and c.n <= budget_alerts and _signature(p) not in exclude:
                cands[c.key()] = c
        evaluated = len(paths)

        # Condition pool for refinement: single conditions with the highest lift.
        base = max(float(y.mean()), 1e-6)
        singles: dict[Atom, float] = {}
        for p in paths:
            for a in p:
                if a not in singles:
                    m = cache.atom(a)
                    s = int(m.sum())
                    singles[a] = (float((m & y).sum()) / s / base) if s >= 20 and m.mean() <= 0.5 else 0.0
        pool = [a for a, _ in sorted(singles.items(), key=lambda kv: -kv[1])[: self.pool_size] if _ > 1.5]

        # 3. Beam search refinement.
        beam = sorted(cands.values(), key=lambda c: -c.lb)[: self.beam_width]
        refined = 0
        for _ in range(2):
            nxt: list[Candidate] = []
            for c in beam:
                if len(c.atoms) >= MAX_DEPTH:
                    continue
                for a in pool:
                    if any(x.feature == a.feature for x in c.atoms):
                        continue
                    merged = _merge(list(c.atoms) + [a])
                    if not merged:
                        continue
                    k = frozenset((x.feature, x.op, str(x.value)) for x in merged)
                    if k in cands:
                        continue
                    sub = c.idx[cache.atom(a)[c.idx]]
                    n = int(sub.size)
                    tp = int(y[sub].sum())
                    if tp < self.min_fraud:
                        continue
                    lb = wilson_lower(tp, n)
                    if lb > c.lb * 1.05 and _signature(merged) not in exclude:
                        cand = Candidate(merged, sub, tp, n, lb, c.size)
                        cands[k] = cand
                        nxt.append(cand)
                        refined += 1
                evaluated += len(pool)
            beam = sorted(nxt, key=lambda c: -c.lb)[: self.beam_width]
            if not beam:
                break
        t3 = time.perf_counter()

        # 4. Stability across three periods of the training window.
        ts = train.frame["event_ts"].astype("int64").to_numpy()
        edges = np.quantile(ts, [0, 1 / 3, 2 / 3, 1])
        period = np.clip(np.searchsorted(edges[1:-1], ts, side="right"), 0, 2)
        stable: list[Candidate] = []
        unstable = 0
        for c in sorted(cands.values(), key=lambda c: -c.lb)[:1500]:
            fires_on_fraud, ok = 0, True
            for p in range(3):
                rows = c.idx[period[c.idx] == p]
                n_p, tp_p = int(rows.size), int(y[rows].sum())
                fires_on_fraud += tp_p > 0
                if n_p >= 8 and tp_p / n_p < 0.4 * c.precision:
                    ok = False
            if ok and fires_on_fraud >= 2:
                stable.append(c)
            else:
                unstable += 1

        # 5. Set selection under the alert budget.
        remaining = y.copy() if uncovered is None else (y & uncovered)
        union = np.zeros(len(train), dtype=bool)
        chosen: list[Candidate] = []
        limit = max_rules or self.max_rules
        while len(chosen) < limit:
            best, best_gain = None, 0.0
            union_n = int(union.sum())
            for c in stable:
                rem = remaining[c.idx]
                new_tp = int(rem.sum())
                if new_tp < max(3, self.min_fraud // 2):
                    continue
                if union_n + int((~union[c.idx]).sum()) > budget_alerts:
                    continue
                if any(_jaccard(c, s) > 0.8 for s in chosen):
                    continue
                gain = float(value[c.idx[rem]].sum()) * c.lb
                if gain > best_gain:
                    best, best_gain = c, gain
            if best is None:
                break
            chosen.append(best)
            union[best.idx] = True
            remaining[best.idx] = False

        self._last = (chosen, y, budget_alerts)
        points = (self._learn_points(chosen, y) if self.points_method == "joint"
                  else [self._points_from_precision(c.lb, float(y.mean())) for c in chosen])
        teacher_p = booster.predict(design_matrix(train.frame, names), num_iteration=booster.best_iteration or None)
        top = teacher_p >= np.quantile(teacher_p, 0.99)
        fidelity = float((union & top).sum() / max(1, top.sum()))
        t4 = time.perf_counter()

        self.stats = {
            "engine": f"{ENGINE_NAME} {ENGINE_VERSION}", "teacher": teacher,
            "decision_paths_extracted": len(paths), "candidate_rules_evaluated": evaluated,
            "candidates_meeting_minimums": len(cands), "refinements_kept": refined,
            "dropped_as_unstable": unstable, "rules_selected": len(chosen),
            "fraud_covered_in_training": round(float((union & y).sum() / max(1, y.sum())), 4),
            "training_alerts_per_day": round(float(union.sum()) / train.days, 2),
            "teacher_top1pct_captured_by_rules": round(fidelity, 4),
            "seconds": {"teacher": round(t1 - t0, 1), "paths": round(t2 - t1, 1), "search": round(t3 - t2, 1),
                        "selection": round(t4 - t3, 1)},
        }
        out = []
        self._bodies = []
        for c, pts in zip(chosen, points):
            teacher_mean = float(teacher_p[c.idx].mean()) if c.n else 0.0
            prop = self._proposal(c, max(1, pts), train, teacher_mean)
            self._bodies.append(prop["rule"])
            if pts > 0:
                out.append(prop)
        return out

    def last_rule_bodies(self) -> list[dict[str, Any]]:
        """Every rule chosen in the last discover() call, including any given 0 points."""
        return list(self._bodies)

    # ------------------------------------------------------------------ learned points
    def _learn_points(self, chosen: list[Candidate], y: np.ndarray) -> list[int]:
        if not chosen:
            return []
        from sklearn.linear_model import LogisticRegression

        X = np.stack([c.mask for c in chosen], axis=1).astype(np.float32)
        lr = LogisticRegression(C=1.0, max_iter=500)
        lr.fit(X, y.astype(int))
        beta, b = lr.coef_[0], float(lr.intercept_[0])
        logit = math.log(self.target_precision / (1 - self.target_precision))
        k = 50.0 / max(0.5, logit - b)     # score 50 == the target-precision point
        return [int(np.clip(round(k * bi), 0, 100)) if bi > 0 else 0 for bi in beta]

    def points_variants(self) -> dict[str, list[int]]:
        """Points for the last discovered rule set under each method (for benchmarking)."""
        chosen, y, budget_alerts = self._last
        return {"joint": self._learn_points(chosen, y),
                "precision": [self._points_from_precision(c.lb, float(y.mean())) for c in chosen]}

    def _points_from_precision(self, lb: float, base: float) -> int:
        """Points on a log-odds scale anchored to the institution's own numbers: a rule that is
        right as often as the overall fraud rate earns 0, one right at the target precision earns
        50, so any rule at or above target can flag a transaction by itself and weaker rules
        contribute in combination."""
        def logit(p: float) -> float:
            p = min(max(p, 1e-6), 1 - 1e-6)
            return math.log(p / (1 - p))
        lo, mid = logit(max(base, 1e-5)), logit(self.target_precision)
        pts = 50.0 * (logit(lb) - lo) / max(0.5, mid - lo)
        return int(np.clip(round(pts), 0, 95))

    # ------------------------------------------------------------------ writing
    def _proposal(self, c: Candidate, points: int, train: LabeledFrame, teacher_mean: float) -> dict[str, Any]:
        atoms = list(c.atoms)
        phrases = [a.phrase() for a in atoms]
        kinds = set(CATEGORICAL_PHRASE["transaction_type"].values())
        order = sorted(range(len(atoms)), key=lambda i: (0 if phrases[i] in kinds else 1 if atoms[i].op != "neq" else 2))
        atoms, phrases = [atoms[i] for i in order], [phrases[i] for i in order]
        parts = [p[5:] if p.startswith("with ") else p for p in phrases]
        name = parts[0][0].upper() + parts[0][1:]
        if len(parts) == 2:
            name += " and " + parts[1]
        elif len(parts) > 2:
            name += ", " + ", ".join(parts[1:-1]) + " and " + parts[-1]
        tpl_parts = [PHRASES[a.feature]["tpl"] for a in atoms
                     if a.feature in PHRASES and "tpl" in PHRASES[a.feature] and a.op != "neq"
                     and not (a.op == "eq" and a.value is False)]
        kind = next((CATEGORICAL_PHRASE["transaction_type"].get(a.value) for a in atoms
                     if a.feature == "transaction_type" and a.op == "eq"), None)
        noun = (kind[3:] if kind and kind.startswith("an ") else kind[2:] if kind and kind.startswith("a ") else "transaction")
        template = f"This ${{amount}} {noun}" + (" was " + ", ".join(tpl_parts) if tpl_parts else " matched this pattern") + "."
        severity = severity_for(points)
        rationale = (
            f"Learned from this institution's own confirmed fraud. In the training window it matched {c.n} "
            f"transactions, {round(c.precision * 100)}% of them confirmed fraud (conservative estimate "
            f"{round(c.lb * 100)}%), and it held up in at least two of three separate time periods. TrustGuard's "
            f"teacher model rated the matching transactions {round(teacher_mean * 100)}% likely to be fraud on "
            f"average. Its weight of {points} points was learned from how often it is right, alone and together with "
            "the other rules, scaled to this institution's target precision. Legitimate activity that can look like this: "
            + _benign_note(atoms) + "."
        )
        return {
            "action": "new",
            "rule": {"name": name[:120] if len(name) >= 3 else "Learned pattern", "description": "Flags " + "; ".join(phrases) + ".",
                     "severity": severity, "score": max(1, points), "typology": typology_for({a.feature for a in atoms}),
                     "conditions": {"all": [a.node() for a in atoms]}, "explanation_template": template},
            "rationale": rationale,
            "expected_precision": round(c.lb, 3),
            "expected_alerts_per_day": round(c.n / train.days, 2),
        }

    # ------------------------------------------------------------------ reviewing live rules
    def review_live(self, live: list[dict[str, Any]], train: LabeledFrame) -> list[dict[str, Any]]:
        """Retire rules no better than chance; tighten weak ones when a measured refinement exists."""
        from services.rule_engine.dsl import evaluate_vector

        y = train.y.astype(bool)
        base = max(float(y.mean()), 1e-6)
        cache = MaskCache(train)
        out: list[dict[str, Any]] = []
        for r in live:
            if r["status"] != "active":
                continue
            d = r["definition"]
            mask = evaluate_vector(d["conditions"], train.frame)
            m = metrics_for_mask(mask, train)
            prec = m["precision"] or 0.0
            if m["alerts"] >= 15 and prec <= base * 1.5:
                out.append({"action": "retire", "rule_id": r["rule_id"], "rationale": (
                    f"In the training window this rule raised {m['alerts']} alerts, of which {m['true_positives']} were "
                    f"confirmed fraud ({prec * 100:.1f}%). That is no better than the overall fraud rate "
                    f"({base * 100:.2f}%), so it adds analyst work without improving detection.")})
                continue
            if prec >= 0.15 or m["alerts"] < 10:
                continue
            leaves = d["conditions"].get("all", []) if isinstance(d["conditions"], dict) else []
            best = None
            for a in self._pool_for(train, cache):
                if any(isinstance(x, dict) and x.get("feature") == a.feature for x in leaves):
                    continue
                nm = mask & cache.atom(a)
                tp, n = int((nm & y).sum()), int(nm.sum())
                if tp >= max(3, int(0.6 * m["true_positives"])) and wilson_lower(tp, n) > wilson_lower(m["true_positives"], m["alerts"]) * 1.3:
                    if best is None or wilson_lower(tp, n) > best[1]:
                        best = (a, wilson_lower(tp, n), tp, n)
            if best:
                a, lb, tp, n = best
                rule = {k: v for k, v in d.items() if k not in ("id", "rationale")}
                rule["conditions"] = {"all": [x for x in leaves] + [a.node()]}
                out.append({"action": "modify", "rule_id": r["rule_id"], "rule": rule, "expected_precision": round(lb, 3),
                            "rationale": (f"Adding the condition '{a.phrase()}' keeps {tp} of {m['true_positives']} confirmed "
                                          f"fraud cases while cutting alerts from {m['alerts']} to {n} in the training "
                                          f"window, raising precision from {prec * 100:.0f}% to {tp / n * 100:.0f}%.")})
        return out

    def _pool_for(self, train: LabeledFrame, cache: MaskCache) -> list[Atom]:
        from services.rule_generator.miner import candidate_atoms
        return candidate_atoms(train, [n for n in FEATURE_INDEX if n not in NOT_MINED])[:80]


def severity_for(points: int) -> str:
    return "critical" if points >= 80 else "high" if points >= 50 else "medium" if points >= 25 else "low"


def _benign_note(atoms: list[Atom]) -> str:
    feats = {a.feature for a in atoms}
    notes = []
    if feats & {"distance_from_home_km", "implied_speed_kmh", "is_impossible_travel"}:
        notes.append("members travelling")
    if feats & {"is_new_device", "device_age_days"}:
        notes.append("a member with a new phone")
    if feats & {"is_new_payee", "payee_global_age_days", "payee_age_days"}:
        notes.append("paying someone new, such as a contractor or landlord")
    if feats & {"amount", "amount_zscore_90d", "amount_ratio_avg_90d", "amount_zscore_mcc_90d"}:
        notes.append("a planned large purchase")
    if feats & {"profile_changed_72h", "password_reset_72h", "email_changed_72h", "phone_changed_72h"}:
        notes.append("a member updating their own contact details")
    if feats & {"small_amount_count_1h", "cnp_txn_count_10m", "txn_count_1h"}:
        notes.append("subscriptions renewing or app-store purchases in a row")
    return ", ".join(notes[:3]) if notes else "unusual but genuine activity; check the sample false positives"


def analysis_report(stats: dict[str, Any], profile: dict[str, Any]) -> str:
    return json.dumps({"engine": stats, "data_profile": profile}, indent=2, default=str)
