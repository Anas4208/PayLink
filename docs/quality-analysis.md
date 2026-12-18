# Quality analysis: performance, availability and modifiability

One page on the architecture chosen in [ADR 0001](adr/0001-architecture-style.md),
with the numbers that back it and the defects that are known rather than hidden.
Measured results, with their conditions, are in
[`docs/non-functional-results.md`](non-functional-results.md).

## Performance

The synchronous cost of a payment is a handful of indexed statements plus the
biller call. The biller call dominates: ElectroCo answers in under a second in
normal mode, AquaCo takes 2 to 4 seconds, and the deadline is 10. So the knobs
that matter are the deadline, the connection pool and the per-wallet lock, not
the query plan.

Measured: 6,000 of 6,000 payments completed in a 60-second window at 100
payments/s offered, 99.967 completed/s across the window, steady-state mean
99.982/s over t = 2 to 58 s, worst second 99/s. In-flight requests reached 390 of the 512 the
harness wanted, which is the database's `max_connections` of 400 rather than a
limit of the app.

Two defects are known and recorded rather than fixed:

- **The payment route holds one transaction across the biller call.** The request
  connection is not in autocommit mode, so the core's `with conn.transaction()`
  blocks are savepoints and the commit happens after the route returns. The
  customer's wallet row therefore stays locked for the length of the biller call:
  in a same-wallet probe an AquaCo payment took 3.019 s while a simultaneous
  ElectroCo call took 3.034 s. The fix is the autocommit connection the polling
  pass already uses.
- **A connection per request, no pool.** Fine at the measured rate, where the
  database connection limit binds first, and the first thing to change for a
  second app instance.

## Availability

One API process, one PostgreSQL, one RabbitMQ: each is a single point of failure,
and the Compose stack has no redundancy. What the architecture does buy:

- **A biller outage is contained.** With ElectroCo waiting 12 seconds, 3 of 3
  healthy billers completed on separate wallets and the ElectroCo payment ended
  `Unknown` with its hold intact. Within one wallet the lock above does serialize
  the calls, which is the cost of the containment.
- **The asynchronous half survives a restart.** A message published while no
  worker is running waits in a durable queue, and a delivery's attempt count is a
  row, so a worker replaced after attempt two makes attempts three and four.
- **The money is never invented.** An `Unknown` payment is never refunded
  automatically; it is re-queried at 1, 5 and 15 minutes and then flagged by
  reconciliation. A system that is unsure says so and waits, which is the
  behaviour a wallet needs.

What is missing: a second app instance (pooled connections and the shared biller
state the Compose stack already points at), and a database and broker that are
not single containers.

## Modifiability

The evidence is two changes, not an opinion:

- **ElectroCo v2** (new units, new field names, signed requests) changed three
  files and added one document, with the core, the API and every EGP test
  unchanged: [`docs/electroco-v2-change.md`](electroco-v2-change.md).
- **NetCo**, a fifth biller with a different protocol (daily CSV batch), added
  one adapter, one registry line, one environment entry and two test files, and
  touched no file in the money core or the API.

A new fee kind is a class and a row, because fees are read from the database. A
new notification channel is a template and a provider. The limit that does not
scale is the number of modules that share the payment transaction: every module
that must commit with the payment adds to the one function that holds it, and the
fix for that is the transaction boundary above, not another abstraction.
