from __future__ import annotations

import os
from uuid import uuid4

import pytest

from ledger_guard import GENESIS_HASH, PostgresLedgerRepository, apply_migrations

DATABASE_URL = os.environ.get("DATABASE_URL")
pytestmark = pytest.mark.skipif(
    not DATABASE_URL,
    reason="DATABASE_URL not set; skipping PostgreSQL integration tests",
)


def _connect(schema_name: str):
    import psycopg

    return psycopg.connect(DATABASE_URL, autocommit=True, options=f"-c search_path={schema_name}")


@pytest.fixture()
def api_ctx():
    import psycopg
    from fastapi.testclient import TestClient

    from ledger_guard.api import create_app

    schema_name = f"test_api_{uuid4().hex[:12]}"
    with psycopg.connect(DATABASE_URL, autocommit=True) as admin_conn:
        admin_conn.execute(f"CREATE SCHEMA {schema_name}")
        try:
            with _connect(schema_name) as setup_conn:
                apply_migrations(setup_conn)

            def repo_dep():
                with _connect(schema_name) as conn:
                    yield PostgresLedgerRepository(conn)

            with TestClient(create_app(repo_dependency=repo_dep)) as client:
                yield client, admin_conn, schema_name
        finally:
            admin_conn.execute(f"DROP SCHEMA IF EXISTS {schema_name} CASCADE")


def _create_account(client, code: str, name: str, account_type: str, allow_overdraft: bool = True):
    return client.post(
        "/accounts",
        json={
            "code": code,
            "name": name,
            "account_type": account_type,
            "currency": "USD",
            "allow_overdraft": allow_overdraft,
        },
    )


def _seed_accounts(client) -> None:
    assert _create_account(client, "3000-EQUITY", "Owner Equity", "EQUITY").status_code == 201
    cash_response = _create_account(client, "1000-CASH", "Cash", "ASSET", allow_overdraft=False)
    assert cash_response.status_code == 201
    assert _create_account(client, "5000-HOSTING", "Hosting Expense", "EXPENSE").status_code == 201


def _entry_payload(
    description: str,
    debit: tuple[str, object],
    credit: tuple[str, object],
    **extra,
) -> dict:
    return {
        "description": description,
        "postings": [
            {"account_code": debit[0], "direction": "DEBIT", "amount_minor": debit[1]},
            {"account_code": credit[0], "direction": "CREDIT", "amount_minor": credit[1]},
        ],
        **extra,
    }


def _post_entry(client, payload: dict, idempotency_key: str | None = None):
    headers = {"Idempotency-Key": idempotency_key} if idempotency_key is not None else None
    return client.post("/entries", json=payload, headers=headers)


def test_health_and_account_lifecycle(api_ctx) -> None:
    client, _, _ = api_ctx

    health = client.get("/health")
    assert health.status_code == 200
    assert health.json() == {"status": "ok"}

    created = _create_account(client, "1000-CASH", "Cash", "ASSET")
    assert created.status_code == 201
    expected_account = {
        "code": "1000-CASH",
        "name": "Cash",
        "account_type": "ASSET",
        "currency": "USD",
        "allow_overdraft": True,
    }
    assert created.json() == expected_account

    duplicate = _create_account(client, "1000-CASH", "Cash Copy", "ASSET")
    assert duplicate.status_code == 409

    bad_account_payload = {
        "code": "1010-BANK",
        "name": "Bank",
        "account_type": "ASSET",
        "currency": "USD",
        "allow_overdraft": "true",
    }
    assert client.post("/accounts", json=bad_account_payload).status_code == 422

    listed = client.get("/accounts")
    assert listed.status_code == 200
    assert listed.json() == [expected_account]

    detail = client.get("/accounts/1000-CASH")
    assert detail.status_code == 200
    assert detail.json()["balance_minor"] == 0

    assert client.get("/accounts/9999-MISSING").status_code == 404


def test_post_entry_idempotency_replay_and_conflict(api_ctx) -> None:
    client, _, _ = api_ctx
    _seed_accounts(client)
    payload = _entry_payload("Initial deposit", ("1000-CASH", 5000), ("3000-EQUITY", 5000))

    first = _post_entry(client, payload, "tx-api-001")
    assert first.status_code == 201
    entry_body = first.json()
    assert entry_body["sequence_num"] == 1
    assert entry_body["prev_hash"] == GENESIS_HASH
    assert entry_body["idempotency_key"] == "tx-api-001"

    replayed = _post_entry(client, payload, "tx-api-001")
    assert replayed.status_code == 201
    assert replayed.json() == entry_body

    conflict_payload = _entry_payload("Initial deposit", ("1000-CASH", 5001), ("3000-EQUITY", 5001))
    assert _post_entry(client, conflict_payload, "tx-api-001").status_code == 409

    fetched = client.get("/entries/tx-api-001")
    assert fetched.status_code == 200
    assert fetched.json() == entry_body
    assert client.get("/entries/missing-key").status_code == 404
    assert client.get("/accounts/1000-CASH").json()["balance_minor"] == 5000


