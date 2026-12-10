"""Private Cloud Storage objects served through the app's product photo route."""

from __future__ import annotations

import os
from functools import lru_cache

from google.api_core.exceptions import GoogleAPICallError, NotFound, RetryError
from google.cloud import storage

from kirana.cloud_config import PersistenceError

_RPC_TIMEOUT = 8


@lru_cache(maxsize=1)
def _bucket(project: str, name: str) -> storage.Bucket:
    return storage.Client(project=project).bucket(name)


def _blob(filename: str) -> storage.Blob:
    bucket = _bucket(os.environ["GOOGLE_CLOUD_PROJECT"], os.environ["KIRANA_PHOTO_BUCKET"])
    store = os.environ.get("KIRANA_FIRESTORE_STORE", "kirana")
    return bucket.blob(f"{store}/products/{filename}")


def upload(filename: str, data: bytes, content_type: str) -> None:
    try:
        _blob(filename).upload_from_string(data, content_type=content_type, if_generation_match=0,
                                           timeout=_RPC_TIMEOUT, retry=None)
    except (GoogleAPICallError, RetryError):
        raise PersistenceError("Could not upload the product photo.") from None


def download(filename: str) -> bytes | None:
    try:
        return _blob(filename).download_as_bytes(timeout=_RPC_TIMEOUT, retry=None)
    except NotFound:
        return None
    except (GoogleAPICallError, RetryError):
        raise PersistenceError("Could not read the product photo.") from None


def delete(filename: str) -> None:
    try:
        _blob(filename).delete(timeout=_RPC_TIMEOUT, retry=None)
    except NotFound:
        pass
    except (GoogleAPICallError, RetryError):
        raise PersistenceError("Could not delete the product photo.") from None
