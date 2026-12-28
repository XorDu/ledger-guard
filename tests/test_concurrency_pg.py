"""Multi-connection PostgreSQL concurrency tests for PostgresLedgerRepository."""

from __future__ import annotations

import os
import threading
from concurrent.futures import ThreadPoolExecutor
from uuid import uuid4

import pytest

from ledger_guard import (
    GENESIS_HASH,
    AccountType,
    Direction,
    IdempotencyConflictError,
    InsufficientFundsError,
    PostgresLedgerRepository,
    Posting,
    apply_migrations,
)

DATABASE_URL = os.environ.get("DATABASE_URL")
pytestmark = pytest.mark.skipif(not DATABASE_URL, reason="DATABASE_URL not set")


def _connect(schema_name: str):
    import psycopg

    # autocommit=True keeps conn.transaction() at top-level BEGIN/COMMIT instead of SAVEPOINTs
    # inside an implicit read transaction that could hold row locks and deadlock workers.
    return psycopg.connect(DATABASE_URL, autocommit=True, options=f"-c search_path={schema_name}")


@pytest.fixture()
def concurrency_schema():
    import psycopg

    schema_name = f"test_concurrency_{uuid4().hex[:12]}"
    with psycopg.connect(DATABASE_URL, autocommit=True) as admin_conn:
        admin_conn.execute(f"CREATE SCHEMA {schema_name}")
        try:
            with _connect(schema_name) as setup_conn:
                apply_migrations(setup_conn)
            yield schema_name
        finally:
            admin_conn.execute(f"DROP SCHEMA IF EXISTS {schema_name} CASCADE")


def _seed_funded_cash(repo: PostgresLedgerRepository, amount_minor: int = 10_000) -> None:
    repo.create_account("3000-EQUITY", "Owner Equity", AccountType.EQUITY, "USD")
    repo.create_account("1000-CASH", "Cash", AccountType.ASSET, "USD", allow_overdraft=False)
    repo.create_account("5000-HOSTING", "Hosting Expense", AccountType.EXPENSE, "USD")
    p = [Posting("1000-CASH", Direction.DEBIT, amount_minor),
         Posting("3000-EQUITY", Direction.CREDIT, amount_minor)]
    repo.post_entry("seed-cash", "Initial funding", p)


def _spend_postings(a: int) -> list[Posting]:
    return [Posting("5000-HOSTING", Direction.DEBIT, a), Posting("1000-CASH", Direction.CREDIT, a)]


def test_concurrent_double_spend_allows_only_valid_withdrawals(concurrency_schema: str) -> None:
    with _connect(concurrency_schema) as conn:
        _seed_funded_cash(PostgresLedgerRepository(conn))
    workers = 8
    barrier = threading.Barrier(workers)

    def attempt_withdraw(idx: int):
        with _connect(concurrency_schema) as conn:
            repo = PostgresLedgerRepository(conn)
            barrier.wait(timeout=15)
            try:
                return ("ok", repo.post_entry(f"spend-{idx}", f"Tx {idx}", _spend_postings(4_000)))
            except InsufficientFundsError as exc:
                return ("insufficient", exc)

    with ThreadPoolExecutor(max_workers=workers) as pool:
        outcomes = list(pool.map(attempt_withdraw, range(workers)))
    successes = [p for s, p in outcomes if s == "ok"]
    rejections = [p for s, p in outcomes if s == "insufficient"]
    assert len(successes) == 2 and len(rejections) == 6
    assert all(
        e.account_code == "1000-CASH" and e.available_minor == 2_000 and e.required_minor == 4_000
        for e in rejections
    )
    with _connect(concurrency_schema) as conn:
        repo = PostgresLedgerRepository(conn)
        assert repo.get_account_balance("1000-CASH") == 2_000
        assert repo.get_account_balance("5000-HOSTING") == 8_000
        assert [e.sequence_num for e in repo.list_entries()] == [1, 2, 3]
        assert repo.verify_chain() == 3


