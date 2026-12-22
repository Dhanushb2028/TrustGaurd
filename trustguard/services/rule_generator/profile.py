"""Data assembly and the data profile sent to the rule-generation model.

Classical ML runs first and keeps the language model grounded in real statistics:

  * a LightGBM model on point-in-time features, scored with TreeSHAP (LightGBM's
    built-in pred_contrib), gives the features that actually separate fraud here;
  * an isolation forest (unsupervised) scores how many transactions look anomalous
    that the labels never caught, which tells the model how much unlabeled risk
    exists;
  * the deterministic miner (miner.py) supplies candidate rules with measured
    precision, recall and alert volume.

The profile contains aggregates only: counts, rates, quantiles, feature names,
candidate rule logic. It never contains a member, account, token, merchant name,
IP address or any single transaction. `services.common.redaction.assert_no_pii`
is run on the serialized profile before it can be sent anywhere.
"""
from __future__ import annotations

import itertools
from collections import Counter
from datetime import datetime, timedelta, timezone
from typing import Any

import numpy as np
import orjson
import pandas as pd

from services.common.db import Database
from services.common.redaction import assert_no_pii
from services.features.catalog import FEATURE_INDEX, FEATURES
from services.features.offline import OfflineFeatureStore, training_labels
from services.rule_generator.backtest import LabeledFrame, metrics_for_mask
from services.rule_generator.miner import NOT_MINED, mine_rules

NUMERIC = [f.name for f in FEATURES if f.dtype in ("int", "float")]
BOOLS = [f.name for f in FEATURES if f.dtype == "bool"]
CATS = [f.name for f in FEATURES if f.dtype == "str"]


def load_label_history(db: Database, tenant_id: str) -> pd.DataFrame:
    with db.tenant_tx(tenant_id) as conn:
        rows = conn.execute(
            "SELECT transaction_id, label, coalesce(label_ts, ingested_at) AS available_at, label_ts AS labeled_at "
            "FROM transactions WHERE tenant_id = %s AND label <> 'unknown'", (tenant_id,)).fetchall()
    return pd.DataFrame(rows, columns=["transaction_id", "label", "available_at", "labeled_at"])


def load_online_features(db: Database, tenant_id: str, since: datetime | None = None) -> pd.DataFrame:
    """Feature vectors recorded by the real-time path (not in the offline store yet)."""
    q = ("SELECT f.transaction_id, t.member_id, t.ts AS event_ts, f.features FROM transaction_features f "
         "JOIN transactions t USING (tenant_id, transaction_id) WHERE f.tenant_id = %s")
    args: list[Any] = [tenant_id]
    if since is not None:
        q += " AND t.ts >= %s"
        args.append(since)
    with db.tenant_tx(tenant_id) as conn:
        rows = conn.execute(q, args).fetchall()
    if not rows:
        return pd.DataFrame()
    feats = pd.DataFrame([r["features"] for r in rows])
    base = pd.DataFrame({"transaction_id": [r["transaction_id"] for r in rows],
                         "member_id": [r["member_id"] for r in rows],
                         "event_ts": pd.to_datetime([r["event_ts"] for r in rows], utc=True)})
    return pd.concat([base, feats.drop(columns=[c for c in ("transaction_id", "member_id") if c in feats.columns])],
                     axis=1)


def load_feature_frame(db: Database, offline: OfflineFeatureStore, tenant_id: str) -> pd.DataFrame:
    hist = offline.read(tenant_id)
    live = load_online_features(db, tenant_id)
    if len(live):
        live = live[~live["transaction_id"].isin(hist["transaction_id"])] if len(hist) else live
        frame = pd.concat([hist, live], ignore_index=True) if len(hist) else live
    else:
        frame = hist
    if len(frame):
        frame = frame.sort_values("event_ts").reset_index(drop=True)
    for b in BOOLS:
        if b in frame.columns:
            frame[b] = frame[b].astype("boolean").fillna(False).astype(bool)
    return frame


def split_train_holdout(frame: pd.DataFrame, labels: pd.DataFrame, as_of: datetime | None = None,
                        holdout_fraction: float = 0.3, maturity_days: int = 21) -> tuple[LabeledFrame, LabeledFrame]:
    """Time-based split (never random: random splits leak future behaviour into training).
    Labels are those known at `as_of`; unlabeled transactions count as legitimate only once
    they are `maturity_days` old."""
    if not len(frame):
        empty = LabeledFrame(frame, np.zeros(0, dtype=np.int8), 1.0)
        return empty, empty
    as_of = as_of or frame["event_ts"].max().to_pydatetime() + timedelta(seconds=1)
    y = training_labels(frame, labels, as_of, maturity_days=maturity_days)
    t0, t1 = frame["event_ts"].min(), frame["event_ts"].max()
    cut = t0 + (t1 - t0) * (1 - holdout_fraction)
    tr = (frame["event_ts"] < cut).to_numpy()
    return (LabeledFrame.build(frame.loc[tr].reset_index(drop=True), y[tr].reset_index(drop=True)),
            LabeledFrame.build(frame.loc[~tr].reset_index(drop=True), y[~tr].reset_index(drop=True)))


