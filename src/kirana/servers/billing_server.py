"""Billing & Checkout MCP Server (stored-price quotes + atomic idempotent checkout)."""

from __future__ import annotations

import json
import logging
import sqlite3
import uuid
from contextlib import closing
from datetime import datetime, timezone
from typing import Any

from mcp.server.mcpserver import MCPServer
from pydantic import BaseModel, ConfigDict, Field

from kirana.cloud_config import PersistenceConflict
from kirana.db import get_connection, log_audit
from kirana.security import customer_checkout_key, verify_scope_token

server = MCPServer("billing", log_level="WARNING")
_AUDIT = logging.getLogger("kirana.audit")


class OrderLineInput(BaseModel):
    """Line item request; ignores any client-supplied price fields."""

    model_config = ConfigDict(extra="ignore")

    sku: str = Field(min_length=1)
    quantity: int = Field(gt=0)


def _merge_items(items: list[OrderLineInput]) -> list[tuple[str, int]]:
    merged: dict[str, int] = {}
    for item in items:
        merged[item.sku] = merged.get(item.sku, 0) + item.quantity
    return list(merged.items())


@server.tool(description="Generate a quote strictly from SQLite stored prices without deducting stock.")
def create_quote(items: list[OrderLineInput]) -> dict[str, Any]:
    """Compute itemized quote from stored prices and verify current stock."""
    if not items:
        return {"ok": False, "error": "EMPTY_CART", "message": "No items supplied for quote."}

    merged = _merge_items(items)
    lines: list[dict[str, Any]] = []
    shortages: list[dict[str, Any]] = []
    total_amount = 0.0

    with get_connection() as conn:
        for sku, qty in merged:
            row = conn.execute("SELECT * FROM products WHERE sku = ?;", (sku,)).fetchone()
            if row is None:
                log_audit(conn, "billing", "create_quote", "billing:quote", "error", "unknown_sku")
                return {"ok": False, "error": "UNKNOWN_SKU", "sku": sku}
            stock_qty = int(row["stock_qty"])
            unit_price = float(row["unit_price"])
            if stock_qty < qty:
                shortages.append(
                    {
                        "sku": sku,
                        "name": row["name"],
                        "requested_qty": qty,
                        "available_qty": stock_qty,
                    }
                )
            line_total = round(unit_price * qty, 2)
            total_amount = round(total_amount + line_total, 2)
            lines.append(
                {
                    "sku": sku,
                    "product_name": row["name"],
                    "unit": row["unit"],
                    "quantity": qty,
                    "unit_price": unit_price,
                    "line_total": line_total,
                    "available_stock": stock_qty,
                }
            )

        if shortages:
            log_audit(conn, "billing", "create_quote", "billing:quote", "shortage", f"shortages={len(shortages)}")
            return {"ok": False, "error": "INSUFFICIENT_STOCK", "shortages": shortages, "lines": lines}

        log_audit(
            conn,
            "billing",
            "create_quote",
            "billing:quote",
            "ok",
            f"items={len(lines)} total={total_amount}",
        )

    return {
        "ok": True,
        "currency": "INR",
        "lines": lines,
        "total_amount": total_amount,
        "requires_confirmation": True,
    }


@server.tool(
    description=(
        "Execute atomic checkout in one SQLite transaction after explicit confirmation "
        "and scoped capability token verification."
    )
)
def checkout_order(
    customer_id: str,
    items: list[OrderLineInput],
    idempotency_key: str,
    confirmed: bool,
    scope_token: str,
    cart_revision: int | None = None,
) -> dict[str, Any]:
    """Recheck stock, deduct inventory, and persist order atomically with idempotency protection."""
    for _ in range(3):
        try:
            return _checkout_order(customer_id, items, idempotency_key, confirmed, scope_token, cart_revision)
        except PersistenceConflict:
            continue
    return {"ok": False, "error": "TOOL_FAILED", "message": "The store is busy. Retry the same checkout."}


