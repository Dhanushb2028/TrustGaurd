"""Benchmark: the original rule miner vs TrustGuard Rule Intelligence, on identical data.

    python scripts/benchmark_rule_engines.py --tenant brandywine-valley-fcu [--budget 40]

Both engines see the same training window and the same labels (only what the
institution knew), and both rule sets are scored on the same later held-out window
that neither engine saw. Each rule set is scored the way it would run in production:
summed rule points against the "suspicious" band (score >= 50), and also "any rule
fires", so the comparison does not depend on the point scheme alone. Writes a JSON
report to var/benchmarks/.
"""
from __future__ import annotations

import argparse
import json
import time
from datetime import datetime, timezone
from pathlib import Path

import numpy as np

from services.common.config import get_settings
from services.common.db import Database
from services.features.offline import OfflineFeatureStore
from services.rule_engine.dsl import RuleDefinition, evaluate_vector
from services.rule_generator.backtest import metrics_for_mask, rule_set_scores
from services.rule_generator.miner import mine_rules, to_definition
from services.rule_generator.profile import load_feature_frame, load_label_history, mineable_features, shap_importance, split_train_holdout
from services.rule_generator.rule_intelligence import RuleIntelligence


def at_volume(scores: np.ndarray, lf, k: int) -> dict:
    """Recall, precision and dollars if an analyst team works exactly the k highest-scored
    transactions (ties at the cut-off counted pro rata, so integer scores are not favoured)."""
    y = lf.y.astype(bool)
    amt = lf.frame["amount"].to_numpy(dtype=float)
    k = int(min(k, (scores > 0).sum()))
    if k <= 0:
        return {"alerts": 0}
    order = np.sort(scores)[::-1]
    cut = order[k - 1]
    above = scores > cut
    tie = scores == cut
    frac = (k - int(above.sum())) / max(1, int(tie.sum()))
    tp = (above & y).sum() + frac * (tie & y).sum()
    dollars = amt[above & y].sum() + frac * amt[tie & y].sum()
    return {"alerts": k, "alerts_per_day": round(k / lf.days, 2), "true_positives": round(float(tp), 1),
            "precision": round(float(tp / k), 4), "recall": round(float(tp / max(1, y.sum())), 4),
            "fraud_dollars_caught": round(float(dollars), 2)}


def with_points(defs: list[dict], points: list[int]) -> list[dict]:
    from services.rule_generator.rule_intelligence import severity_for
    return [{**d, "score": int(p), "severity": severity_for(int(p))} for d, p in zip(defs, points) if p > 0]


def score_set(defs: list[dict], lf, volumes: dict[str, int] | None = None) -> dict:
    if not defs:
        return {"rules": 0}
    any_mask = np.zeros(len(lf), dtype=bool)
    for d in defs:
        any_mask |= evaluate_vector(d["conditions"], lf.frame)
    s = rule_set_scores(defs, lf.frame)
    from sklearn.metrics import average_precision_score
    return {"rules": len(defs),
            "score_ge_50": metrics_for_mask(s >= 50, lf),
            "any_rule_fires": metrics_for_mask(any_mask, lf),
            "ranking_average_precision": round(float(average_precision_score(lf.y, s)), 4) if lf.n_fraud else None,
            **({f"at_{name}": at_volume(s, lf, k) for name, k in volumes.items()} if volumes else {})}


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--tenant", default="brandywine-valley-fcu")
    ap.add_argument("--budget", type=float, default=40.0, help="analyst alert budget per day")
    a = ap.parse_args()
    s = get_settings()
    import psycopg
    with psycopg.connect(s.database_admin_url) as c:
        tid = str(c.execute("SELECT tenant_id FROM tenants WHERE slug = %s", (a.tenant,)).fetchone()[0])
    db = Database(s.database_url, 1, 2)
    db.open()
    frame = load_feature_frame(db, OfflineFeatureStore(s.offline_store_path), tid)
    train, holdout = split_train_holdout(frame, load_label_history(db, tid))
    db.close()

    t0 = time.perf_counter()
    shap = shap_importance(train)
    mined = mine_rules(train, mineable_features(shap), max_alerts_per_day=a.budget / 3)
    old = [to_definition(f"R-{i + 1:04d}", m) for i, m in enumerate(mined)]
    t_old = time.perf_counter() - t0

    t0 = time.perf_counter()
    eng = RuleIntelligence()
    props = eng.discover(train, a.budget)
    new = [{**p["rule"], "id": f"R-{i + 1:04d}"} for i, p in enumerate(props)]
    for d in new:
        RuleDefinition.parse(d)
    t_new = time.perf_counter() - t0
    # Same discovered rules, different ways of assigning points (no retraining).
    variants = eng.points_variants()
    # Rules dropped for 0 points under the default are not in `new`; rebuild from the full chosen set.
    full = [{**c, "id": f"R-{i + 1:04d}"} for i, c in enumerate(eng.last_rule_bodies())]

    # Ablation: the same engine with every fraud case counted equally (no dollar weighting).
    eng0 = RuleIntelligence(dollar_weight=0.0)
    flat = [{**p["rule"], "id": f"R-{i + 1:04d}"} for i, p in enumerate(eng0.discover(train, a.budget))]

    old_score = score_set(old, holdout)
    vols = {"original_miner_volume": int(old_score["score_ge_50"]["alerts"]),
            "half_budget": int(a.budget / 2 * holdout.days)}
    report = {
        "generated_at": datetime.now(timezone.utc).isoformat(), "tenant": a.tenant, "alert_budget_per_day": a.budget,
        "training_window": train.window, "holdout_window": holdout.window,
        "original_miner": {"seconds": round(t_old, 1), **score_set(old, holdout, vols)},
        "rule_intelligence": {"seconds": round(t_new, 1), **score_set(new, holdout, vols), "engine": eng.stats},
        **{f"rule_intelligence_{m}_points": score_set(with_points(full, pts), holdout, vols)
           for m, pts in variants.items() if m != eng.points_method},
        "rule_intelligence_no_dollar_weighting": score_set(flat, holdout, vols),
        "holdout_fraud_dollars": round(float(holdout.frame["amount"].to_numpy(dtype=float)[holdout.y.astype(bool)].sum()), 2),
        "rules": {"original_miner": [d["name"] for d in old], "rule_intelligence": [d["name"] for d in new]},
    }
    out = Path("var/benchmarks")
    out.mkdir(parents=True, exist_ok=True)
    path = out / f"rule-engines-{a.tenant}.json"
    path.write_text(json.dumps(report, indent=2, default=str))
    for k in [x for x in report if x.startswith(("original_miner", "rule_intelligence"))]:
        r = report[k]
        r.setdefault("seconds", 0)
        m, n = r.get("score_ge_50", {}), r.get("any_rule_fires", {})
        print(f"{k:18s} rules={r['rules']:2d}  score>=50: precision={m.get('precision')} recall={m.get('recall')} "
              f"alerts/day={m.get('alerts_per_day')} $caught={m.get('fraud_dollars_caught')} | any-rule: "
              f"precision={n.get('precision')} recall={n.get('recall')} alerts/day={n.get('alerts_per_day')} | "
              f"AP={r.get('ranking_average_precision')}  {r['seconds']}s")
        v = r.get("at_original_miner_volume", {})
        print(f"{'':18s} at the old miner's alert volume: recall={v.get('recall')} precision={v.get('precision')} "
              f"$caught={v.get('fraud_dollars_caught')}")
    print(json.dumps(report["rule_intelligence"]["engine"], indent=1))
    print("report:", path)


if __name__ == "__main__":
    main()
