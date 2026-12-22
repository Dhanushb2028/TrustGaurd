"""Tier 2: the second opinion.

Runs only for transactions the rule engine put in a configured band (default:
uncertain, suspicious, critical) plus a small quality-control sample of the rest.

Default: TrustGuard Sentinel (services/models/sentinel.py), the institution's own model,
trained on its own confirmed outcomes, versioned, and live only after a senior analyst or
admin approves it. It runs on the CPU in a few milliseconds, inside TrustGuard, so there
are no per-transaction fees and no data leaves the platform. It answers with a calibrated
fraud probability and the specific signals behind it.

Optional: a self-hosted open-weight language model (Ollama, or vLLM / llama.cpp with an
OpenAI-compatible endpoint) on the institution's own hardware. It sees only a compact,
redacted JSON summary (no names, ids, tokens, IPs or merchant names) and must answer in a
strict schema.

Whichever is configured, on timeout, error or invalid output the decision falls back to
the rule engine alone, and the fallback is recorded. With no approved model the rules
decide alone.
"""
from __future__ import annotations

import hashlib
import time
from dataclasses import dataclass, field
from typing import Any, Protocol

import httpx
import orjson

from services.common.redaction import assert_no_pii

VERDICTS = ("likely_legit", "likely_fraud", "needs_review")

OUTPUT_SCHEMA: dict[str, Any] = {
    "type": "object",
    "required": ["verdict", "confidence", "reasoning", "agrees_with_rules", "additional_signals"],
    "properties": {
        "verdict": {"type": "string", "enum": list(VERDICTS)},
        "confidence": {"type": "number", "minimum": 0, "maximum": 1},
        "reasoning": {"type": "string", "maxLength": 800},
        "agrees_with_rules": {"type": "boolean"},
        "additional_signals": {"type": "array", "items": {"type": "string"}, "maxItems": 6},
    },
}

SYSTEM_PROMPT = (
    "You are a fraud analyst's assistant at a credit union. You receive a JSON summary of one "
    "transaction: the rules that fired, the member's normal behaviour, and key signals. Give a second "
    "opinion. Reply with JSON only, matching the schema: verdict (likely_legit, likely_fraud or "
    "needs_review), confidence from 0 to 1, reasoning in 2 to 4 plain sentences, agrees_with_rules "
    "(true if your verdict matches the rules' concern), additional_signals (short phrases for anything "
    "notable the rules did not mention). Never guess at who the member is; judge only the behaviour."
)

# Signals the model sees. Everything here is a behavioural feature; nothing identifies anyone.
CONTEXT_FEATURES = (
    "amount", "transaction_type", "channel", "mcc_risk_category", "auth_method",
    "amount_zscore_90d", "amount_ratio_avg_90d", "member_avg_amount_90d", "member_txn_count_90d",
    "txn_count_1h", "txn_count_24h", "small_amount_count_1h", "cnp_txn_count_10m", "amount_sum_24h",
    "distance_from_home_km", "implied_speed_kmh", "is_impossible_travel", "is_new_device", "device_member_count",
    "is_first_time_merchant", "merchant_risk_score", "is_new_payee", "payee_member_count",
    "payee_global_age_days", "account_age_days", "profile_changed_72h", "password_reset_72h",
    "hours_since_profile_change", "is_new_channel", "is_night", "hour_of_day_rarity",
    "is_duplicate_check_deposit", "deposit_sum_72h", "graph_component_size",
)


@dataclass
class SecondOpinion:
    verdict: str
    confidence: float
    reasoning: str
    agrees_with_rules: bool
    additional_signals: list[str] = field(default_factory=list)
    model: str = ""
    latency_ms: float = 0.0
    fallback: str | None = None  # why the rule-only decision was used, if it was

    def as_dict(self) -> dict[str, Any]:
        return {"verdict": self.verdict, "confidence": round(self.confidence, 3), "reasoning": self.reasoning,
                "agrees_with_rules": self.agrees_with_rules, "additional_signals": self.additional_signals,
                "model": self.model, "latency_ms": round(self.latency_ms, 2), "fallback": self.fallback}