def _model_matrix(frame: pd.DataFrame) -> pd.DataFrame:
    X = pd.DataFrame(index=frame.index)
    for n in NUMERIC:
        if n in frame.columns:
            X[n] = pd.to_numeric(frame[n], errors="coerce").astype(float)
    for b in BOOLS:
        if b in frame.columns:
            X[b] = frame[b].astype(float)
    for c in CATS:
        if c in frame.columns and c not in ("mcc", "merchant_country"):
            X[c] = frame[c].astype("category")
    return X


def shap_importance(train: LabeledFrame, max_rows: int = 40_000) -> dict[str, Any]:
    """Mean |SHAP| per feature from a LightGBM model, plus feature pairs that most often are
    both among the top-3 contributors for confirmed fraud ("co-occurring drivers")."""
    import lightgbm as lgb

    if train.n_fraud < 10:
        return {"available": False, "reason": "fewer than 10 confirmed fraud cases in training window"}
    f, y = train.frame, train.y
    if len(f) > max_rows:  # keep every fraud case, sample the rest deterministically
        rng = np.random.default_rng(7)
        idx = np.concatenate([np.flatnonzero(y == 1),
                              rng.choice(np.flatnonzero(y == 0), max_rows - int(y.sum()), replace=False)])
        f, y = f.iloc[np.sort(idx)].reset_index(drop=True), y[np.sort(idx)]
    X = _model_matrix(f)
    model = lgb.LGBMClassifier(n_estimators=150, learning_rate=0.08, num_leaves=31, min_child_samples=20,
                               subsample=0.8, subsample_freq=1, colsample_bytree=0.8, reg_lambda=1.0,
                               scale_pos_weight=min(50.0, (len(y) - y.sum()) / max(1, y.sum())),
                               random_state=7, n_jobs=2, verbose=-1)
    model.fit(X, y)
    contrib = model.booster_.predict(X, pred_contrib=True)
    contrib = np.asarray(contrib)[:, :-1]  # last column is the bias term
    names = list(X.columns)
    mean_abs = np.abs(contrib).mean(axis=0)
    order = np.argsort(-mean_abs)
    top = [{"feature": names[i], "mean_abs_shap": round(float(mean_abs[i]), 5)} for i in order[:20]]
    pairs: Counter = Counter()
    for row in contrib[y == 1]:
        t3 = [names[i] for i in np.argsort(-row)[:3] if row[i] > 0]
        for a, b in itertools.combinations(sorted(t3), 2):
            pairs[(a, b)] += 1
    n_f = max(1, int((y == 1).sum()))
    co = [{"features": list(k), "share_of_fraud_cases": round(v / n_f, 3)} for k, v in pairs.most_common(10)]
    return {"available": True, "model": "LightGBM (gradient-boosted trees), TreeSHAP contributions",
            "top_features": top, "co_occurring_drivers": co, "_order": [names[i] for i in order]}


def anomaly_summary(train: LabeledFrame, max_rows: int = 100_000) -> dict[str, Any]:
    """Isolation forest on numeric features: how much of the most anomalous 1% is unlabeled."""
    try:
        from sklearn.ensemble import IsolationForest
    except ImportError:  # optional dependency
        return {"available": False, "reason": "scikit-learn not installed"}
    f = train.frame
    cols = [c for c in NUMERIC if c in f.columns]
    if len(f) < 500 or not cols:
        return {"available": False, "reason": "not enough data"}
    X = f[cols].apply(pd.to_numeric, errors="coerce").fillna(-1).to_numpy()
    y = train.y
    if len(X) > max_rows:
        idx = np.random.default_rng(11).choice(len(X), max_rows, replace=False)
        X, y = X[idx], y[idx]
    iso = IsolationForest(n_estimators=100, contamination=0.01, random_state=11).fit(X)
    flagged = iso.predict(X) == -1
    return {"available": True, "most_anomalous_share": 0.01,
            "anomalous_transactions": int(flagged.sum()),
            "confirmed_fraud_among_anomalous": int((flagged & (y == 1)).sum()),
            "share_of_confirmed_fraud_that_is_anomalous": round(float((flagged & (y == 1)).sum() / max(1, y.sum())), 3)}


