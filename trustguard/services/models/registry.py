"""Versioned, approval-gated TrustGuard Sentinel models per institution.

Lifecycle:  candidate --(approve: senior analyst/admin)--> active --(next approval)--> retired
            candidate --(reject)--> rejected
            retired   --(rollback: senior analyst/admin)--> active

Every new candidate is compared with the current champion on the same held-out window,
so the approver sees challenger and champion numbers side by side. The database enforces
the approval rule and immutability (migration 0003); this module enforces it too.
"""
from __future__ import annotations

import threading
import time
import uuid
from typing import Any

from psycopg.types.json import Jsonb

from services.common.db import Database
from services.features.offline import OfflineFeatureStore
from services.models.sentinel import MODEL_NAME, SentinelModel, evaluate, train_sentinel
from services.rule_engine.registry import ApprovalError, ConsoleUser, ProposalStateError, _audit, require_approver
from services.rule_generator.profile import load_feature_frame, load_label_history, split_train_holdout

FAMILY = "sentinel"


class ModelRegistry:
    def __init__(self, db: Database, offline: OfflineFeatureStore | None = None):
        self.db, self.offline = db, offline

    # ------------------------------------------------------------------ training
    def train_candidate(self, tenant_id: str, *, trigger: str, created_by: str,
                        frames: tuple[Any, Any] | None = None) -> dict[str, Any]:
        """Train a challenger on this institution's data and store it as a candidate.
        Nothing changes for live decisions until someone approves it."""
        if frames is None:
            if self.offline is None:
                raise RuntimeError("an offline feature store is needed to train")
            frame = load_feature_frame(self.db, self.offline, tenant_id)
            train, holdout = split_train_holdout(frame, load_label_history(self.db, tenant_id))
        else:
            train, holdout = frames
        model = train_sentinel(train, holdout)
        comparison: dict[str, Any] = {"challenger": model.metrics.get("holdout")}
        champ = self.active_model(tenant_id)
        if champ is not None and len(holdout):
            comparison["champion"] = evaluate(champ.predict_frame(holdout.frame), holdout.y,
                                              holdout.frame["amount"].to_numpy(dtype=float))
            ch, cp = comparison["challenger"] or {}, comparison["champion"]
            if ch.get("average_precision") is not None and cp.get("average_precision") is not None:
                comparison["average_precision_change"] = round(ch["average_precision"] - cp["average_precision"], 4)
        data = model.to_bytes()
        mid = str(uuid.uuid4())
        with self.db.tenant_tx(tenant_id) as conn:
            v = conn.execute("SELECT coalesce(max(version), 0) + 1 AS v FROM model_versions "
                             "WHERE tenant_id = %s AND family = %s", (tenant_id, FAMILY)).fetchone()["v"]
            conn.execute(
                "INSERT INTO model_versions (tenant_id, model_id, family, version, status, artifact, sha256, metrics, "
                "comparison, trigger, created_by) VALUES (%s,%s,%s,%s,'candidate',%s,%s,%s,%s,%s,%s)",
                (tenant_id, mid, FAMILY, v, data, SentinelModel.digest(data), Jsonb(model.metrics),
                 Jsonb(comparison), trigger, created_by))
            _audit(conn, tenant_id, created_by, "model.trained", "model_version", mid,
                   {"family": FAMILY, "version": v, "sha256": SentinelModel.digest(data), "trigger": trigger,
                    "holdout": model.metrics.get("holdout")})
            conn.execute(
                "INSERT INTO notifications (tenant_id, notification_id, kind, audience, message) "
                "VALUES (%s, %s, 'model_candidate', 'admin', %s)",
                (tenant_id, str(uuid.uuid4()),
                 f"A new {MODEL_NAME} model (v{v}) is waiting for approval on the Models page."))
        return {"model_id": mid, "version": v, "metrics": model.metrics, "comparison": comparison}

    # ------------------------------------------------------------------ approval workflow
    def approve(self, user: ConsoleUser, model_id: str, note: str = "") -> dict[str, Any]:
        require_approver(user)
        with self.db.tenant_tx(user.tenant_id) as conn:
            row = self._row(conn, user.tenant_id, model_id, lock=True)
            if row["status"] != "candidate":
                raise ProposalStateError(f"model v{row['version']} is {row['status']}, not a candidate")
            prev = self._demote_active(conn, user)
            conn.execute("UPDATE model_versions SET status = 'active', approved_by = %s, decision_note = %s "
                         "WHERE tenant_id = %s AND model_id = %s", (user.user_id, note or None, user.tenant_id, model_id))
            _audit(conn, user.tenant_id, user.actor, "model.activated", "model_version", model_id,
                   {"version": row["version"], "sha256": row["sha256"], "replaced": prev, "note": note})
        return {"model_id": model_id, "version": row["version"], "replaced": prev}

    def reject(self, user: ConsoleUser, model_id: str, reason: str) -> None:
        require_approver(user)
        if not reason.strip():
            raise ProposalStateError("a reason is required to reject a model")
        with self.db.tenant_tx(user.tenant_id) as conn:
            row = self._row(conn, user.tenant_id, model_id, lock=True)
            if row["status"] != "candidate":
                raise ProposalStateError(f"model v{row['version']} is {row['status']}, not a candidate")
            conn.execute("UPDATE model_versions SET status = 'rejected', decision_note = %s "
                         "WHERE tenant_id = %s AND model_id = %s", (reason, user.tenant_id, model_id))
            _audit(conn, user.tenant_id, user.actor, "model.rejected", "model_version", model_id,
                   {"version": row["version"], "reason": reason})

    def rollback(self, user: ConsoleUser, model_id: str, note: str) -> dict[str, Any]:
        require_approver(user)
        with self.db.tenant_tx(user.tenant_id) as conn:
            row = self._row(conn, user.tenant_id, model_id, lock=True)
            if row["status"] != "retired":
                raise ProposalStateError("only a previously active (retired) model can be rolled back to")
            prev = self._demote_active(conn, user)
            conn.execute("UPDATE model_versions SET status = 'active', approved_by = %s, decision_note = %s, "
                         "retired_at = NULL WHERE tenant_id = %s AND model_id = %s",
                         (user.user_id, note or None, user.tenant_id, model_id))
            _audit(conn, user.tenant_id, user.actor, "model.rolled_back", "model_version", model_id,
                   {"version": row["version"], "replaced": prev, "note": note})
        return {"model_id": model_id, "version": row["version"], "replaced": prev}

    def turn_off(self, user: ConsoleUser, note: str) -> dict[str, Any] | None:
        """Retire the active model; decisions fall back to the rules alone."""
        require_approver(user)
        with self.db.tenant_tx(user.tenant_id) as conn:
            prev = self._demote_active(conn, user)
            if prev:
                _audit(conn, user.tenant_id, user.actor, "model.turned_off", "model_version", prev["model_id"],
                       {"version": prev["version"], "note": note})
        return prev

    # ------------------------------------------------------------------ reads
    def list_versions(self, tenant_id: str) -> list[dict[str, Any]]:
        with self.db.tenant_tx(tenant_id) as conn:
            rows = conn.execute(
                "SELECT m.model_id, m.family, m.version, m.status, m.sha256, m.metrics, m.comparison, m.trigger, "
                "m.created_by, m.created_at, m.approved_at, m.approver_role, m.decision_note, m.activated_at, "
                "m.retired_at, length(m.artifact) AS bytes, u.display_name AS approved_by_name "
                "FROM model_versions m LEFT JOIN users u ON u.tenant_id = m.tenant_id AND u.user_id = m.approved_by "
                "WHERE m.tenant_id = %s ORDER BY m.version DESC", (tenant_id,)).fetchall()
        return [dict(r) for r in rows]

    def active_version(self, tenant_id: str) -> tuple[str, int] | None:
        with self.db.tenant_tx(tenant_id) as conn:
            r = conn.execute("SELECT model_id, version FROM model_versions WHERE tenant_id = %s AND family = %s "
                             "AND status = 'active'", (tenant_id, FAMILY)).fetchone()
        return (str(r["model_id"]), int(r["version"])) if r else None

    def load(self, tenant_id: str, model_id: str) -> SentinelModel:
        with self.db.tenant_tx(tenant_id) as conn:
            r = conn.execute("SELECT artifact, sha256 FROM model_versions WHERE tenant_id = %s AND model_id = %s",
                             (tenant_id, model_id)).fetchone()
        data = bytes(r["artifact"])
        if SentinelModel.digest(data) != r["sha256"]:
            raise RuntimeError(f"model {model_id} failed its integrity check")
        return SentinelModel.from_bytes(data)

    def active_model(self, tenant_id: str) -> SentinelModel | None:
        av = self.active_version(tenant_id)
        return self.load(tenant_id, av[0]) if av else None

    # ------------------------------------------------------------------ internals
    @staticmethod
    def _row(conn: Any, tenant_id: str, model_id: str, lock: bool = False) -> dict[str, Any]:
        r = conn.execute("SELECT model_id, version, status, sha256 FROM model_versions WHERE tenant_id = %s "
                         "AND model_id = %s" + (" FOR UPDATE" if lock else ""), (tenant_id, model_id)).fetchone()
        if r is None:
            raise ProposalStateError("no such model version")
        return dict(r)

    @staticmethod
    def _demote_active(conn: Any, user: ConsoleUser) -> dict[str, Any] | None:
        r = conn.execute("UPDATE model_versions SET status = 'retired' WHERE tenant_id = %s AND family = %s "
                         "AND status = 'active' RETURNING model_id, version", (user.tenant_id, FAMILY)).fetchone()
        return {"model_id": str(r["model_id"]), "version": int(r["version"])} if r else None


