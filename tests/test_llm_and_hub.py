from __future__ import annotations

import json
from pathlib import Path

import pytest

from kirana.db import seed_database
from kirana.llm import HinglishNLU
from kirana.mcp_hub import KiranaMCPHub, ToolCallRecord


@pytest.mark.asyncio
async def test_mcp_hub_discovers_all_servers_and_traces_calls(tmp_path: Path) -> None:
    db_path = tmp_path / "kirana.db"
    drafts_dir = tmp_path / "drafts"
    seed_database(db_path, reset=True)
    seen: list[ToolCallRecord] = []

    async with KiranaMCPHub(db_path=db_path, drafts_dir=drafts_dir, on_trace=seen.append) as hub:
        assert set(hub.discovered_tools.keys()) == {
            "inventory",
            "customer_history",
            "billing",
            "supplier_comms",
            "inventory_analytics",
        }
        assert "kirana://inventory/catalog" in hub.discovered_resources["inventory"]

        res = await hub.call_tool("inventory", "get_product", {"sku": "maggi_70g"})
        assert res["found"] is True
        assert res["product"]["stock_qty"] == 6

        catalog_json = await hub.read_resource("inventory", "kirana://inventory/catalog")
        catalog = json.loads(catalog_json)
        assert any(item["sku"] == "maggi_70g" for item in catalog)

    assert len(seen) == 1
    assert seen[0].server == "inventory"
    assert seen[0].tool == "get_product"
    assert seen[0].ok is True


@pytest.mark.asyncio
async def test_ollama_qwen_parses_hinglish_order_and_ambiguous_qty(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("KIRANA_NLU_PROVIDER", "ollama")
    nlu = HinglishNLU()

    parsed = await nlu.parse(
        "Bhaiya, 2 Maggi, ek doodh, aur woh wala biscuit jo pichli baar liya tha.",
        state="COLLECTING",
    )
    assert parsed.source == "ollama:qwen2.5:7b"
    assert parsed.intent == "order"
    assert len(parsed.items) == 3

    hints = " ".join(item.product_hint.lower() for item in parsed.items)
    assert "maggi" in hints
    assert "doodh" in hints or "milk" in hints
    assert any(item.quantity == 2 for item in parsed.items)
    assert any(item.quantity == 1 for item in parsed.items)
    assert any(item.is_history_ref for item in parsed.items)

    ambiguous = await nlu.parse("Maggi dena", state="COLLECTING")
    assert ambiguous.source == "ollama:qwen2.5:7b"
    assert len(ambiguous.items) == 1
    assert ambiguous.items[0].quantity is None
