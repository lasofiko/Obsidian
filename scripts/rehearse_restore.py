"""Verify a FactScope PostgreSQL dump in a disposable, offline container."""

import argparse
import json
from pathlib import Path
import subprocess
import sys
import time
import uuid

from live_stack import BACKUP_TABLES


def rehearse(dump, image, *, env=None):
    name = f"factscope-restore-{uuid.uuid4().hex[:12]}"

    def docker(*args, **kwargs):
        return subprocess.run(["docker", *args], env=env, check=True, **kwargs)

    def sql(statement, **kwargs):
        return docker("exec", name, "psql", "-X", "-w", "-v", "ON_ERROR_STOP=1",
                      "-h", "127.0.0.1", "-U", "postgres", "-d", "factscope_restore",
                      "-At", "-c", statement, **kwargs)

    with dump.open("rb") as file:
        docker("run", "-d", "--pull=never", "--network", "none", "--name", name,
               "--label", "org.factscope.purpose=restore-rehearsal",
               "-e", "POSTGRES_HOST_AUTH_METHOD=trust", "-e", "POSTGRES_DB=factscope_restore",
               image, stdout=subprocess.DEVNULL)
        try:
            for attempt in range(60):
                try:
                    sql("SELECT 1", capture_output=True)
                    break
                except subprocess.CalledProcessError:
                    if attempt == 59:
                        raise
                    time.sleep(1)
            docker("exec", "-i", name, "pg_restore", "--exit-on-error", "--single-transaction",
                   "--no-owner", "--no-privileges", "-U", "postgres", "-d", "factscope_restore",
                   stdin=file)
            fields = ", ".join(f"'{table}', (SELECT count(*) FROM public.{table})" for table in BACKUP_TABLES)
            result = sql("SELECT json_build_object(" + fields + ", 'revision', "
                         "(SELECT string_agg(version_num, ',' ORDER BY version_num) FROM public.alembic_version))",
                         capture_output=True, text=True)
            counts = json.loads(result.stdout)
            if not counts["revision"] or not counts["companies"]:
                raise ValueError("В восстановленной БД нет ревизии Alembic или компаний")
            return counts
        finally:
            docker("rm", "-f", "-v", name, stdout=subprocess.DEVNULL)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("dump", type=Path)
    parser.add_argument("--image", default="postgres:16-alpine")
    args = parser.parse_args()
    try:
        print(json.dumps(rehearse(args.dump, args.image), ensure_ascii=False))
    except (OSError, ValueError, subprocess.CalledProcessError):
        print("Проверка изолированного восстановления не пройдена.", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
