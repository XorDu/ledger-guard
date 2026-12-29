"""Transactional PostgreSQL storage repository for ledger-guard."""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from ledger_guard.domain import (
    GENESIS_HASH,
    AccountType,
    Direction,
    JournalEntry,
    LedgerError,
    Posting,
    build_entry,
    verify_hash_chain,
)

_DEFAULT_MIGRATIONS_DIR = Path(__file__).resolve().parent.parent / "migrations"
_DEBIT_NORMAL_TYPES = frozenset({AccountType.ASSET, AccountType.EXPENSE})


class AccountNotFoundError(LedgerError):
    """Raised when a posting references an account code that does not exist."""


class DuplicateAccountError(LedgerError):
    """Raised when attempting to create an account with an existing code."""


class IdempotencyConflictError(LedgerError):
    """Raised when an idempotency key is reused with a different payload."""


class InsufficientFundsError(LedgerError):
    def __init__(self, account_code: str, available_minor: int, required_minor: int) -> None:
        super().__init__(
            f"insufficient funds on {account_code}: "
            f"available={available_minor} required={required_minor}"
        )
        self.account_code = account_code
        self.available_minor = available_minor
        self.required_minor = required_minor


@dataclass(frozen=True, slots=True)
class Account:
    """Chart-of-accounts entry persisted in PostgreSQL."""

    code: str
    name: str
    account_type: AccountType
    currency: str
    allow_overdraft: bool = True


@dataclass(frozen=True, slots=True)
class TrialBalanceLine:
    account_code: str
    account_name: str
    account_type: AccountType
    currency: str
    debit_total_minor: int
    credit_total_minor: int
    balance_minor: int


@dataclass(frozen=True, slots=True)
class TrialBalance:
    accounts: tuple[TrialBalanceLine, ...]
    total_debits_minor: int
    total_credits_minor: int
    balanced: bool


def normalize_posted_at(value: datetime | str | None = None) -> str:
    """Return a canonical UTC ISO-8601 timestamp string with microsecond precision.

    PostgreSQL TIMESTAMPTZ stores UTC instants with microsecond precision; using
    the same canonical format before hashing and after reading back guarantees
    lossless SHA-256 verification across round-trips.
    """
    if value is None:
        dt = datetime.now(UTC)
    elif isinstance(value, str):
        raw = value.strip()
        if not raw:
            raise LedgerError("posted_at must be a non-empty ISO-8601 string")
        try:
            dt = datetime.fromisoformat(raw)
        except ValueError as exc:
            raise LedgerError(f"invalid ISO-8601 posted_at timestamp: {value!r}") from exc
    elif isinstance(value, datetime):
        dt = value
    else:
        raise LedgerError("posted_at must be a datetime, ISO-8601 string, or None")

    if dt.tzinfo is None or dt.utcoffset() is None:
        raise LedgerError("posted_at must be timezone-aware")

    return dt.astimezone(UTC).isoformat(timespec="microseconds").replace("+00:00", "Z")


def _validate_account_fields(
    code: str,
    name: str,
    account_type: AccountType,
    currency: str,
    allow_overdraft: bool = True,
) -> Account:
    if not isinstance(code, str) or not code.strip():
        raise LedgerError("account code must be a non-empty string")
    if not isinstance(name, str) or not name.strip():
        raise LedgerError("account name must be a non-empty string")
    if not isinstance(account_type, AccountType):
        raise LedgerError("account_type must be an AccountType enum value")
    if type(allow_overdraft) is not bool:
        raise LedgerError("allow_overdraft must be a bool")
    if not isinstance(currency, str):
        raise LedgerError("currency must be a 3-letter ISO-4217 code")
    normalized_currency = currency.strip().upper()
    if (
        len(normalized_currency) != 3
        or not normalized_currency.isascii()
        or not normalized_currency.isalpha()
    ):
        raise LedgerError("currency must be a 3-letter ASCII alphabetic code")
    return Account(
        code=code.strip(),
        name=name.strip(),
        account_type=account_type,
        currency=normalized_currency,
        allow_overdraft=allow_overdraft,
    )


def _normal_balance(account_type: AccountType, debit_minus_credit: int) -> int:
    return debit_minus_credit if account_type in _DEBIT_NORMAL_TYPES else -debit_minus_credit


