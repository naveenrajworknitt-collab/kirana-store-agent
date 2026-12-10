"""Firestore-backed transactions for the existing relational inventory and billing rules.

Each durable SQL row is a Firestore document. A store revision document is
updated conditionally in the same batch as every changed row. A SQLite
projection runs the existing SQL, constraints, and ledger calculations.
"""

from __future__ import annotations

import hashlib
import os
import sqlite3
import uuid
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import datetime, timezone
from functools import lru_cache
from typing import Any

from google.api_core.exceptions import AlreadyExists, FailedPrecondition, GoogleAPICallError, NotFound, RetryError
from google.cloud import firestore

from kirana.cloud_config import DEFAULT_GEMINI_DAILY_LIMIT, CommitUncertain, PersistenceConflict, PersistenceError

# Parent tables come first so reconstruction still enforces foreign keys.
_TABLES = {
    "suppliers": "supplier_id",
    "products": "sku",
    "customers": "customer_id",
    "accounts": "account_id",
    "account_sessions": "token_hash",
    "account_rate_limits": "limit_key",
    "customer_portal_state": "customer_id",
    "customer_checkout_requests": "request_id",
    "customer_orders": "order_id",
    "customer_order_items": "id",
    "supplier_drafts": "draft_id",
    "stock_movements": "movement_id",
    "inventree_exports": "draft_id",
}
_WRITE_SQL = {"INSERT", "UPDATE", "DELETE", "REPLACE"}
_RPC_TIMEOUT = 8
MAX_TRANSACTION_ROWS = 450


@dataclass(frozen=True)
class Snapshot:
    stamp: Any
    rows: dict[str, dict[str, Any]]


class FirestoreStore:
    def __init__(self, client: firestore.Client, store_id: str):
        self.client = client
        self.head = client.collection("kirana_stores").document(store_id)
        self.rows = self.head.collection("rows")
        self.cached: Snapshot | None = None

    def snapshot(self) -> Snapshot:
        """Read between two matching revision reads when the process cache is cold."""
        try:
            for _ in range(4):
                before = self.head.get(timeout=_RPC_TIMEOUT, retry=None)
                cached = self.cached
                if cached is not None and cached.stamp == before.update_time:
                    return cached
                values = {
                    row.id: row.to_dict() for row in self.rows.stream(timeout=_RPC_TIMEOUT, retry=None)
                } if before.exists else {}
                after = self.head.get(timeout=_RPC_TIMEOUT, retry=None)
                if before.update_time == after.update_time:
                    state = Snapshot(after.update_time, values)
                    self.cached = state
                    return state
        except (GoogleAPICallError, RetryError):
            raise PersistenceError("Could not read store data. Try again.") from None
        raise PersistenceConflict("The store changed during the read. Try again.")

    def save(self, previous: Snapshot, rows: dict[str, dict[str, Any]]) -> Snapshot:
        changed = {key: value for key, value in rows.items() if previous.rows.get(key) != value}
        deleted = previous.rows.keys() - rows.keys()
        if not changed and not deleted:
            return previous
        if len(changed) + len(deleted) > MAX_TRANSACTION_ROWS:
            raise PersistenceError("This operation exceeds the store transaction limit.")

        batch = self.client.batch()
        commit_id = uuid.uuid4().hex
        if previous.stamp is None:
            batch.create(self.head, {"commit_id": commit_id})
        else:
            batch.update(self.head, {"commit_id": commit_id},
                         option=self.client.write_option(last_update_time=previous.stamp))
        for key, value in changed.items():
            batch.set(self.rows.document(key), value)
        for key in deleted:
            batch.delete(self.rows.document(key))
        try:
            stamp = batch.commit(timeout=_RPC_TIMEOUT, retry=None)[0].update_time
        except (AlreadyExists, FailedPrecondition, NotFound):
            raise PersistenceConflict("Another request changed the store. Try again.") from None
        except (GoogleAPICallError, RetryError):
            try:
                head = self.head.get(timeout=_RPC_TIMEOUT, retry=None)
                if head.exists and head.get("commit_id") == commit_id:
                    stamp = head.update_time
                else:
                    raise CommitUncertain("Could not confirm the store write. Retry with the same request key.")
            except (GoogleAPICallError, RetryError):
                raise CommitUncertain("Could not confirm the store write. Retry with the same request key.") from None

        new_state = Snapshot(stamp, rows)
        self.cached = new_state
        return new_state


