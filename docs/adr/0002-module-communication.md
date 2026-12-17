# ADR 0002: Modules call each other in process, with a broker at the two edges

Status: accepted. Recorded 2026-12-17; decided with the Phase 2 plan and implemented
for Notifications and Reconciliation on 2026-12-16. Applies to how modules talk.

## Context

The brief's section 3.4 asks for at least one asynchronous flow and for
Notifications and Reconciliation to evolve "through a message broker or event bus
(or an equivalent service split), running in docker compose", with an
architecture decision record explaining the choice and the alternatives.

Before this decision, Notifications was a `threading.Thread` inside the API
process and Reconciliation was a script (`scripts/poll.py`) that nothing in
Compose ran. A payment left `Unknown` by a biller timeout waited for a person to
run it, and a delivery record lived in one process's memory.

The constraint that shapes everything else: a provider must never be able to
fail, roll back or delay a payment (hard case 5).

## Decision

Modules call each other directly, in process, through their public functions.
Two modules are workers behind RabbitMQ:

- `notification.requested`, published by the payment path after a payment
  settles (and by the reconciliation worker when a pass settles one), consumed
  by the `notifications` worker;
- `reconciliation.requested`, published by the reconciliation worker's ticker
  and by `python -m scripts.poll --enqueue`, consumed by the `reconciliation`
  worker.

One durable direct exchange, `paylink.events`, one durable queue per event type,
persistent messages, manual acknowledgement with `prefetch_count=1`, and
nack-with-requeue. Each worker is its own image with its own Dockerfile, in its
own Compose service. The detail is in
[`docs/message-broker.md`](../message-broker.md).

## Options considered

### A. A broker only for the two named modules (chosen)

- The payment path keeps one transaction boundary and one call stack for the
  money; the two modules that can be slow, retry, or outlive a request move out.
- A worker can be restarted or replaced while payments continue; a message
  published while no worker is running waits in a durable queue.
- The retry count and the outcome live in `notification_deliveries`, so the
  four attempts survive a worker restart.

Costs: two more runnable components and a broker to operate; the handoff from
the payment path to the broker is still in process (`notify()` queues, a
background thread publishes), so a crash in that window loses the event. Closing
it needs a transactional outbox inside the payment transaction.

### B. Every module over the broker

- One communication style, uniform tracing, every module independently
  deployable.
- Money operations become messages: a quote, a hold and a charge would each be a
  round trip with its own failure modes, and the payment would lose the single
  transaction that makes its invariants provable.

Costs, at this size, are larger than the benefit: a request that needs four
facts would make four hops, and the test suite would need a broker to prove a
balance.

### C. Everything in process, no broker

- Simplest to run: one process, no queue, nothing to configure.
- Nothing reconciles unless a person runs a script; a notification attempt dies
  with the process; the brief's evolution requirement is not met.

Costs: the two failure modes the brief grades hardest, an `Unknown` payment that
needs a re-query and a delivery that must be retried, would depend on someone
being at a terminal.

## Consequences

- `docker compose up --build` still starts the whole stack, and the queue is
  visible at `http://localhost:15672`.
- With `PAYLINK_BROKER_URL` unset (a laptop, the test suite) `default_publisher()`
  returns the in-process notifier, so the pre-broker behaviour is still reachable
  and still tested.
- What is deliberately still in process is written down in
  [`docs/message-broker.md`](../message-broker.md#what-is-still-in-process-and-why):
  the handoff, the fake providers, and the injectable notifier.
- The next step, if the handoff window matters, is a transactional outbox in
  `src/core/payments.py`: one row written inside the payment's own transaction,
  published by a relay afterwards.
