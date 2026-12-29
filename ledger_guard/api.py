from __future__ import annotations

import os
from collections.abc import Callable, Iterator
from typing import Annotated

from fastapi import Depends, FastAPI, Header, HTTPException, Request, status
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, Field, StrictBool, StrictInt

from ledger_guard.domain import (
    GENESIS_HASH,
    AccountType,
    ChainIntegrityError,
    Direction,
    JournalEntry,
    LedgerError,
    Posting,
    verify_hash_chain,
)
from ledger_guard.storage import (
    Account,
    AccountNotFoundError,
    DuplicateAccountError,
    IdempotencyConflictError,
    InsufficientFundsError,
    PostgresLedgerRepository,
    TrialBalance,
)


class CreateAccountRequest(BaseModel):
    code: str
    name: str
    account_type: AccountType
    currency: str
    allow_overdraft: StrictBool = True


class AccountResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    code: str
    name: str
    account_type: AccountType
    currency: str
    allow_overdraft: bool


class AccountDetailResponse(AccountResponse):
    balance_minor: int


class PostingRequest(BaseModel):
    account_code: str
    direction: Direction
    amount_minor: StrictInt = Field(gt=0)


class PostingResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    account_code: str
    direction: Direction
    amount_minor: int


class CreateEntryRequest(BaseModel):
    idempotency_key: str | None = None
    description: str
    postings: list[PostingRequest]
    posted_at: str | None = None


class EntryResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    sequence_num: int
    idempotency_key: str
    posted_at: str
    description: str
    postings: list[PostingResponse]
    prev_hash: str
    entry_hash: str


class TrialBalanceLineResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    account_code: str
    account_name: str
    account_type: AccountType
    currency: str
    debit_total_minor: int
    credit_total_minor: int
    balance_minor: int


class TrialBalanceResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    accounts: list[TrialBalanceLineResponse]
    total_debits_minor: int
    total_credits_minor: int
    balanced: bool


class ChainAuditResponse(BaseModel):
    valid: bool
    entry_count: int
    head_sequence_num: int
    head_hash: str
    broken_sequence_num: int | None = None
    error: str | None = None


def _resolve_idempotency_key(body_key: str | None, header_key: str | None) -> str:
    body_clean = body_key.strip() if body_key is not None else ""
    header_clean = header_key.strip() if header_key is not None else ""
    if body_clean and header_clean and body_clean != header_clean:
        raise HTTPException(
            status_code=422,
            detail="idempotency_key in body and Idempotency-Key header do not match",
        )
    resolved = header_clean or body_clean
    if not resolved:
        raise HTTPException(
            status_code=422,
            detail="idempotency key is required via Idempotency-Key header or request body",
        )
    return resolved


def get_repository() -> Iterator[PostgresLedgerRepository]:
    raise HTTPException(
        status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
        detail="DATABASE_URL is not configured",
    )


RepoDep = Annotated[PostgresLedgerRepository, Depends(get_repository)]


def _build_default_repo_dependency(
    database_url: str | None,
) -> Callable[[], Iterator[PostgresLedgerRepository]]:
    def _get_repo() -> Iterator[PostgresLedgerRepository]:
        url = database_url or os.environ.get("DATABASE_URL")
        if not url:
            raise HTTPException(
                status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                detail="DATABASE_URL is not configured",
            )
        import psycopg

        # autocommit=True prevents psycopg from wrapping conn.transaction() in a savepoint.
        with psycopg.connect(url, autocommit=True) as conn:
            yield PostgresLedgerRepository(conn)

    return _get_repo


def _register_exception_handlers(app: FastAPI) -> None:
    @app.exception_handler(AccountNotFoundError)
    async def _handle_account_not_found(_req: Request, exc: AccountNotFoundError) -> JSONResponse:
        return JSONResponse(status_code=404, content={"detail": str(exc)})

    @app.exception_handler(DuplicateAccountError)
    async def _handle_duplicate_account(_req: Request, exc: DuplicateAccountError) -> JSONResponse:
        return JSONResponse(status_code=409, content={"detail": str(exc)})

    @app.exception_handler(IdempotencyConflictError)
    async def _handle_idempotency_conflict(
        _req: Request, exc: IdempotencyConflictError
    ) -> JSONResponse:
        return JSONResponse(status_code=409, content={"detail": str(exc)})

    @app.exception_handler(InsufficientFundsError)
    async def _handle_insufficient_funds(
        _req: Request, exc: InsufficientFundsError
    ) -> JSONResponse:
        return JSONResponse(
            status_code=409,
            content={
                "detail": str(exc),
                "account_code": exc.account_code,
                "available_minor": exc.available_minor,
                "required_minor": exc.required_minor,
            },
        )

    @app.exception_handler(LedgerError)
    async def _handle_ledger_error(_req: Request, exc: LedgerError) -> JSONResponse:
        return JSONResponse(status_code=422, content={"detail": str(exc)})


