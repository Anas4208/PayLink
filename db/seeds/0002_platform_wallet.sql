-- 0002: the platform's own wallet, which is where every fee lands.
--
-- `payments._complete()` credits the service fee to the PLATFORM wallet
-- (FEE_INCOME), and a wallet row is the only place that money can go. Nothing in
-- db/migrations, nothing in this seed and no endpoint created that row, so on a
-- fresh `docker compose up --build` every completed payment failed with
-- "no PLATFORM wallet" and the whole request rolled back: the customer saw a 404
-- for a payment the biller had already accepted, and no hold survived. The test
-- suite only passed because tests/conftest.py inserts a PLATFORM wallet itself.
--
-- PLATFORM has no owner row to point at, so owner_id is a random uuid: wallets
-- are unique on (owner_type, owner_id) and there is exactly one PLATFORM row,
-- which is what `_wallet_id(conn, "PLATFORM")` reads. The NOT EXISTS keeps the
-- file idempotent, so a second deploy changes nothing.
INSERT INTO wallets (owner_type, owner_id)
SELECT 'PLATFORM', gen_random_uuid()
 WHERE NOT EXISTS (SELECT 1 FROM wallets WHERE owner_type = 'PLATFORM');
