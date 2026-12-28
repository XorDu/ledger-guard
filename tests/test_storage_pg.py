"""Integration tests for PostgresLedgerRepository on PostgreSQL 16."""

from __future__ import annotations

import os
from datetime import UTC, datetime, timedelta, timezone
from uuid import uuid4

import pytest

from ledger_guard import (
    GENESIS_HASH,
    Account,
    AccountNotFoundError,
    AccountType,
    Direction,
    DuplicateAccountError,
    IdempotencyConflictError,
    PostgresLedgerRepository,
    Posting,
    UnbalancedEntryError,
    apply_migrations,
)

DATABASE_URL = os.environ.get("DATABASE_URL")

pytestmark = pytest.mark.skipif(
    not DATABASE_URL,
    reason="DATABASE_URL not set; skipping PostgreSQL integration tests",
)


@pytest.fixture()
def pg_conn():
    import psycopg

    schema_name = f"test_storage_{uuid4().hex[:12]}"
    with psycopg.connect(DATABASE_URL, autocommit=False) as conn:
        with conn.cursor() as cur:
            cur.execute(f"CREATE SCHEMA {schema_name}")
            cur.execute(f"SET search_path TO {schema_name}")
        apply_migrations(conn)
        try:
            yield conn
        finally:
            conn.rollback()


def _seed_accounts(repo: PostgresLedgerRepository) -> None:
    repo.create_account("3000-EQUITY", "Owner Equity", AccountType.EQUITY, "USD")
    repo.create_account("1000-CASH", "Cash", AccountType.ASSET, "USD")
    repo.create_account("5000-HOSTING", "Hosting Expense", AccountType.EXPENSE, "USD")
    repo.create_account("2000-TAX-PAYABLE", "Sales Tax Payable", AccountType.LIABILITY, "USD")


def test_apply_migrations_returns_sorted_files_and_is_idempotent(pg_conn) -> None:
    applied = apply_migrations(pg_conn)
    assert applied == [
        "001_initial_schema.sql",
        "002_chain_head.sql",
        "003_account_overdraft_policy.sql",
    ]

    with pg_conn.cursor() as cur:
        cur.execute("SELECT id, last_sequence_num, last_entry_hash FROM ledger_chain_head")
        rows = cur.fetchall()
    assert rows == [(1, 0, GENESIS_HASH)]


def test_account_create_get_list_and_duplicate(pg_conn) -> None:
    repo = PostgresLedgerRepository(pg_conn)
    assert repo.get_account("1000-CASH") is None
    assert repo.list_accounts() == []

    equity = repo.create_account("3000-EQUITY", "Owner Equity", AccountType.EQUITY, "usd")
    cash = repo.create_account("1000-CASH", "Cash", AccountType.ASSET, "USD")

    assert equity == Account("3000-EQUITY", "Owner Equity", AccountType.EQUITY, "USD")
    assert repo.get_account("1000-CASH") == cash
    assert repo.list_accounts() == [cash, equity]

    with pytest.raises(DuplicateAccountError):
        repo.create_account("1000-CASH", "Duplicate Cash", AccountType.ASSET, "USD")


def test_verify_chain_empty_and_multi_entry_chain(pg_conn) -> None:
    repo = PostgresLedgerRepository(pg_conn)
    assert repo.verify_chain() == 0
    _seed_accounts(repo)

    e1 = repo.post_entry(
        idempotency_key="tx-001",
        description="Initial capital deposit",
        postings=[
            Posting("1000-CASH", Direction.DEBIT, 10000),
            Posting("3000-EQUITY", Direction.CREDIT, 10000),
        ],
        posted_at=datetime(2026, 12, 25, 10, 0, 0, 123456, tzinfo=timezone(timedelta(hours=2))),
    )
    e2 = repo.post_entry(
        idempotency_key="tx-002",
        description="Hosting expense with tax",
        postings=[
            Posting("5000-HOSTING", Direction.DEBIT, 2000),
            Posting("2000-TAX-PAYABLE", Direction.CREDIT, 300),
            Posting("1000-CASH", Direction.CREDIT, 1700),
        ],
        posted_at=datetime(2026, 12, 25, 9, 0, 0, 654321, tzinfo=UTC),
    )

    assert e1.sequence_num == 1
    assert e1.prev_hash == GENESIS_HASH
    assert e1.posted_at == "2026-12-25T08:00:00.123456Z"
    assert e2.sequence_num == 2
    assert e2.prev_hash == e1.entry_hash

    assert repo.verify_chain() == 2
    assert repo.get_entry_by_idempotency_key("missing") is None
    assert repo.get_entry_by_idempotency_key("tx-002") == e2


