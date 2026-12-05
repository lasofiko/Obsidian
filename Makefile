DC = docker compose
.PHONY: lock up down build restart logs ps migrate test smoke demo backup data-status live
up:
	$(DC) up -d --build --wait
live:
	python3 scripts/live_stack.py --password-from-db
down:
	$(DC) down
build:
	$(DC) build migrate
restart:
	$(DC) stop frontend worker api
	$(DC) up -d --wait
logs:
	$(DC) logs --tail=100 -f
ps:
	$(DC) ps -a
migrate:
	$(DC) up -d --wait db
	$(DC) run --rm --no-deps --build migrate
test:
	python3 scripts/check-stack.py test
demo:
	python3 scripts/check-stack.py demo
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
