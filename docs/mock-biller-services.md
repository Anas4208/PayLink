# The mock billers, as services

The brief's technical requirements ask for "a Dockerfile for each runnable
component and one docker compose file that starts the application, the database
and the mock billers". This page is what that means in this repository: the four
billers are containers of their own, the app pays through them over HTTP, and
the fakes that used to be the only version of them are still here as the test
double.

## What runs

`docker compose up --build` starts ten services: `db`, the one-shot `migrate`,
`broker`, `app`, the two workers, and the four billers.

| Service | Image | Dockerfile | Port | Protocol | What it answers |
| --- | --- | --- | --- | --- | --- |
| `electroco` | `paylink-electroco` | `Dockerfile.electroco` | 8101 | REST JSON | a bill now, an answer now (electricity) |
| `aquaco` | `paylink-aquaco` | `Dockerfile.aquaco` | 8102 | XML over HTTP | a bill, an answer after a short wait (water) |
| `topupnet` | `paylink-topupnet` | `Dockerfile.topupnet` | 8103 | REST JSON, async | PENDING now, a signed callback a moment later (mobile top-up) |
| `netco` | `paylink-netco` | `Dockerfile.netco` | 8104 | CSV files | a batch upload now, a result file later (internet) |

Each image installs `requirements-mock-billers.txt` (fastapi, uvicorn, httpx) and
runs one module: `python -m mock_billers.<biller>`. A biller service has no
database and no knowledge of PayLink's payments, so its image is small and it
starts in about a second, which is what `docker compose up` waits for.

## The wire, per biller

Every service answers `GET /health` with `{"status": "UP", "service": "<name>"}`,
which is what its Compose healthcheck calls.

**ElectroCo** (`mock_billers/electroco.py`)

```
GET  /bills/{account}        {"account", "amount", "currency", "customer_name"}
POST /payments               {"reference", "account", "amount", "currency"}
                             -> {"reference", "outcome", "amount", "biller_reference", ...}
GET  /payments/{reference}   the same answer, or 404 with outcome NOT_FOUND
```

**AquaCo** (`mock_billers/aquaco.py`) — one route, one operation per envelope:

```
POST /soap   <GetBill><MeterNo>...</MeterNo></GetBill>
POST /soap   <PayBill><Reference/><MeterNo/><Amount/><Currency/></PayBill>
POST /soap   <GetPayment><Reference/></GetPayment>
```

The reply is an envelope with `Status`, `Amount`, `BillerReference`, `ErrorCode`
and `ErrorMessage`. It is the slower biller on purpose: every request waits
`MOCK_AQUACO_DELAY_SECONDS` (default 0.25), which is well inside the 10 s
deadline and still long enough to watch.

**TopUpNet** (`mock_billers/topupnet.py`)

```
POST /payments               -> 202 {"outcome": "PENDING", "biller_reference": "TU-..."}
                             and then this service posts its own callback
GET  /payments/{reference}   PENDING, then ACCEPTED once the app took the callback
```

