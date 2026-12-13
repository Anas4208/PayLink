# PayLink Phase 2: TopUpNet callback and payment reference

Two interface specs for the money core. Written against `Anas4208/PayLink` main at `bd0870c`: `src/billers/models.py`, `src/billers/topupnet.py`, `src/core/payments.py`, `db/migrations/0001_money_core.sql`.

Status: `db/migrations/0001_money_core.sql` has never been applied to a Postgres 16 instance, and nothing described here has been run against a live database. Every credential below is a placeholder env var; no secret, key or connection string is in this file.

## 1. TopUpNet callback

TopUpNet is the async biller (mobile top-up). `pay()` returns `PENDING` inside the 10 s deadline and the real result arrives later over HTTP. This endpoint is the only path by which a TopUpNet payment reaches `COMPLETED`. It implements US-15 / FR-14 and is what hard case 6 (duplicate callback) exercises.

### Endpoint

`POST /billers/topupnet/callback`

- JSON in, JSON out, `Content-Type: application/json`.
- No customer auth: the caller is a machine. The signature below is the only gate.
- The handler answers within 5 s. It never calls the biller, never touches the notification worker, and holds only the one payment row it is changing.
- A second async biller later gets `/billers/{code}/callback` and reuses `record_callback`; only the payload mapping is per biller.
- Where it goes: a router in `src/api/callbacks.py` with a `TopUpNetCallback` pydantic model for the body, included from `src/app.py`. The route does verify, parse, map to `CallbackEvent`, call `record_callback`, and nothing else, so the mock's `deliver_callbacks(handler)` can be handed a function that starts at the `CallbackEvent`.

### Auth: shared secret, HMAC over the raw body

Header: `X-TopUpNet-Signature: sha256=<lowercase hex>`
Value: HMAC-SHA256 of the exact request body bytes, keyed with the shared secret.

- Read the body once as bytes, verify with `hmac.compare_digest`, and only then parse it. Never re-serialise the JSON before verifying.
- Missing or wrong signature: `401 {"error":"invalid_signature"}`, nothing read, nothing stored.
- No timestamp header. A replayed body is stopped by `event_id` dedupe, not by the signature.

Setup, placeholders only:

- Generate: `python -c "import secrets; print(secrets.token_urlsafe(32))"`.
- Store as `PAYLINK_TOPUPNET_CALLBACK_SECRET` in the untracked `.env`; `docker-compose.yml` passes it to `app` as `${PAYLINK_TOPUPNET_CALLBACK_SECRET}`.
- CI sets a throwaway value, never the real one.
- The in-process mock needs no secret: `TopUpNetBiller.deliver_callbacks` calls the handler with a `CallbackEvent` directly. Keep the endpoint body thin (verify, parse, map, call `record_callback`) so the mock and the HTTP route run the same function.

### Payload

```json
{
  "event_id": "CB-F093C93015",
  "event_type": "payment.result",
  "reference": "PL7F3A9C2E4B18",
  "biller_reference": "TU-F093C93015",
  "status": "SUCCESS",
  "amount": "250.00",
  "currency": "EGP",
  "occurred_at": "2026-12-13T09:41:07Z"
}
```

| Field | Type | Rule |
|---|---|---|
| `event_id` | string | TopUpNet's id for this event. 1-64 chars, opaque to us, identical on every retry of the same event. The dedupe key. The mock derives it as `"CB-" + sha256(reference)[:10].upper()`. |
| `event_type` | string | Constant `"payment.result"`. Any other value is a `400`. |
| `reference` | string | Our `payments.reference`, `^PL[0-9A-F]{12}$`. The match key. |
| `biller_reference` | string | TopUpNet's id for the payment, `TU-` plus 10 hex. Stored, never used to match. |
| `status` | string | One of `SUCCESS`, `FAILED`, `PENDING`. Anything else is a `400`. |
| `amount` | string | Decimal as text, exactly two places, `^(0\|[1-9][0-9]*)\.[0-9]{2}$`. Text so no binary float ever touches money. Must equal `payments.amount`. |
| `currency` | string | `"EGP"` only; anything else is a `400`. |
| `occurred_at` | string | RFC 3339, UTC, `2026-12-13T09:41:07Z`. Informational: kept in `processed_callbacks.payload`, never used to order events. |

The example above is self-consistent with the mock: `biller_reference` and `event_id` are both derived from `PL7F3A9C2E4B18`.

Mapping to the existing type: `CallbackEvent(biller="TOPUPNET", reference, biller_reference, outcome, amount=Decimal(...), event_id, payload=<the whole body>)`. `biller` is `TopUpNetBiller.code` (`"TOPUPNET"`), not a uuid, because `processed_callbacks.biller` is text and the unique key is `(biller, event_id)`. Writing the uuid there instead would silently break dedupe.

