# Money core: schema proposal and open points

Status: **proposal**. It has been agreed with the repo owner as the shape to build against, but it is not a contract yet: the six integration points at the end are open, and some of them change the tables below.

The DDL that goes with this document is `db/migrations/0001_money_core.sql`. The signatures that go with it are `src/core/payments.py`.

## Twelve changes from `docs/design/er-diagram.mmd`

| # | Change | Why | Where |
|---|--------|-----|-------|
| 1 | snake_case names | Table and column names are the diagram's, lowercased for plain SQL. Nothing else was renamed. | all tables |
| 2 | `timestamp` to `timestamptz` | Billers, the API and the audit trail sit in one timezone, but the offset is kept so history stays readable. | all timestamps |
| 3 | `text` + `CHECK`, not an enum | The state list is still moving (open point 3). A `CHECK` is one migration to change; an enum value can never be removed. | `payments`, `ledger_entries`, `refunds` |
| 4 | `idempotency_key` unique per customer | The key comes from the client header, so two customers can send the same string. A global unique key would refuse the second customer's first payment. | `payments` |
| 5 | `request_hash` added | Separates a replay from the same key with a different body, which US-11 asks for. | `payments` |
| 6 | `account`, `error_code`, `error_message` added | `PaymentRequest` needs the meter or phone number; the refusal reason has to be stored for the receipt and for support. | `payments` |
| 7 | `next_check_at`, `check_attempts` added | They hold the 1/5/15 minute schedule if core owns the clock. Drop them if a worker does (open point 2). | `payments` |
| 8 | Signed ledger amounts | One row per bucket move, a hold being two rows in one transaction. Balances are sums and never a stored column, as US-06 requires. | `ledger_entries` |
| 9 | `amount`, `requested_at`, `decided_at` on refunds | The diagram's refunds row has no amount and no time, so a refund could not be audited. | `refunds` |
| 10 | New table `processed_callbacks` | `event_id` dedupe needs a row to conflict on. The unique key is `(biller, event_id)`, because two billers may reuse an id; drop `biller` from the key if you want one global event space. | new |
| 11 | `admin_users` kept minimal | `refunds.approved_by` needs a real foreign key. The rest of admin is outside this slice. | `admin_users` |
| 12 | `wallets.owner_id` has no foreign key | `owner_type` / `owner_id` is polymorphic. The alternative is nullable `customer_id` and `agent_id` with a `CHECK` that exactly one is set, which gives real foreign keys. | `wallets` |

Two of these were signed off explicitly and are settled: **4** (`idempotency_key` unique per customer) and **8** (signed ledger amounts, balances derived from the ledger, never stored).

## Six integration points: open

None of these is decided by the schema. Each one can still change a table or a signature.

1. **Where `DATABASE_URL` is read** — open. Nothing reads it today. `docker-compose.yml` sets `POSTGRES_DB`, `POSTGRES_USER` and `POSTGRES_PASSWORD` on the `db` service only and passes no environment to `app`, so the app container starts with no database address. Proposal: one `src/core/db.py` reading `os.environ["DATABASE_URL"]`, defaulting to `postgresql://paylink:paylink@db:5432/paylink` to match compose, with the variable added to the `app` service in `docker-compose.yml`. CI already sets `DATABASE_URL` in its job env, so only compose is missing it. That compose change is the repo owner's, and so is whether a settings module is wanted instead of a bare env read.
2. **Is the 1/5/15 minute polling still the plan** — open. `docs/requirements.md` US-14 and the `BillerTimeout` docstring say re-query at 1, 5 and 15 minutes. Nothing schedules it. Who runs it: a thread in the API process, a separate worker, or a cron job calling an endpoint? `payments.next_check_at` assumes core owns the clock.
3. **What `PENDING` does to the state** — partly settled, one part open. Settled: `NOT_FOUND` is `UNKNOWN`, the hold stays and nothing refunds. Open: does `PENDING` leave the payment in `SENT_TO_BILLER` until the callback, or move it to `UNKNOWN`? Proposal: `SENT_TO_BILLER`, so a callback that has not arrived yet is not reported as a problem.
4. **Whether `REJECTED` releases the hold in one transaction** — open. A definite refusal: `FAILED` then `REFUNDED` with the hold released in one transaction (the automatic release in requirements ambiguity 3), or `FAILED` only, with something else releasing the hold later?
5. **`ACCEPTED` on an `UNKNOWN` payment** — open. The state diagram allows `UNKNOWN -> COMPLETED`, so a callback or a re-query can finish it. To confirm: a callback for a payment still in `SENT_TO_BILLER` goes straight to `COMPLETED` too.
6. **The TopUpNet callback beyond `event_id`** — blocked on the biller's spec. Needed: the HTTP method and path, the auth (shared secret or signature), the field names for `reference`, `biller_reference`, `outcome` and `amount`, whether TopUpNet retries and whether `event_id` stays the same across retries, and the response body it expects. The internal shape assumed is `CallbackEvent(biller, reference, biller_reference, outcome, amount, event_id, payload)`.

## What the schema is still waiting on

- The callback spec from open point 6. `record_callback` can be written without it, but not tested.
- Where the SQL lives and how it is applied: `db/migrations/0001_money_core.sql` run by `psql`, or a migration tool. Plain SQL is settled; the file layout and the CI step are not.
- The `DATABASE_URL` change and the compose/CI environment from open point 1.
- `fee_rules` seed data: which biller carries the promotion and over which dates, plus confirmation of the three `params` shapes, so the fee calculator and the seeds agree.
- The reference format, for example `PL` plus 12 hex characters. It is sent to billers as their idempotency key, so it must not change after the first real payment.
- Whether the platform fee-income wallet and the agent wallets are seeded rows or created on demand.

## Two concurrency cases still to build

- **Case 1** — the same payment submitted twice charges once and returns the first result. The DDL has the pieces (`payments_idem_uk`, `request_hash`); no code enforces the 409 on a reused key with a different body yet.
- **Case 4** — two payments arriving together when the balance covers only one: one succeeds, the other is `REJECTED`, and the balance never goes negative. Needs the wallet row lock and the ledger-derived balance in `hold_funds`.