class TenantModelRouter:
    """Gives each institution its own approved Sentinel model, reloading within about a
    second of an approval, rollback or turn-off. With no approved model it returns None and
    decisions use the rules alone (recorded as such on every decision)."""

    def __init__(self, registry: ModelRegistry, check_interval: float = 1.0):
        self.registry, self.check_interval = registry, check_interval
        self._cache: dict[str, tuple[float, tuple[str, int] | None, Any]] = {}
        self._lock = threading.Lock()

    def for_tenant(self, tenant_id: str) -> Any:
        from services.small_lm.second_opinion import SentinelSecondOpinion
        now = time.monotonic()
        hit = self._cache.get(tenant_id)
        if hit and now - hit[0] < self.check_interval:
            return hit[2]
        av = self.registry.active_version(tenant_id)
        with self._lock:
            hit = self._cache.get(tenant_id)
            if hit and hit[1] == av:
                self._cache[tenant_id] = (now, av, hit[2])
                return hit[2]
            adapter = SentinelSecondOpinion(self.registry.load(tenant_id, av[0]), av[1]) if av else None
            self._cache[tenant_id] = (now, av, adapter)
            return adapter


class FixedModelRouter:
    """Same model for every institution (tests, or a self-hosted language model endpoint)."""

    def __init__(self, model: Any):
        self.model = model

    def for_tenant(self, tenant_id: str) -> Any:
        return self.model


def make_router(settings: Any, db: Database) -> Any:
    """Second-opinion router for the configured mode: each institution's own approved
    Sentinel model (default), or one self-hosted language model for everyone."""
    from services.small_lm.second_opinion import make_model
    shared = make_model(settings.small_lm_mode, settings.small_lm_endpoint, settings.small_lm_model)
    if shared is not None:
        return FixedModelRouter(shared)
    return TenantModelRouter(ModelRegistry(db))


__all__ = ["ModelRegistry", "TenantModelRouter", "FixedModelRouter", "make_router", "ApprovalError", "FAMILY"]
