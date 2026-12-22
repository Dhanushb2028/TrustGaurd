# In-app Kaggle dataset import

The **Data import** screen (admin-only, under Tenant admin in the nav) lets you upload a
publicly available Kaggle fraud dataset and load it as a fully populated sandbox institution
in one step — no command line required.

> **Simulated data notice.** Both supported datasets are synthetic or anonymised academic
> benchmarks, not real transaction data. The sandbox is tagged "Demo data" in the console.

---

## Supported datasets

### 1. Sparkov – Credit Card Transactions Fraud Detection

Download: `fraudTrain.csv` and/or `fraudTest.csv` (same schema, importable individually or
together in a zip).

Kaggle: <https://www.kaggle.com/datasets/kartik2112/fraud-detection>

| CSV column | Maps to | Notes |
|---|---|---|
| `trans_num` | `transaction_id` | |
| `trans_date_trans_time` | `timestamp` | Interpreted as UTC |
| `cc_num` | `card_id` (tokenised), `account_id` (tokenised), `member_id` | Raw PAN tokenised via HMAC-SHA-256; `member_id` is a stable surrogate `mbr_<sha256[:16]>` — not stored as a PAN |
| `amt` | `amount` | Rounded to 2 dp |
| `merchant` | `merchant_name` | Leading `fraud_` prefix stripped |
| `category` | `transaction_type`, `channel`, `mcc` | See category map below |
| `lat` / `long` | `home_lat` / `home_lon` | Emitted as `account_opened` member event (first occurrence per card only) |
| `merch_lat` / `merch_long` | `geo_lat` / `geo_lon` | Transaction location |
| `is_fraud` | `label` (`fraud` / `unknown`), `label_source` (`chargeback`), `label_timestamp` | `label_timestamp` = event time + 30 days |

**Columns dropped at ingest (protected characteristics and proxies):**
`gender`, `dob`, `first`, `last`, `street`, `job`, `zip`, `city_pop`

**Ignored:** `unix_time` (timestamp is derived from `trans_date_trans_time` instead), `state`, `city`.

#### Category map

| `category` | `transaction_type` | `channel` | `mcc` |
|---|---|---|---|
| `shopping_net` | `card_not_present` | `online` | 5999 |
| `shopping_pos` | `card_present` | `pos` | 5311 |
| `gas_transport` | `card_present` | `pos` | 5541 |
| `grocery_pos` | `card_present` | `pos` | 5411 |
| `grocery_net` | `card_not_present` | `online` | 5411 |
| `food_dining` | `card_present` | `pos` | 5812 |
| `entertainment` | `card_present` | `pos` | 7996 |
| `misc_net` | `card_not_present` | `online` | 5999 |
| `misc_pos` | `card_present` | `pos` | 5999 |
| `health_fitness` | `card_present` | `pos` | 7941 |
| `travel` | `card_not_present` | `online` | 4511 |
| `kids_pets` | `card_present` | `pos` | 5945 |
| `home` | `card_present` | `pos` | 5200 |
| `personal_care` | `card_present` | `pos` | 7230 |

---

### 2. PaySim – Synthetic Mobile Money Transactions

Download: `PS_20174392719_1491204439457_log.csv` (commonly renamed to `paysim.csv`).

Kaggle: <https://www.kaggle.com/datasets/ealaxi/paysim1>

| CSV column | Maps to | Notes |
|---|---|---|
| `step` | `timestamp` | `PAYSIM_EPOCH (2024-01-01 UTC) + step hours` |
| `nameOrig` | `member_id`, `account_id` | Used as-is (already a surrogate like `C1231006815`) |
| `nameDest` | `payee_account` | Tokenised downstream |
| `amount` | `amount` | Rounded to 2 dp |
| `type` | `transaction_type`, `channel`, `direction` | See type map below |
| `isFraud` | `label`, `label_source` (`chargeback`), `label_timestamp` | `label_timestamp` = event time + 30 days |

