"""SQLite schema, connection helper, and resettable Kirana seed dataset."""

from __future__ import annotations

import json
import os
import sqlite3
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from kirana.cloud_config import cloud_enabled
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
    if cloud_enabled():
        from kirana.firestore_db import connect_firestore

        return connect_firestore()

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
            supplier_id TEXT NOT NULL REFERENCES suppliers(supplier_id),
            lead_time_days INTEGER NOT NULL DEFAULT 3 CHECK(lead_time_days >= 0),
            safety_buffer_days INTEGER NOT NULL DEFAULT 2 CHECK(safety_buffer_days >= 0),
            review_interval_days INTEGER NOT NULL DEFAULT 2 CHECK(review_interval_days >= 0),
            pack_size_qty INTEGER NOT NULL DEFAULT 6 CHECK(pack_size_qty >= 1),
            pack_size_label TEXT,
            photo_filename TEXT,
            tracked_since TEXT NOT NULL DEFAULT ''
        );

        CREATE TABLE IF NOT EXISTS customers (
            customer_id TEXT PRIMARY KEY,
            name TEXT NOT NULL,
            phone TEXT NOT NULL
        );

        CREATE TABLE IF NOT EXISTS accounts (
            account_id TEXT PRIMARY KEY,
            email TEXT NOT NULL UNIQUE COLLATE NOCASE,
            name TEXT NOT NULL,
            role TEXT NOT NULL CHECK(role IN ('customer', 'owner')),
            password_hash TEXT NOT NULL,
            credential_version INTEGER NOT NULL DEFAULT 1 CHECK(credential_version >= 1),
            customer_id TEXT UNIQUE REFERENCES customers(customer_id) ON DELETE CASCADE,
            CHECK (
                (role = 'owner' AND customer_id IS NULL) OR
                (role = 'customer' AND customer_id IS NOT NULL AND account_id = customer_id)
            )
        );

        CREATE TABLE IF NOT EXISTS account_sessions (
            token_hash TEXT PRIMARY KEY,
            account_id TEXT NOT NULL REFERENCES accounts(account_id) ON DELETE CASCADE,
            credential_version INTEGER NOT NULL DEFAULT 1 CHECK(credential_version >= 1),
            expires_at INTEGER NOT NULL
        );

        CREATE INDEX IF NOT EXISTS idx_account_sessions_expiry ON account_sessions(expires_at);
        CREATE INDEX IF NOT EXISTS idx_account_sessions_account ON account_sessions(account_id);

        CREATE TABLE IF NOT EXISTS account_rate_limits (
            limit_key TEXT PRIMARY KEY,
            count INTEGER NOT NULL CHECK(count > 0),
            expires_at INTEGER NOT NULL
        );

        CREATE INDEX IF NOT EXISTS idx_account_rate_limits_expiry ON account_rate_limits(expires_at);

        CREATE TABLE IF NOT EXISTS customer_portal_state (
            customer_id TEXT PRIMARY KEY REFERENCES customers(customer_id) ON DELETE CASCADE,
            state_json TEXT NOT NULL,
            version INTEGER NOT NULL CHECK(version >= 1)
        );

        CREATE TABLE IF NOT EXISTS customer_checkout_requests (
            request_id TEXT PRIMARY KEY,
            customer_id TEXT NOT NULL REFERENCES customers(customer_id) ON DELETE CASCADE,
            checkout_key TEXT NOT NULL,
            expires_at INTEGER NOT NULL
        );

        CREATE INDEX IF NOT EXISTS idx_customer_checkout_expiry ON customer_checkout_requests(expires_at);

        CREATE TABLE IF NOT EXISTS customer_orders (
            order_id TEXT PRIMARY KEY,
            customer_id TEXT NOT NULL REFERENCES customers(customer_id),
            idempotency_key TEXT UNIQUE NOT NULL,
            status TEXT NOT NULL,
            total_amount REAL NOT NULL,
            created_at TEXT NOT NULL
        );

        CREATE INDEX IF NOT EXISTS idx_customer_orders_customer_created
            ON customer_orders(customer_id, created_at, order_id);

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
            ordered_qty INTEGER NOT NULL DEFAULT 0 CHECK(ordered_qty >= 0),
            received_qty INTEGER NOT NULL DEFAULT 0 CHECK(received_qty >= 0),
            message TEXT NOT NULL,
            status TEXT NOT NULL,
            file_path TEXT NOT NULL,
            created_at TEXT NOT NULL,
            ordered_at TEXT,
            received_at TEXT,
            receipt_idempotency_key TEXT
        );

        CREATE TABLE IF NOT EXISTS stock_movements (
            movement_id TEXT PRIMARY KEY,
            sku TEXT NOT NULL REFERENCES products(sku),
            movement_type TEXT NOT NULL CHECK(movement_type IN ('sale', 'restock', 'adjustment')),
            qty_delta INTEGER NOT NULL,
            stock_before INTEGER NOT NULL CHECK(stock_before >= 0),
            stock_after INTEGER NOT NULL CHECK(stock_after >= 0),
            source_ref TEXT NOT NULL,
            notes TEXT NOT NULL DEFAULT '',
            idempotency_key TEXT UNIQUE,
            created_at TEXT NOT NULL
        );

        CREATE TABLE IF NOT EXISTS inventree_exports (
            draft_id TEXT PRIMARY KEY REFERENCES supplier_drafts(draft_id) ON DELETE CASCADE,
            reference TEXT NOT NULL UNIQUE,
            server_url TEXT NOT NULL,
            company_id INTEGER NOT NULL,
            supplier_part_id INTEGER NOT NULL,
            quantity INTEGER NOT NULL CHECK(quantity > 0),
            order_id INTEGER,
            line_id INTEGER,
            post_pending INTEGER NOT NULL DEFAULT 0 CHECK(post_pending IN (0, 1))
        );

        CREATE INDEX IF NOT EXISTS idx_stock_movements_sku_created
            ON stock_movements(sku, created_at);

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
    _ensure_schema_columns(conn)


