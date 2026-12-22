"""Policy table, explanations (faithfulness), PII redaction, Tier 2 second-opinion contract."""
from __future__ import annotations

from datetime import datetime, timezone

import httpx
import orjson
import pytest

from tests.helpers.heuristic import HeuristicSecondOpinion

from services.common.redaction import PiiLeak, assert_no_pii, find_pii, redact
from services.orchestrator import explain
from services.orchestrator.policy import decide
from services.rule_engine.engine import RuleSet
from services.small_lm.second_opinion import (
    OllamaSecondOpinion,
    build_input,
    in_qc_sample,
    review_with_budget,
    validate_output,
)


# ---------------------------------------------------------------- policy table (section 7)
@pytest.mark.parametrize("band,verdict,conf,level,expected", [
    ("approve", None, None, 0, "approve"),
    ("approve", None, None, 3, "approve"),
    ("uncertain", "likely_legit", 0.9, 1, "approve_logged"),
    ("uncertain", "likely_legit", 0.9, 3, "approve_logged"),
    ("uncertain", "needs_review", 0.5, 2, "flag"),
    ("uncertain", "likely_fraud", 0.95, 3, "flag"),
    ("suspicious", "likely_legit", 0.9, 2, "flag"),
    ("suspicious", "likely_fraud", 0.9, 1, "flag"),
    ("suspicious", "likely_fraud", 0.9, 2, "hold"),
    ("suspicious", "likely_fraud", 0.6, 2, "flag"),     # not high-confidence: a person decides
    ("critical", "likely_legit", 0.9, 1, "flag_urgent"),
    ("critical", "likely_legit", 0.9, 2, "hold"),
    ("critical", "needs_review", 0.5, 3, "hold"),
])
def test_policy_table(band, verdict, conf, level, expected):
    assert decide(band, verdict, conf, level).action == expected


def test_policy_falls_back_to_rules_when_second_opinion_unavailable():
    assert decide("uncertain", "needs_review", 0.0, 2, lm_fallback=True).action == "flag"
    assert decide("critical", None, None, 1, lm_ran=False).action == "flag_urgent"
    d = decide("critical", None, None, 2, lm_ran=False)
    assert d.action == "hold" and d.row == "critical/rule-only" and d.notify_analyst


def test_no_policy_row_ever_declines_autonomously():
    actions = {decide(b, v, c, lvl).action for b in ("approve", "uncertain", "suspicious", "critical")
               for v in ("likely_legit", "likely_fraud", "needs_review", None) for c in (0.0, 0.5, 0.99)
               for lvl in range(4)}
    assert actions <= {"approve", "approve_logged", "flag", "flag_urgent", "hold"}


# ---------------------------------------------------------------- explanations
RULES = [
    {"rule_id": "R-0001", "version": 1, "status": "active", "definition": {
        "id": "R-0001", "name": "High-value online purchase on a new device", "severity": "high", "score": 45,
        "typology": "account_takeover", "conditions": {"all": [
            {"feature": "transaction_type", "op": "eq", "value": "card_not_present"},
            {"feature": "amount_zscore_90d", "op": "gt", "value": 3},
            {"feature": "is_new_device", "op": "eq", "value": True}]},
        "explanation_template": "This ${amount} online purchase at {merchant_name} is {amount_zscore_90d:.1f} "
                                "standard deviations above normal, from a new device."}},
    {"rule_id": "R-0002", "version": 3, "status": "active", "definition": {
        "id": "R-0002", "name": "Purchase soon after a profile change", "severity": "medium", "score": 30,
        "typology": "account_takeover", "conditions": {"feature": "profile_changed_72h", "op": "eq", "value": True},
        "explanation_template": "Made after a profile change in the past 72 hours."}},
    {"rule_id": "R-0003", "version": 1, "status": "active", "definition": {
        "id": "R-0003", "name": "Burst of small charges", "severity": "high", "score": 50, "typology": "card_testing",
        "conditions": {"feature": "small_amount_count_1h", "op": "gte", "value": 5},
        "explanation_template": "{small_amount_count_1h} small charges in the past hour."}},
]
TXN = {"transaction_id": "T1", "amount": 642.18, "transaction_type": "card_not_present", "merchant_name": "Gadget Hub",
       "merchant_city": None, "channel": "online"}
