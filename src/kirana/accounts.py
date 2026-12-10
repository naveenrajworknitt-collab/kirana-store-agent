"""Persistent account credentials, expiring web sessions, and rate limits."""

from __future__ import annotations

import argparse
import hashlib
import hmac
import logging
import re
import secrets
import sqlite3
import time
import unicodedata
import uuid
import warnings
from collections.abc import Callable, Mapping
from contextlib import closing
from getpass import GetPassWarning, getpass
from pathlib import Path
from threading import BoundedSemaphore
from typing import TypeVar

from kirana.cloud_config import PersistenceConflict, PersistenceError
from kirana.db import get_connection, init_schema

CUSTOMER_SESSION_AGE = 7 * 24 * 60 * 60
OWNER_SESSION_AGE = 8 * 60 * 60
_EMAIL = re.compile(
    r"[a-z0-9!#$%&'*+/=?^_`{|}~-]+(?:\.[a-z0-9!#$%&'*+/=?^_`{|}~-]+)*"
    r"@(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?"
)
_SESSION = re.compile(r"[A-Za-z0-9_-]{43}")
_MAX_PASSWORD_BYTES = 256
_MIN_PASSWORD_LENGTH = 12
_PASSWORD_SLOTS = BoundedSemaphore(value=2)
_SALT_BYTES = 16
_DIGEST_BYTES = 32
_TRANSACTION_ATTEMPTS = 3
_AUDIT_ACTIONS = frozenset({
    "register", "login", "logout", "owner_login", "owner_logout",
    "owner_access", "customer_access", "csrf", "rate_limit",
    "agent", "checkout", "owner_action",
})
_AUDIT_STATUSES = frozenset({
    "accepted", "denied", "invalid", "conflict", "limited", "failed", "success",
})
_AUDIT_LOG = logging.getLogger("uvicorn.error.kirana_security")
_T = TypeVar("_T")


class AccountInputError(ValueError):
    """Account input does not meet policy."""


class AccountExists(ValueError):
    """The normalized email already belongs to an account."""


def _normalize_email(email: str) -> str:
    clean = email.strip()
    normalized = clean.lower()
    if (
        len(normalized) > 254 or len(normalized.partition("@")[0]) > 64
        or not clean.isascii() or not _EMAIL.fullmatch(normalized)
    ):
        raise AccountInputError("Enter a valid email address.")
    return normalized


def _password_bytes(password: str) -> bytes:
    try:
        encoded = password.encode("utf-8")
    except UnicodeEncodeError:
        raise AccountInputError("Enter a valid password.") from None
    if len(password) < _MIN_PASSWORD_LENGTH or len(encoded) > _MAX_PASSWORD_BYTES:
        raise AccountInputError("Use a password with at least 12 characters and at most 256 UTF-8 bytes.")
    return encoded


def _derive_password(password: bytes, salt: bytes) -> bytes:
    # scrypt's 32 MiB configuration with p=3 keeps memory bounded in Cloud Run.
    with _PASSWORD_SLOTS:
        return hashlib.scrypt(password, salt=salt, n=2**15, r=8, p=3, dklen=_DIGEST_BYTES, maxmem=64 * 1024**2)


def _hash_password(password: str) -> str:
    encoded = _password_bytes(password)
    salt = secrets.token_bytes(_SALT_BYTES)
    return f"scrypt-v1${salt.hex()}${_derive_password(encoded, salt).hex()}"


def _verify_password(password: str, encoded: str | None) -> bool:
    password_valid = True
    try:
        supplied = _password_bytes(password)
    except AccountInputError:
        password_valid = False
        supplied = b"invalid password"
    salt, expected = bytes(_SALT_BYTES), bytes(_DIGEST_BYTES)
    if encoded is not None:
        try:
            version, salt_hex, hash_hex = encoded.split("$")
            hashed_salt, hashed_password = bytes.fromhex(salt_hex), bytes.fromhex(hash_hex)
            if version == "scrypt-v1" and len(hashed_salt) == _SALT_BYTES and len(hashed_password) == _DIGEST_BYTES:
                salt, expected = hashed_salt, hashed_password
            else:
                password_valid = False
        except ValueError:
            password_valid = False
    matched = hmac.compare_digest(_derive_password(supplied, salt), expected)
    return matched and password_valid and encoded is not None