def build_input(features: dict[str, Any], fired: list[dict[str, Any]], score: int, band: str) -> dict[str, Any]:
    def clean(v: Any) -> Any:
        if isinstance(v, float):
            return round(v, 3)
        return v
    return {
        "rule_engine": {"score": score, "band": band,
                        "fired_rules": [{"name": f["name"], "score": f["score"], "typology": f["typology"]} for f in fired]},
        "signals": {k: clean(features.get(k)) for k in CONTEXT_FEATURES if features.get(k) is not None},
    }


def validate_output(data: Any) -> SecondOpinion:
    if not isinstance(data, dict):
        raise ValueError("output is not an object")
    v = data.get("verdict")
    c = data.get("confidence")
    r = data.get("reasoning")
    a = data.get("agrees_with_rules")
    s = data.get("additional_signals", [])
    if v not in VERDICTS:
        raise ValueError("bad verdict")
    if not isinstance(c, (int, float)) or isinstance(c, bool) or not 0 <= c <= 1:
        raise ValueError("bad confidence")
    if not isinstance(r, str) or not r.strip() or len(r) > 800:
        raise ValueError("bad reasoning")
    if not isinstance(a, bool):
        raise ValueError("bad agrees_with_rules")
    if not isinstance(s, list) or not all(isinstance(x, str) for x in s):
        raise ValueError("bad additional_signals")
    return SecondOpinion(v, float(c), r.strip(), a, [x[:120] for x in s[:6]])


class SecondOpinionModel(Protocol):
    name: str

    def review(self, payload: dict[str, Any], budget_ms: float,
               features: dict[str, Any] | None = None) -> SecondOpinion: ...


class SentinelSecondOpinion:
    """The institution's own approved Sentinel model behind the second-opinion contract."""

    def __init__(self, model: Any, version: int):
        from services.models.sentinel import LIKELY_FRAUD, LIKELY_LEGIT, MODEL_NAME
        self.model, self.version = model, version
        self.cut_fraud, self.cut_legit = LIKELY_FRAUD, LIKELY_LEGIT
        self.name = f"{MODEL_NAME} v{version}"

    def review(self, payload: dict[str, Any], budget_ms: float, features: dict[str, Any] | None = None) -> SecondOpinion:
        t0 = time.perf_counter()
        if features is None:
            raise ValueError("Sentinel needs the transaction's feature row")
        p, up, down = self.model.predict_one(features)
        if p >= self.cut_fraud:
            verdict, conf = "likely_fraud", p
        elif p <= self.cut_legit:
            verdict, conf = "likely_legit", 1.0 - p
        else:
            verdict, conf = "needs_review", 1.0 - p if p < 0.5 else p
        band = payload.get("rule_engine", {}).get("band", "approve")
        concern = band in ("suspicious", "critical")
        agrees = (verdict == "likely_fraud") == concern if verdict != "needs_review" else concern
        pct = f"{p * 100:.1f}%" if p < 0.995 else ">99.5%"
        drivers = "; ".join(f"{lbl.lower()}: {val}" for lbl, val, _ in up) or "no strong risk signal"
        calm = "; ".join(f"{lbl.lower()}: {val}" for lbl, val, _ in down[:2])
        reasoning = (f"Estimated fraud probability {pct}, calibrated on this institution's confirmed outcomes. "
                     f"Raising it: {drivers}." + (f" Lowering it: {calm}." if calm else ""))
        names = " ".join(f["name"].lower() for f in payload.get("rule_engine", {}).get("fired_rules", []))
        extra = [f"{lbl}: {val}" for lbl, val, _ in up if lbl.split()[0].lower() not in names][:4]
        return SecondOpinion(verdict, round(float(conf), 4), reasoning[:800], agrees, extra, self.name,
                             (time.perf_counter() - t0) * 1e3)


