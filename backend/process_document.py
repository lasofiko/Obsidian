"""Обработка подготовленного RawRecord из stdin штатным ML и реестром PostgreSQL."""
import json
import sys

from backend.processing import process_queue
from shared.contracts import RawRecord


def main():
    record = RawRecord.model_validate_json(sys.stdin.read())
    result = process_queue(collect=lambda: [record])
    print(json.dumps(result, ensure_ascii=False))
    return 0 if result["state"] == "finished" else 1


if __name__ == "__main__":
    sys.exit(main())
