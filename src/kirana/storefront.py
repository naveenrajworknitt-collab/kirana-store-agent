"""Customer-safe storefront state, session isolation, and unified bag orchestration."""

from __future__ import annotations

import asyncio
import hmac
import json
import os
import re
import secrets
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from kirana.agent import AgentTurnResult, KiranaAgent
from kirana.db import get_connection
from kirana.mcp_hub import CustomerMCPHub, KiranaMCPHub
from kirana.product_photos import product_photo_url

_SIZE_RE = re.compile(r"\b(\d+(?:\.\d+)?\s*(?:ml|l|g|kg))\b", re.IGNORECASE)

_IMAGES_DIR = Path(__file__).resolve().parent / "static" / "images"

_PRODUCT_META: dict[str, dict[str, str]] = {
    "maggi_70g": {"brand": "Maggi", "pack_size": "70g"},
    "amul_milk_500ml": {"brand": "Amul", "pack_size": "500ml"},
    "amul_milk_1l": {"brand": "Amul", "pack_size": "1L"},
    "parle_g_100g": {"brand": "Parle", "pack_size": "100g"},
    "good_day_100g": {"brand": "Britannia", "pack_size": "100g"},
    "tata_salt_1kg": {"brand": "Tata", "pack_size": "1kg"},
    "amul_butter_100g": {"brand": "Amul", "pack_size": "100g"},
}

_CATEGORY_LABELS: dict[str, str] = {
    "noodles": "Noodles",
    "dairy": "Dairy",
    "biscuits": "Biscuits",
    "staples": "Staples",
}


def extract_pack_size(sku: str, name: str, unit: str) -> str:
    """Return a customer-friendly pack size label for a SKU."""
    meta = _PRODUCT_META.get(sku)
    if meta and meta.get("pack_size"):
        return meta["pack_size"]
    match = _SIZE_RE.search(name)
    return match.group(1) if match else unit


def get_brand(sku: str, name: str) -> str:
    """Return brand name for display and search."""
    meta = _PRODUCT_META.get(sku)
    if meta and meta.get("brand"):
        return meta["brand"]
    return name.split()[0] if name else "Kirana"


def get_product_image_url(sku: str, photo_filename: str | None = None) -> str | None:
    """Prefer an uploaded photo and fall back to a packaged photo."""
    uploaded = product_photo_url(photo_filename)
    if uploaded:
        return uploaded
    for ext in (".jpg", ".jpeg", ".png", ".webp"):
        if (_IMAGES_DIR / f"{sku}{ext}").is_file():
            return f"/static/images/{sku}{ext}"
    return None


def get_owner_token() -> str:
    """Return owner diagnostics token from env or generate an ephemeral one."""
    env_tok = os.environ.get("KIRANA_OWNER_TOKEN", "").strip()
    if env_tok:
        return env_tok
    return _EPHEMERAL_OWNER_TOKEN


_EPHEMERAL_OWNER_TOKEN = secrets.token_urlsafe(24)


def verify_owner_auth(auth_header: str | None, cookie_token: str | None = None) -> bool:
    """Verify Bearer authorization or owner session cookie for owner endpoints."""
    expected = get_owner_token()
    if auth_header and auth_header.startswith("Bearer "):
        provided = auth_header[7:].strip()
        if provided and hmac.compare_digest(provided.encode(), expected.encode()):
            return True
    if cookie_token:
        provided_cookie = cookie_token.strip()
        if provided_cookie and hmac.compare_digest(provided_cookie.encode(), expected.encode()):
            return True
    return False


@dataclass
class ShopperSession:
    """Isolated per-shopper bag, Hinglish conversation, and checkout state."""

    session_id: str
    agent: KiranaAgent
    messages: list[dict[str, Any]] = field(default_factory=list)
    bag_quote: dict[str, Any] | None = None
    pending_checkout_key: str | None = None
    last_checkout_key: str | None = None
    last_order: dict[str, Any] | None = None
    lock: asyncio.Lock = field(default_factory=asyncio.Lock)


