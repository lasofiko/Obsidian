"""Dependency-free syntax checks for the project and operational shell scripts."""
from pathlib import Path
import subprocess
import sys


ROOT = Path(__file__).resolve().parents[1]
PACKAGES = ("backend", "frontend", "ml", "collectors", "migrations", "shared", "tests", "scripts", "data/evaluation")


def main():
    python_files = sorted([*ROOT.glob("*.py"),
                           *(file for package in PACKAGES for file in (ROOT / package).rglob("*.py"))])
    shell_files = sorted((ROOT / "scripts").glob("*.sh"))
    failures = 0
    for file in python_files:
        try:
            compile(file.read_bytes(), str(file.relative_to(ROOT)), "exec")
        except (OSError, SyntaxError) as error:
            print(error, file=sys.stderr)
            failures += 1
    for file in shell_files:
        with file.open("rb") as script:
            shell = "sh" if script.readline().strip() == b"#!/bin/sh" else "bash"
        if subprocess.run([shell, "-n", str(file)]).returncode:
            failures += 1
    print(f"Static syntax checks: {len(python_files)} Python, {len(shell_files)} shell; failures={failures}")
    return int(bool(failures))


if __name__ == "__main__":
    sys.exit(main())
