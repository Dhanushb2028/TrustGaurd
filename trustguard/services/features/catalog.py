"""The feature catalog: the single list of signals the platform can reason about.

The rule engine, the rule linter, the rule generator prompt, and the offline
training tables all read this catalog. A rule that references a feature that is
not listed here is rejected, which is how AI-proposed rules are kept grounded in
data that really exists.

Conventions
-----------
* Every feature describes the world *just before* the transaction being scored.
  The transaction itself is never counted in its own history. That one rule is
  what makes online scoring and offline training agree and keeps training free
  of leakage.
* Boolean features are never null (unknown is False).
* Numeric features are null when there is not enough history to compute them.
* No feature uses age, race, gender, national origin, or any other protected
  characteristic. Location features describe where a transaction happened
  relative to the member's own pattern, not who the member is.
"""

from __future__ import annotations

from dataclasses import dataclass

CATALOG_VERSION = "1.0.0"


@dataclass(frozen=True, slots=True)
class FeatureSpec:
    name: str
    dtype: str        # "bool" | "int" | "float" | "str"
    family: str
    description: str
    nullable: bool = False


def _f(name: str, dtype: str, family: str, description: str, nullable: bool | None = None) -> FeatureSpec:
    if nullable is None:
        nullable = dtype in ("float", "str")
    return FeatureSpec(name, dtype, family, description, nullable)


