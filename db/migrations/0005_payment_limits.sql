-- 0005: the limits a payment is checked against (FR-18, US-20, US-24).
--
-- Two numbers per verification level: the most one payment may be, and the most
-- a customer may pay in a day. They are a table and not constants because US-24
-- asks an admin to change a limit without a deploy, and because US-02 ties the
-- higher numbers to a level rather than to a code path.
--
-- The values are the ones docs/requirements.md section 3 fixes: 5,000 EGP a day
-- for a Basic account, 30,000 for a Verified one, and 10,000 for a single
-- payment. Note what that means for a Basic account: it can never pay 10,000 in
-- one payment, because its daily limit stops it first. The two limits are
-- deliberately independent - the single-payment limit is the ceiling the brief
-- sets for any payment, and the daily limit is the one the level raises - and a
-- customer who wants the higher daily ceiling is upgraded (US-02), not given a
-- different single-payment rule.
--
-- These rows are seeded here rather than in db/seeds/ because a payment cannot
-- be checked without them: 0002's precedent was to refuse to run when a service
-- had no fee rule, and a limits table that arrives empty would be the same fault
-- with a worse symptom (every payment of every level refused, or none checked).
-- src/core/limits.py still carries the same numbers as a fallback for a database
-- where a row was deleted, and says so.
--
-- One row per level, both levels present. Adding a level later is a new
-- migration that adds a row and widens the CHECK below.

CREATE TABLE payment_limits (
  level text PRIMARY KEY
    CHECK (level IN ('BASIC', 'VERIFIED')),
  single_payment_limit numeric(12,2) NOT NULL
    CHECK (single_payment_limit > 0),
  daily_limit numeric(12,2) NOT NULL
    CHECK (daily_limit > 0),
  updated_at timestamptz NOT NULL DEFAULT now(),
  -- Who last changed it. A claimed id, like every actor in this codebase until
  -- there is an authentication scheme (docs/api-gaps.md, gap 1); the audit log
  -- keeps the full before and after of the change.
  updated_by text
);

INSERT INTO payment_limits (level, single_payment_limit, daily_limit, updated_by) VALUES
  ('BASIC',    10000.00,  5000.00, 'migration 0005'),
  ('VERIFIED', 10000.00, 30000.00, 'migration 0005');