def _posting_delta(account_type: AccountType, direction: Direction, amount_minor: int) -> int:
    is_debit = direction is Direction.DEBIT
    is_debit_normal = account_type in _DEBIT_NORMAL_TYPES
    return amount_minor if is_debit == is_debit_normal else -amount_minor


def apply_migrations(conn: Any, migrations_dir: Path | None = None) -> list[str]:
    """Execute SQL migration files in sorted filename order within one transaction."""
    directory = migrations_dir if migrations_dir is not None else _DEFAULT_MIGRATIONS_DIR
    sql_files = sorted(directory.glob("*.sql"), key=lambda p: p.name)
    applied: list[str] = []
    with conn.transaction():
        with conn.cursor() as cur:
            for sql_file in sql_files:
                cur.execute(sql_file.read_text(encoding="utf-8"))
                applied.append(sql_file.name)
    return applied


def _row_to_account(row: Sequence[Any]) -> Account:
    return Account(
        code=row[0],
        name=row[1],
        account_type=AccountType(row[2]),
        currency=row[3],
        allow_overdraft=bool(row[4]),
    )


def _row_to_posting(row: Sequence[Any]) -> Posting:
    return Posting(
        account_code=row[0],
        direction=Direction(row[1]),
        amount_minor=int(row[2]),
    )


