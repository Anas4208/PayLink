-- PayLink money core: schema proposal.
--
-- Status: proposal agreed with the repo owner (Dec 2026). Nothing applies this
-- file yet: no migration runner, no DATABASE_URL reader, no ORM. It is plain
-- PostgreSQL 16 SQL, matching the psycopg 3 + plain SQL decision.
--
-- Money is numeric(12,2) in EGP. Timestamps are timestamptz. Keys are uuid.
-- Ledger amounts are signed and balances are never stored: a balance is
-- sum(amount) over ledger_entries for one wallet and bucket.
--
-- Derived from docs/design/er-diagram.mmd with the changes listed in the pull
-- request. Open questions that still shape these tables (DATABASE_URL, the
-- 1/5/15 minute polling, PENDING, REJECTED release, ACCEPTED on Unknown, the
-- TopUpNet callback payload) are documented there and not decided here.

CREATE TABLE customers (
  id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  phone text NOT NULL UNIQUE,
  password_hash text NOT NULL,
  level text NOT NULL DEFAULT 'BASIC'
    CHECK (level IN ('BASIC', 'VERIFIED')),
  blocked boolean NOT NULL DEFAULT false,
  blocked_until timestamptz,
  created_at timestamptz NOT NULL DEFAULT now()
);

CREATE TABLE agents (
  id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  name text NOT NULL,
  phone text NOT NULL UNIQUE,
  active boolean NOT NULL DEFAULT true
);

CREATE TABLE admin_users (
  id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  email text NOT NULL UNIQUE,
  role text NOT NULL
    CHECK (role IN ('SUPPORT', 'ADMIN')),
  created_at timestamptz NOT NULL DEFAULT now()
);

CREATE TABLE wallets (
  id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  owner_type text NOT NULL
    CHECK (owner_type IN
      ('CUSTOMER', 'AGENT', 'PLATFORM')),
  owner_id uuid NOT NULL,
  currency char(3) NOT NULL DEFAULT 'EGP'
    CHECK (currency = 'EGP'),
  created_at timestamptz NOT NULL DEFAULT now(),
  CONSTRAINT wallets_owner_uk
    UNIQUE (owner_type, owner_id)
);
-- owner_id is polymorphic, so it cannot carry a
-- foreign key. For real FKs use nullable
-- customer_id and agent_id plus a CHECK that
-- exactly one is set.

CREATE TABLE billers (
  id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  code text NOT NULL UNIQUE,   -- ELECTROCO, AQUACO...
  name text NOT NULL,
  protocol text NOT NULL
    CHECK (protocol IN ('REST_JSON', 'SOAP_XML',
                        'REST_ASYNC', 'FILE_CSV')),
  active boolean NOT NULL DEFAULT true
);

CREATE TABLE biller_services (
  id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  biller_id uuid NOT NULL REFERENCES billers (id),
  name text NOT NULL,
  min_amount numeric(12,2) NOT NULL DEFAULT 5.00,
  max_amount numeric(12,2) NOT NULL DEFAULT 10000.00,
  required_fields jsonb NOT NULL DEFAULT '[]'::jsonb,
  active boolean NOT NULL DEFAULT true,
  CONSTRAINT biller_services_range_chk
    CHECK (max_amount >= min_amount),
  CONSTRAINT biller_services_name_uk
    UNIQUE (biller_id, name)
);
-- required_fields:
-- [{"name": "meter", "label": "Meter number"}]

CREATE TABLE fee_rules (
  id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  service_id uuid NOT NULL
    REFERENCES biller_services (id),
  kind text NOT NULL
    CHECK (kind IN ('FIXED', 'PERCENTAGE_MIN', 'TIERED')),
  params jsonb NOT NULL,
  promo_start date,
  promo_end date,
  created_at timestamptz NOT NULL DEFAULT now(),
  CONSTRAINT fee_rules_promo_chk CHECK (
    promo_end IS NULL OR promo_start IS NULL
    OR promo_end >= promo_start)
);
-- FIXED          {"fee": "2.50"}
-- PERCENTAGE_MIN {"rate": "0.015", "min": "1.00"}
-- TIERED         {"tiers": [
--                  {"up_to": "200.00", "fee": "2.00"},
--                  {"up_to": null, "fee": "4.00"}]}
-- Inside promo_start..promo_end the fee is 0.

