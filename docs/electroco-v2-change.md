# The ElectroCo API v2 change request

This is the change the Phase 2 brief asks for: apply the ElectroCo API v2 change
and show that it stayed inside the integration. The report below is the change
request itself. Section 3 is the file list, section 5 is the evidence that no
other module changed, and section 6 is what the same change would have cost if it
had leaked.

## 1. What the change is, and where that came from

The brief's own section 2.4 was not in front of whoever wrote this, and the course
brief is not in this repository. The repository does carry its own record of the
change, in `docs/requirements.md`, section 6, ambiguity 12:

> Phase 2 change: ElectroCo v2 (piastres, signed requests). Money stays in EGP
> decimals inside the core. Conversion and signing live only in the ElectroCo
> adapter.

That row is the only description of the change anywhere in the repository: there
is no `v2` branch, no pull request, no issue and no design note about it. A grep
for `v2` also finds `tests/test_api_admin_billers.py`, which uses "ElectroCo v2"
as the new name in a test that renames a biller. That is a string in an admin
test, not a description of the API change.

The change below is that row read literally, plus the smallest set of decisions a
protocol needs to be implementable. Those decisions are marked as decisions here,
because they are not quoted from anywhere:

| Change | Source | Note |
| --- | --- | --- |
| Amounts on the wire are whole piastres (1 EGP = 100 piastres) | requirements.md, ambiguity 12 | Both directions: the request carries `amount_piastres`, the reply carries `amount_piastres`. A pound amount never appears on the wire. |
| Every request is signed: HMAC-SHA256 over the exact body bytes, in `X-ElectroCo-Signature: sha256=<hex>` | requirements.md, ambiguity 12 | The same shape the repository already uses for the TopUpNet callback (`docs/topupnet-callback-and-reference.md`), so there is one signature convention in the project, not two. |
| The reply is an envelope, `{"status", "data"}` or `{"status", "error": {"code", "message"}}`, signed the same way | decision | A signed request implies a signed conversation. A reply nobody can verify is treated as an unknown outcome, not as an acceptance. |
| Field names are v2's: `meter` where v1 said `account` | decision | It falls out of the piastre change; the point is that the core passes the same value it always did. |

What the change is not: a new biller. ElectroCo is still `ELECTROCO`, with the
same name, the same electricity service, the same fixed 2.50 fee and the same
catalogue row. Only the way the adapter speaks to it changed.

## 2. v1 and v2 side by side

| | v1 (`src/billers/electroco.py`) | v2 (`src/billers/electroco_v2.py`) |
| --- | --- | --- |
| Amount | `Decimal` EGP | `int` piastres, `to_piastres` / `from_piastres` at the edge |
| Request | built in process, unsigned | canonical JSON body, signed with HMAC-SHA256 |
| Reply | a `PaymentResult` built in the adapter | a signed envelope, verified before it is read |
| Field names | `account`, `amount` | `meter`, `amount_piastres` |
| Failure that is definite | `REJECTED` | `REJECTED`, with ElectroCo's own code |
| Failure that is not known | `BillerTimeout` | `BillerTimeout`, or `BillerUnavailable` for a reply that cannot be verified |
| What the core sees | `BillerInterface` | the same `BillerInterface`, in EGP, with the same outcomes |

## 3. The files that changed

Three files change, and this document is the fourth:

| File | Change | Why |
| --- | --- | --- |
| `src/billers/electroco_v2.py` | new, 477 lines | The v2 adapter, the piastre conversion, the signature, and the biller's side of the API in process (`ElectroCoV2Endpoint`), with the slow, refuse and tamper modes the hard cases need. |
| `src/billers/registry.py` | 15 added, 2 changed, one helper | `_adapter_for` reads `PAYLINK_ELECTROCO_API_VERSION` and returns the v2 class for the `ELECTROCO` code when it says `v2`. `build_biller` and `build_all` both go through it. |
| `tests/test_electroco_v2.py` | new, 33 tests | The adapter's success and failure paths, the wire format, the configuration switch, the core driving it, and the containment checks in section 5. |
| `docs/electroco-v2-change.md` | new | This document. |

No other file changed. That is the claim the brief asks for, so here is the
command that answers it, run on the branch against `main`:

```
$ git diff --name-status main...HEAD
A       src/billers/electroco_v2.py
M       src/billers/registry.py
A       tests/test_electroco_v2.py
A       docs/electroco-v2-change.md
```

Nothing under `src/core/`, `src/api/`, `src/broker/`, `src/notifications/`,
`src/reconciliation/`, `db/migrations/`, `db/seeds/`, `scripts/` or
`.github/workflows/` appears in it. There is no new migration, no new seed row,
no change to `docs/openapi.json`, and no change to the Compose files.

## 4. How the version is chosen

```
PAYLINK_ELECTROCO_API_VERSION=v2   # ElectroCo speaks v2
PAYLINK_ELECTROCO_API_VERSION=v1   # the default: the v1 adapter, unchanged
```

The switch is in the registry, which is the only place that knows a code maps to a
class, so the API layer, the reconciliation worker, the polling script and the
seeded catalogue all pick the version up without knowing it exists. An unknown
value raises `ValueError` instead of guessing a version, in the same spirit as the
mode variables the fakes already read.

