"""Unit tests for ledger-guard storage helpers without requiring PostgreSQL."""

from __future__ import annotations

from contextlib import nullcontext
from datetime import UTC, datetime, timedelta, timezone
from pathlib import Path

import pytest

from ledger_guard import (
    GENESIS_HASH,
    Account,
    AccountNotFoundError,
    AccountType,
    Direction,
    DuplicateAccountError,
    IdempotencyConflictError,
    InsufficientFundsError,
    LedgerError,
    PostgresLedgerRepository,
    Posting,
    TrialBalance,
    TrialBalanceLine,
    UnbalancedEntryError,
    apply_migrations,
    normalize_posted_at,
)


class _FakeUniqueViolation(Exception):
    sqlstate = "23505"


class _FakeCursor:
    def __init__(self, handler) -> None:
        self._handler = handler
        self._rows: list[tuple] = []

    def __enter__(self) -> _FakeCursor:
        return self

    def __exit__(self, *args) -> None:
        return None

    def execute(self, query: str, params=None) -> None:
        self._rows = list(self._handler(query, params) or [])

    def fetchone(self):
        return self._rows[0] if self._rows else None

    def fetchall(self):
        return list(self._rows)


class _FakeConn:
    def __init__(self, handler) -> None:
        self._handler = handler
        self.transaction_entries = 0

    def transaction(self):
        self.transaction_entries += 1
        return nullcontext()

    def cursor(self) -> _FakeCursor:
        return _FakeCursor(self._handler)


def test_normalize_posted_at_converts_aware_datetime_to_utc_microseconds() -> None:
    dt = datetime(2026, 12, 25, 13, 30, 5, 123400, tzinfo=timezone(timedelta(hours=-4)))
    assert normalize_posted_at(dt) == "2026-12-25T17:30:05.123400Z"


def test_normalize_posted_at_accepts_iso_string_with_offset_or_z() -> None:
    assert normalize_posted_at("2026-12-25T17:30:05Z") == "2026-12-25T17:30:05.000000Z"
    assert (
        normalize_posted_at("2026-12-25T19:30:05.5+02:00") == "2026-12-25T17:30:05.500000Z"
    )


def test_normalize_posted_at_defaults_to_current_utc() -> None:
    result = normalize_posted_at(None)
    assert result.endswith("Z")
    parsed = datetime.fromisoformat(result)
    assert parsed.tzinfo == UTC
    assert len(result.split(".")[1]) == 7  # 6 microsecond digits + 'Z'


@pytest.mark.parametrize(
    "bad_value",
    [
        datetime(2026, 12, 25, 17, 30, 5),
        "2026-12-25T17:30:05",
        "",
        "   ",
        "not-a-timestamp",
        12345,
    ],
)
def test_normalize_posted_at_rejects_naive_or_invalid_values(bad_value) -> None:
    with pytest.raises(LedgerError):
        normalize_posted_at(bad_value)


def test_apply_migrations_executes_sorted_sql_files_in_one_transaction(tmp_path: Path) -> None:
    (tmp_path / "002_second.sql").write_text("SELECT 2;", encoding="utf-8")
    (tmp_path / "001_first.sql").write_text("SELECT 1;", encoding="utf-8")
    (tmp_path / "notes.txt").write_text("ignored", encoding="utf-8")

    executed: list[str] = []
    conn = _FakeConn(lambda query, _params: executed.append(query))

    applied = apply_migrations(conn, migrations_dir=tmp_path)

    assert applied == ["001_first.sql", "002_second.sql"]
    assert executed == ["SELECT 1;", "SELECT 2;"]
    assert conn.transaction_entries == 1


@pytest.mark.parametrize(
    ("code", "name", "account_type", "currency"),
    [
        ("", "Cash", AccountType.ASSET, "USD"),
        ("   ", "Cash", AccountType.ASSET, "USD"),
        ("1000-CASH", "", AccountType.ASSET, "USD"),
        ("1000-CASH", "Cash", "ASSET", "USD"),
        ("1000-CASH", "Cash", AccountType.ASSET, "US"),
        ("1000-CASH", "Cash", AccountType.ASSET, "US1"),
        ("1000-CASH", "Cash", AccountType.ASSET, 123),
    ],
)
def test_create_account_validates_fields_before_hitting_db(
    code, name, account_type, currency
) -> None:
    called = False

    def handler(_query, _params):
        nonlocal called
        called = True

    repo = PostgresLedgerRepository(_FakeConn(handler))
    with pytest.raises(LedgerError):
        repo.create_account(code, name, account_type, currency)
    assert called is False


