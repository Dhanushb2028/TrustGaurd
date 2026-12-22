# Integration guide

How an institution's systems send data to TrustGuard, and how to add an adapter for a specific core banking platform or card processor. This guide covers what exists in Phase 1. It will grow as later phases add decisions, holds and member outreach.

## 1. Endpoints

| Method and path | Purpose |
|---|---|
| `POST /v1/transactions` | One transaction, processed synchronously. Returns the feature vector, the decision (currently `not_scored`), the audit sequence number and per-stage latency |
| `POST /v1/transactions/batch?format=csv\|jsonl&mode=historical\|feed` | File upload. `historical` stores past data for onboarding. `feed` runs each row through the real-time pipeline in time order, for institutions with no real-time interface |
| `POST /v1/member-events` | Account opened, email, phone or address changed, password reset |
| `GET /v1/transactions/{id}` | The stored canonical record and its features |

The machine-readable reference is `docs/api/openapi.json` (also served at `/docs` on a running gateway).

## 2. Request signing

Every `/v1` request carries three headers:

```
X-TG-Key-Id:     tgk_...                      credential id issued to the institution
X-TG-Timestamp:  1794700000                   Unix seconds at signing time
X-TG-Signature:  hex HMAC-SHA256(secret, "{timestamp}.{METHOD}.{path?query}.{sha256_hex(body)}")
```

Requests more than 300 seconds old are refused. Because the signature covers the method, the full path and a hash of the exact body bytes, a captured request cannot be replayed against another endpoint or with a changed payload. `services/ingestion/client.py` is a reference client. Institutions that require mutual TLS terminate it at the ingress in front of the gateway; signing still applies behind it.

Credentials are issued with `python -m services.tenants.cli issue-key --slug <tenant> --label <name>`. The secret is shown once.

## 3. Idempotency and retries

Send an `Idempotency-Key` header on `POST /v1/transactions` (if absent, the transaction id is used). A retry with the same key and the same body returns the original response with `Idempotent-Replay: true`. The same key with a different body is refused with 422. A transaction id that was already stored returns `status: "duplicate"` and is not counted again in any feature.

## 4. Canonical fields

Required: `transaction_id`, `member_id`, `account_id`, `timestamp` (with a UTC offset), `amount` (positive, at most 2 decimals), `transaction_type`, `channel`.

Optional: `card_id`, `currency` (default USD), `direction` (default debit, credit for check deposits), `merchant_id`, `merchant_name`, `mcc`, `merchant_country`, `merchant_city`, `device_id`, `device_fingerprint`, `ip_address`, `user_agent`, `geo_lat`, `geo_lon`, `is_new_payee`, `payee_account_hash`, `auth_method`, `label`, `label_source`, `label_timestamp`.

What happens to identifiers:

| Field | Handling |
|---|---|
| `card_id`, `account_id`, `payee_account_hash` | Always replaced by a tenant-keyed token before anything is stored. Raw card numbers may be sent; they are never kept |
| `member_id`, `device_id`, `merchant_id`, `transaction_id` | Stored as received, so analysts can look a member up in the core. A value that looks like a card number is rejected. Send a member reference, not an account number |
| `merchant_name`, `merchant_city`, `user_agent`, `device_fingerprint` | Scanned for card numbers, which are masked |

Unknown fields are rejected rather than silently dropped, so a mapping mistake surfaces on the first request.

## 5. Adding a core banking or processor adapter

An adapter does one thing: translate a source record into a dict keyed by canonical field names. It does not validate, tokenize or store. The shared normalization step does that for every source, so a new integration cannot bypass the privacy rules.

```python
# services/ingestion/adapters/my_core.py
from services.ingestion.adapters.base import TransactionSourceAdapter

class MyCoreAdapter(TransactionSourceAdapter):
    name = "mycore"                      # stored on every transaction in the `source` column

    def to_canonical(self, record):      # one source record in, canonical field names out
        return {
            "transaction_id": record["TranId"],
            "member_id": record["MemberRef"],
            "account_id": record["AcctNbr"],          # raw is fine: tokenized downstream
            "timestamp": record["PostedAt"],          # must carry a UTC offset
            "amount": record["Amount"],
            "transaction_type": TYPE_MAP[record["TranCode"]],
            "channel": CHANNEL_MAP[record["Source"]],
        }

    def iter_records(self, stream):      # only for file-based sources
        ...
```

Register the class in `services/ingestion/adapters/__init__.py`. `SimulatedCoreBankingAdapter` (`simulated_core.py`) is a complete worked example with a deliberately different wire format: terse names, amounts in cents, local timestamps with offsets, vendor transaction codes and raw card numbers.

### Vendor notes (interfaces only)

No proprietary API is implemented or reproduced here. Each vendor integration needs that vendor's documentation and a signed agreement. These notes record where each adapter is expected to attach. Product and interface names are from general industry knowledge and were not verified against current vendor documentation.

| Platform | Commonly cited integration surface (confirm with the vendor) | Adapter shape |
|---|---|---|
| Jack Henry (SilverLake, Symitar/Episys) | jXchange and SymXchange web services, PowerOn or batch extracts, card processor feeds | Poll or subscribe for posted and pending transactions, map transaction codes; batch extract through `CsvBatchAdapter` with a column map for onboarding history |
| Fiserv (DNA, Premier, Portico) | Communicator Open and core-specific APIs, event notifications, nightly files | Event-driven adapter for real time, file adapter for history |
| FIS (Horizon, IBS) | Code Connect APIs, card processing feeds | Same split: API adapter for real time, file adapter for history |
| Corelation KeyStone | KeyBridge API, batch exports | Request-response adapter plus batch |
| Card processors and networks | Authorization and clearing feeds | Usually the lowest-latency source for card transactions; maps naturally to `card_present` and `card_not_present` |

Practical guidance for all of them: map the vendor's transaction codes with an explicit table and reject unknown codes instead of guessing; carry the source's own transaction reference as `transaction_id` so retries are idempotent; send non-monetary events (password reset, contact change) to `/v1/member-events`, because the order of those events relative to transfers is the main account-takeover signal.

## 6. Historical onboarding

1. Export 6 to 24 months of transactions with whatever fraud labels exist. Include when each label became known (`label_timestamp`) if the source has it.
2. Upload through `POST /v1/transactions/batch?mode=historical`, or for multi-million-row histories use the operator tool `python -m services.ingestion.bulk`.
3. Build features: `python -m services.features rebuild-state --tenant <slug> --with-offline`. This replays the history in time order and loads the resulting state into the online store, so the first live transaction already sees each member's baseline.
