# Notifications and reconciliation through a message broker

Brief section 3.1: "Then evolve Notifications and Reconciliation through a
message broker or event bus (or an equivalent service split), running in docker
compose." This is what that step is, why each choice was made, and what it does
not fix.

## The queue

**RabbitMQ**, one container in `docker-compose.yml`, AMQP 0-9-1 through `pika`.

Why RabbitMQ and not something else: it is one container with no account and no
paid service, it is the queue a reviewer expects behind "message broker", and its
management image gives the demo a page where the exchange, the queues and the
published events are visible. Kafka would be heavier for two queues and would
need a second container for the UI. A database table used as a queue would have
been simpler, but it would also have meant writing a consumer loop, an ack
protocol and a redelivery rule that RabbitMQ already has and has tested.

What is relied on, and nothing more:

- one durable direct exchange, `paylink.events`, and one durable queue per event
  type, so a message published while no worker is running waits instead of being
  dropped;
- persistent messages (`delivery_mode=2`), so a broker restart keeps them;
- manual acknowledgement with `prefetch_count=1` and nack-with-requeue on
  failure: one event in flight per worker, and an event whose handler failed goes
  back on the queue for the next consumer.

```
exchange  paylink.events (direct, durable)
  routing key notification.requested   -> queue paylink.notifications.deliver
  routing key reconciliation.requested -> queue paylink.reconciliation.poll
```

## The events

Both are facts, not instructions to a named process: "this customer has something
to be told" and "one re-query pass is due". Either can be published by anything
that can reach the exchange, which is what lets `scripts/poll.py --enqueue` ask
for a pass from cron without knowing what a worker is.

| Event | Payload | Published by | Consumed by |
| ----- | ------- | ------------ | ----------- |
| `notification.requested` | `message_key`, `to`, `template`, `body`, `channel`, `subject`, `reference`, `created_at` | `pay_bill` after the payment is committed; `ReconciliationWorker` when a pass settles a payment; `scripts/poll.py` for the same reason | `notifications` worker |
| `reconciliation.requested` | `limit` | the reconciliation worker's ticker every `PAYLINK_POLL_INTERVAL_SECONDS`; `scripts/poll.py --enqueue` | `reconciliation` worker |

The body is JSON and nothing else. The two sides are separate processes in
separate images, so an event has to carry everything the other side needs: there
is no shared object to fall back on.

## What is idempotent, and what is not

**The message key.** A notification's `event_id` is not random: it is
`template:channel:reference:to`, which is also the unique key of the row in
`notification_deliveries`. The worker inserts on that key and finds the row that
already exists instead of sending a second SMS. So:

- the payment path publishing the same fact twice (a replayed idempotency key, a
  re-query settling a payment a callback had already settled) is one delivery;
- a broker redelivery of an unacked message is one delivery;
- the same template to the same recipient about the same payment can only ever be
  one delivery. A product that wants to say "your payment is late" twice needs an
  occurrence in the key, and this does not have one.

**The attempts.** `record_attempt` writes the attempt number and the error before
the backoff, so the four attempts from section 2.6 are four attempts across the
life of the message, not four per worker. A worker replaced after attempt two
makes attempts three and four and then writes `UNDELIVERED`.

**The pass.** `reconciliation.requested` has a random id, because asking for a
pass twice is asking for two passes. The pass itself is idempotent in the way that
matters: `next_check_at` on the payment row decides who is due, and
`apply_biller_outcome` refuses a second answer for a settled payment, so a pass
that runs twice does not settle anything twice. Publishing two receipts for the
same payment is caught by the message key above.

**What is not exactly-once.** If a worker dies between the provider accepting a
message and the outcome being written, the redelivered event sees `PENDING` and
sends again. That window cannot be closed without a provider that supports
idempotency keys, and none of the fakes here do. Delivery is at-least-once, the
duplicate is visible in the table (two attempts, one row), and this is the
standard trade rather than an oversight.

## The components

| Service | Image | Dockerfile | What it does |
| ------- | ----- | ---------- | ------------ |
| `broker` | `rabbitmq:3.13-management` | - | the queue |
| `app` | `paylink` | `Dockerfile` | the API; publishes events, consumes nothing |
| `notifications` | `paylink-notifications` | `Dockerfile.notifications` | consumes `notification.requested`, delivers, records the outcome |
| `reconciliation` | `paylink-reconciliation` | `Dockerfile.reconciliation` | ticks, consumes `reconciliation.requested`, runs the pass, publishes what it settled |

Each worker has its own Dockerfile, as the brief asks, and installs
`requirements-worker.txt` rather than the app's requirements: no FastAPI, no
uvicorn, no test tools.

`scripts/deploy.sh` builds and tags all three images with the commit, and the
deploy overlay pins all three, so a rollback puts back the app and both workers
together. A worker left on an old image is a notification sent by code that was
replaced.

## What is still in-process, and why

Three things, and none of them can be fixed without touching the money core or a
provider contract:

1. **The handoff from the payment path to the broker.** `notify()` puts the event
   on an in-process queue and returns; a background thread publishes it. If the
   API process dies in the milliseconds between the payment committing and the
   event reaching RabbitMQ, that message is lost. Closing it needs the event row
   written inside the payment's own transaction - a transactional outbox in
   `src/core/payments.py`, which is the money core's transaction and is out of
   bounds for this step. What the broker does fix is the other side: once the
   broker has the event, the worker can die as often as it likes.
2. **The providers.** SMS, email and push are still `LoggingChannel` and the fake
   providers in `src/notifications/providers.py`. The broker moved where the
   attempt is made, not what it is made against. Nothing here needs a credential,
   which is what makes the hard-case-5 test runnable.
3. **The in-process `Notifier`.** `src/notifications/service.py` is still there and
   still what a caller can inject through `pay_bill(..., notifier=...)`. That is
   deliberate: the hard-case-5 tests pass a `Notifier` and must keep passing, and
   an injection point that changes shape is a signature change in the money core.
   With `PAYLINK_BROKER_URL` unset - a laptop, the test suite - `default_publisher()`
   returns that same `Notifier`, so the pre-broker behaviour is still reachable and
   still tested.

Two smaller things worth knowing:

- `GET /notifications/deliveries` still reads the in-process notifier, so in the
  stack it now returns an empty list while the real record is the
  `notification_deliveries` table. Changing the route breaks its existing
  contract test, so it is left for the API step; the table is what support should
  read today.
- The reconciliation worker's ticker publishes through the same `AmqpBroker` the
  app uses, guarded by a lock, because pika's blocking connection is not
  thread-safe.
