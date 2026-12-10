from __future__ import annotations

import asyncio
from contextlib import closing

import httpx
import pytest

from kirana import accounts
from kirana.cloud_config import PersistenceConflict
from kirana.db import get_connection, seed_database
from kirana.mcp_hub import KiranaMCPHub, customer_checkout_key
from kirana.portal_state import load_shopper, save_shopper
from kirana.web import create_app

_HEADERS = {"Origin": "http://testserver"}
_PASSWORD = "test passphrase for local fixture"
_SKU = "maggi_70g"


@pytest.fixture
def portal(tmp_path, monkeypatch):
    monkeypatch.setenv("KIRANA_NLU_PROVIDER", "fallback")
    monkeypatch.delenv("KIRANA_LEGACY_DEMO", raising=False)
    monkeypatch.setenv("KIRANA_OWNER_TOKEN", "legacy-local-example")
    app = create_app(db_path=tmp_path / "kirana.db", drafts_dir=tmp_path / "drafts")
    return app, tmp_path / "kirana.db"


def client(app):
    return httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://testserver", headers=_HEADERS)


async def register(browser, email):
    reply = await browser.post("/api/auth/register", json={"email": email, "password": _PASSWORD, "role": "owner"})
    assert reply.status_code == 201
    assert reply.json()["user"]["role"] == "customer"


async def test_customer_access_requires_auth_and_csrf(portal):
    app, db = portal
    async with app.router.lifespan_context(app), client(app) as browser, client(app) as other:
        accounts.ensure_owner(db, "owner@example.test", _PASSWORD)
        assert (await browser.get("/api/catalog")).status_code == 200
        assert (await browser.get("/api/state")).status_code == 401
        assert (await browser.post("/api/auth/register", headers={"Origin": "https://foreign.test"},
                                   json={"email": "a@example.test", "password": _PASSWORD})).status_code == 403
        await register(browser, "a@example.test")
        assert (await browser.get("/api/owner/dashboard")).status_code == 401
        assert (await browser.get("/api/owner/dashboard", headers={"Authorization": "Bearer legacy-local-example"})).status_code == 401
        assert (await browser.post("/api/owner/login", json={"email": "a@example.test", "password": _PASSWORD})).status_code == 401
        assert (await browser.get("/api/customer/orders/ORD-SEED-001/invoice")).status_code == 404
        token = browser.cookies["kirana_customer_v2"]
        other.cookies.set("kirana_owner_v2", token)
        assert (await other.get("/api/owner/sales")).status_code == 401
        login = await browser.post("/api/auth/login", json={"email": "a@example.test", "password": _PASSWORD})
        assert login.status_code == 200 and browser.cookies["kirana_customer_v2"] != token
        assert "HttpOnly" in login.headers["set-cookie"] and "SameSite=strict" in login.headers["set-cookie"]
        other.cookies.set("kirana_customer_v2", token)
        assert (await other.get("/api/state")).status_code == 401
        assert (await browser.post("/api/auth/logout", headers={"Origin": "null"})).status_code == 403
        assert (await browser.post("/api/auth/logout")).status_code == 200
        assert (await browser.get("/api/state")).status_code == 401

        owner = await browser.post("/api/owner/login", json={"email": "owner@example.test", "password": _PASSWORD})
        assert owner.status_code == 200
        sales = (await browser.get("/api/owner/sales")).json()["orders"]
        assert [sale["order_id"] for sale in sales] == ["ORD-SEED-001"]
        assert (await browser.get("/api/state")).status_code == 401
        assert (await browser.post("/api/owner/products/maggi_70g/price", json={"unit_price": "18.75"})).status_code == 200
        assert next(p for p in (await browser.get("/api/catalog")).json()["items"] if p["sku"] == _SKU)["price"] == 18.75
        assert (await browser.post("/api/owner/logout")).status_code == 200
        assert (await browser.get("/api/owner/sales")).status_code == 401
        for _ in range(6):
            assert accounts.allow_rate(db, "login:email", "a@example.test", 7, 600)
        limited = await browser.post("/api/auth/login", json={"email": "a@example.test", "password": _PASSWORD})
        assert limited.status_code == 429 and limited.headers["retry-after"] == "600"


