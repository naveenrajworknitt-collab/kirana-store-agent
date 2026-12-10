"""SQLite schema, connection helper, and resettable Kirana seed dataset."""

from __future__ import annotations

import json
import os
import sqlite3
from datetime import datetime, timezone
from pathlib import Path

from kirana.security import redact_sensitive

DEFAULT_DB_PATH = Path("data/kirana.db")


def get_db_path(explicit_path: Path | str | None = None) -> Path:
    """Resolve SQLite path from explicit argument, KIRANA_DB_PATH, or default."""
    if explicit_path is not None:
        return Path(explicit_path)
    env_path = os.environ.get("KIRANA_DB_PATH", "").strip()
    return Path(env_path) if env_path else DEFAULT_DB_PATH


def get_connection(db_path: Path | str | None = None) -> sqlite3.Connection:
    """Open a WAL-mode SQLite connection with foreign keys and busy timeout."""
    resolved = get_db_path(db_path)
    resolved.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(resolved), timeout=10.0, isolation_level=None)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL;")
    conn.execute("PRAGMA foreign_keys=ON;")
    conn.execute("PRAGMA busy_timeout=5000;")
    return conn


def init_schema(conn: sqlite3.Connection) -> None:
    """Create Kirana store tables if they do not exist."""
    conn.executescript(
        """
        CREATE TABLE IF NOT EXISTS suppliers (
            supplier_id TEXT PRIMARY KEY,
            name TEXT NOT NULL,
            contact TEXT NOT NULL
        );

        CREATE TABLE IF NOT EXISTS products (
            sku TEXT PRIMARY KEY,
            name TEXT NOT NULL,
            aliases_json TEXT NOT NULL,
            category TEXT NOT NULL,
            unit TEXT NOT NULL,
            unit_price REAL NOT NULL CHECK(unit_price >= 0),
            stock_qty INTEGER NOT NULL CHECK(stock_qty >= 0),
            reorder_threshold INTEGER NOT NULL CHECK(reorder_threshold >= 0),
            supplier_id TEXT NOT NULL REFERENCES suppliers(supplier_id)
        );

        CREATE TABLE IF NOT EXISTS customers (
            customer_id TEXT PRIMARY KEY,
            name TEXT NOT NULL,
            phone TEXT NOT NULL
        );

        CREATE TABLE IF NOT EXISTS customer_orders (
            order_id TEXT PRIMARY KEY,
            customer_id TEXT NOT NULL REFERENCES customers(customer_id),
            idempotency_key TEXT UNIQUE NOT NULL,
            status TEXT NOT NULL,
            total_amount REAL NOT NULL,
            created_at TEXT NOT NULL
        );

        CREATE TABLE IF NOT EXISTS customer_order_items (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            order_id TEXT NOT NULL REFERENCES customer_orders(order_id) ON DELETE CASCADE,
            sku TEXT NOT NULL REFERENCES products(sku),
            product_name TEXT NOT NULL,
            quantity INTEGER NOT NULL CHECK(quantity > 0),
            unit_price REAL NOT NULL,
            line_total REAL NOT NULL
        );

        CREATE TABLE IF NOT EXISTS supplier_drafts (
            draft_id TEXT PRIMARY KEY,
            supplier_id TEXT NOT NULL REFERENCES suppliers(supplier_id),
            sku TEXT NOT NULL REFERENCES products(sku),
            product_name TEXT NOT NULL,
            current_stock INTEGER NOT NULL,
            suggested_qty INTEGER NOT NULL,
            message TEXT NOT NULL,
            status TEXT NOT NULL,
            file_path TEXT NOT NULL,
            created_at TEXT NOT NULL
        );

        CREATE TABLE IF NOT EXISTS audit_log (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            timestamp TEXT NOT NULL,
            server_name TEXT NOT NULL,
            tool_name TEXT NOT NULL,
            scope TEXT NOT NULL,
            status TEXT NOT NULL,
            summary TEXT NOT NULL
        );
        """
    )