def test_post_entry_validation_errors(api_ctx) -> None:
    client, _, _ = api_ctx
    _seed_accounts(client)

    for bad_amount in (100.5, True):
        bad_payload = _entry_payload("Bad amount", ("1000-CASH", bad_amount), ("3000-EQUITY", 100))
        response = _post_entry(client, bad_payload, f"tx-bad-{type(bad_amount).__name__}")
        assert response.status_code == 422

    unbalanced = _entry_payload("Unbalanced", ("1000-CASH", 200), ("3000-EQUITY", 199))
    assert _post_entry(client, unbalanced, "tx-unbalanced").status_code == 422

    mismatch = _entry_payload(
        "Mismatch",
        ("1000-CASH", 100),
        ("3000-EQUITY", 100),
        idempotency_key="body-key",
    )
    assert _post_entry(client, mismatch, "header-key").status_code == 422

    missing_key = _entry_payload("Missing key", ("1000-CASH", 100), ("3000-EQUITY", 100))
    assert _post_entry(client, missing_key).status_code == 422

    unknown_account = _entry_payload("Unknown account", ("9999-MISSING", 100), ("1000-CASH", 100))
    assert _post_entry(client, unknown_account, "tx-missing-acct").status_code == 404


def test_overdraft_rejection_and_trial_balance(api_ctx) -> None:
    client, _, _ = api_ctx
    _seed_accounts(client)

    deposit_payload = _entry_payload(
        "Capital deposit",
        ("1000-CASH", 10_000),
        ("3000-EQUITY", 10_000),
        idempotency_key="tx-body-key",
    )
    assert _post_entry(client, deposit_payload).status_code == 201

    spend_payload = _entry_payload(
        "Overdraw attempt",
        ("5000-HOSTING", 10_001),
        ("1000-CASH", 10_001),
    )
    overdraft = _post_entry(client, spend_payload, "tx-overdraft")
    assert overdraft.status_code == 409
    overdraft_body = overdraft.json()
    assert overdraft_body["account_code"] == "1000-CASH"
    assert overdraft_body["available_minor"] == 10_000
    assert overdraft_body["required_minor"] == 10_001

    trial_balance_response = client.get("/trial-balance")
    assert trial_balance_response.status_code == 200
    trial_balance = trial_balance_response.json()
    assert trial_balance["balanced"] is True
    assert trial_balance["total_debits_minor"] == 10_000
    assert trial_balance["total_credits_minor"] == 10_000
    balances_by_code = {
        line["account_code"]: line["balance_minor"] for line in trial_balance["accounts"]
    }
    assert balances_by_code == {
        "1000-CASH": 10_000,
        "3000-EQUITY": 10_000,
        "5000-HOSTING": 0,
    }

    entries_response = client.get("/entries")
    assert entries_response.status_code == 200
    assert [entry["idempotency_key"] for entry in entries_response.json()] == ["tx-body-key"]


def test_audit_verify_chain_valid_and_tampered(api_ctx) -> None:
    client, admin_conn, schema_name = api_ctx
    _seed_accounts(client)

    first_entry = _post_entry(
        client,
        _entry_payload("Opening funding", ("1000-CASH", 8_000), ("3000-EQUITY", 8_000)),
        "tx-audit-1",
    )
    second_entry = _post_entry(
        client,
        _entry_payload("Hosting invoice", ("5000-HOSTING", 2_500), ("1000-CASH", 2_500)),
        "tx-audit-2",
    )
    assert first_entry.status_code == 201
    assert second_entry.status_code == 201

    valid_response = client.get("/audit/verify-chain")
    assert valid_response.status_code == 200
    assert valid_response.json() == {
        "valid": True,
        "entry_count": 2,
        "head_sequence_num": 2,
        "head_hash": second_entry.json()["entry_hash"],
        "broken_sequence_num": None,
        "error": None,
    }

    table = f"{schema_name}.journal_entries"
    admin_conn.execute(f"ALTER TABLE {table} DISABLE TRIGGER trg_journal_entries_append_only")
    try:
        admin_conn.execute(f"UPDATE {table} SET description = 'Tampered' WHERE sequence_num = 2")
    finally:
        admin_conn.execute(f"ALTER TABLE {table} ENABLE TRIGGER trg_journal_entries_append_only")

    tampered_response = client.get("/audit/verify-chain")
    assert tampered_response.status_code == 200
    tampered_body = tampered_response.json()
    assert tampered_body["valid"] is False
    assert tampered_body["entry_count"] == 2
    assert tampered_body["head_sequence_num"] == 2
    assert tampered_body["head_hash"] == second_entry.json()["entry_hash"]
    assert tampered_body["broken_sequence_num"] == 2
    assert bool(tampered_body["error"])
