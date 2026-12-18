# PayLink

PayLink is a backend API for paying bills (electricity, water, mobile credit, internet) from one wallet. Stack: Python 3.13, FastAPI, PostgreSQL 16, RabbitMQ, Docker Compose, GitHub Actions.

This is Phase 2, the complete system: accounts and wallets, the biller catalogue, payments with fees and commissions, notifications, fraud checks and reconciliation, exposed as 42 REST endpoints in `src/api/` (schema in `docs/openapi.json`) over the money core in `src/core/payments.py` and the schema in `db/migrations`. Notifications and reconciliation run as workers behind RabbitMQ; the four mock billers run as their own services.

## Run with Docker Compose

Requires Docker with Docker Compose. From a fresh clone, run `bash run.sh`; run.sh runs the setup and then brings the stack up. The setup writes the TopUpNet callback secret; without it, biller callbacks return 401.

```
git clone https://github.com/Anas4208/PayLink.git && cd PayLink
bash run.sh
```

Check that it works:

```
curl http://localhost:8000/health
```

Expected response: `{"status":"UP"}`

API docs (Swagger UI): http://localhost:8000/docs

`docker compose up --build` starts ten services: `db`, the one-shot `migrate`,
the `broker` (RabbitMQ), `app`, the two workers, `notifications` and
`reconciliation`, and the four mock billers, `electroco`, `aquaco`, `topupnet`
and `netco`. The notification worker and the reconciliation worker are separate
processes because the work they do has to outlive the API; see
[Notifications and reconciliation through a broker](#notifications-and-reconciliation-through-a-broker).
The billers are separate services because the brief asks for a Dockerfile per
runnable component and a compose file that starts the mock billers, and the app
pays through them over HTTP; see
[The mock billers, as services](docs/mock-biller-services.md).

The queue itself is visible while the stack runs: http://localhost:15672,
`paylink` / `paylink`. That is a development credential in a Compose file, not a
deployment one.

Stop and remove containers: `docker compose down` (add `-v` to also delete the database volume).

That is the development loop. To deploy a commit and have it verify itself, with a rollback if it does not come up healthy, see [Deploy with a health check and a rollback](#deploy-with-a-health-check-and-a-rollback).

## Deploy with a health check and a rollback

Two commands from a clean clone:

```
git clone https://github.com/Anas4208/PayLink.git && cd PayLink
./scripts/setup.sh
./scripts/deploy.sh
```

`setup.sh` checks that git, Docker, `docker compose` (2.17 or newer, for `up --wait`) and curl are here, and creates the git-ignored `.env` with a TopUpNet callback secret filled in, because an empty secret makes the callback route refuse every callback with a 401.

`deploy.sh` builds the image for the commit at HEAD and tags it with that commit, `paylink:<sha>` and never `latest`. It starts the database, applies the migrations and the seeds, starts the stack on the new image, then polls `http://localhost:8000/health` until it answers `{"status":"UP"}` or the timeout expires. On a healthy answer it records the commit in `.deploy/live_sha` and exits 0.

### What a deploy does

1. Refuses to run on a dirty tree. The image is tagged with the commit, so it has to contain that commit and nothing else; a tag that lies is worse than no tag.
2. Builds `paylink:<sha>`, labelled with the full commit.
3. `docker compose up -d --wait db`, which returns only once `pg_isready` passes.
4. Runs the `migrate` service on the new image (`python -m scripts.migrate up`, then `python -m scripts.seed`). A migration that fails stops the deploy before the app container is replaced.
5. `docker compose up -d --no-build` on the new image, then checks that the running container really is `paylink:<sha>`: `/health` is the same in every version, so a healthy answer on its own does not say which image answered it.
6. Polls `/health` every 2 seconds until it is UP or 90 seconds have passed.
7. On UP, writes the commit to `.deploy/live_sha` and exits 0.

### What rollback does

If `/health` never reports UP within the timeout, or any step above fails, `deploy.sh`:

1. prints the last 40 log lines from the app container that failed,
2. puts back the image named in `.deploy/live_sha`, the last commit that passed a health check. That is a swap to the image already on the machine, byte for byte what ran before, not a rebuild from source that has moved on,
3. polls `/health` again, and only says the rollback worked once the old version answers UP,
4. exits 1. If the old version does not come up healthy either, it exits 2 and says the stack needs a person.

On the first deploy on a machine there is no previous version, so there is nothing to roll back to: the script says that and exits 1 instead of claiming it recovered.

Two things worth knowing:

- Migrations are forward only (`scripts/migrate.py` has `up` and `status`, no `down`). A rollback restores the previous app image; it does not undo a migration. The migrations here add tables, columns and rows, so the previous image keeps working against the newer schema. A migration that drops or renames something needs its own forward fix before the old image can serve again.
- `.deploy/live_sha` and `.deploy/history.log` are git-ignored local state. Do not delete `.deploy/live_sha` while the images it names are still what you want to go back to: `deploy.sh` refuses to deploy when the recorded image is missing, because it would have nothing to roll back to.

Tuning:

```
PAYLINK_HEALTH_TIMEOUT=45 ./scripts/deploy.sh   # give up and roll back sooner
PAYLINK_HEALTH_INTERVAL=1 ./scripts/deploy.sh   # poll twice as often
```

### Prove the rollback works

```
./scripts/rollback-proof.sh
```

It deploys the commit you are on, then creates a throwaway branch whose only change is the command the container starts in the `Dockerfile`: uvicorn pointed at a module that does not exist, so the image still builds and the container exits immediately. It deploys that commit and checks that `deploy.sh` rolled back by itself: exit 1, `paylink:<previous sha>` running again, `/health` UP. It then deletes the throwaway branch and its image and leaves the stack on the commit you started from. Nothing under `src/` is touched and nothing is committed on your branch. The whole run is also written to `.deploy/rollback-proof.log`.

## The pipeline, and the deploy on main

`.github/workflows/ci.yml` runs three jobs:

| Job | Runs on | What it does |
| --- | ------- | ------------ |
| `test` | every push and pull request | ruff, `compileall`, `pytest` with `--cov-fail-under=70`, then a check that no test was skipped. The total and the per-module table go to the run's summary page, and `coverage.xml` is attached to the run as the `coverage-xml` artifact. |
| `docker` | every push and pull request | builds all seven images (the app, the two workers and the four mock billers), each tagged with its readable name and with the commit (`paylink:<sha>`), then prints the tags and fails if the commit tag is missing |
| `deploy` | `main` only, and only after `test` and `docker` pass | brings the whole stack up with Docker Compose, applies the migrations, and waits for `/health` to answer `{"status":"UP"}`; the run fails if it does not. Then runs `rollback-proof.sh`, so the rollback is exercised on every deploy, not just described. |

The deploy job runs `scripts/deploy.sh` and `scripts/rollback-proof.sh` rather than repeating their steps in YAML. Those are the same two scripts a person runs on a laptop, so the health check and the rollback in CI are the ones documented above.

### Which runner the deploy job uses, and how to change it

This repo deploys on **GitHub-hosted runners** (`runs-on: ubuntu-latest` in the
`deploy` job). Docker is there, so a push to `main` really does start the stack,
run the migrations and poll `/health`.

The catch is that a hosted runner is thrown away when the job ends: the stack and
the `paylink:<sha>` images go with it. Each deploy therefore starts on a fresh
machine with nothing recorded in `.deploy/live_sha`, which is why the first
deploy on a machine has no previous image to roll back to. That is enough to
prove the deploy works, but it is not a machine that stays deployed.

To deploy on a team laptop instead, so the stack stays up between runs and a
failed deploy has a previous image to go back to:

1. On the laptop: Docker with Compose 2.17 or newer, git, curl and python3, and
the runner's user in the `docker` group (`sudo usermod -aG docker "$USER"`, then
log out and back in). `./scripts/setup.sh` checks all of this.
2. GitHub, the repo, Settings, Actions, Runners, **New self-hosted runner**. Run
the commands it prints: `./config.sh --url ... --token ...`, then `./run.sh`, or
`sudo ./svc.sh install && sudo ./svc.sh start` to keep it running.
3. In `.github/workflows/ci.yml`, in the `deploy` job, change
`runs-on: ubuntu-latest` to `runs-on: self-hosted`. That is the only change.
4. Leave that runner's work directory alone. `.deploy/live_sha` and the
`paylink:<sha>` images on that machine are what a rollback goes back to, which is
why the deploy job checks out with `clean: false`.

To go back to GitHub-hosted runners, put `runs-on: ubuntu-latest` back. The
rollback then still fires inside a single run (`rollback-proof.sh` proves it),
but there is no stack left behind to go back to.

## Notifications and reconciliation through a broker

Notifications and reconciliation do not run inside the API process any more. They
talk through RabbitMQ, and each of them is its own runnable component with its own
Dockerfile and its own service in Compose.

```
pay_bill (API)  --publish-->  paylink.events  --queue-->  notifications worker  --> provider
                                    ^                                              --> notification_deliveries
                                    |
reconciliation worker  --publish----+   (one `reconciliation.requested` per pass,
        ^                                and one `notification.requested` per payment it settles)
        |
        +---- consumes `reconciliation.requested`
```

Two events travel on the `paylink.events` exchange:

| Event | Published by | Consumed by | What it means |
| ----- | ------------ | ----------- | ------------- |
| `notification.requested` | the payment path after the payment is committed; the reconciliation worker when a re-query settles a payment | `notifications` worker | this customer has something to be told |
| `reconciliation.requested` | the reconciliation worker's ticker; `python -m scripts.poll --enqueue` | `reconciliation` worker | one re-query pass is due |

What that buys, in the terms the brief cares about:

- **The payment path still never waits.** `notify()` puts the event on an
  in-process queue and a background thread publishes it. A broker that is down
  cannot fail, roll back or delay a payment, which is hard case 5's rule, kept
  across the new hop.
- **The retry and the outcome survive a restart.** Each message is a row in
  `notification_deliveries`: `PENDING` with an attempt count, then `SENT` or
  `UNDELIVERED` after the four attempts from section 2.6. A worker that is
  replaced half way through picks up at the attempt it reached.
- **A message waits for a worker.** Durable queues and persistent messages, so a
  message published while no worker is running is delivered when one starts.
- **Reconciliation actually runs in the stack.** Before this, nothing in Compose
  ran the re-query pass at all: a payment left `UNKNOWN` by a biller timeout
  waited for a person.
- **A payment settled by a re-query now tells the customer.** It used to settle
  silently, which is the one case the customer most needs to hear about.

Two commands, unchanged:

```
git clone https://github.com/Anas4208/PayLink.git && cd PayLink
docker compose up --build
```

What is still in-process, and why, is in
[docs/message-broker.md](docs/message-broker.md#what-is-still-in-process-and-why).

## What the mock billers remember

There are two transports for the billers. `PAYLINK_BILLER_TRANSPORT=http`, which
Compose sets, means the four services in `mock_billers/` are the billers and the
app reaches them over HTTP; that is
[its own page](docs/mock-biller-services.md). The default,
`PAYLINK_BILLER_TRANSPORT=in_process`, is the fakes in `src/billers/`, which is
what the test suite runs against. This section is about those fakes: how they
remember a payment, and why that memory is not in the adapter.

The billers are fakes that live inside the app, and two of the brief's hard cases need one that remembers a payment after the request that made it has returned: case 2 (no answer, so the payment is re-queried at 1, 5 and 15 minutes) and case 6 (the answer arrives later, as a callback). A request builds its own adapter (`src/api/routing.py`), so that memory cannot live in the adapter. It lives in a store the registry injects, `src/billers/state.py`, and there are two of them:

- `MemoryBillerState`, the default: one process, one dictionary. A test and a single-process run get this.
- `FileBillerState`: one JSON file per book in a directory, read and written under an exclusive lock. Set `PAYLINK_BILLER_STATE_DIR` and every process that can see the directory shares one biller state.

Compose sets `PAYLINK_BILLER_STATE_DIR=/var/lib/paylink/billers` on the `app` and `reconciliation` services, on the `paylink-billers` volume, because those are the two processes that need the same billers: the app takes the payment and the worker runs the retry. Without the shared directory the worker would ask a biller that had never seen the payment, answer NOT_FOUND, and the retry would never settle anything. With the HTTP transport this directory is not used: the payment is in the biller's own container, which is the point of moving it out.

The asynchronous billers' callbacks are delivered by `src/api/callback_delivery.py`, a thread the app starts in its lifespan, so it runs under uvicorn and not only in a test. It posts each queued callback to the biller's own route, at `PAYLINK_CALLBACK_BASE_URL` (the app's own address), signed with `PAYLINK_TOPUPNET_CALLBACK_SECRET`, which is what a real biller does. Without that secret the biller cannot sign anything, so the payment stays `SENT_TO_BILLER`.

Nothing in the running stack ever empties the store: `reset_billers()` is for tests, which call it around every case (`tests/conftest.py`).

## Database

The schema is `db/migrations`, one plain SQL file per change, and `scripts/migrate.py` applies it. There is no manual step: Compose starts a one-shot `migrate` service that applies every pending file, and the `app` service waits for it to finish successfully, so `docker compose up --build` leaves a schema-ready database. The `db` service starts with the database, user and password the app expects.

To see what is applied and what is still pending:

```
docker compose run --rm migrate python -m scripts.migrate status
```

To change the schema, add `db/migrations/0002_short_name.sql` (next number, `NNNN_lower_snake_case.sql`) and bring the stack up again. Each file is applied once, in one transaction together with its `schema_migrations` row (version, filename, sha256), so a re-run skips it and a crash leaves both or neither. Never edit, rename or renumber a file that has been applied anywhere: the runner compares the checksum, reports drift and applies nothing, because the fix is a new migration. `0001_money_core.sql` is not edited. The rules are in the docstring of `scripts/migrate.py`.

If a database volume predates the runner (it was created with `psql -f db/migrations/0001_money_core.sql`), the first `up` stops with `relation "customers" already exists`, because nothing recorded that 0001 had run. Run `docker compose down -v` once and bring the stack up again: the volume is disposable development data.

### Reference data

The billers, their services and the fee rule for each service are `db/seeds`, applied by `python -m scripts.seed`. The `migrate` service runs it straight after the migrations, so a fresh clone is seeded too. It is not optional: `0002_fee_rule_effective_from.sql` stops while an active service has no fee rule, and a payment for a service with no rule is refused rather than charged a fee nobody chose. A seed file is idempotent (every insert is `ON CONFLICT DO NOTHING` or guarded by `NOT EXISTS`), so re-running it changes nothing and never overwrites a fee an admin edited.

The app reads one variable, `DATABASE_URL`, in `src/core/db.py`, and Compose sets it on both services. Everything else the app needs is in `.env.example`: copy it to `.env` (git-ignored) and fill it in, at least `PAYLINK_TOPUPNET_CALLBACK_SECRET`, or the callback route refuses every callback with a 401.

## Run locally without Docker

```
pip install -r requirements.txt
export DATABASE_URL=postgresql://paylink:paylink@localhost:5432/paylink
python -m scripts.migrate up
python -m scripts.seed
python -m uvicorn src.app:app --reload
```

`DATABASE_URL` points at a Postgres 16 instance you already have running; the value above matches the Compose database, so `docker compose up -d db` is enough.

The tests that touch a database read `PAYLINK_TEST_DATABASE_URL` instead, and skip with the reason when it is not set:

```
export PAYLINK_TEST_DATABASE_URL=postgresql://paylink:paylink@localhost:5432/paylink
python -m pytest
```

## A command-line client

`scripts/paylink.py` is a client for the API: one command per thing a person
does, over HTTP only. It imports nothing from `src/`, so it is a real client of
the routes rather than a second entry point into the code that serves them. Run
it from the repository root against a stack that is up (`docker compose up
--build`, or the local run above):

```
python -m scripts.paylink <command> [options]
```

It talks to `http://localhost:8000` by default; `--base-url` points it at another
address. The output is a readable summary; `--json` prints the API's own answer
unchanged, which is what a script consumes. A refusal exits non-zero and prints
the API's error code and its reason on stderr, so `&&` and `set -e` work.

| Command | What it does |
| --- | --- |
| `register --phone +201000000001 --password secret123` | create a customer and their empty wallet |
| `signin --phone ... --password ...` | check a password and get the customer and wallet ids |
| `balance <wallet>` | available, held and total |
| `topup <wallet> --amount 500.00` | put money in by card; `--method AGENT_CASH --agent-id <id>` for cash at an agent |
| `ledger <wallet>` | the money movements behind the balance |
| `billers` | every biller, its services, ranges, required fields, and whether it can be paid |
| `quote --service-id <id> --amount 250.00` | the fee and the total before paying |
| `pay --customer-id <id> --service-id <id> --account 100200300 --amount 250.00` | pay a bill |
| `show <reference> [--history]` | one payment, and with `--history` every state change |
| `biller-status <reference>` | what the biller itself says about the payment |
| `refund <reference> --reason ...` | request a refund; `--approved-by <admin user id>` approves it and credits the wallet |

### A worked example

With the stack up, this registers a customer, puts money in, and pays a bill:

```bash
# Register, and keep the two ids every later command needs.
read CUSTOMER WALLET < <(python -m scripts.paylink register --phone +201000000009 \
  --password secret123 --json \
  | python -c 'import json,sys; d=json.load(sys.stdin); print(d["id"], d["wallet_id"])')

# Which services exist, and the id of the electricity one.
SERVICE=$(python -m scripts.paylink billers | awk '$1=="ELECTROCO" && $2=="Electricity" {print $NF}')

# 500.00 in, the price of a 250.00 bill, then the bill.
python -m scripts.paylink topup "$WALLET" --amount 500.00
python -m scripts.paylink quote --service-id "$SERVICE" --amount 250.00
python -m scripts.paylink pay --customer-id "$CUSTOMER" --service-id "$SERVICE" \
  --account 100200300 --amount 250.00
```

That prints, in order, the wallet's three numbers, the quote, and the payment
(the ids and the reference below come from one run; yours will be different):

```
topped up 500.00 EGP by card
  available  500.00 EGP
  held       0.00 EGP
  total      500.00 EGP

quote for service 8d3d90ae-8d81-4a65-a15b-14f866feafc7
  amount    250.00 EGP
  fee       2.50 EGP
  total     252.50 EGP
  fee rule  FIXED

paid 252.50 EGP for account 100200300 (bill 250.00 EGP, fee 2.50 EGP)
payment PL8E252C2A7C6A  COMPLETED
  service           8d3d90ae-8d81-4a65-a15b-14f866feafc7
  account           100200300
  amount            250.00 EGP
  fee               2.50 EGP
  total             252.50 EGP
  biller reference  EL-A6BF5019AE
  created           2026-12-16 21:22
  idempotency key demo-1  (the same key returns this payment and pays nothing twice)
```

Then the result, with the reference the payment printed:

```bash
python -m scripts.paylink show PL8E252C2A7C6A --history
python -m scripts.paylink biller-status PL8E252C2A7C6A
python -m scripts.paylink ledger "$WALLET"
```

Inside Compose the same client runs in the app container, where
`localhost:8000` is the API itself:

```bash
docker compose exec app python -m scripts.paylink billers
```

## Checks (same as CI)

```
ruff check --select E4,E7,E9,F,I .
python -m compileall src scripts
python -m scripts.migrate up
python -m scripts.seed
python -m pytest --cov=src --cov=scripts --cov-fail-under=70
docker build -t paylink .
```

## Docs

- Requirements: `docs/requirements.md`
- [The mock billers, as services](docs/mock-biller-services.md)
- [Measured non-functional requirements, load benchmark and outage test](docs/non-functional-results.md)
- Database schema: `db/migrations/`, applied by `python -m scripts.migrate up`
- Reference data: `db/seeds/`, applied by `python -m scripts.seed`
- Environment template: `.env.example`
- Design diagrams (Mermaid and PlantUML sources): `docs/design/`
- AI prompt log: `docs/prompt-log.md`
