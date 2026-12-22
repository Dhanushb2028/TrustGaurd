"""Synthetic data generator: realism guarantees the rest of the system relies on."""
from __future__ import annotations

import hashlib

import pyarrow.dataset as ds
import pyarrow.parquet as pq
import pytest

from data.synthetic.__main__ import config_for
from data.synthetic.generator import SyntheticGenerator
from services.ingestion.adapters import ADAPTERS, SimulatedCoreBankingAdapter
from services.ingestion.bulk import clean
from services.ingestion.normalize import parse_transaction

TYPOLOGIES = {"card_testing", "account_takeover", "stolen_card", "impossible_travel", "p2p_scam",
              "mule_network", "elder_exploitation", "bust_out", "ai_scam", "check_fraud"}


@pytest.fixture(scope="module")
def dataset(tmp_path_factory):
    out = tmp_path_factory.mktemp("synth")
    manifest = SyntheticGenerator(config_for("first-state-ccu", "quick")).generate(out)
    return out, manifest


def test_fraud_rate_is_in_the_realistic_band_and_every_typology_is_present(dataset):
    _, m = dataset
    assert 0.001 <= m["fraud_rate"] <= 0.003
    assert set(m["fraud_by_typology"]) == TYPOLOGIES
    assert m["is_demo_data"] is True and "SYNTHETIC" in m["notice"]


def test_all_five_personas_are_generated(dataset):
    assert set(dataset[1]["personas"]) == {"student", "retiree", "small_business_owner", "family", "frequent_traveler"}


def test_generation_is_deterministic_for_a_seed(dataset, tmp_path):
    out, m = dataset
    m2 = SyntheticGenerator(config_for("first-state-ccu", "quick")).generate(tmp_path)
    assert m2["transactions"] == m["transactions"] and m2["fraud_by_typology"] == m["fraud_by_typology"]
    def digest(root):
        f = sorted((root / "history").glob("*.parquet"))[0]
        t = pq.read_table(f, columns=["transaction_id", "member_id", "amount"]).to_pydict()
        return hashlib.sha256(repr(t).encode()).hexdigest()
    assert digest(out) == digest(tmp_path)


def test_export_holds_only_what_the_institution_would_know(dataset):
    out, m = dataset
    hist = ds.dataset(out / "history").to_table().to_pandas()
    assert "is_fraud" not in hist.columns and "persona" not in hist.columns     # ground truth lives in truth/ only
    truth = pq.read_table(out / "truth" / "ground_truth.parquet").to_pandas()
    fraud_ids = set(truth[truth.is_fraud].transaction_id)
    known = set(hist[hist.label == "fraud"].transaction_id)
    # Not every fraud is ever reported, and recent transactions have no label yet: both are
    # what a model trained on real institution data has to cope with.
    assert 0 < len(known & fraud_ids) < len(fraud_ids & set(hist.transaction_id))
    assert (hist.label == "unknown").any() and (hist.label_timestamp.dropna() >= hist.timestamp[hist.label_timestamp.notna()]).all()


def test_rows_pass_canonical_validation_through_the_simulated_core_adapter(dataset):
    out, _ = dataset
    f = sorted((out / "history").glob("*.parquet"))[-1]
    rows = pq.read_table(f).slice(0, 1500).to_pylist()
    for row in rows:
        parse_transaction(ADAPTERS["simcore"].to_canonical(SimulatedCoreBankingAdapter.encode(clean(row))),
                          trust_tenant_field=False)
