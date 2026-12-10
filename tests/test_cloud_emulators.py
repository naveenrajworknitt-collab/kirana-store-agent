"""Opt-in integration checks, restricted to disposable localhost emulators."""

from __future__ import annotations

import os
import uuid
from contextlib import closing
from io import BytesIO
from urllib.parse import urlsplit

import httpx
import pytest
from PIL import Image

from kirana.accounts import ensure_owner
from kirana.cloud_config import PersistenceConflict, PersistenceError
from kirana.db import get_connection
from kirana.web import create_app

pytestmark = pytest.mark.skipif(
    not os.environ.get("FIRESTORE_EMULATOR_HOST") or not os.environ.get("STORAGE_EMULATOR_HOST"),
    reason="requires the localhost Firestore and Storage emulators",
)


@pytest.fixture
def emulator_store(monkeypatch, tmp_path):
    from google.cloud import storage

    for key in ("FIRESTORE_EMULATOR_HOST", "STORAGE_EMULATOR_HOST"):
        address = os.environ[key]
        parsed = urlsplit(address if "://" in address else f"http://{address}")
        if parsed.hostname not in {"127.0.0.1", "localhost", "::1"} or parsed.scheme != "http":
            pytest.fail("Cloud integration tests only target localhost emulators.")
    project = "demo-kirana"
    unique = uuid.uuid4().hex
    bucket_name = f"kirana-test-{unique}"
    password = "disposable cloud test password"
    for key, value in {
        "KIRANA_BACKEND": "firestore",
        "GOOGLE_CLOUD_PROJECT": project,
        "KIRANA_FIRESTORE_STORE": f"test-{unique}",
        "KIRANA_PHOTO_BUCKET": bucket_name,
        "KIRANA_NLU_PROVIDER": "fallback",
    }.items():
        monkeypatch.setenv(key, value)
    monkeypatch.delenv("K_SERVICE", raising=False)
    monkeypatch.delenv("GOOGLE_APPLICATION_CREDENTIALS", raising=False)
    monkeypatch.delenv("KIRANA_FIRESTORE_DATABASE", raising=False)
    bucket = storage.Client(project=project).create_bucket(bucket_name, timeout=5, retry=None)
    return tmp_path, password, bucket


async def test_cloud_owner_checkout_and_photo_survive_restart(emulator_store, monkeypatch):
    root, password, bucket = emulator_store
    attempts = 0

    def connect_after_transient_failure(db_path):
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            raise PersistenceError("Simulated startup connection failure.")
        return get_connection(db_path)

    monkeypatch.setattr("kirana.web.get_connection", connect_after_transient_failure)
    app = create_app(db_path=root / "first.db", drafts_dir=root / "first-drafts")
    owner_email = "cloud-owner@example.test"
    ensure_owner(None, owner_email, password)
    photo = BytesIO()
    Image.new("RGB", (8, 8), "green").save(photo, format="PNG")
    contents = photo.getvalue()
    fields = {
        "sku": "cloud-chana", "name": "Cloud Chana", "category": "snacks", "pack_size": "250 g",
        "price": "29.50", "opening_qty": "5",
    }
    upload = {"photo": ("local.png", contents, "image/png")}
    async with app.router.lifespan_context(app):
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="https://testserver", headers={"Origin": "https://testserver"}) as client:
            assert (await client.get("/healthz")).json() == {"status": "ok"}
            assert (await client.get("/")).is_success
            assert (await client.get("/api/catalog")).json()["items"] == []
            assert (await client.post("/api/owner/products", data=fields, files=upload)).status_code == 401
            assert (await client.post("/api/owner/login", json={"email": owner_email, "password": "wrong"})).status_code == 401
            login = await client.post("/api/owner/login", json={"email": owner_email, "password": password})
            cookie = login.headers["set-cookie"]
            assert "__Host-kirana_owner_v2=" in cookie and "Secure" in cookie and "HttpOnly" in cookie
            assert password not in cookie
            assert login.headers["cache-control"] == "no-store"
            denied = await client.post("/api/owner/products", data=fields, files=upload,
                                       headers={"Origin": "https://other.test"})
            assert denied.status_code == 403
            created = await client.post("/api/owner/products", data=fields, files=upload)
            assert created.status_code == 201, created.text
            image_url = created.json()["product"]["image_url"]
            assert "local.png" not in image_url
            image = await client.get(image_url)
            assert image.content == contents and image.headers["content-type"] == "image/png"
            assert len(list(bucket.list_blobs())) == 1
            assert (await client.post("/api/owner/products", data=fields, files=upload)).status_code == 409
            assert len(list(bucket.list_blobs())) == 1

            register = await client.post("/api/auth/register", json={"email": "shopper@example.test", "password": password})
            assert register.status_code == 201
            assert "__Host-kirana_customer_v2=" in register.headers["set-cookie"]
            added = await client.post("/api/bag/item", json={"sku": "cloud-chana", "quantity": 2})
            assert added.json()["bag"]["total_amount"] == 59
            key = "demo-unique-order"
            paid = await client.post("/api/bag/checkout", json={"idempotency_key": key})
            assert paid.status_code == 200, paid.text
            receipt = paid.json()["order"]["order_id"]
            cookies = httpx.Cookies(client.cookies)

    restarted = create_app(db_path=root / "second.db", drafts_dir=root / "second-drafts")
    async with restarted.router.lifespan_context(restarted):
        transport = httpx.ASGITransport(app=restarted)
        async with httpx.AsyncClient(transport=transport, base_url="https://testserver", cookies=cookies,
                                     headers={"Origin": "https://testserver"}) as client:
            items = (await client.get("/api/catalog?q=cloud+chana")).json()["items"]
            assert items[0]["image_url"] == image_url
            assert (await client.get(image_url)).content == contents
            state = (await client.get("/api/state", headers={"X-Checkout-Retry": key})).json()
            assert state["order_confirmation"]["order_id"] == receipt
            replay = (await client.post("/api/bag/checkout", json={"idempotency_key": key})).json()
            assert replay["order"]["already_processed"] and replay["order"]["order_id"] == receipt
        async with httpx.AsyncClient(transport=transport, base_url="https://testserver") as stranger:
            assert (await stranger.get("/api/state", headers={"X-Checkout-Retry": key})).status_code == 401

    with closing(get_connection()) as conn:
        assert conn.execute("SELECT stock_qty FROM products").fetchone()[0] == 3
        assert conn.execute("SELECT COUNT(*) FROM customer_orders").fetchone()[0] == 1
        assert conn.execute("SELECT COUNT(*) FROM customer_order_items").fetchone()[0] == 1
        assert sorted(row[0] for row in conn.execute("SELECT qty_delta FROM stock_movements")) == [-2, 5]


