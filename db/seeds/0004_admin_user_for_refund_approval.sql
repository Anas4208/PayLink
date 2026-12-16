-- 0004: one admin user, so a refund can be approved on a fresh database.
--
-- refunds.approved_by is a foreign key to admin_users (0001_money_core.sql), and
-- nothing created a row there: not a migration, not a seed, no endpoint. On a
-- fresh `docker compose up --build` the table was empty, so approving a refund
-- had no admin to name and the foreign key refused the row. The only way through
-- was a manual psql INSERT, which is not something a demo or a teammate should
-- need. The test suite hid this because tests/conftest.py inserts its own SUPPORT
-- row for every test.
--
-- The identity is deliberately fake: the domain is the reserved .invalid TLD
-- (RFC 2606), which never resolves, so this address cannot receive mail and
-- cannot be mistaken for a real person. The local part says what the row is for.
-- Role ADMIN rather than SUPPORT because approving a refund is an admin decision
-- (US-30), and SUPPORT is the read-mostly role.
--
-- ON CONFLICT keeps a row that already exists: email is UNIQUE, so a second
-- deploy changes nothing and an admin who edited the row keeps the edit.
INSERT INTO admin_users (email, role) VALUES
  ('refund-approver@paylink.invalid', 'ADMIN')
ON CONFLICT (email) DO NOTHING;
