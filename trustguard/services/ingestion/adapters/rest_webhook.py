"""Adapter for sources that already speak the canonical JSON format.

Used by POST /v1/transactions (real-time REST or webhook delivery) and, through
the JSON Lines subclass, by batch uploads with one canonical JSON object per line.
"""

from __future__ import annotations

from collections.abc import Iterator, Mapping
from typing import Any, BinaryIO

import orjson

from services.ingestion.adapters.base import TransactionSourceAdapter


class RestWebhookAdapter(TransactionSourceAdapter):
    name = "rest"

    def to_canonical(self, record: Mapping[str, Any]) -> dict[str, Any]:
        if not isinstance(record, Mapping):
            raise TypeError("transaction must be a JSON object")
        return dict(record)


class JsonLinesBatchAdapter(RestWebhookAdapter):
    name = "jsonl"

    def iter_records(self, stream: BinaryIO) -> Iterator[Mapping[str, Any]]:
        for line in stream:
            line = line.strip()
            if not line:
                continue
            try:
                obj = orjson.loads(line)
            except orjson.JSONDecodeError:
                obj = {"__parse_error__": "line is not valid JSON"}
            yield obj if isinstance(obj, dict) else {"__parse_error__": "line is not a JSON object"}