class OllamaSecondOpinion:
    def __init__(self, endpoint: str, model: str, client: httpx.Client | None = None):
        self.endpoint, self.model = endpoint.rstrip("/"), model
        self.name = f"ollama:{model}"
        self.client = client or httpx.Client()

    def review(self, payload: dict[str, Any], budget_ms: float, features: dict[str, Any] | None = None) -> SecondOpinion:
        body = orjson.dumps(payload).decode()
        assert_no_pii(body)
        t0 = time.perf_counter()
        r = self.client.post(f"{self.endpoint}/api/chat", timeout=budget_ms / 1000, json={
            "model": self.model, "stream": False, "format": OUTPUT_SCHEMA, "options": {"temperature": 0},
            "messages": [{"role": "system", "content": SYSTEM_PROMPT}, {"role": "user", "content": body}]})
        r.raise_for_status()
        out = validate_output(orjson.loads(r.json()["message"]["content"]))
        out.model, out.latency_ms = self.name, (time.perf_counter() - t0) * 1e3
        return out


class OpenAICompatibleSecondOpinion:
    """vLLM or llama.cpp server exposing /v1/chat/completions with JSON-schema guided output."""

    def __init__(self, endpoint: str, model: str, client: httpx.Client | None = None):
        self.endpoint, self.model = endpoint.rstrip("/"), model
        self.name = f"openai-compatible:{model}"
        self.client = client or httpx.Client()

    def review(self, payload: dict[str, Any], budget_ms: float, features: dict[str, Any] | None = None) -> SecondOpinion:
        body = orjson.dumps(payload).decode()
        assert_no_pii(body)
        t0 = time.perf_counter()
        r = self.client.post(f"{self.endpoint}/v1/chat/completions", timeout=budget_ms / 1000, json={
            "model": self.model, "temperature": 0, "max_tokens": 300,
            "response_format": {"type": "json_schema", "json_schema": {"name": "second_opinion", "schema": OUTPUT_SCHEMA}},
            "messages": [{"role": "system", "content": SYSTEM_PROMPT}, {"role": "user", "content": body}]})
        r.raise_for_status()
        out = validate_output(orjson.loads(r.json()["choices"][0]["message"]["content"]))
        out.model, out.latency_ms = self.name, (time.perf_counter() - t0) * 1e3
        return out


def make_model(mode: str, endpoint: str, model: str) -> SecondOpinionModel | None:
    """A self-hosted language model shared by all institutions, or None for 'sentinel'
    (each institution's own approved model, see services.models.registry.make_router)."""
    if mode == "ollama":
        return OllamaSecondOpinion(endpoint, model)
    if mode == "openai_compatible":
        return OpenAICompatibleSecondOpinion(endpoint, model)
    if mode == "sentinel":
        return None
    raise ValueError(f"unknown second-opinion mode {mode!r} (sentinel, ollama, openai_compatible)")


def review_with_budget(model: SecondOpinionModel, payload: dict[str, Any], budget_ms: float,
                       features: dict[str, Any] | None = None) -> SecondOpinion | None:
    """Call the model; on timeout, transport error or invalid output return None-equivalent
    fallback record so the orchestrator uses the rule decision and logs why."""
    t0 = time.perf_counter()
    try:
        out = model.review(payload, budget_ms, features)
    except httpx.TimeoutException:
        return SecondOpinion("needs_review", 0.0, "Second opinion unavailable.", False, [], model.name,
                             (time.perf_counter() - t0) * 1e3, fallback="timeout")
    except Exception as exc:  # noqa: BLE001 - any failure means "use the rules alone"
        return SecondOpinion("needs_review", 0.0, "Second opinion unavailable.", False, [], model.name,
                             (time.perf_counter() - t0) * 1e3, fallback=f"error:{type(exc).__name__}")
    if out.latency_ms > budget_ms:
        out.fallback = "over_budget"
    return out


def in_qc_sample(transaction_id: str, rate: float) -> bool:
    """Deterministic sample: the same transaction is always in or out (reproducible audits)."""
    if rate <= 0:
        return False
    h = int.from_bytes(hashlib.sha256(transaction_id.encode()).digest()[:8], "big")
    return h / 2**64 < rate