def test_firestore_rejects_stale_writes_and_bounds_gemini_calls(emulator_store, monkeypatch):
    from kirana.firestore_db import reserve_gemini_call

    monkeypatch.setenv("KIRANA_GEMINI_DAILY_LIMIT", "2")
    assert reserve_gemini_call()
    assert reserve_gemini_call()
    assert not reserve_gemini_call()

    with closing(get_connection()) as first, closing(get_connection()) as stale:
        first.execute("BEGIN")
        stale.execute("BEGIN")
        first.execute("INSERT INTO customers VALUES ('guest', 'First guest', '')")
        stale.execute("INSERT INTO customers VALUES ('guest', 'Stale guest', '')")
        first.commit()
        with pytest.raises(PersistenceConflict):
            stale.commit()
        stale.rollback()
    with closing(get_connection()) as conn:
        assert conn.execute("SELECT name FROM customers WHERE customer_id='guest'").fetchone()[0] == "First guest"


def test_sqlite_import_preserves_rows_and_private_photos(emulator_store, monkeypatch):
    import base64

    from kirana.db import seed_database
    from kirana.firestore_db import configured_store
    from kirana.import_cloud import import_store
    from kirana.products import create_product_record

    root, _, bucket = emulator_store
    source = root / "import.db"
    with monkeypatch.context() as local:
        local.setenv("KIRANA_BACKEND", "sqlite")
        local.setenv("KIRANA_DB_PATH", str(source))
        seed_database(source)
        photo = BytesIO()
        Image.new("RGB", (4, 4), "blue").save(photo, format="PNG")
        assert create_product_record(
            {"sku": "imported-product", "name": "Imported Product", "category": "staples",
             "pack_size": "1 pack", "price": "9.50", "opening_qty": 3},
            base64.b64encode(photo.getvalue()).decode("ascii"),
        )["ok"]

    assert import_store(source)["photos"] == 1
    assert not configured_store().snapshot().rows
    assert list(bucket.list_blobs()) == []
    assert import_store(source, apply=True)["stock_movements"] == 1
    with closing(get_connection()) as conn:
        row = conn.execute("SELECT * FROM products WHERE sku = 'imported-product'").fetchone()
        assert row["stock_qty"] == 3 and row["unit_price"] == 9.5
        assert conn.execute("SELECT COUNT(*) FROM customer_orders").fetchone()[0] == 1
        assert list(bucket.list_blobs())[0].name.endswith(row["photo_filename"])
    with pytest.raises(ValueError, match="already contains data"):
        import_store(source, apply=True)
