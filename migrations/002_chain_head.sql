-- ledger-guard: single-row chain head table for serialized SHA-256 hash chaining (PostgreSQL 16+)

CREATE TABLE IF NOT EXISTS ledger_chain_head (
    id SMALLINT PRIMARY KEY CHECK (id = 1),
    last_sequence_num BIGINT NOT NULL CHECK (last_sequence_num >= 0),
    last_entry_hash CHAR(64) NOT NULL
);

INSERT INTO ledger_chain_head (id, last_sequence_num, last_entry_hash)
VALUES (1, 0, repeat('0', 64))
ON CONFLICT (id) DO NOTHING;
