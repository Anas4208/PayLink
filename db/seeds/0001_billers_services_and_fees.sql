-- 0001: the four billers the brief requires, their services, and the fee rule
-- that prices each one.
--
-- Applied by `python -m scripts.seed`, which Compose's one-shot `migrate`
-- service runs right after `python -m scripts.migrate up`. Every statement is
-- idempotent, so running it again changes nothing and never overwrites a row an
-- admin created or edited.
--
-- Why this file exists: 0002 refuses to run while an active service has no fee
-- rule, and src/core/payments.py refuses to price a service with no rule. A
-- service without a rule is therefore a service that takes no payments, and a
-- database that arrives without this seed is a database where every payment
-- fails. The rules are reference data, not a schema change, so they live here
-- rather than in db/migrations.
--
-- The fees are the ones docs/requirements.md section 3 and US-18 fix:
--   electricity and water   FIXED          2.50 EGP whatever the bill
--   mobile top-up           PERCENTAGE_MIN 1.5% of the amount, 1.00 minimum
--   internet                TIERED         2.00 up to 200.00, 4.00 above
--
-- What is deliberately not seeded:
--   * A promotion. Fee 0 inside promo_start..promo_end applies to one biller,
--     chosen by an admin over configurable dates (US-24, ambiguity 5), so a
--     promotion here would charge 0.00 for a biller nobody chose.
--   * A service that is meant to be free gets an explicit FIXED {"fee": "0.00"}
--     rule, never the absence of one: absence is a payment that fails at
--     runtime, and 0.00 is a fee somebody chose.

-- The billers, with the protocol each adapter speaks. ON CONFLICT keeps a row
-- that already exists, so a name or protocol an admin set by hand survives.
INSERT INTO billers (code, name, protocol) VALUES
  ('ELECTROCO', 'ElectroCo', 'REST_JSON'),
  ('AQUACO',    'AquaCo',    'SOAP_XML'),
  ('TOPUPNET',  'TopUpNet',  'REST_ASYNC'),
  ('NETCO',     'NetCo',     'FILE_CSV')
ON CONFLICT (code) DO NOTHING;

-- One active service per biller, with the 5.00 to 10,000.00 range the brief
-- sets for a payment. biller_services has UNIQUE (biller_id, name).
INSERT INTO biller_services (biller_id, name, min_amount, max_amount)
SELECT b.id, v.name, v.min_amount, v.max_amount
  FROM billers b
  JOIN (VALUES
    ('ELECTROCO', 'Electricity',   5.00, 10000.00),
    ('AQUACO',    'Water',         5.00, 10000.00),
    ('TOPUPNET',  'Mobile top-up', 5.00, 10000.00),
    ('NETCO',     'Internet',      5.00, 10000.00)
  ) AS v(code, name, min_amount, max_amount)
    ON v.code = b.code
ON CONFLICT (biller_id, name) DO NOTHING;

-- The rule that prices each of those services, with the params shapes the
-- comments beside fee_rules in 0001_money_core.sql write down. effective_from
-- is the day the seed runs: a rule is not backdated, and a rule dated in the
-- future would leave its service unpriced until that day.
--
-- The NOT EXISTS is what makes this safe to re-run: a service that already has
-- a rule is left exactly as it is, so an admin's fee change (US-24) is not
-- undone by the next deploy.
INSERT INTO fee_rules (service_id, kind, params, effective_from)
SELECT s.id, v.kind, v.params::jsonb, CURRENT_DATE
  FROM biller_services s
  JOIN billers b ON b.id = s.biller_id
  JOIN (VALUES
    ('ELECTROCO', 'Electricity',   'FIXED',
     '{"fee": "2.50"}'),
    ('AQUACO',    'Water',         'FIXED',
     '{"fee": "2.50"}'),
    ('TOPUPNET',  'Mobile top-up', 'PERCENTAGE_MIN',
     '{"rate": "0.015", "min": "1.00"}'),
    ('NETCO',     'Internet',      'TIERED',
     '{"tiers": [{"up_to": "200.00", "fee": "2.00"}, {"up_to": null, "fee": "4.00"}]}')
  ) AS v(code, service, kind, params)
    ON v.code = b.code AND v.service = s.name
 WHERE NOT EXISTS (SELECT 1 FROM fee_rules r WHERE r.service_id = s.id);