**Ignored:** `isFlaggedFraud` — this column is the dataset's own built-in rule output.
Importing it as a label would leak ground truth into the sandbox.
`oldbalanceOrg`, `newbalanceOrig`, `oldbalanceDest`, `newbalanceDest` — not part of the
TrustGuard feature set.

#### Type map

| `type` | `transaction_type` | `channel` | `direction` |
|---|---|---|---|
| `TRANSFER` | `wire` | `online` | — |
| `PAYMENT` | `bill_pay` | `online` | — |
| `CASH_OUT` | `atm` | `atm` | — |
| `CASH_IN` | `ach` | `branch` | `credit` |
| `DEBIT` | `card_present` | `pos` | — |

**Transaction IDs** are deterministic: `ps-<sha256(step:nameOrig:nameDest:amount)[:20]>`.
Re-importing the same file is idempotent.

---

## What the import does

1. **Upload.** The file is streamed (never read fully into memory) to `var/uploads/<id>/`.
   Zips are extracted with a path-traversal check and a zip-bomb guard
   (uncompressed size ≤ 4× the upload limit, default 1 GB).

2. **Format detection.** The CSV header is compared against the required column sets for each
   format. An unrecognised header returns an error immediately.

3. **Sandbox creation.** A new institution is created (`is_demo=True`, Growth plan) with four
   console users (admin, senior analyst, analyst, auditor). Passwords are shown in the job
   card once the import completes.

4. **Member events.** For Sparkov: `account_opened` events are emitted for the home
   lat/lon of each unique card. For PaySim: `account_opened` events are emitted for each
   sampled customer.

5. **Transaction loading.** Rows are streamed and bulk-loaded in chunks of 50 000.
   `mode="historical"` is set on every batch, so no decisions, holds, cases, or outreach
   are created during import.

6. **Feature rebuild.** Online and offline features are recomputed for the sandbox tenant.

7. **Rule proposals.** The rule intelligence engine runs onboarding against the imported
   data and generates rule proposals. All proposals are left **pending** — a human must
   approve each one.

8. **Sentinel candidate.** A model challenger is trained. It is left as a **candidate** —
   a human must approve it before it goes live.

9. **Optional benchmarks.** If "Run benchmarks" is checked, two benchmark tables are shown:
   - *Rule engine* — Original miner vs Rule Intelligence (precision, recall, alerts/day,
     dollars caught, average precision).
   - *Second-opinion model* — Heuristic vs Sentinel (likely-fraud precision, cases opened,
     legitimate transactions let through).

10. **Cleanup.** The upload folder is deleted whether the job succeeds or fails.

---

## Size limits and sampling

| Setting | Default | Notes |
|---|---|---|
| Upload limit | 1 GB | Configurable in `data_import.py` (`DEFAULT_MAX_BYTES`) |
| Zip bomb factor | 4× | Uncompressed size must not exceed 4× the upload limit |
| PaySim customer sample | 50 000 customers | Keeps memory usage bounded; set to 0 for all customers |
| Max months | 6 (UI default) | Rows outside the window are ignored; set to 0 to load everything |

---

## Security and privacy

- Raw card numbers (`cc_num`) are **never** stored. `member_id` uses a SHA-256-derived
  surrogate; `card_id` and `account_id` are tokenised by `normalize_transaction`.
- Protected characteristics (`gender`, `dob`, `first`, `last`, `street`, `job`, `zip`,
  `city_pop`) are dropped in the adapter before any row reaches the database.
- `isFlaggedFraud` is not used as a label to prevent ground-truth leakage.
- All import events (upload, job start/finish/fail) are written to the audit log. No raw
  row data appears in audit payloads.
- The upload folder is deleted after the job completes or fails.

---

## Downloading the datasets

Both datasets are free to download with a Kaggle account:

```
pip install kaggle          # one-time
kaggle datasets download kartik2112/fraud-detection   # Sparkov (~150 MB)
kaggle datasets download ealaxi/paysim1               # PaySim (~470 MB)
```

Or download via the Kaggle web UI and upload the zip directly — the import page accepts
both raw CSV and zip archives.
