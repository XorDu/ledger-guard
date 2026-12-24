"""Unit tests for the ledger-guard double-entry domain and hash chain."""

from __future__ import annotations

from dataclasses import replace

import pytest

from ledger_guard import (
    GENESIS_HASH,
    ChainIntegrityError,
    Direction,
    InvalidPostingError,
    Posting,
    UnbalancedEntryError,
    build_entry,
    verify_hash_chain,
)


def _sample_chain():
    e1 = build_entry(
        sequence_num=1,
        idempotency_key="tx-001",
        posted_at="2026-12-24T10:00:00Z",
        description="Initial capital deposit",
        postings=[
            Posting("1000-CASH", Direction.DEBIT, 10000),
            Posting("3000-EQUITY", Direction.CREDIT, 10000),
        ],
    )
    e2 = build_entry(
        sequence_num=2,
        idempotency_key="tx-002",
        posted_at="2026-12-24T10:05:00Z",
        description="Hosting expense payment",
        postings=[
            Posting("5000-HOSTING", Direction.DEBIT, 2500),
            Posting("1000-CASH", Direction.CREDIT, 2500),
        ],
        prev_hash=e1.entry_hash,
    )
    return [e1, e2]


@pytest.mark.parametrize("bad_amount", [0, -100, 12.5, True, False, "100"])
def test_posting_rejects_invalid_amounts(bad_amount) -> None:
    with pytest.raises(InvalidPostingError):
        Posting("1000-CASH", Direction.DEBIT, bad_amount)


@pytest.mark.parametrize("bad_code", ["", "   "])
def test_posting_rejects_empty_account_code(bad_code: str) -> None:
    with pytest.raises(InvalidPostingError):
        Posting(bad_code, Direction.DEBIT, 500)


def test_build_entry_requires_at_least_two_postings() -> None:
    with pytest.raises(UnbalancedEntryError):
        build_entry(
            sequence_num=1,
            idempotency_key="tx-short",
            posted_at="2026-12-24T10:00:00Z",
            description="Incomplete entry",
            postings=[Posting("1000-CASH", Direction.DEBIT, 100)],
        )


def test_build_entry_rejects_unbalanced_postings() -> None:
    with pytest.raises(UnbalancedEntryError):
        build_entry(
            sequence_num=1,
            idempotency_key="tx-unbal",
            posted_at="2026-12-24T10:00:00Z",
            description="Mismatched sides",
            postings=[
                Posting("1000-CASH", Direction.DEBIT, 1000),
                Posting("3000-EQUITY", Direction.CREDIT, 999),
            ],
        )


def test_valid_chain_passes_verification() -> None:
    verify_hash_chain([])
    chain = _sample_chain()
    assert chain[0].prev_hash == GENESIS_HASH
    assert chain[1].prev_hash == chain[0].entry_hash
    verify_hash_chain(chain)


def test_hash_computation_is_deterministic() -> None:
    a = _sample_chain()[0]
    b = _sample_chain()[0]
    assert a.entry_hash == b.entry_hash


def test_detects_tampered_amount() -> None:
    e1, e2 = _sample_chain()
    tampered = replace(
        e2,
        postings=(
            Posting("5000-HOSTING", Direction.DEBIT, 2600),
            Posting("1000-CASH", Direction.CREDIT, 2600),
        ),
    )
    with pytest.raises(ChainIntegrityError) as exc_info:
        verify_hash_chain([e1, tampered])
    assert exc_info.value.sequence_num == 2


def test_detects_tampered_direction() -> None:
    e1, e2 = _sample_chain()
    tampered = replace(
        e2,
        postings=(
            Posting("5000-HOSTING", Direction.CREDIT, 2500),
            Posting("1000-CASH", Direction.DEBIT, 2500),
        ),
    )
    with pytest.raises(ChainIntegrityError) as exc_info:
        verify_hash_chain([e1, tampered])
    assert exc_info.value.sequence_num == 2


def test_detects_tampered_account() -> None:
    e1, e2 = _sample_chain()
    tampered = replace(
        e1,
        postings=(
            Posting("1099-OTHER", Direction.DEBIT, 10000),
            Posting("3000-EQUITY", Direction.CREDIT, 10000),
        ),
    )
    with pytest.raises(ChainIntegrityError) as exc_info:
        verify_hash_chain([tampered, e2])
    assert exc_info.value.sequence_num == 1


def test_detects_reordered_entries() -> None:
    e1, e2 = _sample_chain()
    with pytest.raises(ChainIntegrityError) as exc_info:
        verify_hash_chain([e2, e1])
    assert exc_info.value.sequence_num == 2


def test_detects_broken_genesis_link() -> None:
    e1, e2 = _sample_chain()
    bad_genesis = replace(e1, prev_hash="f" * 64)
    with pytest.raises(ChainIntegrityError) as exc_info:
        verify_hash_chain([bad_genesis, e2])
    assert exc_info.value.sequence_num == 1
