#!/usr/bin/env bash
set -euo pipefail
umask 077

release=$(realpath "${1:?Pass the extracted release directory}")
root="$HOME/factscope"
input_dir="$root/data/raw"
archive="$input_dir/factscope-demo.zip"
marker="$root/demo-archive.sha256"

[[ -f "$root/.env" ]] || { echo "Create $root/.env on the server." >&2; exit 1; }
[[ -r "$archive" ]] || { echo "Upload the demo archive to $archive." >&2; exit 1; }

exec 9>"$root/deploy.lock"
flock -n 9 || { echo "A FactScope deployment is already running." >&2; exit 1; }

unset POSTGRES_PASSWORD POSTGRES_USER
export POSTGRES_DB=factscope_demo TENDER_INPUT_DIR="$input_dir"
export FACTSCOPE_PG_VOLUME=factscope-public_pgdata MSP_DATA_DIR="$root/data/processed"
mkdir -p "$MSP_DATA_DIR"
compose=(docker compose --env-file "$root/.env" -p factscope-public
    -f "$release/docker-compose.yml" -f "$release/deploy/compose.demo.yml")

"${compose[@]}" config --quiet
"${compose[@]}" build migrate
"${compose[@]}" run --rm --no-deps -T proxy \
    caddy validate --config /etc/caddy/Caddyfile --adapter caddyfile
"${compose[@]}" run --rm --no-deps -T worker python -c \
    "from backend.demo_dataset import load_archive; load_archive('/app/tender-input/factscope-demo.zip')"

if docker volume inspect "$FACTSCOPE_PG_VOLUME" >/dev/null 2>&1; then
    "${compose[@]}" up -d --wait --wait-timeout 150 db
    mkdir -p "$root/backups"
    backup=$(mktemp "$root/backups/postgres.XXXXXXXX")
    trap 'rm -f -- "$backup"' EXIT
    "${compose[@]}" exec -T db sh -ec 'exec pg_dump -U "$POSTGRES_USER" -d "$POSTGRES_DB" -Fc' > "$backup"
    "${compose[@]}" exec -T db pg_restore -l < "$backup" >/dev/null
    mv -- "$backup" "$backup.dump"
    trap - EXIT
elif [[ -L "$root/current" || -e "$marker" ]]; then
    echo "The existing demo volume $FACTSCOPE_PG_VOLUME is missing." >&2
    exit 1
fi

"${compose[@]}" up -d --wait --wait-timeout 150 api frontend
read -r digest _ < <(sha256sum "$archive")
data_present=$("${compose[@]}" exec -T db sh -ec '
    exec psql -XAt -v ON_ERROR_STOP=1 -U "$POSTGRES_USER" -d "$POSTGRES_DB" \
      -c "SELECT EXISTS (SELECT 1 FROM demo_materials) AND EXISTS (SELECT 1 FROM events);"
')
if [[ "$data_present" != t || ! -f "$marker" || "$(<"$marker")" != "$digest" ]]; then
    "${compose[@]}" run --rm --no-deps -T worker python -m backend.demo_dataset /app/tender-input/factscope-demo.zip
    printf '%s\n' "$digest" > "$marker"
fi
"${compose[@]}" run --rm --no-deps -T worker python -m backend.recommendation_projection

"${compose[@]}" exec -T frontend python - <<'PY'
import json
from urllib.request import urlopen

for path in ("/events", "/api/demo/observations"):
    with urlopen("http://api:8000" + path, timeout=10) as response:
        if not json.load(response):
            raise SystemExit(f"Demo endpoint returned an empty result: {path}")
PY
"${compose[@]}" up -d --no-deps --wait --wait-timeout 60 proxy
ln -sfn -- "$release" "$root/current"
"${compose[@]}" ps -a
