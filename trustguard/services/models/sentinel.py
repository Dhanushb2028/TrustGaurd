"""TrustGuard Sentinel: the institution's own second-opinion model (Tier 2).

A gradient-boosted tree model trained on one institution's point-in-time features and
the outcomes it has confirmed. It runs on an ordinary CPU in about a millisecond, so
there is no GPU and no per-transaction fee, and no member data ever leaves TrustGuard.

What makes its output usable as a second opinion:

* Calibrated probability. The raw score is mapped through isotonic regression fitted on
  a later slice of the training window, so "0.83" means about 83 of 100 such
  transactions turned out to be fraud. Verdicts use fixed probability cut-offs.
* Reasons. Each prediction is decomposed with TreeSHAP (LightGBM's pred_contrib) and
  the strongest contributions are written as plain sentences with the actual values.
* Versioning. A trained model is an immutable artifact (model text, calibration, column
  list, metrics) with a SHA-256 digest. It goes live only when a senior analyst or admin
  approves it (services/models/registry.py, enforced in the database too).
"""
from __future__ import annotations

import hashlib
import io
import json
import time
from dataclasses import dataclass, field
from typing import Any

import numpy as np

from services.features.catalog import FEATURE_INDEX
from services.models.matrix import column_names, design_matrix, row_vector
from services.orchestrator.explain import LABELS
from services.rule_generator.backtest import LabeledFrame

MODEL_NAME = "trustguard-sentinel"
LIKELY_FRAUD = 0.5     # calibrated probability at or above which the verdict is likely_fraud
LIKELY_LEGIT = 0.02    # at or below which it is likely_legit; between the two, needs_review


def _label(name: str) -> str:
    if "==" in name:
        feat, val = name.split("==", 1)
        return f"{feat.replace('_', ' ')} is {val.replace('_', ' ')}"
    return LABELS.get(name) or (FEATURE_INDEX[name].description.rstrip(".") if name in FEATURE_INDEX else name)


def _value(name: str, v: float) -> str:
    if np.isnan(v):
        return "unknown"
    if "==" in name or (name in FEATURE_INDEX and FEATURE_INDEX[name].dtype == "bool"):
        return "yes" if v >= 0.5 else "no"
    if abs(v) >= 100:
        return f"{v:,.0f}"
    return f"{v:,.2f}".rstrip("0").rstrip(".")


@dataclass
class SentinelModel:
    names: list[str]
    booster_text: str
    calib_x: list[float]
    calib_y: list[float]
    trained_at: str
    metrics: dict[str, Any] = field(default_factory=dict)
    _booster: Any = field(default=None, repr=False, compare=False)

    # ------------------------------------------------------------------ persistence
    def to_bytes(self) -> bytes:
        return json.dumps({"format": "trustguard-sentinel/1", "names": self.names, "booster": self.booster_text,
                           "calib_x": self.calib_x, "calib_y": self.calib_y, "trained_at": self.trained_at,
                           "metrics": self.metrics}).encode()

    @classmethod
    def from_bytes(cls, data: bytes) -> "SentinelModel":
        d = json.loads(bytes(data).decode())
        if d.get("format") != "trustguard-sentinel/1":
            raise ValueError("not a TrustGuard Sentinel artifact")
        return cls(d["names"], d["booster"], d["calib_x"], d["calib_y"], d["trained_at"], d.get("metrics", {}))

    @staticmethod
    def digest(data: bytes) -> str:
        return hashlib.sha256(data).hexdigest()

    @property
    def booster(self) -> Any:
        if self._booster is None:
            import lightgbm as lgb
            self._booster = lgb.Booster(model_str=self.booster_text)
        return self._booster

    # ------------------------------------------------------------------ inference
    def calibrate(self, raw: np.ndarray) -> np.ndarray:
        return np.interp(raw, self.calib_x, self.calib_y)

    def predict_frame(self, frame: Any) -> np.ndarray:
        return self.calibrate(self.booster.predict(design_matrix(frame, self.names)))

    def predict_one(self, features: dict[str, Any], top: int = 3) -> tuple[float, list[tuple[str, str, float]],
                                                                            list[tuple[str, str, float]]]:
        x = row_vector(features, self.names)
        p = float(self.calibrate(self.booster.predict(x))[0])
        contrib = np.asarray(self.booster.predict(x, pred_contrib=True))[0, :-1]
        order = np.argsort(-contrib)
        up = [(_label(self.names[i]), _value(self.names[i], float(x[0, i])), float(contrib[i]))
              for i in order[:top] if contrib[i] > 0.05]
        down = [(_label(self.names[i]), _value(self.names[i], float(x[0, i])), float(contrib[i]))
                for i in order[::-1][:top] if contrib[i] < -0.05]
        return p, up, down


def _isotonic(raw: np.ndarray, y: np.ndarray) -> tuple[list[float], list[float]]:
    from sklearn.isotonic import IsotonicRegression
    iso = IsotonicRegression(out_of_bounds="clip", y_min=0.0, y_max=1.0).fit(raw, y)
    xs = np.unique(np.quantile(raw, np.linspace(0, 1, 200)))
    ys = iso.predict(xs)
    return [float(v) for v in xs], [float(v) for v in ys]