def load_customer_catalog(
    db_path: Path,
    query: str = "",
    category: str = "",
) -> dict[str, Any]:
    """Load customer-safe catalog items without exposing exact stock counts."""
    with get_connection(db_path) as conn:
        rows = conn.execute(
            """
            SELECT sku, name, aliases_json, category, unit, unit_price, stock_qty, pack_size_label, photo_filename
            FROM products ORDER BY name;
            """
        ).fetchall()

    items: list[dict[str, Any]] = []
    categories_seen: dict[str, str] = {}
    q_norm = query.strip().lower()
    cat_norm = category.strip().lower()

    for r in rows:
        sku = r["sku"]
        name = r["name"]
        cat_raw = r["category"]
        cat_label = _CATEGORY_LABELS.get(cat_raw, cat_raw.title())
        categories_seen[cat_raw] = cat_label
        brand = get_brand(sku, name)
        pack_size = r["pack_size_label"] or extract_pack_size(sku, name, r["unit"])
        aliases = json.loads(r["aliases_json"])
        search_terms = " ".join([sku, name, brand, pack_size, cat_label, *aliases]).lower()

        if cat_norm and cat_norm != "all" and cat_raw.lower() != cat_norm:
            continue
        if q_norm and not all(tok in search_terms for tok in q_norm.split()):
            continue

        items.append(
            {
                "sku": sku,
                "name": name,
                "brand": brand,
                "pack_size": pack_size,
                "unit": r["unit"],
                "category": cat_raw,
                "category_label": cat_label,
                "price": float(r["unit_price"]),
                "in_stock": int(r["stock_qty"]) > 0,
                "image_url": get_product_image_url(sku, r["photo_filename"]),
                "aliases": aliases,
            }
        )

    categories = [{"id": "all", "label": "All"}] + [
        {"id": k, "label": v} for k, v in sorted(categories_seen.items(), key=lambda kv: kv[1])
    ]
    return {"items": items, "categories": categories}


def serialize_bag(agent: KiranaAgent, quote: dict[str, Any] | None = None) -> dict[str, Any]:
    """Serialize the shopper's unified bag using server-computed line totals."""
    quote_lines = {
        line["sku"]: line for line in (quote.get("lines", []) if quote and quote.get("ok") else [])
    }
    items: list[dict[str, Any]] = []
    computed_total = 0.0
    total_qty = 0

    for sku, entry in agent.cart.items():
        qty = int(entry["quantity"])
        q_line = quote_lines.get(sku)
        unit_price = float(q_line["unit_price"]) if q_line else float(entry["unit_price"])
        line_total = float(q_line["line_total"]) if q_line else round(unit_price * qty, 2)
        computed_total = round(computed_total + line_total, 2)
        total_qty += qty
        items.append(
            {
                "sku": sku,
                "name": entry["name"],
                "brand": get_brand(sku, entry["name"]),
                "pack_size": entry.get("pack_size_label") or extract_pack_size(sku, entry["name"], entry["unit"]),
                "unit": entry["unit"],
                "unit_price": unit_price,
                "quantity": qty,
                "line_total": line_total,
                "image_url": get_product_image_url(sku, entry.get("photo_filename")),
            }
        )

    server_total = float(quote["total_amount"]) if quote and quote.get("ok") else computed_total
    return {
        "items": items,
        "item_count": total_qty,
        "total_amount": server_total,
        "currency": "INR",
    }


def serialize_clarification_cards(agent: KiranaAgent) -> dict[str, Any] | None:
    """Return customer-safe clarification product cards (no exact stock counts)."""
    pending = agent.pending_clarification
    if pending is None or agent.state != "AWAITING_CLARIFICATION":
        return None
    options: list[dict[str, Any]] = []
    for cand in pending.candidates:
        sku = cand["sku"]
        name = cand["name"]
        options.append(
            {
                "sku": sku,
                "name": name,
                "brand": get_brand(sku, name),
                "pack_size": cand.get("pack_size_label") or extract_pack_size(sku, name, cand["unit"]),
                "unit": cand["unit"],
                "price": float(cand["unit_price"]),
                "in_stock": int(cand["stock_qty"]) > 0,
                "image_url": get_product_image_url(sku, cand.get("photo_filename")),
                "reply_value": name,
            }
        )
    return {
        "kind": pending.clarify_kind,
        "product_hint": pending.product_hint,
        "options": options,
    }


