DC = docker compose
PYTHON ?= python3
.PHONY: lock up down build restart logs ps migrate test smoke demo backup data-status live lint config-check
up:
	$(DC) up -d --build --wait
live:
	$(PYTHON) scripts/live_stack.py --password-from-db --base-env-file .env
down:
	$(DC) down
build:
	$(DC) build migrate
restart:
	$(DC) restart api worker frontend sources
logs:
	$(DC) logs --tail=100 -f
ps:
	$(DC) ps -a
migrate:
	$(DC) up -d --wait db
	$(DC) run --rm --no-deps --build migrate
test:
	$(PYTHON) scripts/check-stack.py test
lint:
	$(PYTHON) scripts/check-static.py
	$(PYTHON) -m unittest discover -s scripts -p 'test_*.py'
config-check:
	POSTGRES_PASSWORD=ci-config $(DC) --env-file .env.example --profile tools config --quiet
	POSTGRES_PASSWORD=ci-config POSTGRES_DB=factscope_demo $(DC) --env-file .env.example -f docker-compose.yml -f deploy/compose.demo.yml config --quiet
	COMPOSE_PROJECT_NAME=factscope-live POSTGRES_PASSWORD=ci-config POSTGRES_DB=factscope_live FACTSCOPE_API_KEY=ci-config FACTSCOPE_LIVE_SITE_ADDRESS=factscope.example FACTSCOPE_UI_AUTH_HASH=ci-config FACTSCOPE_PG_VOLUME=factscope-live_pgdata $(DC) --env-file deploy/live.env -p factscope-live -f docker-compose.yml -f deploy/compose.live.yml config --quiet
demo:
	$(PYTHON) scripts/check-stack.py demo
smoke:
	addr=$$($(DC) port api 8000) && curl -fsS "http://$$addr/health"
	addr=$$($(DC) port frontend 8501) && curl -fsS "http://$$addr/_stcore/health"
data-status:
	$(DC) exec -T db sh -ec 'PGPASSWORD="$$POSTGRES_PASSWORD" exec psql -X -w -v ON_ERROR_STOP=1 -h 127.0.0.1 -U "$$POSTGRES_USER" -d "$$POSTGRES_DB"' < scripts/data-status.sql
backup:
	@umask 077; mkdir -p backups && tmp=$$(mktemp backups/postgres.XXXXXXXX) && \
	(trap 'rm -f "$$tmp"' EXIT; $(DC) exec -T db sh -ec 'exec pg_dump -U "$$POSTGRES_USER" -d "$$POSTGRES_DB" -Fc' > "$$tmp" && \
	$(DC) exec -T db pg_restore -l < "$$tmp" >/dev/null && mv "$$tmp" "$$tmp.dump" && echo "$$tmp.dump")

# Generate a missing lock once. A stale lock is rejected by uv sync --locked.
up build test demo: | uv.lock

uv.lock:
	$(MAKE) lock

lock:
	docker build --target tooling -t factscope-uv-tooling .
	docker run --rm --user "$$(id -u):$$(id -g)" -e HOME=/tmp -e UV_PYTHON_DOWNLOADS=never \
		-v "$(CURDIR):/app" -w /app factscope-uv-tooling uv lock