def evaluate(p: np.ndarray, y: np.ndarray, amounts: np.ndarray | None = None) -> dict[str, Any]:
    from sklearn.metrics import average_precision_score, brier_score_loss, roc_auc_score
    y = y.astype(int)
    out: dict[str, Any] = {"transactions": int(len(y)), "fraud": int(y.sum())}
    if y.sum() == 0 or y.sum() == len(y):
        return out
    out["average_precision"] = round(float(average_precision_score(y, p)), 4)
    out["roc_auc"] = round(float(roc_auc_score(y, p)), 4)
    out["brier"] = round(float(brier_score_loss(y, p)), 6)
    for name, cut in (("likely_fraud", LIKELY_FRAUD),):
        m = p >= cut
        tp = int((m & (y == 1)).sum())
        out[f"{name}_precision"] = round(tp / int(m.sum()), 4) if m.any() else None
        out[f"{name}_recall"] = round(tp / int(y.sum()), 4)
        out[f"{name}_count"] = int(m.sum())
    legit = p <= LIKELY_LEGIT
    out["likely_legit_share"] = round(float(legit.mean()), 4)
    out["fraud_called_likely_legit"] = int((legit & (y == 1)).sum())
    bins = np.clip((p * 10).astype(int), 0, 9)
    ece = sum(abs(p[bins == b].mean() - y[bins == b].mean()) * (bins == b).mean() for b in range(10) if (bins == b).any())
    out["calibration_error"] = round(float(ece), 5)
    k = max(1, int(len(y) * 0.005))
    top = np.argsort(-p)[:k]
    out["precision_top_0_5pct"] = round(float(y[top].mean()), 4)
    if amounts is not None:
        out["fraud_dollars_in_top_0_5pct"] = round(float(amounts[top][y[top] == 1].sum()), 2)
    return out


def train_sentinel(train: LabeledFrame, holdout: LabeledFrame | None = None, seed: int = 11,
                   max_rows: int = 150_000) -> SentinelModel:
    """Fit on the earlier 80% of the training window, early-stop and calibrate on the later 20%,
    report on the held-out window (never used for fitting or calibration)."""
    import lightgbm as lgb
    from datetime import datetime, timezone

    t0 = time.perf_counter()
    names = column_names()
    f, y = train.frame, train.y.astype(int)
    order = np.argsort(f["event_ts"].to_numpy())
    f, y = f.iloc[order].reset_index(drop=True), y[order]
    if y.sum() < 20:
        raise ValueError(f"only {int(y.sum())} confirmed fraud cases; at least 20 are needed to train a model")
    cut = int(len(f) * 0.8)
    X = design_matrix(f, names)
    fit = np.arange(cut)
    w = np.ones(len(fit), dtype=np.float32)
    neg = fit[y[fit] == 0]
    if len(fit) > max_rows:
        rng = np.random.default_rng(seed)
        keep = rng.choice(neg, max(1, max_rows - int(y[fit].sum())), replace=False)
        rate = len(keep) / len(neg)
        fit = np.sort(np.concatenate([fit[y[fit] == 1], keep]))
        w = np.where(y[fit] == 0, 1.0 / rate, 1.0).astype(np.float32)
    val = np.arange(cut, len(f))
    params = {"objective": "binary", "learning_rate": 0.04, "num_leaves": 48, "min_data_in_leaf": 30,
              "feature_fraction": 0.8, "bagging_fraction": 0.8, "bagging_freq": 1, "lambda_l2": 2.0,
              "metric": "average_precision", "num_threads": 2, "seed": seed, "deterministic": True, "verbose": -1}
    dfit = lgb.Dataset(X[fit], y[fit], weight=w, feature_name=names, free_raw_data=False)
    has_val = y[val].sum() >= 5
    dval = lgb.Dataset(X[val], y[val], feature_name=names, reference=dfit) if has_val else None
    booster = lgb.train(params, dfit, num_boost_round=1000, valid_sets=[dval] if dval else None,
                        callbacks=[lgb.early_stopping(80, verbose=False)] if dval else None)
    best = booster.best_iteration or booster.current_iteration()
    raw_val = booster.predict(X[val], num_iteration=best) if len(val) else booster.predict(X[fit], num_iteration=best)
    cx, cy = _isotonic(raw_val, y[val] if len(val) else y[fit])
    model = SentinelModel(names, booster.model_to_string(num_iteration=best), cx, cy,
                          datetime.now(timezone.utc).isoformat())
    model.metrics = {"model": MODEL_NAME, "trees": int(best), "features": len(names),
                     "training_window": train.window, "seconds_to_train": round(time.perf_counter() - t0, 1),
                     "validation": evaluate(model.calibrate(raw_val), y[val]) if has_val else None}
    if holdout is not None and len(holdout):
        model.metrics["holdout"] = evaluate(model.predict_frame(holdout.frame), holdout.y,
                                            holdout.frame["amount"].to_numpy(dtype=float))
        model.metrics["holdout_window"] = holdout.window
    return model


def artifact_size(model: SentinelModel) -> int:
    return len(io.BytesIO(model.to_bytes()).getvalue())
