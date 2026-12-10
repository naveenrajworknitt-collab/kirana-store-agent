"""Inventory MCP Server (read/query tools + catalog resource)."""

from __future__ import annotations

import json
import re
from typing import Any

from mcp.server.mcpserver import MCPServer

from kirana.db import get_connection, log_audit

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
        "in_stock": int(row["stock_qty"]) > 0,
    }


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


@server.resource("kirana://inventory/catalog", mime_type="application/json")
def inventory_catalog_resource() -> str:
    """Expose full live inventory catalog as an MCP resource."""
    with get_connection() as conn:
        rows = conn.execute("SELECT * FROM products ORDER BY category, name;").fetchall()
    return json.dumps([_product_dict(r) for r in rows], indent=2)


if __name__ == "__main__":
    server.run(transport="stdio")
