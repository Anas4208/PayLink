# The REST API layer: what it is, and what the service layer does not expose

`src/api/` is the HTTP layer over the money core. Every route is a thin call into
an existing service function: no route contains SQL, and no route decides what a
payment costs, when money moves or which state a payment may move to. The
schema is committed at `docs/openapi.json` and regenerated with
`python -m scripts.openapi`.

This file is the part of the job that could not be done without changing
`src/core` or reaching around it. It is written down rather than worked around,
because a route that writes its own SQL would be a second, unreviewed copy of the
rules the money core exists to own.

## 1. The 20 endpoints, and the service function each one calls

| # | Method and path | Service function |
|---|---|---|
| 1 | `GET /health` | none (liveness only) |
| 2 | `POST /billers/topupnet/callback` | `payments.record_callback` (already there) |
| 3 | `POST /payments` | `payments.create_payment` |
| 4 | `GET /payments/{reference}` | `payments.get_payment` |
| 5 | `GET /payments/{reference}/events` | `payments.get_payment_history` |
| 6 | `POST /payments/{reference}/refund` | `payments.refund_payment` |
| 7 | `GET /payments/{reference}/biller-status` | `payments.get_payment`, `polling.biller_code`, `BillerInterface.check_status` |
| 8 | `POST /ops/payments/{reference}/hold` | `payments.hold_funds` |
| 9 | `POST /ops/payments/{reference}/send` | `payments.mark_sent` |
| 10 | `POST /ops/payments/{reference}/reject` | `payments.reject_payment` |
| 11 | `POST /ops/payments/{reference}/release` | `payments.release_hold` |
| 12 | `POST /ops/payments/{reference}/outcome` | `payments.apply_biller_outcome` |
| 13 | `GET /wallets/{wallet_id}` | `payments.get_wallet_balance` |
| 14 | `GET /billers` | `billers.registry.BILLER_CLASSES` |
| 15 | `POST /billers/{code}/inquiry` | `billers.registry.build_biller`, `BillerInterface.inquiry` |
| 16 | `GET /fees/commission` | `fees.commission_for` |
| 17 | `GET /reconciliation/due` | `polling.due_payments` |
| 18 | `POST /reconciliation/poll` | `polling.poll_due` |
| 19 | `POST /reconciliation/payments/{reference}` | `polling.poll_payment` |
| 20 | `GET /notifications/deliveries` | `notifications.service.default_notifier().deliveries` |

## 2. The gaps

Each one names the endpoint the brief wants, why it cannot be built from the
service layer, and the function that would unblock it. Every proposal is an
addition to `src/core` (or a new module beside it), which is why none of them is
here.

### Gap 1: no identity, so no registration and no verification level

US-01 (register) and US-02 (upgrade to Verified) have no service function.
`customers.password_hash` and `customers.level` exist in the schema, but nothing
in `src/core` creates a customer, hashes a password, checks one, or changes a
level. There is also no session, token or API key anywhere in the app.

The consequence is bigger than two missing endpoints: every route that takes a
`customer_id`, an `agent_id`, an `approved_by` or a `wallet_id` trusts the
caller, because there is nothing to authenticate against. That is why the
state machine's steps sit under `/ops/payments` with a docstring saying so, and
why `POST /payments/{reference}/refund` can be told who approved a refund.

Needed: `accounts.register(conn, phone, password)`, `accounts.authenticate(conn,
phone, password)`, `accounts.set_level(conn, customer_id, level)`, plus a
credential an auth dependency can check.

### Gap 2: no top-up, and no wallet history

US-04 (card top-up), US-05 (agent cash top-up) and the history half of US-03
have no service function. Nothing in `src/core` writes a `TOPUP_CARD` or
`AGENT_CASH_*` ledger entry, and nothing lists a wallet's ledger rows. The test
suite does the first with raw SQL in `tests/conftest.py`, which is exactly the
reaching around this layer must not do.

Needed: `payments.top_up_card(conn, wallet_id, amount, ...)`,
`payments.agent_cash_top_up(conn, agent_id, customer_id, amount)` and
`payments.ledger_history(conn, wallet_id, limit)`.

### Gap 3: no way to reach the end-to-end pay path

`payments.pay_bill(conn, cmd, biller, notifier=None)` is the whole path the brief
describes in US-10: create, hold, send, call the biller, apply the answer. It
needs the biller adapter before it runs.

The only service function that maps a payment to its biller is
`polling.biller_code(conn, payment)`, and it takes a `Payment` that does not
exist until `create_payment` has already run. Taking the biller code from the
client instead would let a request name ElectroCo for an AquaCo service, which is
a money correctness hole, so `POST /payments/pay` is left out rather than
guessed at. `POST /payments` creates, and the `/ops/payments` steps drive the
rest.

Needed: `billers.biller_for_service(conn, service_id) -> BillerInterface`, or
`payments.pay_bill_for_service(conn, cmd, notifier=None)` that resolves the
adapter itself.