def serialize_substitute_card(agent: KiranaAgent) -> dict[str, Any] | None:
    """Return customer-safe sold-out explanation and substitute product card."""
    sub = agent.pending_substitute
    if sub is None or agent.state != "AWAITING_SUBSTITUTE":
        return None
    req_sku = sub["requested_sku"]
    req_name = sub["requested_name"]
    sub_sku = sub["substitute_sku"]
    sub_name = sub["substitute_name"]
    alternatives = [
        {
            "sku": alt["sku"],
            "name": alt["name"],
            "brand": get_brand(alt["sku"], alt["name"]),
            "pack_size": extract_pack_size(alt["sku"], alt["name"], alt["unit"]),
            "unit": alt["unit"],
            "price": float(alt["unit_price"]),
            "in_stock": int(alt["stock_qty"]) > 0,
            "image_url": get_product_image_url(alt["sku"]),
        }
        for alt in sub.get("alternatives", [])
    ]
    return {
        "requested_sku": req_sku,
        "requested_name": req_name,
        "requested_image_url": get_product_image_url(req_sku),
        "substitute_sku": sub_sku,
        "substitute_name": sub_name,
        "substitute_brand": get_brand(sub_sku, sub_name),
        "substitute_pack_size": extract_pack_size(sub_sku, sub_name, sub["substitute_unit"]),
        "substitute_unit": sub["substitute_unit"],
        "substitute_price": float(sub["substitute_price"]),
        "substitute_image_url": get_product_image_url(sub_sku),
        "quantity": int(sub["quantity"]),
        "alternatives": alternatives,
    }


def sanitize_order_confirmation(order: dict[str, Any] | None) -> dict[str, Any] | None:
    """Strip internal stock/low-stock fields from an order before returning to shopper."""
    if not order or not order.get("ok"):
        return None
    items = [
        {
            "sku": item["sku"],
            "name": item["product_name"],
            "pack_size": extract_pack_size(item["sku"], item["product_name"], "unit"),
            "quantity": int(item["quantity"]),
            "unit_price": float(item["unit_price"]),
            "line_total": float(item["line_total"]),
        }
        for item in order.get("items", [])
    ]
    return {
        "order_id": order["order_id"],
        "currency": "INR",
        "total_amount": float(order["total_amount"]),
        "already_processed": bool(order.get("already_processed", False)),
        "items": items,
    }


def format_customer_reply(agent: KiranaAgent, result: AgentTurnResult) -> str:
    """Produce a natural, customer-safe assistant reply free of internal diagnostics."""
    if result.blocked_injection:
        return "I can only help with grocery items and store-listed prices. Please let me know what you'd like to add to your bag."

    if result.state == "AWAITING_SUBSTITUTE" and agent.pending_substitute:
        sub = agent.pending_substitute
        pack = extract_pack_size(sub["substitute_sku"], sub["substitute_name"], sub["substitute_unit"])
        return (
            f"{sub['requested_name']} is currently sold out. "
            f"Would you like me to add {sub['substitute_name']} ({pack}, \u20b9{sub['substitute_price']:.2f}) instead?"
        )

    if result.state == "AWAITING_CLARIFICATION" and agent.pending_clarification:
        pending = agent.pending_clarification
        if pending.clarify_kind == "quantity":
            return f"How many packs of {pending.product_hint.title()} would you like?"
        if pending.candidates:
            return f"Which {pending.product_hint} would you like? Tap one of the options below."

    if result.order and result.order.get("ok"):
        order = result.order
        if order.get("already_processed"):
            return (
                f"Order #{order['order_id']} is already confirmed. "
                "Your bag items were not ordered twice — tap View receipt to check your order."
            )
        return (
            f"Order confirmed! Order #{order['order_id']} for \u20b9{float(order['total_amount']):.2f}. "
            "Tap View receipt whenever you'd like to see your itemized bill."
        )

    if result.state == "AWAITING_CONFIRMATION" and result.quote and result.quote.get("ok"):
        total = float(result.quote["total_amount"])
        return (
            f"Added to your bag! Your bag total is \u20b9{total:.2f}. "
            "You can tap Place order in your bag or reply 'confirm' here."
        )

    # Strip any accidental stock count mentions from fallback replies
    cleaned = re.sub(r"\([^)]*stock[^)]*\)", "", result.reply, flags=re.IGNORECASE)
    cleaned = re.sub(r"\bRs\s+", "\u20b9", cleaned)
    return cleaned.strip()


