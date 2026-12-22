"""Source adapter contract.

An adapter knows one thing: how a particular source system spells a
transaction. It maps a source record to a dict keyed by canonical field names
(see services/common/schema.py). It does not validate, tokenize, or store:
the shared normalization step does that for every source, so privacy rules
cannot be skipped by a new integration.

To add a core banking or card processor integration, subclass
`TransactionSourceAdapter`, implement `to_canonical`, and register the class
in services/ingestion/adapters/__init__.py. docs/integration-guide.md
walks through it.
"""

from __future__ import annotations

from abc import ABC, abstractmethod
from collections.abc import Iterator, Mapping
from typing import Any, BinaryIO, ClassVar


class TransactionSourceAdapter(ABC):
    #: Short stable identifier. Stored on every transaction in the `source` column.
    name: ClassVar[str]

    @abstractmethod
    def to_canonical(self, record: Mapping[str, Any]) -> dict[str, Any]:
        """Map one source record to canonical field names.

        Identifiers may be raw (a PAN, an account number, a full IP address);
        they are tokenized downstream. Unknown or empty source fields should
        simply be left out.
        """

    def iter_records(self, stream: BinaryIO) -> Iterator[Mapping[str, Any]]:
        """Yield source records from a file-like object (batch and file-feed sources)."""
        raise NotImplementedError(f"adapter '{self.name}' does not read files")
