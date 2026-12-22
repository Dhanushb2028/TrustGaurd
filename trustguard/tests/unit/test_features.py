"""Feature computation: behaviour of the main fraud signals and point-in-time correctness."""
from __future__ import annotations

import itertools
import random

from services.features.backends import InMemoryBackend
from services.features.catalog import FEATURE_NAMES, FEATURES
from services.features.compute import FeatureInput, derive_features
from services.features.offline import replay

T = "tenant-test"
T0 = 1_790_000_000.0          # a fixed instant; every test is deterministic
HOUR, DAY = 3600.0, 86400.0
WILMINGTON, LOS_ANGELES = (39.7447, -75.5484), (34.0522, -118.2437)
_ids = itertools.count()


def fi(ts: float, amount: float = 25.0, member: str = "M1", **kw) -> FeatureInput:
    base = dict(transaction_id=f"t{next(_ids)}", member_id=member, ts=ts, amount=amount,
                txn_type="card_not_present", direction="debit", channel="online",
                local_hour=int(ts // 3600) % 24, local_dow=2, mcc="5999", merchant_id="MER1")
    base.update(kw)
    return FeatureInput(**base)


def step(backend: InMemoryBackend, f: FeatureInput) -> dict:
    """Exactly what the pipeline does: read state, derive features, then fold the transaction in."""
    snap = backend.read_snapshot(T, f)
    features = derive_features(f, snap)
    backend.apply_transaction(T, f, snap)
    return features


def test_feature_vector_matches_the_catalog_exactly():
    out = step(InMemoryBackend(), fi(T0))
    assert set(out) == set(FEATURE_NAMES)
    assert len(FEATURES) == len(set(FEATURE_NAMES)) >= 50


def test_first_transaction_has_no_history_based_scores():
    out = step(InMemoryBackend(), fi(T0))
    assert out["txn_count_24h"] == 0 and out["amount_zscore_90d"] is None and out["hour_of_day_rarity"] is None


def test_velocity_counts_only_prior_outgoing_transactions_inside_each_window():
    b = InMemoryBackend()
    step(b, fi(T0 - 2 * DAY))
    step(b, fi(T0 - 2 * HOUR))
    step(b, fi(T0 - 5 * 60, amount=3.0))
    step(b, fi(T0 - 20, amount=2.0))
    out = step(b, fi(T0, amount=900.0))
    assert (out["txn_count_1m"], out["txn_count_10m"], out["txn_count_1h"], out["txn_count_24h"], out["txn_count_7d"]) == (1, 2, 2, 3, 4)
    assert out["amount_sum_1h"] == 5.0 and out["small_amount_count_1h"] == 2   # the card-testing signature


def test_amount_zscore_flags_a_purchase_far_above_the_members_normal():
    b = InMemoryBackend()
    for i, amount in enumerate([20, 25, 30, 22, 28, 24, 26]):
        step(b, fi(T0 - (10 - i) * DAY, amount=amount))
    normal = derive_features(f := fi(T0, amount=27.0), b.read_snapshot(T, f))
    big = derive_features(f := fi(T0, amount=950.0), b.read_snapshot(T, f))
    assert abs(normal["amount_zscore_90d"]) < 1.5 and big["amount_zscore_90d"] > 10 and big["amount_ratio_avg_90d"] > 30


def test_impossible_travel_between_two_in_person_transactions():
    b = InMemoryBackend()
    pos = dict(txn_type="card_present", channel="pos")
    step(b, fi(T0, geo_lat=WILMINGTON[0], geo_lon=WILMINGTON[1], **pos))
    out = step(b, fi(T0 + 40 * 60, geo_lat=LOS_ANGELES[0], geo_lon=LOS_ANGELES[1], **pos))
    assert out["is_impossible_travel"] and out["implied_speed_kmh"] > 3000 and 3700 < out["distance_from_last_txn_km"] < 3900
    # The same trip with a realistic flight time is ordinary travel.
    b2 = InMemoryBackend()
    step(b2, fi(T0, geo_lat=WILMINGTON[0], geo_lon=WILMINGTON[1], **pos))
    assert not step(b2, fi(T0 + 9 * HOUR, geo_lat=LOS_ANGELES[0], geo_lon=LOS_ANGELES[1], **pos))["is_impossible_travel"]


def test_new_device_and_device_shared_across_members():
    b = InMemoryBackend()
    assert step(b, fi(T0, device_id="D1"))["is_new_device"] is True
    assert step(b, fi(T0 + 60, device_id="D1"))["is_new_device"] is False
    assert step(b, fi(T0 + 120, device_id=None))["is_new_device"] is False      # no device id: nothing to call new
    out = None
    for i, m in enumerate(["M2", "M3", "M4"]):
        out = step(b, fi(T0 + 200 + i, member=m, device_id="D1"))
    assert out["device_member_count"] == 4                                      # one device driving four accounts
    # The link created by a transaction is visible from the member's next transaction on.
    assert step(b, fi(T0 + 300, member="M4", device_id="D1"))["graph_component_size"] == 4


def test_payee_shared_by_first_time_senders_is_a_mule_signal():
    b = InMemoryBackend()
    p2p = dict(txn_type="p2p", channel="mobile_app", merchant_id=None, mcc=None, payee="payee_collector")
    out = None
    for i, m in enumerate(["M1", "M2", "M3", "M4", "M5"]):
        out = step(b, fi(T0 + i * HOUR, amount=900.0, member=m, **p2p))
    assert out["is_new_payee"] is True and out["payee_member_count"] == 5 and out["payee_new_member_count_7d"] == 5
    assert step(b, fi(T0 + 6 * HOUR, member="M1", **p2p))["is_new_payee"] is False


def test_profile_change_window_is_72_hours():
    b = InMemoryBackend()
    b.apply_member_event(T, "M1", "password_reset", T0)
    b.apply_member_event(T, "M1", "email_changed", T0 + 600)
    soon = derive_features(f := fi(T0 + HOUR), b.read_snapshot(T, f))
    later = derive_features(f := fi(T0 + 80 * HOUR), b.read_snapshot(T, f))
    assert soon["password_reset_72h"] and soon["email_changed_72h"] and soon["profile_changed_72h"]
    assert not later["profile_changed_72h"] and not later["password_reset_72h"]


def test_duplicate_check_deposit_same_drawer_same_amount():
    b = InMemoryBackend()
    dep = dict(txn_type="check_deposit", direction="credit", channel="mobile_app", merchant_id=None, mcc=None,
               payee="payee_drawer")
    assert step(b, fi(T0, amount=1250.00, **dep))["is_duplicate_check_deposit"] is False
    assert step(b, fi(T0 + DAY, amount=1250.00, **{**dep, "channel": "atm"}))["is_duplicate_check_deposit"] is True
    assert step(b, fi(T0 + 2 * DAY, amount=1300.00, **dep))["is_duplicate_check_deposit"] is False


def _random_history(n: int, seed: int = 7) -> list[FeatureInput]:
    rng = random.Random(seed)
    ts, out = T0, []
    for i in range(n):
        ts += rng.expovariate(1 / 1800)
        out.append(FeatureInput(
            transaction_id=f"h{i}", member_id=f"M{rng.randrange(6)}", ts=ts, amount=round(rng.lognormvariate(3.5, 1.0), 2),
            txn_type=rng.choice(["card_present", "card_not_present", "p2p"]), direction="debit",
            channel=rng.choice(["pos", "online", "mobile_app"]), local_hour=int(ts // 3600) % 24, local_dow=1,
            mcc=rng.choice(["5411", "5999", "5816"]), merchant_id=f"MER{rng.randrange(8)}",
            device_id=rng.choice([None, "D1", "D2", "D3"]), payee=rng.choice([None, "payee_a", "payee_b"]),
            geo_lat=39.7 + rng.random() / 10, geo_lon=-75.5 - rng.random() / 10))
    return out


def test_point_in_time_features_never_depend_on_later_transactions():
    """Replaying a prefix of history must give the same features as replaying all of it.
    If any feature peeked at the future (label leakage), the two runs would differ."""
    history = _random_history(400)
    full, prefix = InMemoryBackend(), InMemoryBackend()
    full_out = [step(full, f) for f in history]
    prefix_out = [step(prefix, f) for f in history[:250]]
    assert full_out[:250] == prefix_out


def test_fraud_label_affects_merchant_risk_only_after_it_became_known():
    class Sink:
        def __init__(self): self.rows = {}
        def add(self, f, features): self.rows[f.transaction_id] = features

    def at(ts, tid, merchant="MER-X"):
        return FeatureInput(transaction_id=tid, member_id="M1", ts=ts, amount=20.0, txn_type="card_not_present",
                            direction="debit", channel="online", local_hour=12, local_dow=1, mcc="5999", merchant_id=merchant)

    sink = Sink()
    # A fraud on day 0 at MER-X whose chargeback arrives on day 30.
    stream = [(at(T0, "fraud"), T0 + 30 * DAY), (at(T0 + 10 * DAY, "before_label"), None),
              (at(T0 + 31 * DAY, "after_label"), None)]
    stats = replay(T, stream, InMemoryBackend(), sink=sink)
    assert stats.labels_applied == 1
    # Ten days in, the chargeback has not arrived: the score may only drift down (more clean volume).
    assert sink.rows["before_label"]["merchant_risk_score"] <= sink.rows["fraud"]["merchant_risk_score"]
    assert sink.rows["after_label"]["merchant_risk_score"] > sink.rows["before_label"]["merchant_risk_score"]
