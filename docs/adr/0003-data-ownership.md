# ADR 0003: One schema, one owning module per table

Status: accepted. Recorded 2026-12-17; decided with the money-core schema on
2026-12-12, extended on 2026-12-13 (limits, audit) and 2026-12-16 (notification
deliveries).

## Context

Every module needs data, and most of it is about money. The wallet's balance is
a sum over `ledger_entries`; a payment's state, its events, its fee, its
commission, its refunds and its audit rows all describe one movement. The brief
requires at least 10 tables with the schema migrations in the repository, and
it grades auditability: 100% of money movements with a record of who, when and
why.

`docs/design/money-core-schema-proposal.md` is the design that was agreed before
the tables existed; this record is the ownership rule that came with it.

## Decision

One PostgreSQL schema, fifteen tables in six forward-only migrations, with one
owning module per table:

| Owner | Tables |
|---|---|
| Money core | `customers`, `agents`, `admin_users`, `wallets`, `ledger_entries`, `payments`, `payment_events`, `refunds`, `payment_limits`, `audit_log` |
| Biller Catalog | `billers`, `biller_services`, `fee_rules` |
| Notifications | `notification_deliveries` |
| Biller Integration | `processed_callbacks` (idempotency for callbacks) |

Rules that follow from it:

1. Money is written only by the money core. No other module inserts a
   `ledger_entries` row, and nothing updates a balance: balances are sums.
2. A module reads another module's tables only through that module's public
   functions. `src/api/routers/` contains no SQL at all.
3. Schema changes go through `scripts/migrate.py`: one file per change, applied
   once, in one transaction with its `schema_migrations` row (version, filename,
   sha256). The runner reports drift and applies nothing rather than guessing.
4. Seeds are idempotent and never overwrite a row an admin edited.

## Options considered

### A. One schema, one owner per table (chosen)

- A hold, the payment row and its event commit in one transaction, so the
  invariant "no balance without its ledger entry" is a database fact, not a
  convention.
- Joins stay available for reporting (`GET /admin/audit`, the reconciliation
  comparison, the daily totals) without a network hop.
- One migration runner, one backup, one connection string.

Costs: ownership is enforced by review and by tests, not by the database; two
modules that want the same table must negotiate the change.

### B. A database per module

- Real isolation: a module cannot read another's tables even by accident, and
  each can be restored or migrated on its own.
- Matches the microservice option in [ADR 0001](0001-architecture-style.md).

Costs: the ledger would be split from the wallet, the payment from its fee, and
every money query would become a network call with its own failure mode; a
consistent snapshot for reconciliation would need a data warehouse or a saga.
For a wallet, that trade is backwards: the invariant we cannot lose is the one
that wants them together.

### C. Shared tables, written from anywhere

- The fastest route for a small team: any module writes any column it needs.

Costs: the balance drifts from the ledger the first time two code paths write
the same column, and nothing catches it until reconciliation does. It also makes
the audit requirement impossible to guarantee, because no single place knows
that a movement happened.

## Consequences

- The money core's functions take an open connection and run inside one
  `with conn.transaction():` block, which is what lets the API layer compose
  them without owning the transaction.
- The one place where the boundary is weaker than the docstring claims is the
  `/payments/pay` route: the request connection is not in autocommit mode, so the
  core's blocks are savepoints inside one request transaction that commits after
  the biller call. It is recorded, with the measured effect and the one-line
  fix, in the report's section on the transaction boundary and in
  [`docs/non-functional-results.md`](../non-functional-results.md).
- `db/migrations/0001_money_core.sql` is never edited. A change is a new file,
  and the checksum in `schema_migrations` is what proves it.
