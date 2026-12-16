# The REST API layer: what it is, and what the service layer still does not expose

`src/api/` is the HTTP layer over the money core. Every route is a thin call into
an existing service function: no route contains SQL, and no route decides what a
payment costs, when money moves or which state a payment may move to. The schema
is committed at `docs/openapi.json` and regenerated with
`python -m scripts.openapi`.

The first pass of this branch built only what the service layer could already
serve and wrote the rest down. Anas then decided the missing service functions
should be written here too, so this file records both: what was closed, and what
is still missing and why.

## 1. The 36 endpoints, and the service function each one calls

| # | Method and path | Service function |
|---|---|---|
| 1 | `GET /health` | none (liveness only) |
| 2 | `POST /billers/topupnet/callback` | `payments.record_callback` (already there) |
| 3 | `POST /customers` | `accounts.register` |
| 4 | `POST /sessions` | `accounts.authenticate` |
| 5 | `POST /customers/{customer_id}/level` | `accounts.set_level` |
| 6 | `POST /payments/quote` | `payments.require_service`, `payments.fee_rules_for_service`, `fees.select_fee_rule`, `fees.quote_fee` |
| 7 | `POST /payments` | `payments.create_payment` |
| 8 | `POST /payments/pay` | `api.routing.biller_for_service`, `payments.pay_bill` |
| 9 | `GET /payments/{reference}` | `payments.get_payment` |
| 10 | `GET /payments/{reference}/events` | `payments.get_payment_history` |
| 11 | `POST /payments/{reference}/refund` | `payments.refund_payment` |
| 12 | `GET /payments/{reference}/biller-status` | `payments.get_payment`, `polling.biller_code`, `BillerInterface.check_status` |
| 13 | `POST /ops/payments/{reference}/hold` | `payments.hold_funds` |
| 14 | `POST /ops/payments/{reference}/send` | `payments.mark_sent` |
| 15 | `POST /ops/payments/{reference}/reject` | `payments.reject_payment` |
| 16 | `POST /ops/payments/{reference}/release` | `payments.release_hold` |
| 17 | `POST /ops/payments/{reference}/outcome` | `payments.apply_biller_outcome` |
| 18 | `GET /wallets/{wallet_id}` | `payments.get_wallet_balance` |
| 19 | `GET /wallets/{wallet_id}/ledger` | `payments.ledger_history` |
| 20 | `POST /wallets/{wallet_id}/topups` | `payments.top_up_card` or `payments.agent_cash_top_up` |
| 21 | `GET /billers` | `catalogue.billers_with_services` plus `billers.registry.BILLER_CLASSES` |
| 22 | `POST /billers/{code}/inquiry` | `billers.registry.build_biller`, `BillerInterface.inquiry` |
| 23 | `GET /fees/commission` | `fees.commission_for` |
| 24 | `GET /reconciliation/due` | `polling.due_payments` |
| 25 | `POST /reconciliation/poll` | `polling.poll_due` |
| 26 | `POST /reconciliation/payments/{reference}` | `polling.poll_payment` |
| 27 | `GET /notifications/deliveries` | `notifications.service.default_notifier().deliveries` |
| 28 | `POST /admin/billers` | `catalogue.create_biller` |
| 29 | `PATCH /admin/billers/{code}` | `catalogue.update_biller` |
| 30 | `POST /admin/billers/{code}/disable` | `catalogue.disable_biller` |
| 31 | `POST /admin/billers/{code}/services` | `catalogue.create_service` (with `fees.create_rule`) |
| 32 | `PATCH /admin/billers/{code}/services/{service_id}` | `catalogue.update_service` |
| 33 | `POST /admin/billers/{code}/services/{service_id}/disable` | `catalogue.disable_service` |
| 34 | `POST /admin/billers/{code}/services/{service_id}/fee-rules` | `fees.create_rule` |
| 35 | `PUT /admin/limits/{level}` | `limits.set_limits` |
| 36 | `GET /admin/audit` | `audit.history` |

## 2. What this branch closed

- **Registration and verification level (US-01, US-02).** `src/core/accounts.py`:
  `register` writes the customer and its wallet in one transaction at the basic
  level, `authenticate` checks a scrypt hash with a salt per account, `set_level`
  writes the level the payment path reads.