def create_app(
    database_url: str | None = None,
    repo_dependency: Callable[[], Iterator[PostgresLedgerRepository]] | None = None,
) -> FastAPI:
    app = FastAPI(title="ledger-guard", version="0.1.0")
    _register_exception_handlers(app)

    # Override a module-level marker so RepoDep resolves with postponed annotations.
    app.dependency_overrides[get_repository] = (
        repo_dependency or _build_default_repo_dependency(database_url)
    )

    @app.get("/health")
    def health() -> dict[str, str]:
        return {"status": "ok"}

    @app.post("/accounts", response_model=AccountResponse, status_code=status.HTTP_201_CREATED)
    def create_account(payload: CreateAccountRequest, repo: RepoDep) -> Account:
        return repo.create_account(
            code=payload.code,
            name=payload.name,
            account_type=payload.account_type,
            currency=payload.currency,
            allow_overdraft=payload.allow_overdraft,
        )

    @app.get("/accounts", response_model=list[AccountResponse])
    def list_accounts(repo: RepoDep) -> list[Account]:
        return repo.list_accounts()

    @app.get("/accounts/{account_code}", response_model=AccountDetailResponse)
    def get_account(account_code: str, repo: RepoDep) -> AccountDetailResponse:
        account = repo.get_account(account_code)
        if account is None:
            raise AccountNotFoundError(f"unknown account code: {account_code}")
        balance_minor = repo.get_account_balance(account.code)
        return AccountDetailResponse(
            code=account.code,
            name=account.name,
            account_type=account.account_type,
            currency=account.currency,
            allow_overdraft=account.allow_overdraft,
            balance_minor=balance_minor,
        )

    @app.post("/entries", response_model=EntryResponse, status_code=status.HTTP_201_CREATED)
    def post_entry(
        payload: CreateEntryRequest,
        repo: RepoDep,
        idempotency_key_header: Annotated[str | None, Header(alias="Idempotency-Key")] = None,
    ) -> JournalEntry:
        idempotency_key = _resolve_idempotency_key(payload.idempotency_key, idempotency_key_header)
        postings = [
            Posting(
                account_code=p.account_code,
                direction=p.direction,
                amount_minor=p.amount_minor,
            )
            for p in payload.postings
        ]
        return repo.post_entry(
            idempotency_key=idempotency_key,
            description=payload.description,
            postings=postings,
            posted_at=payload.posted_at,
        )

    @app.get("/entries", response_model=list[EntryResponse])
    def list_entries(repo: RepoDep) -> list[JournalEntry]:
        return repo.list_entries()

    @app.get("/entries/{idempotency_key}", response_model=EntryResponse)
    def get_entry(idempotency_key: str, repo: RepoDep) -> JournalEntry:
        entry = repo.get_entry_by_idempotency_key(idempotency_key)
        if entry is None:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail=f"unknown idempotency_key: {idempotency_key}",
            )
        return entry

    @app.get("/trial-balance", response_model=TrialBalanceResponse)
    def get_trial_balance(repo: RepoDep) -> TrialBalance:
        return repo.get_trial_balance()

    @app.get("/audit/verify-chain", response_model=ChainAuditResponse)
    def audit_verify_chain(repo: RepoDep) -> ChainAuditResponse:
        entries = repo.list_entries()
        head_sequence_num = entries[-1].sequence_num if entries else 0
        head_hash = entries[-1].entry_hash if entries else GENESIS_HASH
        try:
            verify_hash_chain(entries)
        except ChainIntegrityError as exc:
            return ChainAuditResponse(
                valid=False,
                entry_count=len(entries),
                head_sequence_num=head_sequence_num,
                head_hash=head_hash,
                broken_sequence_num=exc.sequence_num,
                error=str(exc),
            )
        return ChainAuditResponse(
            valid=True,
            entry_count=len(entries),
            head_sequence_num=head_sequence_num,
            head_hash=head_hash,
        )

    return app


app = create_app()
