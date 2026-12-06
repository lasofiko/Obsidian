"""The full CI run must not silently pass after skipping integration checks."""
import os
from pathlib import Path
import subprocess
import sys

import pytest


@pytest.mark.parametrize("integration,strict,case,expected", [
    ("1", True, "assert True", 0),
    ("1", True, "pytest.skip('unexpected integration skip')", 1),
    ("0", True, "pytest.skip('PostgreSQL is not configured')", 1),
    ("0", False, "pytest.skip('PostgreSQL is not configured')", 0),
    ("1", True, "assert False", 1),
])
def test_ci_exit_status_for_skipped_checks(tmp_path, integration, strict, case, expected):
    guard = Path(__file__).with_name("conftest.py")
    (tmp_path / "conftest.py").write_text(guard.read_text(), encoding="utf-8")
    (tmp_path / "test_example.py").write_text(f"import pytest\n\ndef test_example():\n    {case}\n", encoding="utf-8")
    env = {**os.environ, "FACTSCOPE_TEST_DB": integration, "PYTEST_DISABLE_PLUGIN_AUTOLOAD": "1"}
    args = [sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider"]
    if strict:
        args.append("--require-all-tests")
    result = subprocess.run(args,
                            cwd=tmp_path, env=env, capture_output=True, text=True, timeout=30)
    assert result.returncode == expected, result.stdout + result.stderr