async def test_customer_scoped_receipts_and_concurrent_checkout(portal):
    app, db = portal
    async with app.router.lifespan_context(app), client(app) as alice, client(app) as bob:
        await register(alice, "a@example.test")
        await register(bob, "b@example.test")
        assert (await alice.post("/api/chat", json={"message": "2 maggi"})).status_code == 200
        assert (await alice.get("/api/state")).json()["assistant"]["messages"][0]["text"] == "2 maggi"
        assert (await bob.get("/api/state")).json()["assistant"]["messages"] == []
        assert (await bob.get("/api/state")).json()["bag"]["items"] == []
        with closing(get_connection(db)) as conn:
            conn.execute("UPDATE products SET stock_qty = 1 WHERE sku = ?", (_SKU,))
        for shopper in (alice, bob):
            assert (await shopper.post("/api/bag/item", json={"sku": _SKU, "quantity": 1})).status_code == 200
        replies = await asyncio.gather(*[shopper.post("/api/bag/checkout", json={"idempotency_key": "same-browser-key"})
                                         for shopper in (alice, bob)])
        assert sorted(reply.status_code for reply in replies) == [200, 409]
        winner, outsider = (alice, bob) if replies[0].status_code == 200 else (bob, alice)
        order_id = next(reply.json()["order"]["order_id"] for reply in replies if reply.status_code == 200)
        assert (await winner.get(f"/api/customer/orders/{order_id}/invoice")).status_code == 200
        assert (await outsider.get(f"/api/customer/orders/{order_id}/invoice")).status_code == 404
        retries = await asyncio.gather(*[winner.post("/api/bag/checkout", json={"idempotency_key": "same-browser-key"})
                                         for _ in range(2)])
        assert [reply.json()["order"]["order_id"] for reply in retries] == [order_id, order_id]
        again = await winner.post("/api/bag/checkout", json={"idempotency_key": "different-click"})
        assert again.json()["order"]["order_id"] == order_id
        assert (await outsider.get("/api/customer/orders")).json()["orders"] == []
        with closing(get_connection(db)) as conn:
            assert conn.execute("SELECT stock_qty FROM products WHERE sku = ?", (_SKU,)).fetchone()[0] == 0
            assert conn.execute("SELECT COUNT(*) FROM stock_movements WHERE movement_type = 'sale'").fetchone()[0] == 1


def test_late_cart_write_cannot_restore_paid_items(tmp_path):
    db = tmp_path / "kirana.db"
    seed_database(db)
    customer = accounts.register_customer(db, "race@example.test", _PASSWORD)
    customer_id = customer["account_id"]
    hub = KiranaMCPHub(db)
    initial, revision, cycle = load_shopper(db, hub, customer_id)
    initial.agent.cart[_SKU] = {"sku": _SKU, "quantity": 1}
    save_shopper(db, initial, revision)
    editor, revision, cycle = load_shopper(db, hub, customer_id)
    editor.agent.cart[_SKU]["quantity"] += 1
    editor.agent.checkout_cycle_key = "new-cart-after-stale-edit"
    with closing(get_connection(db)) as conn:
        conn.execute(
            "INSERT INTO customer_orders VALUES (?, ?, ?, 'confirmed', 14, '2026-12-10T00:00:00')",
            ("paid-during-edit", customer_id, customer_checkout_key(customer_id, cycle)),
        )
    with pytest.raises(PersistenceConflict, match="checked out concurrently"):
        save_shopper(db, editor, revision, unsettled_cycle=cycle)
    actual, unchanged_revision, unchanged_cycle = load_shopper(db, hub, customer_id)
    assert (unchanged_revision, unchanged_cycle, actual.agent.cart[_SKU]["quantity"]) == (revision, cycle, 1)
