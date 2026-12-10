from __future__ import annotations

import json
import sys
from contextlib import asynccontextmanager
from pathlib import Path

import pytest
from mcp import ClientSession, StdioServerParameters, stdio_client

from kirana.db import get_connection, seed_database
from kirana.security import issue_scope_token


@asynccontextmanager
async def open_server(module_name: str, db_path: Path, drafts_dir: Path, secret: str):
    params = StdioServerParameters(
        command=sys.executable,
        args=["-m", module_name],
        env={
            "KIRANA_DB_PATH": str(db_path),
            "KIRANA_DRAFTS_DIR": str(drafts_dir),
            "KIRANA_SCOPE_SECRET": secret,
        },
    )
    async with stdio_client(params) as (read, write):
        async with ClientSession(read, write) as session:
            await session.initialize()
            yield session


def _extract_payload(result) -> dict:
    if result.structured_content is not None:
        return result.structured_content
    text = "".join(getattr(block, "text", "") for block in result.content)
    return json.loads(text)


@pytest.mark.asyncio
async def test_all_four_mcp_servers_end_to_end(tmp_path: Path) -> None:
    db_path = tmp_path / "kirana.db"
    drafts_dir = tmp_path / "drafts"
    secret = "mcp-test-secret"
    seed_database(db_path, reset=True)

    # 1. Inventory MCP server: discover tools, search, substitute
    async with open_server("kirana.servers.inventory_server", db_path, drafts_dir, secret) as inv:
        tools = {t.name for t in (await inv.list_tools()).tools}
        assert {"search_products", "get_product", "suggest_substitutes", "check_low_stock"} <= tools

        doodh = _extract_payload(await inv.call_tool("search_products", {"query": "doodh"}))
        assert len(doodh["matches"]) == 2

        subs = _extract_payload(await inv.call_tool("suggest_substitutes", {"sku": "parle_g_100g"}))
        assert any(s["sku"] == "good_day_100g" for s in subs["substitutes"])

    # 2. Customer History MCP server: read-only lookup for "same biscuit as last time"
    async with open_server("kirana.servers.customer_server", db_path, drafts_dir, secret) as cust:
        tools = {t.name for t in (await cust.list_tools()).tools}
        assert {"get_customer_profile", "get_last_ordered_by_category"} <= tools

        last_biscuit = _extract_payload(
            await cust.call_tool(
                "get_last_ordered_by_category",
                {"customer_id": "cust_ravi", "category_or_hint": "biscuit"},
            )
        )
        assert last_biscuit["found"] is True
        assert last_biscuit["sku"] == "parle_g_100g"
        assert last_biscuit["current_stock"] == 0

    # 3. Billing MCP server: stored-price quote, security gate, atomic checkout, idempotency
    async with open_server("kirana.servers.billing_server", db_path, drafts_dir, secret) as bill:
        quote_items = [
            {"sku": "maggi_70g", "quantity": 2, "unit_price": 0.01},  # price tamper attempt ignored
            {"sku": "amul_milk_500ml", "quantity": 1},
            {"sku": "good_day_100g", "quantity": 1},
        ]
        quote = _extract_payload(await bill.call_tool("create_quote", {"items": quote_items}))
        assert quote["ok"] is True
        assert quote["total_amount"] == 76.0  # 2*14 + 28 + 20

        # Unconfirmed checkout blocked
        unconfirmed = _extract_payload(
            await bill.call_tool(
                "checkout_order",
                {
                    "customer_id": "cust_ravi",
                    "items": [{"sku": "maggi_70g", "quantity": 2}],
                    "idempotency_key": "idem-1",
                    "confirmed": False,
                    "scope_token": issue_scope_token("billing:checkout", secret=secret),
                },
            )
        )
        assert unconfirmed["ok"] is False
        assert unconfirmed["error"] == "CONFIRMATION_REQUIRED"

        # Invalid scope token blocked
        bad_scope = _extract_payload(
            await bill.call_tool(
                "checkout_order",
                {
                    "customer_id": "cust_ravi",
                    "items": [{"sku": "maggi_70g", "quantity": 2}],
                    "idempotency_key": "idem-1",
                    "confirmed": True,
                    "scope_token": issue_scope_token("supplier:draft", secret=secret),
                },
            )
        )
        assert bad_scope["ok"] is False
        assert bad_scope["error"] == "UNAUTHORIZED_SCOPE"

        # Valid checkout succeeds atomically
        checkout_token = issue_scope_token("billing:checkout", secret=secret)
        order = _extract_payload(
            await bill.call_tool(
                "checkout_order",
                {
                    "customer_id": "cust_ravi",
                    "items": [
                        {"sku": "maggi_70g", "quantity": 2},
                        {"sku": "amul_milk_500ml", "quantity": 1},
                        {"sku": "good_day_100g", "quantity": 1},
                    ],
                    "idempotency_key": "idem-demo-1",
                    "confirmed": True,
                    "scope_token": checkout_token,
                },
            )
        )
        assert order["ok"] is True
        assert order["already_processed"] is False
        assert order["total_amount"] == 76.0
        assert any(item["sku"] == "maggi_70g" for item in order["low_stock_items"])

        # Repeated confirmation with same idempotency_key does NOT deduct stock again
        replay = _extract_payload(
            await bill.call_tool(
                "checkout_order",
                {
                    "customer_id": "cust_ravi",
                    "items": [
                        {"sku": "maggi_70g", "quantity": 2},
                        {"sku": "amul_milk_500ml", "quantity": 1},
                        {"sku": "good_day_100g", "quantity": 1},
                    ],
                    "idempotency_key": "idem-demo-1",
                    "confirmed": True,
                    "scope_token": checkout_token,
                },
            )
        )
        assert replay["ok"] is True
        assert replay["already_processed"] is True
        assert replay["order_id"] == order["order_id"]

    # 4. Supplier MCP server: restock draft persisted in DB & disk
    async with open_server("kirana.servers.supplier_server", db_path, drafts_dir, secret) as sup:
        draft_token = issue_scope_token("supplier:draft", secret=secret)
        draft = _extract_payload(
            await sup.call_tool(
                "generate_restock_draft",
                {"sku": "maggi_70g", "scope_token": draft_token},
            )
        )
        assert draft["ok"] is True
        assert draft["current_stock"] == 4
        assert Path(draft["file_path"]).exists()

    with get_connection(db_path) as conn:
        maggi_row = conn.execute("SELECT stock_qty FROM products WHERE sku = 'maggi_70g'").fetchone()
        milk_row = conn.execute("SELECT stock_qty FROM products WHERE sku = 'amul_milk_500ml'").fetchone()
        good_day_row = conn.execute("SELECT stock_qty FROM products WHERE sku = 'good_day_100g'").fetchone()
        assert maggi_row["stock_qty"] == 4
        assert milk_row["stock_qty"] == 11
        assert good_day_row["stock_qty"] == 9


