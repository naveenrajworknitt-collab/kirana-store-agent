"""Inventory Analytics MCP Server (read-only demand velocity and reorder tools)."""

from __future__ import annotations

import json
from typing import Any

from mcp.server.mcpserver import MCPServer

from kirana.analytics import compute_sku_metrics, list_all_inventory_metrics
from kirana.db import get_connection, log_audit

server = MCPServer("inventory_analytics", log_level="WARNING")


@server.tool(
    description="Compute 28-day demand velocity, availability, stockout risk, lead time source, and inventory position for a SKU."
)
def get_inventory_metrics(sku: str, window_days: int = 28) -> dict[str, Any]:
    """Return read-only inventory analytics metrics for a single SKU."""
    with get_connection() as conn:
        try:
            metrics = compute_sku_metrics(conn, sku, window_days=window_days)
        except ValueError:
            log_audit(conn, "inventory_analytics", "get_inventory_metrics", "analytics:read", "not_found", f"sku={sku}")
            return {"ok": False, "error": "UNKNOWN_SKU", "sku": sku}
        log_audit(
            conn,
            "inventory_analytics",
            "get_inventory_metrics",
            "analytics:read",
            "ok",
            f"sku={sku} rate={metrics['daily_sales_rate']} rop={metrics['reorder_point']}",
        )
    return {"ok": True, **metrics}


@server.tool(
    description="Return reorder point, target stock, confirmed incoming stock, and pack-rounded reorder recommendation for a SKU."
)
def get_reorder_recommendation(sku: str, window_days: int = 28) -> dict[str, Any]:
    """Return read-only reorder recommendation and policy breakdown for a single SKU."""
    with get_connection() as conn:
        try:
            metrics = compute_sku_metrics(conn, sku, window_days=window_days)
        except ValueError:
            log_audit(
                conn,
                "inventory_analytics",
                "get_reorder_recommendation",
                "analytics:read",
                "not_found",
                f"sku={sku}",
            )
            return {"ok": False, "error": "UNKNOWN_SKU", "sku": sku}
        log_audit(
            conn,
            "inventory_analytics",
            "get_reorder_recommendation",
            "analytics:read",
            "ok",
            f"sku={sku} rec={metrics['recommended_reorder_qty']} incoming={metrics['confirmed_incoming']}",
        )
    return {
        "ok": True,
        "sku": metrics["sku"],
        "name": metrics["name"],
        "unit": metrics["unit"],
        "supplier_id": metrics["supplier_id"],
        "supplier_name": metrics["supplier_name"],
        "window_days": metrics["window_days"],
        "daily_sales_rate": metrics["daily_sales_rate"],
        "demand_source": metrics["demand_source"],
        "effective_lead_time_days": metrics["effective_lead_time_days"],
        "lead_time_source": metrics["lead_time_source"],
        "safety_buffer_days": metrics["safety_buffer_days"],
        "review_interval_days": metrics["review_interval_days"],
        "pack_size_qty": metrics["pack_size_qty"],
        "on_hand": metrics["on_hand"],
        "confirmed_incoming": metrics["confirmed_incoming"],
        "inventory_position": metrics["inventory_position"],
        "reorder_point": metrics["reorder_point"],
        "target_stock": metrics["target_stock"],
        "needs_reorder": metrics["needs_reorder"],
        "recommended_reorder_qty": metrics["recommended_reorder_qty"],
        "days_of_stock_left": metrics["days_of_stock_left"],
        "stockout_warning": metrics["stockout_warning"],
        "slow_moving": metrics["slow_moving"],
        "active_draft": metrics["active_draft"],
    }


@server.tool(
    description="List all SKUs with inventory metrics, reorder candidates, and slow-moving stock."
)
def list_reorder_candidates(window_days: int = 28) -> dict[str, Any]:
    """Return read-only metrics across all SKUs plus filtered reorder candidates and slow-moving stock."""
    with get_connection() as conn:
        summary = list_all_inventory_metrics(conn, window_days=window_days)
        log_audit(
            conn,
            "inventory_analytics",
            "list_reorder_candidates",
            "analytics:read",
            "ok",
            f"candidates={summary['candidate_count']} slow_moving={summary['slow_moving_count']}",
        )
    return {"ok": True, **summary}


@server.resource("kirana://analytics/inventory", mime_type="application/json")
def inventory_analytics_resource() -> str:
    """Expose full 28-day inventory analytics snapshot as an MCP resource."""
    with get_connection() as conn:
        return json.dumps(list_all_inventory_metrics(conn, window_days=28), indent=2)


if __name__ == "__main__":
    server.run(transport="stdio")