### Gap 4: no fee quote, because the fee rules have no public reader

US-09 wants the amount, the fee and the total before the customer pays.
`fees.fee_for_service(rules, service_id=..., amount=...)` is pure and needs the
service's rules, and the only thing that reads `fee_rules` rows is
`payments._fee_rules`, which is private. A quote endpoint would have to run that
query itself.

Needed: `payments.fee_rules_for_service(conn, service_id) -> list[FeeRule]`, or
`fees.quote_for_service(conn, service_id, amount)`.

### Gap 5: the catalogue knows adapters, not services

US-08 wants each biller with its services, their required input fields and their
min and max amounts. Those live in `billers`, `biller_services` and
`required_fields`, and no service function reads them. `GET /billers` therefore
lists the adapters the app can talk to (code and name) and says nothing about
services, so a client cannot learn that a meter number is what ElectroCo needs.

Needed: `catalogue.billers_with_services(conn)`.

### Gap 6: no admin fee-rule management

US-24 (change fees and limits without redeploying) has no create or update
function, and `admin_users` has no service layer at all. The engine already has
the checks a write needs (`FeeRule.strategy` refuses a promotion with no end
date, `select_fee_rule` logs an anomaly when two rules start the same day), but
nothing writes a rule.

Needed: `fees.create_rule(conn, service_id, kind, params, promo_start, promo_end,
effective_from)` and `fees.update_rule(conn, rule_id, ...)`.

### Gap 7: no payment search or list

US-22 asks support to find a payment and see its history. History is there
(`GET /payments/{reference}/events`), and so is one payment by reference, but
there is no way to list a customer's payments, a day's payments, or the payments
in one state. The `payments_customer_created_idx` and `payments_service_created_idx`
indexes exist for exactly those queries and nothing uses them.

Needed: `payments.search(conn, customer_id=None, state=None, since=None, until=None, limit=...)`.

### Gap 8: reconciliation is the re-query pass, not the settlement file

US-29 wants a nightly report of the differences against the biller's settlement
file (in the file but not Completed, Completed but not in the file, amount
mismatch). There is no settlement reader and no comparison function, and no
`settlement` module anywhere in `src`. What `/reconciliation` exposes is the
1/5/15 minute re-query pass, which is the other half of the same story.

Needed: a `settlement` module that reads the file and returns the three
difference lists.

### Gap 9: notifications are not persisted

`Notifier` keeps its `Delivery` records in a list on the instance, in one
process. `GET /notifications/deliveries` therefore shows what this worker sent,
and a second worker's messages are invisible to it. There is no table for a
delivery.

Needed: a deliveries table and `notifications.record(conn, ...)` /
`notifications.recent(conn, limit=...)`.

### Gap 10: no limits and no velocity rule

US-20 (5,000 EGP a day for Basic, 30,000 for Verified) and US-21 (more than five
payments in 60 s blocks the account for ten minutes) have no implementation.
`errors.LimitExceeded` exists and `create_payment`'s docstring says it raises it,
but nothing raises it, and the schema has no limit or velocity columns. The API
maps the error to 409 already, for the day the core grows one.

### Gap 11: no audit log for anything but payment state changes

US-25 wants every money movement and every admin action recorded.
`payment_events` records the first kind. Nothing records who called an admin or
ops route, which follows from gap 1: there is no "who" to record.

### Gap 12: a quirk in the core's first event, rendered as it is

`create_payment` writes the first `payment_events` row with `from_state` set to
the state the row was inserted in, so a new payment's history reads
`INITIATED -> INITIATED`. `db/migrations/0001_money_core.sql` says `from_state`
is null on the first event. The API renders what the core wrote and the test says
so; changing it would mean changing `src/core`, which this branch does not do.

## 3. Decisions worth knowing before reviewing

- **Money is a decimal string on the wire.** A JSON number arrives in Python as a
  float, and a float has already lost the value, so `schemas.Money` refuses a
  float with a 400 and requires `"250.00"`. Responses render two decimals, so
  `0` and `0.00` never both appear.
- **A bad request is 400, not 422.** FastAPI answers a model validation failure
  with 422 by default. One status family per kind of fault is easier for a client
  than two, so `errors.install` maps it to 400 and names the field.
- **Routes are `def`, not `async def`.** psycopg is synchronous; a blocking call
  inside `async def` would stall the event loop for every other request. FastAPI
  runs `def` routes in its threadpool.
- **The polling routes take an autocommit connection.** `poll_due` refuses
  anything else, because its per-payment transaction would otherwise be a
  savepoint and the pass would never commit.
- **`/ops/payments` is not a customer surface.** It exposes the state machine's
  own steps for support tooling. Until gap 1 closes, nothing distinguishes a
  support caller from a customer, and the docstrings say so.
- **The callback route is unchanged.** It was already there and already correct;
  this branch only moved it into the same error contract by leaving it alone.
