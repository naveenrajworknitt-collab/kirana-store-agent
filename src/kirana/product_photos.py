"""Validate and store owner-uploaded product photos beside the SQLite database."""

from __future__ import annotations

import base64
import binascii
import logging
import re
import struct
import uuid
from collections.abc import Iterator
from contextlib import contextmanager
from io import BytesIO
from pathlib import Path

from PIL import Image

from kirana.cloud_config import CommitUncertain, PersistenceError, cloud_enabled
from kirana.db import get_db_path

MAX_PHOTO_BYTES = 5 * 1024 * 1024
PHOTO_MEDIA_TYPES = {".jpg": "image/jpeg", ".png": "image/png", ".webp": "image/webp"}
_PHOTO_EXTENSIONS = {"JPEG": ".jpg", "PNG": ".png", "WEBP": ".webp"}
_PHOTO_NAME = re.compile(r"[a-f0-9]{32}\.(?:jpg|png|webp)")
_logger = logging.getLogger(__name__)


class PhotoError(ValueError):
    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code


def product_photo_path(filename: str, db_path: Path | None = None) -> Path | None:
    if _PHOTO_NAME.fullmatch(filename):
        return get_db_path(db_path).with_suffix(".photos") / filename
    return None


def product_photo_url(filename: str | None) -> str | None:
    return f"/product-photos/{filename}" if filename and _PHOTO_NAME.fullmatch(filename) else None


def _decode_photo(photo_data: str) -> tuple[bytes, str]:
    if len(photo_data) > (MAX_PHOTO_BYTES + 2) // 3 * 4:
        raise PhotoError("PHOTO_TOO_LARGE", "Upload a photo up to 5 MB.")
    try:
        data = base64.b64decode(photo_data, validate=True)
    except (binascii.Error, ValueError):
        raise PhotoError("INVALID_PHOTO", "Upload a valid JPEG, PNG, or WebP image.") from None
    if len(data) > MAX_PHOTO_BYTES:
        raise PhotoError("PHOTO_TOO_LARGE", "Upload a photo up to 5 MB.")
    try:
        with Image.open(BytesIO(data), formats=list(_PHOTO_EXTENSIONS)) as image:
            extension = _PHOTO_EXTENSIONS[image.format]
            image.verify()
        with Image.open(BytesIO(data), formats=list(_PHOTO_EXTENSIONS)) as image:
            image.load()
    except (EOFError, OSError, SyntaxError, ValueError, struct.error, Image.DecompressionBombError):
        raise PhotoError("INVALID_PHOTO", "Upload a valid JPEG, PNG, or WebP image.") from None
    return data, extension


def remove_product_photo(filename: str) -> None:
    path = product_photo_path(filename)
    if path:
        try:
            if cloud_enabled():
                from kirana.cloud_photos import delete

                delete(filename)
            else:
                path.unlink(missing_ok=True)
        except (OSError, PersistenceError):
            _logger.warning("Could not remove unused product photo %s", filename)


@contextmanager
def store_product_photo(photo_data: str | None) -> Iterator[str | None]:
    """Remove the new file if the caller's database write fails."""
    if photo_data is None:
        yield None
        return

    data, extension = _decode_photo(photo_data)
    filename = f"{uuid.uuid4().hex}{extension}"
    if cloud_enabled():
        from kirana.cloud_photos import upload

        try:
            upload(filename, data, PHOTO_MEDIA_TYPES[extension])
        except PersistenceError:
            # The object is private and the generated name has no database reference yet.
            remove_product_photo(filename)
            raise PhotoError("PHOTO_STORAGE_ERROR", "Could not save the product photo.") from None
        try:
            yield filename
        except CommitUncertain:
            # The database might reference the new object. Keep it for reconciliation.
            raise
        except BaseException:
            remove_product_photo(filename)
            raise
        return

    path = get_db_path().with_suffix(".photos") / filename
    created = False
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("xb") as file:
            created = True
            file.write(data)
    except OSError:
        if created:
            remove_product_photo(filename)
        raise PhotoError("PHOTO_STORAGE_ERROR", "Could not save the product photo.") from None
    try:
        yield filename
    except BaseException:
        remove_product_photo(filename)
        raise
