-- 0004: the audit log (FR-25, US-25).
--
-- US-25: "every money movement and admin action recorded", with who, when and
-- why, and not editable through the API. NFR-5 measures it as "100% of money
-- movements have an audit record", checked by comparing ledger_entries to this
-- table.
--
-- Why a new table rather than more of payment_events: payment_events answers
-- "which state did this payment move to and why", one row per transition, and it
-- has no place for who did it. An audit row answers "what happened to the money
-- or to the configuration, who asked for it, and what did it look like before
-- and after". They are different questions, and 0001 is frozen.
--
-- Actor columns: the API has no authentication (docs/api-gaps.md, gap 1), so a
-- caller id is whatever the request body says it is. `authenticated` is
-- therefore false on every row this codebase writes today. It is a column rather
-- than an assumption so that, the day a token scheme lands, the difference
-- between a claimed and a proven actor is something an auditor can filter on,
-- and so that no row written before then can be mistaken for a proven one.
--
-- entity_id is text, not uuid: an audit row points at a payment or a wallet
-- (uuid) and also at a biller or a fee rule by its code or its level (text), and
-- one column that holds both keeps the log readable without a join per kind.

CREATE TABLE audit_log (
  id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  at timestamptz NOT NULL DEFAULT now(),
  actor_type text NOT NULL
    CHECK (actor_type IN ('CUSTOMER', 'AGENT', 'ADMIN', 'SYSTEM')),
  actor_id text NOT NULL,
  -- false on every row until callers are authenticated; see the header.
  authenticated boolean NOT NULL DEFAULT false,
  -- LEDGER_HOLD, LEDGER_CHARGE, BILLER_CREATED, SERVICE_DISABLED, ...
  action text NOT NULL,
  -- PAYMENT, LEDGER_ENTRY, BILLER, SERVICE, FEE_RULE, CUSTOMER, PAYMENT_LIMIT
  entity_type text NOT NULL,
  entity_id text NOT NULL,
  -- The state before and after, for the rows where a before and an after make
  -- sense: a wallet bucket's balance around a ledger entry, or a billers row
  -- around an edit. Null on a create (nothing before) and on a movement that
  -- only appends.
  before_state jsonb,
  after_state jsonb,
  reason text
);

CREATE INDEX audit_log_at_idx ON audit_log (at DESC);
CREATE INDEX audit_log_entity_idx ON audit_log (entity_type, entity_id, at DESC);
CREATE INDEX audit_log_action_idx ON audit_log (action, at DESC);
CREATE INDEX audit_log_actor_idx ON audit_log (actor_type, actor_id, at DESC);

-- Append-only, enforced by the database and not by the code that writes here.
-- Nothing in src/ updates or deletes an audit row, and a future route cannot
-- either: the trigger refuses the statement whatever sent it. TRUNCATE is not a
-- row-level event, so it still works, which is what the test fixtures need to
-- empty the table between tests.
--
-- BEGIN shares the CREATE line on purpose: scripts/migrate.py refuses a line
-- that opens with a transaction keyword, and a plpgsql body needs one (0002
-- solves the same problem the same way).
CREATE FUNCTION audit_log_append_only() RETURNS trigger LANGUAGE plpgsql AS $$ BEGIN
  RAISE EXCEPTION
    'audit_log is append-only: an audit row is never changed or deleted';
END $$;

CREATE TRIGGER audit_log_append_only
  BEFORE UPDATE OR DELETE ON audit_log
  FOR EACH ROW EXECUTE FUNCTION audit_log_append_only();