FEATURES: tuple[FeatureSpec, ...] = (
    # --- transaction attributes (passed through so rules can reference them) ---
    _f("amount", "float", "transaction", "Transaction amount in the transaction currency.", False),
    _f("transaction_type", "str", "transaction",
       "card_present, card_not_present, ach, wire, p2p, atm, check_deposit, or bill_pay.", False),
    _f("direction", "str", "transaction", "debit (money out) or credit (money in).", False),
    _f("channel", "str", "transaction", "pos, online, mobile_app, branch, atm, or phone.", False),
    _f("mcc", "str", "transaction", "Merchant category code, when a merchant is involved."),
    _f("merchant_country", "str", "transaction", "ISO country of the merchant."),
    _f("auth_method", "str", "transaction",
       "chip, swipe, contactless, password, biometric, or otp."),

    # --- velocity: outgoing transactions in the trailing window ---
    _f("txn_count_1m", "int", "velocity", "Outgoing transactions in the previous 1 minute."),
    _f("txn_count_10m", "int", "velocity", "Outgoing transactions in the previous 10 minutes."),
    _f("txn_count_1h", "int", "velocity", "Outgoing transactions in the previous hour."),
    _f("txn_count_24h", "int", "velocity", "Outgoing transactions in the previous 24 hours."),
    _f("txn_count_7d", "int", "velocity", "Outgoing transactions in the previous 7 days."),
    _f("amount_sum_1m", "float", "velocity", "Total outgoing amount in the previous 1 minute.", False),
    _f("amount_sum_10m", "float", "velocity", "Total outgoing amount in the previous 10 minutes.", False),
    _f("amount_sum_1h", "float", "velocity", "Total outgoing amount in the previous hour.", False),
    _f("amount_sum_24h", "float", "velocity", "Total outgoing amount in the previous 24 hours.", False),
    _f("amount_sum_7d", "float", "velocity", "Total outgoing amount in the previous 7 days.", False),
    _f("cnp_txn_count_10m", "int", "velocity",
       "Card-not-present transactions in the previous 10 minutes. Bursts indicate card testing."),
    _f("small_amount_count_1h", "int", "velocity",
       "Outgoing transactions under 5.00 in the previous hour. Fraudsters probe stolen cards "
       "with tiny charges before a large purchase."),
    _f("minutes_since_last_txn", "float", "velocity",
       "Minutes since the member's previous transaction of any kind."),

    # --- amount versus the member's own 90-day history ---
    _f("amount_zscore_90d", "float", "amount",
       "Standard deviations above (or below) the member's mean outgoing amount over the previous "
       "90 days. Null with fewer than 5 prior transactions or for incoming money."),
    _f("amount_zscore_mcc_90d", "float", "amount",
       "Same comparison restricted to the member's history in this merchant category. "
       "Null with fewer than 3 prior transactions in the category."),
    _f("amount_ratio_avg_90d", "float", "amount",
       "Amount divided by the member's average outgoing amount over the previous 90 days."),
    _f("member_txn_count_90d", "int", "amount",
       "Outgoing transactions in the previous 90 days (how much history backs the comparison)."),
    _f("member_avg_amount_90d", "float", "amount",
       "Member's average outgoing amount over the previous 90 days."),

    # --- geography ---
    _f("distance_from_home_km", "float", "geo",
       "Distance from the member's home location (declared, or learned from where they usually "
       "transact in person)."),
    _f("distance_from_last_txn_km", "float", "geo",
       "Distance from the member's previous in-person transaction. In-person transactions only."),
    _f("minutes_since_last_geo_txn", "float", "geo",
       "Minutes since the member's previous in-person transaction."),
    _f("implied_speed_kmh", "float", "geo",
       "Speed the member would have needed to travel between the previous in-person transaction "
       "and this one."),
    _f("is_impossible_travel", "bool", "geo",
       "True when the implied speed exceeds 900 km/h over more than 150 km: the card was "
       "physically used in two places no flight could connect."),

    # --- device ---
    _f("is_new_device", "bool", "device", "The member has never transacted from this device."),
    _f("device_age_days", "float", "device", "Days since this member first used this device."),
    _f("device_member_count", "int", "device",
       "Distinct members seen on this device, including this one. One device driving many "
       "accounts is a mule-ring and account-takeover signal.", True),

    # --- merchant ---
    _f("is_first_time_merchant", "bool", "merchant", "The member has never paid this merchant."),
    _f("merchant_risk_score", "float", "merchant",
       "0 to 1. Blends the merchant category's baseline fraud rate with fraud already confirmed "
       "at this specific merchant. 0.7 or more means heavy confirmed fraud."),
    _f("mcc_risk_category", "str", "merchant", "low, medium, high, or unknown.", False),
    _f("merchant_txn_count", "int", "merchant",
       "Transactions this institution has seen at the merchant (evidence behind the risk score).", True),

    # --- time of day ---
    _f("local_hour", "int", "time", "Hour of day (0 to 23) in the institution's time zone."),
    _f("is_weekend", "bool", "time", "Saturday or Sunday in the institution's time zone."),
    _f("is_night", "bool", "time", "Between midnight and 5 a.m. local time."),
    _f("hour_of_day_rarity", "float", "time",
       "1 minus the share of the member's past transactions within one hour of this time of day. "
       "Ordinary daytime activity scores about 0.6 to 0.85; 0.97 or more means the member "
       "essentially never transacts at this hour. Null with fewer than 20 prior transactions."),

    # --- payee (transfers, bill pay, and check drawers) ---
    _f("is_new_payee", "bool", "payee", "First time this member has sent money to this payee."),
    _f("payee_age_days", "float", "payee", "Days since the member first paid this payee."),
    _f("payee_global_age_days", "float", "payee",
       "Days since anyone at the institution first paid this payee."),
    _f("payee_member_count", "int", "payee",
       "Distinct members who have paid this payee, including this one.", True),
    _f("payee_new_member_count_7d", "int", "payee",
       "Members who paid this payee for the first time within the previous 7 days, including this "
       "one. A burst of first-time senders is the signature of a mule or scam collection account.", True),

    # --- account and profile ---
    _f("account_age_days", "float", "account", "Days since the member joined the institution."),
    _f("days_since_first_txn", "float", "account",
       "Days since TrustGuard first saw a transaction from this member. Use it to exclude the "
       "cold-start period, when everything looks new."),
    _f("email_changed_72h", "bool", "account", "Email address changed in the previous 72 hours."),
    _f("phone_changed_72h", "bool", "account", "Phone number changed in the previous 72 hours."),
    _f("address_changed_72h", "bool", "account", "Mailing address changed in the previous 72 hours."),
    _f("profile_changed_72h", "bool", "account",
       "Any of email, phone, or address changed in the previous 72 hours."),
    _f("password_reset_72h", "bool", "account", "Password or credentials reset in the previous 72 hours."),
    _f("hours_since_profile_change", "float", "account",
       "Hours since the most recent email, phone, or address change."),

    # --- channel behaviour ---
    _f("is_new_channel", "bool", "channel",
       "The member has never used this channel before (after at least 10 prior transactions)."),
    _f("channel_switch_count_24h", "int", "channel",
       "Number of times the member changed channel between consecutive transactions in the "
       "previous 24 hours, counting the switch into this transaction."),
    _f("distinct_channels_1h", "int", "channel",
       "Distinct channels used in the previous hour, including this one."),

    # --- deposits (check kiting, duplicate deposits, bust-out) ---
    _f("check_deposit_count_7d", "int", "deposit", "Check deposits in the previous 7 days."),
    _f("check_deposit_sum_7d", "float", "deposit", "Total check deposits in the previous 7 days.", False),
    _f("deposit_sum_72h", "float", "deposit",
       "Total check deposits in the previous 72 hours. Large outgoing transfers right after "
       "fresh deposits are the kiting and mule cash-out pattern.", False),
    _f("is_duplicate_check_deposit", "bool", "deposit",
       "A check from the same drawer for the same amount was deposited in the previous 30 days."),

    # --- graph ---
    _f("graph_component_size", "int", "graph",
       "Size of the member's linked group: members connected through shared devices or through "
       "payees that suddenly attracted several first-time senders. 1 means no links."),
)

FEATURE_NAMES: tuple[str, ...] = tuple(f.name for f in FEATURES)
FEATURE_INDEX: dict[str, FeatureSpec] = {f.name: f for f in FEATURES}

assert len(FEATURE_INDEX) == len(FEATURES), "duplicate feature name in catalog"


def catalog_as_dicts() -> list[dict[str, object]]:
    """Catalog in a plain form for docs, the linter, and model prompts."""
    return [
        {"name": f.name, "type": f.dtype, "family": f.family, "nullable": f.nullable,
         "description": f.description}
        for f in FEATURES
    ]
