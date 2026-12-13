-- 0002: fee_rules.effective_from, and a promotion must end.
--
-- Until now the lookup decided which of two rules for a service was the newer
-- one by created_at, which makes "written later" and "starts later" the same
-- thing. They are not: a rule entered today can start next month. effective_from
-- is the day a rule starts applying. created_at keeps its meaning, the day the
-- row was written, and stays the last tie-break between rows that start the
-- same day.
--
-- Existing rows keep the behaviour they have today: the day they were written.

ALTER TABLE fee_rules ADD COLUMN effective_from date;

UPDATE fee_rules SET effective_from = created_at::date;

ALTER TABLE fee_rules
  ALTER COLUMN effective_from SET NOT NULL,
  ALTER COLUMN effective_from SET DEFAULT CURRENT_DATE;

-- The lookup filters on service_id and orders on effective_from, so this one
-- composite answers it; 0001's fee_rules_service_idx on (service_id) alone has
-- nothing left to do and is dropped rather than left to be maintained on every
-- write for no read.
CREATE INDEX fee_rules_service_start_idx
  ON fee_rules (service_id, effective_from DESC);

DROP INDEX fee_rules_service_idx;

-- A promotion must end (Anas, 13 Dec). Two things in the data would break the
-- new rules below, so the migration names them instead of failing obscurely.
--
-- This one cannot be worked around: the CHECK cannot be created while such a
-- row exists. Closing it means choosing an end date, or deleting the row, and
-- either one changes what a customer is charged, so the migration stops and
-- asks rather than picking for you.
-- (BEGIN shares the DECLARE line: the runner refuses a line that opens with a
-- transaction keyword, and a DO body needs one.)
DO $$
DECLARE offenders text; BEGIN
  SELECT string_agg(format('%s (promo_start %s)', id, promo_start), ', ')
    INTO offenders
    FROM fee_rules
   WHERE promo_start IS NOT NULL AND promo_end IS NULL;

  IF offenders IS NOT NULL THEN
    RAISE EXCEPTION
      'fee_rules rows start a promotion with no promo_end: %. Set promo_end or '
      'delete those rows, then run this migration again.', offenders;
  END IF;
END $$;

ALTER TABLE fee_rules
  ADD CONSTRAINT fee_rules_promo_must_end_chk
  CHECK (promo_start IS NULL OR promo_end IS NOT NULL);

-- This one stops the migration too. src/core/payments.py used to charge 0.00
-- for a service with no fee rule; it now refuses, because 0.00 is a fee nobody
-- chose. Shipping this with an active service that has no rule would mean a
-- service that takes payments and fails every one of them, so the migration
-- asks first: add the fee the biller charges, or say in writing that the
-- service is free and seed an explicit 0.00 rule for it.
DO $$
DECLARE offenders text; BEGIN
  SELECT string_agg(s.name, ', ')
    INTO offenders
    FROM biller_services s
   WHERE s.active
     AND NOT EXISTS (SELECT 1 FROM fee_rules r WHERE r.service_id = s.id);

  IF offenders IS NOT NULL THEN
    RAISE EXCEPTION
      'active services with no fee rule: %. Add the fee each biller charges, or '
      'seed an explicit 0.00 rule for a service that is meant to be free, then '
      'run this migration again.', offenders;
  END IF;
END $$;
