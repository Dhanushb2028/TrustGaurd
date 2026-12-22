# Feature catalog

Catalog version 1.0.0. Generated from `services/features/catalog.py` with `python -m services.features catalog --markdown`; do not edit by hand.

Every feature describes the member's history just before the transaction being scored. Rules may only reference the names below.

## Transaction

| Feature | Type | Null when unknown | Meaning |
|---|---|---|---|
| `amount` | float | no | Transaction amount in the transaction currency. |
| `transaction_type` | str | no | card_present, card_not_present, ach, wire, p2p, atm, check_deposit, or bill_pay. |
| `direction` | str | no | debit (money out) or credit (money in). |
| `channel` | str | no | pos, online, mobile_app, branch, atm, or phone. |
| `mcc` | str | yes | Merchant category code, when a merchant is involved. |
| `merchant_country` | str | yes | ISO country of the merchant. |
| `auth_method` | str | yes | chip, swipe, contactless, password, biometric, or otp. |

## Velocity

| Feature | Type | Null when unknown | Meaning |
|---|---|---|---|
| `txn_count_1m` | int | no | Outgoing transactions in the previous 1 minute. |
| `txn_count_10m` | int | no | Outgoing transactions in the previous 10 minutes. |
| `txn_count_1h` | int | no | Outgoing transactions in the previous hour. |
| `txn_count_24h` | int | no | Outgoing transactions in the previous 24 hours. |
| `txn_count_7d` | int | no | Outgoing transactions in the previous 7 days. |
| `amount_sum_1m` | float | no | Total outgoing amount in the previous 1 minute. |
| `amount_sum_10m` | float | no | Total outgoing amount in the previous 10 minutes. |
| `amount_sum_1h` | float | no | Total outgoing amount in the previous hour. |
| `amount_sum_24h` | float | no | Total outgoing amount in the previous 24 hours. |
| `amount_sum_7d` | float | no | Total outgoing amount in the previous 7 days. |
| `cnp_txn_count_10m` | int | no | Card-not-present transactions in the previous 10 minutes. Bursts indicate card testing. |
| `small_amount_count_1h` | int | no | Outgoing transactions under 5.00 in the previous hour. Fraudsters probe stolen cards with tiny charges before a large purchase. |
| `minutes_since_last_txn` | float | yes | Minutes since the member's previous transaction of any kind. |

## Amount

| Feature | Type | Null when unknown | Meaning |
|---|---|---|---|
| `amount_zscore_90d` | float | yes | Standard deviations above (or below) the member's mean outgoing amount over the previous 90 days. Null with fewer than 5 prior transactions or for incoming money. |
| `amount_zscore_mcc_90d` | float | yes | Same comparison restricted to the member's history in this merchant category. Null with fewer than 3 prior transactions in the category. |
| `amount_ratio_avg_90d` | float | yes | Amount divided by the member's average outgoing amount over the previous 90 days. |
| `member_txn_count_90d` | int | no | Outgoing transactions in the previous 90 days (how much history backs the comparison). |
| `member_avg_amount_90d` | float | yes | Member's average outgoing amount over the previous 90 days. |

## Geo

| Feature | Type | Null when unknown | Meaning |
|---|---|---|---|
| `distance_from_home_km` | float | yes | Distance from the member's home location (declared, or learned from where they usually transact in person). |
| `distance_from_last_txn_km` | float | yes | Distance from the member's previous in-person transaction. In-person transactions only. |
| `minutes_since_last_geo_txn` | float | yes | Minutes since the member's previous in-person transaction. |
| `implied_speed_kmh` | float | yes | Speed the member would have needed to travel between the previous in-person transaction and this one. |
| `is_impossible_travel` | bool | no | True when the implied speed exceeds 900 km/h over more than 150 km: the card was physically used in two places no flight could connect. |

## Device

| Feature | Type | Null when unknown | Meaning |
|---|---|---|---|
| `is_new_device` | bool | no | The member has never transacted from this device. |
| `device_age_days` | float | yes | Days since this member first used this device. |
| `device_member_count` | int | yes | Distinct members seen on this device, including this one. One device driving many accounts is a mule-ring and account-takeover signal. |

