"""Data-import service: upload a Kaggle fraud dataset and load it as a sandbox institution.

Supported formats
-----------------
  Sparkov  "Credit Card Transactions Fraud Detection" (fraudTrain.csv / fraudTest.csv)
  PaySim   synthetic mobile-money payments

Flow
----
  1. POST /api/import/uploads  — stream the file (or zip) to var/uploads/<id>/
  2. detect_format()           — read the CSV header; return format + quick scan
  3. POST /api/import/jobs     — start a background job:
       a. create sandbox tenant (is_demo=True)
       b. create four console users (admin, senior_analyst, analyst, auditor)
       c. first pass: collect unique members (home lat/lon for Sparkov)
       d. ingest account_opened events
       e. second pass: stream and bulk-load transactions in chunks
       f. rebuild features (online + offline)
       g. rule onboarding → proposals left *pending*
       h. train Sentinel candidate → left *pending*
       i. optionally run rule-engine and second-opinion benchmarks
       j. delete the upload folder

Hard rules (enforced here)
--------------------------
  • mode="historical" on every ingest_batch call: no decisions, holds or outreach
  • No auto-approved rules or models: everything requires human approval
  • Raw cc_num never stored: member_id uses SHA-256(cc_num), card_id is tokenised
    by normalize_transaction before it reaches the database
  • Protected characteristics dropped in the adapters before this code sees a row
  • Audit events for every upload, job start, finish and failure (no raw data)
"""
from __future__ import annotations

import csv
import hashlib
import io
import logging
import os
import random
import re
import shutil
import threading
import time
import uuid
import zipfile
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Iterator

import pandas as pd

from services.audit.log import AuditEvent, PostgresAuditLog
from services.common.config import Settings
from services.common.db import Database
from services.common.kms import LocalKms
from services.common.schema import MemberEvent
from services.console.users import create_user
from services.features.backends import InMemoryBackend
from services.ingestion.adapters.kaggle_paysim import PAYSIM_REQUIRED, PAYSIM_EPOCH, PaySimAdapter
from services.ingestion.adapters.kaggle_sparkov import SPARKOV_REQUIRED, SparkovAdapter
from services.ingestion.pipeline import IngestionPipeline
from services.tenants.admin import TenantAdmin
from services.tenants.directory import load_runtime
from services.tenants.models import PlanTier

log = logging.getLogger("trustguard.import")

# Only one import job runs at a time per server process.
_import_lock = threading.Lock()
_import_running = False

DEFAULT_MAX_BYTES: int = 1_073_741_824          # 1 GB
DEFAULT_PAYSIM_SAMPLE: int = 50_000             # customers
_ZIP_BOMB_FACTOR: int = 4                       # max uncompressed = 4 × limit
_CHUNK_SIZE: int = 50_000                       # pandas read_csv chunksize

_SANDBOX_USERS = [
    ("admin",   "Sandbox Admin",           "admin"),
    ("senior",  "Sandbox Senior Analyst",  "senior_analyst"),
    ("analyst", "Sandbox Analyst",         "analyst"),
    ("auditor", "Sandbox Auditor",         "auditor"),
]

_SPARKOV_ACCT_OPENED_TS = datetime(2018, 1, 1, tzinfo=timezone.utc)
_PAYSIM_ACCT_OFFSET = timedelta(days=30)


# ---------------------------------------------------------------------------
# Slug / name helpers
# ---------------------------------------------------------------------------

def _sandbox_slug(name: str) -> str:
    base = re.sub(r"[^a-z0-9]+", "-", name.lower()).strip("-")[:20]
    suffix = hashlib.sha256(name.encode()).hexdigest()[:6]
    return f"sandbox-{base}-{suffix}"


# ---------------------------------------------------------------------------
# Format detection and quick scan
# ---------------------------------------------------------------------------

