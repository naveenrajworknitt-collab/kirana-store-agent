"""Inventory MCP Server (read/query tools + catalog resource)."""

from __future__ import annotations

import json
import re
import uuid
from datetime import datetime, timezone
from typing import Any

from mcp.server.mcpserver import MCPServer

from kirana.db import get_connection, log_audit
from kirana.products import create_product_record, replace_product_photo
from kirana.security import verify_scope_token

server = MCPServer("inventory", log_level="WARNING")


def _normalize(text: str) -> str:
    return re.sub(r"[^a-z0-9\s]+", " ", text.lower()).strip()


def _score_product(query_norm: str, row: Any) -> int:
    sku_norm = _normalize(row["sku"].replace("_", " "))
    name_norm = _normalize(row["name"])
    aliases = [_normalize(a) for a in json.loads(row["aliases_json"])]
    category_norm = _normalize(row["category"])
    query_tokens = set(query_norm.split())

    if query_norm == sku_norm or query_norm == name_norm or query_norm in aliases:
        return 100
    if query_norm and (query_norm in name_norm or query_norm in sku_norm):
        return 80
    for alias in aliases:
        if query_norm and (query_norm in alias or alias in query_norm):
            return 75
    haystack_tokens = set(name_norm.split()) | set(sku_norm.split()) | set(category_norm.split())
    for alias in aliases:
        haystack_tokens |= set(alias.split())
    overlap = query_tokens & haystack_tokens
    if overlap:
        return 40 + (10 * len(overlap))
    return 0


def _product_dict(row: Any) -> dict[str, Any]:
    return {
        "sku": row["sku"],
        "name": row["name"],
        "category": row["category"],
        "unit": row["unit"],
        "unit_price": float(row["unit_price"]),
        "stock_qty": int(row["stock_qty"]),
        "reorder_threshold": int(row["reorder_threshold"]),
        "supplier_id": row["supplier_id"],
        "pack_size_label": row["pack_size_label"],
        "photo_filename": row["photo_filename"],
        "in_stock": int(row["stock_qty"]) > 0,
    }


@server.tool(description="Create a product with optional opening stock and a base64-encoded photo.")
def create_product(
    product: dict[str, Any], photo_data: str | None = None, scope_token: str | None = None
) -> dict[str, Any]:
    if not scope_token or not verify_scope_token(scope_token, "inventory:product"):
        return {"ok": False, "error": "UNAUTHORIZED_SCOPE", "message": "Owner product permission required."}
    return create_product_record(product, photo_data)


@server.tool(description="Replace a product photo with a base64-encoded image.")
def set_product_photo(sku: str, photo_data: str, scope_token: str | None = None) -> dict[str, Any]:
    if not scope_token or not verify_scope_token(scope_token, "inventory:product"):
        return {"ok": False, "error": "UNAUTHORIZED_SCOPE", "message": "Owner product permission required."}
    return replace_product_photo(sku, photo_data)


@server.tool(description="Search Kirana store products by Hinglish or English query.")
def search_products(query: str) -> dict[str, Any]:
    """Return matching products with stored prices and current stock counts."""
    query_norm = _normalize(query)
    with get_connection() as conn:
        rows = conn.execute("SELECT * FROM products ORDER BY name;").fetchall()
        scored: list[tuple[int, dict[str, Any]]] = []
        for row in rows:
            score = _score_product(query_norm, row)
            if score > 0:
                item = _product_dict(row)
                item["match_score"] = score
                scored.append((score, item))
        scored.sort(key=lambda pair: (-pair[0], pair[1]["name"]))
        matches = [item for _, item in scored]
        log_audit(
            conn,
            "inventory",
            "search_products",
            "inventory:read",
            "ok",
            f"query={query_norm!r} matches={len(matches)}",
        )
    return {"query": query, "matches": matches}


@server.tool(description="Fetch exact product details and live stock for a SKU.")
def get_product(sku: str) -> dict[str, Any]:
    """Fetch a single product by SKU."""
    with get_connection() as conn:
        row = conn.execute("SELECT * FROM products WHERE sku = ?;", (sku,)).fetchone()
        if row is None:
            log_audit(conn, "inventory", "get_product", "inventory:read", "not_found", f"sku={sku}")
            return {"found": False, "sku": sku}
        log_audit(conn, "inventory", "get_product", "inventory:read", "ok", f"sku={sku} stock={row['stock_qty']}")
        return {"found": True, "product": _product_dict(row)}


@server.tool(description="Suggest in-stock substitutes in the same category when a SKU is sold out.")
def suggest_substitutes(sku: str) -> dict[str, Any]:
    """Find in-stock substitutes in the same category as the given SKU."""
    with get_connection() as conn:
        target = conn.execute("SELECT * FROM products WHERE sku = ?;", (sku,)).fetchone()
        if target is None:
            log_audit(conn, "inventory", "suggest_substitutes", "inventory:read", "not_found", f"sku={sku}")
            return {"found": False, "sku": sku, "substitutes": []}
        rows = conn.execute(
            """
            SELECT * FROM products
            WHERE category = ? AND sku != ? AND stock_qty > 0
            ORDER BY stock_qty DESC, unit_price ASC;
            """,
            (target["category"], sku),
        ).fetchall()
        subs = [_product_dict(r) for r in rows]
        log_audit(
            conn,
            "inventory",
            "suggest_substitutes",
            "inventory:read",
            "ok",
            f"sku={sku} substitutes={[s['sku'] for s in subs]}",
        )
    return {"found": True, "requested_sku": sku, "category": target["category"], "substitutes": subs}


