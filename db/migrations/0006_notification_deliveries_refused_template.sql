-- 0006: the refusal template, which 0003 left out (US-21, US-23; FR-18, FR-19, FR-21).
--
-- 0003 wrote the template check from the three templates that existed when it was
-- written: payment_processing, payment_completed and payment_failed. The code has
-- four. src/notifications/models.py:PAYMENT_REFUSED is a payment refused before it
-- was made - over a limit, too fast, from a blocked account - which is not a
-- failure with money to give back, so src/notifications/templates.py words it
-- separately ("PayLink could not take this payment", nothing promised back).
--
-- The fourth value could therefore never be stored. The worker's INSERT raised
-- CheckViolation on notification_deliveries_template_check, handle() raised before
-- it could answer, and the AMQP consumer nacked the event with requeue=True: the
-- message came back at the head of the queue for ever, and at prefetch 1 nothing
-- behind it was delivered either. A refused payment was never notified and the
-- notification worker stopped making progress.
--
-- The constraint is replaced, not dropped: the column still takes only the values
-- the code can produce, and nothing it cannot. This list must equal Template in
-- src/notifications/models.py; tests/test_migrate_db.py asks the database about
-- every value the enum has, so the next template added without a migration fails
-- there instead of in the worker.

ALTER TABLE notification_deliveries
  DROP CONSTRAINT notification_deliveries_template_check;

ALTER TABLE notification_deliveries
  ADD CONSTRAINT notification_deliveries_template_check
  CHECK (template IN ('payment_processing', 'payment_completed', 'payment_failed',
                      'payment_refused'));