`PAYLINK_ELECTROCO_V2_SECRET` is the shared secret for the signature. The fake
endpoint is in process, so the adapter has a documented development default and
nothing needs setting to run the stack or the tests. When there is a real
ElectroCo v2 to talk to, that variable goes into `.env.example` and the Compose
file, and that is the only configuration work the change leaves behind.

## 5. The evidence that nothing outside the integration changed

Four kinds of evidence, and the last one is the one that would catch a leak a
human reviewer missed.

**The file list.** Section 3, from `git diff --name-status`.

**The containment test.** `tests/test_electroco_v2.py::test_only_the_integration_and_one_registry_line_mention_v2`
walks `src/`, and fails if any module outside the integration names the v2
adapter:

```python
touched = {
    path.relative_to(REPO).as_posix()
    for path in (REPO / "src").rglob("*.py")
    if "electroco_v2" in path.name or "electroco_v2" in path.read_text()
}
assert touched == {"src/billers/electroco_v2.py", "src/billers/registry.py"}
```

**The dependency tests.** `test_the_money_core_does_not_import_the_v2_adapter`
and `test_the_api_layer_does_not_import_the_v2_adapter` parse the imports of
`src/core/` and `src/api/` with `ast` and assert that neither imports the adapter,
so the core cannot reach a piastre, a signature or an envelope even by accident.
`test_the_v2_adapter_never_imports_the_money_core` asserts the other direction,
which is the rule every adapter already follows.

**The core drives v2 through its own code.** These are the tests that would fail
if the change had leaked:

- `test_a_v2_payment_completes_through_the_unchanged_core`: a 250.00 electricity
  payment through `payments.pay_bill` with the v2 adapter ends `COMPLETED`, the
  hold is empty, and the platform wallet has the 2.50 fee.
- `test_a_v2_refusal_releases_the_hold_through_the_unchanged_core`: ElectroCo
  refuses, and the payment is `REFUNDED` with the hold back in the available
  balance and the biller's own code on the row.
- `test_the_seeded_electroco_service_is_the_one_v2_pays`,
  `test_the_catalogue_still_offers_one_electroco` and
  `test_the_fee_rule_did_not_move`: the database was not touched, the catalogue
  still offers one ElectroCo, and the fee is still the seeded fixed 2.50.

**The suite.** On `main` at `e43e729`: 528 passed, 3 skipped. On this branch:
561 passed, 3 skipped. The 3 skips are the AMQP broker tests, which need a
RabbitMQ that this machine does not have; they skip on `main` here in exactly the
same way. The suite ran against PostgreSQL 16.2 with all five migrations applied,
which is what CI's `postgres:16` service provides.

## 6. What it would have looked like if it had leaked

This section is the honest one, and it is the reason the containment tests exist.

**If the money core had learned about piastres**, `to_piastres` and
`from_piastres` would live in `src/core/payments.py`, because the core is what
writes the hold and the ledger entry. Then the ledger would hold piastres, and the
two invariants the schema and the tests are built on (`numeric(12,2)` in EGP, a
balance that is the sum of its entries) would need a migration and a rewrite of
`0001_money_core.sql`. Every one of the core's tests would move with it, and the
fee engine would need the same conversion, which is a second implementation of a
rounding rule, which is how the two of them drift apart.

**If the fee engine had learned about it**, the seeded `FIXED 2.50` would become
`250`, the percentage and promotion rules in `src/core/fees.py` would need to know
which unit they were in, and `0002_fee_rule_effective_from.sql`, which refuses to
finish while an active service has no rule, would need to be rewritten for
existing rows. The fee would then be a property of the biller's API version rather
than of the service, which is not what a fee is.

**If the API layer had learned about it**, `src/api/schemas.py` would grow
`amount_piastres` next to `amount`, `docs/openapi.json` would change, and the
client would have to know which biller it was talking to. The point of a single
`BillerInterface` is that it does not.

**If the state machine had learned about it**, `apply_biller_outcome` would map
`ELECTROCO_V2_METER_BLOCKED` itself, and the next biller's codes would land there
too, which is how a state machine turns into a registry of vendor error strings.
The adapter keeps the code and the notifications templates own the words the
customer reads, which is the rule hard case 3 already set.

**If the catalogue had learned about it**, either `billers.protocol` would gain
`REST_JSON_V2` (an admin edit, an audit row, and a seed that has to be re-run on
every environment) or there would be a second `ELECTROCO` row, and the customer
would see ElectroCo twice in the biller list.

**If the broker or the notifications had learned about it**, the templates would
need a v2 variant of the refusal message, and the notification tests would need a
v2 fixture for a wording change that is not a wording change.

Every one of those is a real module changed, a real migration or seed re-run, and
a reviewer who has to check whether the money rules still hold. What happened
instead is one new module, one helper in the registry, and the two tests above
that fail if anyone ever reaches across the line.

## 7. What this change does not do

- It does not talk to a live ElectroCo. The v2 endpoint is in process, for the
  same reason the v1 adapter is a fake: there is nothing to call. The adapter's
  shape is the one a real client would keep: it builds the body, signs it, sends
  it, verifies the reply and converts at the edge.
- It does not add `PAYLINK_ELECTROCO_V2_SECRET` to `.env.example` or to Compose,
  because the development default is enough for a fake and adding it would widen
  a change request that is meant to be small. That is the one line a real
  deployment adds.
- It does not add a prompt-log row. The prompt log is a separate deliverable with
  its own entries, and a row added from here would be a second change to a file
  this change request says it did not touch.