def test_create_account_normalizes_and_translates_unique_violation() -> None:
    seen: list[tuple] = []
    raise_dup = False

    def handler(_query, params):
        if raise_dup:
            raise _FakeUniqueViolation("duplicate key")
        seen.append(params)

    repo = PostgresLedgerRepository(_FakeConn(handler))
    acct = repo.create_account(" 1000-CASH ", " Cash ", AccountType.ASSET, " usd ")
    assert acct == Account("1000-CASH", "Cash", AccountType.ASSET, "USD")
    assert seen == [("1000-CASH", "Cash", "ASSET", "USD", True)]

    raise_dup = True
    with pytest.raises(DuplicateAccountError):
        repo.create_account("1000-CASH", "Cash", AccountType.ASSET, "USD")


def test_post_entry_validates_domain_invariants_before_locking_db() -> None:
    called = False

    def handler(_query, _params):
        nonlocal called
        called = True

    repo = PostgresLedgerRepository(_FakeConn(handler))
    with pytest.raises(UnbalancedEntryError):
        repo.post_entry(
            idempotency_key="tx-unbal",
            description="Unbalanced",
            postings=[
                Posting("1000-CASH", Direction.DEBIT, 100),
                Posting("3000-EQUITY", Direction.CREDIT, 99),
            ],
            posted_at="2026-12-25T10:00:00Z",
        )
    assert called is False


def test_post_entry_raises_when_chain_head_missing() -> None:
    repo = PostgresLedgerRepository(_FakeConn(lambda _query, _params: []))
    with pytest.raises(LedgerError, match="ledger_chain_head"):
        repo.post_entry(
            idempotency_key="tx-001",
            description="Deposit",
            postings=[
                Posting("1000-CASH", Direction.DEBIT, 100),
                Posting("3000-EQUITY", Direction.CREDIT, 100),
            ],
            posted_at="2026-12-25T10:00:00Z",
        )


def test_post_entry_missing_account_and_idempotency_conflict_and_replay() -> None:
    stored_header = None
    stored_lines: list[tuple] = []
    accounts = {"1000-CASH"}

    def handler(query: str, params):
        if "FROM ledger_chain_head" in query:
            return [(0, GENESIS_HASH)]
        if "FROM journal_entries" in query and "WHERE idempotency_key" in query:
            return [stored_header] if stored_header is not None else []
        if "FROM ledger_lines" in query and "WHERE entry_sequence" in query:
            return stored_lines
        if "FROM accounts" in query and "ANY(%s)" in query:
            return [(code, "ASSET", True) for code in params[0] if code in accounts]
        return []

    repo = PostgresLedgerRepository(_FakeConn(handler))
    postings = [
        Posting("1000-CASH", Direction.DEBIT, 500),
        Posting("3000-EQUITY", Direction.CREDIT, 500),
    ]
    with pytest.raises(AccountNotFoundError, match="3000-EQUITY"):
        repo.post_entry(
            idempotency_key="tx-001",
            description="Deposit",
            postings=postings,
            posted_at="2026-12-25T10:00:00Z",
        )

    stored_header = (
        1,
        "tx-001",
        "Deposit",
        datetime(2026, 12, 25, 10, 0, 0, tzinfo=UTC),
        GENESIS_HASH,
        "a" * 64,
    )
    stored_lines = [
        ("1000-CASH", "DEBIT", 500),
        ("3000-EQUITY", "CREDIT", 500),
    ]

    replayed = repo.post_entry(
        idempotency_key="tx-001",
        description="Deposit",
        postings=postings,
        posted_at="2026-12-25T12:00:00Z",
    )
    assert replayed.sequence_num == 1
    assert replayed.posted_at == "2026-12-25T10:00:00.000000Z"
    assert replayed.entry_hash == "a" * 64

    with pytest.raises(IdempotencyConflictError):
        repo.post_entry(
            idempotency_key="tx-001",
            description="Different description",
            postings=postings,
            posted_at="2026-12-25T10:00:00Z",
        )