def _write(db_path: Path | str | None, operation: Callable[[sqlite3.Connection], _T]) -> _T:
    for attempt in range(_TRANSACTION_ATTEMPTS):
        try:
            with closing(get_connection(db_path)) as conn, conn:
                conn.execute("BEGIN IMMEDIATE")
                return operation(conn)
        except PersistenceConflict:
            if attempt == _TRANSACTION_ATTEMPTS - 1:
                raise
            time.sleep(0.02 * (attempt + 1))
    raise AssertionError("Unreachable transaction retry")


def _create_account(
    db_path: Path | str | None, email: str, password: str, name: str | None, role: str,
) -> dict[str, str | int]:
    email = _normalize_email(email)
    name = name.strip() if name is not None else ("Shop owner" if role == "owner" else "Customer")
    if not 1 <= len(name) <= 80 or any(unicodedata.category(char).startswith("C") for char in name):
        raise AccountInputError("Enter a name between 1 and 80 characters.")
    password_hash = _hash_password(password)
    account_id = uuid.uuid4().hex
    customer_id = account_id if role == "customer" else None

    def insert(conn: sqlite3.Connection) -> None:
        if conn.execute("SELECT 1 FROM accounts WHERE email = ?", (email,)).fetchone():
            raise AccountExists("An account already uses that email address.")
        if customer_id is not None:
            conn.execute("INSERT INTO customers (customer_id, name, phone) VALUES (?, ?, '')", (customer_id, name))
        conn.execute(
            "INSERT INTO accounts (account_id, email, name, role, password_hash, customer_id) VALUES (?, ?, ?, ?, ?, ?)",
            (account_id, email, name, role, password_hash, customer_id),
        )

    _write(db_path, insert)
    return {"account_id": account_id, "role": role, "email": email, "name": name, "credential_version": 1}


def register_customer(
    db_path: Path | str | None, email: str, password: str, name: str | None = None,
) -> dict[str, str | int]:
    """Create a customer identity and its checkout profile atomically."""
    return _create_account(db_path, email, password, name, "customer")


def ensure_owner(db_path: Path | str | None, email: str, password: str) -> dict[str, str | int]:
    """Provision a new owner through an operator with direct store access."""
    return _create_account(db_path, email, password, None, "owner")


def reset_owner_password(db_path: Path | str | None, email: str, password: str) -> None:
    """Rotate an existing owner's password and invalidate their sessions atomically."""
    normalized = _normalize_email(email)
    password_hash = _hash_password(password)

    def reset(conn: sqlite3.Connection) -> None:
        changed = conn.execute(
            """
            UPDATE accounts SET password_hash = ?, credential_version = credential_version + 1
            WHERE email = ? AND role = 'owner'
            """,
            (password_hash, normalized),
        ).rowcount
        if changed != 1:
            raise AccountInputError("No owner account uses that email address.")

    _write(db_path, reset)


def authenticate(
    db_path: Path | str | None, email: str, password: str, role: str,
) -> dict[str, str | int] | None:
    """Check login credentials against the role assigned by the store."""
    try:
        normalized = _normalize_email(email)
    except AccountInputError:
        normalized = ""
    with closing(get_connection(db_path)) as conn:
        row = conn.execute(
            "SELECT account_id, email, name, role, password_hash, credential_version "
            "FROM accounts WHERE email = ? AND role = ?",
            (normalized, role),
        ).fetchone()
    valid = _verify_password(password, row["password_hash"] if row is not None else None)
    if row is None or not valid:
        return None
    account = dict(row)
    del account["password_hash"]
    return account


def _token_hash(token: str) -> str | None:
    if not _SESSION.fullmatch(token):
        return None
    return hashlib.sha256(token.encode("ascii")).hexdigest()


def issue_session(
    db_path: Path | str | None, account: Mapping[str, str | int], *, max_age: int | None = None,
) -> str:
    """Create a fresh opaque session ID and persist its SHA-256 digest."""
    now = int(time.time())
    token = secrets.token_urlsafe(32)
    digest = _token_hash(token)

    def insert(conn: sqlite3.Connection) -> None:
        row = conn.execute(
            "SELECT role, credential_version FROM accounts WHERE account_id = ?", (account["account_id"],),
        ).fetchone()
        if row is None or row["credential_version"] != account.get("credential_version"):
            raise AccountInputError("Account credentials have changed. Sign in again.")
        role_limit = OWNER_SESSION_AGE if row["role"] == "owner" else CUSTOMER_SESSION_AGE
        age = max_age if max_age is not None else role_limit
        if not 0 < age <= role_limit:
            raise ValueError("Invalid session lifetime.")
        conn.execute(
            "DELETE FROM account_sessions WHERE token_hash IN "
            "(SELECT token_hash FROM account_sessions WHERE expires_at <= ? ORDER BY expires_at LIMIT 32)",
            (now,),
        )
        conn.execute(
            "INSERT INTO account_sessions (token_hash, account_id, credential_version, expires_at) VALUES (?, ?, ?, ?)",
            (digest, account["account_id"], row["credential_version"], now + age),
        )

    _write(db_path, insert)
    return token


