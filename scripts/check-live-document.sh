#!/bin/sh
# Обработка одного заранее полученного протокола. Передайте RawRecord и JSONL реестра.
set -eu
doc=${1:?Укажите путь к protocol.json}
companies=${2:?Укажите путь к companies.jsonl}
test -s "$doc" && test -s "$companies" || { echo "Проверьте входные файлы" >&2; exit 1; }
export FACTSCOPE_API_PORT=${FACTSCOPE_API_PORT:-${OBSIDIAN_API_PORT:-18000}}
export FACTSCOPE_UI_PORT=${FACTSCOPE_UI_PORT:-${OBSIDIAN_UI_PORT:-18501}}
export FACTSCOPE_FRONTEND_MODE=api
dc() { docker compose -p factscope-live-document "$@"; }
api="http://127.0.0.1:$FACTSCOPE_API_PORT"
dc build api worker frontend migrate
dc up -d api frontend
dc run --rm --no-deps -T worker python -c 'from ml.llm_adapter import model_from_environment; model_from_environment()'
dc run --rm --no-deps -T worker python -c 'import json,sys; from backend.repositories.registry import import_companies; import_companies((json.loads(line) for line in sys.stdin if line.strip()), control_dataset=True)' < "$companies"
curl -fsS --retry 10 --retry-connrefused "$api/health"
dc run --rm --no-deps -T worker python -m backend.process_document < "$doc"
python3 - "$doc" "$api" <<'PY'
import hashlib
import json
import sys
from urllib.request import urlopen

def get(path):
    with urlopen(sys.argv[2] + path, timeout=10) as response:
        return json.load(response)

with open(sys.argv[1], encoding="utf-8") as file:
    record = json.load(file)
row, = [r for r in get("/candidates") if r["document_id"] == record["source_record_id"]
        and r["source"]["url"] == record["source_url"] and r["source"]["name"] == record["source"]]
candidate = row["candidate"]
print(candidate["status"], candidate["reason"])
if candidate["status"] != "verified":
    sys.exit("Карточка не подтверждена. Решение ML сохранено в /candidates.")
key = hashlib.sha256(candidate["event_key"].encode()).hexdigest()
event = get("/api/events/" + key)
assert event["inn"] == candidate["inn"]
assert any(s["url"] == record["source_url"] for s in event["sources"])
assert any(t["rule_id"] == "tender_winner_credit" for t in event["triggers"])
print(json.dumps(event, ensure_ascii=False, indent=2))
PY
# В отдельном проекте worker по расписанию не запущен.
cursor=$(python3 - "$api" <<'PYTHON'
import json, sys
from urllib.request import urlopen
cursor = 0
while True:
    with urlopen(f"{sys.argv[1]}/notifications?after={cursor}", timeout=10) as response:
        batch = json.load(response)
    if not batch:
        break
    cursor = batch[-1]["id"]
print(cursor)
PYTHON
)
retry=$(dc run --rm --no-deps -T worker python -m backend.process_document < "$doc")
printf '%s' "$retry" | python3 -c 'import json,sys; r=json.load(sys.stdin); assert r["processed"] == r["published"] == 0, r'
curl -fsS "$api/notifications?after=$cursor" | python3 -c 'import json,sys; assert json.load(sys.stdin) == [], "Повтор создал уведомление"'
curl -fsS --retry 10 --retry-connrefused "http://127.0.0.1:$FACTSCOPE_UI_PORT/_stcore/health"
echo "  Streamlit: http://127.0.0.1:$FACTSCOPE_UI_PORT"