def test_get_account_balance_respects_normal_sign_and_missing_account() -> None:
    balances = {
        "1000-CASH": ("ASSET", 750),
        "2000-PAYABLE": ("LIABILITY", -1200),
    }

    def handler(query: str, params):
        if "FROM accounts a" in query and "LEFT JOIN ledger_lines" in query:
            row = balances.get(params[0])
            return [row] if row is not None else []
        return []

    repo = PostgresLedgerRepository(_FakeConn(handler))
    assert repo.get_account_balance("1000-CASH") == 750
    assert repo.get_account_balance("2000-PAYABLE") == 1200
    with pytest.raises(AccountNotFoundError, match="9999-MISSING"):
        repo.get_account_balance("9999-MISSING")


def _make_overdraft_fake_handler(accounts, stored_entries, signed_balances, head):
    def handler(query: str, params):
        if "FROM ledger_chain_head" in query:
            return [head[0]]
        if "FROM journal_entries" in query and "WHERE idempotency_key" in query:
            entry = stored_entries.get(params[0])
            return [entry[0]] if entry is not None else []
        if "FROM ledger_lines" in query and "WHERE entry_sequence" in query:
            for header, lines in stored_entries.values():
                if header[0] == params[0]:
                    return lines
            return []
        if "FROM accounts" in query and "ANY(%s)" in query:
            return [(code, *accounts[code]) for code in params[0] if code in accounts]
        if "FROM ledger_lines" in query and "GROUP BY account_code" in query:
            return [
                (code, signed_balances[code]) for code in params[0] if code in signed_balances
            ]
        if "INSERT INTO journal_entries" in query:
            stored_entries[params[1]] = (
                (params[0], params[1], params[2], params[3], params[4], params[5]),
                [],
            )
            return []
        if "INSERT INTO ledger_lines" in query:
            for header, lines in stored_entries.values():
                if header[0] == params[0]:
                    lines.append((params[1], params[2], params[3]))
            return []
        if "UPDATE ledger_chain_head" in query:
            head[0] = (params[0], params[1])
            return []
        return []

    return handler


def test_post_entry_rejects_overdraft_without_advancing_chain_head() -> None:
    accounts = {
        "1000-CASH": ("ASSET", False),
        "5000-HOSTING": ("EXPENSE", True),
    }
    stored_entries: dict = {}
    head = [(1, "a" * 64)]
    repo = PostgresLedgerRepository(
        _FakeConn(_make_overdraft_fake_handler(accounts, stored_entries, {"1000-CASH": 500}, head))
    )

    with pytest.raises(InsufficientFundsError) as exc_info:
        repo.post_entry(
            idempotency_key="tx-overdraft",
            description="Too large payment",
            postings=[
                Posting("5000-HOSTING", Direction.DEBIT, 501),
                Posting("1000-CASH", Direction.CREDIT, 501),
            ],
            posted_at="2026-12-28T10:00:00Z",
        )
    assert exc_info.value.account_code == "1000-CASH"
    assert exc_info.value.available_minor == 500
    assert exc_info.value.required_minor == 501
    assert stored_entries == {}
    assert head == [(1, "a" * 64)]


