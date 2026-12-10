"""Tests for automatic inventory management and the inventory_analytics MCP server."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from kirana.db import get_connection, load_demo_analytics_history, seed_database
from kirana.mcp_hub import KiranaMCPHub


@pytest.mark.asyncio
async def test_exact_reorder_math_and_procurement_lifecycle(tmp_path: Path) -> None:
    db_path = tmp_path / "analytics.db"
    drafts_dir = tmp_path / "drafts"
    seed_database(db_path, reset=True)

    now = datetime.now(timezone.utc)
    tracked_since = (now - timedelta(days=7)).isoformat()
    with get_connection(db_path) as conn:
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
            (tracked_since,),
        )
        conn.execute(
            "DELETE FROM customer_order_items WHERE sku = 'maggi_70g' AND order_id = 'ORD-SEED-001';"
        )
        # Insert 7 days * 4 units/day = 28 units sold across 7 tracked available days.
        for day_offset in range(1, 8):
            ts = (now - timedelta(days=day_offset)).isoformat()
            conn.execute(
                """
                INSERT INTO stock_movements (
                    movement_id, sku, movement_type, qty_delta, stock_before, stock_after,
                    source_ref, notes, idempotency_key, created_at
                )
                VALUES (?, 'maggi_70g', 'sale', -4, 8, 4, ?, 'daily sale', ?, ?);
                """,
                (
                    f"MOV-MATH-{day_offset}",
                    f"ORD-MATH-{day_offset}",
                    f"math-sale-{day_offset}",
                    ts,
                ),
            )
        conn.commit()

    async with KiranaMCPHub(db_path=db_path, drafts_dir=drafts_dir) as hub:
        rec = await hub.call_tool(
            "inventory_analytics",
            "get_reorder_recommendation",
            {"sku": "maggi_70g", "window_days": 28},
        )
        assert rec["daily_sales_rate"] == 4.0
        assert rec["reorder_point"] == 20
        assert rec["target_stock"] == 28
        assert rec["on_hand"] == 4
        assert rec["confirmed_incoming"] == 0
        assert rec["inventory_position"] == 4
        assert rec["recommended_reorder_qty"] == 24
        assert rec["lead_time_source"] == "configured_default"

        draft1 = await hub.call_tool(
            "supplier_comms",
            "generate_restock_draft",
            {
                "sku": "maggi_70g",
                "target_stock": rec["target_stock"],
                "suggested_qty_override": rec["recommended_reorder_qty"],
                "scope_token": hub.issue_token("supplier:draft"),
            },
        )
        draft2 = await hub.call_tool(
            "supplier_comms",
            "generate_restock_draft",
            {
                "sku": "maggi_70g",
                "target_stock": rec["target_stock"],
                "suggested_qty_override": rec["recommended_reorder_qty"],
                "scope_token": hub.issue_token("supplier:draft"),
            },
        )
        assert draft1["draft_id"] == draft2["draft_id"]
        assert draft2["reused_existing"] is True

        ordered = await hub.call_tool(
            "supplier_comms",
            "mark_order_placed",
            {
                "draft_id": draft1["draft_id"],
                "ordered_qty": 24,
                "scope_token": hub.issue_token("supplier:draft"),
            },
        )
        assert ordered["status"] == "ordered"
        assert ordered["ordered_qty"] == 24

        rec_after_order = await hub.call_tool(
            "inventory_analytics",
            "get_reorder_recommendation",
            {"sku": "maggi_70g", "window_days": 28},
        )
        assert rec_after_order["confirmed_incoming"] == 24
        assert rec_after_order["inventory_position"] == 28
        assert rec_after_order["recommended_reorder_qty"] == 0

        received = await hub.call_tool(
            "supplier_comms",
            "receive_supplier_order",
            {
                "draft_id": draft1["draft_id"],
                "received_qty": 24,
                "idempotency_key": "rcpt-maggi-1",
                "scope_token": hub.issue_token("supplier:draft"),
            },
        )
        assert received["status"] == "received"
        assert received["on_hand_after"] == 28
        assert received["idempotent_replay"] is False

        repeat_receipt = await hub.call_tool(
            "supplier_comms",
            "receive_supplier_order",
            {
                "draft_id": draft1["draft_id"],
                "received_qty": 24,
                "idempotency_key": "rcpt-maggi-1",
                "scope_token": hub.issue_token("supplier:draft"),
            },
        )
        assert repeat_receipt["idempotent_replay"] is True
        assert repeat_receipt["on_hand_after"] == 28

        rec_after_receipt = await hub.call_tool(
            "inventory_analytics",
            "get_reorder_recommendation",
            {"sku": "maggi_70g", "window_days": 28},
        )
        assert rec_after_receipt["on_hand"] == 28
        assert rec_after_receipt["confirmed_incoming"] == 0
        assert rec_after_receipt["inventory_position"] == 28

    with get_connection(db_path) as conn:
        restocks = conn.execute(
            "SELECT * FROM stock_movements WHERE sku = 'maggi_70g' AND movement_type = 'restock';"
        ).fetchall()
        assert len(restocks) == 1
        assert restocks[0]["qty_delta"] == 24
        assert restocks[0]["stock_before"] == 4
        assert restocks[0]["stock_after"] == 28


@pytest.mark.asyncio
async def test_checkout_sale_movement_dedup_and_historical_orders(tmp_path: Path) -> None:
    db_path = tmp_path / "checkout_mov.db"
    drafts_dir = tmp_path / "drafts"
    seed_database(db_path, reset=True)

    # Seed includes ORD-SEED-001 for parle_g_100g qty=2 (no stock_movements row initially).
    async with KiranaMCPHub(db_path=db_path, drafts_dir=drafts_dir) as hub:
        checkout_1 = await hub.call_tool(
            "billing",
            "checkout_order",
            {
                "customer_id": "cust_ravi",
                "items": [{"sku": "maggi_70g", "quantity": 2}],
                "idempotency_key": "chk-mov-1",
                "confirmed": True,
                "scope_token": hub.issue_token("billing:checkout"),
            },
        )
        checkout_2 = await hub.call_tool(
            "billing",
            "checkout_order",
            {
                "customer_id": "cust_ravi",
                "items": [{"sku": "maggi_70g", "quantity": 2}],
                "idempotency_key": "chk-mov-1",
                "confirmed": True,
                "scope_token": hub.issue_token("billing:checkout"),
            },
        )
        assert checkout_1["order_id"] == checkout_2["order_id"]
        assert checkout_2["already_processed"] is True

        maggi_metrics = await hub.call_tool(
            "inventory_analytics",
            "get_inventory_metrics",
            {"sku": "maggi_70g", "window_days": 28},
        )
        # 2 units from chk-mov-1 + 1 historical unit from ORD-SEED-001 = 3 units (no double-count).
        assert maggi_metrics["units_sold_window"] == 3

        parle_metrics = await hub.call_tool(
            "inventory_analytics",
            "get_inventory_metrics",
            {"sku": "parle_g_100g", "window_days": 28},
        )
        assert parle_metrics["units_sold_window"] == 1

    with get_connection(db_path) as conn:
        sale_rows = conn.execute(
            "SELECT * FROM stock_movements WHERE sku = 'maggi_70g' AND movement_type = 'sale';"
        ).fetchall()
        assert len(sale_rows) == 1
        assert sale_rows[0]["qty_delta"] == -2
        assert sale_rows[0]["stock_before"] == 6
        assert sale_rows[0]["stock_after"] == 4
        assert sale_rows[0]["source_ref"] == checkout_1["order_id"]


@pytest.mark.asyncio
async def test_sparse_history_stockout_warning_slow_moving_and_observed_lead_time(
    tmp_path: Path,
) -> None:
    db_path = tmp_path / "edge_analytics.db"
    drafts_dir = tmp_path / "drafts"
    seed_database(db_path, reset=True)

    now = datetime.now(timezone.utc)
    tracked_14d = (now - timedelta(days=14)).isoformat()
    tracked_1d = (now - timedelta(hours=12)).isoformat()

    with get_connection(db_path) as conn:
        # 1) amul_butter_100g: tracked for 14 days, 0 sales -> slow-moving, NOT sparse.
        conn.execute(
            "UPDATE products SET stock_qty = 10, tracked_since = ? WHERE sku = 'amul_butter_100g';",
            (tracked_14d,),
        )
        # 2) good_day_100g: tracked only 12 hours, 0 sales -> sparse history configured fallback.
        conn.execute(
            "UPDATE products SET stock_qty = 2, tracked_since = ? WHERE sku = 'good_day_100g';",
            (tracked_1d,),
        )
        # 3) parle_g_100g: tracked 10 days, currently stock=0, had restock + stockout.
        conn.execute(
            "UPDATE products SET tracked_since = ? WHERE sku = 'parle_g_100g';",
            ((now - timedelta(days=10)).isoformat(),),
        )
        # 4) maggi_70g: 2 received supplier orders with 4d and 6d lead times -> observed = 5d.
        conn.execute(
            """
            INSERT INTO supplier_drafts (
                draft_id, supplier_id, sku, product_name, current_stock, suggested_qty,
                ordered_qty, received_qty, message, status, file_path, created_at, ordered_at, received_at
            )
            VALUES
                ('DRF-OBS-1', 'sup_nestle', 'maggi_70g', 'Maggi 2-Minute Noodles 70g', 4, 12, 12, 12, 'obs1', 'received', '', ?, ?, ?),
                ('DRF-OBS-2', 'sup_nestle', 'maggi_70g', 'Maggi 2-Minute Noodles 70g', 4, 12, 12, 12, 'obs2', 'received', '', ?, ?, ?);
            """,
            (
                (now - timedelta(days=20)).isoformat(),
                (now - timedelta(days=20)).isoformat(),
                (now - timedelta(days=16)).isoformat(),
                (now - timedelta(days=12)).isoformat(),
                (now - timedelta(days=12)).isoformat(),
                (now - timedelta(days=6)).isoformat(),
            ),
        )
        conn.commit()

    async with KiranaMCPHub(db_path=db_path, drafts_dir=drafts_dir) as hub:
        butter = await hub.call_tool(
            "inventory_analytics",
            "get_inventory_metrics",
            {"sku": "amul_butter_100g", "window_days": 28},
        )
        assert butter["slow_moving"] is True
        assert butter["demand_source"] != "configured_fallback"
        assert butter["daily_sales_rate"] == 0.0

        good_day = await hub.call_tool(
            "inventory_analytics",
            "get_reorder_recommendation",
            {"sku": "good_day_100g", "window_days": 28},
        )
        assert good_day["demand_source"] == "configured_fallback"
        assert good_day["slow_moving"] is False

        parle = await hub.call_tool(
            "inventory_analytics",
            "get_inventory_metrics",
            {"sku": "parle_g_100g", "window_days": 28},
        )
        assert parle["stockout_days"] >= 1
        assert parle["stockout_warning"] is True

        maggi = await hub.call_tool(
            "inventory_analytics",
            "get_inventory_metrics",
            {"sku": "maggi_70g", "window_days": 28},
        )
        assert maggi["lead_time_source"] == "observed"
        assert maggi["effective_lead_time_days"] == 5

        adj = await hub.call_tool(
            "inventory",
            "adjust_stock",
            {
                "sku": "amul_milk_1l",
                "qty_delta": 3,
                "reason": "morning delivery",
                "scope_token": hub.issue_token("inventory:adjust"),
            },
        )
        assert adj["stock_after"] == adj["stock_before"] + 3

        bad_adj = await hub.call_tool(
            "inventory",
            "adjust_stock",
            {
                "sku": "amul_milk_1l",
                "qty_delta": -999,
                "reason": "invalid negative",
                "scope_token": hub.issue_token("inventory:adjust"),
            },
        )
        assert bad_adj["ok"] is False
        assert bad_adj["error"] == "NEGATIVE_STOCK_NOT_ALLOWED"

        candidates = await hub.call_tool(
            "inventory_analytics",
            "list_reorder_candidates",
            {"window_days": 28},
        )
        assert candidates["count"] == len(candidates["items"])
        assert any(item["sku"] == "parle_g_100g" for item in candidates["candidates"])


def test_load_demo_analytics_history(tmp_path: Path) -> None:
    db_path = tmp_path / "demo_hist.db"
    seed_database(db_path, reset=True)
    summary = load_demo_analytics_history(db_path)
    assert summary["loaded"] is True
    assert "maggi_70g" in summary["skus"]