FEATS = {"transaction_type": "card_not_present", "amount": 642.18, "amount_zscore_90d": 4.1, "is_new_device": True,
         "profile_changed_72h": True, "small_amount_count_1h": 0, "member_avg_amount_90d": 61.5,
         "member_txn_count_90d": 88, "device_member_count": 1}


def _fired(features):
    res = RuleSet.build("t", 1, RULES).evaluate(features, {"amount": TXN["amount"], "merchant_name": TXN["merchant_name"]})
    return res, [f.as_dict() for f in res.fired]


def test_explanations_are_faithful_and_layered():
    res, fired = _fired(FEATS)
    assert [f["rule_id"] for f in fired] == ["R-0001", "R-0002"]
    lm = {"verdict": "likely_fraud", "confidence": 0.86, "reasoning": "Signals line up.", "agrees_with_rules": True,
          "additional_signals": [], "fallback": None}
    e = explain.build(TXN, FEATS, fired, lm, res.band, res.score, "flag")
    assert explain.check_faithful(e, fired) == []
    assert e["one_line"].startswith("$642.18 online purchase at Gadget Hub: high-value online purchase")
    assert "(+1 more)" in e["one_line"]
    signals = {s["feature"]: s for b in e["analyst"]["rules"] for s in b["signals"]}
    assert set(signals) == {"amount_zscore_90d", "is_new_device", "profile_changed_72h"}
    assert "small_amount_count_1h" not in signals             # R-0003 did not fire, so it is never mentioned
    assert e["analyst"]["rules"][0]["text"].startswith("This $642.18 online purchase at Gadget Hub is 4.1")
    assert e["analyst"]["second_opinion"]["verdict"] == "likely_fraud"
    for word in ("fraud", "score", "rule", "risk"):
        assert word not in e["member"].lower()


def test_faithfulness_check_catches_invented_signals():
    res, fired = _fired(FEATS)
    e = explain.build(TXN, FEATS, fired, None, res.band, res.score, "flag")
    e["analyst"]["rules"][0]["signals"].append({"feature": "small_amount_count_1h", "label": "x", "value": "9", "normal": None})
    e["member"] = "Your fraud score was high."
    problems = explain.check_faithful(e, fired)
    assert any("small_amount_count_1h" in p for p in problems) and any("fraud" in p for p in problems)


def test_no_rule_fired_is_said_plainly():
    e = explain.build(TXN, FEATS, [], None, "approve", 0, "approve")
    assert e["one_line"].endswith("no rules fired") and explain.check_faithful(e, []) == []


def test_outreach_sms_has_no_links_and_asks_yes_no():
    ts = datetime(2026, 11, 17, 14, 0, tzinfo=timezone.utc)
    msg = explain.outreach_text(TXN, "First State Community Credit Union", ts)
    assert msg == ("First State Community Credit Union: Did you make a $642.18 purchase at Gadget Hub on Nov 17? "
                   "Reply YES or NO.")
    assert "http" not in msg and "www" not in msg
    p2p = explain.outreach_text({**TXN, "transaction_type": "p2p", "merchant_name": None, "amount": 1500}, "CU", ts)
    assert p2p == "CU: Did you send a $1,500.00 transfer to a new recipient on Nov 17? Reply YES or NO."


# ---------------------------------------------------------------- PII redaction (section 12)
@pytest.mark.parametrize("text,kind", [
    ("card 4111 1111 1111 1111", "pan"), ("member M0000183", "member_id"), ("from 203.0.113.7", "ipv4"),
    ("acct_" + "a" * 32, "token"), ("ssn 123-45-6789", "ssn"), ("email jane@example.org", "email"),
    ("call (302) 555-0142", "phone"), ("account 0004410003170", "long_digits"), ("FS-T0000201234", "synthetic_id"),
])
def test_pii_is_detected(text, kind):
    assert kind in find_pii(text)
    with pytest.raises(PiiLeak):
        assert_no_pii(text)
    assert kind not in find_pii(redact(text)) or kind == "pan"