def detect_format(path: Path) -> tuple[str, list[str]]:
    """Read the CSV header and return (format_name, columns).

    Raises ValueError with a user-readable message if the header does not
    match Sparkov or PaySim. The message lists the required columns for each
    supported format so the user knows what to expect.
    """
    try:
        with open(path, newline="", encoding="utf-8", errors="replace") as fh:
            cols = next(csv.reader(fh))
    except StopIteration:
        raise ValueError("The file is empty.")
    col_set = set(cols)

    if SPARKOV_REQUIRED <= col_set:
        return "sparkov", cols
    if PAYSIM_REQUIRED <= col_set:
        return "paysim", cols

    raise ValueError(
        "Unrecognised CSV format.\n\n"
        "Supported formats and their required columns:\n\n"
        "  Sparkov (fraudTrain.csv / fraudTest.csv):\n"
        f"    {sorted(SPARKOV_REQUIRED)}\n\n"
        "  PaySim:\n"
        f"    {sorted(PAYSIM_REQUIRED)}\n\n"
        f"The uploaded file has {len(col_set)} column(s): {sorted(col_set)}"
    )


def quick_scan(path: Path, fmt: str) -> dict[str, Any]:
    """Stream-scan the file for a row-count estimate and date range."""
    rows = 0
    min_ts: str | None = None
    max_ts: str | None = None

    if fmt == "sparkov":
        col = "trans_date_trans_time"
        try:
            for chunk in pd.read_csv(path, usecols=[col], chunksize=100_000, dtype=str):
                rows += len(chunk)
                vals = chunk[col].dropna()
                if len(vals):
                    mn, mx = vals.min(), vals.max()
                    if min_ts is None or mn < min_ts:
                        min_ts = mn
                    if max_ts is None or mx > max_ts:
                        max_ts = mx
        except Exception:  # noqa: BLE001
            pass
    else:  # paysim
        try:
            for chunk in pd.read_csv(path, usecols=["step"], chunksize=100_000, dtype={"step": int}):
                rows += len(chunk)
                mn = int(chunk["step"].min())
                mx = int(chunk["step"].max())
                mn_ts = (PAYSIM_EPOCH + timedelta(hours=mn)).isoformat()
                mx_ts = (PAYSIM_EPOCH + timedelta(hours=mx)).isoformat()
                if min_ts is None or mn_ts < min_ts:
                    min_ts = mn_ts
                if max_ts is None or mx_ts > max_ts:
                    max_ts = mx_ts
        except Exception:  # noqa: BLE001
            pass

    return {
        "row_estimate": rows,
        "date_range": {"start": min_ts or "", "end": max_ts or ""},
    }


# ---------------------------------------------------------------------------
# Zip extraction
# ---------------------------------------------------------------------------

def extract_zip(zip_path: Path, dest_dir: Path, max_bytes: int) -> Path:
    """Extract the first .csv from a zip into dest_dir.

    Raises ValueError for:
      • members that are not plain .csv files
      • path traversal / absolute paths
      • total uncompressed size > max_bytes * ZIP_BOMB_FACTOR
    """
    uncompressed_limit = max_bytes * _ZIP_BOMB_FACTOR
    with zipfile.ZipFile(zip_path) as zf:
        csv_members = []
        total_size = 0
        for info in zf.infolist():
            name = info.filename
            # Reject directories, non-csv files, absolute paths, traversal
            if info.is_dir():
                continue
            if not name.lower().endswith(".csv"):
                raise ValueError(
                    f"Zip contains a non-CSV member: '{name}'. "
                    "Only .csv files are accepted inside a zip archive."
                )
            if os.path.isabs(name) or ".." in Path(name).parts:
                raise ValueError(
                    f"Zip member '{name}' uses an absolute path or path traversal. "
                    "This archive is not safe to extract."
                )
            total_size += info.file_size
            if total_size > uncompressed_limit:
                raise ValueError(
                    f"Zip uncompressed size exceeds the limit "
                    f"({total_size:,} bytes > {uncompressed_limit:,} bytes). "
                    "The archive may be a zip bomb."
                )
            csv_members.append(info)

        if not csv_members:
            raise ValueError("No .csv files found inside the zip archive.")

        # Extract the first CSV
        member = csv_members[0]
        csv_dest = dest_dir / "data.csv"
        with zf.open(member) as src, open(csv_dest, "wb") as dst:
            shutil.copyfileobj(src, dst)
    return csv_dest