class PostgresLedgerRepository:
    """Append-only double-entry ledger repository backed by PostgreSQL 16+."""

    def __init__(self, conn: Any) -> None:
        self._conn = conn

    def create_account(
        self,
        code: str,
        name: str,
        account_type: AccountType,
        currency: str,
        allow_overdraft: bool = True,
    ) -> Account:
        """Insert a new account into the chart of accounts."""
        account = _validate_account_fields(code, name, account_type, currency, allow_overdraft)
        try:
            with self._conn.transaction():
                with self._conn.cursor() as cur:
                    cur.execute(
                        """
                        INSERT INTO accounts (code, name, account_type, currency, allow_overdraft)
                        VALUES (%s, %s, %s, %s, %s)
                        """,
                        (
                            account.code,
                            account.name,
                            account.account_type.value,
                            account.currency,
                            account.allow_overdraft,
                        ),
                    )
        except Exception as exc:
            if getattr(exc, "sqlstate", None) == "23505":
                raise DuplicateAccountError(f"account already exists: {account.code}") from exc
            raise
        return account

    def get_account(self, code: str) -> Account | None:
        """Fetch an account by its code, or None if not found."""
        with self._conn.cursor() as cur:
            cur.execute(
                """
                SELECT code, name, account_type, currency, allow_overdraft
                FROM accounts
                WHERE code = %s
                """,
                (code,),
            )
            row = cur.fetchone()
        return _row_to_account(row) if row is not None else None

    def list_accounts(self) -> list[Account]:
        """List all accounts ordered by code ascending."""
        with self._conn.cursor() as cur:
            cur.execute(
                """
                SELECT code, name, account_type, currency, allow_overdraft
                FROM accounts
                ORDER BY code ASC
                """
            )
            rows = cur.fetchall()
        return [_row_to_account(row) for row in rows]

    def get_account_balance(self, code: str) -> int:
        with self._conn.cursor() as cur:
            cur.execute(
                """
                SELECT a.account_type,
                       COALESCE(
                           SUM(CASE WHEN l.direction = 'DEBIT' THEN l.amount_minor
                                    WHEN l.direction = 'CREDIT' THEN -l.amount_minor
                                    ELSE 0 END),
                           0
                       )
                FROM accounts a
                LEFT JOIN ledger_lines l ON l.account_code = a.code
                WHERE a.code = %s
                GROUP BY a.code, a.account_type
                """,
                (code,),
            )
            row = cur.fetchone()
        if row is None:
            raise AccountNotFoundError(f"unknown account code: {code}")
        return _normal_balance(AccountType(row[0]), int(row[1]))

    def get_trial_balance(self) -> TrialBalance:
        with self._conn.cursor() as cur:
            cur.execute(
                """
                SELECT a.code,
                       a.name,
                       a.account_type,
                       a.currency,
                       COALESCE(
                           SUM(CASE WHEN l.direction = 'DEBIT' THEN l.amount_minor ELSE 0 END),
                           0
                       ),
                       COALESCE(
                           SUM(CASE WHEN l.direction = 'CREDIT' THEN l.amount_minor ELSE 0 END),
                           0
                       )
                FROM accounts a
                LEFT JOIN ledger_lines l ON l.account_code = a.code
                GROUP BY a.code, a.name, a.account_type, a.currency
                ORDER BY a.code ASC
                """
            )
            rows = cur.fetchall()

        lines: list[TrialBalanceLine] = []
        total_debits = 0
        total_credits = 0
        for row in rows:
            account_type = AccountType(row[2])
            debit_total = int(row[4])
            credit_total = int(row[5])
            lines.append(
                TrialBalanceLine(
                    account_code=row[0],
                    account_name=row[1],
                    account_type=account_type,
                    currency=row[3],
                    debit_total_minor=debit_total,
                    credit_total_minor=credit_total,
                    balance_minor=_normal_balance(account_type, debit_total - credit_total),
                )
            )
            total_debits += debit_total
            total_credits += credit_total

        return TrialBalance(
            accounts=tuple(lines),
            total_debits_minor=total_debits,
            total_credits_minor=total_credits,
            balanced=total_debits == total_credits,
        )

    def _fetch_entry_by_key(self, cur: Any, idempotency_key: str) -> JournalEntry | None:
        cur.execute(
            """
            SELECT sequence_num, idempotency_key, description, posted_at, prev_hash, entry_hash
            FROM journal_entries
            WHERE idempotency_key = %s
            """,
            (idempotency_key,),
        )
        header = cur.fetchone()
        if header is None:
            return None
        sequence_num = int(header[0])
        cur.execute(
            """
            SELECT account_code, direction, amount_minor
            FROM ledger_lines
            WHERE entry_sequence = %s
            ORDER BY id ASC
            """,
            (sequence_num,),
        )
        postings = tuple(_row_to_posting(row) for row in cur.fetchall())
        return JournalEntry(
            sequence_num=sequence_num,
            idempotency_key=header[1],
            description=header[2],
            posted_at=normalize_posted_at(header[3]),
            postings=postings,
            prev_hash=header[4],
            entry_hash=header[5],
        )

    def post_entry(
        self,
        idempotency_key: str,
        description: str,
        postings: Sequence[Posting],
        posted_at: datetime | str | None = None,
    ) -> JournalEntry:
        """Persist a balanced journal entry idempotently with serialized SHA-256 chaining."""
        posted_at_str = normalize_posted_at(posted_at)
        frozen_postings = tuple(postings)
        # Validate domain and double-entry invariants before acquiring the DB row lock.
        build_entry(
            sequence_num=1,
            idempotency_key=idempotency_key,
            posted_at=posted_at_str,
            description=description,
            postings=frozen_postings,
            prev_hash=GENESIS_HASH,
        )

        with self._conn.transaction():
            with self._conn.cursor() as cur:
                cur.execute(
                    """
                    SELECT last_sequence_num, last_entry_hash
                    FROM ledger_chain_head
                    WHERE id = 1
                    FOR UPDATE
                    """
                )
                head = cur.fetchone()
                if head is None:
                    raise LedgerError(
                        "ledger_chain_head row (id=1) is missing; run migrations first"
                    )
                last_seq = int(head[0])
                last_hash = head[1]

                existing = self._fetch_entry_by_key(cur, idempotency_key)
                if existing is not None:
                    if existing.description == description and existing.postings == frozen_postings:
                        return existing
                    raise IdempotencyConflictError(
                        f"idempotency_key already used with a different payload: {idempotency_key}"
                    )

                referenced_codes = sorted({p.account_code for p in frozen_postings})
                cur.execute(
                    """
                    SELECT code, account_type, allow_overdraft
                    FROM accounts
                    WHERE code = ANY(%s)
                    """,
                    (referenced_codes,),
                )
                accounts_by_code = {
                    row[0]: (AccountType(row[1]), bool(row[2])) for row in cur.fetchall()
                }
                missing_codes = sorted(set(referenced_codes) - accounts_by_code.keys())
                if missing_codes:
                    raise AccountNotFoundError(
                        f"unknown account code(s): {', '.join(missing_codes)}"
                    )

                # Overdraft checks run under the chain-head lock and after idempotency replay
                # so concurrent spends serialize and retries still succeed at zero balance.
                restricted_deltas: dict[str, int] = defaultdict(int)
                for posting in frozen_postings:
                    account_type, allow_overdraft = accounts_by_code[posting.account_code]
                    if not allow_overdraft:
                        restricted_deltas[posting.account_code] += _posting_delta(
                            account_type,
                            posting.direction,
                            posting.amount_minor,
                        )
                outflow_codes = sorted(
                    code for code, delta in restricted_deltas.items() if delta < 0
                )
                if outflow_codes:
                    cur.execute(
                        """
                        SELECT account_code,
                               COALESCE(
                                   SUM(CASE WHEN direction = 'DEBIT' THEN amount_minor
                                            ELSE -amount_minor END),
                                   0
                               )
                        FROM ledger_lines
                        WHERE account_code = ANY(%s)
                        GROUP BY account_code
                        """,
                        (outflow_codes,),
                    )
                    signed_balances = {row[0]: int(row[1]) for row in cur.fetchall()}
                    for code in outflow_codes:
                        account_type, _ = accounts_by_code[code]
                        available = _normal_balance(account_type, signed_balances.get(code, 0))
                        net_delta = restricted_deltas[code]
                        if available + net_delta < 0:
                            raise InsufficientFundsError(
                                account_code=code,
                                available_minor=available,
                                required_minor=-net_delta,
                            )

                entry = build_entry(
                    sequence_num=last_seq + 1,
                    idempotency_key=idempotency_key,
                    posted_at=posted_at_str,
                    description=description,
                    postings=frozen_postings,
                    prev_hash=last_hash,
                )

                cur.execute(
                    """
                    INSERT INTO journal_entries (
                        sequence_num,
                        idempotency_key,
                        description,
                        posted_at,
                        prev_hash,
                        entry_hash
                    )
                    OVERRIDING SYSTEM VALUE
                    VALUES (%s, %s, %s, %s, %s, %s)
                    """,
                    (
                        entry.sequence_num,
                        entry.idempotency_key,
                        entry.description,
                        entry.posted_at,
                        entry.prev_hash,
                        entry.entry_hash,
                    ),
                )
                for posting in entry.postings:
                    cur.execute(
                        """
                        INSERT INTO ledger_lines (
                            entry_sequence,
                            account_code,
                            direction,
                            amount_minor
                        )
                        VALUES (%s, %s, %s, %s)
                        """,
                        (
                            entry.sequence_num,
                            posting.account_code,
                            posting.direction.value,
                            posting.amount_minor,
                        ),
                    )
                cur.execute(
                    """
                    UPDATE ledger_chain_head
                    SET last_sequence_num = %s,
                        last_entry_hash = %s
                    WHERE id = 1
                    """,
                    (entry.sequence_num, entry.entry_hash),
                )
        return entry

    def get_entry_by_idempotency_key(self, idempotency_key: str) -> JournalEntry | None:
        """Fetch a persisted journal entry by its idempotency key, or None."""
        with self._conn.cursor() as cur:
            return self._fetch_entry_by_key(cur, idempotency_key)

    def list_entries(self) -> list[JournalEntry]:
        """List all persisted journal entries and postings in canonical order."""
        with self._conn.cursor() as cur:
            cur.execute(
                """
                SELECT sequence_num, idempotency_key, description, posted_at, prev_hash, entry_hash
                FROM journal_entries
                ORDER BY sequence_num ASC
                """
            )
            headers = cur.fetchall()
            cur.execute(
                """
                SELECT entry_sequence, account_code, direction, amount_minor
                FROM ledger_lines
                ORDER BY entry_sequence ASC, id ASC
                """
            )
            lines_by_seq: dict[int, list[Posting]] = defaultdict(list)
            for row in cur.fetchall():
                lines_by_seq[int(row[0])].append(_row_to_posting(row[1:]))

        return [
            JournalEntry(
                sequence_num=int(header[0]),
                idempotency_key=header[1],
                description=header[2],
                posted_at=normalize_posted_at(header[3]),
                postings=tuple(lines_by_seq[int(header[0])]),
                prev_hash=header[4],
                entry_hash=header[5],
            )
            for header in headers
        ]

    def verify_chain(self) -> int:
        """Verify continuity and SHA-256 digests for the full ledger chain."""
        entries = self.list_entries()
        verify_hash_chain(entries)
        return len(entries)
