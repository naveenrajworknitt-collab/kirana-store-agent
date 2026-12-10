"""Owner product creation and photo replacement backed by SQLite."""

from __future__ import annotations

import re
import uuid
from contextlib import closing
from datetime import datetime, timezone
from decimal import Decimal
from typing import Annotated, Any

from pydantic import BaseModel, BeforeValidator, ConfigDict, Field, StringConstraints, ValidationError, field_validator

from kirana.db import get_connection, log_audit
from kirana.product_photos import PhotoError, product_photo_url, remove_product_photo, store_product_photo

_PRODUCT_SCOPE = "inventory:product"
_MAX_QUANTITY = 2_147_483_647


def _parse_whole_number(value: Any) -> int:
    if type(value) is int:
        return value
    if isinstance(value, str) and re.fullmatch(r"[0-9]{1,10}", value.strip()):
        return int(value)
    raise ValueError("Enter a whole number")


_Quantity = Annotated[int, BeforeValidator(_parse_whole_number)]
_Text = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=120)]


class ProductInput(BaseModel):
    model_config = ConfigDict(extra="forbid")

    sku: Annotated[str, StringConstraints(strip_whitespace=True, pattern=r"^[A-Za-z0-9][A-Za-z0-9_-]{0,63}$")]
    name: _Text
    category: _Text
    pack_size: _Text
    price: Decimal = Field(ge=0, max_digits=10, decimal_places=2, allow_inf_nan=False)
    opening_qty: _Quantity = Field(default=0, ge=0, le=_MAX_QUANTITY)
    reorder_threshold: _Quantity = Field(default=0, ge=0, le=_MAX_QUANTITY)
    lead_time_days: _Quantity = Field(default=3, ge=0, le=_MAX_QUANTITY)
    safety_buffer_days: _Quantity = Field(default=2, ge=0, le=_MAX_QUANTITY)
    review_interval_days: _Quantity = Field(default=2, ge=0, le=_MAX_QUANTITY)
    pack_size_qty: _Quantity = Field(default=6, ge=1, le=_MAX_QUANTITY)

    @field_validator("sku")
    @classmethod
    def normalize_sku(cls, value: str) -> str:
        return value.lower()

    @field_validator("category")
    @classmethod
    def normalize_category(cls, value: str) -> str:
        value = value.lower()
        if value == "all":
            raise ValueError("Choose a specific category")
        return value


def create_product_record(fields: dict[str, Any], photo_data: str | None) -> dict[str, Any]:
    try:
        product = ProductInput.model_validate(fields)
    except ValidationError as exc:
        first = exc.errors(include_input=False)[0]
        field = first["loc"][0]
        return {"ok": False, "error": "INVALID_PRODUCT", "field": field, "message": first["msg"]}

    sku = product.sku
    with closing(get_connection()) as conn, conn:
        conn.execute("BEGIN IMMEDIATE")
        if conn.execute("SELECT 1 FROM products WHERE sku = ? COLLATE NOCASE", (sku,)).fetchone():
            return {"ok": False, "error": "DUPLICATE_SKU", "field": "sku", "message": "This SKU already exists."}
        try:
            with store_product_photo(photo_data) as filename:
                now = datetime.now(timezone.utc).isoformat()
                conn.execute(
                    "INSERT OR IGNORE INTO suppliers VALUES ('sup_unassigned', 'Unassigned supplier', '')"
                )
                conn.execute(
                    """
                    INSERT INTO products (
                        sku, name, aliases_json, category, unit, unit_price, stock_qty, reorder_threshold,
                        supplier_id, lead_time_days, safety_buffer_days, review_interval_days, pack_size_qty,
                        tracked_since, pack_size_label, photo_filename
                    ) VALUES (?, ?, '[]', ?, 'pack', ?, ?, ?, 'sup_unassigned', ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        sku, product.name, product.category, float(product.price), product.opening_qty,
                        product.reorder_threshold, product.lead_time_days, product.safety_buffer_days,
                        product.review_interval_days, product.pack_size_qty, now, product.pack_size, filename,
                    ),
                )
                if product.opening_qty:
                    conn.execute(
                        """
                        INSERT INTO stock_movements (
                            movement_id, sku, movement_type, qty_delta, stock_before, stock_after,
                            source_ref, notes, idempotency_key, created_at
                        ) VALUES (?, ?, 'adjustment', ?, 0, ?, ?, 'Opening stock', ?, ?)
                        """,
                        (
                            f"MOV-{uuid.uuid4().hex.upper()}", sku, product.opening_qty, product.opening_qty,
                            f"product:{sku}", f"opening:{sku}", now,
                        ),
                    )
                log_audit(conn, "inventory", "create_product", _PRODUCT_SCOPE, "ok", f"sku={sku}")
                conn.commit()
        except PhotoError as exc:
            return {"ok": False, "error": exc.code, "field": "photo", "message": str(exc)}

    return {"ok": True, "product": {"sku": sku, "image_url": product_photo_url(filename)}}


def replace_product_photo(sku: str, photo_data: str) -> dict[str, Any]:
    with closing(get_connection()) as conn, conn:
        conn.execute("BEGIN IMMEDIATE")
        previous = conn.execute("SELECT photo_filename FROM products WHERE sku = ?", (sku,)).fetchone()
        if previous is None:
            return {"ok": False, "error": "UNKNOWN_SKU", "message": "Product not found."}
        try:
            with store_product_photo(photo_data) as filename:
                conn.execute("UPDATE products SET photo_filename = ? WHERE sku = ?", (filename, sku))
                log_audit(conn, "inventory", "set_product_photo", _PRODUCT_SCOPE, "ok", f"sku={sku}")
                conn.commit()
        except PhotoError as exc:
            return {"ok": False, "error": exc.code, "field": "photo", "message": str(exc)}

    if previous["photo_filename"]:
        remove_product_photo(previous["photo_filename"])
    return {"ok": True, "product": {"sku": sku, "image_url": product_photo_url(filename)}}