def _checkout_order(
    customer_id: str,
    items: list[OrderLineInput],
    idempotency_key: str,
    confirmed: bool,
    scope_token: str,
    cart_revision: int | None,
) -> dict[str, Any]:
    with closing(get_connection()) as conn:
        if not confirmed:
            log_audit(conn, "billing", "checkout_order", "billing:checkout", "blocked", "confirmed=False")
            return {
                "ok": False,
                "error": "CONFIRMATION_REQUIRED",
                "message": "Explicit customer confirmation is required before checkout.",
            }

        if not verify_scope_token(scope_token, "billing:checkout") or (
            (subject := scope_token.split("|", 2)[1]).startswith("customer-") and subject != f"customer-{customer_id}"
        ):
            log_audit(conn, "billing", "checkout_order", "billing:checkout", "denied", "invalid_scope_token")
            return {
                "ok": False,
                "error": "UNAUTHORIZED_SCOPE",
                "message": "Missing or invalid billing:checkout capability token.",
            }

        if not idempotency_key.strip() or not items:
            log_audit(conn, "billing", "checkout_order", "billing:checkout", "error", "missing_key_or_items")
            return {
                "ok": False,
                "error": "INVALID_REQUEST",
                "message": "Both idempotency_key and non-empty items are required.",
            }

        merged = _merge_items(items)
        conn.execute("BEGIN IMMEDIATE;")
        try:
            existing = conn.execute(
                "SELECT * FROM customer_orders WHERE idempotency_key = ?;",
                (idempotency_key,),
            ).fetchone()
            if existing is not None:
                if existing["customer_id"] != customer_id:
                    conn.execute("ROLLBACK;")
                    _AUDIT.warning("event=checkout_denied reason=replay_identity")
                    return {"ok": False, "error": "IDEMPOTENCY_CONFLICT"}
                existing_items = conn.execute(
                    "SELECT sku, product_name, quantity, unit_price, line_total FROM customer_order_items WHERE order_id = ? ORDER BY id;",
                    (existing["order_id"],),
                ).fetchall()
                if {line["sku"]: line["quantity"] for line in existing_items} != dict(merged):
                    conn.execute("ROLLBACK;")
                    _AUDIT.warning("event=checkout_denied reason=replay_items")
                    return {"ok": False, "error": "IDEMPOTENCY_CONFLICT"}
                # A read-only replay should not change the Firestore store revision.
                conn.execute("ROLLBACK;")
                return {
                    "ok": True,
                    "already_processed": True,
                    "order_id": existing["order_id"],
                    "customer_id": existing["customer_id"],
                    "total_amount": float(existing["total_amount"]),
                    "items": [dict(r) for r in existing_items],
                    "low_stock_items": [],
                    "message": "Order already confirmed earlier; stock was not deducted again.",
                }

            if cart_revision is not None and not _current_cart_matches(conn, customer_id, cart_revision, idempotency_key, merged):
                conn.execute("ROLLBACK;")
                return {"ok": False, "error": "CART_CHANGED"}

            customer_row = conn.execute(
                "SELECT customer_id FROM customers WHERE customer_id = ?;",
                (customer_id,),
            ).fetchone()
            if customer_row is None:
                conn.execute("ROLLBACK;")
                return {"ok": False, "error": "UNKNOWN_CUSTOMER", "customer_id": customer_id}

            order_lines: list[dict[str, Any]] = []
            low_stock_items: list[dict[str, Any]] = []
            total_amount = 0.0

            for sku, qty in merged:
                product = conn.execute("SELECT * FROM products WHERE sku = ?;", (sku,)).fetchone()
                if product is None:
                    conn.execute("ROLLBACK;")
                    return {"ok": False, "error": "UNKNOWN_SKU", "sku": sku}
                available = int(product["stock_qty"])
                if available < qty:
                    conn.execute("ROLLBACK;")
                    log_audit(
                        conn,
                        "billing",
                        "checkout_order",
                        "billing:checkout",
                        "insufficient_stock",
                        f"sku={sku} req={qty} avail={available}",
                    )
                    return {
                        "ok": False,
                        "error": "INSUFFICIENT_STOCK",
                        "sku": sku,
                        "product_name": product["name"],
                        "requested_qty": qty,
                        "available_qty": available,
                    }

                new_stock = available - qty
                unit_price = float(product["unit_price"])
                line_total = round(unit_price * qty, 2)
                total_amount = round(total_amount + line_total, 2)

                conn.execute("UPDATE products SET stock_qty = ? WHERE sku = ?;", (new_stock, sku))
                order_lines.append(
                    {
                        "sku": sku,
                        "product_name": product["name"],
                        "quantity": qty,
                        "unit_price": unit_price,
                        "line_total": line_total,
                        "remaining_stock": new_stock,
                    }
                )
                if new_stock <= int(product["reorder_threshold"]):
                    low_stock_items.append(
                        {
                            "sku": sku,
                            "product_name": product["name"],
                            "remaining_stock": new_stock,
                            "reorder_threshold": int(product["reorder_threshold"]),
                            "supplier_id": product["supplier_id"],
                        }
                    )

            order_id = f"ORD-{uuid.uuid4().hex[:8].upper()}"
            created_at = datetime.now(timezone.utc).isoformat()
            conn.execute(
                """
                INSERT INTO customer_orders (order_id, customer_id, idempotency_key, status, total_amount, created_at)
                VALUES (?, ?, ?, 'completed', ?, ?);
                """,
                (order_id, customer_id, idempotency_key, total_amount, created_at),
            )
            for line in order_lines:
                conn.execute(
                    """
                    INSERT INTO customer_order_items (order_id, sku, product_name, quantity, unit_price, line_total)
                    VALUES (?, ?, ?, ?, ?, ?);
                    """,
                    (
                        order_id,
                        line["sku"],
                        line["product_name"],
                        line["quantity"],
                        line["unit_price"],
                        line["line_total"],
                    ),
                )
                stock_after = int(line["remaining_stock"])
                stock_before = stock_after + int(line["quantity"])
                conn.execute(
                    """
                    INSERT INTO stock_movements (
                        movement_id, sku, movement_type, qty_delta, stock_before, stock_after,
                        source_ref, notes, idempotency_key, created_at
                    ) VALUES (?, ?, 'sale', ?, ?, ?, ?, ?, ?, ?);
                    """,
                    (
                        f"MOV-{uuid.uuid4().hex[:8].upper()}",
                        line["sku"],
                        -int(line["quantity"]),
                        stock_before,
                        stock_after,
                        order_id,
                        "Customer checkout",
                        f"sale:{order_id}:{line['sku']}",
                        created_at,
                    ),
                )
            log_audit(
                conn,
                "billing",
                "checkout_order",
                "billing:checkout",
                "ok",
                f"order_id={order_id} total={total_amount} low_stock={[x['sku'] for x in low_stock_items]}",
            )
            conn.execute("COMMIT;")
        except Exception:
            if conn.in_transaction:
                conn.rollback()
            raise

    return {
        "ok": True,
        "already_processed": False,
        "order_id": order_id,
        "customer_id": customer_id,
        "currency": "INR",
        "total_amount": total_amount,
        "items": order_lines,
        "low_stock_items": low_stock_items,
    }


