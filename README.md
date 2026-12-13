# PayLink

PayLink is a backend API for paying bills (electricity, water, mobile credit, internet) from one wallet. Stack: Python 3.13, FastAPI, PostgreSQL 16, Docker Compose, GitHub Actions.

This is Phase 2. The app exposes a health check and the TopUpNet callback, and the money core and its schema live in `src/core/payments.py` and `db/migrations`.

## Run with Docker Compose

Requires Docker with Docker Compose. From a fresh clone it is two commands:

```
git clone https://github.com/Anas4208/PayLink.git && cd PayLink
docker compose up --build
```

Check that it works:

```
curl http://localhost:8000/health
```

Expected response: `{"status":"UP"}`

API docs (Swagger UI): http://localhost:8000/docs

Stop and remove containers: `docker compose down` (add `-v` to also delete the database volume).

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
- Database schema: `db/migrations/`, applied by `python -m scripts.migrate up`
- Reference data: `db/seeds/`, applied by `python -m scripts.seed`
- Environment template: `.env.example`
- Design diagrams (Mermaid and PlantUML sources): `docs/design/`
- AI prompt log: `docs/prompt-log.md`
