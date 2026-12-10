from __future__ import annotations

import json
from pathlib import Path

import httpx
import pytest

from kirana.db import get_connection
from kirana.web import create_app


@pytest.fixture(autouse=True)
def use_deterministic_parser(monkeypatch):
    monkeypatch.setenv("KIRANA_NLU_PROVIDER", "fallback")


@pytest.mark.asyncio
async def test_customer_storefront_ui_catalog_search_and_owner_auth(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("KIRANA_OWNER_TOKEN", "owner-secret-test")
    db_path = tmp_path / "kirana.db"
    drafts_dir = tmp_path / "drafts"
    app = create_app(db_path=db_path, drafts_dir=drafts_dir, legacy_demo=True)

    async with app.router.lifespan_context(app):
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
            home = await client.get("/")
            assert home.status_code == 200
            html_lower = home.text.lower()
            assert "shop groceries" in html_lower
            assert "ask for groceries" in html_lower
            assert "view bag" in html_lower
            assert "place order" in html_lower
            assert "view receipt" in html_lower
            assert "checking availability" in html_lower
            assert 'id="bagbackdrop" class="backdrop" hidden' in html_lower
            assert "prefers-reduced-motion" in html_lower
            assert "fly-clone" in html_lower
            assert "headerbagtotal" not in html_lower

            for forbidden in (
                "judge",
                "ollama",
                "qwen",
                "sqlite",
                "mcp",
                "tool activity",
                "supplier draft",
                "awaiting_",
                "paid & confirmed",
            ):
                assert forbidden not in html_lower, f"Forbidden customer UI string found: {forbidden}"

            state_res = await client.get("/api/state")
            assert state_res.status_code == 200
            state_text = state_res.text.lower()
            for forbidden_key in (
                "stock_qty",
                "reorder_threshold",
                "discovered_tools",
                "nlu_source",
                "mcp_calls",
                "supplier_drafts",
                "low_stock",
            ):
                assert forbidden_key not in state_text

            payload = state_res.json()
            assert payload["bag"]["item_count"] == 0
            assert payload["order_confirmation"] is None
            by_sku = {p["sku"]: p for p in payload["catalog"]}
            assert by_sku["maggi_70g"]["image_url"] == "/static/images/maggi_70g.jpg"
            assert by_sku["tata_salt_1kg"]["image_url"] is None
            assert by_sku["parle_g_100g"]["in_stock"] is False

            # Static product photo serves cleanly
            img_res = await client.get("/static/images/maggi_70g.jpg")
            assert img_res.status_code == 200
            assert img_res.headers["content-type"].startswith("image/")

            # Alias & category search
            doodh = (await client.get("/api/catalog?q=doodh")).json()
            assert {item["sku"] for item in doodh["items"]} == {"amul_milk_500ml", "amul_milk_1l"}
            noodles = (await client.get("/api/catalog?category=noodles")).json()
            assert [item["sku"] for item in noodles["items"]] == ["maggi_70g"]

            # Owner diagnostics requires authentication
            unauth = await client.get("/api/owner/diagnostics")
            assert unauth.status_code == 401
            auth = await client.get(
                "/api/owner/diagnostics",
                headers={"Authorization": "Bearer owner-secret-test"},
            )
            assert auth.status_code == 200
            assert "mcp_trace" in auth.json()


@pytest.mark.asyncio
async def test_unified_bag_hinglish_substitute_checkout_and_repeat_confirm(tmp_path: Path) -> None:
    db_path = tmp_path / "kirana.db"
    drafts_dir = tmp_path / "drafts"
    app = create_app(db_path=db_path, drafts_dir=drafts_dir, legacy_demo=True)

    async with app.router.lifespan_context(app):
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
            # 1. Add Maggi from Shop catalog
            add_maggi = await client.post("/api/bag/item", json={"sku": "maggi_70g", "delta": 1})
            assert add_maggi.status_code == 200
            assert add_maggi.json()["bag"]["total_amount"] == 14.0

            # 2. Open Hinglish assistant for milk + "same biscuit as last time"
            t1 = (
                await client.post(
                    "/api/chat",
                    json={"message": "ek doodh, aur woh wala biscuit jo pichli baar liya tha"},
                )
            ).json()
            clar = t1["state"]["assistant"]["clarification"]
            assert clar is not None
            assert len(clar["options"]) == 2
            milk_500 = next(o for o in clar["options"] if "500ml" in o["pack_size"])

            t2 = (await client.post("/api/chat", json={"message": milk_500["reply_value"]})).json()
            assert "sold out" in t2["reply"].lower()
            sub = t2["state"]["assistant"]["substitute"]
            assert sub is not None
            assert sub["requested_sku"] == "parle_g_100g"
            assert sub["substitute_sku"] == "good_day_100g"

            t3 = (await client.post("/api/chat", json={"message": "Haan, Good Day de do"})).json()
            bag_skus = {i["sku"]: i["quantity"] for i in t3["state"]["bag"]["items"]}
            assert bag_skus == {"maggi_70g": 1, "amul_milk_500ml": 1, "good_day_100g": 1}
            assert t3["state"]["bag"]["total_amount"] == 62.0

            # 3. Increment Maggi via catalog stepper -> unified bag updates to 2 Maggi (Rs 76)
            inc_maggi = (await client.post("/api/bag/item", json={"sku": "maggi_70g", "delta": 1})).json()
            assert inc_maggi["bag"]["total_amount"] == 76.0

            # 4. Place order atomically
            co1 = (await client.post("/api/bag/checkout", json={})).json()
            assert co1["ok"] is True
            assert co1["order"]["already_processed"] is False
            assert co1["order"]["total_amount"] == 76.0
            assert "remaining_stock" not in json.dumps(co1)

            # 5. Repeat confirmation does NOT deduct stock twice
            co2 = (await client.post("/api/bag/checkout", json={})).json()
            assert co2["ok"] is True
            assert co2["order"]["already_processed"] is True
            assert co2["order"]["order_id"] == co1["order"]["order_id"]

    with get_connection(db_path) as conn:
        stocks = {
            r["sku"]: r["stock_qty"]
            for r in conn.execute("SELECT sku, stock_qty FROM products;").fetchall()
        }
        assert stocks["maggi_70g"] == 4
        assert stocks["amul_milk_500ml"] == 11
        assert stocks["good_day_100g"] == 9
        assert stocks["parle_g_100g"] == 0


@pytest.mark.asyncio
async def test_independent_shopper_sessions(tmp_path: Path) -> None:
    db_path = tmp_path / "kirana.db"
    drafts_dir = tmp_path / "drafts"
    app = create_app(db_path=db_path, drafts_dir=drafts_dir, legacy_demo=True)

    async with app.router.lifespan_context(app):
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as shopper_a:
            async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as shopper_b:
                await shopper_a.post("/api/bag/item", json={"sku": "maggi_70g", "delta": 1})
                await shopper_a.post("/api/chat", json={"message": "ek doodh"})

                state_a = (await shopper_a.get("/api/state")).json()
                state_b = (await shopper_b.get("/api/state")).json()

                assert state_a["bag"]["item_count"] == 1
                assert len(state_a["assistant"]["messages"]) == 2
                assert state_a["assistant"]["clarification"] is not None

                assert state_b["bag"]["item_count"] == 0
                assert state_b["assistant"]["messages"] == []
                assert state_b["assistant"]["clarification"] is None


@pytest.mark.asyncio
async def test_owner_routes_require_auth_and_end_to_end_procurement(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("KIRANA_OWNER_TOKEN", "test-owner-secret-token")
    monkeypatch.delenv("KIRANA_INVENTREE_TOKEN", raising=False)
    db_path = tmp_path / "kirana.db"
    drafts_dir = tmp_path / "drafts"
    app = create_app(db_path=db_path, drafts_dir=drafts_dir, legacy_demo=True)

    async with app.router.lifespan_context(app):
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as owner_client:
            # 1) Unauthorized owner API requests rejected with 401
            assert (await owner_client.get("/api/owner/dashboard")).status_code == 401
            assert (await owner_client.get("/api/owner/diagnostics")).status_code == 401
            assert (await owner_client.post("/api/owner/drafts", json={"sku": "maggi_70g"})).status_code == 401
            assert (await owner_client.post("/api/owner/adjust", json={"sku": "maggi_70g", "qty_delta": 1})).status_code == 401
            assert (await owner_client.post("/api/owner/demo-history")).status_code == 401

            assert (await owner_client.post("/api/owner/orders/example/export")).status_code == 401

            bad_login = await owner_client.post("/api/owner/login", json={"token": "wrong-token"})
            assert bad_login.status_code == 401

            # /owner page renders sign-in HTML without leaking secret or inventory counts
            owner_html_res = await owner_client.get("/owner")
            assert owner_html_res.status_code == 200
            assert "test-owner-secret-token" not in owner_html_res.text

            # 2) Valid login unlocks owner dashboard via HttpOnly cookie
            login_res = await owner_client.post("/api/owner/login", json={"token": "test-owner-secret-token"})
            assert login_res.status_code == 200

            demo_res = await owner_client.post("/api/owner/demo-history")
            assert demo_res.status_code == 200
            demo_dash = demo_res.json()["dashboard"]
            assert demo_dash["demo_history_active"] is True

            items_by_sku = {item["sku"]: item for item in demo_dash["analytics"]["items"]}
            maggi = items_by_sku["maggi_70g"]
            assert maggi["daily_sales_rate"] == 4.0
            assert maggi["reorder_point"] == 20
            assert maggi["target_stock"] == 28
            assert maggi["recommended_reorder_qty"] == 24
            assert items_by_sku["amul_milk_500ml"]["lead_time_source"] == "observed"
            assert items_by_sku["parle_g_100g"]["stockout_warning"] is True
            assert items_by_sku["tata_salt_1kg"]["slow_moving"] is True
            assert items_by_sku["good_day_100g"]["demand_source"] == "configured_fallback"

            # 3) Draft -> Reuse Draft -> Ordered -> Received -> Idempotent Repeat Receipt
            d1 = await owner_client.post(
                "/api/owner/drafts",
                json={"sku": "maggi_70g", "target_stock": 28, "suggested_qty": 24},
            )
            assert d1.status_code == 200
            draft_id = d1.json()["draft"]["draft_id"]

            d2 = await owner_client.post(
                "/api/owner/drafts",
                json={"sku": "maggi_70g", "target_stock": 28, "suggested_qty": 24},
            )
            assert d2.status_code == 200
            assert d2.json()["draft"]["draft_id"] == draft_id
            assert d2.json()["draft"]["reused_existing"] is True

            export = await owner_client.post(f"/api/owner/orders/{draft_id}/export")
            assert export.status_code == 503
            assert export.json()["error"] == "INVENTREE_CONFIG"

            ordered = await owner_client.post(
                f"/api/owner/orders/{draft_id}/order",
                json={"ordered_qty": 24},
            )
            assert ordered.status_code == 200
            maggi_ord = {
                x["sku"]: x for x in ordered.json()["dashboard"]["analytics"]["items"]
            }["maggi_70g"]
            assert maggi_ord["confirmed_incoming"] == 24
            assert maggi_ord["inventory_position"] == 28
            assert maggi_ord["recommended_reorder_qty"] == 0

            rcpt1 = await owner_client.post(
                f"/api/owner/orders/{draft_id}/receive",
                json={"received_qty": 24, "idempotency_key": "web-rcpt-1"},
            )
            assert rcpt1.status_code == 200
            rcpt2 = await owner_client.post(
                f"/api/owner/orders/{draft_id}/receive",
                json={"received_qty": 24, "idempotency_key": "web-rcpt-1"},
            )
            assert rcpt2.status_code == 200
            assert rcpt2.json()["receipt"]["idempotent_replay"] is True
            maggi_rec = {
                x["sku"]: x for x in rcpt2.json()["dashboard"]["analytics"]["items"]
            }["maggi_70g"]
            assert maggi_rec["on_hand"] == 28
            assert maggi_rec["confirmed_incoming"] == 0

            # 4) Adjustment endpoint validates stock & updates ledger
            adj = await owner_client.post(
                "/api/owner/adjust",
                json={"sku": "maggi_70g", "qty_delta": 2, "reason": "Audit count"},
            )
            assert adj.status_code == 200
            assert adj.json()["adjustment"]["stock_after"] == 30
            bad_adj = await owner_client.post(
                "/api/owner/adjust",
                json={"sku": "maggi_70g", "qty_delta": -999, "reason": "Invalid"},
            )
            assert bad_adj.status_code == 400

        # 5) Shopper checkout updates owner movements and customer APIs remain clean
        async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as shopper:
            await shopper.post("/api/bag/item", json={"sku": "maggi_70g", "delta": 2})
            chk1 = await shopper.post("/api/bag/checkout", json={"idempotency_key": "web-sale-1"})
            chk2 = await shopper.post("/api/bag/checkout", json={"idempotency_key": "web-sale-1"})
            assert chk1.status_code == 200 and chk2.status_code == 200
            assert chk1.json()["order"]["order_id"] == chk2.json()["order"]["order_id"]
            state_json = (await shopper.get("/api/state")).json()
            assert "supplier_drafts" not in state_json
            assert "stock_qty" not in str(state_json)

        async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as owner_hdr:
            dash_res = await owner_hdr.get(
                "/api/owner/dashboard",
                headers={"Authorization": "Bearer test-owner-secret-token"},
            )
            assert dash_res.status_code == 200
            dash_data = dash_res.json()
            maggi_final = {
                x["sku"]: x for x in dash_data["analytics"]["items"]
            }["maggi_70g"]
            assert maggi_final["on_hand"] == 28
            sale_movs = [
                m
                for m in dash_data["stock_movements"]
                if m["sku"] == "maggi_70g" and m["movement_type"] == "sale" and m["qty_delta"] == -2
            ]
            assert len(sale_movs) == 1