- **Top-up by card and by agent cash, and wallet history (US-04, US-05, US-03).**
  `payments.top_up_card`, `payments.agent_cash_top_up` and
  `payments.ledger_history`, plus `payments.customer_for_wallet` so no route has to
  translate a wallet into an owner itself.
- **The end-to-end pay path (US-10).** `src/api/routing.py` resolves a service to
  its adapter, and `POST /payments/pay` runs `pay_bill`. The lookup lives in the
  API layer because hard case 8 forbids the money core and the adapters from
  importing each other, and joining them is a composition decision.
- **A fee quote before paying (US-09).** `payments.fee_rules_for_service` and
  `payments.require_service` are public now, so a quote runs the same three steps
  a payment runs.
- **The catalogue with services (US-08).** `src/catalogue.py` reads `billers`,
  `biller_services` and `required_fields`, drops disabled billers and disabled
  services, and marks a biller with no adapter as unpayable.

## 3. Gaps that remain

### Gap 1: identity exists, authentication does not

`POST /sessions` checks a password and answers with a customer id and a null
token. There is no session, token or API key anywhere in the app, so every route
still trusts its caller: `customer_id`, `agent_id`, `wallet_id` and the
`approved_by` on a refund all come from the request body. That is why the state
machine's steps sit under `/ops/payments`, and why a refund can be told who
approved it.

Needed: a token scheme (an opaque session row, or a signed token), an auth
dependency that resolves it to a customer, and role checks for the `/ops` and
admin routes. Until then the API is a trusted-network surface.

### Gap 2: no biller or service management (US-07) - closed

The catalogue could be read and not written. Closed: `POST /admin/billers`,
`PATCH /admin/billers/{code}`, `POST /admin/billers/{code}/disable`, and the same
three for services, all on `src/catalogue.py` (`create_biller`, `update_biller`,
`disable_biller`, `create_service`, `update_service`, `disable_service`).

A service is created with the fee rule that prices it, in one transaction. A
service with no rule is a service every payment to which fails, so it is not a
state the API can create; `POST /admin/billers/{code}/services` therefore takes
the rule with the service.

### Gap 3: no admin fee-rule management (US-24) - closed

`fees.create_rule` writes a rule, and `POST /admin/billers/{code}/services/{service_id}/fee-rules`
exposes it. The rule is validated by the engine that will price payments with it
(`FeeRule.strategy`), so a rule that cannot be priced is a 400 rather than a
failed payment later. `limits.set_limits` and `PUT /admin/limits/{level}` do the
same for the two limits.

Two things a reviewer should know before using it:

* **A rule written for the same day as an existing rule does not override it.**
  `select_fee_rule` charges the lower of two rules that start on the same day and
  logs an anomaly (0002). A fee change therefore supersedes a rule that started
  *earlier*; changing a fee on the day the previous rule started needs a later
  `effective_from`. Nothing here changes that behaviour, which is deliberate:
  charging the higher of two same-day rules is the thing the rule was written to
  prevent.
* **There is no `update_rule` or `delete_rule`.** A wrong rule is superseded by a
  later one, the way `db/migrations` supersedes a migration with a new file. That
  keeps every price that was ever charged explainable from the rows.

### Gap 4: no payment search or list (US-22)

One payment by reference and its history are there. Listing a customer's payments,
a day's payments, or the payments in one state is not, though
`payments_customer_created_idx` and `payments_service_created_idx` exist for
exactly those queries.

Needed: `payments.search(conn, customer_id=None, state=None, since=None, until=None, limit=...)`.

### Gap 5: reconciliation is the re-query pass, not the settlement file (US-29)

There is no settlement reader and no comparison function, and no `settlement`
module anywhere in `src`. `/reconciliation` exposes the 1/5/15 minute re-query
pass, which is the other half of the same story.

Needed: a `settlement` module that reads the file and returns the three difference
lists (in the file but not Completed, Completed but not in the file, amount
mismatch).

### Gap 6: notifications are not persisted (closed by the broker step)

`Notifier` kept its `Delivery` records in a list on the instance, in one process,
so `GET /notifications/deliveries` showed what this worker sent and nothing else.