# ---------------------------------------------------------------------------
# First-pass member collection
# ---------------------------------------------------------------------------

def collect_sparkov_members(path: Path, cutoff: datetime | None) -> dict[str, tuple[float, float] | None]:
    """First pass: unique member_id → (home_lat, home_lon) for Sparkov.

    Uses only the cc_num, lat, long, and timestamp columns (minimal I/O).
    """
    from services.ingestion.adapters.kaggle_sparkov import _member_id  # noqa: PLC0415

    members: dict[str, tuple[float, float] | None] = {}
    try:
        for chunk in pd.read_csv(
            path,
            usecols=["cc_num", "lat", "long", "trans_date_trans_time"],
            chunksize=_CHUNK_SIZE,
            dtype=str,
            low_memory=False,
        ):
            if cutoff is not None:
                ts = pd.to_datetime(chunk["trans_date_trans_time"], errors="coerce", utc=True)
                chunk = chunk[ts >= pd.Timestamp(cutoff)]
            for _, row in chunk.iterrows():
                cc = str(row.get("cc_num", "")).strip()
                mid = _member_id(cc)
                if mid not in members:
                    try:
                        members[mid] = (float(row["lat"]), float(row["long"]))
                    except (TypeError, ValueError):
                        members[mid] = None
    except Exception:  # noqa: BLE001
        log.exception("first-pass member collection failed")
    return members


def collect_paysim_members(path: Path, sample_n: int | None) -> frozenset[str]:
    """First pass: collect unique nameOrig values, optionally sample N of them."""
    all_names: set[str] = set()
    try:
        for chunk in pd.read_csv(path, usecols=["nameOrig"], chunksize=_CHUNK_SIZE, dtype=str):
            all_names.update(chunk["nameOrig"].dropna().str.strip().unique())
    except Exception:  # noqa: BLE001
        log.exception("PaySim member collection failed")
    if sample_n and len(all_names) > sample_n:
        rng = random.Random(42)
        all_names = set(rng.sample(sorted(all_names), sample_n))
    return frozenset(all_names)


# ---------------------------------------------------------------------------
# Streaming canonical record iterator (second pass)
# ---------------------------------------------------------------------------

def _iter_sparkov(path: Path, cutoff: datetime | None) -> Iterator[dict[str, Any]]:
    adapter = SparkovAdapter()
    for chunk in pd.read_csv(path, chunksize=_CHUNK_SIZE, dtype=str, low_memory=False):
        if cutoff is not None:
            ts = pd.to_datetime(chunk["trans_date_trans_time"], errors="coerce", utc=True)
            chunk = chunk[ts >= pd.Timestamp(cutoff)]
        for _, row in chunk.iterrows():
            yield adapter.to_canonical(row.to_dict())


def _iter_paysim(path: Path, sample: frozenset[str], cutoff: datetime | None) -> Iterator[dict[str, Any]]:
    adapter = PaySimAdapter(sample_members=sample)
    for chunk in pd.read_csv(path, chunksize=_CHUNK_SIZE, dtype=str, low_memory=False):
        if cutoff is not None:
            try:
                steps = pd.to_numeric(chunk["step"], errors="coerce")
                step_ts = PAYSIM_EPOCH + pd.to_timedelta(steps, unit="h")
                chunk = chunk[step_ts >= cutoff]
            except Exception:  # noqa: BLE001
                pass
        for _, row in chunk.iterrows():
            canon = adapter.to_canonical(row.to_dict())
            if canon:   # empty dict = skipped by member filter
                yield canon


