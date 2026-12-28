-- ledger-guard: per-account overdraft policy (PostgreSQL 16+)

ALTER TABLE accounts
    ADD COLUMN IF NOT EXISTS allow_overdraft BOOLEAN NOT NULL DEFAULT TRUE;