def test_concurrent_idempotency_replay_and_conflict(concurrency_schema: str) -> None:
    with _connect(concurrency_schema) as conn:
        _seed_funded_cash(PostgresLedgerRepository(conn))
    replay_barrier = threading.Barrier(6)

    def replay_call(_idx: int):
        with _connect(concurrency_schema) as conn:
            repo = PostgresLedgerRepository(conn)
            replay_barrier.wait(timeout=15)
            return repo.post_entry("tx-idem-replay", "Idempotent spend", _spend_postings(5_000))

    with ThreadPoolExecutor(max_workers=6) as pool:
        replay_entries = list(pool.map(replay_call, range(6)))
    assert len({(e.sequence_num, e.entry_hash) for e in replay_entries}) == 1
    with _connect(concurrency_schema) as conn:
        repo = PostgresLedgerRepository(conn)
        assert len(repo.list_entries()) == 2 and repo.get_account_balance("1000-CASH") == 5_000

    amounts = [1_000, 1_000, 2_000, 2_000]
    conflict_barrier = threading.Barrier(len(amounts))

    def competing_call(amount: int):
        with _connect(concurrency_schema) as conn:
            repo = PostgresLedgerRepository(conn)
            conflict_barrier.wait(timeout=15)
            try:
                entry = repo.post_entry("tx-idem-conflict", "Competing", _spend_postings(amount))
                return ("ok", amount, entry)
            except IdempotencyConflictError:
                return ("conflict", amount, None)

    with ThreadPoolExecutor(max_workers=len(amounts)) as pool:
        outcomes = list(pool.map(competing_call, amounts))
    winners = [(amt, e) for s, amt, e in outcomes if s == "ok"]
    assert len(winners) == 2 and sum(1 for s, _, _ in outcomes if s == "conflict") == 2
    winning_amounts = {amt for amt, _ in winners}
    assert len(winning_amounts) == 1
    assert len({(e.sequence_num, e.entry_hash) for _, e in winners}) == 1
    with _connect(concurrency_schema) as conn:
        repo = PostgresLedgerRepository(conn)
        assert len(repo.list_entries()) == 3
        assert repo.get_account_balance("1000-CASH") == 5_000 - next(iter(winning_amounts))
        assert repo.verify_chain() == 3


def test_parallel_write_burst_preserves_hash_chain_and_sequence_continuity(
    concurrency_schema: str,
) -> None:
    with _connect(concurrency_schema) as conn:
        repo = PostgresLedgerRepository(conn)
        repo.create_account("3000-EQUITY", "Owner Equity", AccountType.EQUITY, "USD")
        repo.create_account("1000-CASH", "Cash", AccountType.ASSET, "USD")
    workers, writes_per_worker = 10, 2
    total_entries = workers * writes_per_worker
    barrier = threading.Barrier(workers)

    def burst_write(worker_id: int) -> list:
        posted = []
        with _connect(concurrency_schema) as conn:
            repo = PostgresLedgerRepository(conn)
            barrier.wait(timeout=15)
            for step in range(writes_per_worker):
                a = 100 + worker_id * 10 + step
                ps = [Posting("1000-CASH", Direction.DEBIT, a),
                      Posting("3000-EQUITY", Direction.CREDIT, a)]
                posted.append(repo.post_entry(f"burst-{worker_id}-{step}", "Burst", ps))
        return posted

    with ThreadPoolExecutor(max_workers=workers) as pool:
        results = list(pool.map(burst_write, range(workers)))
    assert sum(len(batch) for batch in results) == total_entries
    with _connect(concurrency_schema) as conn:
        repo = PostgresLedgerRepository(conn)
        entries = repo.list_entries()
        assert [e.sequence_num for e in entries] == list(range(1, total_entries + 1))
        assert entries[0].prev_hash == GENESIS_HASH
        assert len({e.prev_hash for e in entries}) == total_entries
        assert repo.verify_chain() == total_entries
