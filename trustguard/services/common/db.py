"""Postgres access with tenant scoping built into the connection handling.

Every data-plane query runs inside `Database.tenant_tx(tenant_id)`, which opens a
transaction and sets the `app.tenant_id` session variable with SET LOCAL semantics.
Row-level security policies compare each row's tenant_id to that variable, so a
query that forgets its WHERE clause still cannot see another institution's rows.
If the variable is not set, the policies match nothing (fail closed).
"""
from __future__ import annotations

from contextlib import contextmanager
from typing import Iterator
from uuid import UUID

import psycopg
from psycopg.rows import dict_row
from psycopg_pool import ConnectionPool


class Database:
    def __init__(self, dsn: str, min_size: int = 2, max_size: int = 16):
        self._pool = ConnectionPool(
            dsn, min_size=min_size, max_size=max_size, kwargs={"row_factory": dict_row}, open=False
        )

    def open(self) -> None:
        self._pool.open(wait=True, timeout=15)

    def close(self) -> None:
        self._pool.close()

    @contextmanager
    def tenant_tx(self, tenant_id: UUID | str) -> Iterator[psycopg.Connection]:
        """A transaction that can only see and write rows of one tenant."""
        with self._pool.connection() as conn, conn.transaction():
            # is_local=true: the setting dies with the transaction, so a pooled
            # connection can never carry one tenant's context into the next request.
            conn.execute("SELECT set_config('app.tenant_id', %s, true)", (str(tenant_id),))
            yield conn

    @contextmanager
    def system_tx(self) -> Iterator[psycopg.Connection]:
        """A transaction with no tenant context. On the data-plane role this can only call
        the SECURITY DEFINER lookup functions; every tenant table appears empty."""
        with self._pool.connection() as conn, conn.transaction():
            yield conn

    def ping(self) -> bool:
        with self._pool.connection() as conn:
            return conn.execute("SELECT 1 AS ok").fetchone()["ok"] == 1