@pytest.mark.asyncio
async def test_checkout_rechecks_stock_atomically_and_rolls_back(tmp_path: Path) -> None:
    db_path = tmp_path / "kirana.db"
    drafts_dir = tmp_path / "drafts"
    secret = "mcp-test-secret"
    seed_database(db_path, reset=True)

    # Reduce amul_milk_500ml to 0 after quoting conceptually, then checkout 2 maggi + 1 milk
    with get_connection(db_path) as conn:
        conn.execute("UPDATE products SET stock_qty = 0 WHERE sku = 'amul_milk_500ml';")

    async with open_server("kirana.servers.billing_server", db_path, drafts_dir, secret) as bill:
        res = _extract_payload(
            await bill.call_tool(
                "checkout_order",
                {
                    "customer_id": "cust_ravi",
                    "items": [
                        {"sku": "maggi_70g", "quantity": 2},
                        {"sku": "amul_milk_500ml", "quantity": 1},
                    ],
                    "idempotency_key": "idem-stale-1",
                    "confirmed": True,
                    "scope_token": issue_scope_token("billing:checkout", secret=secret),
                },
            )
        )
        assert res["ok"] is False
        assert res["error"] == "INSUFFICIENT_STOCK"

    # Maggi must NOT be partially deducted!
    with get_connection(db_path) as conn:
        maggi_row = conn.execute("SELECT stock_qty FROM products WHERE sku = 'maggi_70g'").fetchone()
        assert maggi_row["stock_qty"] == 6