def test_aggregates_are_not_mistaken_for_pii():
    assert_no_pii(orjson.dumps({"p99": 4.2, "alerts_per_day": 3.2, "fraud_rate": 0.00187, "n": 135392,
                                "feature": "amount_zscore_90d", "window": "2026-05-01T04:00:56+00:00"}).decode())


def test_second_opinion_input_never_contains_pii():
    _, fired = _fired(FEATS)
    payload = build_input({**FEATS, "member_id": "M0000183", "device_id": "FS-DEV-0000183-P1",
                           "ip_address": "203.0.113.7"}, fired, 75, "suspicious")
    text = orjson.dumps(payload).decode()
    assert_no_pii(text)
    assert "M0000183" not in text and "203.0.113.7" not in text


# ---------------------------------------------------------------- Tier 2
def test_second_opinion_contract_validates_model_output():
    _, fired = _fired(FEATS)
    out = HeuristicSecondOpinion().review(build_input(FEATS, fired, 75, "suspicious"), 300)
    v = validate_output({k: getattr(out, k) for k in ("verdict", "confidence", "reasoning", "agrees_with_rules",
                                                      "additional_signals")})
    assert v.verdict == "likely_fraud" and out.agrees_with_rules and 0 < out.confidence <= 1
    calm = HeuristicSecondOpinion().review(build_input(
        {"amount_zscore_90d": 0.4, "member_txn_count_90d": 120, "is_new_device": False, "is_first_time_merchant": False},
        [], 30, "uncertain"), 300)
    assert calm.verdict == "likely_legit"


def test_ollama_client_parses_schema_and_falls_back_on_timeout_or_bad_output():
    good = {"verdict": "likely_fraud", "confidence": 0.9, "reasoning": "Clear takeover pattern.",
            "agrees_with_rules": True, "additional_signals": ["new device"]}

    def handler(request: httpx.Request) -> httpx.Response:
        body = orjson.loads(request.content)
        assert body["format"]["required"][0] == "verdict" and body["options"]["temperature"] == 0
        return httpx.Response(200, json={"message": {"content": orjson.dumps(good).decode()}})
    m = OllamaSecondOpinion("http://lm", "llama3.1:8b", httpx.Client(transport=httpx.MockTransport(handler)))
    out = review_with_budget(m, {"signals": {"amount": 1.0}}, 300)
    assert out.verdict == "likely_fraud" and out.fallback is None and out.model == "ollama:llama3.1:8b"

    def slow(request):
        raise httpx.ReadTimeout("slow", request=request)
    m2 = OllamaSecondOpinion("http://lm", "x", httpx.Client(transport=httpx.MockTransport(slow)))
    assert review_with_budget(m2, {"signals": {}}, 300).fallback == "timeout"

    def bad(request):
        return httpx.Response(200, json={"message": {"content": '{"verdict": "maybe"}'}})
    m3 = OllamaSecondOpinion("http://lm", "x", httpx.Client(transport=httpx.MockTransport(bad)))
    assert review_with_budget(m3, {"signals": {}}, 300).fallback == "error:ValueError"

    calls = []
    m4 = OllamaSecondOpinion("http://lm", "x", httpx.Client(transport=httpx.MockTransport(lambda r: calls.append(r))))
    out4 = review_with_budget(m4, {"signals": {"note": "member M0000183"}}, 300)
    assert out4.fallback == "error:PiiLeak" and calls == []   # refused before anything was sent


def test_qc_sample_is_deterministic_and_close_to_rate():
    picks = [in_qc_sample(f"T{i}", 0.05) for i in range(20000)]
    assert picks == [in_qc_sample(f"T{i}", 0.05) for i in range(20000)]
    assert 0.04 < sum(picks) / len(picks) < 0.06 and not in_qc_sample("T1", 0)