## Merchant

| Feature | Type | Null when unknown | Meaning |
|---|---|---|---|
| `is_first_time_merchant` | bool | no | The member has never paid this merchant. |
| `merchant_risk_score` | float | yes | 0 to 1. Blends the merchant category's baseline fraud rate with fraud already confirmed at this specific merchant. 0.7 or more means heavy confirmed fraud. |
| `mcc_risk_category` | str | no | low, medium, high, or unknown. |
| `merchant_txn_count` | int | yes | Transactions this institution has seen at the merchant (evidence behind the risk score). |

## Time

| Feature | Type | Null when unknown | Meaning |
|---|---|---|---|
| `local_hour` | int | no | Hour of day (0 to 23) in the institution's time zone. |
| `is_weekend` | bool | no | Saturday or Sunday in the institution's time zone. |
| `is_night` | bool | no | Between midnight and 5 a.m. local time. |
| `hour_of_day_rarity` | float | yes | 1 minus the share of the member's past transactions within one hour of this time of day. Ordinary daytime activity scores about 0.6 to 0.85; 0.97 or more means the member essentially never transacts at this hour. Null with fewer than 20 prior transactions. |

## Payee

| Feature | Type | Null when unknown | Meaning |
|---|---|---|---|
| `is_new_payee` | bool | no | First time this member has sent money to this payee. |
| `payee_age_days` | float | yes | Days since the member first paid this payee. |
| `payee_global_age_days` | float | yes | Days since anyone at the institution first paid this payee. |
| `payee_member_count` | int | yes | Distinct members who have paid this payee, including this one. |
| `payee_new_member_count_7d` | int | yes | Members who paid this payee for the first time within the previous 7 days, including this one. A burst of first-time senders is the signature of a mule or scam collection account. |

## Account

| Feature | Type | Null when unknown | Meaning |
|---|---|---|---|
| `account_age_days` | float | yes | Days since the member joined the institution. |
| `days_since_first_txn` | float | yes | Days since TrustGuard first saw a transaction from this member. Use it to exclude the cold-start period, when everything looks new. |
| `email_changed_72h` | bool | no | Email address changed in the previous 72 hours. |
| `phone_changed_72h` | bool | no | Phone number changed in the previous 72 hours. |
| `address_changed_72h` | bool | no | Mailing address changed in the previous 72 hours. |
| `profile_changed_72h` | bool | no | Any of email, phone, or address changed in the previous 72 hours. |
| `password_reset_72h` | bool | no | Password or credentials reset in the previous 72 hours. |
| `hours_since_profile_change` | float | yes | Hours since the most recent email, phone, or address change. |

## Channel

| Feature | Type | Null when unknown | Meaning |
|---|---|---|---|
| `is_new_channel` | bool | no | The member has never used this channel before (after at least 10 prior transactions). |
| `channel_switch_count_24h` | int | no | Number of times the member changed channel between consecutive transactions in the previous 24 hours, counting the switch into this transaction. |
| `distinct_channels_1h` | int | no | Distinct channels used in the previous hour, including this one. |

## Deposit

| Feature | Type | Null when unknown | Meaning |
|---|---|---|---|
| `check_deposit_count_7d` | int | no | Check deposits in the previous 7 days. |
| `check_deposit_sum_7d` | float | no | Total check deposits in the previous 7 days. |
| `deposit_sum_72h` | float | no | Total check deposits in the previous 72 hours. Large outgoing transfers right after fresh deposits are the kiting and mule cash-out pattern. |
| `is_duplicate_check_deposit` | bool | no | A check from the same drawer for the same amount was deposited in the previous 30 days. |

## Graph

| Feature | Type | Null when unknown | Meaning |
|---|---|---|---|
| `graph_component_size` | int | no | Size of the member's linked group: members connected through shared devices or through payees that suddenly attracted several first-time senders. 1 means no links. |