def seed_database(db_path: Path | str | None = None, reset: bool = True) -> Path:
    """Initialize and seed the Kirana store SQLite database."""
    resolved = get_db_path(db_path)
    with get_connection(resolved) as conn:
        init_schema(conn)
        if reset:
            conn.execute("BEGIN IMMEDIATE;")
            try:
                conn.execute("DELETE FROM audit_log;")
                conn.execute("DELETE FROM supplier_drafts;")
                conn.execute("DELETE FROM customer_order_items;")
                conn.execute("DELETE FROM customer_orders;")
                conn.execute("DELETE FROM products;")
                conn.execute("DELETE FROM customers;")
                conn.execute("DELETE FROM suppliers;")
                conn.execute("COMMIT;")
            except Exception:
                conn.execute("ROLLBACK;")
                raise

        existing = conn.execute("SELECT COUNT(*) AS cnt FROM products;").fetchone()
        if existing and existing["cnt"] > 0 and not reset:
            return resolved

        suppliers = [
            ("sup_nestle", "Nestle Distributor Bengaluru", "+91-80-4001-1001"),
            ("sup_amul", "Amul Dairy Booth Supply", "+91-80-4001-1002"),
            ("sup_parle", "Parle Wholesale Agency", "+91-80-4001-1003"),
            ("sup_britannia", "Britannia Depot South", "+91-80-4001-1004"),
            ("sup_tata", "Tata Consumer Distributors", "+91-80-4001-1005"),
        ]
        products = [
            (
                "maggi_70g",
                "Maggi 2-Minute Noodles 70g",
                json.dumps(["maggi", "maggie", "noodles", "masala maggi"]),
                "noodles",
                "packet",
                14.0,
                6,
                5,
                "sup_nestle",
            ),
            (
                "amul_milk_500ml",
                "Amul Taaza Milk 500ml",
                json.dumps(["doodh", "milk", "amul doodh", "amul milk", "taaza milk", "500ml", "half litre"]),
                "dairy",
                "pouch",
                28.0,
                12,
                4,
                "sup_amul",
            ),
            (
                "amul_milk_1l",
                "Amul Taaza Milk 1L",
                json.dumps(["doodh", "milk", "amul doodh", "amul milk", "1l", "1 litre", "ek litre"]),
                "dairy",
                "carton",
                54.0,
                8,
                3,
                "sup_amul",
            ),
            (
                "parle_g_100g",
                "Parle-G Gold Biscuit 100g",
                json.dumps(["parle-g", "parle g", "parle", "biscuit", "biscuits"]),
                "biscuits",
                "packet",
                10.0,
                0,
                5,
                "sup_parle",
            ),
            (
                "good_day_100g",
                "Britannia Good Day Butter 100g",
                json.dumps(["good day", "goodday", "britannia good day", "butter biscuit", "biscuit", "biscuits"]),
                "biscuits",
                "packet",
                20.0,
                10,
                4,
                "sup_britannia",
            ),
            (
                "tata_salt_1kg",
                "Tata Salt 1kg",
                json.dumps(["namak", "salt", "tata salt"]),
                "staples",
                "pack",
                28.0,
                15,
                5,
                "sup_tata",
            ),
            (
                "amul_butter_100g",
                "Amul Pasteurised Butter 100g",
                json.dumps(["makkhan", "butter", "amul butter"]),
                "dairy",
                "pack",
                56.0,
                8,
                3,
                "sup_amul",
            ),
        ]
        customers = [
            ("cust_ravi", "Ravi Kumar", "+91-98450-11223"),
        ]

        conn.execute("BEGIN IMMEDIATE;")
        try:
            conn.executemany(
                "INSERT INTO suppliers (supplier_id, name, contact) VALUES (?, ?, ?);",
                suppliers,
            )
            conn.executemany(
                """
                INSERT INTO products (
                    sku, name, aliases_json, category, unit,
                    unit_price, stock_qty, reorder_threshold, supplier_id
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?);
                """,
                products,
            )
            conn.executemany(
                "INSERT INTO customers (customer_id, name, phone) VALUES (?, ?, ?);",
                customers,
            )
            conn.execute(
                """
                INSERT INTO customer_orders (
                    order_id, customer_id, idempotency_key, status, total_amount, created_at
                ) VALUES (?, ?, ?, ?, ?, ?);
                """,
                ("ORD-SEED-001", "cust_ravi", "seed-order-001", "completed", 24.0, "2026-12-03T18:30:00+05:30"),
            )
            conn.executemany(
                """
                INSERT INTO customer_order_items (
                    order_id, sku, product_name, quantity, unit_price, line_total
                ) VALUES (?, ?, ?, ?, ?, ?);
                """,
                [
                    ("ORD-SEED-001", "parle_g_100g", "Parle-G Gold Biscuit 100g", 1, 10.0, 10.0),
                    ("ORD-SEED-001", "maggi_70g", "Maggi 2-Minute Noodles 70g", 1, 14.0, 14.0),
                ],
            )
            conn.execute("COMMIT;")
        except Exception:
            conn.execute("ROLLBACK;")
            raise

    return resolved


def log_audit(
    conn: sqlite3.Connection,
    server_name: str,
    tool_name: str,
    scope: str,
    status: str,
    summary: str,
) -> None:
    """Record a redacted MCP tool audit entry in SQLite."""
    conn.execute(
        """
        INSERT INTO audit_log (timestamp, server_name, tool_name, scope, status, summary)
        VALUES (?, ?, ?, ?, ?, ?);
        """,
        (
            datetime.now(timezone.utc).isoformat(),
            server_name,
            tool_name,
            scope,
            status,
            redact_sensitive(summary),
        ),
    )

