# ADR 0001: Doble entrada con unidades menores enteras y cadena SHA-256

- Estado: Aceptada
- Fecha: 2026-12-24

## Contexto

Un libro contable operativo no puede permitirse errores de redondeo en punto flotante, ediciones silenciosas ni borrados de asientos históricos. Cualquier corrección debe representarse mediante un nuevo asiento de ajuste que deje rastro auditable.

## Decisión

1. **Unidades menores enteras (`int` / `BIGINT`)**: Todos los montos se almacenan y validan en la unidad mínima de la moneda (por ejemplo, centavos). El dominio rechaza explícitamente `float`, `bool` y valores menores o iguales a cero.
2. **Doble entrada estricta**: Cada `JournalEntry` requiere al menos dos apuntes (`Posting`) donde la suma de `DEBIT` sea igual a la suma de `CREDIT`.
3. **Libro append-only**: Las tablas `journal_entries` y `ledger_lines` en PostgreSQL solo aceptan inserciones; los comandos `UPDATE` y `DELETE` se bloquean mediante triggers PL/pgSQL.
4. **Encadenamiento SHA-256**: Cada asiento incluye el `entry_hash` del asiento anterior (`prev_hash`, partiendo de `0 * 64` en el génesis) y un digest SHA-256 sobre su representación JSON canónica.

## Consecuencias

- La integridad matemática e histórica se verifica de forma determinista sin depender de confianza ciega en los permisos de aplicación.
- Cualquier modificación directa fuera de la aplicación rompe el enlace de hashes y señala el `sequence_num` afectado.
- En PostgreSQL, la inserción secuencial requiere coordinación de concurrencia (prevista en el hito 2 con `SELECT ... FOR UPDATE`).
