"""Source adapter registry."""

from __future__ import annotations

from services.ingestion.adapters.base import TransactionSourceAdapter
from services.ingestion.adapters.csv_batch import CsvBatchAdapter
from services.ingestion.adapters.kaggle_paysim import PaySimAdapter
from services.ingestion.adapters.kaggle_sparkov import SparkovAdapter
from services.ingestion.adapters.rest_webhook import JsonLinesBatchAdapter, RestWebhookAdapter
from services.ingestion.adapters.simulated_core import SimulatedCoreBankingAdapter

ADAPTERS: dict[str, TransactionSourceAdapter] = {
    a.name: a
    for a in (RestWebhookAdapter(), JsonLinesBatchAdapter(), CsvBatchAdapter(),
              SimulatedCoreBankingAdapter(), SparkovAdapter(), PaySimAdapter())
}

__all__ = [
    "ADAPTERS", "TransactionSourceAdapter", "RestWebhookAdapter", "JsonLinesBatchAdapter",
    "CsvBatchAdapter", "SimulatedCoreBankingAdapter", "SparkovAdapter", "PaySimAdapter",
]