def assistant_status_label(agent: KiranaAgent) -> str:
    """Map internal agent states to clean customer-facing statuses."""
    mapping = {
        "COLLECTING": "ready",
        "AWAITING_CLARIFICATION": "needs_choice",
        "AWAITING_SUBSTITUTE": "needs_substitute_choice",
        "AWAITING_CONFIRMATION": "bag_ready",
        "COMPLETED": "confirmed",
    }
    return mapping.get(agent.state, "ready")


async def refresh_bag_quote(hub: KiranaMCPHub, session: ShopperSession) -> dict[str, Any] | None:
    """Compute authoritative server-side bag quote via the billing MCP server."""
    if not session.agent.cart:
        session.bag_quote = None
        return None
    quote_items = [
        {"sku": item["sku"], "quantity": int(item["quantity"])}
        for item in session.agent.cart.values()
    ]
    quote = await hub.call_tool("billing", "create_quote", {"items": quote_items})
    session.bag_quote = quote if quote.get("ok") else None
    return quote


async def update_bag_item(
    hub: KiranaMCPHub,
    session: ShopperSession,
    sku: str,
    quantity: int | None = None,
    delta: int | None = None,
) -> tuple[bool, int, str | None]:
    """Update a single SKU in the shopper's unified bag via inventory + billing MCP servers."""
    prod_res = await hub.call_tool("inventory", "get_product", {"sku": sku})
    if not prod_res.get("found"):
        return False, 404, "Product not found."
    product = prod_res["product"]

    current_qty = int(session.agent.cart.get(sku, {}).get("quantity", 0))
    target_qty = int(quantity) if quantity is not None else current_qty + int(delta or 0)

    if target_qty <= 0:
        session.agent.cart.pop(sku, None)
    else:
        if int(product["stock_qty"]) <= 0:
            return False, 409, f"{product['name']} is currently sold out."
        if target_qty > int(product["stock_qty"]):
            return False, 409, f"Sorry, {product['name']} is not available in that quantity right now."
        session.agent.cart[sku] = {
            "sku": sku,
            "name": product["name"],
            "unit": product["unit"],
            "unit_price": float(product["unit_price"]),
            "quantity": target_qty,
            "pack_size_label": product.get("pack_size_label"),
            "photo_filename": product.get("photo_filename"),
        }

    # Any bag modification starts a fresh checkout cycle
    session.pending_checkout_key = None
    session.last_checkout_key = None
    session.last_order = None
    session.agent.last_order = None
    session.agent.last_idempotency_key = None
    session.agent.pending_quote = None
    session.agent.pending_idempotency_key = None
    if session.agent.state in ("AWAITING_CONFIRMATION", "COMPLETED"):
        session.agent.state = "COLLECTING"

    await refresh_bag_quote(hub, session)
    return True, 200, None


