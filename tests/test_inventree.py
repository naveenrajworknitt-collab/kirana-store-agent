"""Exercise the supplier export against a mocked InvenTree REST API."""

import json
from concurrent.futures import ThreadPoolExecutor
from threading import Event

import httpx
import pytest

from kirana.db import get_connection, seed_database
from kirana.security import issue_scope_token
from kirana.servers import supplier_server

SKU = "maggi_70g"
TOKEN = "synthetic-inventree-token"


class InvenTreeAPI:
    def __init__(self):
        self.orders = []
        self.lines = []
        self.order_posts = 0
        self.line_posts = 0
        self.fail_line = False
        self.timeout_after = None
        self.hide_lines = False
        self.block_line = False
        self.line_started = Event()
        self.release_line = Event()

    def __call__(self, request):
        assert request.headers["Authorization"] == f"Token {TOKEN}"
        path = request.url.path
        body = json.loads(request.content) if request.content else {}
        if path == "/api/company/part/12/":
            return httpx.Response(200, json={"pk": 12, "supplier": 7})
        if path.startswith("/api/company/part/"):
            return httpx.Response(404)
        if path == "/api/order/po/":
            if request.method == "GET":
                return httpx.Response(200, json=self.orders)
            self.order_posts += 1
            row = {"pk": 81, "status": 10, **body}
            self.orders.append(row)
            if self.timeout_after == "order":
                raise httpx.ReadTimeout(TOKEN)
            return httpx.Response(201, json=row)
        if path == "/api/order/po-line/":
            if request.method == "GET":
                return httpx.Response(200, json={"results": [] if self.hide_lines else self.lines, "next": None})
            self.line_posts += 1
            if self.fail_line:
                return httpx.Response(400, json={"detail": TOKEN})
            if self.block_line:
                self.line_started.set()
                assert self.release_line.wait(5)
            row = {"pk": 93, **body}
            self.lines.append(row)
            if self.timeout_after == "line":
                raise httpx.ReadTimeout(TOKEN)
            return httpx.Response(201, json=row)
        raise AssertionError(path)


@pytest.fixture
def export_setup(tmp_path, monkeypatch):
    db_path = seed_database(tmp_path / "kirana.db")
    monkeypatch.setenv("KIRANA_DB_PATH", str(db_path))
    monkeypatch.setenv("KIRANA_DRAFTS_DIR", str(tmp_path / "drafts"))
    monkeypatch.setenv("KIRANA_SCOPE_SECRET", "test-scope-secret")
    draft_token = issue_scope_token("supplier:draft", "test")
    export_token = issue_scope_token("supplier:export", "test")
    draft = supplier_server.generate_restock_draft(SKU, suggested_qty_override=24, scope_token=draft_token)
    draft_id = draft["draft_id"]
    api = InvenTreeAPI()
    original = httpx.Client
    monkeypatch.setattr(httpx, "Client", lambda **kwargs: original(transport=httpx.MockTransport(api), **kwargs))
    monkeypatch.setenv("KIRANA_INVENTREE_URL", "http://inventree.test")
    monkeypatch.setenv("KIRANA_INVENTREE_TOKEN", TOKEN)
    monkeypatch.setenv(
        "KIRANA_INVENTREE_SKU_MAP",
        '{"maggi_70g":{"supplier_id":"sup_nestle","company_id":7,"supplier_part_id":12}}',
    )

    def export(token=export_token):
        return supplier_server.export_draft_to_inventree(draft_id, scope_token=token)

    return export, api, db_path


@pytest.mark.parametrize("variable,value,error", [
    ("KIRANA_INVENTREE_TOKEN", "", "INVENTREE_CONFIG"),
    ("KIRANA_INVENTREE_SKU_MAP", "{}", "INVENTREE_MAPPING"),
    ("KIRANA_INVENTREE_SKU_MAP",
     '{"maggi_70g":{"supplier_id":"sup_nestle","company_id":8,"supplier_part_id":12}}',
     "INVENTREE_MAPPING"),
    ("KIRANA_INVENTREE_SKU_MAP",
     '{"maggi_70g":{"supplier_id":"sup_nestle","company_id":7,"supplier_part_id":999}}',
     "INVENTREE_MAPPING"),
])
def test_export_reports_configuration_error(export_setup, monkeypatch, variable, value, error):
    export, api, _ = export_setup
    monkeypatch.setenv(variable, value)
    assert export(None)["error"] == "UNAUTHORIZED_SCOPE"
    result = export()
    assert result["error"] == error
    assert SKU in result["message"]
    assert api.order_posts == api.line_posts == 0


def test_export_and_replay_leave_inventory_unchanged(export_setup):
    export, api, db_path = export_setup
    result = export()
    assert result["ok"]
    assert result["inventree_order_id"] == 81
    assert result["inventree_reference"].startswith("KIRANA-DRAFT-")
    assert export()["idempotent_replay"]
    assert api.order_posts == api.line_posts == 1
    assert api.orders[0]["supplier"] == 7
    assert api.orders[0]["status"] == 10
    assert api.lines[0]["part"] == 12
    assert api.lines[0]["quantity"] == 24
    with get_connection(db_path) as conn:
        row = conn.execute("SELECT * FROM supplier_drafts").fetchone()
        assert (row["status"], row["ordered_qty"], row["received_qty"]) == ("draft_pending_approval", 0, 0)
        assert conn.execute("SELECT stock_qty FROM products WHERE sku = ?", (SKU,)).fetchone()[0] == 6
        assert conn.execute("SELECT COUNT(*) FROM stock_movements").fetchone()[0] == 0


def test_retry_resumes_partial_export(export_setup):
    export, api, _ = export_setup
    api.fail_line = True
    partial = export()
    assert not partial["ok"]
    assert partial["inventree_order_id"] == 81
    assert "line" in partial["message"]
    assert TOKEN not in str(partial)
    api.fail_line = False
    assert export()["ok"]
    assert (api.order_posts, api.line_posts, len(api.lines)) == (1, 2, 1)


@pytest.mark.parametrize("stage", ["order", "line"])
def test_retry_reconciles_after_ambiguous_commit(export_setup, stage):
    export, api, _ = export_setup
    api.timeout_after = stage
    result = export()
    assert not result["ok"]
    assert TOKEN not in str(result)
    assert export()["ok"]
    assert api.order_posts == api.line_posts == 1


def test_concurrent_retry_does_not_resubmit_in_flight_line(export_setup):
    export, api, _ = export_setup
    api.block_line = True
    with ThreadPoolExecutor() as pool:
        first = pool.submit(export)
        try:
            assert api.line_started.wait(5)
            assert not pool.submit(export).result(timeout=3)["ok"]
        finally:
            api.release_line.set()
        assert first.result(timeout=3)["ok"]
    assert export()["ok"]
    assert api.order_posts == api.line_posts == 1


def test_timeout_with_delayed_visibility_does_not_resubmit_line(export_setup):
    export, api, _ = export_setup
    api.timeout_after = "line"
    api.hide_lines = True
    assert not export()["ok"]
    assert not export()["ok"]
    assert api.line_posts == 1
    api.hide_lines = False
    assert export()["ok"]
    assert api.order_posts == api.line_posts == 1