def test_idempotent_replay_and_conflict(pg_conn) -> None:
    repo = PostgresLedgerRepository(pg_conn)
    _seed_accounts(repo)

    postings = [
        Posting("1000-CASH", Direction.DEBIT, 5000),
        Posting("3000-EQUITY", Direction.CREDIT, 5000),
    ]
    first = repo.post_entry(
        idempotency_key="tx-idem",
        description="Capital contribution",
        postings=postings,
        posted_at="2026-12-25T10:00:00Z",
    )
    replayed = repo.post_entry(
        idempotency_key="tx-idem",
        description="Capital contribution",
        postings=postings,
        posted_at="2026-12-25T11:00:00Z",
    )
    assert replayed == first
    assert len(repo.list_entries()) == 1
    assert repo.verify_chain() == 1

    with pytest.raises(IdempotencyConflictError):
        repo.post_entry(
            idempotency_key="tx-idem",
            description="Altered description",
            postings=postings,
            posted_at="2026-12-25T10:00:00Z",
        )

    with pytest.raises(IdempotencyConflictError):
        repo.post_entry(
            idempotency_key="tx-idem",
            description="Capital contribution",
            postings=[
                Posting("1000-CASH", Direction.DEBIT, 5001),
                Posting("3000-EQUITY", Direction.CREDIT, 5001),
            ],
            posted_at="2026-12-25T10:00:00Z",
        )


def test_failed_entries_leave_no_sequence_gap(pg_conn) -> None:
    repo = PostgresLedgerRepository(pg_conn)
    _seed_accounts(repo)

    e1 = repo.post_entry(
        idempotency_key="tx-ok-1",
        description="Opening deposit",
        postings=[
            Posting("1000-CASH", Direction.DEBIT, 4000),
            Posting("3000-EQUITY", Direction.CREDIT, 4000),
        ],
        posted_at="2026-12-25T10:00:00Z",
    )

    with pytest.raises(AccountNotFoundError):
        repo.post_entry(
            idempotency_key="tx-missing-acct",
            description="Unknown account",
            postings=[
                Posting("9999-MISSING", Direction.DEBIT, 100),
                Posting("1000-CASH", Direction.CREDIT, 100),
            ],
            posted_at="2026-12-25T10:01:00Z",
        )

    with pytest.raises(UnbalancedEntryError):
        repo.post_entry(
            idempotency_key="tx-unbalanced",
            description="Unbalanced entry",
            postings=[
                Posting("5000-HOSTING", Direction.DEBIT, 200),
                Posting("1000-CASH", Direction.CREDIT, 199),
            ],
            posted_at="2026-12-25T10:02:00Z",
        )

    e2 = repo.post_entry(
        idempotency_key="tx-ok-2",
        description="Second valid entry",
        postings=[
            Posting("5000-HOSTING", Direction.DEBIT, 1000),
            Posting("1000-CASH", Direction.CREDIT, 1000),
        ],
        posted_at="2026-12-25T10:03:00Z",
    )

    assert e2.sequence_num == 2
    assert e2.prev_hash == e1.entry_hash
    assert repo.verify_chain() == 2


def test_list_entries_preserves_posting_order(pg_conn) -> None:
    repo = PostgresLedgerRepository(pg_conn)
    _seed_accounts(repo)

    expected_postings = (
        Posting("5000-HOSTING", Direction.DEBIT, 1200),
        Posting("2000-TAX-PAYABLE", Direction.CREDIT, 200),
        Posting("1000-CASH", Direction.CREDIT, 1000),
    )
    repo.post_entry(
        idempotency_key="tx-order",
        description="Multi-line posting order check",
        postings=expected_postings,
        posted_at="2026-12-25T10:00:00Z",
    )

    entries = repo.list_entries()
    assert len(entries) == 1
    assert entries[0].postings == expected_postings
    assert repo.verify_chain() == 1
