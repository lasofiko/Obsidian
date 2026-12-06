"""CI requires the integration checks to actually execute, not silently skip."""
import os

import pytest


def pytest_addoption(parser):
    parser.addoption("--require-all-tests", action="store_true", default=False,
                     help="Fail a full integration run if any test is skipped")


def pytest_sessionfinish(session, exitstatus):
    strict = session.config.getoption("--require-all-tests") or os.getenv("FACTSCOPE_TEST_DB") == "1"
    if not strict or exitstatus != pytest.ExitCode.OK:
        return
    reporter = session.config.pluginmanager.get_plugin("terminalreporter")
    skipped = reporter.stats.get("skipped", []) if reporter else []
    if skipped:
        reporter.write_sep("=", f"CI: {len(skipped)} unexpectedly skipped checks")
        session.exitstatus = pytest.ExitCode.TESTS_FAILED