@server.tool(description="List products whose stock is at or below reorder threshold.")
def check_low_stock(threshold_override: int | None = None) -> dict[str, Any]:
    """Return all products needing restock."""
    with get_connection() as conn:
        if threshold_override is not None:
            rows = conn.execute(
                "SELECT * FROM products WHERE stock_qty <= ? ORDER BY stock_qty ASC, name;",
                (threshold_override,),
            ).fetchall()
        else:
            rows = conn.execute(
                "SELECT * FROM products WHERE stock_qty <= reorder_threshold ORDER BY stock_qty ASC, name;"
            ).fetchall()
        low_items = [_product_dict(r) for r in rows]
        log_audit(
            conn,
            "inventory",
            "check_low_stock",
            "inventory:read",
            "ok",
            f"low_count={len(low_items)}",
        )
    return {"low_stock_items": low_items}


@server.tool(description="Adjust product stock by a positive or negative delta and record an audit movement.")
def adjust_stock(
    sku: str,
    qty_delta: int,
    reason: str = "manual_adjustment",
    idempotency_key: str | None = None,
    scope_token: str | None = None,
) -> dict[str, Any]:
    """Apply a validated stock adjustment in a single transaction with movement logging."""
    with get_connection() as conn:
        if not scope_token or not verify_scope_token(scope_token, "inventory:adjust"):
            log_audit(conn, "inventory", "adjust_stock", "inventory:adjust", "denied", "invalid_scope_token")
            return {
                "ok": False,
                "error": "UNAUTHORIZED_SCOPE",
                "message": "Missing or invalid inventory:adjust capability token.",
            }
        if int(qty_delta) == 0:
            return {"ok": False, "error": "ZERO_DELTA", "message": "qty_delta must be non-zero."}

        effective_key = (idempotency_key or "").strip() or None
        conn.execute("BEGIN IMMEDIATE;")
        try:
            if effective_key:
                existing = conn.execute(
                    "SELECT * FROM stock_movements WHERE idempotency_key = ?;",
                    (effective_key,),
                ).fetchone()
                if existing is not None:
                    conn.execute("COMMIT;")
                    return {
                        "ok": True,
                        "idempotent_replay": True,
                        "movement_id": existing["movement_id"],
                        "sku": existing["sku"],
                        "qty_delta": int(existing["qty_delta"]),
                        "stock_before": int(existing["stock_before"]),
                        "stock_after": int(existing["stock_after"]),
                    }

            product = conn.execute("SELECT * FROM products WHERE sku = ?;", (sku,)).fetchone()
            if product is None:
                conn.execute("ROLLBACK;")
                log_audit(conn, "inventory", "adjust_stock", "inventory:adjust", "not_found", f"sku={sku}")
                return {"ok": False, "error": "UNKNOWN_SKU", "sku": sku}

            stock_before = int(product["stock_qty"])
            stock_after = stock_before + int(qty_delta)
            if stock_after < 0:
                conn.execute("ROLLBACK;")
                log_audit(
                    conn,
                    "inventory",
                    "adjust_stock",
                    "inventory:adjust",
                    "rejected",
                    f"sku={sku} before={stock_before} delta={qty_delta}",
                )
                return {
                    "ok": False,
                    "error": "NEGATIVE_STOCK_NOT_ALLOWED",
                    "sku": sku,
                    "stock_before": stock_before,
                    "requested_delta": int(qty_delta),
                }

            movement_id = f"MOV-{uuid.uuid4().hex[:8].upper()}"
            created_at = datetime.now(timezone.utc).isoformat()
            conn.execute("UPDATE products SET stock_qty = ? WHERE sku = ?;", (stock_after, sku))
            conn.execute(
                """
                INSERT INTO stock_movements (
                    movement_id, sku, movement_type, qty_delta, stock_before, stock_after,
                    source_ref, notes, idempotency_key, created_at
                ) VALUES (?, ?, 'adjustment', ?, ?, ?, ?, ?, ?, ?);
                """,
                (
                    movement_id,
                    sku,
                    int(qty_delta),
                    stock_before,
                    stock_after,
                    "owner_adjustment",
                    reason.strip() or "manual_adjustment",
                    effective_key or f"adj:{movement_id}",
                    created_at,
                ),
            )
            log_audit(
                conn,
                "inventory",
                "adjust_stock",
                "inventory:adjust",
                "ok",
                f"sku={sku} delta={qty_delta} after={stock_after}",
            )
            conn.execute("COMMIT;")
        except Exception:
            conn.execute("ROLLBACK;")
            raise

    return {
        "ok": True,
        "idempotent_replay": False,
        "movement_id": movement_id,
        "sku": sku,
        "product_name": product["name"],
        "qty_delta": int(qty_delta),
        "stock_before": stock_before,
        "stock_after": stock_after,
        "reason": reason.strip() or "manual_adjustment",
        "created_at": created_at,
    }


@server.resource("kirana://inventory/catalog", mime_type="application/json")
def inventory_catalog_resource() -> str:
    """Expose full live inventory catalog as an MCP resource."""
    with get_connection() as conn:
        rows = conn.execute("SELECT * FROM products ORDER BY category, name;").fetchall()
    return json.dumps([_product_dict(r) for r in rows], indent=2)


if __name__ == "__main__":
    server.run(transport="stdio")
