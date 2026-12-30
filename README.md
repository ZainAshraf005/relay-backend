# Relay Backend

FastAPI API server, SQLAlchemy 2.x models, Alembic migrations, issue-processing engine, and dedicated `neonize` WhatsApp worker.

## Commands

```bash
uv sync
uv run alembic upgrade head
uv run uvicorn relay.api.main:app --reload --port 8000
uv run python -m relay.worker
uv run pytest -v
uv run ruff check src tests alembic
```

## Docker Compose

```bash
cp .env.example .env
docker compose up -d --build
```
