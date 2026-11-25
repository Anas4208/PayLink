# PayLink

PayLink is a backend API for paying bills (electricity, water, mobile credit, internet) from one wallet. Stack: Python 3.13, FastAPI, PostgreSQL 16, Docker Compose, GitHub Actions.

This is Phase 1. The app currently exposes only a health check. The planned system is described in the docs.

## Run with Docker Compose

Requires Docker with Docker Compose.

```
git clone https://github.com/Anas4208/PayLink.git
cd PayLink
docker compose up --build
```

Check that it works:

```
curl http://localhost:8000/health
```

Expected response: `{"status":"UP"}`

API docs (Swagger UI): http://localhost:8000/docs

Stop and remove containers: `docker compose down` (add `-v` to also delete the database volume).

## Run locally without Docker

```
pip install -r requirements.txt
python -m uvicorn src.app:app --reload
```

## Checks (same as CI)

```
ruff check --select E4,E7,E9,F,I .
python -m compileall src
python -m pytest
docker build -t paylink .
```

## Docs

- Requirements: `docs/requirements.md`
- Design diagrams (Mermaid and PlantUML sources): `docs/design/`
- AI prompt log: `docs/prompt-log.md`