# ---------------------------------------------------------------------------
# Date cutoff helper
# ---------------------------------------------------------------------------

def _compute_cutoff(max_months: int | None, date_range: dict[str, str]) -> datetime | None:
    if max_months is None:
        return None
    end_str = date_range.get("end", "")
    if not end_str:
        return None
    try:
        end = datetime.fromisoformat(end_str.replace("Z", "+00:00"))
        if end.tzinfo is None:
            end = end.replace(tzinfo=timezone.utc)
        # Keep rows from (end − max_months) forward
        cutoff = end - timedelta(days=max_months * 30)
        return cutoff
    except (ValueError, AttributeError):
        return None


# ---------------------------------------------------------------------------
# Benchmark helpers (ported from scripts/benchmark_rule_engines.py and
# scripts/benchmark_second_opinion.py — same logic, callable as a function)
# ---------------------------------------------------------------------------

def _run_rule_benchmark(db: Database, offline, tenant_id: str, budget: float = 40.0) -> dict[str, Any]:
    """Rule-engine benchmark: original miner vs TrustGuard Rule Intelligence."""
    import time as _time
    import numpy as np
    from services.rule_generator.profile import (
        load_feature_frame, load_label_history, mineable_features, shap_importance, split_train_holdout,
    )
    from services.rule_generator.miner import mine_rules, to_definition
    from services.rule_generator.rule_intelligence import RuleIntelligence
    from services.rule_engine.dsl import evaluate_vector
    from services.rule_generator.backtest import metrics_for_mask, rule_set_scores
    from sklearn.metrics import average_precision_score

    frame = load_feature_frame(db, offline, tenant_id)
    train, holdout = split_train_holdout(frame, load_label_history(db, tenant_id))

    if holdout.n_fraud < 2:
        return {"skipped": "fewer than 2 fraud cases in holdout; not enough data for benchmark"}

    t0 = _time.perf_counter()
    shap = shap_importance(train)
    mined = mine_rules(train, mineable_features(shap), max_alerts_per_day=budget / 3)
    old = [to_definition(f"R-{i + 1:04d}", m) for i, m in enumerate(mined)]
    t_old = _time.perf_counter() - t0

    t0 = _time.perf_counter()
    eng = RuleIntelligence()
    props = eng.discover(train, budget)
    new = [{**p["rule"], "id": f"R-{i + 1:04d}"} for i, p in enumerate(props)]
    t_new = _time.perf_counter() - t0

    def _score_set(defs: list[dict]) -> dict:
        if not defs:
            return {"rules": 0}
        any_mask = np.zeros(len(holdout), dtype=bool)
        for d in defs:
            any_mask |= evaluate_vector(d["conditions"], holdout.frame)
        s = rule_set_scores(defs, holdout.frame)
        return {
            "rules": len(defs),
            "score_ge_50": metrics_for_mask(s >= 50, holdout),
            "any_rule_fires": metrics_for_mask(any_mask, holdout),
            "ranking_average_precision": round(float(average_precision_score(holdout.y, s)), 4)
            if holdout.n_fraud else None,
        }

    return {
        "training_window": train.window,
        "holdout_window": holdout.window,
        "original_miner": {"seconds": round(t_old, 1), **_score_set(old)},
        "rule_intelligence": {"seconds": round(t_new, 1), **_score_set(new)},
    }