Closed: `db/migrations/0003_notification_deliveries.sql` adds the table and the
notification worker writes every message to it before the first attempt and after
the last one (`src/notifications/store.py`). What remains is the route:
`GET /notifications/deliveries` still reads the in-process notifier, so in the
stack it reports nothing while the table holds the real record. The route needs a
new contract test before it can be pointed at the table; see
[docs/message-broker.md](message-broker.md#what-is-still-in-process-and-why).

### Gap 7: no limits and no velocity rule (US-20, US-21) - limits closed, velocity open

`errors.LimitExceeded` existed and nothing raised it. Closed for the two limits
FR-18 asks for: `db/migrations/0005_payment_limits.sql` holds one row per
verification level with the single-payment and daily limits, `src/core/limits.py`
reads and enforces them, and `create_payment` calls it before anything is
written, so a payment over a limit is refused with a reason and never reaches a
biller. The numbers are configuration, not constants, because US-24 asks an
admin to change a limit without a deploy.

Still open: the velocity rule (FR-19, US-21, a Should). More than five payments
in 60 seconds should block the account for ten minutes. It is a separate rule
with its own state (a block that expires), it needs a column or a query over
`payments`, and the decision requirements ambiguity 2 records - every attempt
counts toward velocity, only non-rejected payments count toward the daily limit -
means it cannot share the daily query as it stands. Nothing here implements it,
and nothing pretends to.

### Gap 8: no audit log for admin actions (US-25) - closed for money, open for identity

`payment_events` records payment state changes, and it has no place for who
asked. Closed for money movements: `db/migrations/0004_audit_log.sql` adds
`audit_log` and `src/core/audit.py` writes one row per ledger entry, in the same
transaction as the entry. Because every ledger row in the system is written by
one function (`payments._ledger_entry`), NFR-5's "100% of money movements have an
audit record" is a property of the code rather than of remembering to call the
log. The table refuses `UPDATE` and `DELETE`, so a record cannot be rewritten
through the API or around it, and an audit write that fails fails the movement
with it: money that cannot be recorded does not move.

What remains open is the "who" that gap 1 describes. The actor on a row is the
id a request body claimed, and `authenticated` is false on every row written
today. The column exists so that the day a token scheme lands, a proven actor and
a claimed one are distinguishable without rewriting the log, and so that no row
written before then can be mistaken for a proven one.

### Gap 9: a quirk in the core's first event, rendered as it is

`create_payment` writes the first `payment_events` row with `from_state` set to the
state the row was inserted in, so a new payment's history reads
`INITIATED -> INITIATED`, while `db/migrations/0001_money_core.sql` says
`from_state` is null on the first event. Left alone: the migration is frozen, and
changing it now would rewrite event rows that already exist.

## 4. Decisions worth knowing before reviewing

- **Money is a decimal string on the wire.** A JSON number arrives in Python as a
  float, and a float has already lost the value, so `schemas.Money` refuses a
  float with a 400 and requires `"250.00"`. Responses render two decimals, so `0`
  and `0.00` never both appear, and the OpenAPI schema says string.
- **A bad request is 400, not 422.** FastAPI answers a model validation failure
  with 422 by default. One status family per kind of fault is easier for a client
  than two, so `errors.install` maps it to 400 and names the field.
- **Routes are `def`, not `async def`.** psycopg is synchronous; a blocking call
  inside `async def` would stall the event loop for every other request. FastAPI
  runs `def` routes in its threadpool.
- **The polling routes take an autocommit connection.** `poll_due` refuses
  anything else, because its per-payment transaction would otherwise be a
  savepoint and the pass would never commit.
- **The service-to-adapter lookup is in the API layer, not the core.** Hard case 8
  forbids the money core and the adapters from importing each other in either
  direction, and `tests/test_hard_case_8_new_biller.py` enforces it.
- **A biller with no adapter is listed, not hidden.** `GET /billers` marks it
  `adapter: false`, because hiding it would hide a configuration fault.
- **`/ops/payments` is not a customer surface.** It exposes the state machine's
  own steps for support tooling, and gap 1 is why nothing stops a customer from
  calling them.
- **`/admin` is not a protected surface either.** Every admin write requires an
  `actor_id` and every one of them records it, but the id is whatever the caller
  said. Requiring it is not security; it is the difference between an audit log
  that says who asked and one that says nothing. Until gap 1 is closed, the admin
  routes are exactly as exposed as the rest of the API.
- **The audit log is written where the money moves, not where the request
  arrives.** The row is written by `payments._ledger_entry`, inside the movement's
  own transaction, so an audit failure is a failed movement and not a warning in
  a log nobody reads. See gap 8.