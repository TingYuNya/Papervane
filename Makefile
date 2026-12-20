.PHONY: install install-api install-web dev-api dev-web dev-bot dev-collector dev-worker dev-notifications migrate test test-api test-web lint typecheck build check compose-up compose-down

install: install-api install-web

install-api:
	python3 -m venv .venv
	.venv/bin/pip install -r requirements-dev.txt

install-web:
	npm --prefix apps/web ci

dev-api:
	.venv/bin/uvicorn apps.api.app.main:app --reload --host 127.0.0.1 --port 8000 --no-access-log --no-proxy-headers

dev-web:
	npm --prefix apps/web run dev

dev-bot:
	.venv/bin/python -m apps.bot.main

dev-collector:
	.venv/bin/python -m apps.collector.main

dev-worker:
	.venv/bin/python -m apps.worker.main

dev-notifications:
	.venv/bin/python -m apps.notifications.main

migrate:
	.venv/bin/alembic upgrade head

test: test-api test-web

test-api:
	.venv/bin/pytest

test-web:
	npm --prefix apps/web run test

lint:
	npm --prefix apps/web run lint

typecheck:
	npm --prefix apps/web run typecheck

build:
	npm --prefix apps/web run build

check: test-api test-web lint typecheck build

compose-up:
	docker compose up --build

compose-down:
	docker compose down
