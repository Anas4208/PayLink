-- One row per customer message, written by the notification worker.
--
-- Before this table a delivery lived in a list on a Notifier instance, in the
-- process that queued it (docs/api-gaps.md, gap 6): a worker restart forgot
-- every attempt and every SENT/UNDELIVERED outcome. Now the attempt count and
-- the outcome are a row, so a worker that is replaced mid-retry carries on from
-- the attempt it reached instead of starting the four attempts again, and an
-- undelivered message stays undelivered instead of becoming a message nobody
-- ever tried.
--
-- message_key is the identity of the message: template, channel, payment
-- reference and recipient. It is UNIQUE on purpose. The broker delivers at least
-- once, and the payment path may publish the same fact twice (a replayed
-- idempotency key, a re-query settling a payment that a callback already
-- settled), so the worker inserts on this key and finds the existing row rather
-- than sending a second SMS. The cost is that the same template to the same
-- recipient about the same payment can only ever be one delivery: a real product
-- that wants to say "your payment is late" twice needs an occurrence in the key,
-- and this does not.
--
-- payment_reference is not a foreign key: a delivery is the record of what this
-- system said, and it has to stay readable even if the payment row it is about
-- is archived out of payments later. Support looks a delivery up by the
-- reference a customer quotes, which is what the index is for.

CREATE TABLE notification_deliveries (
  id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  message_key text NOT NULL UNIQUE,
  channel text NOT NULL CHECK (channel IN ('sms', 'email', 'push')),
  template text NOT NULL CHECK (template IN ('payment_processing', 'payment_completed',
                                              'payment_failed')),
  recipient text NOT NULL,
  subject text,
  body text NOT NULL,
  payment_reference text,
  -- PENDING until the worker has an answer: SENT after a provider accepted it,
  -- UNDELIVERED after the last attempt failed (brief section 2.6).
  status text NOT NULL DEFAULT 'PENDING'
    CHECK (status IN ('PENDING', 'SENT', 'UNDELIVERED')),
  attempts smallint NOT NULL DEFAULT 0 CHECK (attempts >= 0),
  last_error text,
  created_at timestamptz NOT NULL DEFAULT now(),
  updated_at timestamptz NOT NULL DEFAULT now()
);

CREATE INDEX notification_deliveries_created_idx
  ON notification_deliveries (created_at DESC);

CREATE INDEX notification_deliveries_reference_idx
  ON notification_deliveries (payment_reference)
  WHERE payment_reference IS NOT NULL;

CREATE INDEX notification_deliveries_status_idx
  ON notification_deliveries (status)
  WHERE status <> 'SENT';
