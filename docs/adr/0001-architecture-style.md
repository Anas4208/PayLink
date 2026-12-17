# ADR 0001: One modular monolith, not services

Status: accepted. Recorded 2026-12-17; the decision was taken at the start of Phase 2 and applies to the whole system.

## Context

PayLink holds customers' money in wallets and pays billers through four
protocols. The graded risk is money correctness: a balance that disagrees with
its ledger, a double charge, a refund for a payment the biller did receive.
Three people built it in three weeks, in one private repository, against one
PostgreSQL database.

The brief asks for a layered or hexagonal modular monolith in Phase 1 and then
for exactly two modules, Notifications and Reconciliation, to evolve to an
event-driven or service-based style. It does not ask for a service per module.

## Decision

One deployable API process, FastAPI on Uvicorn, with eight modules behind public
interfaces:

| Module | Package |
|---|---|
| Accounts and Wallet | `src/core/accounts.py`, `src/api/routers/customers.py`, `src/api/routers/wallets.py` |
| Biller Catalog | `src/catalogue.py` |
| Payment Processing | `src/core/payments.py` |
| Biller Integration | `src/billers/` |
| Fees and Commissions | `src/core/fees.py` |
| Notifications | `src/notifications/` |
| Fraud Checks | `src/core/fraud.py`, `src/core/limits.py` |
| Reconciliation | `src/core/settlement.py`, `src/core/polling.py` |

Plus two worker processes behind RabbitMQ (`notifications`, `reconciliation`),
which are the two modules the brief names, and four mock biller services, which
stand in for external companies rather than being part of the system. The
decision about those is [ADR 0002](0002-module-communication.md).

## Options considered

### A. Modular monolith with in-process calls (chosen)

- One transaction boundary. A hold, the payment row and the state change that
  explains it commit together or not at all, which is what makes the money
  invariants testable (`tests/test_money_core.py`, `test_idempotency_concurrency.py`).
- One deployable, one pipeline, one test suite: a team of three can hold the
  whole system in view.
- Boundaries are enforced by imports and tests rather than by a network:
  `tests/test_hard_case_8_new_biller.py` fails if a biller name appears outside
  `src/billers/`.

Costs: the API process is a single failure domain and scales vertically; module
boundaries are a convention that review has to defend; a slow dependency inside
a module can hold a request open (see the transaction boundary in
[`docs/non-functional-results.md`](../non-functional-results.md) and the note in
the report).

### B. A service per module

- Independent deployment, scaling and failure isolation per module.
- Ownership is unambiguous: one repository or one directory per service.

Costs: eight deployables and eight pipelines for three people; money would cross
process boundaries, so the ledger and its state change would need a saga or an
outbox for every movement, and the invariants that are currently one transaction
would become a distributed protocol; the test suite would need a running cluster
to prove a hold. The risk bought is the risk the project cannot afford.

### C. A layered monolith with no module boundaries

- Fastest to start: routers calling shared helpers over one big data access
  layer.

Costs: the ElectroCo v2 change in [ADR 0002](../electroco-v2-change.md) would have
touched the payment amount, the ledger and the fee base instead of one adapter,
and there would be no containment evidence to show. The brief grades exactly that
containment.

## Consequences

- One deployable, one database, one pipeline; the Compose stack is ten services
  because of the workers, the broker, the database and the four billers, not
  because of a service per module.
- The two asynchronous modules are split out in Phase 2 without changing the
  money core's public functions, which is the migration path if a third module
  ever needs the same treatment.
- If the API needs to scale horizontally, the work is pooled connections and
  shared biller state, both of which the Compose stack already points at
  (`PAYLINK_BILLER_STATE_DIR`), not a re-architecture.
