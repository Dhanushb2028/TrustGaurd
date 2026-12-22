"""Adapter for CSV files (historical uploads and SFTP file feeds).

By default the header row is expected to use canonical field names. Institutions
whose exports use different headers pass a `column_map` of
{source header: canonical field}; unmapped columns are ignored.

Historical files may carry two extra columns alongside the canonical ones:
    label_timestamp   when the fraud or legit label became known (ISO 8601 with offset)
    fraud_typology    free-form category recorded by the institution
"""

from __future__ import annotations

import csv
import io
from collections.abc import Iterator, Mapping
from typing import Any, BinaryIO

from services.common.schema import Transaction
from services.ingestion.adapters.base import TransactionSourceAdapter

_CANONICAL_FIELDS = frozenset(Transaction.model_fields) | {
    "label_timestamp", "fraud_typology", "payee_account",
}


class CsvBatchAdapter(TransactionSourceAdapter):
    name = "csv"

    def __init__(self, column_map: Mapping[str, str] | None = None, delimiter: str = ",") -> None:
        self.column_map = dict(column_map or {})
        self.delimiter = delimiter

    def iter_records(self, stream: BinaryIO) -> Iterator[Mapping[str, Any]]:
        text = io.TextIOWrapper(stream, encoding="utf-8-sig", newline="")
        yield from csv.DictReader(text, delimiter=self.delimiter)

    def to_canonical(self, record: Mapping[str, Any]) -> dict[str, Any]:
        out: dict[str, Any] = {}
        for key, value in record.items():
            if key is None:
                continue  # more cells than headers on this row
            field = self.column_map.get(key, key.strip().lower())
            if field in _CANONICAL_FIELDS and isinstance(value, str):
                value = value.strip()
                if value != "":
                    out[field] = value
        return out
