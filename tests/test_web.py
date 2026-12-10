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
            assert "Kirana Store Agent" in home.text

            state = await client.get("/api/state")
            assert state.status_code == 200
            payload = state.json()
            assert set(payload["discovered_tools"].keys()) == {
                "inventory",
                "customer_history",
                "billing",
                "supplier_comms",
            }

            chat_res = await client.post("/api/chat", json={"message": "Bhaiya, woh wala biscuit jo pichli baar liya tha."})
            assert chat_res.status_code == 200
            chat_json = chat_res.json()
            assert chat_json["state"] == "AWAITING_SUBSTITUTE"
            assert "Good Day" in chat_json["reply"]

            reset_res = await client.post("/api/reset")
            assert reset_res.status_code == 200
            assert reset_res.json()["ok"] is True
