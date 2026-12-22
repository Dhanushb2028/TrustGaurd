"""Benchmark the Tier 2 second opinion: TrustGuard Sentinel vs the heuristic stand-in it replaced.

Both are scored on the same held-out window (later in time than any training data).
The heuristic runs row by row, so it is scored on every confirmed fraud case plus a
random sample of legitimate transactions, reweighted to the full window; Sentinel is
scored on exactly the same rows and, separately, on the full window.

    python scripts/benchmark_second_opinion.py --tenant bench-s101
"""
from __future__ import annotations

import argparse
import json
import time
from pathlib import Path

import numpy as np
import psycopg

from services.common.config import get_settings
from services.common.db import Database
from services.features.offline import OfflineFeatureStore
from services.models.sentinel import LIKELY_FRAUD, LIKELY_LEGIT, evaluate, train_sentinel
from services.rule_generator.profile import load_feature_frame, load_label_history, split_train_holdout
from services.small_lm.second_opinion import build_input
from tests.helpers.heuristic import HeuristicSecondOpinion


def verdict_metrics(verdicts: list[str], y: np.ndarray, w: np.ndarray) -> dict:
    v = np.array(verdicts)
    out = {}
    for name in ("likely_fraud", "needs_review", "likely_legit"):
        m = v == name
        out[f"{name}_share"] = round(float(w[m].sum() / w.sum()), 5)
        out[f"{name}_fraud_cases"] = int((m & (y == 1)).sum())
        out[f"{name}_precision"] = round(float((w[m] * y[m]).sum() / w[m].sum()), 4) if m.any() else None
    out["fraud_total"] = int(y.sum())
    return out


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--tenant", required=True)
    ap.add_argument("--legit-sample", type=int, default=40000)
    a = ap.parse_args()
    s = get_settings()
    with psycopg.connect(s.database_admin_url) as c:
        tid = str(c.execute("SELECT tenant_id FROM tenants WHERE slug = %s", (a.tenant,)).fetchone()[0])
    db = Database(s.database_url, 1, 2)
    db.open()
    frame = load_feature_frame(db, OfflineFeatureStore(s.offline_store_path), tid)
    train, holdout = split_train_holdout(frame, load_label_history(db, tid))
    db.close()

    t0 = time.perf_counter()
    model = train_sentinel(train, holdout)
    t_train = time.perf_counter() - t0

    y = holdout.y.astype(int)
    rng = np.random.default_rng(1)
    legit = np.flatnonzero(y == 0)
    pick_l = rng.choice(legit, min(a.legit_sample, len(legit)), replace=False)
    rows = np.concatenate([np.flatnonzero(y == 1), pick_l])
    w = np.where(y[rows] == 1, 1.0, len(legit) / len(pick_l))
    sub = holdout.frame.iloc[rows]

    heur = HeuristicSecondOpinion()
    t0 = time.perf_counter()
    hv = []
    for rec in sub.to_dict("records"):
        feats = {k: (None if isinstance(v, float) and np.isnan(v) else v) for k, v in rec.items()}
        hv.append(heur.review(build_input(feats, [], 50, "suspicious"), 300).verdict)
    t_heur = (time.perf_counter() - t0) / len(rows) * 1e3

    t0 = time.perf_counter()
    p = model.predict_frame(sub)
    t_sent = (time.perf_counter() - t0) / len(rows) * 1e3
    sv = np.where(p >= LIKELY_FRAUD, "likely_fraud", np.where(p <= LIKELY_LEGIT, "likely_legit", "needs_review"))

    report = {
        "tenant": a.tenant, "holdout_window": holdout.window,
        "rows_scored": int(len(rows)), "legit_sample_weight": round(float(len(legit) / len(pick_l)), 3),
        "heuristic_stand_in": {"ms_per_transaction": round(t_heur, 4), **verdict_metrics(hv, y[rows], w)},
        "sentinel": {"ms_per_transaction_batch": round(t_sent, 4), "seconds_to_train": round(t_train, 1),
                     **verdict_metrics(list(sv), y[rows], w),
                     "full_holdout": model.metrics.get("holdout"), "validation": model.metrics.get("validation"),
                     "trees": model.metrics.get("trees")},
    }
    out = Path("var/benchmarks") / f"second-opinion-{a.tenant}.json"
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(report, indent=2, default=str))
    for k in ("heuristic_stand_in", "sentinel"):
        r = report[k]
        print(f"{k:20s} likely_fraud: precision {r['likely_fraud_precision']}, fraud {r['likely_fraud_fraud_cases']}/"
              f"{r['fraud_total']} | likely_legit: fraud let through {r['likely_legit_fraud_cases']}, share "
              f"{r['likely_legit_share']}")
    print("sentinel full holdout:", json.dumps(report["sentinel"]["full_holdout"]))
    print(f"wrote {out}")


if __name__ == "__main__":
    main()
