import logging
import os
import sqlite3
import uuid
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from urllib.parse import urlsplit

import pytest

from kirana.db import get_connection, init_schema


@pytest.fixture
def account_db(tmp_path):
    path = tmp_path / "accounts.db"
    with closing(get_connection(path)) as conn:
        init_schema(conn)
    return path


def test_accounts_register_authenticate_and_keep_owner_role_separate(account_db):
    from kirana import accounts

    password = "customer demo passphrase"
    customer = accounts.register_customer(account_db, " Alice@example.test ", password, "Alice")
    owner = accounts.ensure_owner(account_db, "owner@example.test", password)

    assert customer["role"] == "customer"
    assert owner["role"] == "owner"
    assert accounts.authenticate(account_db, "ALICE@example.test", password, "customer") == customer
    assert accounts.authenticate(account_db, customer["email"], password, "owner") is None
    assert accounts.authenticate(account_db, owner["email"], password, "customer") is None
    assert accounts.authenticate(account_db, customer["email"], "invalid", "customer") is None
    assert accounts.authenticate(account_db, "missing@example.test", password, "customer") is None
    with pytest.raises(accounts.AccountExists):
        accounts.register_customer(account_db, "alice@example.test", password)
    with pytest.raises(accounts.AccountExists):
        accounts.ensure_owner(account_db, customer["email"], password)
    with pytest.raises(accounts.AccountInputError):
        accounts.register_customer(account_db, "other@example.test", "short password"[:4])

    with closing(get_connection(account_db)) as conn:
        rows = conn.execute("SELECT email, password_hash FROM accounts ORDER BY email").fetchall()
        assert password not in str([dict(row) for row in rows])
        assert len({row["password_hash"] for row in rows}) == 2
        assert all(row["password_hash"].startswith("scrypt-v1$") for row in rows)
        assert conn.execute(
            "SELECT name FROM customers WHERE customer_id = ?", (customer["account_id"],)
        ).fetchone()["name"] == "Alice"


def test_session_tokens_are_hashed_revocable_and_expire(account_db, monkeypatch):
    from kirana import accounts

    monkeypatch.setattr(accounts.time, "time", lambda: 10_000)
    customer = accounts.register_customer(account_db, "alice@example.test", "customer passphrase")
    token = accounts.issue_session(account_db, customer, max_age=30)
    other_token = accounts.issue_session(account_db, customer, max_age=30)
    assert token != other_token
    assert accounts.resolve_session(account_db, token)["account_id"] == customer["account_id"]
    assert accounts.resolve_session(account_db, token)["expires_at"] == 10_030
    with closing(get_connection(account_db)) as conn:
        stored = [row["token_hash"] for row in conn.execute("SELECT token_hash FROM account_sessions")]
    assert token not in stored and other_token not in stored

    accounts.revoke_session(account_db, token)
    assert accounts.resolve_session(account_db, token) is None
    assert accounts.resolve_session(account_db, other_token) is not None
    monkeypatch.setattr(accounts.time, "time", lambda: 10_030)
    assert accounts.resolve_session(account_db, other_token) is None


def test_owner_password_reset_revokes_every_session_and_rejects_in_flight_old_login(account_db):
    from kirana import accounts

    current_password = "original owner passphrase"
    new_password = "rotated owner passphrase"
    owner = accounts.ensure_owner(account_db, "owner@example.test", current_password)
    customer = accounts.register_customer(account_db, "shopper@example.test", "customer passphrase")
    owner_sessions = [accounts.issue_session(account_db, owner) for _ in range(2)]
    customer_session = accounts.issue_session(account_db, customer)
    old_login = accounts.authenticate(account_db, owner["email"], current_password, "owner")
    assert old_login is not None

    accounts.reset_owner_password(account_db, " OWNER@example.test ", new_password)

    assert all(accounts.resolve_session(account_db, token) is None for token in owner_sessions)
    assert accounts.resolve_session(account_db, customer_session)["account_id"] == customer["account_id"]
    assert accounts.authenticate(account_db, owner["email"], current_password, "owner") is None
    with pytest.raises(accounts.AccountInputError):
        accounts.issue_session(account_db, old_login)
    with pytest.raises(accounts.AccountInputError):
        accounts.reset_owner_password(account_db, customer["email"], new_password)
    assert accounts.authenticate(account_db, customer["email"], new_password, "owner") is None
    fresh_login = accounts.authenticate(account_db, owner["email"], new_password, "owner")
    assert fresh_login is not None and fresh_login["account_id"] == owner["account_id"]
    token = accounts.issue_session(account_db, fresh_login)
    assert accounts.resolve_session(account_db, token)["role"] == "owner"


def test_rate_limit_is_atomic_and_persists_its_window(account_db, monkeypatch):
    from kirana import accounts

    monkeypatch.setattr(accounts.time, "time", lambda: 10_000)
    with ThreadPoolExecutor(max_workers=4) as pool:
        results = list(pool.map(lambda _: accounts.allow_rate(account_db, "login", "test", 2, 60), range(4)))
    assert sum(results) == 2
    assert accounts.allow_rate(account_db, "login", "other", 2, 60)
    assert accounts.allow_rate(account_db, "chat", "test", 2, 60)
    assert not accounts.allow_rate(account_db, "login", "test", 2, 60)
    monkeypatch.setattr(accounts.time, "time", lambda: 10_060)
    assert accounts.allow_rate(account_db, "login", "test", 2, 60)