def resolve_session(db_path: Path | str | None, token: str) -> dict[str, str | int] | None:
    """Resolve unexpired, unrevoked session credentials to their current account."""
    digest = _token_hash(token)
    if digest is None:
        return None
    with closing(get_connection(db_path)) as conn:
        row = conn.execute(
            """
            SELECT a.account_id, a.role, a.email, a.name, s.expires_at
            FROM account_sessions s JOIN accounts a ON a.account_id = s.account_id
            WHERE s.token_hash = ? AND s.expires_at > ? AND s.credential_version = a.credential_version
            """,
            (digest, int(time.time())),
        ).fetchone()
    return dict(row) if row is not None else None


def revoke_session(db_path: Path | str | None, token: str) -> None:
    """Invalidate the supplied session across all application workers."""
    digest = _token_hash(token)
    if digest is not None:
        _write(db_path, lambda conn: conn.execute("DELETE FROM account_sessions WHERE token_hash = ?", (digest,)))


def allow_rate(db_path: Path | str | None, scope: str, identity: str, limit: int, window: int) -> bool:
    """Atomically reserve an attempt in the durable fixed-window rate limit."""
    if limit <= 0 or window <= 0:
        raise ValueError("Invalid rate limit.")
    key = hashlib.sha256(f"{scope}\0{identity}".encode()).hexdigest()

    def reserve(conn: sqlite3.Connection) -> bool:
        now = int(time.time())
        row = conn.execute(
            "SELECT count, expires_at FROM account_rate_limits WHERE limit_key = ?", (key,),
        ).fetchone()
        if row is not None and row["expires_at"] > now:
            if row["count"] >= limit:
                return False
            conn.execute("UPDATE account_rate_limits SET count = count + 1 WHERE limit_key = ?", (key,))
            return True
        conn.execute(
            "DELETE FROM account_rate_limits WHERE limit_key IN "
            "(SELECT limit_key FROM account_rate_limits WHERE expires_at <= ? ORDER BY expires_at LIMIT 32)",
            (now,),
        )
        conn.execute(
            "INSERT INTO account_rate_limits (limit_key, count, expires_at) VALUES (?, 1, ?) "
            "ON CONFLICT(limit_key) DO UPDATE SET count = 1, expires_at = excluded.expires_at",
            (key, now + window),
        )
        return True

    return _write(db_path, reserve)


def audit_security(action: str, status: str) -> None:
    """Log only known event labels, with no identity or request data."""
    if action not in _AUDIT_ACTIONS or status not in _AUDIT_STATUSES:
        raise ValueError("Unknown security audit event.")
    _AUDIT_LOG.info("security action=%s status=%s", action, status)


def main() -> None:
    parser = argparse.ArgumentParser(description="Manage a Kirana owner account using operator store access.")
    parser.add_argument("command", choices=("create-owner", "reset-owner-password"))
    parser.add_argument("email")
    parser.add_argument("--db-path", type=Path, default=None)
    args = parser.parse_args()
    try:
        with warnings.catch_warnings():
            warnings.simplefilter("error", GetPassWarning)
            password = getpass("Owner password: ")
            confirmation = getpass("Confirm owner password: ")
        if password != confirmation:
            raise AccountInputError("The passwords do not match.")
        with closing(get_connection(args.db_path)) as conn:
            init_schema(conn)
        if args.command == "create-owner":
            ensure_owner(args.db_path, args.email, password)
        else:
            reset_owner_password(args.db_path, args.email, password)
    except (AccountInputError, AccountExists, PersistenceError) as exc:
        parser.exit(1, f"Owner account operation failed. {exc}\n")
    except (OSError, EOFError, GetPassWarning, sqlite3.Error):
        parser.exit(1, "Owner account operation failed. Check store access and run from an interactive terminal.\n")
    print("Owner account created." if args.command == "create-owner" else "Owner password reset and sessions revoked.")


if __name__ == "__main__":
    main()