def _run_sentinel_benchmark(db: Database, offline, tenant_id: str) -> dict[str, Any]:
    """Second-opinion benchmark: heuristic stand-in vs TrustGuard Sentinel."""
    import time as _time
    import numpy as np
    from services.models.sentinel import LIKELY_FRAUD, LIKELY_LEGIT, train_sentinel
    from services.rule_generator.profile import load_feature_frame, load_label_history, split_train_holdout
    from services.small_lm.second_opinion import build_input
    from tests.helpers.heuristic import HeuristicSecondOpinion

    frame = load_feature_frame(db, offline, tenant_id)
    train, holdout = split_train_holdout(frame, load_label_history(db, tenant_id))

    if holdout.n_fraud < 2:
        return {"skipped": "fewer than 2 fraud cases in holdout"}

    t0 = _time.perf_counter()
    model = train_sentinel(train, holdout)
    t_train = _time.perf_counter() - t0

    y = holdout.y.astype(int)
    rng = np.random.default_rng(1)
    legit = np.flatnonzero(y == 0)
    pick_l = rng.choice(legit, min(40_000, len(legit)), replace=False)
    rows = np.concatenate([np.flatnonzero(y == 1), pick_l])
    w = np.where(y[rows] == 1, 1.0, len(legit) / len(pick_l))
    sub = holdout.frame.iloc[rows]

    heur = HeuristicSecondOpinion()
    hv = []
    for rec in sub.to_dict("records"):
        feats = {k: (None if isinstance(v, float) and not (v == v) else v) for k, v in rec.items()}
        hv.append(heur.review(build_input(feats, [], 50, "suspicious"), 300).verdict)

    p = model.predict_frame(sub)
    sv = np.where(p >= LIKELY_FRAUD, "likely_fraud", np.where(p <= LIKELY_LEGIT, "likely_legit", "needs_review"))

    def _vm(verdicts: list[str]) -> dict:
        v = np.array(verdicts)
        out: dict[str, Any] = {}
        for name in ("likely_fraud", "needs_review", "likely_legit"):
            m = v == name
            out[f"{name}_share"] = round(float(w[m].sum() / w.sum()), 5)
            out[f"{name}_fraud_cases"] = int((m & (y[rows] == 1)).sum())
            out[f"{name}_precision"] = round(float((w[m] * y[rows][m]).sum() / w[m].sum()), 4) if m.any() else None
        out["fraud_total"] = int(y[rows].sum())
        return out

    return {
        "holdout_window": holdout.window,
        "rows_scored": int(len(rows)),
        "heuristic_stand_in": _vm(hv),
        "sentinel": {"seconds_to_train": round(t_train, 1), "full_holdout": model.metrics.get("holdout"),
                     **_vm(list(sv))},
    }


# ---------------------------------------------------------------------------
# Job state mutator (thread-safe via GIL for simple dict replacement)
# ---------------------------------------------------------------------------

def _upd(jobs: dict, job_id: str, **kw: Any) -> None:
    jobs[job_id] = {**jobs[job_id], "updated_at": datetime.now(timezone.utc).isoformat(), **kw}


# ---------------------------------------------------------------------------
# Main background job
# ---------------------------------------------------------------------------