def _q(s: pd.Series) -> dict[str, float] | None:
    s = pd.to_numeric(s, errors="coerce").dropna()
    if not len(s):
        return None
    return {k: round(float(s.quantile(q)), 3) for k, q in (("p50", .5), ("p90", .9), ("p99", .99))}


def fraud_clusters(lf: LabeledFrame) -> list[dict[str, Any]]:
    """Confirmed fraud grouped by what kind of transaction it was (no typology labels needed)."""
    f = lf.frame
    if not lf.n_fraud:
        return []
    keys = [k for k in ("transaction_type", "channel") if k in f.columns]
    fr = f[lf.y == 1]
    out = []
    for key, grp in fr.groupby(keys, dropna=False):
        key = key if isinstance(key, tuple) else (key,)
        allg = f
        for k, v in zip(keys, key):
            allg = allg[allg[k] == v]
        out.append({**{k: v for k, v in zip(keys, key)}, "fraud_cases": int(len(grp)),
                    "fraud_rate": round(len(grp) / max(1, len(allg)), 5),
                    "fraud_dollars": round(float(grp["amount"].sum()), 2),
                    "median_fraud_amount": round(float(grp["amount"].median()), 2)})
    return sorted(out, key=lambda r: -r["fraud_cases"])[:12]


def build_profile(train: LabeledFrame, holdout: LabeledFrame, *, institution: dict[str, Any],
                  risk_appetite: dict[str, Any], shap: dict[str, Any], candidates: list[dict[str, Any]],
                  anomalies: dict[str, Any], rejected_feedback: list[dict[str, Any]] | None = None) -> dict[str, Any]:
    f, y = train.frame, train.y
    dists = []
    order = shap.get("_order") or [n for n in NUMERIC]
    for name in [n for n in order if n in NUMERIC][:25]:
        if name not in f.columns:
            continue
        col = f[name]
        dists.append({"feature": name, "null_rate": round(float(col.isna().mean()), 3),
                      "all": _q(col), "fraud": _q(col[y == 1])})
    bool_rates = []
    for b in BOOLS:
        if b in f.columns:
            m = f[b].to_numpy(dtype=bool)
            bool_rates.append({"feature": b, "share_true_all": round(float(m.mean()), 4),
                               "share_true_fraud": round(float(m[y == 1].mean()) if train.n_fraud else 0.0, 4),
                               "fraud_rate_when_true": round(float(y[m].mean()) if m.any() else 0.0, 5)})
    profile = {
        "institution": institution,
        "risk_appetite": risk_appetite,
        "training_window": train.window,
        "holdout_window": holdout.window,
        "overall_fraud_rate": round(train.n_fraud / max(1, len(train)), 6),
        "fraud_clusters": fraud_clusters(train),
        "important_features": {k: v for k, v in shap.items() if k != "_order"},
        "numeric_feature_distributions": dists,
        "boolean_feature_rates": sorted(bool_rates, key=lambda r: -r["fraud_rate_when_true"])[:20],
        "unlabeled_anomalies": anomalies,
        "candidate_rules_from_miner": candidates,
        "previously_rejected": rejected_feedback or [],
    }
    assert_no_pii(orjson.dumps(profile).decode())
    return profile


def mineable_features(shap: dict[str, Any]) -> list[str]:
    order = shap.get("_order") if shap.get("available") else None
    base = [f.name for f in FEATURES if f.name not in NOT_MINED]
    if not order:
        return base
    ranked = [n for n in order if n in FEATURE_INDEX and n not in NOT_MINED]
    return ranked[:30] + [n for n in ("transaction_type", "channel", "auth_method", "mcc_risk_category")
                          if n not in ranked[:30]]


def candidate_summaries(train: LabeledFrame, holdout: LabeledFrame, features: list[str],
                        max_alerts_per_day: float, exclude: set[str] | None = None) -> tuple[list, list[dict[str, Any]]]:
    mined = mine_rules(train, features, max_alerts_per_day=max_alerts_per_day, exclude_fingerprints=exclude)
    out = []
    for i, m in enumerate(mined):
        mask = np.ones(len(holdout), dtype=bool)
        for a in m.atoms:
            mask &= a.mask(holdout.frame) if len(holdout) else np.zeros(0, dtype=bool)
        hold = metrics_for_mask(mask, holdout) if len(holdout) else {}
        out.append({"candidate": i + 1, "conditions": [a.node() for a in m.atoms],
                    "train_precision": round(m.precision, 3), "train_recall": round(m.recall, 3),
                    "train_alerts": m.alerts,
                    "holdout_precision": hold.get("precision"), "holdout_recall": hold.get("recall"),
                    "holdout_alerts_per_day": hold.get("alerts_per_day")})
    return mined, out


def now_utc() -> datetime:
    return datetime.now(timezone.utc)