CREATE TABLE payments (
  id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  reference text NOT NULL UNIQUE,  -- ours, to the biller
  idempotency_key text NOT NULL,   -- client header
  request_hash text NOT NULL,      -- sha256 of the body
  customer_id uuid NOT NULL REFERENCES customers (id),
  agent_id uuid REFERENCES agents (id),
  service_id uuid NOT NULL
    REFERENCES biller_services (id),
  account text NOT NULL,   -- meter or phone number
  amount numeric(12,2) NOT NULL CHECK (amount > 0),
  fee numeric(12,2) NOT NULL DEFAULT 0 CHECK (fee >= 0),
  total numeric(12,2) NOT NULL,
  currency char(3) NOT NULL DEFAULT 'EGP'
    CHECK (currency = 'EGP'),
  state text NOT NULL DEFAULT 'INITIATED' CHECK (state IN (
    'INITIATED', 'FUNDS_HELD', 'SENT_TO_BILLER',
    'COMPLETED', 'FAILED', 'UNKNOWN',
    'REJECTED', 'REFUNDED')),
  biller_reference text,
  error_code text,
  error_message text,
  next_check_at timestamptz,  -- the 1 / 5 / 15 min retry
  check_attempts smallint NOT NULL DEFAULT 0,
  created_at timestamptz NOT NULL DEFAULT now(),
  updated_at timestamptz NOT NULL DEFAULT now(),
  CONSTRAINT payments_total_chk
    CHECK (total = amount + fee),
  CONSTRAINT payments_idem_uk
    UNIQUE (customer_id, idempotency_key)
);

CREATE TABLE payment_events (
  id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  payment_id uuid NOT NULL REFERENCES payments (id),
  from_state text,   -- null on the first event
  to_state text NOT NULL,
  reason text NOT NULL,
  at timestamptz NOT NULL DEFAULT now()
);

CREATE TABLE ledger_entries (
  id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  wallet_id uuid NOT NULL REFERENCES wallets (id),
  payment_id uuid REFERENCES payments (id),
  -- null for top-ups and cash moves
  entry_type text NOT NULL CHECK (entry_type IN (
    'TOPUP_CARD', 'AGENT_CASH_DEBIT',
    'AGENT_CASH_CREDIT', 'HOLD', 'HOLD_RELEASE',
    'CHARGE', 'FEE_INCOME', 'COMMISSION', 'REFUND')),
  bucket text NOT NULL
    CHECK (bucket IN ('AVAILABLE', 'HELD')),
  amount numeric(12,2) NOT NULL CHECK (amount <> 0),
  reason text NOT NULL,
  created_at timestamptz NOT NULL DEFAULT now()
);
-- amount is signed. A bucket's balance is
-- sum(amount) for that wallet and bucket; nothing
-- stores it.
-- Hold:      AVAILABLE -total, HELD +total
-- Release:   HELD -total, AVAILABLE +total
-- Completed: HELD -total, platform FEE_INCOME
--            +fee, agent COMMISSION +40% of fee
-- Refund:    AVAILABLE +amount, customer wallet

CREATE TABLE refunds (
  id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  payment_id uuid NOT NULL REFERENCES payments (id),
  amount numeric(12,2) NOT NULL CHECK (amount > 0),
  status text NOT NULL DEFAULT 'REQUESTED'
    CHECK (status IN ('REQUESTED', 'APPROVED',
                      'REJECTED', 'PAID')),
  reason text NOT NULL,
  approved_by uuid REFERENCES admin_users (id),
  requested_at timestamptz NOT NULL DEFAULT now(),
  decided_at timestamptz
);

CREATE TABLE processed_callbacks (
  id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  biller text NOT NULL,
  event_id text NOT NULL,
  payment_id uuid REFERENCES payments (id),
  outcome text NOT NULL CHECK (outcome IN (
    'ACCEPTED', 'PENDING', 'REJECTED', 'NOT_FOUND')),
  amount numeric(12,2),
  payload jsonb NOT NULL DEFAULT '{}'::jsonb,
  received_at timestamptz NOT NULL DEFAULT now(),
  CONSTRAINT processed_callbacks_uk
    UNIQUE (biller, event_id)
);

-- the queries the core runs
CREATE INDEX payments_customer_created_idx
  ON payments (customer_id, created_at DESC);
CREATE INDEX payments_service_created_idx
  ON payments (service_id, created_at DESC);
CREATE INDEX payments_agent_created_idx
  ON payments (agent_id, created_at DESC)
  WHERE agent_id IS NOT NULL;
CREATE INDEX payments_open_idx
  ON payments (next_check_at)
  WHERE state IN ('FUNDS_HELD', 'SENT_TO_BILLER',
                  'UNKNOWN');
CREATE INDEX ledger_wallet_created_idx
  ON ledger_entries (wallet_id, created_at DESC);
CREATE INDEX ledger_wallet_bucket_idx
  ON ledger_entries (wallet_id, bucket);
CREATE INDEX ledger_payment_idx
  ON ledger_entries (payment_id)
  WHERE payment_id IS NOT NULL;
CREATE INDEX payment_events_payment_idx
  ON payment_events (payment_id, at DESC);
CREATE INDEX refunds_payment_idx ON refunds (payment_id);
CREATE INDEX refunds_open_idx ON refunds (status)
  WHERE status IN ('REQUESTED', 'APPROVED');
CREATE INDEX fee_rules_service_idx
  ON fee_rules (service_id);
CREATE INDEX biller_services_biller_idx
  ON biller_services (biller_id);
CREATE INDEX processed_callbacks_payment_idx
  ON processed_callbacks (payment_id);