### `event_id` dedupe, concretely

`processed_callbacks` already has `UNIQUE (biller, event_id)`. Per delivery, in one `conn.transaction()`:

1. Look the payment up by `reference` (`id` or NULL).
2. `INSERT INTO processed_callbacks (biller, event_id, payment_id, outcome, amount, payload) VALUES (...) ON CONFLICT (biller, event_id) DO NOTHING RETURNING id`.
3. No row returned: this event was already processed and nothing was written. Answer `200 {"status":"duplicate"}`. No ledger row, no state change, no notification, no second commission.
4. Row returned: lock that payment `FOR UPDATE`, apply the outcome inside a nested `conn.transaction()` (a savepoint), commit both together.
5. If applying raises `InvalidTransition`, or the reference was unknown: keep the callback row, set `payload = payload || '{"applied": false, "reason": "..."}'`, commit, answer `200 {"status":"ignored", ...}`. A savepoint is what lets the row survive a refused transition.

A repeat with the same `event_id` but a different body is still a duplicate. The first delivery wins; the second body is discarded and the original `payload` stays as the record. That is the rule for hard case 6 and it needs no code beyond step 3.

Two deliveries racing: the unique index makes the second insert conflict, so one wins the outcome and the other returns `duplicate`. Two different events for the same payment serialise on the `FOR UPDATE` row lock.

### Status values, and what each does to payment and hold

| `status` | `BillerOutcome` | Allowed current state | Payment after | Hold and ledger |
|---|---|---|---|---|
| `SUCCESS` | `ACCEPTED` | `SENT_TO_BILLER`, `UNKNOWN` | `COMPLETED` | `HELD -total` on the customer wallet, `FEE_INCOME +fee` on the platform wallet, `COMMISSION +40% of fee` on the agent wallet when `agent_id` is set. The hold becomes the charge. |
| `FAILED` | `REJECTED` | `SENT_TO_BILLER`, `UNKNOWN` | `FAILED`, then `REFUNDED` | `HELD -total`, `AVAILABLE +total`, one transaction. This is the only automatic release. |
| `PENDING` | `PENDING` | `SENT_TO_BILLER`, `UNKNOWN` | unchanged | none. The hold stays and the payment keeps waiting for the final event. The mock never sends this; a real TopUpNet may. |

`NOT_FOUND` never arrives by callback. It only comes back from `check_status` and it maps to `UNKNOWN`, hold kept.

Ordering is safe by construction: `pay_bill` commits `SENT_TO_BILLER` before it calls `biller.pay()`, so a callback that arrives while the biller call is still in flight already finds a payment in `SENT_TO_BILLER` and applies normally.

`ACCEPTED` on `UNKNOWN` is settled here: it completes the payment. The state diagram already allows `UNKNOWN -> COMPLETED`, and the hold is still held, so the three ledger rows above are exactly the same as from `SENT_TO_BILLER`. That closes open point 5 of the schema proposal for the callback path; the re-query path uses the same `apply_biller_outcome` and gets the same answer.

A terminal payment (`COMPLETED`, `FAILED`, `REFUNDED`, `REJECTED`) never moves again on a callback:

- `SUCCESS` for a `COMPLETED` payment: stored, `applied=false`, nothing changes, no second charge. This is what a TopUpNet retry with a fresh `event_id` looks like.
- `SUCCESS` for a `FAILED` or `REFUNDED` payment: the customer already has the money back and the biller took it. Do not re-charge, do not move the state. Store the row with `applied=false, reason=conflict` and answer 200 so TopUpNet stops retrying. Support finds it by joining `processed_callbacks` to `payments` on `payment_id` where `processed_callbacks.outcome = 'ACCEPTED'` and `payments.state IN ('FAILED','REFUNDED')`. No new table, no invented column.
- `INITIATED` or `FUNDS_HELD`: same treatment as a conflict. It means a bug or a foreign payment, never a legitimate event.

Amount mismatch (`amount` differs from `payments.amount`): store the row with `applied=false, reason=amount_mismatch`, leave the payment alone, answer 200. The settlement run records it as `difference_type = 'AMOUNT_MISMATCH'` in `reconciliation_items`; support decides, nothing moves automatically.

### Retries and timeouts, TopUpNet's side

- TopUpNet posts the result once the payment finishes, and expects a 2xx within **5 s**.
- No 2xx within 5 s, or any 5xx: it retries at **1, 5 and 15 minutes** after the first attempt, four deliveries in total, with the **same `event_id`** every time.
- After the fourth attempt it stops. The payment is then covered by our own `check_status` polling at 1/5/15 minutes and, last, by the settlement file.
- `400` and `401` mean stop, do not retry: a malformed body or a bad signature will not fix itself. That is why payload validation returns `400` rather than `500`.
- The same retry window as our re-query is deliberate: our polling and their retries end together, so a payment is never left waiting on a channel nobody is watching.

