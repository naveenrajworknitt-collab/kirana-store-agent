"""Plan or import a local SQLite store and its photos into an empty cloud store."""

from __future__ import annotations

import argparse
import base64
import os
import sqlite3
import uuid
from collections import Counter
from contextlib import closing
from pathlib import Path

from kirana.cloud_config import CommitUncertain, PersistenceError
from kirana.db import init_schema
from kirana.firestore_db import MAX_TRANSACTION_ROWS, configured_store, durable_rows
from kirana.product_photos import MAX_PHOTO_BYTES, PHOTO_MEDIA_TYPES, _decode_photo, product_photo_url


def import_store(path: Path, *, apply: bool = False) -> dict[str, int]:
    with (
        closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True)) as source,
        closing(sqlite3.connect(":memory:")) as copy,
    ):
        source.backup(copy)
        copy.row_factory = sqlite3.Row
        init_schema(copy)
        if copy.execute("PRAGMA foreign_key_check").fetchone():
            raise ValueError("The source database has inconsistent foreign keys.")
        # The destination has a new session boundary. Preserve credentials and
        # portal data while requiring customers to sign in again after cutover.
        copy.execute("DELETE FROM account_sessions")
        copy.execute("DELETE FROM account_rate_limits")
        copy.execute("DELETE FROM customer_checkout_requests")
        rows = durable_rows(copy)

    counts = Counter(doc["table"] for doc in rows.values())
    if len(rows) > MAX_TRANSACTION_ROWS:
        raise ValueError(f"The source exceeds the {MAX_TRANSACTION_ROWS}-row atomic import limit.")

    image_dir = path.with_suffix(".photos")
    images = set()
    for doc in rows.values():
        if doc["table"] == "products" and doc["values"]["photo_filename"]:
            images.add(doc["values"]["photo_filename"])
    for filename in images:
        if not product_photo_url(filename):
            raise ValueError("The source has an invalid product photo reference.")
        image_path = image_dir / filename
        if not image_path.is_file() or image_path.stat().st_size > MAX_PHOTO_BYTES:
            raise ValueError(f"Product photo {filename} is missing or too large.")
        _, extension = _decode_photo(base64.b64encode(image_path.read_bytes()).decode("ascii"))
        if extension != image_path.suffix:
            raise ValueError(f"Product photo {filename} does not match its file type.")

    counts["photos"] = len(images)
    if not apply:
        return dict(counts)

    for key in ("GOOGLE_CLOUD_PROJECT", "KIRANA_PHOTO_BUCKET"):
        if not os.environ.get(key):
            raise ValueError(f"Set {key} for cloud import.")

    from kirana.cloud_photos import delete, upload

    store = configured_store()
    target = store.snapshot()
    if target.rows:
        raise ValueError("The target store already contains data. Choose an empty store namespace.")

    # A per-import name isolates concurrent attempts and cannot overwrite a live photo.

    renamed: dict[str, str] = {}
    try:
        for filename in sorted(images):
            extension = Path(filename).suffix
            cloud_name = f"{uuid.uuid4().hex}{extension}"
            renamed[filename] = cloud_name
            upload(cloud_name, (image_dir / filename).read_bytes(), PHOTO_MEDIA_TYPES[extension])
        for doc in rows.values():
            if doc["table"] == "products":
                filename = doc["values"]["photo_filename"]
                if filename:
                    doc["values"]["photo_filename"] = renamed[filename]
        store.save(target, rows)
    except CommitUncertain:
        raise
    except Exception:
        for filename in renamed.values():
            try:
                delete(filename)
            except PersistenceError:
                continue
        raise
    return dict(counts)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("database", type=Path)
    parser.add_argument("--apply", action="store_true", help="Write the data to the configured empty cloud store.")
    args = parser.parse_args()
    try:
        counts = import_store(args.database, apply=args.apply)
    except (ValueError, OSError, sqlite3.Error, PersistenceError) as exc:
        parser.exit(1, f"Import failed: {exc}\n")
    print("Imported" if args.apply else "Plan only. No cloud data written.")
    for name, count in sorted(counts.items()):
        print(f"{name}: {count}")


if __name__ == "__main__":
    main()