async def execute_bag_checkout(
    hub: KiranaMCPHub,
    session: ShopperSession,
    requested_key: str | None = None,
) -> tuple[bool, int, str | None, dict[str, Any] | None]:
    """Place order atomically via billing MCP server with idempotent repeat protection."""
    agent = session.agent

    # Repeat confirmation right after a successful checkout replays the same idempotency key
    if not agent.cart and session.last_checkout_key and session.last_order:
        idem_key = requested_key or session.last_checkout_key
        if idem_key == session.last_checkout_key:
            if isinstance(agent.hub, CustomerMCPHub):
                return True, 200, None, {**session.last_order, "already_processed": True}
            replay = await hub.call_tool(
                "billing",
                "checkout_order",
                {
                    "customer_id": agent.customer_id,
                    "items": [
                        {"sku": item["sku"], "quantity": item["quantity"]}
                        for item in session.last_order["items"]
                    ],
                    "idempotency_key": session.last_checkout_key,
                    "confirmed": True,
                    "scope_token": hub.issue_token("billing:checkout"),
                },
            )
            sanitized = sanitize_order_confirmation(replay)
            session.last_order = sanitized
            return True, 200, None, sanitized

    if not agent.cart:
        return False, 400, "Your bag is empty. Add groceries before placing an order.", None

    if session.pending_checkout_key is None:
        session.pending_checkout_key = (
            requested_key
            or agent.pending_idempotency_key
            or f"bag-{secrets.token_hex(6)}"
        )

    checkout_items = [
        {"sku": item["sku"], "quantity": int(item["quantity"])}
        for item in agent.cart.values()
    ]
    if isinstance(agent.hub, CustomerMCPHub):
        order = await agent.hub.checkout(
            checkout_items, session.pending_checkout_key, cart_revision=agent.checkout_cart_revision,
        )
    else:
        order = await hub.call_tool(
            "billing",
            "checkout_order",
            {
                "customer_id": agent.customer_id,
                "items": checkout_items,
                "idempotency_key": session.pending_checkout_key,
                "confirmed": True,
                "scope_token": hub.issue_token("billing:checkout"),
            },
        )

    if not order.get("ok"):
        err = order.get("error", "CHECKOUT_FAILED")
        if err == "TOOL_FAILED":
            return False, 503, "Could not confirm the order. Please try again.", None
        if err == "CART_CHANGED":
            return False, 409, "Your bag changed. Refresh it before trying again.", None
        if err == "INSUFFICIENT_STOCK":
            prod_name = order.get("product_name", "an item in your bag")
            return (
                False,
                409,
                f"Sorry, {prod_name} is no longer available in that quantity. Please update your bag.",
                None,
            )
        return False, 400, "Unable to place your order right now. Please try again.", None

    if not order.get("already_processed"):
        await run_reorder_automation(hub, order)

    sanitized = sanitize_order_confirmation(order)
    session.last_checkout_key = session.pending_checkout_key
    session.pending_checkout_key = None
    session.last_order = sanitized
    session.bag_quote = None

    agent.last_order = order
    agent.last_idempotency_key = session.last_checkout_key
    agent._clear_session_order()
    agent.state = "COMPLETED"

    return True, 200, None, sanitized


async def run_reorder_automation(hub: KiranaMCPHub, order: dict[str, Any]) -> None:
    """Run the store's internal draft workflow after an authenticated purchase commits."""
    low_stock_items = list(order.get("low_stock_items", []))
    drafted_skus: set[str] = set()
    if low_stock_items:
        await hub.call_tool("inventory", "check_low_stock", {})
    for line in order.get("items", []):
        sku = str(line["sku"])
        rec = await hub.call_tool(
            "inventory_analytics",
            "get_reorder_recommendation",
            {"sku": sku, "window_days": 28},
        )
        if rec.get("ok") and rec.get("needs_reorder") and int(rec.get("recommended_reorder_qty", 0)) > 0:
            await hub.call_tool(
                "supplier_comms",
                "generate_restock_draft",
                {
                    "sku": sku,
                    "target_stock": int(rec["target_stock"]),
                    "suggested_qty_override": int(rec["recommended_reorder_qty"]),
                    "scope_token": hub.issue_token("supplier:draft"),
                },
            )
            drafted_skus.add(sku)
    for low_item in low_stock_items:
        sku = str(low_item["sku"])
        if sku not in drafted_skus:
            await hub.call_tool(
                "supplier_comms",
                "generate_restock_draft",
                {
                    "sku": sku,
                    "scope_token": hub.issue_token("supplier:draft"),
                },
            )