def _ensure_schema_columns(conn: sqlite3.Connection) -> None:
    """Safely add new columns to pre-existing SQLite databases."""
    product_cols = {
        row["name"] for row in conn.execute("PRAGMA table_info(products);").fetchall()
    }
    product_migrations = {
        "lead_time_days": "INTEGER NOT NULL DEFAULT 3 CHECK(lead_time_days >= 0)",
        "safety_buffer_days": "INTEGER NOT NULL DEFAULT 2 CHECK(safety_buffer_days >= 0)",
        "review_interval_days": "INTEGER NOT NULL DEFAULT 2 CHECK(review_interval_days >= 0)",
        "pack_size_qty": "INTEGER NOT NULL DEFAULT 6 CHECK(pack_size_qty >= 1)",
        "pack_size_label": "TEXT",
        "photo_filename": "TEXT",
        "tracked_since": "TEXT NOT NULL DEFAULT ''",
    }
    for col, ddl in product_migrations.items():
        if col not in product_cols:
            conn.execute(f"ALTER TABLE products ADD COLUMN {col} {ddl};")

    draft_cols = {
        row["name"] for row in conn.execute("PRAGMA table_info(supplier_drafts);").fetchall()
    }
    draft_migrations = {
        "ordered_qty": "INTEGER NOT NULL DEFAULT 0 CHECK(ordered_qty >= 0)",
        "received_qty": "INTEGER NOT NULL DEFAULT 0 CHECK(received_qty >= 0)",
        "ordered_at": "TEXT",
        "received_at": "TEXT",
        "receipt_idempotency_key": "TEXT",
    }
    for col, ddl in draft_migrations.items():
        if col not in draft_cols:
            conn.execute(f"ALTER TABLE supplier_drafts ADD COLUMN {col} {ddl};")

    for table in ("accounts", "account_sessions"):
        columns = {row["name"] for row in conn.execute(f"PRAGMA table_info({table})")}
        if "credential_version" not in columns:
            conn.execute(
                f"ALTER TABLE {table} ADD COLUMN credential_version "
                "INTEGER NOT NULL DEFAULT 1 CHECK(credential_version >= 1)"
            )