def test_security_audit_accepts_only_known_actions_and_statuses(caplog):
    from kirana import accounts

    with caplog.at_level(logging.INFO):
        accounts.audit_security("login", "denied")
    assert "security action=login status=denied" in caplog.text
    with pytest.raises(ValueError):
        accounts.audit_security("test@example.invalid", "denied")
    assert "test@example.invalid" not in caplog.text


def test_seed_reset_refuses_a_store_with_accounts(tmp_path):
    from kirana import accounts
    from kirana.db import seed_database

    path = seed_database(tmp_path / "kirana.db")
    owner = accounts.ensure_owner(path, "owner@example.test", "legitimate passphrase")
    customer = accounts.register_customer(path, "alice@example.test", "customer passphrase")
    customer_session = accounts.issue_session(path, customer)
    owner_session = accounts.issue_session(path, owner)
    with pytest.raises(RuntimeError, match="separate local database"):
        seed_database(path, reset=True)
    assert accounts.resolve_session(path, customer_session)["account_id"] == customer["account_id"]
    assert accounts.resolve_session(path, owner_session)["account_id"] == owner["account_id"]


def test_existing_schema_survives_account_migration(account_db):
    from kirana import accounts

    with closing(sqlite3.connect(account_db)) as conn:
        conn.executescript("""
           DROP TABLE account_sessions;
           DROP TABLE accounts;
           DROP TABLE account_rate_limits;
           DROP TABLE customer_portal_state;
           INSERT INTO customers VALUES ('legacy', 'Legacy', '');
        """)
    with closing(get_connection(account_db)) as conn:
        init_schema(conn)
        assert conn.execute("SELECT name FROM customers WHERE customer_id = 'legacy'").fetchone()["name"] == "Legacy"
    assert accounts.register_customer(account_db, "new@example.test", "new user passphrase")["account_id"] != "legacy"


@pytest.mark.skipif(not os.environ.get("FIRESTORE_EMULATOR_HOST"), reason="requires a localhost Firestore emulator")
def test_firestore_accounts_persist_and_source_sessions_do_not_migrate(account_db, monkeypatch):
    from kirana import accounts
    from kirana.firestore_db import _store
    from kirana.import_cloud import import_store

    address = urlsplit(f"http://{os.environ['FIRESTORE_EMULATOR_HOST']}")
    if address.hostname not in {"127.0.0.1", "localhost", "::1"}:
        pytest.fail("This test only targets localhost Firestore.")
    monkeypatch.setenv("KIRANA_BACKEND", "sqlite")
    password = "test account passphrase"
    source_customer = accounts.register_customer(account_db, "test@example.test", password)
    source_owner = accounts.ensure_owner(account_db, "owner@example.test", "owner original passphrase")
    source_token = accounts.issue_session(account_db, source_customer)
    customer_id = source_customer["account_id"]
    assert accounts.allow_rate(account_db, "login", "test", 1, 300)
    with closing(get_connection(account_db)) as conn:
        conn.execute(
            "INSERT INTO customer_portal_state VALUES (?, ?, 1)", (customer_id, "{}"),
        )
        conn.execute(
            "INSERT INTO customer_checkout_requests VALUES (?, ?, ?, ?)",
            ("source-request", customer_id, "test-retry-key", 2_100_000_000),
        )

    monkeypatch.setenv("KIRANA_BACKEND", "firestore")
    monkeypatch.setenv("GOOGLE_CLOUD_PROJECT", "demo-kirana")
    monkeypatch.setenv("KIRANA_FIRESTORE_STORE", f"identity-test-{uuid.uuid4().hex}")
    monkeypatch.setenv("KIRANA_PHOTO_BUCKET", "unused-by-this-test")
    monkeypatch.delenv("KIRANA_FIRESTORE_DATABASE", raising=False)
    counts = import_store(account_db, apply=True)
    assert counts["accounts"] == 2 and counts["customer_portal_state"] == 1
    with closing(get_connection()) as conn:
        assert conn.execute("SELECT count(*) FROM customer_checkout_requests").fetchone()[0] == 0
    assert accounts.resolve_session(None, source_token) is None
    assert accounts.allow_rate(None, "login", "test", 1, 300)
    customer = accounts.authenticate(None, "test@example.test", password, "customer")
    assert customer == source_customer
    token = accounts.issue_session(None, customer)
    _store.cache_clear()
    assert accounts.resolve_session(None, token)["account_id"] == customer_id
    assert not accounts.allow_rate(None, "login", "test", 1, 300)
    accounts.revoke_session(None, token)
    _store.cache_clear()
    assert accounts.resolve_session(None, token) is None
    owner_cookie = accounts.issue_session(None, source_owner)
    accounts.reset_owner_password(None, source_owner["email"], "owner rotated passphrase")
    _store.cache_clear()
    assert accounts.resolve_session(None, owner_cookie) is None
    assert accounts.authenticate(None, source_owner["email"], "owner original passphrase", "owner") is None
    assert accounts.authenticate(None, source_owner["email"], "owner rotated passphrase", "owner")
