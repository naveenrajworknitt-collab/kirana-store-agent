"""Pure inventory analytics and reorder policy computations over SQLite data."""

from __future__ import annotations

import math
import sqlite3
from datetime import datetime, timedelta, timezone
from typing import Any


def _parse_iso(ts: str | None) -> datetime | None:
    if not ts:
        return None
    try:
        dt = datetime.fromisoformat(ts.replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.astimezone(timezone.utc)
    except ValueError:
        return None


def _get_effective_lead_time(
    conn: sqlite3.Connection,
    sku: str,
    default_lead_time_days: int,
) -> dict[str, Any]:
    rows = conn.execute(
        """
        SELECT ordered_at, received_at
        FROM supplier_drafts
        WHERE sku = ?
          AND status = 'received'
          AND ordered_at IS NOT NULL
          AND received_at IS NOT NULL
        ORDER BY received_at DESC
        LIMIT 10;
        """,
        (sku,),
    ).fetchall()

    samples: list[float] = []
    for row in rows:
        ordered_dt = _parse_iso(row["ordered_at"])
        received_dt = _parse_iso(row["received_at"])
        if ordered_dt is not None and received_dt is not None and received_dt >= ordered_dt:
            elapsed_days = (received_dt - ordered_dt).total_seconds() / 86400.0
            samples.append(max(1.0, elapsed_days))

    if len(samples) >= 2:
        avg_days = sum(samples) / len(samples)
        return {
            "effective_lead_time_days": max(1, int(round(avg_days))),
            "observed_lead_time_days": round(avg_days, 1),
            "lead_time_samples": len(samples),
            "lead_time_source": "observed",
        }

    return {
        "effective_lead_time_days": int(default_lead_time_days),
        "observed_lead_time_days": None,
        "lead_time_samples": len(samples),
        "lead_time_source": "configured_default",
    }


def _get_confirmed_incoming(conn: sqlite3.Connection, sku: str) -> int:
    row = conn.execute(
        """
        SELECT COALESCE(SUM(MAX(0, ordered_qty - received_qty)), 0) AS incoming
        FROM supplier_drafts
        WHERE sku = ?
          AND status = 'ordered';
        """,
        (sku,),
    ).fetchone()
    return int(row["incoming"]) if row is not None else 0


def _get_active_draft(conn: sqlite3.Connection, sku: str) -> dict[str, Any] | None:
    row = conn.execute(
        """
        SELECT draft_id, status, suggested_qty, ordered_qty, received_qty, created_at, ordered_at
        FROM supplier_drafts
        WHERE sku = ?
          AND status IN ('draft', 'draft_pending_approval', 'ordered')
        ORDER BY created_at DESC
        LIMIT 1;
        """,
        (sku,),
    ).fetchone()
    return dict(row) if row is not None else None


def compute_sku_metrics(
    conn: sqlite3.Connection,
    sku: str,
    window_days: int = 28,
    now: datetime | None = None,
) -> dict[str, Any]:
    """Compute demand rate, availability, stockout risk, lead time, and reorder policy for a SKU."""
    bounded_window = max(1, min(int(window_days), 90))
    ref_now = (now or datetime.now(timezone.utc)).astimezone(timezone.utc)
    window_start = ref_now - timedelta(days=bounded_window)

    product = conn.execute(
        """
        SELECT p.*, s.name AS supplier_name, s.contact AS supplier_contact
        FROM products p
        JOIN suppliers s ON p.supplier_id = s.supplier_id
        WHERE p.sku = ?;
        """,
        (sku,),
    ).fetchone()
    if product is None:
        raise ValueError(f"Unknown SKU: {sku}")

    on_hand = int(product["stock_qty"])
    safety_buffer_days = int(product["safety_buffer_days"])
    review_interval_days = int(product["review_interval_days"])
    pack_size_qty = max(1, int(product["pack_size_qty"]))
    lead_info = _get_effective_lead_time(conn, sku, int(product["lead_time_days"]))
    effective_lead_time = int(lead_info["effective_lead_time_days"])
    confirmed_incoming = _get_confirmed_incoming(conn, sku)
    active_draft = _get_active_draft(conn, sku)

    # Pull all stock_movements for this SKU in window so we can reconstruct availability AND sales once.
    movements = conn.execute(
        """
        SELECT movement_type, qty_delta, source_ref, created_at
        FROM stock_movements
        WHERE sku = ?
        ORDER BY created_at DESC;
        """,
        (sku,),
    ).fetchall()

    sale_events: list[tuple[datetime, int]] = []
    movement_in_window: list[tuple[datetime, int]] = []
    recorded_sale_order_ids: set[str] = set()

    for mov in movements:
        mov_dt = _parse_iso(mov["created_at"])
        if mov_dt is None or mov_dt > ref_now:
            continue
        if mov_dt >= window_start:
            movement_in_window.append((mov_dt, int(mov["qty_delta"])))
            if mov["movement_type"] == "sale":
                recorded_sale_order_ids.add(str(mov["source_ref"]))
                sale_events.append((mov_dt, abs(int(mov["qty_delta"]))))

    # Backfill demand from historical completed orders that predate stock_movements without double-counting.
    order_rows = conn.execute(
        """
        SELECT co.order_id, co.created_at, coi.quantity
        FROM customer_order_items coi
        JOIN customer_orders co ON coi.order_id = co.order_id
        WHERE coi.sku = ?
          AND co.status = 'completed';
        """,
        (sku,),
    ).fetchall()

    for order_row in order_rows:
        order_id = str(order_row["order_id"])
        if order_id in recorded_sale_order_ids:
            continue
        order_dt = _parse_iso(order_row["created_at"])
        if order_dt is None or order_dt > ref_now or order_dt < window_start:
            continue
        sale_events.append((order_dt, int(order_row["quantity"])))

    units_sold_window = sum(qty for _, qty in sale_events)

    tracked_dt = _parse_iso(product["tracked_since"])
    if tracked_dt is None:
        all_dts = [dt for dt, _ in movement_in_window] + [dt for dt, _ in sale_events]
        tracked_dt = min(all_dts) if all_dts else ref_now

    effective_start = max(window_start, tracked_dt)
    # 60s tolerance prevents sub-second clock drift from dropping a full-day fixture count by 1.
    elapsed_seconds = max(0.0, (ref_now - effective_start).total_seconds())
    tracked_days = min(bounded_window, int((elapsed_seconds + 60.0) // 86400.0))

    available_days = 0
    stockout_days = 0
    bucket_end_stock = on_hand

    for bucket_idx in range(tracked_days):
        bucket_end = ref_now - timedelta(days=bucket_idx)
        bucket_start = ref_now - timedelta(days=bucket_idx + 1)
        net_delta = sum(
            delta for dt, delta in movement_in_window if bucket_start < dt <= bucket_end
        )
        bucket_sales = sum(
            qty for dt, qty in sale_events if bucket_start < dt <= bucket_end
        )
        bucket_start_stock = max(0, bucket_end_stock - net_delta)
        if bucket_end_stock > 0 or bucket_start_stock > 0 or bucket_sales > 0:
            available_days += 1
        else:
            stockout_days += 1
        bucket_end_stock = bucket_start_stock

    # If the shelf is currently at 0 while tracked >= 1 day without stockouts recorded via movement yet, ensure warning fires.
    if on_hand == 0 and tracked_days >= 1 and stockout_days == 0:
        stockout_days = 1

    stockout_warning = stockout_days > 0

    is_sparse = (
        tracked_days < 3
        or available_days == 0
        or (tracked_days < 7 and units_sold_window == 0)
    )

    if is_sparse:
        demand_source = "configured_fallback"
        exact_rate = (units_sold_window / available_days) if available_days > 0 else 0.0
        daily_sales_rate = round(exact_rate, 2) if available_days > 0 else None
        reorder_point = int(product["reorder_threshold"])
        target_stock = max(reorder_point + pack_size_qty, reorder_point * 2)
    else:
        exact_rate = units_sold_window / available_days
        daily_sales_rate = round(exact_rate, 2)
        demand_source = "observed_sales" if units_sold_window > 0 else "observed_zero_sales"
        reorder_point = int(
            math.ceil(exact_rate * (effective_lead_time + safety_buffer_days))
        )
        target_stock = int(
            math.ceil(
                exact_rate
                * (effective_lead_time + safety_buffer_days + review_interval_days)
            )
        )

    inventory_position = on_hand + confirmed_incoming
    needs_reorder = inventory_position <= reorder_point
    if needs_reorder:
        shortfall = max(0, target_stock - inventory_position)
        if shortfall == 0:
            recommended_reorder_qty = 0
        else:
            recommended_reorder_qty = int(math.ceil(shortfall / pack_size_qty) * pack_size_qty)
    else:
        recommended_reorder_qty = 0

    if not is_sparse and units_sold_window > 0 and available_days > 0:
        days_of_stock_left: float | None = round(on_hand / (units_sold_window / available_days), 1)
    else:
        days_of_stock_left = None

    slow_moving = (
        (not is_sparse)
        and available_days >= 7
        and on_hand > 0
        and (daily_sales_rate is not None and daily_sales_rate < 0.25)
    )

    return {
        "sku": sku,
        "name": product["name"],
        "category": product["category"],
        "unit": product["unit"],
        "unit_price": float(product["unit_price"]),
        "supplier_id": product["supplier_id"],
        "supplier_name": product["supplier_name"],
        "window_days": bounded_window,
        "tracked_days": tracked_days,
        "available_days": available_days,
        "stockout_days": stockout_days,
        "stockout_warning": stockout_warning,
        "units_sold_window": units_sold_window,
        "daily_sales_rate": daily_sales_rate,
        "demand_source": demand_source,
        "lead_time_days_default": int(product["lead_time_days"]),
        "effective_lead_time_days": effective_lead_time,
        "observed_lead_time_days": lead_info["observed_lead_time_days"],
        "lead_time_samples": lead_info["lead_time_samples"],
        "lead_time_source": lead_info["lead_time_source"],
        "safety_buffer_days": safety_buffer_days,
        "review_interval_days": review_interval_days,
        "pack_size_qty": pack_size_qty,
        "on_hand": on_hand,
        "confirmed_incoming": confirmed_incoming,
        "inventory_position": inventory_position,
        "days_of_stock_left": days_of_stock_left,
        "reorder_point": reorder_point,
        "target_stock": target_stock,
        "needs_reorder": needs_reorder,
        "recommended_reorder_qty": recommended_reorder_qty,
        "slow_moving": slow_moving,
        "active_draft": active_draft,
    }


def list_all_inventory_metrics(
    conn: sqlite3.Connection,
    window_days: int = 28,
    now: datetime | None = None,
) -> dict[str, Any]:
    """Compute metrics across every SKU, returning candidates and slow-moving lists."""
    rows = conn.execute("SELECT sku FROM products ORDER BY name ASC;").fetchall()
    items = [compute_sku_metrics(conn, row["sku"], window_days=window_days, now=now) for row in rows]
    candidates = [item for item in items if item["needs_reorder"] and item["recommended_reorder_qty"] > 0]
    slow_moving = [item for item in items if item["slow_moving"]]
    return {
        "window_days": max(1, min(int(window_days), 90)),
        "count": len(items),
        "items": items,
        "candidates": candidates,
        "candidate_count": len(candidates),
        "slow_moving_items": slow_moving,
        "slow_moving_count": len(slow_moving),
    }