The callback is the biller's job here, as it is in life: a background task posts
it to `PAYLINK_APP_CALLBACK_URL` (the app's `/billers/topupnet/callback` route)
with the same body and the same `X-TopUpNet-Signature: sha256=...` header the
in-process fake builds, signed with `PAYLINK_TOPUPNET_CALLBACK_SECRET`. It
retries three times if the app does not take it. Without the secret nothing can
be signed, so nothing is posted and the payment stays PENDING.

**NetCo** (`mock_billers/netco.py`) — the two CSV files, over HTTP:

```
POST /batch     the batch upload: reference,account,amount,currency  -> 202
GET  /results   the result file: reference,status,biller_reference,error_code
POST /settle    close the open batch now instead of waiting
```

`MOCK_NETCO_SETTLE_SECONDS` (default 2) is how long this mock pretends the
overnight batch takes. A real NetCo settles the next morning; a stack that had to
wait until tomorrow to show a settled payment would show nothing.

## The failure modes, kept

The hard cases are the reason the fakes had modes, and the services have the same
ones. Each is an environment variable on the biller's container, so provoking a
case is a `docker compose up` away and needs no code change:

| Variable | Value | What the biller does | Hard case |
| --- | --- | --- | --- |
| `MOCK_ELECTROCO_MODE` | `slow` | takes `MOCK_ELECTROCO_SLOW_SECONDS` (12) to answer | 2: the deadline expires first |
| `MOCK_ELECTROCO_MODE` | `slow_refuse` | the same wait, and the answer is a refusal | 2: Unknown, then Failed |
| `MOCK_AQUACO_MODE` | `refuse` | refuses every payment with `AQUACO_AMOUNT_ABOVE_BILL` | 3: a definite refusal |
| `MOCK_TOPUPNET_MODE` | `duplicate_callback` | posts the same callback twice, same `event_id` | 6: the second is ignored |
| `MOCK_NETCO_MODE` | `refuse` | writes `FAILED` rows instead of `SUCCESS` | settlement differences |

AquaCo refuses an amount above the bill in either mode, which is the rule the
brief gives it and not a switch.

## How the app reaches them

Two settings, both in `docker-compose.yml`:

- `PAYLINK_BILLER_TRANSPORT=http` on `app` and `reconciliation`. The default is
  `in_process`, which is the fakes; `http` makes the adapters talk to the
  services.
- One address per biller: `PAYLINK_ELECTROCO_URL`, `PAYLINK_AQUACO_URL`,
  `PAYLINK_TOPUPNET_URL`, `PAYLINK_NETCO_URL`. Compose sets them to
  `http://<service>:<port>`; the defaults are the same ports on this machine.

`src/billers/registry.py` holds the table that connects the two:
`HTTP_BILLERS` maps each biller code to the adapter that speaks its protocol and to the
variable that overrides its address.
The adapters themselves are in `src/billers/remote.py` and there is one per
protocol, not one per biller:

| Adapter | Protocol | Billers |
| --- | --- | --- |
| `RestJsonBiller` | REST JSON | ElectroCo, TopUpNet |
| `SoapXmlBiller` | XML over HTTP | AquaCo |
| `FileCsvBiller` | CSV files | NetCo |

A protocol is what an adapter knows; which biller is behind it is a question for
the service and for that table. That is why hard case 8 still holds: a new biller
is its own module, one line in `BILLER_CLASSES`, and one line in
`HTTP_BILLERS`. Nothing else changes, in process or over HTTP.

A timeout over HTTP is `BillerTimeout`, an unreachable biller is
`BillerUnavailable`, and the core reads both as Unknown with the money still
held. A 5xx is the same. A refusal is a `REJECTED` result, which is a definite
answer.

## What stays in the app, and why

The in-process fakes in `src/billers/` are still the test double: the whole suite
runs against them in about fifty seconds, with no socket, no container and no
waiting, and that is worth keeping. They are also the default transport, so a laptop run
with no Compose is unchanged.

With the HTTP transport, what a biller remembers about a payment lives in the
biller's own container, so the re-query at 1, 5 and 15 minutes asks the service
that took the payment, and `PAYLINK_BILLER_STATE_DIR` is not used. The app's
callback dispatcher (`src/api/callback_delivery.py`) is not used either: the
biller posts its own callback. Both are still there for the in-process transport,
which needs them.

## Trying it

```
docker compose up --build
docker compose ps                      # db, migrate, broker, app, the two workers, four billers
```

Then four payments, one per biller, with the client in the repository:

```
python -m scripts.paylink billers      # the four services and their ids
python -m scripts.paylink pay --customer-id <id> --service-id <electricity> --account 100200300 --amount 250.00
python -m scripts.paylink pay --customer-id <id> --service-id <water>       --account 100200300 --amount 90.00
python -m scripts.paylink pay --customer-id <id> --service-id <top-up>      --account 01001234567 --amount 50.00
python -m scripts.paylink pay --customer-id <id> --service-id <internet>    --account 555000111 --amount 300.00
python -m scripts.paylink show <reference> --history
```

The electricity and water payments complete in the request. The top-up is
`SENT_TO_BILLER` until TopUpNet's callback lands, which is a second later. The
internet payment is `SENT_TO_BILLER` until NetCo's batch settles and the
reconciliation worker's next pass picks the result up, so either wait for it or
run one pass by hand:

```
docker compose exec app python -m scripts.poll
```

## Where the code is

- The four services: `mock_billers/` (one module per biller, plus `common.py`)
- Their images: `Dockerfile.electroco`, `Dockerfile.aquaco`,
  `Dockerfile.topupnet`, `Dockerfile.netco`, and `requirements-mock-billers.txt`
- The adapters: `src/billers/remote.py`, selected in `src/billers/registry.py`
- The stack: `docker-compose.yml` (and `docker-compose.deploy.yml`, which pins
  every image to the commit being deployed, billers included)
- The tests: `tests/test_mock_biller_services.py` starts the services on real
  sockets and pays through them, including the callback and the duplicate