def run_job(
    job_id: str,
    upload_id: str,
    csv_path: Path,
    fmt: str,
    date_range: dict[str, str],
    sandbox_name: str,
    sandbox_password: str,
    max_months: int | None,
    sample_customers: int | None,
    run_benchmarks: bool,
    actor: str,
    jobs: dict,
    settings: Settings,
) -> None:
    """Execute the full import pipeline. Mutates jobs[job_id] in-place."""
    global _import_running

    db: Database | None = None
    tenant_id: str | None = None
    slug: str | None = None

    try:
        # ------------------------------------------------------------------ 1. Create sandbox tenant
        _upd(jobs, job_id, stage="creating_tenant")
        kms = LocalKms.from_b64(settings.kms_master_key_b64)
        admin_svc = TenantAdmin(settings.database_admin_url, kms)
        slug = _sandbox_slug(sandbox_name)
        tenant = admin_svc.create_tenant(
            slug,
            f"{sandbox_name} (Sandbox – imported data)",
            plan_tier=PlanTier.GROWTH,
            is_demo=True,
            actor=f"admin:import-{job_id[:8]}",
        )
        tenant_id = str(tenant.tenant_id)
        _upd(jobs, job_id, sandbox_tenant_id=tenant_id, sandbox_slug=slug)

        # ------------------------------------------------------------------ 2. Create sandbox users
        db = Database(settings.database_url, 1, 4)
        db.open()
        domain = slug + ".sandbox"
        sandbox_users = []
        for local, name, role in _SANDBOX_USERS:
            email = f"{local}@{domain}"
            create_user(db, tenant_id, email, name, role, sandbox_password)
            sandbox_users.append({"email": email, "role": role})
        _upd(jobs, job_id, sandbox_users=sandbox_users)

        # Audit: job started (on the new tenant)
        with db.tenant_tx(tenant_id) as conn:
            PostgresAuditLog.append(conn, tenant_id, AuditEvent(
                actor=actor, action="import.job_started",
                entity_type="import_job", entity_id=job_id,
                payload={"format": fmt, "max_months": max_months,
                         "sample_customers": sample_customers, "run_benchmarks": run_benchmarks},
            ))

        rt = load_runtime(settings.database_admin_url, kms, slug)
        pipeline = IngestionPipeline(db, InMemoryBackend())  # historical mode: no live state

        # ------------------------------------------------------------------ 3. Date cutoff
        cutoff = _compute_cutoff(max_months, date_range)

        # ------------------------------------------------------------------ 4. First pass: collect members
        _upd(jobs, job_id, stage="converting")

        if fmt == "sparkov":
            members = collect_sparkov_members(csv_path, cutoff)
            # Emit account_opened events with home lat/lon
            mem_events = []
            for mid, loc in members.items():
                me = MemberEvent(
                    event_id=f"open-{mid}",
                    member_id=mid,
                    timestamp=_SPARKOV_ACCT_OPENED_TS,
                    event_type="account_opened",
                    home_lat=round(loc[0], 2) if loc else None,
                    home_lon=round(loc[1], 2) if loc else None,
                )
                mem_events.append(me)
            paysim_sample: frozenset[str] = frozenset()
        else:
            eff_sample = sample_customers if sample_customers is not None else DEFAULT_PAYSIM_SAMPLE
            paysim_sample = collect_paysim_members(csv_path, eff_sample)
            acct_ts = PAYSIM_EPOCH - _PAYSIM_ACCT_OFFSET
            mem_events = [
                MemberEvent(
                    event_id=f"open-{mid}",
                    member_id=mid,
                    timestamp=acct_ts,
                    event_type="account_opened",
                )
                for mid in paysim_sample
            ]

        pipeline.ingest_member_events(rt, mem_events, source=f"import:{job_id}:{fmt}")
        _upd(jobs, job_id, members_loaded=len(mem_events))

        # ------------------------------------------------------------------ 5. Second pass: load transactions
        _upd(jobs, job_id, stage="loading")

        if fmt == "sparkov":
            records = _iter_sparkov(csv_path, cutoff)
        else:
            records = _iter_paysim(csv_path, paysim_sample, cutoff)

        # Pass a fake adapter instance so ingest_batch can use its name for the
        # source tag. The actual mapping was already done by our iterators above.
        from services.ingestion.adapters.base import TransactionSourceAdapter  # noqa: PLC0415

        class _PreMapped(TransactionSourceAdapter):
            name = f"import:{fmt}"

            def to_canonical(self, record: Any) -> dict:
                return record   # already canonical

        result = pipeline.ingest_batch(rt, records, _PreMapped(), mode="historical")
        rows_accepted = result.get("accepted", 0)
        rows_rejected = result.get("rejected", 0)
        _upd(jobs, job_id, rows_accepted=rows_accepted, rows_rejected=rows_rejected,
             sample_errors=result.get("errors", [])[:5])

        # ------------------------------------------------------------------ 6. Rebuild features
        _upd(jobs, job_id, stage="features")
        db.close()
        db = Database(settings.database_url, 1, 4)
        db.open()

        from services.features.offline import OfflineFeatureStore, rebuild_online_state  # noqa: PLC0415
        from zoneinfo import ZoneInfo  # noqa: PLC0415
        offline = OfflineFeatureStore(settings.offline_store_path)
        try:
            from services.features.backends import RedisBackend, make_redis  # noqa: PLC0415
            redis_backend = RedisBackend(make_redis(settings.redis_url))
        except Exception:  # noqa: BLE001
            log.warning("import job %s: Redis unavailable; rebuilding offline features only", job_id)
            redis_backend = InMemoryBackend()
        rebuild_online_state(db, redis_backend, tenant_id, ZoneInfo(tenant.timezone), offline)

        # ------------------------------------------------------------------ 7. Rule onboarding → proposals left pending
        _upd(jobs, job_id, stage="rules")
        from services.rule_generator.service import RuleGenerationService  # noqa: PLC0415
        gen = RuleGenerationService(db, settings)
        gen.onboard(tenant_id, f"import:{job_id}")

        # ------------------------------------------------------------------ 8. Train Sentinel candidate → left pending
        _upd(jobs, job_id, stage="model")
        from services.models.registry import ModelRegistry  # noqa: PLC0415
        reg = ModelRegistry(db, offline)
        try:
            reg.train_candidate(tenant_id, trigger=f"import:{job_id}", created_by="service:import")
        except Exception:  # noqa: BLE001
            log.warning("import job %s: Sentinel training failed (too few labels?); continuing", job_id, exc_info=True)

        # ------------------------------------------------------------------ 9. Benchmarks
        bench: dict[str, Any] = {}
        if run_benchmarks:
            _upd(jobs, job_id, stage="benchmark")
            try:
                bench["rule_engines"] = _run_rule_benchmark(db, offline, tenant_id)
            except Exception:  # noqa: BLE001
                log.warning("import job %s: rule benchmark failed", job_id, exc_info=True)
                bench["rule_engines"] = {"error": "benchmark failed; see server log"}
            try:
                bench["second_opinion"] = _run_sentinel_benchmark(db, offline, tenant_id)
            except Exception:  # noqa: BLE001
                log.warning("import job %s: sentinel benchmark failed", job_id, exc_info=True)
                bench["second_opinion"] = {"error": "benchmark failed; see server log"}

        # ------------------------------------------------------------------ 10. Finish
        _upd(jobs, job_id, stage="done", status="done", benchmark=bench)

        with db.tenant_tx(tenant_id) as conn:
            PostgresAuditLog.append(conn, tenant_id, AuditEvent(
                actor=actor, action="import.job_finished",
                entity_type="import_job", entity_id=job_id,
                payload={"rows_accepted": rows_accepted, "rows_rejected": rows_rejected,
                         "benchmarks_run": run_benchmarks},
            ))

    except Exception as exc:  # noqa: BLE001
        log.exception("import job %s failed", job_id)
        _upd(jobs, job_id, stage="failed", status="failed", error=type(exc).__name__ + ": " + str(exc)[:200])
        if tenant_id and db is not None:
            try:
                with db.tenant_tx(tenant_id) as conn:
                    PostgresAuditLog.append(conn, tenant_id, AuditEvent(
                        actor=actor, action="import.job_failed",
                        entity_type="import_job", entity_id=job_id,
                        payload={"error_type": type(exc).__name__},
                    ))
            except Exception:  # noqa: BLE001
                pass
    finally:
        # Always delete the upload folder
        try:
            upload_dir = csv_path.parent
            shutil.rmtree(upload_dir, ignore_errors=True)
            log.info("import job %s: upload dir removed", job_id)
        except Exception:  # noqa: BLE001
            pass
        if db is not None:
            try:
                db.close()
            except Exception:  # noqa: BLE001
                pass
        with _import_lock:
            _import_running = False


def acquire_import_slot() -> bool:
    """Try to claim the global import slot. Returns True if acquired."""
    global _import_running
    with _import_lock:
        if _import_running:
            return False
        _import_running = True
        return True
