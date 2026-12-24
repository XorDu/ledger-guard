"""Integration tests for PostgreSQL 16 append-only schema and constraints."""

from __future__ import annotations

import os
from pathlib import Path
from uuid import uuid4

import pytest

from ledger_guard import Direction, Posting, build_entry

DATABASE_URL = os.environ.get("DATABASE_URL")
MIGRATION_PATH = Path(__file__).resolve().parent.parent / "migrations" / "001_initial_schema.sql"

pytestmark = pytest.mark.skipif(
    not DATABASE_URL,
    reason="DATABASE_URL not set; skipping PostgreSQL integration tests",
)


@pytest.fixture()
def pg_conn():
    import psycopg

    schema_name = f"test_ledger_{uuid4().hex[:12]}"
    sql = MIGRATION_PATH.read_text(encoding="utf-8")

    with psycopg.connect(DATABASE_URL, autocommit=False) as conn:
        with conn.cursor() as cur:
            cur.execute(f"CREATE SCHEMA {schema_name}")
            cur.execute(f"SET search_path TO {schema_name}")
            cur.execute(sql)
        try:
            yield conn
        finally:
            conn.rollback()


def _seed_entry(conn) -> tuple[int, str]:
    entry = build_entry(
        sequence_num=1,
        idempotency_key="idem-seed-001",
        posted_at="2026-12-24T10:00:00Z",
        description="Seed capital deposit",
        postings=[
            Posting("1000-CASH", Direction.DEBIT, 5000),
            Posting("3000-EQUITY", Direction.CREDIT, 5000),
        ],
    )
    with conn.cursor() as cur:
        cur.execute(
            """
            INSERT INTO accounts (code, name, account_type, currency)
            VALUES ('1000-CASH', 'Cash', 'ASSET', 'USD'),
                   ('3000-EQUITY', 'Owner Equity', 'EQUITY', 'USD')
            """
        )
        cur.execute(
            """
            INSERT INTO journal_entries (idempotency_key, description, prev_hash, entry_hash)
            VALUES (%s, %s, %s, %s)
            RETURNING sequence_num
            """,
            (entry.idempotency_key, entry.description, entry.prev_hash, entry.entry_hash),
        )
        seq = cur.fetchone()[0]
        for posting in entry.postings:
            cur.execute(
                """
                INSERT INTO ledger_lines (entry_sequence, account_code, direction, amount_minor)
                VALUES (%s, %s, %s, %s)
                """,
                (seq, posting.account_code, posting.direction.value, posting.amount_minor),
            )
    return seq, entry.idempotency_key


def test_amount_minor_check_rejects_non_positive(pg_conn) -> None:
    import psycopg

    seq, _ = _seed_entry(pg_conn)
    for bad_amount in (0, -50):
        with pytest.raises(psycopg.errors.CheckViolation):
            with pg_conn.transaction():
                pg_conn.execute(
                    """
                    INSERT INTO ledger_lines (entry_sequence, account_code, direction, amount_minor)
                    VALUES (%s, '1000-CASH', 'DEBIT', %s)
                    """,
                    (seq, bad_amount),
                )


def test_duplicate_idempotency_key_rejected(pg_conn) -> None:
    import psycopg

    _, idem_key = _seed_entry(pg_conn)
    with pytest.raises(psycopg.errors.UniqueViolation):
        with pg_conn.transaction():
            pg_conn.execute(
                """
                INSERT INTO journal_entries (idempotency_key, description, prev_hash, entry_hash)
                VALUES (%s, 'Duplicate', %s, %s)
                """,
                (idem_key, "1" * 64, "2" * 64),
            )


def test_journal_entries_blocks_update_and_delete(pg_conn) -> None:
    import psycopg

    seq, _ = _seed_entry(pg_conn)
    with pytest.raises(psycopg.errors.RaiseException, match="ledger tables are append-only"):
        with pg_conn.transaction():
            pg_conn.execute(
                "UPDATE journal_entries SET description = 'Tampered' WHERE sequence_num = %s",
                (seq,),
            )

    with pytest.raises(psycopg.errors.RaiseException, match="ledger tables are append-only"):
        with pg_conn.transaction():
            pg_conn.execute("DELETE FROM journal_entries WHERE sequence_num = %s", (seq,))


def test_ledger_lines_blocks_update_and_delete(pg_conn) -> None:
    import psycopg

    seq, _ = _seed_entry(pg_conn)
    with pytest.raises(psycopg.errors.RaiseException, match="ledger tables are append-only"):
        with pg_conn.transaction():
            pg_conn.execute(
                "UPDATE ledger_lines SET amount_minor = 9999 WHERE entry_sequence = %s",
                (seq,),
            )

    with pytest.raises(psycopg.errors.RaiseException, match="ledger tables are append-only"):
        with pg_conn.transaction():
            pg_conn.execute("DELETE FROM ledger_lines WHERE entry_sequence = %s", (seq,))
