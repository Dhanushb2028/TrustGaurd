"""Merchant category code (MCC) risk reference data.

The categories reflect where card and payment fraud concentrates in practice:
anything that converts quickly to cash or resellable goods (money transfer,
quasi-cash, gift cards, electronics, jewelry) and merchant types favoured for
card testing (digital goods, small online charities, direct marketing).

This is a static prior. The per-merchant risk score blends it with the fraud
actually confirmed at each merchant (see `merchant_risk_score`). Institutions
can override the table per tenant in a later phase.
"""

from __future__ import annotations

HIGH_RISK_MCC = frozenset({
    "4829",  # wire transfer and money orders
    "6051",  # quasi-cash: crypto, prepaid loads, foreign currency
    "6540",  # stored value card purchase or load
    "6211",  # securities brokers and dealers
    "7995",  # betting and gambling
    "5967",  # direct marketing, inbound teleservices
    "5966",  # direct marketing, outbound telemarketing
    "5816",  # digital goods: games
    "5817",  # digital goods: applications
    "5818",  # digital goods: large digital goods merchant
    "5944",  # jewelry, watches
    "4816",  # computer network and information services
})

MEDIUM_RISK_MCC = frozenset({
    "5732",  # electronics stores
    "5734",  # computer software stores
    "5045",  # computers and peripherals
    "5310",  # discount stores (gift card purchases)
    "5311",  # department stores
    "5999",  # miscellaneous retail
    "5815",  # digital goods: media
    "4814",  # telecommunication services
    "4121",  # taxis and rideshare
    "4511",  # airlines
    "7011",  # lodging
    "5541",  # service stations
    "5542",  # automated fuel dispensers
    "6011",  # ATM cash disbursement
    "8398",  # charitable organizations (popular for card testing)
    "5411",  # grocery stores (gift card racks)
})

# Prior probability that a transaction in the category is fraudulent, used as
# the Bayesian prior for merchants with little history.
PRIOR_FRAUD_RATE = {"low": 0.0005, "medium": 0.002, "high": 0.008, "unknown": 0.002}


def mcc_risk_category(mcc: str | None) -> str:
    if not mcc:
        return "unknown"
    if mcc in HIGH_RISK_MCC:
        return "high"
    if mcc in MEDIUM_RISK_MCC:
        return "medium"
    return "low"


# Weight of the prior, expressed as a number of pseudo-transactions. A merchant
# needs a few hundred real transactions before its own history dominates.
_PRIOR_STRENGTH = 200.0
# The smoothed fraud rate that maps to a score of 1.0.
_RATE_AT_MAX_SCORE = 0.02


def merchant_risk_score(mcc: str | None, txn_count: int, confirmed_fraud_count: int) -> float:
    """Score in [0, 1] from the category prior and the merchant's confirmed fraud.

    smoothed_rate = (confirmed_fraud + prior * K) / (transactions + K)
    score         = min(1, smoothed_rate / 2%)

    Only fraud labels that were already known at the time of the transaction
    are counted by the callers, so the score is free of label leakage.
    """
    prior = PRIOR_FRAUD_RATE[mcc_risk_category(mcc)]
    fraud = max(0, confirmed_fraud_count)
    rate = (fraud + prior * _PRIOR_STRENGTH) / (max(0, txn_count) + _PRIOR_STRENGTH)
    return round(min(1.0, rate / _RATE_AT_MAX_SCORE), 4)