@lru_cache(maxsize=1)
def _store(project: str, database: str, store_id: str) -> FirestoreStore:
    return FirestoreStore(firestore.Client(project=project, database=database), store_id)


def configured_store() -> FirestoreStore:
    return _store(
        os.environ["GOOGLE_CLOUD_PROJECT"],
        os.environ.get("KIRANA_FIRESTORE_DATABASE", "(default)"),
        os.environ.get("KIRANA_FIRESTORE_STORE", "kirana"),
    )


def reserve_gemini_call() -> bool:
    """Bound total paid API attempts across restarts and overlapping revisions."""
    store = configured_store()
    limit = int(os.environ.get("KIRANA_GEMINI_DAILY_LIMIT", str(DEFAULT_GEMINI_DAILY_LIMIT)))
    today = datetime.now(timezone.utc).date().isoformat()
    counter = store.head.collection("limits").document("gemini")
    try:
        for _ in range(3):
            current = counter.get(timeout=_RPC_TIMEOUT, retry=None)
            values = current.to_dict() or {}
            count = values.get("count", 0) if values.get("day") == today else 0
            if count >= limit:
                return False
            batch = store.client.batch()
            data = {"day": today, "count": count + 1}
            if current.exists:
                batch.update(counter, data, option=store.client.write_option(last_update_time=current.update_time))
            else:
                batch.create(counter, data)
            try:
                batch.commit(timeout=_RPC_TIMEOUT, retry=None)
                return True
            except (AlreadyExists, FailedPrecondition, NotFound):
                continue
    except (GoogleAPICallError, RetryError):
        pass
    return False


def durable_rows(conn: sqlite3.Connection) -> dict[str, dict[str, Any]]:
    rows = {}
    for table, primary_key in _TABLES.items():
        for row in conn.execute(f"SELECT * FROM {table}"):
            row_key = f"{table}:{row[primary_key]}"
            key = hashlib.sha256(row_key.encode()).hexdigest()
            rows[key] = {"table": table, "values": dict(row)}
    return rows


class ProjectedConnection(sqlite3.Connection):
    """Intercept explicit and autocommit writes used by Kirana's SQLite repositories."""

    def attach(self, store: FirestoreStore) -> None:
        self.store = store
        self.snapshot = store.snapshot()
        by_table: dict[str, list[dict[str, Any]]] = {name: [] for name in _TABLES}
        for document in self.snapshot.rows.values():
            by_table[document["table"]].append(document["values"])
        for table, rows in by_table.items():
            for row in rows:
                # Only accept schema column names. Data is bound as parameters.
                columns = tuple(item["name"] for item in super().execute(f"PRAGMA table_info({table})") if item["name"] in row)
                super().execute(
                    f"INSERT INTO {table} ({', '.join(columns)}) VALUES ({', '.join('?' for _ in columns)})",
                    tuple(row[column] for column in columns),
                )

    def commit(self) -> None:
        if self.in_transaction and hasattr(self, "snapshot"):
            self.snapshot = self.store.save(self.snapshot, durable_rows(self))
        super().commit()

    def __exit__(self, exc_type, exc, traceback):
        if exc_type:
            self.rollback()
        else:
            try:
                self.commit()
            except BaseException:
                self.rollback()
                raise
        return False

    def _autocommit(self, statement: str, parameters, *, many: bool = False) -> sqlite3.Cursor:
        execute = super().executemany if many else super().execute
        operation = statement.strip().split(maxsplit=1)[0].rstrip(";").upper()
        if operation in {"COMMIT", "END"}:
            self.commit()
            return self.cursor()
        if operation not in _WRITE_SQL or self.in_transaction or not hasattr(self, "snapshot"):
            return execute(statement, parameters)

        super().execute("BEGIN")
        try:
            result = execute(statement, parameters)
            self.commit()
            return result
        except BaseException:
            self.rollback()
            raise

    def execute(self, sql: str, parameters=(), /) -> sqlite3.Cursor:
        return self._autocommit(sql, parameters)

    def executemany(self, sql: str, parameters: Iterable, /) -> sqlite3.Cursor:
        return self._autocommit(sql, parameters, many=True)


def connect_firestore() -> ProjectedConnection:
    from kirana.db import init_schema

    store = configured_store()
    conn = sqlite3.connect(":memory:", factory=ProjectedConnection, isolation_level=None)
    conn.row_factory = sqlite3.Row
    try:
        conn.execute("PRAGMA foreign_keys=ON")
        init_schema(conn)
        conn.attach(store)
        return conn
    except BaseException:
        conn.close()
        raise
