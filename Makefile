.PHONY: install up down migrate seed run test lint format

install:        ## Install runtime and dev dependencies
	pip install -r requirements-dev.txt

up:             ## Start Postgres + API in Docker (migrates and seeds first)
	docker compose up --build

down:
	docker compose down

migrate:        ## Apply database migrations (uses DATABASE_ADMIN_URL)
	alembic upgrade head

seed:           ## Create the sample restaurant and menu
	python -m scripts.seed

run:            ## Run the API locally with auto-reload
	uvicorn app.main:app --reload

test:           ## Run the test suite (needs Postgres: `docker compose up -d db`)
	pytest -q

lint:
	ruff check . && ruff format --check . && mypy app

format:
	ruff check --fix . && ruff format .