def seed_database(db_path: Path | str | None = None, reset: bool = True) -> Path:
    """Initialize and seed the Kirana store SQLite database."""
    if cloud_enabled():
        raise RuntimeError("Seed a local SQLite database before importing it into Firestore.")
    resolved = get_db_path(db_path)
    with get_connection(resolved) as conn:
        init_schema(conn)
        if reset:
            conn.execute("BEGIN IMMEDIATE;")
            try:
                if conn.execute("SELECT 1 FROM accounts LIMIT 1").fetchone():
                    raise RuntimeError("Use a separate local database for demo resets when accounts exist.")
                conn.execute("DELETE FROM audit_log;")
                conn.execute("DELETE FROM stock_movements;")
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
            tracked_now = datetime.now(timezone.utc).isoformat()
            conn.executemany(
                """
                INSERT INTO products (
                    sku, name, aliases_json, category, unit,
                    unit_price, stock_qty, reorder_threshold, supplier_id,
                    lead_time_days, safety_buffer_days, review_interval_days, pack_size_qty, tracked_since
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 3, 2, 2, 6, ?);
                """,
                [(*row, tracked_now) for row in products],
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


def load_demo_analytics_history(db_path: Path | str | None = None) -> dict[str, Any]:
    """Load clearly labeled synthetic 28-day demo sales and supplier history for owner demos."""
    resolved = seed_database(db_path, reset=True)
    now = datetime.now(timezone.utc)

    with get_connection(resolved) as conn:
        conn.execute("BEGIN IMMEDIATE;")
        try:
            # 1) maggi_70g: exact 4/day velocity over 7 tracked days, stock=4 -> ROP=20, target=28, reorder=24
            conn.execute(
                """
                UPDATE products
                SET stock_qty = 4,
                    lead_time_days = 3,
                    safety_buffer_days = 2,
                    review_interval_days = 2,
                    pack_size_qty = 6,
                    tracked_since = ?
                WHERE sku = 'maggi_70g';
                """,
                ((now - timedelta(days=7)).isoformat(),),
            )
            conn.execute("DELETE FROM customer_order_items WHERE sku = 'maggi_70g' AND order_id = 'ORD-SEED-001';")
            for day_offset in range(1, 8):
                ts = (now - timedelta(days=day_offset)).isoformat()
                conn.execute(
                    """
                    INSERT INTO stock_movements (
                        movement_id, sku, movement_type, qty_delta, stock_before, stock_after,
                        source_ref, notes, idempotency_key, created_at
                    )
                    VALUES (?, 'maggi_70g', 'sale', -4, 8, 4, ?, 'Synthetic demo history (4/day)', ?, ?);
                    """,
                    (
                        f"MOV-DEMO-MAGGI-{day_offset}",
                        f"ORD-DEMO-MAGGI-{day_offset}",
                        f"demo-maggi-{day_offset}",
                        ts,
                    ),
                )

            # 2) amul_milk_500ml: observed 1-day dairy lead time across 2 received demo orders, 3/day velocity
            conn.execute(
                """
                UPDATE products
                SET stock_qty = 12,
                    lead_time_days = 2,
                    safety_buffer_days = 1,
                    review_interval_days = 2,
                    pack_size_qty = 6,
                    tracked_since = ?
                WHERE sku = 'amul_milk_500ml';
                """,
                ((now - timedelta(days=14)).isoformat(),),
            )
            for day_offset in range(1, 15):
                ts = (now - timedelta(days=day_offset)).isoformat()
                conn.execute(
                    """
                    INSERT INTO stock_movements (
                        movement_id, sku, movement_type, qty_delta, stock_before, stock_after,
                        source_ref, notes, idempotency_key, created_at
                    )
                    VALUES (?, 'amul_milk_500ml', 'sale', -3, 15, 12, ?, 'Synthetic demo history (3/day)', ?, ?);
                    """,
                    (
                        f"MOV-DEMO-MILK-{day_offset}",
                        f"ORD-DEMO-MILK-{day_offset}",
                        f"demo-milk-{day_offset}",
                        ts,
                    ),
                )
            conn.execute(
                """
                INSERT INTO supplier_drafts (
                    draft_id, supplier_id, sku, product_name, current_stock, suggested_qty,
                    ordered_qty, received_qty, message, status, file_path, created_at, ordered_at, received_at
                )
                VALUES
                    ('DRF-DEMO-MILK-1', 'sup_amul', 'amul_milk_500ml', 'Amul Taaza Milk 500ml', 6, 18, 18, 18, 'Demo observed lead time 1d', 'received', '', ?, ?, ?),
                    ('DRF-DEMO-MILK-2', 'sup_amul', 'amul_milk_500ml', 'Amul Taaza Milk 500ml', 6, 18, 18, 18, 'Demo observed lead time 1d', 'received', '', ?, ?, ?);
                """,
                (
                    (now - timedelta(days=12)).isoformat(),
                    (now - timedelta(days=12)).isoformat(),
                    (now - timedelta(days=11)).isoformat(),
                    (now - timedelta(days=5)).isoformat(),
                    (now - timedelta(days=5)).isoformat(),
                    (now - timedelta(days=4)).isoformat(),
                ),
            )

            # 3) parle_g_100g: stockout warning example (stocked out on shelf, tracked 10 days)
            conn.execute(
                "UPDATE products SET stock_qty = 0, tracked_since = ? WHERE sku = 'parle_g_100g';",
                ((now - timedelta(days=10)).isoformat(),),
            )

            # 4) tata_salt_1kg: tracked 21 days with zero sales -> slow-moving stock
            conn.execute(
                "UPDATE products SET stock_qty = 15, tracked_since = ? WHERE sku = 'tata_salt_1kg';",
                ((now - timedelta(days=21)).isoformat(),),
            )

            # 5) good_day_100g: newly tracked today -> sparse history configured fallback
            conn.execute(
                "UPDATE products SET stock_qty = 10, tracked_since = ? WHERE sku = 'good_day_100g';",
                (now.isoformat(),),
            )
            conn.commit()
        except Exception:
            conn.execute("ROLLBACK;")
            raise

    return {
        "loaded": True,
        "label": "Synthetic Demo History (28-day window)",
        "db_path": str(resolved),
        "skus": [
            "maggi_70g",
            "amul_milk_500ml",
            "parle_g_100g",
            "tata_salt_1kg",
            "good_day_100g",
        ],
    }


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

