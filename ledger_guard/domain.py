"""Immutable double-entry accounting domain model and SHA-256 hash chain."""

from __future__ import annotations

import hashlib
import json
from collections.abc import Sequence
from dataclasses import dataclass
from enum import StrEnum

GENESIS_HASH = "0" * 64
_HEX_CHARS = frozenset("0123456789abcdef")


class LedgerError(ValueError):
    """Base error for ledger domain violations."""


class InvalidPostingError(LedgerError):
    """Raised when a posting violates amount, direction, or account rules."""


class UnbalancedEntryError(LedgerError):
    """Raised when a journal entry does not satisfy double-entry balance."""


class ChainIntegrityError(LedgerError):
    """Raised when sequence continuity or SHA-256 hash chaining fails."""

    def __init__(self, message: str, sequence_num: int | None = None) -> None:
        super().__init__(message)
        self.sequence_num = sequence_num


class AccountType(StrEnum):
    """Standard chart-of-accounts classifications."""

    ASSET = "ASSET"
    LIABILITY = "LIABILITY"
    EQUITY = "EQUITY"
    REVENUE = "REVENUE"
    EXPENSE = "EXPENSE"


class Direction(StrEnum):
    """Accounting posting direction."""

    DEBIT = "DEBIT"
    CREDIT = "CREDIT"


def _is_sha256_hex(value: str) -> bool:
    return len(value) == 64 and all(ch in _HEX_CHARS for ch in value)


@dataclass(frozen=True, slots=True)
class Posting:
    """Single debit or credit line expressed in positive integer minor units."""

    account_code: str
    direction: Direction
    amount_minor: int

    def __post_init__(self) -> None:
        if not isinstance(self.account_code, str) or not self.account_code.strip():
            raise InvalidPostingError("account_code must be a non-empty string")
        if not isinstance(self.direction, Direction):
            raise InvalidPostingError("direction must be a Direction enum value")
        if type(self.amount_minor) is not int:
            raise InvalidPostingError("amount_minor must be an int (bool and float are rejected)")
        if self.amount_minor <= 0:
            raise InvalidPostingError("amount_minor must be strictly positive")


@dataclass(frozen=True, slots=True)
class JournalEntry:
    """Immutable balanced journal entry linked into a SHA-256 hash chain."""

    sequence_num: int
    idempotency_key: str
    posted_at: str
    description: str
    postings: tuple[Posting, ...]
    prev_hash: str
    entry_hash: str


def compute_entry_hash(
    sequence_num: int,
    idempotency_key: str,
    posted_at: str,
    description: str,
    postings: Sequence[Posting],
    prev_hash: str,
) -> str:
    """Compute the deterministic SHA-256 digest of a journal entry payload."""
    payload = {
        "sequence_num": sequence_num,
        "idempotency_key": idempotency_key,
        "posted_at": posted_at,
        "description": description,
        "prev_hash": prev_hash,
        "postings": [
            {
                "account_code": p.account_code,
                "direction": p.direction.value,
                "amount_minor": p.amount_minor,
            }
            for p in postings
        ],
    }
    canonical = json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=True)
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def build_entry(
    sequence_num: int,
    idempotency_key: str,
    posted_at: str,
    description: str,
    postings: Sequence[Posting],
    prev_hash: str = GENESIS_HASH,
) -> JournalEntry:
    """Validate double-entry invariants and construct a hashed journal entry."""
    if type(sequence_num) is not int or sequence_num < 1:
        raise LedgerError("sequence_num must be a positive integer")
    if not isinstance(idempotency_key, str) or not idempotency_key.strip():
        raise LedgerError("idempotency_key must be a non-empty string")
    if not isinstance(posted_at, str) or not posted_at.strip():
        raise LedgerError("posted_at must be a non-empty ISO-8601 string")
    if not isinstance(description, str) or not description.strip():
        raise LedgerError("description must be a non-empty string")
    if not _is_sha256_hex(prev_hash):
        raise ChainIntegrityError("prev_hash must be a 64-character lowercase hex digest")

    frozen_postings = tuple(postings)
    if len(frozen_postings) < 2:
        raise UnbalancedEntryError("a journal entry requires at least two postings")

    debit_total = sum(p.amount_minor for p in frozen_postings if p.direction is Direction.DEBIT)
    credit_total = sum(p.amount_minor for p in frozen_postings if p.direction is Direction.CREDIT)
    if debit_total != credit_total:
        raise UnbalancedEntryError(
            f"entry is unbalanced: debit={debit_total} credit={credit_total}"
        )

    entry_hash = compute_entry_hash(
        sequence_num=sequence_num,
        idempotency_key=idempotency_key,
        posted_at=posted_at,
        description=description,
        postings=frozen_postings,
        prev_hash=prev_hash,
    )
    return JournalEntry(
        sequence_num=sequence_num,
        idempotency_key=idempotency_key,
        posted_at=posted_at,
        description=description,
        postings=frozen_postings,
        prev_hash=prev_hash,
        entry_hash=entry_hash,
    )


def verify_hash_chain(entries: Sequence[JournalEntry]) -> None:
    """Validate sequence continuity, hash linkage, and entry digests in order."""
    expected_prev = GENESIS_HASH
    for idx, entry in enumerate(entries, start=1):
        if entry.sequence_num != idx:
            raise ChainIntegrityError(
                f"expected sequence_num {idx}, got {entry.sequence_num}",
                sequence_num=entry.sequence_num,
            )
        if entry.prev_hash != expected_prev:
            raise ChainIntegrityError(
                f"broken prev_hash link at sequence_num {entry.sequence_num}",
                sequence_num=entry.sequence_num,
            )
        recomputed = compute_entry_hash(
            sequence_num=entry.sequence_num,
            idempotency_key=entry.idempotency_key,
            posted_at=entry.posted_at,
            description=entry.description,
            postings=entry.postings,
            prev_hash=entry.prev_hash,
        )
        if entry.entry_hash != recomputed:
            raise ChainIntegrityError(
                f"hash mismatch at sequence_num {entry.sequence_num}",
                sequence_num=entry.sequence_num,
            )
        expected_prev = entry.entry_hash
