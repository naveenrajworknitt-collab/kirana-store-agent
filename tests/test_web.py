from __future__ import annotations

from pathlib import Path

import httpx
import pytest

from kirana.web import create_app


@pytest.mark.asyncio
async def test_web_ui_smoke_and_reset(tmp_path: Path) -> None:
    db_path = tmp_path / "kirana.db"
    drafts_dir = tmp_path / "drafts"
    app = create_app(db_path=db_path, drafts_dir=drafts_dir)

    async with app.router.lifespan_context(app):
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
            home = await client.get("/")
            assert home.status_code == 200
            assert "Kirana Store" in home.text
            assert "Tool activity" in home.text
            assert "ORDER CONFIRMED" in home.text
            assert "PAID & CONFIRMED" not in home.text

            state = await client.get("/api/state")
            assert state.status_code == 200
            payload = state.json()
            assert set(payload["discovered_tools"].keys()) == {
                "inventory",
                "customer_history",
                "billing",
                "supplier_comms",
            }
            assert payload["quote"] is None
            assert payload["last_order"] is None
            assert payload["drafts"] == []
            assert any(p["sku"] == "parle_g_100g" and p["sold_out"] is True for p in payload["customer"]["past_purchases"])

            chat_res = await client.post("/api/chat", json={"message": "Bhaiya, woh wala biscuit jo pichli baar liya tha."})
            assert chat_res.status_code == 200
            chat_json = chat_res.json()
            assert chat_json["state"] == "AWAITING_SUBSTITUTE"
            assert "Good Day" in chat_json["reply"]
            assert chat_json["substitute"]["requested_sku"] == "parle_g_100g"
            assert chat_json["substitute"]["substitute_sku"] == "good_day_100g"

            reset_res = await client.post("/api/reset")
            assert reset_res.status_code == 200
            assert reset_res.json()["ok"] is True


@pytest.mark.asyncio
async def test_web_ui_clarification_quote_checkout_and_repeat_confirm(tmp_path: Path) -> None:
    db_path = tmp_path / "kirana.db"
    drafts_dir = tmp_path / "drafts"
    app = create_app(db_path=db_path, drafts_dir=drafts_dir)

    async with app.router.lifespan_context(app):
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
            # 1. Ambiguous biscuit query -> clarification options expose name, size, price
            biscuit_turn = await client.post("/api/chat", json={"message": "ek biscuit dena"})
            assert biscuit_turn.status_code == 200
            biscuit_data = biscuit_turn.json()
            assert biscuit_data["state"] == "AWAITING_CLARIFICATION"
            opts = biscuit_data["clarification"]["options"]
            assert len(opts) == 2
            assert all("name" in o and "size" in o and "unit_price" in o for o in opts)

            # Reset before full Hinglish demo flow
            await client.post("/api/reset")

            # 2. Full Hinglish demo flow
            t1 = (await client.post("/api/chat", json={"message": "Bhaiya, 2 Maggi, ek doodh, aur woh wala biscuit jo pichli baar liya tha."})).json()
            assert t1["state"] == "AWAITING_CLARIFICATION"
            milk_500 = next(o for o in t1["clarification"]["options"] if "500ml" in o["name"])

            t2 = (await client.post("/api/chat", json={"message": milk_500["reply_value"]})).json()
            assert t2["state"] == "AWAITING_SUBSTITUTE"
            assert t2["substitute"]["substitute_sku"] == "good_day_100g"

            t3 = (await client.post("/api/chat", json={"message": "Haan, Good Day de do"})).json()
            assert t3["state"] == "AWAITING_CONFIRMATION"
            assert t3["quote"]["total_amount"] == 76.0
            assert t3["last_order"] is None

            t4 = (await client.post("/api/chat", json={"message": "Haan confirm kar do"})).json()
            assert t4["state"] == "COMPLETED"
            assert t4["order"]["already_processed"] is False
            assert t4["order"]["total_amount"] == 76.0
            assert len(t4["supplier_drafts"]) == 1

            # 3. Repeat confirmation does NOT deduct stock twice
            t5 = (await client.post("/api/chat", json={"message": "Haan confirm kar do"})).json()
            assert t5["order"]["already_processed"] is True

            state = (await client.get("/api/state")).json()
            stock_by_sku = {p["sku"]: p["stock_qty"] for p in state["inventory"]}
            assert stock_by_sku["maggi_70g"] == 4
            assert stock_by_sku["amul_milk_500ml"] == 11
            assert stock_by_sku["good_day_100g"] == 9
            assert stock_by_sku["parle_g_100g"] == 0
            assert len(state["drafts"]) == 1