### Response codes

| Case | Code | Body |
|---|---|---|
| Applied | 200 | `{"status":"processed"}` |
| Same `event_id` again | 200 | `{"status":"duplicate"}` |
| Stored but not applied (conflict, unknown reference, amount mismatch) | 200 | `{"status":"ignored","reason":"conflict"\|"unknown_reference"\|"amount_mismatch"}` |
| Bad JSON, missing field, bad `status` / `currency` / `amount` format, unknown `event_type` | 400 | `{"error":"invalid_payload"}` |
| Missing or wrong signature | 401 | `{"error":"invalid_signature"}` |
| Database error | 500 | `{"error":"unavailable"}` (TopUpNet retries) |

A callback for a reference we do not know is a `200 ignored`, never a `404`: a `404` would make TopUpNet retry four times for nothing, and the row is kept for support either way. `record_callback` raising `NotFoundError` is what the HTTP layer turns into that 200.

## 2. Payment reference

`payments.reference` is the id PayLink gives a payment. It is generated once, at creation, and never changes: it is also what the biller receives as its idempotency key, so changing it after the first real payment would charge twice.

### Format

```
^PL[0-9A-F]{12}$
```

`PL` + 12 uppercase hex characters, 14 characters, no separator, no date, no sequence.

- Generated in `create_payment` before the insert: `"PL" + secrets.token_hex(6).upper()`.
- Stored in `payments.reference text NOT NULL UNIQUE`.
- `UNIQUE` is the real guarantee. The generator only makes a collision unlikely: if the insert raises a unique violation, regenerate and retry up to 3 times, then fail loudly. Never reuse a reference, never reissue one for the same payment.

Worked example, a 250.00 EGP top-up:

| Step | Value |
|---|---|
| Client sends `POST /payments` with `Idempotency-Key: 3f6a1e0c-8a4b-4b0e-9a3d-5c1f2b7d9e10` | no reference yet |
| Core computes fee 1.5% with a 1 EGP minimum: 3.75, total 253.75 | `reference = PL7F3A9C2E4B18` |
| Core calls `TopUpNetBiller.pay(PaymentRequest(reference="PL7F3A9C2E4B18", account="01001234567", amount=Decimal("250.00")))` | `PL7F3A9C2E4B18` |
| TopUpNet answers `PENDING` with its own id | `biller_reference = TU-F093C93015` |
| Callback arrives, `event_id = CB-F093C93015` | matched on `PL7F3A9C2E4B18` |
| Payment becomes `COMPLETED`, ledger: `HELD -253.75`, `FEE_INCOME +3.75` | `PL7F3A9C2E4B18` unchanged |

The same `Idempotency-Key` posted again returns this same payment and the same reference, `replayed=True`, with no new hold and no second biller call.

### Why it carries no customer PII

It leaves our system constantly: it goes to the biller, into settlement files, into support tickets, into log lines and into the receipt the customer reads out over the phone. 12 hex characters from a CSPRNG say nothing about who paid, for which account, how much, on what date, or through which biller. Nothing is encoded in it, so nothing can leak from it, and no part of it can be used to enumerate other payments. Do not add a date, a biller code, a customer id or an incrementing counter later: all four are readable and two of them are personal data.

### How it differs from the other two keys

| | `payments.reference` | `payments.idempotency_key` | `payments.biller_reference` |
|---|---|---|---|
| Whose | ours | the client's | the biller's |
| Source | generated by `create_payment` | `Idempotency-Key` request header | biller's reply or callback |
| Uniqueness | globally unique (`reference UNIQUE`) | unique per customer: `payments_idem_uk (customer_id, idempotency_key)` | no constraint; may be NULL until the biller answers |
| Set | at creation, never changes | at creation, copied from the header | on the biller's first answer; later values never overwrite it |
| Used for | our lookup (`get_payment(reference=...)`), the biller's idempotency, callback matching, receipts | deciding whether a retried client request is the same payment or a conflict (`request_hash`) | matching the biller's settlement file (`reconciliation_items.biller_reference`) |
| Sent to the biller | yes, as `PaymentRequest.reference` | never | comes from the biller |

Two customers can send the same idempotency key and each gets a different reference and a different payment. One customer reusing a key with a different body gets `IdempotencyConflict`, not a second reference. And a biller that reuses a `biller_reference` across payments cannot break our uniqueness, because we never key on it.

If a callback carries a `biller_reference` that differs from the stored one, keep the stored value, log the difference, and treat it as reconciliation evidence. The reference we match on is ours and does not depend on it.
