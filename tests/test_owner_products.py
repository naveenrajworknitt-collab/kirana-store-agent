"""Exercise product creation and uploads over the owner API and real inventory MCP."""

import base64
import sqlite3
from io import BytesIO

import httpx
import pytest
from PIL import Image

from kirana.db import get_connection, seed_database
from kirana.products import create_product_record
from kirana.web import create_app


def photo(format="PNG"):
    stream = BytesIO()
    Image.new("RGB", (12, 8), "darkgreen").save(stream, format=format)
    return stream.getvalue()


async def test_owner_product_photo_stock_and_customer_catalog(tmp_path, monkeypatch):
    monkeypatch.setenv("KIRANA_OWNER_TOKEN", "test-products-owner")
    monkeypatch.delenv("KIRANA_INVENTREE_TOKEN", raising=False)
    db_path = tmp_path / "kirana.db"
    photos = tmp_path / "kirana.photos"
    app = create_app(db_path=db_path, drafts_dir=tmp_path / "drafts", legacy_demo=True)

    product = {
        "sku": "roasted_chana", "name": "Roasted Chana", "category": "Snacks",
        "pack_size": "250 g pouch", "price": "32.50", "opening_qty": "8",
        "reorder_threshold": "2", "pack_size_qty": "4",
    }
    endpoint = "/api/owner/products"
    replacement = endpoint + "/roasted_chana/photo"
    upload = {"photo": ("user-original.png", photo(), "image/png")}

    async with app.router.lifespan_context(app):
        transport = httpx.ASGITransport(app=app)
        async with (
            httpx.AsyncClient(transport=transport, base_url="http://testserver") as owner,
            httpx.AsyncClient(transport=transport, base_url="http://testserver") as customer,
        ):
            assert (await owner.post(endpoint, data=product, files=upload)).status_code == 401
            assert (await owner.post(replacement, files=upload)).status_code == 401
            assert (await owner.post("/api/owner/login", json={"token": "test-products-owner"})).is_success
            assert (await owner.post(endpoint, data=product, files=upload,
                                     headers={"Origin": "http://other.test"})).status_code == 403

            created = await owner.post(endpoint, data=product, files=upload, headers={"Origin": "http://testserver"})
            assert created.status_code == 201, created.text
            assert len(list(photos.iterdir())) == 1
            first_url = created.json()["product"]["image_url"]
            assert "user-original" not in first_url
            image = await customer.get(first_url)
            assert image.status_code == 200 and image.headers["content-type"] == "image/png"
            assert image.content == upload["photo"][1]

            assert (await customer.get("/")).is_success
            listed = (await customer.get("/api/catalog", params={"q": "roasted chana"})).json()["items"]
            assert len(listed) == 1
            assert (listed[0]["price"], listed[0]["pack_size"], listed[0]["image_url"]) == (32.50, "250 g pouch", first_url)
            bag = await customer.post("/api/bag/item", json={"sku": "roasted_chana", "delta": 1})
            assert bag.is_success
            assert bag.json()["bag"]["total_amount"] == 32.50
            bag_item = bag.json()["bag"]["items"][0]
            assert (bag_item["image_url"], bag_item["pack_size"]) == (first_url, "250 g pouch")

            assert (await owner.post(endpoint, data=product, files=upload)).status_code == 409
            invalid = await owner.post(endpoint, data={**product, "sku": "bad_photo"},
                                       files={"photo": ("misleading.png", b"invalid PNG", "image/png")})
            assert invalid.status_code == 422
            oversized = await owner.post(endpoint, data={**product, "sku": "big_photo"},
                                         files={"photo": ("big.png", b"x" * (5 * 1024 * 1024 + 1), "image/png")})
            assert oversized.status_code == 413
            for field, value in [("price", "-2"), ("price", "NaN"), ("price", "1.234"),
                                 ("opening_qty", "-1"), ("opening_qty", "1.5")]:
                bad = await owner.post(endpoint, json={**product, "sku": "bad_product", field: value})
                assert bad.status_code == 422
            assert len(list(photos.iterdir())) == 1

            for format, mime in [("JPEG", "image/jpeg"), ("WEBP", "image/webp")]:
                updated = await owner.post(replacement, files={"photo": ("misleading.gif", photo(format), "image/gif")})
                assert updated.is_success, updated.text
                new_url = updated.json()["product"]["image_url"]
                assert new_url != first_url
                assert (await customer.get(new_url)).headers["content-type"] == mime
                assert (await customer.get(first_url)).status_code == 404
                first_url = new_url
                assert len(list(photos.iterdir())) == 1

            plain = await owner.post(endpoint, json={**product, "sku": "plain_chana",
                                                      "name": "Plain Chana", "opening_qty": 0})
            assert plain.status_code == 201
            plain_item = (await customer.get("/api/catalog?q=plain+chana")).json()["items"][0]
            assert plain_item["image_url"] is None
            storefront = await customer.get("/")
            assert 'src="/static/storefront.js"' in storefront.text
            script = await customer.get("/static/storefront.js")
            assert script.is_success and "FALLBACK_SVG" in script.text

            dashboard = (await owner.get("/api/owner/dashboard")).json()
            assert all("[PHOTO_UPLOAD]" == trace["arguments"]["photo_data"]
                       for trace in dashboard["mcp_trace"] if "photo_data" in trace["arguments"])
            openings = [row for row in dashboard["stock_movements"] if row["sku"] == "roasted_chana"]
            assert [(row["qty_delta"], row["stock_before"], row["stock_after"]) for row in openings] == [(8, 0, 8)]

    with get_connection(db_path) as conn:
        row = conn.execute("SELECT * FROM products WHERE sku = 'roasted_chana'").fetchone()
        assert (row["stock_qty"], row["reorder_threshold"], row["pack_size_qty"]) == (8, 2, 4)
        assert row["tracked_since"]
        assert conn.execute("SELECT COUNT(*) FROM products WHERE sku LIKE 'bad_%' OR sku = 'big_photo'").fetchone()[0] == 0
        assert conn.execute("SELECT COUNT(*) FROM stock_movements WHERE sku = 'plain_chana'").fetchone()[0] == 0


def test_product_and_photo_are_removed_when_opening_stock_write_fails(tmp_path, monkeypatch):
    db_path = seed_database(tmp_path / "kirana.db")
    monkeypatch.setenv("KIRANA_DB_PATH", str(db_path))
    with get_connection(db_path) as conn:
        conn.execute("""
            CREATE TRIGGER fail_opening_stock BEFORE INSERT ON stock_movements
            WHEN NEW.sku = 'rollback_test' BEGIN
                SELECT RAISE(ABORT, 'simulated ledger write failure');
            END
        """)

    with pytest.raises(sqlite3.IntegrityError, match="simulated ledger write failure"):
        create_product_record(
            {"sku": "rollback_test", "name": "Test Chana", "category": "snacks",
             "pack_size": "250 g", "price": "32.50", "opening_qty": 8},
            base64.b64encode(photo()).decode("ascii"),
        )

    assert not list((tmp_path / "kirana.photos").iterdir())
    with get_connection(db_path) as conn:
        assert conn.execute("SELECT 1 FROM products WHERE sku = 'rollback_test'").fetchone() is None