def test_post_entry_allows_zero_balance_and_unrestricted_overdraft() -> None:
    accounts = {
        "1000-CASH": ("ASSET", False),
        "1010-CREDIT-LINE": ("ASSET", True),
        "5000-HOSTING": ("EXPENSE", True),
    }
    stored_entries: dict = {}
    signed_balances = {"1000-CASH": 500, "1010-CREDIT-LINE": 100}
    head = [(0, GENESIS_HASH)]
    queries: list[str] = []
    base_handler = _make_overdraft_fake_handler(accounts, stored_entries, signed_balances, head)

    def tracking_handler(query: str, params):
        queries.append(query)
        return base_handler(query, params)

    repo = PostgresLedgerRepository(_FakeConn(tracking_handler))
    exact = repo.post_entry(
        idempotency_key="tx-exact",
        description="Drain to zero",
        postings=[
            Posting("5000-HOSTING", Direction.DEBIT, 500),
            Posting("1000-CASH", Direction.CREDIT, 500),
        ],
        posted_at="2026-12-28T10:00:00Z",
    )
    assert exact.sequence_num == 1
    assert any("GROUP BY account_code" in q for q in queries)

    queries.clear()
    unrestricted = repo.post_entry(
        idempotency_key="tx-credit",
        description="Overdraft allowed",
        postings=[
            Posting("5000-HOSTING", Direction.DEBIT, 250),
            Posting("1010-CREDIT-LINE", Direction.CREDIT, 250),
        ],
        posted_at="2026-12-28T10:01:00Z",
    )
    assert unrestricted.sequence_num == 2
    assert not any("GROUP BY account_code" in q for q in queries)


def test_idempotent_replay_succeeds_when_restricted_account_is_at_zero() -> None:
    accounts = {
        "1000-CASH": ("ASSET", False),
        "5000-HOSTING": ("EXPENSE", True),
    }
    stored_entries = {
        "tx-exact": (
            (
                1,
                "tx-exact",
                "Drain to zero",
                datetime(2026, 12, 28, 10, 0, 0, tzinfo=UTC),
                GENESIS_HASH,
                "b" * 64,
            ),
            [
                ("5000-HOSTING", "DEBIT", 500),
                ("1000-CASH", "CREDIT", 500),
            ],
        )
    }
    head = [(1, "b" * 64)]
    repo = PostgresLedgerRepository(
        _FakeConn(_make_overdraft_fake_handler(accounts, stored_entries, {"1000-CASH": 0}, head))
    )

    replayed = repo.post_entry(
        idempotency_key="tx-exact",
        description="Drain to zero",
        postings=[
            Posting("5000-HOSTING", Direction.DEBIT, 500),
            Posting("1000-CASH", Direction.CREDIT, 500),
        ],
        posted_at="2026-12-28T11:00:00Z",
    )
    assert replayed.sequence_num == 1
    assert replayed.entry_hash == "b" * 64


def test_get_trial_balance_empty_ledger() -> None:
    repo = PostgresLedgerRepository(_FakeConn(lambda _query, _params: []))
    assert repo.get_trial_balance() == TrialBalance(
        accounts=(),
        total_debits_minor=0,
        total_credits_minor=0,
        balanced=True,
    )


def test_get_trial_balance_computes_normal_balances_and_totals() -> None:
    rows = [
        ("1000-CASH", "Cash", "ASSET", "USD", 10000, 1700),
        ("2000-TAX-PAYABLE", "Sales Tax Payable", "LIABILITY", "USD", 0, 300),
        ("3000-EQUITY", "Owner Equity", "EQUITY", "USD", 0, 10000),
        ("4000-REVENUE", "Revenue", "REVENUE", "USD", 0, 0),
        ("5000-HOSTING", "Hosting Expense", "EXPENSE", "USD", 2000, 0),
    ]

    def handler(query: str, _params):
        if "FROM accounts a" in query and "GROUP BY a.code" in query:
            return rows
        return []

    repo = PostgresLedgerRepository(_FakeConn(handler))
    result = repo.get_trial_balance()
    assert result == TrialBalance(
        accounts=(
            TrialBalanceLine("1000-CASH", "Cash", AccountType.ASSET, "USD", 10000, 1700, 8300),
            TrialBalanceLine(
                "2000-TAX-PAYABLE", "Sales Tax Payable", AccountType.LIABILITY, "USD", 0, 300, 300
            ),
            TrialBalanceLine(
                "3000-EQUITY", "Owner Equity", AccountType.EQUITY, "USD", 0, 10000, 10000
            ),
            TrialBalanceLine("4000-REVENUE", "Revenue", AccountType.REVENUE, "USD", 0, 0, 0),
            TrialBalanceLine(
                "5000-HOSTING", "Hosting Expense", AccountType.EXPENSE, "USD", 2000, 0, 2000
            ),
        ),
        total_debits_minor=12000,
        total_credits_minor=12000,
        balanced=True,
    )
