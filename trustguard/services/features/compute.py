"""Feature derivation.

`derive_features` is a pure function of (transaction, snapshot of state just
before the transaction). It performs no I/O. The online path feeds it a
snapshot read from Redis; the offline path feeds it a snapshot from an
in-memory replay. Same function, same inputs, same outputs: that is the whole
online/offline parity story.

Point-in-time correctness comes from one discipline: read the snapshot, derive
the features, and only then fold the transaction into the state.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from math import sqrt
from typing import Any
from zoneinfo import ZoneInfo

from services.common.schema import Transaction
from services.features.catalog import FEATURE_NAMES
from services.features.geo import haversine_km
from services.features.mcc import mcc_risk_category, merchant_risk_score
from services.features.state import (
    CHANNEL_CODE,
    DAY,
    TYPE_CHECK_DEPOSIT,
    TYPE_CNP,
    MemberState,
    is_physical,
    window_stats,
)

# ---------------------------------------------------------------------------
# Tunable constants (documented in docs/feature-catalog.md)
# ---------------------------------------------------------------------------

MIN_HISTORY_FOR_ZSCORE = 5        # prior outgoing transactions needed for amount_zscore_90d
MIN_HISTORY_FOR_MCC_ZSCORE = 3    # prior transactions in the category for the per-MCC z-score
MIN_HISTORY_FOR_HOUR = 20         # prior transactions needed for hour_of_day_rarity
MIN_HISTORY_FOR_NEW_CHANNEL = 10
SMALL_AMOUNT = 5.00               # "tiny charge" threshold for card-testing detection
IMPOSSIBLE_SPEED_KMH = 900.0      # faster than a commercial jet
IMPOSSIBLE_MIN_DISTANCE_KM = 150.0
PROFILE_WINDOW_S = 72 * 3600
DUPLICATE_CHECK_WINDOW_S = 30 * DAY

# Graph linking. Members are joined into one component when they share a
# device, or when they are among several first-time senders to the same payee
# within a week. Entities shared by more than the cap are treated as hubs (a
# kiosk in a branch lobby, a utility company) and never create links, otherwise
# the whole membership would collapse into one giant component.
DEVICE_HUB_CAP = 20
PAYEE_HUB_CAP = 15
PAYEE_BURST_MIN_NEW_SENDERS = 2
PAYEE_BURST_WINDOW_S = 7 * DAY
TRANSFER_TYPES = frozenset({"p2p", "wire", "ach"})


@dataclass(slots=True)
class FeatureInput:
    """The subset of a transaction the feature layer needs, in plain Python types."""

    transaction_id: str
    member_id: str
    ts: float                      # epoch seconds, UTC
    amount: float
    txn_type: str
    direction: str
    channel: str
    local_hour: int                # hour of day in the institution's time zone
    local_dow: int                 # 0 = Monday
    mcc: str | None = None
    merchant_id: str | None = None
    merchant_country: str | None = None
    auth_method: str | None = None
    device_id: str | None = None
    payee: str | None = None       # payee token (or check drawer token for deposits)
    geo_lat: float | None = None
    geo_lon: float | None = None
    is_new_payee_src: bool | None = None   # the source system's own flag, if any


def feature_input_from_txn(txn: Transaction, tz: ZoneInfo) -> FeatureInput:
    local = txn.timestamp.astimezone(tz)
    return FeatureInput(
        transaction_id=txn.transaction_id,
        member_id=txn.member_id,
        ts=txn.timestamp.timestamp(),
        amount=float(txn.amount),
        txn_type=txn.transaction_type.value,
        direction=txn.direction.value,
        channel=txn.channel.value,
        local_hour=local.hour,
        local_dow=local.weekday(),
        mcc=txn.mcc,
        merchant_id=txn.merchant_id,
        merchant_country=txn.merchant_country,
        auth_method=txn.auth_method.value if txn.auth_method else None,
        device_id=txn.device_id,
        payee=txn.payee_account_hash,
        geo_lat=txn.geo_lat,
        geo_lon=txn.geo_lon,
        is_new_payee_src=txn.is_new_payee,
    )


def local_hour_dow(ts: float, tz: ZoneInfo) -> tuple[int, int]:
    local = datetime.fromtimestamp(ts, tz)
    return local.hour, local.weekday()


@dataclass(slots=True)
class Snapshot:
    """Everything known about the member and the entities in a transaction, as of just before it."""

    member: MemberState
    # device: when this member first used it, how many members have used it
    dev_member_first_seen: float | None = None
    dev_member_count: int = 0
    # payee: this member's first payment, all payers, recent first-time payers, first payment ever
    payee_member_first_seen: float | None = None
    payee_member_count: int = 0
    payee_new_members_7d: int = 0
    payee_global_first_seen: float | None = None
    # merchant: transactions seen and fraud confirmed (labels known so far)
    merchant_txn_count: int = 0
    merchant_fraud_known: int = 0
    # graph: size of the member's linked component
    component_size: int = 1


def uses_payee_graph(fi: FeatureInput) -> bool:
    """Payee history is tracked for outgoing money only (a check drawer is not a payee)."""
    return fi.payee is not None and fi.direction == "debit"


def link_plan(fi: FeatureInput, snap: Snapshot) -> tuple[bool, bool]:
    """Should this transaction link the member to others via its device or payee?

    Both state backends call this so they make identical linking decisions.
    """
    link_device = (
        fi.device_id is not None
        and snap.dev_member_first_seen is None
        and 2 <= snap.dev_member_count + 1 <= DEVICE_HUB_CAP
    )
    link_payee = (
        uses_payee_graph(fi)
        and fi.txn_type in TRANSFER_TYPES
        and snap.payee_member_first_seen is None
        and snap.payee_new_members_7d + 1 >= PAYEE_BURST_MIN_NEW_SENDERS
        and snap.payee_member_count + 1 <= PAYEE_HUB_CAP
    )
    return link_device, link_payee


def derive_features(fi: FeatureInput, snap: Snapshot) -> dict[str, Any]:
    st = snap.member
    ts = fi.ts
    amount = fi.amount
    is_debit = fi.direction == "debit"
    cur_channel = CHANNEL_CODE[fi.channel]

    # ----- one backwards pass over the last 7 days of events -----
    c1 = c10 = c60 = c24 = c7 = 0
    s1 = s10 = s60 = s24 = s7 = 0.0
    cnp10 = small1h = 0
    dep_count_7d = 0
    dep_sum_7d = dep_sum_72h = 0.0
    switches = 0
    channels_1h = {cur_channel}
    walk_channel = cur_channel
    last_ts: float | None = None
    for e in reversed(st["ev"]):
        dt = ts - e[0]
        if dt < 0:
            continue          # recorded after this transaction (late arrival): not history
        if dt >= 604_800:
            break
        if last_ts is None:
            last_ts = e[0]
        e_amount, e_channel, e_type = e[1], e[2], e[3]
        if e_type == TYPE_CHECK_DEPOSIT:
            dep_count_7d += 1
            dep_sum_7d += e_amount
            if dt < 259_200:
                dep_sum_72h += e_amount
        else:
            c7 += 1
            s7 += e_amount
            if dt < 86_400:
                c24 += 1
                s24 += e_amount
                if dt < 3_600:
                    c60 += 1
                    s60 += e_amount
                    if e_amount < SMALL_AMOUNT:
                        small1h += 1
                    if dt < 600:
                        c10 += 1
                        s10 += e_amount
                        if e_type == TYPE_CNP:
                            cnp10 += 1
                        if dt < 60:
                            c1 += 1
                            s1 += e_amount
        if dt < 86_400:
            if e_channel != walk_channel:
                switches += 1
            walk_channel = e_channel
            if dt < 3_600:
                channels_1h.add(e_channel)

    # ----- amount versus the member's own history (outgoing money only) -----
    z = z_mcc = ratio = avg90 = None
    day = int(ts // DAY)
    n90, sum90, sq90 = window_stats(st["amt"], day)
    if n90 > 0:
        avg90 = sum90 / n90
    if is_debit and n90 >= MIN_HISTORY_FOR_ZSCORE and avg90:
        # Floor the spread: a member who always spends exactly 9.99 would
        # otherwise produce an astronomical z-score for a 12.00 purchase.
        std = sqrt(max(sq90 / n90 - avg90 * avg90, 0.0))
        z = (amount - avg90) / max(std, 0.1 * avg90, 1.0)
        ratio = amount / avg90
    if is_debit and fi.mcc:
        agg = st["mcc"].get(fi.mcc)
        if agg is not None:
            n_m, sum_m, sq_m = window_stats(agg, day)
            if n_m >= MIN_HISTORY_FOR_MCC_ZSCORE:
                mean_m = sum_m / n_m
                std_m = sqrt(max(sq_m / n_m - mean_m * mean_m, 0.0))
                z_mcc = (amount - mean_m) / max(std_m, 0.1 * mean_m, 1.0)

    # ----- geography -----
    dist_home = dist_last = mins_geo = speed = None
    impossible = False
    if fi.geo_lat is not None and fi.geo_lon is not None:
        home = st.get("home") or st.get("lh")
        if home:
            dist_home = haversine_km(home[0], home[1], fi.geo_lat, fi.geo_lon)
        geo = st.get("geo")
        if geo is not None and is_physical(fi.txn_type, fi.channel) and ts >= geo[2]:
            dist_last = haversine_km(geo[0], geo[1], fi.geo_lat, fi.geo_lon)
            elapsed = ts - geo[2]
            mins_geo = elapsed / 60.0
            # Floor elapsed time at one minute so two swipes seconds apart in the
            # same shopping centre do not divide by nearly zero.
            speed = dist_last / (max(elapsed, 60.0) / 3600.0)
            impossible = dist_last > IMPOSSIBLE_MIN_DISTANCE_KM and speed > IMPOSSIBLE_SPEED_KMH

    # ----- device -----
    is_new_device = False
    device_age = device_members = None
    if fi.device_id:
        is_new_device = snap.dev_member_first_seen is None
        device_age = 0.0 if is_new_device else max(0.0, (ts - snap.dev_member_first_seen) / DAY)
        device_members = snap.dev_member_count + (1 if is_new_device else 0)

    # ----- merchant -----
    first_time_merchant = bool(fi.merchant_id) and fi.merchant_id not in st["mer"]
    m_risk = m_count = None
    if fi.merchant_id:
        m_count = snap.merchant_txn_count
        m_risk = merchant_risk_score(fi.mcc, snap.merchant_txn_count, snap.merchant_fraud_known)
    elif fi.mcc:
        m_risk = merchant_risk_score(fi.mcc, 0, 0)

    # ----- time of day -----
    hour = fi.local_hour
    rarity = None
    total = st["n"]
    if total >= MIN_HISTORY_FOR_HOUR:
        hr = st["hr"]
        near = hr[(hour - 1) % 24] + hr[hour] + hr[(hour + 1) % 24]
        rarity = 1.0 - near / total

    # ----- payee -----
    new_payee = bool(fi.is_new_payee_src) if is_debit else False
    payee_age = payee_global_age = payee_members = payee_new_7d = None
    if uses_payee_graph(fi):
        new_payee = snap.payee_member_first_seen is None
        payee_age = 0.0 if new_payee else max(0.0, (ts - snap.payee_member_first_seen) / DAY)
        payee_global_age = (0.0 if snap.payee_global_first_seen is None
                            else max(0.0, (ts - snap.payee_global_first_seen) / DAY))
        payee_members = snap.payee_member_count + (1 if new_payee else 0)
        payee_new_7d = snap.payee_new_members_7d + (1 if new_payee else 0)

    # ----- account and profile -----
    joined = st.get("joined")
    first_seen = st.get("first")
    pe = st["pe"]

    def _within(key: str) -> bool:
        t = pe.get(key)
        return t is not None and 0 <= ts - t <= PROFILE_WINDOW_S

    email_c, phone_c, addr_c = _within("email"), _within("phone"), _within("address")
    profile_times = [t for t in (pe.get("email"), pe.get("phone"), pe.get("address"))
                     if t is not None and t <= ts]
    hours_since_profile = (ts - max(profile_times)) / 3600.0 if profile_times else None

    # ----- channel -----
    new_channel = total >= MIN_HISTORY_FOR_NEW_CHANNEL and fi.channel not in st["ch"]

    # ----- duplicate check deposit -----
    dup_check = False
    if fi.txn_type == "check_deposit" and fi.payee:
        for c_ts, c_amount, c_drawer in st["chk"]:
            if (c_drawer == fi.payee and abs(c_amount - amount) < 0.005
                    and 0 <= ts - c_ts <= DUPLICATE_CHECK_WINDOW_S):
                dup_check = True
                break

    r2, r4 = _r2, _r4
    return {
        "amount": amount,
        "transaction_type": fi.txn_type,
        "direction": fi.direction,
        "channel": fi.channel,
        "mcc": fi.mcc,
        "merchant_country": fi.merchant_country,
        "auth_method": fi.auth_method,
        "txn_count_1m": c1, "txn_count_10m": c10, "txn_count_1h": c60,
        "txn_count_24h": c24, "txn_count_7d": c7,
        "amount_sum_1m": r2(s1), "amount_sum_10m": r2(s10), "amount_sum_1h": r2(s60),
        "amount_sum_24h": r2(s24), "amount_sum_7d": r2(s7),
        "cnp_txn_count_10m": cnp10,
        "small_amount_count_1h": small1h,
        "minutes_since_last_txn": r2((ts - last_ts) / 60.0) if last_ts is not None else None,
        "amount_zscore_90d": r4(z),
        "amount_zscore_mcc_90d": r4(z_mcc),
        "amount_ratio_avg_90d": r4(ratio),
        "member_txn_count_90d": n90,
        "member_avg_amount_90d": r2(avg90),
        "distance_from_home_km": r2(dist_home),
        "distance_from_last_txn_km": r2(dist_last),
        "minutes_since_last_geo_txn": r2(mins_geo),
        "implied_speed_kmh": r2(speed),
        "is_impossible_travel": impossible,
        "is_new_device": is_new_device,
        "device_age_days": r2(device_age),
        "device_member_count": device_members,
        "is_first_time_merchant": first_time_merchant,
        "merchant_risk_score": m_risk,
        "mcc_risk_category": mcc_risk_category(fi.mcc),
        "merchant_txn_count": m_count,
        "local_hour": hour,
        "is_weekend": fi.local_dow >= 5,
        "is_night": hour < 5,
        "hour_of_day_rarity": r4(rarity),
        "is_new_payee": new_payee,
        "payee_age_days": r2(payee_age),
        "payee_global_age_days": r2(payee_global_age),
        "payee_member_count": payee_members,
        "payee_new_member_count_7d": payee_new_7d,
        "account_age_days": r2(max(0.0, (ts - joined) / DAY)) if joined is not None else None,
        "days_since_first_txn": r2(max(0.0, (ts - first_seen) / DAY)) if first_seen is not None else None,
        "email_changed_72h": email_c,
        "phone_changed_72h": phone_c,
        "address_changed_72h": addr_c,
        "profile_changed_72h": email_c or phone_c or addr_c,
        "password_reset_72h": _within("pw"),
        "hours_since_profile_change": r2(hours_since_profile),
        "is_new_channel": new_channel,
        "channel_switch_count_24h": switches,
        "distinct_channels_1h": len(channels_1h),
        "check_deposit_count_7d": dep_count_7d,
        "check_deposit_sum_7d": r2(dep_sum_7d),
        "deposit_sum_72h": r2(dep_sum_72h),
        "is_duplicate_check_deposit": dup_check,
        "graph_component_size": snap.component_size,
    }


def _r2(v: float | None) -> float | None:
    return None if v is None else round(v, 2)


def _r4(v: float | None) -> float | None:
    return None if v is None else round(v, 4)


# Guard against the catalog and the derivation drifting apart.
_PROBE_KEYS: tuple[str, ...] | None = None


def derived_feature_names() -> tuple[str, ...]:
    global _PROBE_KEYS
    if _PROBE_KEYS is None:
        from services.features.state import new_member_state

        probe = FeatureInput("probe", "probe", 1_700_000_000.0, 1.0, "card_present", "debit",
                             "pos", 12, 0)
        _PROBE_KEYS = tuple(derive_features(probe, Snapshot(member=new_member_state())))
    return _PROBE_KEYS


assert derived_feature_names() == FEATURE_NAMES, (
    "derive_features output does not match the feature catalog: "
    f"{set(derived_feature_names()) ^ set(FEATURE_NAMES)}"
)
