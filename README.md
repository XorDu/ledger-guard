# ledger-guard

[![CI](https://github.com/XorDu/ledger-guard/actions/workflows/ci.yml/badge.svg)](https://github.com/XorDu/ledger-guard/actions/workflows/ci.yml)

Motor de contabilidad de doble entrada inmutable en Python y PostgreSQL con idempotencia y cadena de hashes SHA-256.

## Principios

- Montos expresados únicamente en unidades menores enteras (`int` / `BIGINT`), rechazando `float`, `bool` y valores no positivos.
- Balance estricto de doble entrada (`DEBIT == CREDIT`) con al menos dos apuntes por asiento.
- Registro append-only con encadenamiento criptográfico SHA-256 desde el hash génesis (`"0" * 64`).

Ver [ADR 0001](docs/adr/0001-double-entry-and-hash-chain.md) para los detalles de diseño.

## Hoja de ruta

- **Hito 1 (completado)**: Modelo de dominio puro, cadena SHA-256, esquema inicial PostgreSQL 16 con triggers append-only y CI.
- **Hito 2 (completado)**: Repositorio PostgreSQL con idempotencia y bloqueo `SELECT ... FOR UPDATE`.
- **Hito 3 (completado)**: Pruebas de doble gasto concurrente bajo aislamiento en PostgreSQL.
- **Hito 4 (completado)**: API FastAPI para cuentas, asientos, balance de comprobación y auditoría de cadena.

## API HTTP

```bash
DATABASE_URL=postgresql://user:pass@localhost:5432/ledger_guard uvicorn ledger_guard.api:app --reload
```

Endpoints principales: `/health`, `/accounts`, `/accounts/{account_code}`, `/entries`, `/entries/{idempotency_key}`, `/trial-balance` y `/audit/verify-chain`.

## Pruebas locales

```bash
python -m venv .venv
source .venv/bin/activate
pip install -e ".[dev]"
pytest -v
```
