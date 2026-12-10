"""Customer History MCP Server (read-only least-privilege server)."""

from __future__ import annotations

import json
import re
from typing import Any

from mcp.server.mcpserver import MCPServer

from kirana.db import get_connection, log_audit

server = MCPServer("customer_history", log_level="WARNING")


def _normalize(text: str) -> str:
    return re.sub(r"[^a-z0-9\s]+", " ", text.lower()).strip()


@server.tool(description="Fetch customer profile and recent order count.")
def get_customer_profile(customer_id: str) -> dict[str, Any]:
    """Return customer profile details (read-only)."""
    with get_connection() as conn:
        customer = conn.execute("SELECT * FROM customers WHERE customer_id = ?;", (customer_id,)).fetchone()
        if customer is None:
            log_audit(conn, "customer_history", "get_customer_profile", "customer:read", "not_found", f"id={customer_id}")
            return {"found": False, "customer_id": customer_id}
        count_row = conn.execute(
            "SELECT COUNT(*) AS cnt FROM customer_orders WHERE customer_id = ? AND status = 'completed';",
            (customer_id,),
        ).fetchone()
        log_audit(conn, "customer_history", "get_customer_profile", "customer:read", "ok", f"id={customer_id}")
        return {
            "found": True,
            "customer_id": customer["customer_id"],
            "name": customer["name"],
            "phone": customer["phone"],
            "completed_orders": int(count_row["cnt"]) if count_row else 0,
        }


@server.tool(description="Resolve 'same item as last time' by matching customer history against a category or hint.")
def get_last_ordered_by_category(customer_id: str, category_or_hint: str) -> dict[str, Any]:
    """Look up the most recent completed purchase matching a category or product hint."""
    hint = _normalize(category_or_hint)
    hint_tokens = set(hint.split())
    with get_connection() as conn:
        rows = conn.execute(
            """
            SELECT
                co.order_id,
                co.created_at,
                coi.sku,
                coi.quantity,
                p.name AS product_name,
                p.category,
                p.aliases_json,
                p.unit,
                p.unit_price,
                p.stock_qty
            FROM customer_orders co
            JOIN customer_order_items coi ON co.order_id = coi.order_id
            JOIN products p ON coi.sku = p.sku
            WHERE co.customer_id = ? AND co.status = 'completed'
            ORDER BY co.created_at DESC, coi.id DESC;
            """,
            (customer_id,),
        ).fetchall()

        matched_row = None
        for row in rows:
            cat_norm = _normalize(row["category"])
            name_norm = _normalize(row["product_name"])
            aliases = [_normalize(a) for a in json.loads(row["aliases_json"])]
            tokens = set(cat_norm.split()) | set(name_norm.split())
            for alias in aliases:
                tokens |= set(alias.split())
            if hint in cat_norm or cat_norm in hint or (hint_tokens & tokens):
                matched_row = row
                break

        if matched_row is None:
            log_audit(
                conn,
                "customer_history",
                "get_last_ordered_by_category",
                "customer:read",
                "not_found",
                f"customer={customer_id} hint={hint!r}",
            )
            return {"found": False, "customer_id": customer_id, "hint": category_or_hint}

        log_audit(
            conn,
            "customer_history",
            "get_last_ordered_by_category",
            "customer:read",
            "ok",
            f"customer={customer_id} resolved_sku={matched_row['sku']} stock={matched_row['stock_qty']}",
        )
        return {
            "found": True,
            "customer_id": customer_id,
            "last_order_id": matched_row["order_id"],
            "last_ordered_at": matched_row["created_at"],
            "sku": matched_row["sku"],
            "product_name": matched_row["product_name"],
            "category": matched_row["category"],
            "unit": matched_row["unit"],
            "last_quantity": int(matched_row["quantity"]),
            "unit_price": float(matched_row["unit_price"]),
            "current_stock": int(matched_row["stock_qty"]),
            "in_stock": int(matched_row["stock_qty"]) > 0,
        }


@server.resource("kirana://customers/{customer_id}/history", mime_type="application/json")
def customer_history_resource(customer_id: str) -> str:
    """Expose customer's past order history as an MCP resource."""
    with get_connection() as conn:
        rows = conn.execute(
            """
            SELECT co.order_id, co.created_at, co.total_amount, coi.sku, coi.product_name, coi.quantity, coi.line_total
            FROM customer_orders co
            JOIN customer_order_items coi ON co.order_id = coi.order_id
            WHERE co.customer_id = ?
            ORDER BY co.created_at DESC;
            """,
            (customer_id,),
        ).fetchall()
    return json.dumps([dict(r) for r in rows], indent=2)


if __name__ == "__main__":
    server.run(transport="stdio")