def _current_cart_matches(
    conn: sqlite3.Connection, customer_id: str, version: int, idempotency_key: str, merged: list[tuple[str, int]]
) -> bool:
    row = conn.execute(
        "SELECT state_json FROM customer_portal_state WHERE customer_id = ? AND version = ?",
        (customer_id, version),
    ).fetchone()
    if row is None:
        return False
    state = json.loads(row["state_json"])
    cycle = state.get("cart_cycle")
    if not isinstance(cycle, str) or customer_checkout_key(customer_id, cycle) != idempotency_key:
        return False
    return {sku: item["quantity"] for sku, item in state["cart"].items()} == dict(merged)


@server.resource("kirana://billing/orders/{order_id}", mime_type="application/json")
def order_receipt_resource(order_id: str) -> str:
    """Expose persisted order receipt as an MCP resource."""
    with get_connection() as conn:
        order = conn.execute("SELECT * FROM customer_orders WHERE order_id = ?;", (order_id,)).fetchone()
        if order is None:
            return json.dumps({"found": False, "order_id": order_id})
        items = conn.execute("SELECT * FROM customer_order_items WHERE order_id = ?;", (order_id,)).fetchall()
    return json.dumps({"order": dict(order), "items": [dict(i) for i in items]}, indent=2)


if __name__ == "__main__":
    server.run(transport="stdio")
