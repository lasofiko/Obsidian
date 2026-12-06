import unittest
from subprocess import CompletedProcess
from unittest.mock import Mock, call

from live_stack import backup_before_migration, validate_config, validate_mount, validate_publication


class LiveStackTests(unittest.TestCase):
    def config(self):
        project = "factscope-live"
        database = "factscope_live"
        db_env = {"PGHOST": "db", "PGDATABASE": database, "PGUSER": "obsidian", "PGPASSWORD": "test"}
        app = {"image": f"{project}-app", "environment": db_env.copy()}
        return {
            "name": project,
            "volumes": {"pgdata": {"name": f"{project}_pgdata"}},
            "services": {
                "db": {"environment": {"POSTGRES_DB": database, "POSTGRES_USER": "obsidian",
                                       "POSTGRES_PASSWORD": "test"},
                       "volumes": [{"type": "volume", "source": "pgdata", "target": "/var/lib/postgresql/data"}]},
                "migrate": app.copy(), "api": app.copy(), "worker": app.copy(),
                "frontend": {"image": f"{project}-app", "environment": {
                    "API_URL": "http://api:8000", "FACTSCOPE_FRONTEND_MODE": "api", "FACTSCOPE_DEMO_DATA": "0"
                }},
            },
        }

    def test_existing_database_contract(self):
        validate_config(self.config(), "factscope-live", "factscope_live", "factscope-live_pgdata")

    def test_wrong_volume_rejected(self):
        config = self.config()
        config["volumes"]["pgdata"]["name"] = "empty_pgdata"
        with self.assertRaises(ValueError):
            validate_config(config, "factscope-live", "factscope_live", "factscope-live_pgdata")

    def test_enabled_news_parser_requires_configured_model(self):
        config = self.config()
        config["services"]["sources"] = {"environment": {
            "NEWS_PARSE_INTERVAL_SECONDS": "300", "LLM_BASE_URL": "https://example.org/v1",
            "LLM_MODEL": "model", "LLM_API_KEY": "",
        }}
        with self.assertRaises(ValueError):
            validate_config(config, "factscope-live", "factscope_live", "factscope-live_pgdata")
        config["services"]["sources"]["environment"]["LLM_API_KEY"] = "test"
        validate_config(config, "factscope-live", "factscope_live", "factscope-live_pgdata")

    def test_worker_must_use_the_same_database(self):
        config = self.config()
        config["services"]["worker"] = {"image": "factscope-live-app", "environment": {
            **config["services"]["worker"]["environment"], "PGDATABASE": "factscope_demo"}}
        with self.assertRaises(ValueError):
            validate_config(config, "factscope-live", "factscope_live", "factscope-live_pgdata")

    def test_wrong_api_or_demo_rejected(self):
        for field, value in (("API_URL", "http://old-api:8000"), ("FACTSCOPE_DEMO_DATA", "1")):
            config = self.config()
            config["services"]["frontend"]["environment"][field] = value
            with self.assertRaises(ValueError):
                validate_config(config, "factscope-live", "factscope_live", "factscope-live_pgdata")

    def test_mount_is_verified(self):
        mounts = [{"Type": "volume", "Name": "factscope-live_pgdata",
                   "Destination": "/var/lib/postgresql/data"}]
        validate_mount(mounts, "factscope-live_pgdata")
        with self.assertRaises(ValueError):
            validate_mount(mounts, "foreign_pgdata")

    def test_publication_not_empty_or_stale(self):
        before = {"companies": 6895102, "events": 2}
        validate_publication(before, {"companies": 6895102, "events": 2}, 2, 74)
        for stats, selection_count, rules in (
            ({"companies": 0, "events": 0}, 0, 74),
            ({"companies": 6895102, "events": 2}, 0, 74),
            ({"companies": 6895102, "events": 2}, 2, 14),
        ):
            with self.assertRaises(ValueError):
                validate_publication(before, stats, selection_count, rules)

    def test_backup_failure_resumes_only_previously_running_services(self):
        dc = Mock(return_value=CompletedProcess([], 0, stdout="api\nsources\n"))
        backup = Mock(side_effect=ValueError("Invalid backup"))
        with self.assertRaisesRegex(ValueError, "Invalid backup"):
            backup_before_migration(dc, backup)
        self.assertEqual(dc.call_args_list, [
            call("ps", "--status", "running", "--services", "worker", "api", "frontend", "sources", capture=True),
            call("stop", "api", "sources"),
            call("start", "api", "sources"),
        ])

    def test_verified_backup_keeps_services_stopped_for_migration(self):
        dc = Mock(return_value=CompletedProcess([], 0, stdout="api\n"))
        counts = {"companies": 1, "events": 2}
        self.assertEqual(backup_before_migration(dc, lambda: counts), counts)
        self.assertEqual(dc.call_args_list[-1], call("stop", "api"))


if __name__ == "__main__":
    unittest.main()
